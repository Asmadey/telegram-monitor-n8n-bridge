"""Очередь jobs для ручного запуска (задача 4.3 PLAN.md).

Принцип «одна база на всё» (аналог Solid Queue в Rails-шаблоне), Redis
не нужен: web пишет строку (POST /api/monitors/{id}/run, 202 + job_id —
эндпоинты приходят с роутерами Фазы 5), воркер забирает, фронтенд
опрашивает статус.

Захват атомарен ОДНИМ запросом — UPDATE с подзапросом старейшей
pending-строки + RETURNING:

    UPDATE jobs SET status='running', started_at=...
    WHERE id = (SELECT id FROM jobs WHERE status='pending'
                ORDER BY created_at, id LIMIT 1
                FOR UPDATE SKIP LOCKED)          -- только Postgres
    RETURNING id

На Postgres подзапрос блокирует строку и ПРОПУСКАЕТ уже заблокиро-
ванные конкурентами (SKIP LOCKED, буква плана): два воркера физически
не возьмут одну задачу. На SQLite FOR UPDATE не существует — там
одновременность держит сам однозапросный UPDATE (единственный писатель
в моменте), что и гоняет поведенческий тест.

Зависшая задача: running дольше 10 минут (процесс умер посреди) →
обратно в pending. done/failed НЕ возвращаются — повторный запуск
выполненной задачи это повторная отправка вебхуков.
"""

import datetime
import json
import logging
from collections.abc import Sequence

from sqlalchemy import func, or_, select, text, update

from app.models import Job

STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_FAILED = "failed"

HUNG_TIMEOUT = 600.0  # 10 минут (план 4.3): running дольше — зависла

# Канал Postgres LISTEN/NOTIFY: web — другой процесс, будильник воркера
# (`asyncio.Event`) ему не достать. Воркер слушает канал и будит быструю
# дорожку; без уведомления задачу подберёт тик (страховка).
JOBS_CHANNEL = "teleton_jobs"

logger = logging.getLogger(__name__)

Kinds = str | Sequence[str] | None


def _kind_filter(kind: Kinds):
    if kind is None:
        return None
    if isinstance(kind, str):
        return Job.kind == kind
    return Job.kind.in_(list(kind))


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


async def enqueue_job(
    db, *, user_id: int, kind: str, payload: dict | None = None
) -> Job:
    """Пишет строку в очередь (ручной запуск из UI)."""
    job = Job(
        user_id=user_id,
        kind=kind,
        payload_json=json.dumps(payload or {}, ensure_ascii=False),
    )
    db.add(job)
    await db.commit()
    return job


def claim_statement(dialect_name: str, now: datetime.datetime, *, kind: Kinds = None):
    """Атомарный захват старейшей pending-задачи: один UPDATE.

    Возвращает id ровно одной строки ИЛИ ничего — конкурент, забравший
    строку раньше, невидим (SKIP LOCKED на Postgres; на SQLite UPDATE
    единственного писателя в моменте добивается того же).

    `kind` сужает захват одним видом (быстрая дорожка Комментатора, 15.8б).
    Механизм тот же — тот же UPDATE по статусу: тик, берущий любой вид, и
    дорожка, берущая только свой, одну строку взять не могут.
    """
    conditions = [
        Job.status == STATUS_PENDING,
        or_(Job.retry_after.is_(None), Job.retry_after <= now),
    ]
    narrow = _kind_filter(kind)
    if narrow is not None:
        conditions.append(narrow)
    subquery = (
        select(Job.id).where(*conditions).order_by(Job.created_at, Job.id).limit(1)
    )
    if dialect_name == "postgresql":
        subquery = subquery.with_for_update(skip_locked=True)
    return (
        update(Job)
        .where(Job.id == subquery.scalar_subquery())
        .values(status=STATUS_RUNNING, started_at=now)
        .returning(Job.id)
    )


async def claim_next_job(
    db, *, now: datetime.datetime | None = None, kind: Kinds = None
):
    """Забрать одну задачу из очереди (вызывает воркер) — или None.
    `kind` — только этот вид или эти виды (см. `claim_statement`)."""
    now = now or _utcnow()
    result = await db.execute(claim_statement(db.bind.dialect.name, now, kind=kind))
    job_id = result.scalar_one_or_none()
    await db.commit()
    if job_id is None:
        return None
    return await db.get(Job, job_id)


async def next_due(db, *, kind: Kinds) -> datetime.datetime | None:
    """Ближайший `retry_after` отложенных pending-задач вида — или None.

    По нему быстрая дорожка (15.8б) ставит себе будильник: отложенная
    стадия выполняется в свой срок, а не на следующем тике.
    """
    due = await db.scalar(
        select(func.min(Job.retry_after)).where(
            Job.status == STATUS_PENDING,
            _kind_filter(kind) if kind is not None else Job.kind.is_not(None),
            Job.retry_after.is_not(None),
        )
    )
    await db.commit()
    if due is not None and due.tzinfo is None:
        # SQLite отдаёт время без зоны, Postgres — с ней
        due = due.replace(tzinfo=datetime.timezone.utc)
    return due


async def notify_workers(db, kind: str) -> None:
    """Разбудить воркер: в очереди задача `kind` (web → worker, 15.9).

    Только Postgres (NOTIFY доставляется при коммите); на SQLite будить
    некого — там один процесс. Сбой уведомления задачу не отменяет: её
    подберёт тик.
    """
    if db.bind.dialect.name != "postgresql":
        return
    try:
        await db.execute(
            text("SELECT pg_notify(:channel, :kind)"),
            {"channel": JOBS_CHANNEL, "kind": kind},
        )
        await db.commit()
    except Exception as exc:  # noqa: BLE001 — страховка — тик
        await db.rollback()
        logger.warning("уведомление воркеру не ушло: %s", type(exc).__name__)


async def requeue_hung_jobs(
    db, *, now: datetime.datetime | None = None, timeout: float = HUNG_TIMEOUT
) -> int:
    """Вернуть зависшие running (started_at старше timeout) в pending.
    Возвращает количество возвращённых; done/failed не трогает."""
    now = now or _utcnow()
    stale_before = now - datetime.timedelta(seconds=timeout)
    result = await db.execute(
        update(Job)
        .where(Job.status == STATUS_RUNNING, Job.started_at < stale_before)
        .values(status=STATUS_PENDING, started_at=None)
    )
    requeued = result.rowcount
    await db.commit()
    return requeued


async def finish_job(db, job: Job) -> None:
    """Успешное завершение (вызывает воркер)."""
    job.status = STATUS_DONE
    job.finished_at = _utcnow()
    await db.commit()


async def fail_job(db, job: Job, *, error: str) -> None:
    """Падение задачи: failed + текст ошибки (диагностика в UI)."""
    job.status = STATUS_FAILED
    job.finished_at = _utcnow()
    job.error = error
    await db.commit()
