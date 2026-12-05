"""Быстрая дорожка Комментатора (задача 15.8б).

Слушатель (15.7) получает пост за секунду, но очередь разбирает тик раз в
30 с, и отложенная стадия (задержка «от–до») тоже ждёт тика. Первые
комментарии видят все — поэтому `comment_post` разбирает отдельная корутина
воркера, которую будит слушатель и таймер `retry_after`, а не тик.

Что держит тест:

1. задача, поставленная слушателем, выполнена без тика;
2. отложенная стадия выполняется по своему сроку без тика;
3. тик и дорожка не выполняют одну задачу дважды;
4. задачи других видов дорожка не трогает;
5. исключение не убивает дорожку — следующая задача выполняется;
6. не лидер — дорожка не работает.

Граница с Telegram и моделью — двойники из теста 15.8; очередь, захват,
конвейер и журналы — настоящие (SQLite).
"""

import asyncio
import datetime
import json

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models import Job
from tests.test_176_commenter_pipeline import (
    CHAT,
    WRITTEN,
    FakeClient,
    Gateway,
    Writer,
    _seed,
)

pytestmark = pytest.mark.asyncio

# Сколько тест ждёт исхода. Дорожка обязана уложиться в секунды; тик в
# тестах не наступает вовсе (интервал час) — успеть мог только не-тик.
WAIT = 5.0


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


class Post:
    """Пост канала, как его отдаёт событие NewMessage."""

    def __init__(self, post_id: int, text: str = "Пост о сроках релиза"):
        self.id = post_id
        self.post = True
        self.fwd_from = None
        self.message = text
        self.date = _now() - datetime.timedelta(seconds=2)


class Ticks:
    """Подставной тик: считает вызовы и ничего не делает."""

    def __init__(self):
        self.calls = 0

    async def __call__(self):
        self.calls += 1


def _worker(db_engine, client=None):
    from app.worker import Worker

    worker = Worker(
        pool=None,
        sessionmaker=async_sessionmaker(db_engine, expire_on_commit=False),
        telegram=Gateway(client or FakeClient()),
        tick_interval=3600.0,
    )
    worker.commenter.decisions = _none
    worker.commenter.alert = _none
    worker.commenter.notify = _none
    return worker


async def _none(*args, **kwargs):
    return None


def _lane(worker):
    lane = getattr(worker, "run_comment_lane", None)
    assert lane is not None, "у воркера нет быстрой дорожки run_comment_lane (15.8б)"
    return lane


async def _statuses(db_engine) -> dict[int, str]:
    maker = async_sessionmaker(db_engine, expire_on_commit=False)
    async with maker() as db:
        return {job.id: job.status for job in await db.scalars(select(Job))}


async def _until(predicate, timeout: float = WAIT) -> bool:
    """Дождаться условия, опрашивая его; False — не дождались."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.05)
    return False


def _all_done(db_engine, count: int):
    async def check() -> bool:
        statuses = await _statuses(db_engine)
        return len(statuses) == count and all(
            status in ("done", "failed") for status in statuses.values()
        )

    return check


async def _stop(worker, task):
    worker.request_stop()
    try:
        await asyncio.wait_for(task, timeout=WAIT)
    except TimeoutError:
        task.cancel()
        raise AssertionError("воркер не остановился по request_stop") from None


@pytest.fixture
def writer(monkeypatch):
    """Автор подменяется там, где конвейер его берёт: дорожка запускается
    из run() и подставить его аргументом нельзя."""
    author = Writer()
    monkeypatch.setattr(
        "app.services.commenter_pipeline.llm_caller_for",
        lambda *args, **kwargs: author,
    )
    return author


# --------------------------------------------------------------------------
# 1. Пост от слушателя — комментарий без тика
# --------------------------------------------------------------------------


async def test_listener_job_runs_before_the_next_tick(
    _env, db, db_engine, user, writer, monkeypatch
):
    beats = []

    async def beat(*args, **kwargs):
        beats.append(1)

    # Отметка живости — только от тика (10.2): живая дорожка не должна
    # прятать вставший тик.
    monkeypatch.setattr("app.worker.record_heartbeat", beat)
    await _seed(db, user)
    client = FakeClient()
    worker = _worker(db_engine, client)
    _lane(worker)
    ticks = Ticks()
    worker._tick = ticks
    task = asyncio.create_task(worker.run())
    try:
        await asyncio.sleep(0.1)  # стартовый тик прошёл, следующий через час
        started = asyncio.get_running_loop().time()
        queued = await worker.listener.on_message(user.id, CHAT, Post(42))
        assert queued == 1

        async def sent() -> bool:
            return bool(client.sent)

        assert await _until(sent), "комментарий не отправлен без тика"
        elapsed = asyncio.get_running_loop().time() - started
        assert elapsed < 2.0, f"задача стартовала через {elapsed:.2f} с"
        assert [m["text"] for m in client.sent] == [WRITTEN]
        assert ticks.calls == 1, "задачу выполнил тик, а не дорожка"
        assert list((await _statuses(db_engine)).values()) == ["done"]
        assert not beats, "дорожка ставит отметку живости вместо тика"
    finally:
        await _stop(worker, task)


# --------------------------------------------------------------------------
# 2. Отложенная стадия — по сроку, а не по тику
# --------------------------------------------------------------------------


async def test_deferred_stage_runs_at_its_deadline_without_a_tick(
    _env, db, db_engine, user, writer
):
    await _seed(db, user, delay_min_seconds=1, delay_max_seconds=1)
    client = FakeClient()
    worker = _worker(db_engine, client)
    _lane(worker)
    ticks = Ticks()
    worker._tick = ticks
    task = asyncio.create_task(worker.run())
    try:
        await asyncio.sleep(0.1)
        await worker.listener.on_message(user.id, CHAT, Post(42))

        async def deferred() -> bool:
            maker = async_sessionmaker(db_engine, expire_on_commit=False)
            async with maker() as session:
                job = (await session.scalars(select(Job))).first()
                return job is not None and job.retry_after is not None

        assert await _until(deferred), "задача не отложена на задержку"
        assert not client.sent, "задержка не выдержана"
        deferred_at = asyncio.get_running_loop().time()

        async def sent() -> bool:
            return bool(client.sent)

        assert await _until(sent), "отложенная стадия не выполнена без тика"
        late = asyncio.get_running_loop().time() - deferred_at
        assert late < 2.5, f"отложенная стадия выполнена через {late:.2f} с"
        assert [m["text"] for m in client.sent] == [WRITTEN]
        assert ticks.calls == 1, "отложенную стадию выполнил тик"
    finally:
        await _stop(worker, task)


# --------------------------------------------------------------------------
# 3. Тик и дорожка не выполняют одну задачу дважды
# --------------------------------------------------------------------------


async def test_claim_by_kind_never_hands_one_job_to_two_takers(
    _env, db, db_engine, user
):
    from app.services.jobs import claim_next_job, enqueue_job

    await enqueue_job(db, user_id=user.id, kind="comment_post", payload={})
    maker = async_sessionmaker(db_engine, expire_on_commit=False)

    async def lane():
        async with maker() as session:
            try:
                return await claim_next_job(session, kind="comment_post")
            except TypeError:
                raise AssertionError(
                    "claim_next_job не умеет захватывать по виду задачи"
                ) from None

    async def tick():
        async with maker() as session:
            return await claim_next_job(session)

    taken = [job for job in await asyncio.gather(lane(), tick()) if job is not None]
    assert len(taken) == 1, f"одну задачу взяли {len(taken)} раза"


async def test_tick_and_lane_racing_run_each_job_once(
    _env, db, db_engine, user, writer
):
    source, _, _ = await _seed(db, user)
    client = FakeClient()
    worker = _worker(db_engine, client)
    lane = _lane(worker)
    from app.services.jobs import enqueue_job

    for post_id in (41, 42, 43):
        await enqueue_job(
            db,
            user_id=user.id,
            kind="comment_post",
            payload={
                "monitor_public_id": source.public_id,
                "channel_id": (await _channel_id(db, source)),
                "chat_id": CHAT,
                "post_id": post_id,
                "post_date": (_now() - datetime.timedelta(seconds=5)).isoformat(),
                "text": f"Пост {post_id}",
                "channel_username": "chan",
            },
        )
    worker._is_leader = True
    maker = async_sessionmaker(db_engine, expire_on_commit=False)
    lane_task = asyncio.create_task(lane())
    try:
        worker.wake_comment_lane()
        async with maker() as tick_db:
            await worker.run_jobs(tick_db)
        assert await _until(_all_done(db_engine, 3))
    finally:
        await _stop(worker, lane_task)

    assert len(writer.calls) == 3, f"автор вызван {len(writer.calls)} раз на 3 поста"
    assert len(client.sent) == 3, f"отправлено {len(client.sent)} на 3 поста"
    assert set((await _statuses(db_engine)).values()) == {"done"}


async def _channel_id(db, source) -> int:
    from app.models import MonitorChannel

    return (
        await db.scalars(
            select(MonitorChannel.id).where(MonitorChannel.monitor_id == source.id)
        )
    ).one()


# --------------------------------------------------------------------------
# 4. Чужие виды задач — тику
# --------------------------------------------------------------------------


async def test_lane_leaves_other_kinds_to_the_tick(_env, db, db_engine, user, writer):
    from app.services.jobs import enqueue_job

    await _seed(db, user)
    poll = await enqueue_job(
        db,
        user_id=user.id,
        kind="poll_monitor",
        payload={"monitor_public_id": "нет-такого"},
    )
    poll_id = poll.id
    client = FakeClient()
    worker = _worker(db_engine, client)
    _lane(worker)
    worker._tick = Ticks()
    task = asyncio.create_task(worker.run())
    try:
        await asyncio.sleep(0.1)
        await worker.listener.on_message(user.id, CHAT, Post(42))

        async def sent() -> bool:
            return bool(client.sent)

        assert await _until(sent)
        await asyncio.sleep(0.2)
    finally:
        await _stop(worker, task)

    maker = async_sessionmaker(db_engine, expire_on_commit=False)
    async with maker() as session:
        stored = await session.get(Job, poll_id)
        assert stored.status == "pending", "дорожка взяла задачу чужого вида"
        assert stored.started_at is None


# --------------------------------------------------------------------------
# 5. Исключение не убивает дорожку
# --------------------------------------------------------------------------


async def test_pipeline_error_does_not_kill_the_lane(_env, db, db_engine, user, writer):
    await _seed(db, user)
    client = FakeClient()
    worker = _worker(db_engine, client)
    _lane(worker)
    worker._tick = Ticks()
    real = worker.commenter.run
    calls = []

    async def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("конвейер упал")
        return await real(*args, **kwargs)

    worker.commenter.run = flaky
    task = asyncio.create_task(worker.run())
    try:
        await asyncio.sleep(0.1)
        await worker.listener.on_message(user.id, CHAT, Post(41))
        assert await _until(_all_done(db_engine, 1))
        await worker.listener.on_message(user.id, CHAT, Post(42))
        assert await _until(_all_done(db_engine, 2)), (
            "после исключения дорожка не взяла следующую задачу"
        )
        assert not task.done(), "исключение в конвейере уронило воркер"
    finally:
        await _stop(worker, task)

    assert sorted((await _statuses(db_engine)).values()) == ["done", "failed"]
    assert [m["text"] for m in client.sent] == [WRITTEN]


async def test_lane_survives_a_failing_pass(
    _env, db, db_engine, user, writer, monkeypatch
):
    """Сбой вне задачи (база недоступна при захвате) — дорожка ждёт и
    пробует снова, а не умирает."""
    import app.worker as worker_module

    await _seed(db, user)
    client = FakeClient()
    worker = _worker(db_engine, client)
    _lane(worker)
    worker._tick = Ticks()
    monkeypatch.setattr(worker_module, "LANE_RETRY_INTERVAL", 0.05, raising=False)
    real_claim = worker_module.claim_next_job
    failures = []

    async def broken_once(*args, **kwargs):
        if not failures:
            failures.append(1)
            raise ConnectionError("база недоступна")
        return await real_claim(*args, **kwargs)

    monkeypatch.setattr(worker_module, "claim_next_job", broken_once)
    task = asyncio.create_task(worker.run())
    try:
        await asyncio.sleep(0.1)
        await worker.listener.on_message(user.id, CHAT, Post(42))

        async def sent() -> bool:
            return bool(client.sent)

        assert await _until(sent), "после сбоя прохода дорожка не ожила"
        assert failures, "сбой не случился — тест ничего не проверил"
    finally:
        await _stop(worker, task)


# --------------------------------------------------------------------------
# 6. Не лидер — дорожка молчит
# --------------------------------------------------------------------------


async def test_standby_worker_lane_does_nothing(_env, db, db_engine, user, writer):
    await _seed(db, user)
    client = FakeClient()
    worker = _worker(db_engine, client)
    _lane(worker)
    ticks = Ticks()
    worker._tick = ticks

    async def not_leader():
        return False

    worker._leadership = not_leader
    task = asyncio.create_task(worker.run())
    try:
        await asyncio.sleep(0.1)
        # Слушатель у не-лидера не поднимается; задача от бывшего лидера
        # (или поставленная руками) всё равно не должна уйти отсюда.
        await worker.listener.on_message(user.id, CHAT, Post(42))
        worker.wake_comment_lane()
        await asyncio.sleep(1.0)
    finally:
        await _stop(worker, task)

    assert not client.sent, "не-лидер отправил комментарий"
    assert not writer.calls, "не-лидер вызвал автора"
    assert list((await _statuses(db_engine)).values()) == ["pending"]
    assert ticks.calls == 0


# --------------------------------------------------------------------------
# Заодно: payload очереди — тот же формат, что у тика
# --------------------------------------------------------------------------


async def test_deferred_job_keeps_its_continuation_payload(
    _env, db, db_engine, user, writer
):
    """Отложенную дорожкой задачу обязан суметь доделать тик: шаг
    продолжения лежит в payload, как при отложении тиком."""
    await _seed(db, user, delay_min_seconds=30, delay_max_seconds=30)
    worker = _worker(db_engine)
    lane = _lane(worker)
    worker._is_leader = True
    await worker.listener.on_message(user.id, CHAT, Post(42))
    lane_task = asyncio.create_task(lane())
    try:
        worker.wake_comment_lane()

        async def deferred() -> bool:
            maker = async_sessionmaker(db_engine, expire_on_commit=False)
            async with maker() as session:
                job = (await session.scalars(select(Job))).first()
                return job is not None and job.retry_after is not None

        assert await _until(deferred)
    finally:
        await _stop(worker, lane_task)
    maker = async_sessionmaker(db_engine, expire_on_commit=False)
    async with maker() as session:
        job = (await session.scalars(select(Job))).one()
        assert job.status == "pending"
        assert json.loads(job.payload_json).get("stage")
