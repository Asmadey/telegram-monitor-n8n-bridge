"""Воркер — отдельный процесс-владелец долгоживущих Telethon-клиентов
(задача 4.1 PLAN.md) и единственный исполнитель работы.

Разделение ответственности (проблема server.py:37 — глобальный синглтон
client: второй процесс на одном auth-key → AUTH_KEY_DUPLICATED):

| процесс | делает                                     | Telethon                       |
|---------|--------------------------------------------|--------------------------------|
| web     | HTTP, логин, вход в Telegram (3.3)          | короткоживущий клиент на запрос |
| worker  | очередь, опрос каналов, доставка, очистка   | пул долгоживущих (3.5)          |

Оба процесса — из одного Docker-образа, разные команды: web — uvicorn
app.main:app, воркер — python -m app.worker.

Жизненный цикл: request_stop() (SIGTERM/SIGINT) → цикл выходит, пул
закрывает ВСЕХ клиентов — телеметрия «упал, оставив чужие сессии
подключёнными» хуже, чем «не работал». Упавший тик не роняет процесс
(порт except-ветки background_monitor_worker, server.py:616).

**Тик — четыре шага, в этом порядке:**

1. вернуть в очередь задачи, брошенные умершим процессом;
2. разобрать очередь `jobs` (ручной запуск из интерфейса);
3. опросить мониторы, у которых истёк интервал;
4. автоочистка — не чаще раза в сутки на пользователя.

**Тенантность.** Задача берётся из очереди БЕЗ фильтра по `user_id` —
воркер обслуживает всех. Всё дальнейшее идёт по `user_id` ИЗ СТРОКИ
ЗАДАЧИ: это единственное место в проекте, где владелец данных приходит не
из сессии пользователя, и ошибка здесь означает чужие посты в чужом
вебхуке. Поэтому монитор ищется по паре (user_id, public_id), а не по
одному public_id — он уникален только в пределах пользователя.

Граница с Telegram — `TelegramGateway`: в тестах он заменяется двойником
целиком, всё остальное гоняется по-настоящему.
"""

import asyncio
import datetime
import json
import logging
import signal
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db import TenantRepo, get_sessionmaker
from app.models import (
    FeedItem,
    Integration,
    Job,
    Monitor,
    MonitorChannel,
    SentMessage,
    TelegramAccount,
    WorkerHeartbeat,
)
from app.security.crypto import key_fingerprint, validate_encryption_key
from app.security.log_redaction import install_log_redaction
from app.services.alerts import alert_owner
from app.services.channels import (
    CHECK_DUPLICATE,
    CHECK_ERROR,
    CHECK_NO_ACCESS,
    CHECK_NO_POSTS,
    CHECK_NOT_FOUND,
    CHECK_OK,
    CHECK_PROBE_LIMIT,
    clean_target,
    commenter_verdict,
    describe_entity,
    entity_name,
    interlocutor_verdict,
    is_group,
)
from app.services.cleanup import purge_older_than
from app.services.commenter_bot import KIND_BOT_ACTION, CommenterBot, expire_stale
from app.services.commenter_listener import (
    KIND_COMMENT_POST,
    KIND_COMMENT_REPLY,
)
from app.services.commenter_pipeline import CommenterPipeline
from app.services.commenter_replies import ReplyPipeline
from app.services.dedup import filter_new
from app.services.dispatch import dispatch, store_avatar
from app.services.findings import (
    CHANNEL_CONTRACT,
    merge_findings,
    parse_findings,
    render_findings,
    response_schema,
)
from app.services.interlocutor import KIND_INTERLOCUTOR_MESSAGE, scrub_payload
from app.services.interlocutor_listener import InterlocutorListener
from app.services.interlocutor_pipeline import InterlocutorPipeline
from app.services.jobs import (
    JOBS_CHANNEL,
    claim_next_job,
    fail_job,
    finish_job,
    next_due,
    requeue_hung_jobs,
)
from app.services.journal import add_log, redact
from app.services.llm import (
    channel_tokens_used,
    process_messages_batch_with_llm,
)
from app.services.ops import WORKER_NAME, WORKER_STALE_AFTER, record_heartbeat
from app.services.stopwords import parse_stop_words, split_by_stop_words
from app.services.tg_gateway import TelegramGateway
from app.services.tg_pool import TelegramClientPool, flood_guarded_call

logger = logging.getLogger(__name__)

# между тиками (порт background_monitor_worker: там 30 секунд)
TICK_INTERVAL = 30.0

# Потолок задач за тик. Без него один пользователь, поставивший сотню
# ручных запусков, откладывает расписание всех остальных на неопределённое
# время: очередь разбирается до дна раньше, чем цикл дойдёт до шага 3.
MAX_JOBS_PER_TICK = 20

# Тайм-ауты внешних вызовов (11.0). У HTTP-клиента OpenRouter тайм-аут свой
# (45 с в llm.py), у MTProto не было никакого: вызов Telethon, который не
# возвращается, останавливал тик целиком — а с ним очередь, расписание и
# очистку, то есть всех пользователей сразу.
TELEGRAM_TIMEOUT = 60.0

# Потолок на один разбор модели. У HTTP-клиента OpenRouter свой (45 с), но
# durable-режим режет длинный текст на несколько запросов подряд.
LLM_TIMEOUT = 120.0

# Потолок на СВЕДЕНИЕ, и он намеренно больше. Разбор канала читает посты и
# отвечает данными; сведение пишет итоговое сообщение, и его длина растёт с
# числом находок, а не с числом постов. Одно число на два разных шага и было
# ошибкой: 15 сентября источник из восьми каналов не уложился в 120 с, и в
# бота ушли сырые вердикты вместо оформленного ответа.
#
# Выводится из окна устаревания воркера, а не назначается на глаз: отметка о
# жизни ставится МЕЖДУ единицами работы (см. `_beat`), поэтому вызов длиннее
# окна сделал бы работающего воркера мёртвым на вид — и тревога 13.3 соврала
# бы о простое, которого не было.
REDUCE_TIMEOUT = WORKER_STALE_AFTER - 10.0

# Столько прогонов подряд канал может не разбираться, прежде чем он будет
# отключён: мёртвый канал не должен вечно тратить время прогона.
MAX_CHANNEL_FAILURES = 5

# Столько раз батч источника пробует разобраться, прежде чем доставить то,
# что собрано. Без потолка один навсегда сломанный канал держал бы источник
# вечно; без повторов вообще — посты канала, упавшего на модели, пропали бы
# совсем: они уже зарезервированы дедупликацией.
MAX_BATCH_ATTEMPTS = 3

# Потолок на единицы работы в одном тике. Без него тик длится столько,
# сколько дают внешние сервисы.
TICK_BUDGET = 240.0


def _raw_verdicts(verdicts: list[dict]) -> str:
    """Находки без оформления — и честная строка о том, что это они.

    Строку пишет система, а не модель: модель её и не увидит — оформление
    как раз не состоялось. Предупреждение идёт ПЕРВЫМ: поставленное после
    находок, оно читается уже пролистав их (тот же урок, что в 13.1).
    """
    body = "\n\n".join(
        f"{item.get('chat_title')}: {item['verdict']}" for item in verdicts
    )
    return f"⚠️ Оформление не удалось — ниже находки в сыром виде.\n\n{body}"


class StepTimeout(TimeoutError):
    """Внешний вызов не ответил за отведённое время.

    Подкласс TimeoutError, а не своя иерархия: перехватывающий код не
    обязан знать это имя, а `_reason` покажет и тип, и что именно молчало.
    """


def _recoverable(exc: BaseException) -> bool:
    """Переживёт ли отказ повтор (13.11).

    Молчание модели и сбой провайдера — да: батч возвращается в очередь,
    уже разобранные каналы при повторе не переспрашиваются. Тайм-аут
    попал сюда не сразу: он подкласс `TimeoutError`, мимо ветки
    `RuntimeError`, и канал хоронился с первой же попытки — вместе с
    постами, которые дедупликация уже зарезервировала.

    Отсутствие ключа — нет: это про весь источник, и следующая попытка
    упрётся в то же самое. Испорченный ответ — тоже нет: повтор его не
    вылечит, а попытки потратит. (Исчерпанного месячного бюджета больше
    нет: общий потолок снят задачей 13.19.)
    """
    if isinstance(exc, RuntimeError) and "LLM enabled without API key" in str(exc):
        return False
    return isinstance(exc, (RuntimeError, TimeoutError))


async def _within(awaitable, seconds: float, what: str):
    """Выполнить внешний вызов с потолком по времени.

    Без потолка вызов Telethon, который не возвращается, останавливает тик
    целиком — очередь, расписание и очистку, то есть всех пользователей
    сразу (найдено на проде 9 сентября).
    """
    # asyncio.timeout, а не wait_for: у него есть expired(), и по нему видно,
    # ЧЕЙ это тайм-аут. wait_for отдаёт TimeoutError и когда истекло наше
    # время, и когда сам вызов упал по своему тайм-ауту, — подменять второе
    # на «тайм-аут 60 с» значит врать о причине (поймано тестом 9.11,
    # который подаёт asyncio.TimeoutError как отказ сети).
    guard = asyncio.timeout(seconds)
    try:
        async with guard:
            return await awaitable
    except TimeoutError:
        if guard.expired():
            raise StepTimeout(f"тайм-аут {seconds:g} с: {what}") from None
        raise


# автоочистка — раз в сутки (порт server.py:527)
CLEANUP_INTERVAL = 86400.0

# длина текста ошибки в jobs.error: колонка видна в интерфейсе
MAX_ERROR_CHARS = 1000

KIND_POLL = "poll_monitor"
KIND_REANALYZE = "reanalyze_feed_item"
KIND_BATCH = "process_batch"
KIND_CHECK = "check_source"
# Событие журнала: у проверки своя история отказов, и искать её человек
# будет не среди опросов.
EVENT_CHECK = "SOURCE_CHECK"
# Причина проверки — в колонку на 512; режется с запасом.
MAX_CHECK_DETAIL = 480
RETRY_SECONDS = 60
LEADER_RETRY_INTERVAL = 5.0

# Быстрая дорожка Комментатора (15.8б). Проход упал целиком (база
# недоступна) — пауза перед повтором, а не горячий цикл.
LANE_RETRY_INTERVAL = 5.0
# Потолок задач за проход: дальше — новый проход с пересчётом будильника,
# а не бесконечный цикл в одной сессии.
LANE_MAX_JOBS = 20
# Будильник ставится чуть позже срока: срок сравнивает база, и проснуться
# на волосок раньше — значит пустой проход и второй будильник.
LANE_WAKE_SLACK = 0.05
# Нижняя граница сна между проходами: срок уже наступил, а захват пуст
# (задачу забрал тик) — без неё дорожка крутилась бы вхолостую.
LANE_MIN_WAIT = 0.1
# Что берёт дорожка: посты Комментатора и нажатия кнопок бота (15.9) — оба
# ждёт человек. Исполняются под одним замком: «Отправить» публикует от того
# же аккаунта и проходит тот же суточный лимит 15.4.
# Собеседник (15.37) — тот же замок: пишет от того же аккаунта.
LANE_KINDS = (
    KIND_COMMENT_POST,
    KIND_COMMENT_REPLY,
    KIND_BOT_ACTION,
    KIND_INTERLOCUTOR_MESSAGE,
)


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


# Хвосты, которые SQLAlchemy приписывает к тексту исключения: сам запрос,
# его параметры и ссылка на документацию. Владельцу они не говорят ничего
# (2026-09-13: вместо причины он увидел четыре строки SQL с подстановками),
# а параметры — это ещё и содержимое строк таблицы в журнале.
_NOISE = ("\n[SQL:", " [SQL:", "\n[parameters:", "(Background on this error")


def _reason(exc: BaseException) -> str:
    """Тип и причина исключения ОДНОЙ строкой.

    Тип обязателен: самые частые сетевые отказы (`ConnectionError`,
    `asyncio.TimeoutError`) приходят без сообщения, и запись без типа
    сообщает ровно ничего — а логи процесса пользователю недоступны.

    Хвост с запросом и параметрами обрезается: запись в журнале должна
    называть причину, а не пересказывать оператору содержимое таблицы.
    """
    text = str(exc).strip()
    for mark in _NOISE:
        head = text.split(mark, 1)[0].strip()
        if head:
            text = head
    text = " ".join(text.split())
    name = type(exc).__name__
    return f"{name}: {text}" if text else name


def _aware(value: datetime.datetime | None) -> datetime.datetime | None:
    """Привести время из БД к aware.

    SQLite возвращает datetime БЕЗ tzinfo, Postgres — с ним. Арифметика
    naive и aware бросает TypeError, то есть один и тот же код падал бы
    только в одной из двух сред — ровно тот класс расхождений, который
    ловится не тестами, а инцидентом в проде.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


def _retry_deadline(exc: Exception) -> datetime.datetime:
    deadline = getattr(exc, "retry_after", None)
    if isinstance(deadline, datetime.datetime):
        return _aware(deadline) or deadline
    return _utcnow() + datetime.timedelta(seconds=RETRY_SECONDS)


def _commenter_switch(spec: dict, status: str) -> bool | None:
    """Что проверка делает с выключателем канала Комментатора (15.6).

    - не прошла по существу — выключить: канал не работает, и это видно;
    - не удалась сама (`error`: сеть, тайм-аут) — не трогать: сбой проверки
      не повод гасить рабочий канал;
    - прошла — включить, НО только если прошлая проверка не была успешной.
      Выключенный после успеха канал выключил человек, и перепроверка не
      вправе включать его за него. Новый канал (NULL) и канал после отказа
      выключила проверка — она же и включает.
    """
    if status == CHECK_ERROR:
        return None
    if status != CHECK_OK:
        return False
    return None if spec.get("was_ok") else True


class JobDeferred(Exception):
    """Задача из очереди не может выполниться раньше внешнего срока
    (FloodWait, отсрочка провайдера) — она откладывается, а не падает."""

    def __init__(self, retry_after: datetime.datetime):
        super().__init__("job deferred")
        self.retry_after = retry_after


class Worker:
    """Цикл воркера. Тик по умолчанию — реальная работа; `tick`
    инъектируется тестами жизненного цикла (4.1)."""

    def __init__(
        self,
        *,
        pool: TelegramClientPool | None = None,
        tick=None,
        tick_interval: float = TICK_INTERVAL,
        sessionmaker=None,
        telegram=None,
        dispatcher=None,
    ):
        self.pool = pool if pool is not None else TelegramClientPool()
        self._tick = tick if tick is not None else self._default_tick
        # Перерыв в работе случается один раз на запуск процесса, а тиков
        # после него — сотни. Флаг держит тревогу однократной.
        self._downtime_reported = False
        self._tick_interval = tick_interval
        # сессиймейкер разрешается лениво: Worker() строится и там, где
        # DATABASE_URL ещё не задан (тест 4.1 на тип пула)
        self._sessionmaker = sessionmaker
        self.telegram = telegram if telegram is not None else TelegramGateway(self.pool)
        self._dispatch = dispatcher if dispatcher is not None else dispatch
        self.llm = process_messages_batch_with_llm
        self._stop = asyncio.Event()
        self._leadership: Callable[[], Awaitable[bool]] | None = None
        # Быстрая дорожка `comment_post` (15.8б): будильник, флаг лидерства,
        # который выставляет цикл (своё соединение блокировки дорожка не
        # трогает — оно одно и занято циклом), и замок исполнения. Дорожка
        # живёт только при настоящем тике: подставной тик — это тест
        # жизненного цикла, и работу там ведёт сам тест.
        self._urgent = asyncio.Event()
        self._is_leader = False
        self._fast_lane = tick is None
        self._comment_lock = asyncio.Lock()
        # Слушатель Комментатора (15.7) и групп Собеседника (15.36): один
        # обработчик на аккаунт. Сессиймейкер — лениво, как у тика:
        # обработчику нужна СВОЯ сессия, а не сессия тика.
        self.listener = InterlocutorListener(
            pool=self.pool,
            telegram=self.telegram,
            sessionmaker=lambda: self._sessionmaker or get_sessionmaker(),
            resolve=self._resolve_channel,
            on_enqueued=self.wake_comment_lane,
        )
        # Конвейер `comment_post` (15.8); зависимости — атрибуты, тест их подменяет.
        self.commenter = CommenterPipeline()
        # Ответы на ответы (15.10): задача `comment_reply` от слушателя.
        self.replies = ReplyPipeline()
        # Кнопки бота подтверждения (15.9): задача `bot_action` от web.
        self.commenter_bot = CommenterBot()
        # Конвейер Собеседника (15.37): задача `interlocutor_message`.
        self.interlocutor = InterlocutorPipeline()

    def request_stop(self) -> None:
        """SIGTERM/SIGINT: цикл выходит после текущего тика."""
        self._stop.set()
        self._urgent.set()

    def wake_comment_lane(self) -> None:
        """Разбудить быструю дорожку: в очереди есть `comment_post`."""
        self._urgent.set()

    # ------------------------------------------------------------------
    # Тик
    # ------------------------------------------------------------------

    async def _default_tick(self) -> None:
        reaped = await self.pool.sweep_idle()
        if reaped:
            logger.info("щётка отключила %d клиентов по простою", reaped)

        maker = self._sessionmaker or get_sessionmaker()
        async with maker() as db:
            # Простой считается ДО отметки: своя свежая отметка стёрла бы
            # разрыв, о котором и надо сообщить. Один раз на процесс —
            # перерыв случился один, а тиков после него будет много.
            if not self._downtime_reported:
                self._downtime_reported = True
                try:
                    await self.report_downtime(db)
                except Exception as exc:  # noqa: BLE001 — тревога не стоит тика
                    logger.warning(
                        "сообщить о простое не удалось: %s", redact(_reason(exc))
                    )
            # Отметка живости — первым делом в тике (10.2): по ней снаружи
            # видно, что воркер не просто запущен, а доходит до работы.
            # leader=True не допущение: цикл вызывает тик только после
            # успешной проверки лидерства (или когда её нет вовсе — один
            # процесс). Отметиться, не будучи лидером, здесь нельзя.
            await record_heartbeat(
                db, WORKER_NAME, leader=True, fingerprint=key_fingerprint()
            )
            await requeue_hung_jobs(db)
            # Сверка слушателей — до очереди: догон ставит `comment_post`, и
            # они разбираются в этом же тике. Только лидер: тик вызывается
            # лишь после проверки лидерства.
            try:
                await self.listener.reconcile(db)
            except Exception as exc:  # noqa: BLE001 — слушатель не стоит тика
                await db.rollback()
                logger.warning("сверка слушателей упала: %s", redact(_reason(exc)))
            await self.run_jobs(db)
            await self.run_schedule(db)
            await self.run_expiry(db)
            await self.run_cleanup(db)

    # ------------------------------------------------------------------
    # 1–2. Очередь
    # ------------------------------------------------------------------

    async def run_jobs(self, db, **senders) -> int:
        """Разобрать очередь. Падение задачи — failed и следующая: один
        сломанный канал не останавливает остальных пользователей."""
        done = 0
        deadline = asyncio.get_running_loop().time() + TICK_BUDGET
        for _ in range(MAX_JOBS_PER_TICK):
            if self._out_of_budget(deadline):
                logger.info(
                    "бюджет тика исчерпан, очередь разбирается дальше в следующем тике"
                )
                break
            job = await claim_next_job(db)
            if job is None:
                break
            if await self._execute_job(db, job, **senders):
                done += 1
            await self._beat(db)
        return done

    async def _execute_job(self, db, job, **senders) -> bool:
        """Выполнить захваченную задачу и записать исход; True — выполнена.

        Общий путь тика и быстрой дорожки: отложение, повтор батча и падение
        пишутся одинаково, кто бы задачу ни взял.
        """
        # id и вид запоминаются ДО выполнения: rollback ниже обесценивает
        # (expire) ORM-объект, и любое обращение к его полю после отката
        # — это ленивая загрузка, то есть MissingGreenlet в async-сессии
        job_id, job_kind = job.id, job.kind
        try:
            if job_kind in LANE_KINDS:
                # Тик и дорожка — разные корутины, и задачи Комментатора у
                # них исполняются по одной: суточный лимит слоя 15.4 —
                # проверка перед отправкой, и две параллельные отправки
                # одного аккаунта прошли бы её обе.
                async with self._comment_lock:
                    await self._run_job(db, job, **senders)
            else:
                await self._run_job(db, job, **senders)
        except JobDeferred as deferred:
            await db.rollback()
            stale = await db.get(Job, job_id)
            if stale is not None:
                stale.status = "pending"
                stale.started_at = None
                stale.finished_at = None
                stale.retry_after = deferred.retry_after
                stale.error = None
                await db.commit()
            if job_kind in LANE_KINDS:
                # дорожка пересчитает будильник — и когда отложил тик
                self.wake_comment_lane()
            return False
        except Exception as exc:  # noqa: BLE001 — очередь живёт дальше
            await db.rollback()
            stale = await db.get(Job, job_id)
            if stale is not None:
                # redact: текст исключения httpx несёт Authorization:
                # Bearer, а jobs.error виден в интерфейсе — второй сток
                # для секретов после журнала (4.6)
                if job_kind == KIND_BATCH:
                    stale.status = "pending"
                    stale.started_at = None
                    stale.attempts = (stale.attempts or 0) + 1
                    stale.retry_after = _retry_deadline(exc)
                    stale.error = redact(_reason(exc))[:MAX_ERROR_CHARS]
                    await db.commit()
                else:
                    await fail_job(
                        db, stale, error=redact(_reason(exc))[:MAX_ERROR_CHARS]
                    )
            logger.warning(
                "задача %s (%s) упала: %s", job_id, job_kind, redact(_reason(exc))
            )
            return False
        await finish_job(db, job)
        return True

    async def _run_job(self, db, job, **senders) -> None:
        try:
            payload = json.loads(job.payload_json or "{}")
        except ValueError as exc:
            raise ValueError(f"повреждённый payload задачи: {exc}") from exc

        if job.kind == KIND_BATCH:
            if payload.get("batch", {}).get("channels"):
                result = await self._run_source_batch(
                    db, job.user_id, payload, job=job, **senders
                )
            else:
                # Батч, поставленный до Фазы 11: один канал, плоский список
                result = await self._dispatch(
                    db,
                    job.user_id,
                    payload["batch"],
                    channel_prompt=payload.get("prompt"),
                    **senders,
                )
            if result.get("retry"):
                # Отказ доставки не считается выполненной работой — иначе
                # разобранный батч тихо теряется вместе с его постами.
                raise RuntimeError(
                    "Delivery temporarily failed; saved result awaits retry"
                )
        elif job.kind == KIND_POLL:
            # Владелец берётся из строки задачи — единственное место
            # проекта, где он не из сессии; фильтр всё равно ставит репозиторий.
            # public_id уникален только в пределах пользователя, поэтому один
            # он бы указал на чужой канал.
            monitor = (
                await db.scalars(
                    TenantRepo(db, job.user_id)
                    .query(Monitor)
                    .where(Monitor.public_id == payload.get("monitor_public_id"))
                )
            ).first()
            if monitor is None:
                raise LookupError("источник не найден у владельца задачи")
            # id — до опроса: внутри него бывает откат, и после него поле
            # ORM-объекта — это ленивая загрузка (MissingGreenlet)
            job_id = job.id
            monitor_id = monitor.id
            # Имя другое: у ветки батча `result` — словарь диспетчера, а
            # здесь исход опроса строкой. Одно имя на два типа mypy ловит
            # справедливо: читающему это тоже мешало бы.
            outcome = await self.poll_source(db, monitor, **senders)
            # Исход остаётся в задаче (13.26): «Запустить» без новых постов
            # молчало в боте, и человек решал, что сломался запуск, хотя в
            # журнале было честное «новых постов нет».
            stored = await db.get(Job, job_id)
            if stored is not None:
                stored.payload_json = json.dumps(
                    {**payload, "outcome": outcome}, ensure_ascii=False
                )
                await db.commit()
            await self._remember_outcome(db, monitor_id, outcome)
            if outcome == "flood_wait":
                account = (
                    await db.scalars(TenantRepo(db, job.user_id).query(TelegramAccount))
                ).first()
                retry_after = _aware(account.retry_after) if account else None
                raise JobDeferred(
                    retry_after
                    or (_utcnow() + datetime.timedelta(seconds=RETRY_SECONDS))
                )
        elif job.kind == KIND_REANALYZE:
            await self._reanalyze(db, job.user_id, payload.get("feed_item_id"))
        elif job.kind == KIND_CHECK:
            # Владелец — из строки задачи, как и у опроса: `public_id`
            # уникален только в пределах кабинета, и одного его хватило бы,
            # чтобы проверить чужой источник.
            source = (
                await db.scalars(
                    TenantRepo(db, job.user_id)
                    .query(Monitor)
                    .where(Monitor.public_id == payload.get("monitor_public_id"))
                )
            ).first()
            if source is None:
                raise LookupError("источник не найден у владельца задачи")
            await self.check_source(db, source)
        elif job.kind in (KIND_COMMENT_POST, KIND_COMMENT_REPLY):
            # Конвейер Комментатора (15.8) и ответов на ответы (15.10).
            # Задержка перед публикацией — не сон в тике, а отложенный
            # запуск: шаг продолжения ложится в payload задачи ДО JobDeferred
            # (обработчик откатывает сессию, а закоммиченное откат не трогает).
            job_id = job.id
            if job.kind == KIND_COMMENT_REPLY:
                step = await self.replies.run(
                    db,
                    job.user_id,
                    payload,
                    telegram=self.telegram,
                    llm_caller=senders.get("llm_caller"),
                )
            else:
                step = await self.commenter.run(
                    db,
                    job.user_id,
                    payload,
                    telegram=self.telegram,
                    resolve=self._resolve_channel,
                    llm_caller=senders.get("llm_caller"),
                )
            if step.defer_until is not None:
                stored = await db.get(Job, job_id)
                if stored is not None:
                    stored.payload_json = json.dumps(
                        step.payload or payload, ensure_ascii=False
                    )
                    await db.commit()
                raise JobDeferred(step.defer_until)
        elif job.kind == KIND_INTERLOCUTOR_MESSAGE:
            # Конвейер Собеседника (15.37). Текст человека и беседа в очереди
            # не задерживаются: после шага payload стирается до адреса
            # (`scrub_payload`) — нужное дальше лежит в строке журнала.
            job_id = job.id
            step = await self.interlocutor.run(
                db,
                job.user_id,
                payload,
                telegram=self.telegram,
                llm_caller=senders.get("llm_caller"),
            )
            stored = await db.get(Job, job_id)
            if stored is not None:
                stored.payload_json = json.dumps(
                    scrub_payload(step.payload or payload), ensure_ascii=False
                )
                await db.commit()
            if step.defer_until is not None:
                raise JobDeferred(step.defer_until)
        elif job.kind == KIND_BOT_ACTION:
            # Нажатие кнопки бота (15.9): web принял апдейт и поставил задачу,
            # отправляет воркер — MTProto-клиенты только здесь.
            job_id = job.id
            step = await self.commenter_bot.handle(
                db,
                job.user_id,
                payload,
                telegram=self.telegram,
                resolve=self._resolve_channel,
                llm_caller=senders.get("llm_caller"),
            )
            if step.defer_until is not None:
                raise JobDeferred(step.defer_until)
        else:
            raise ValueError(f"неизвестный вид задачи: {job.kind}")

    async def _run_source_batch(
        self, db, user_id: int, payload: dict, job=None, deliver=True, **senders
    ) -> dict:
        """Разбор по каналам, затем сведение (конвейер 11.4).

        **Разборы идут последовательно, а не параллельно** — и это
        сознательное отступление от плана. `AsyncSession` не рассчитан на
        одновременные операции, а разбор ведёт учёт израсходованных
        токенов, то есть работает с той же сессией. Параллельность здесь
        дала бы гонку в базе ради экономии минут; каждый вызов и так
        ограничен тайм-аутом, а весь прогон — бюджетом тика.

        Пустой вердикт при непустом входе — самый вероятный тихий отказ
        схемы, поэтому он попадает в журнал отдельным событием: иначе
        кривой промпт канала неотличим от «совпадений нет».
        """
        batch = payload["batch"]
        groups = batch.get("channels") or []
        # Публичный id, а не внутренний: он и так в задаче, и расход по нему
        # переживёт удаление источника (12.7). Старые задачи в очереди его не
        # несут — тогда расход попадёт в «вне источника», а не потеряется.
        source_public_id = batch.get("source_public_id") or ""
        answer_prompt = payload.get("answer_prompt") or ""
        # Режим сборки (13.9). 'template' — итог собирает КОД из находок
        # каналов, второго вызова модели нет вовсе; 'prompt' — прежний путь.
        template = (payload.get("assembly_mode") or "prompt") == "template"
        unparsed = list(batch.get("unparsed") or [])
        verdicts: list[dict] = []
        caller = senders.get("llm_caller")
        attempts = getattr(job, "attempts", 0) or 0

        async def _save_progress() -> None:
            """Вердикты копятся в payload задачи.

            Повтор после сбоя не переспрашивает уже разобранные каналы:
            модель — самая дорогая часть прогона, и платить за неё дважды
            из-за отказа доставки незачем (контракт 9.1, перенесённый на
            конвейер).
            """
            if job is None:
                return
            job.payload_json = json.dumps(payload, ensure_ascii=False)
            await db.commit()

        single = len(groups) == 1
        # Флажок «Применить HTML-разметку» (13.27) — шагу, чей ответ уходит в
        # бот: сведению, а без него (один канал без промпта оформления) —
        # разбору канала. В шаблоне итог рисует код, и правила HTML только
        # спорили бы со схемой. Старые задачи без ключа — флажок выключен.
        markup = bool(payload.get("html_markup")) and not template
        final_is_channel = single and not answer_prompt
        for group in groups:
            if group.get("verdict"):
                # уже разобран прошлой попыткой
                verdicts.append(group)
                continue
            cap = int(group.get("token_limit") or 0)
            if cap > 0:
                spent = await channel_tokens_used(
                    db,
                    user_id,
                    source_public_id=source_public_id,
                    chat_id=int(group.get("chat_id") or 0),
                )
                if spent >= cap:
                    # Потолок КАНАЛА, а не тенанта: остальные каналы источника
                    # обязаны работать дальше, иначе это тот же общий
                    # рубильник, только с лишним полем в форме (13.5).
                    name = group.get("chat_title") or "канал"
                    unparsed.append(name)
                    await add_log(
                        db,
                        user_id,
                        "LLM_LIMIT",
                        f"Канал «{name}» пропущен: свой потолок {cap} токенов "
                        f"исчерпан (израсходовано {spent}). Остальные каналы "
                        "источника разобраны как обычно.",
                        status="ERROR",
                        chat_title=name,
                    )
                    continue

            # Промпт канала уходит в модель ОДИН, без промпта оформления.
            # Склейка двух промптов в один запрос (была здесь ради экономии
            # на источнике из одного канала) давала модели взаимоисключающие
            # указания: «верни только JSON, оформит следующий шаг» и «оформи
            # в HTML» разом. Модель выполняла первое, следующего шага не
            # существовало, и в ленту уезжал сырой вердикт разбора.
            prompt = group.get("extract_prompt") or ""
            if template:
                # Контракт формата дописывает СЕРВИС: промпт пользователя
                # говорит, что искать, а как отвечать — не его забота.
                # Промпт, описывающий формат сам, расходится со схемой в
                # первый же день и молча ломает разбор.
                prompt = f"{prompt}\n\n{CHANNEL_CONTRACT}".strip()

            async def _chunk_done(done, group=group):
                """Удачные куски длинного канала переживают повтор.

                Без этого отказ провайдера на втором запросе заставлял бы
                платить за первый заново — а длинный канал режется на
                несколько запросов (контракт 9.1).
                """
                group["completed"] = list(done)
                await _save_progress()

            try:
                verdict = await _within(
                    self.llm(
                        db,
                        user_id,
                        group["messages"],
                        custom_prompt=prompt,
                        caller=caller,
                        require_success=True,
                        # Схема уходит провайдеру: модель тогда физически не
                        # может ни обернуть ответ в ограждение, ни дописать
                        # пояснение, ни оборвать структуру.
                        schema=response_schema() if template else None,
                        html_markup=markup and final_is_channel,
                        completed=list(group.get("completed") or []),
                        checkpoint=_chunk_done,
                        # адрес расхода (12.7): по общему счётчику не видно,
                        # какой из десяти каналов жжёт бюджет
                        source_public_id=source_public_id,
                        chat_id=group.get("chat_id") or 0,
                        chat_title=group.get("chat_title") or "",
                    ),
                    LLM_TIMEOUT,
                    f"разбор канала {group.get('chat_title')}",
                )
            except RuntimeError as exc:
                if "LLM enabled without API key" in str(exc):
                    # Ключа нет у источника, а не у канала: следующий канал
                    # упрётся в то же самое
                    raise
                if attempts + 1 < MAX_BATCH_ATTEMPTS:
                    # Отказ модели восстановим, а посты канала уже
                    # зарезервированы дедупликацией: пометить канал
                    # неразобранным и пойти дальше — значит потерять их
                    # навсегда. Батч возвращается в очередь; разобранные
                    # каналы при повторе не переспрашиваются.
                    raise
                await db.rollback()
                unparsed.append(group.get("chat_title") or "канал")
                await add_log(
                    db,
                    user_id,
                    "AI_ERROR",
                    f"Разбор канала не удался: {redact(_reason(exc))}",
                    status="ERROR",
                    chat_id=group.get("chat_id"),
                    chat_title=group.get("chat_title"),
                )
                continue
            except Exception as exc:  # noqa: BLE001 — канал не роняет источник
                if _recoverable(exc) and attempts + 1 < MAX_BATCH_ATTEMPTS:
                    # Молчание модели восстановимо не меньше, чем сбой
                    # провайдера выше: посты канала уже зарезервированы, и
                    # пометить его неразобранным — значит потерять их.
                    raise
                await db.rollback()
                unparsed.append(group.get("chat_title") or "канал")
                await add_log(
                    db,
                    user_id,
                    "AI_ERROR",
                    f"Разбор канала не удался: {redact(_reason(exc))}",
                    status="ERROR",
                    chat_id=group.get("chat_id"),
                    chat_title=group.get("chat_title"),
                )
                continue
            if verdict:
                group["verdict"] = verdict
                verdicts.append(group)
                await _save_progress()
            else:
                await add_log(
                    db,
                    user_id,
                    "AI_EMPTY",
                    f"Модель ничего не извлекла из {len(group['messages'])} постов",
                    status="SKIPPED",
                    chat_id=group.get("chat_id"),
                    chat_title=group.get("chat_title"),
                )
            await self._beat(db)

        analysis = ""
        findings: list[dict] | None = None
        if verdicts and template:
            # Сборка кодом: второго вызова модели нет. Разбираем вердикт
            # каждого канала схемой, объединяем, дедуплицируем и рисуем.
            groups_parsed: list[dict] = []
            raw_blocks: list[tuple[str, str]] = []
            off_schema: list[str] = []
            for item in verdicts:
                parsed, leftover = parse_findings(item["verdict"])
                name = item.get("chat_title") or "канал"
                if parsed:
                    groups_parsed.append({"chat_title": name, "items": parsed})
                if leftover:
                    # Находки дороже схемы: ответ не по контракту уходит
                    # текстом под именем своего канала, а не пропадает.
                    raw_blocks.append((name, leftover))
                    off_schema.append(name)
            findings = merge_findings(groups_parsed)
            analysis = render_findings(findings, raw_blocks=raw_blocks)
            if off_schema:
                await add_log(
                    db,
                    user_id,
                    "AI_OFF_SCHEMA",
                    "Ответ не по схеме, текст сохранён как есть: "
                    + ", ".join(off_schema),
                    status="ERROR",
                    chat_title=batch.get("chat_title"),
                )
        elif verdicts and single and not answer_prompt:
            # Один канал и оформлять нечем: вердикт разбора и есть ответ.
            # Второй запрос тут был бы пустой тратой — но ровно до тех пор,
            # пока промпта оформления нет. Сводить при одном канале нечего,
            # а оформлять — есть что, и это разные вопросы.
            analysis = verdicts[0]["verdict"]
        elif verdicts:
            # Сведение видит вердикты в порядке каналов источника — он же
            # задаёт порядок в сообщении. Номера у вердикта нет: из него
            # собиралась ссылка `t.me/c/1` на пост, которого не существует
            # (13.24).
            summary_input = [
                {"chat_title": item.get("chat_title"), "text": item["verdict"]}
                for item in verdicts
            ]
            try:
                analysis = await _within(
                    self.llm(
                        db,
                        user_id,
                        summary_input,
                        custom_prompt=answer_prompt,
                        caller=caller,
                        require_success=True,
                        # на входе разборы каналов, а не посты (13.24)
                        verdicts=True,
                        html_markup=markup,
                        # сведение тратит токены на источник целиком:
                        # канала у него нет, поэтому chat_id остаётся нулём
                        source_public_id=source_public_id,
                    ),
                    REDUCE_TIMEOUT,
                    "сведение по каналам",
                )
            except Exception as exc:  # noqa: BLE001 — находки дороже оформления
                await db.rollback()
                if attempts + 1 < MAX_BATCH_ATTEMPTS:
                    # Отказ оформления восстановим, и повтор дёшев: вердикты
                    # каналов уже сохранены в задаче, переспрошено будет
                    # ТОЛЬКО оформление. Отдавать сырые вердикты с первой
                    # попытки значит заплатить за разбор и выбросить
                    # оформление из-за одной медленной генерации.
                    await add_log(
                        db,
                        user_id,
                        "AI_ERROR",
                        f"Сведение не удалось, батч ждёт повтора: "
                        f"{redact(_reason(exc))}",
                        status="ERROR",
                        chat_title=batch.get("chat_title"),
                    )
                    raise
                await add_log(
                    db,
                    user_id,
                    "AI_ERROR",
                    f"Сведение не удалось: {redact(_reason(exc))}",
                    status="ERROR",
                    chat_title=batch.get("chat_title"),
                )
                # Сырые вердикты лучше потерянных находок — но человек обязан
                # узнать, что перед ним не оформленный ответ: молчаливая
                # подмена отправляет искать ошибку в промпте, которого она не
                # касается (найдено владельцем 15 сентября).
                analysis = _raw_verdicts(verdicts)

        if analysis and unparsed:
            # Строку пишет система, а не модель: модель может её
            # проигнорировать или переврать, а это единственное место, где
            # видно, что картина неполная.
            analysis = f"{analysis}\n\n⚠️ Не разобраны: {', '.join(unparsed)}"

        messages = [m for group in groups for m in group["messages"]]
        if not deliver:
            # Переразбор обновляет карточку и НИЧЕГО не отправляет: нажатие
            # «обновить» не должно рассылать второе сообщение об одном и
            # том же батче (контракт 9.18).
            return {"status": "reanalyzed", "analysis": analysis, "findings": findings}
        # Внутренний ключ источника — для карточки ленты: `chat_id` у неё
        # пуст (каналов много), и без источника карточка теряет дорогу
        # назад — к аватарке первого канала (11.9) и к промптам при
        # переразборе. Берётся по публичному id И по владельцу: public_id
        # уникален только внутри кабинета, одного бы хватило, чтобы
        # привязать свою карточку к чужому источнику.
        source_id = None
        if source_public_id:
            source = (
                await db.scalars(
                    TenantRepo(db, user_id)
                    .query(Monitor)
                    .where(Monitor.public_id == source_public_id)
                )
            ).first()
            source_id = source.id if source is not None else None
        return await self._dispatch(
            db,
            user_id,
            {
                "job_id": batch.get("job_id"),
                "chat_title": batch.get("chat_title"),
                "chat_id": None,
                "chat_username": "",
                "messages_count": len(messages),
                "messages": messages,
            },
            analysis=analysis,
            findings=findings,
            monitor_id=source_id,
            **senders,
        )

    async def _reanalyze(self, db, user_id: int, feed_item_id) -> None:
        item = (
            await db.scalars(
                TenantRepo(db, user_id)
                .query(FeedItem)
                .where(FeedItem.id == feed_item_id)
            )
        ).first()
        if item is None:
            raise LookupError("запись ленты не найдена у владельца задачи")
        messages = json.loads(item.raw_messages_json or "[]")
        if not messages:
            raise ValueError("в записи нет исходных постов")
        # Переразбор идёт ТЕМ ЖЕ конвейером, что и плановый (11.8): посты
        # группируются по каналам, у каждого свой промпт извлечения, затем
        # сведение промптом источника. Иначе переразбор отвечает по другим
        # правилам, и выглядит это как «модель стала хуже отвечать».
        payload = await self._batch_from_feed(db, user_id, item, messages)
        result = await self._run_source_batch(db, user_id, payload, deliver=False)
        analysis = result.get("analysis") or ""
        findings = result.get("findings")
        if analysis:
            item.ai_analysis = analysis
            if findings is not None:
                # Переразбор обновляет и ДАННЫЕ, иначе карточка рисовалась бы
                # из находок прошлого разбора поверх нового текста.
                item.findings_json = json.dumps(findings, ensure_ascii=False)
            await db.commit()

    async def _batch_from_feed(
        self, db, user_id: int, item: FeedItem, messages: list[dict]
    ) -> dict:
        """Собрать батч конвейера из сохранённых постов карточки ленты."""
        source = None
        if item.monitor_id is not None:
            # По владельцу, а не по голому ключу: строка ленты переживает
            # источник (`ON DELETE SET NULL`) и может нести подложенный
            # `monitor_id` — тогда переразбор своей карточки пошёл бы
            # промптами чужого кабинета.
            source = (
                await db.scalars(
                    TenantRepo(db, user_id)
                    .query(Monitor)
                    .where(Monitor.id == item.monitor_id)
                )
            ).first()
        channels = (
            list(
                await db.scalars(
                    select(MonitorChannel).where(MonitorChannel.monitor_id == source.id)
                )
            )
            if source is not None
            else []
        )
        prompts = {c.chat_id: c.extract_prompt or "" for c in channels}
        groups: dict[int, dict] = {}
        for message in messages:
            chat_id = message.get("chat_id") or item.chat_id or 0
            group = groups.setdefault(
                chat_id,
                {
                    "chat_id": chat_id,
                    "chat_title": message.get("chat_title") or item.chat_title,
                    "extract_prompt": prompts.get(chat_id, ""),
                    "filtered_count": 0,
                    "messages": [],
                },
            )
            group["messages"].append(message)
        return {
            "batch": {
                "job_id": item.job_id,
                "chat_title": source.title if source is not None else item.chat_title,
                "messages_count": len(messages),
                "channels": list(groups.values()),
                "unparsed": [],
            },
            "answer_prompt": source.answer_prompt if source is not None else "",
            "assembly_mode": (source.assembly_mode if source is not None else "prompt"),
            "html_markup": bool(source.html_markup) if source is not None else False,
        }

    # ------------------------------------------------------------------
    # 3. Расписание
    # ------------------------------------------------------------------

    def _is_due(self, monitor: Monitor, now: datetime.datetime) -> bool:
        # Часы источника, а не канала: `last_checked` уехал в
        # monitor_channels, и по нему расписание либо не сработало бы
        # никогда, либо срабатывало каждый тик.
        last = _aware(monitor.last_run_at)
        if last is None:  # только что добавленный канал — опрос сразу
            return True
        return now >= last + datetime.timedelta(minutes=monitor.interval_minutes)

    async def _beat(self, db) -> None:
        """Отметиться о ПРОДВИЖЕНИИ, а не о запуске процесса.

        Задача 10.2 ставила отметку первой в тике: «зависший внутри тика
        обязан выглядеть мёртвым». Правило верное, но прогон источника из
        пяти каналов законно идёт минутами — при отметке раз в тик он
        неотличим от зависания (порог устаревания 180 с).

        Отметка между единицами работы решает обе задачи сразу: идущий
        прогон отмечается и виден живым, а зависший вызов до следующей
        отметки дойти не даёт. Отдельной задачей по таймеру этого делать
        НЕЛЬЗЯ — она отмечалась бы и при намертво вставшем тике.
        """
        try:
            await record_heartbeat(
                db, WORKER_NAME, leader=True, fingerprint=key_fingerprint()
            )
            await db.commit()
        except Exception as exc:  # noqa: BLE001 — отметка не стоит падения тика
            logger.debug("отметка не записана: %s", redact(_reason(exc)))

    async def report_downtime(self, db, *, sender=None, now=None) -> int:
        """Сказать владельцам, что мониторинг стоял (13.3).

        Воркер не может сообщить о собственной смерти — он мёртв. Зато
        ПОДНЯВШИЙСЯ процесс видит чужую отметку и знает, сколько её не
        обновляли. Этим ловится самый частый случай: процесс упал,
        супервайзер поднял, мониторинг молчал полчаса, и никто не узнал.

        Чего это НЕ ловит: воркера, которого не поднимают вовсе. Написано
        прямо, чтобы не считать защиту большей, чем она есть.

        Отметки нет вообще — это первый запуск, а не простой: молчим.

        Запрос по интеграциям идёт мимо `TenantRepo` намеренно: это не
        чтение данных тенанта, а рассылка по всем, кого отказ затронул.
        """
        now = now or _utcnow()
        beat = (
            await db.scalars(
                select(WorkerHeartbeat).where(WorkerHeartbeat.name == WORKER_NAME)
            )
        ).first()
        if beat is None:
            return 0
        gap = (now - _aware(beat.beat_at)).total_seconds()
        if gap < WORKER_STALE_AFTER:
            return 0

        minutes = int(gap // 60)
        text = (
            f"Опрос источников не шёл {minutes} мин — воркер поднялся после "
            "перерыва. Источники, чей срок пришёлся на это время, опрошены "
            "не были: они догонят по расписанию."
        )
        owners = list(
            await db.scalars(
                select(Integration.user_id).where(
                    Integration.telegram_bot_token_encrypted != "",
                    Integration.telegram_sender_id.is_not(None),
                    Integration.telegram_sender_id != "",
                )
            )
        )
        told = 0
        for owner_id in owners:
            if await alert_owner(
                db, owner_id, key="worker-downtime", text=text, sender=sender, now=now
            ):
                told += 1
        return told

    def _out_of_budget(self, deadline: float) -> bool:
        return asyncio.get_running_loop().time() >= deadline

    async def _remember_outcome(self, db, monitor_id: int, outcome: str) -> None:
        """Исход опроса — в источник, и по расписанию, и вручную (13.32).

        Источник перечитывается по id: внутри опроса бывает откат, и прежний
        ORM-объект после него — ленивая загрузка (факт 4 CLAUDE.md).
        """
        source = await db.get(Monitor, monitor_id)
        if source is not None:
            source.last_outcome = outcome
            await db.commit()

    async def run_schedule(self, db, **senders) -> int:
        now = _utcnow()
        deadline = asyncio.get_running_loop().time() + TICK_BUDGET
        monitors = list(
            await db.scalars(
                select(Monitor.id).where(
                    Monitor.is_active.is_(True),
                    # Комментатор живёт от push-обновлений (15.7), а не от часов
                    Monitor.action_kind == "digest",
                )
            )
        )
        polled = 0
        for monitor_id in monitors:
            if self._out_of_budget(deadline):
                # Бюджет исчерпан — остальные подождут следующего тика.
                # Иначе тик длится столько, сколько дают внешние сервисы,
                # а очередь и очистка стоят всё это время.
                logger.info("бюджет тика исчерпан, опрос отложен")
                break
            monitor = await db.get(Monitor, monitor_id, populate_existing=True)
            if (
                monitor is None
                or not monitor.is_active
                or not self._is_due(monitor, now)
            ):
                continue
            # Поля запоминаются ДО опроса: rollback в ветке ошибки обесценивает
            # (expire) ORM-объект, и обращение к monitor.user_id после отката —
            # это ленивая загрузка, то есть MissingGreenlet в async-сессии.
            # Тот же корень, что и у задач очереди выше.
            owner_id = monitor.user_id
            chat_id, chat_title = None, monitor.title
            public_id = monitor.public_id
            try:
                outcome = await self.poll_source(db, monitor, **senders)
                await self._remember_outcome(db, monitor_id, outcome)
                # Прерванный или несостоявшийся опрос не считается
                # выполненным: счётчик — это диагностика, и врать он не
                # должен даже в мелочах.
                if outcome not in ("failed", "flood_wait", "no_account", "no_channels"):
                    polled += 1
            except Exception as exc:  # noqa: BLE001 — один канал не роняет цикл
                await db.rollback()
                await add_log(
                    db,
                    owner_id,
                    "POLL_ERROR",
                    # Тип — всегда: самые частые сетевые отказы
                    # (ConnectionError, TimeoutError) приходят БЕЗ текста, и
                    # без типа запись выглядела как «Ошибка извлечения:» и
                    # ничего не сообщала (найдено на живом канале 7 сентября)
                    f"Ошибка извлечения: {_reason(exc)}",
                    status="ERROR",
                    chat_id=chat_id,
                    chat_title=chat_title,
                )
                logger.warning(
                    "источник %s тенанта %s: опрос упал — %s",
                    public_id,
                    owner_id,
                    # Причина — тип и текст, но НЕ трейсбек: он несёт
                    # окружение вызова, где встречаются учётные данные.
                    # (Затирание секретов стоит на канале логов — 9.4, —
                    # но кормить его лишним незачем.)
                    _reason(exc),
                )
            # Единица работы закончена — отмечаемся. Долгий, но идущий
            # обход каналов обязан выглядеть живым (11.0).
            await self._beat(db)
        return polled

    async def _resolve_channel(self, client, channel: dict, trace: list | None = None):
        """Сначала по `chat_id`, потом по ссылке — и обновить оба.

        `trace` — необязательный след для проверки источника (13.6): в него
        кладётся, чем именно канал открылся и понадобился ли прогрев кэша.
        Прогону это не нужно, а проверке нужно: «открылся только со второй
        попытки» — то, о чём человек вправе узнать до отказа, а не после.
        Отдельного пути разрешения у проверки быть не должно — проверка,
        которая ходит своей дорогой, проверяет себя, а не прогон.

        Порядок неочевиден и важен. По ссылке первым нельзя: у
        переименованного канала username меняется, а рабочий `chat_id`
        остался бы неиспользованным. По `chat_id` первым — но с запасным
        путём: перенесённый из старой базы идентификатор не находится в
        кэше новой сессии Telethon (это и был отказ 9.15).
        """
        targets: list = []
        if channel.get("chat_id"):
            targets.append(channel["chat_id"])
        raw = channel.get("chat_target")
        if raw:
            targets.append(raw)
            # Числовой id, сохранённый СТРОКОЙ, для Telethon не id, а
            # испорченное имя пользователя: `get_entity("-100…")` разбирает
            # строку как имя или телефон и до канала не доходит. Такие строки
            # уже лежат в базе (до 2026-09-14 адрес сохранялся как введён), и
            # миграции им не будет — догадываемся здесь.
            parsed = clean_target(str(raw))
            if parsed not in targets:
                targets.append(parsed)

        last: Exception | None = None
        for attempt in range(2):
            for target in targets:
                try:
                    entity = await _within(
                        self.telegram.resolve(client, target),
                        TELEGRAM_TIMEOUT,
                        f"разрешение канала {target}",
                    )
                except Exception as exc:  # noqa: BLE001 — пробуем следующий способ
                    last = exc
                    continue
                if trace is not None:
                    trace.append({"target": target, "primed": bool(attempt)})
                return entity
            # Второй заход — только после прогрева кэша и только если есть
            # чему помочь: по голому id канал не разрешить без access_hash, а
            # кэш сущностей живёт в сессии, и `StringSession` его НЕ хранит —
            # после каждого перезапуска он пуст. Список диалогов наполняет
            # его тем, куда аккаунт и так входит. Здоровый канал сюда не
            # доходит и лишнего запроса к Telegram не стоит.
            if attempt or not any(isinstance(t, int) for t in targets):
                break
            primer = getattr(self.telegram, "prime", None)
            if primer is None:
                break
            try:
                await _within(primer(client), TELEGRAM_TIMEOUT, "прогрев кэша каналов")
            except Exception as exc:  # noqa: BLE001 — прогрев не обязан удаться
                logger.debug("кэш каналов не прогрет: %s", redact(_reason(exc)))
                break
        raise last or LookupError("канал нечем разрешить")

    async def check_source(self, db, source: Monitor) -> dict:
        """Пройти каналы источника и сказать по каждому, будет ли он читаться.

        **Зачем.** Канал «VASILE LUNGO | INSIDER» не разрешался ни разу с
        момента добавления, и узнать об этом было неоткуда: источник просто
        не давал находок. «Сегодня пусто» и «не открывался никогда» выглядели
        одинаково — молчанием.

        **Как.** Тем же путём, каким канал читает прогон: `_resolve_channel`
        со всеми его запасными ходами и прогревом кэша, затем короткая проба
        чтения. Проверка, которая разрешает канал по-своему, зелена там, где
        прогон красен, — это хуже, чем её отсутствие.

        Проверяются ВСЕ каналы источника, включая выключенные: человек
        выключил канал и вправе знать, в каком тот состоянии, не включая его
        ради ответа.

        Проба намеренно идёт мимо дедупликации: `filter_new` здесь не
        вызывается и `sent_messages` не пишется. Иначе проверка съедала бы
        посты, ближайший прогон промолчал бы, и это выглядело бы как
        «проверил и сломал».
        """
        user_id = source.user_id
        source_id = source.id
        source_title = source.title
        # Комментатор (15.6) проверяется иначе: ему не читать историю, а
        # писать под постом — и проверка решает, работает ли канал вообще.
        # Собеседник (15.36) — та же механика: группу включает и выключает
        # проверка, но условия свои (группа, аккаунт в ней, может писать).
        interlocutor = source.action_kind == "interlocutor"
        commenter = source.action_kind == "commenter" or interlocutor
        channels = list(
            await db.scalars(
                select(MonitorChannel)
                .where(MonitorChannel.monitor_id == source_id)
                .order_by(MonitorChannel.position, MonitorChannel.id)
            )
        )
        if not channels:
            await add_log(
                db,
                user_id,
                EVENT_CHECK,
                f"Проверка «{source_title}»: у источника нет каналов.",
                status="SKIPPED",
                chat_title=source_title,
            )
            return {"status": "no_channels", "checked": 0}

        client = await self.telegram.client_for(db, user_id)
        if client is None:
            # Один ответ про источник, а не N одинаковых про каналы: чинится
            # это в одном месте — подключением аккаунта.
            await add_log(
                db,
                user_id,
                EVENT_CHECK,
                f"Проверка «{source_title}» не состоялась: Telegram-аккаунт "
                "не подключён.",
                status="ERROR",
                chat_title=source_title,
            )
            return {"status": "no_account", "checked": 0}

        # Поля снимаются в обычные словари ДО обхода: ниже есть откаты, а
        # `rollback()` аннулирует ВСЮ сессию, а не один объект (факт 4).
        plan = [
            {
                "id": c.id,
                "chat_target": c.chat_target,
                "chat_id": c.chat_id,
                "name": c.chat_title or c.chat_target,
                "was_ok": c.check_status == CHECK_OK,
            }
            for c in channels
        ]

        account = (
            await db.scalars(TenantRepo(db, user_id).query(TelegramAccount))
        ).first()
        handle = (
            f"@{account.tg_username}"
            if account is not None and account.tg_username
            else "подключённого аккаунта"
        )

        async def _flood(exc) -> None:
            """FloodWait — про весь аккаунт: соседний канал упрётся в тот же
            лимит, поэтому обход прекращается целиком."""
            if account is not None:
                account.retry_after = _utcnow() + datetime.timedelta(
                    seconds=max(1, getattr(exc, "seconds", RETRY_SECONDS))
                )
                await db.commit()

        taken: dict[int, str] = {}
        tally: dict[str, int] = {}
        problems: list[str] = []
        for spec in plan:
            trace: list[dict] = []
            entity = None
            status = CHECK_NOT_FOUND
            detail = ""

            # Замыкание, а не лямбда: у лямбды с умолчаниями mypy не
            # выводит тип, и тот же приём уже применён в `poll_source`.
            async def _open(spec=spec, trace=trace):
                return await self._resolve_channel(client, spec, trace)

            try:
                entity = await flood_guarded_call(_open, on_flood_wait=_flood)
            except Exception as exc:  # noqa: BLE001 — один канал не роняет обход
                detail = f"Адрес не открылся: {_reason(exc)}"
            else:
                if entity is None:
                    await add_log(
                        db,
                        user_id,
                        EVENT_CHECK,
                        f"Проверка «{source_title}» прервана: Telegram просит "
                        "подождать.",
                        status="ERROR",
                        chat_title=source_title,
                    )
                    return {"status": "flood_wait", "checked": sum(tally.values())}
                if interlocutor:
                    verdict = await self._interlocutor_verdict(
                        client, entity, spec, taken, handle, _flood
                    )
                elif commenter:
                    verdict = await self._commenter_verdict(
                        client, entity, spec, taken, handle, _flood
                    )
                else:
                    verdict = await self._verdict(client, entity, spec, trace, taken)
                if verdict is None:
                    await add_log(
                        db,
                        user_id,
                        EVENT_CHECK,
                        f"Проверка «{source_title}» прервана: Telegram просит "
                        "подождать.",
                        status="ERROR",
                        chat_title=source_title,
                    )
                    return {"status": "flood_wait", "checked": sum(tally.values())}
                status, detail = verdict

            if status != CHECK_OK:
                problems.append(f"{spec['name']} — {detail}")
            tally[status] = tally.get(status, 0) + 1
            await self._record_check(
                db,
                spec,
                entity,
                status,
                detail,
                switch=_commenter_switch(spec, status) if commenter else None,
            )
            # Долгий, но идущий обход обязан выглядеть живым (11.0).
            await self._beat(db)

        ok = tally.get(CHECK_OK, 0)
        summary = f"Проверка «{source_title}»: годных каналов {ok} из {len(plan)}"
        if problems:
            summary = f"{summary}. {'; '.join(problems)}"
        await add_log(
            db,
            user_id,
            EVENT_CHECK,
            summary[:MAX_CHECK_DETAIL],
            status="SUCCESS" if not problems else "ERROR",
            chat_title=source_title,
        )
        return {"status": "checked", "checked": len(plan), "ok": ok, "tally": tally}

    async def _verdict(self, client, entity, spec: dict, trace: list, taken: dict):
        """Исход по одному разрешённому каналу: что это и читается ли оно."""
        chat_id = int(getattr(entity, "id", 0) or 0)
        kind = describe_entity(entity)
        name = entity_name(entity) or spec["name"]

        twin = taken.get(chat_id)
        if twin is not None:
            # Два адреса источника сошлись в один чат. Присваивать `chat_id`
            # нельзя (ограничение `(monitor_id, chat_id)` выстрелит), но
            # сказать об этом ДО прогона — ровно то, ради чего проверка.
            return (
                CHECK_DUPLICATE,
                f"{kind} «{name}» уже есть в источнике как «{twin}» — "
                "опрашивался бы дважды и считался бы дважды",
            )
        taken[chat_id] = spec["chat_target"]

        try:
            posts = await _within(
                self.telegram.fetch(
                    client, entity, limit=CHECK_PROBE_LIMIT, offset_hours=None
                ),
                TELEGRAM_TIMEOUT,
                f"проба чтения {name}",
            )
        except Exception as exc:  # noqa: BLE001 — «не пускает» лечится иначе
            return (
                CHECK_NO_ACCESS,
                f"{kind} «{name}» найден, но история не читается: "
                f"{_reason(exc)}. Обычно это значит, что аккаунт не состоит "
                "в нём",
            )

        note = ""
        if trace and trace[-1].get("primed"):
            note = (
                ". Открылся только со второй попытки, после прогрева кэша "
                "каналов: это лишний запрос к Telegram на каждом прогоне — "
                "надёжнее указать @имя или пригласительную ссылку"
            )
        if not posts:
            return (
                CHECK_NO_POSTS,
                f"{kind} «{name}» читается, но среди последних "
                f"{CHECK_PROBE_LIMIT} сообщений нет текста — извлекать "
                f"нечего{note}",
            )
        return CHECK_OK, f"{kind} «{name}» — читается{note}"

    async def _commenter_verdict(
        self, client, entity, spec: dict, taken: dict, handle: str, on_flood
    ) -> tuple[str, str] | None:
        """Исход по каналу Комментатора: три условия 15.6 вместо пробы чтения.

        None — FloodWait: обход прекращается целиком, как при разрешении.
        Отказ Telegram на одном канале — исход `error` этого канала, а не
        падение проверки остальных.
        """
        name = entity_name(entity) or spec["name"]
        chat_id = int(getattr(entity, "id", 0) or 0)
        twin = taken.get(chat_id)
        if twin is not None:
            return (
                CHECK_DUPLICATE,
                f"{describe_entity(entity)} «{name}» уже есть в источнике как "
                f"«{twin}» — комментарий ушёл бы под пост дважды",
            )
        taken[chat_id] = spec["chat_target"]
        if not getattr(entity, "broadcast", False):
            return commenter_verdict(entity, None, handle)

        async def _ask():
            return await _within(
                self.telegram.discussion_status(client, entity),
                TELEGRAM_TIMEOUT,
                f"обсуждение канала {name}",
            )

        try:
            status = await flood_guarded_call(_ask, on_flood_wait=on_flood)
        except Exception as exc:  # noqa: BLE001 — один канал не роняет обход
            return (
                CHECK_ERROR,
                f"канал «{name}»: проверить обсуждение не удалось — "
                f"{_reason(exc)}. Нажмите «Проверить» ещё раз",
            )
        if status is None:
            return None
        return commenter_verdict(entity, status, handle)

    async def _interlocutor_verdict(
        self, client, entity, spec: dict, taken: dict, handle: str, on_flood
    ) -> tuple[str, str] | None:
        """Исход по группе Собеседника (15.36): группа, аккаунт в ней, может
        писать. None — FloodWait (обход прекращается целиком)."""
        name = entity_name(entity) or spec["name"]
        chat_id = int(getattr(entity, "id", 0) or 0)
        twin = taken.get(chat_id)
        if twin is not None:
            return (
                CHECK_DUPLICATE,
                f"{describe_entity(entity)} «{name}» уже есть в источнике как "
                f"«{twin}» — ответ ушёл бы дважды",
            )
        taken[chat_id] = spec["chat_target"]
        if not is_group(entity):
            return interlocutor_verdict(entity, None, handle)

        async def _ask():
            return await _within(
                self.telegram.group_status(client, entity),
                TELEGRAM_TIMEOUT,
                f"группа {name}",
            )

        try:
            status = await flood_guarded_call(_ask, on_flood_wait=on_flood)
        except Exception as exc:  # noqa: BLE001 — одна группа не роняет обход
            return (
                CHECK_ERROR,
                f"группа «{name}»: проверить не удалось — {_reason(exc)}. "
                "Нажмите «Проверить» ещё раз",
            )
        if status is None:
            return None
        return interlocutor_verdict(entity, status, handle)

    async def _record_check(
        self,
        db,
        spec: dict,
        entity,
        status: str,
        detail: str,
        switch: bool | None = None,
    ):
        """Записать исход в строку канала.

        Разрешённый чат запоминается заодно: иначе «всё встало» остаётся
        словами — ближайший прогон снова пойдёт разрешать адрес с нуля и
        снова может не дойти. При дубле присваивать НЕЛЬЗЯ: ограничение
        `(monitor_id, chat_id)` выстрелит на commit и унесёт с собой весь
        обход (так источник владельца стоял 2026-09-13).
        """
        try:
            row = await db.get(MonitorChannel, spec["id"])
            if row is None:  # источник правили во время проверки
                return
            row.check_status = status
            row.check_detail = detail[:MAX_CHECK_DETAIL]
            row.checked_at = _utcnow()
            if switch is not None:
                # Канал Комментатора включает и выключает проверка (15.6):
                # неподходящий канал не работает, а не молчит включённым.
                row.is_active = switch
                if switch:
                    row.fail_streak = 0
            if entity is not None and status != CHECK_DUPLICATE:
                row.chat_id = int(getattr(entity, "id", 0) or 0) or row.chat_id
                row.chat_title = entity_name(entity) or row.chat_title
                row.chat_username = (
                    getattr(entity, "username", None) or row.chat_username
                )
            await db.commit()
        except Exception as exc:  # noqa: BLE001 — одна строка не роняет обход
            await db.rollback()
            logger.warning("исход проверки не записан: %s", redact(_reason(exc)))

    async def poll_source(self, db, source: Monitor, **senders) -> str:
        """Обойти каналы источника и поставить общий разбор в очередь.

        Выборка идёт здесь, разбор — в задаче: сеть и модель разделены,
        поэтому сбой доставки не заставляет заново читать Telegram.
        """
        user_id = source.user_id
        channels = list(
            await db.scalars(
                select(MonitorChannel)
                .where(
                    MonitorChannel.monitor_id == source.id,
                    MonitorChannel.is_active.is_(True),
                )
                .order_by(MonitorChannel.position, MonitorChannel.id)
            )
        )
        if not channels:
            await add_log(
                db,
                user_id,
                "SCHEDULER_POLL",
                f"У источника «{source.title}» нет активных каналов.",
                status="SKIPPED",
                chat_title=source.title,
            )
            return "no_channels"

        account = (
            await db.scalars(TenantRepo(db, user_id).query(TelegramAccount))
        ).first()
        account_retry = _aware(account.retry_after) if account is not None else None
        if account_retry is not None and _utcnow() < account_retry:
            return "flood_wait"

        async def _flood(exc) -> None:  # noqa: D401
            """FloodWait — про весь аккаунт, а не про канал.

            Следующий канал упрётся в тот же лимит, поэтому обход
            прекращается целиком, а не переходит к соседу.
            """
            if account is not None:
                account.retry_after = _utcnow() + datetime.timedelta(
                    seconds=max(1, exc.seconds)
                )
            await db.commit()
            await add_log(
                db,
                user_id,
                "FLOOD_WAIT",
                f"Telegram просит подождать {getattr(exc, 'seconds', '?')} с — "
                f"опрос «{source_title}» пропущен",
                status="SKIPPED",
                chat_title=source_title,
            )

        # Источник — тоже ORM-объект той же сессии, и rollback обесценивает
        # и его: `source.id` в середине обхода стал бы ленивой загрузкой.
        source_id = source.id
        source_title = source.title
        source_stop_words = source.stop_words or ""
        source_answer_prompt = source.answer_prompt or ""
        source_assembly_mode = source.assembly_mode or "prompt"
        source_html_markup = bool(source.html_markup)
        source_public_id = source.public_id

        # Поля снимаются ДО обхода, все сразу. Rollback в ветке ошибки
        # обесценивает НЕ только текущий объект, а всю сессию: следующая
        # итерация обращалась бы к полю уже обесцененной строки, то есть
        # к ленивой загрузке — MissingGreenlet в async-сессии. Тот же
        # корень, что у задач очереди и расписания выше, но подножка здесь
        # тоньше: цикл выглядит независимым, а сессия у него общая.
        plan = [
            {
                "id": c.id,
                "chat_target": c.chat_target,
                "chat_id": c.chat_id,
                "name": c.chat_title or c.chat_target,
                "limit_count": c.limit_count,
                "offset_hours": c.offset_hours,
                "extract_prompt": c.extract_prompt or "",
                "token_limit": c.token_limit or 0,
            }
            for c in channels
        ]

        # Клиент берётся ПОД защитой от FloodWait: подключение — такой же
        # запрос к Telegram, и в старом пути оно тоже было внутри guard'а.
        # Снаружи FloodWaitError улетал бы в расписание, retry_after не
        # ставился, и следующий источник того же аккаунта шёл в тот же лимит.
        connected = await flood_guarded_call(
            lambda: self.telegram.client_for(db, user_id), on_flood_wait=_flood
        )
        if connected is None:
            return "flood_wait"
        client = connected

        groups: list[dict] = []
        unparsed: list[str] = []
        # Причина отказа по каналу — чтобы тревога могла её НАЗВАТЬ, а не
        # отсылать человека в журнал: смысл тревоги в том, чтобы узнать об
        # отказе, не заходя в кабинет.
        why: dict[str, str] = {}
        entities: dict[int, object] = {}
        filtered_total = 0
        for spec in plan:
            channel_id = spec["id"]
            name = spec["name"]

            async def _work(spec=spec):
                entity = await self._resolve_channel(client, spec)
                messages = await _within(
                    self.telegram.fetch(
                        client,
                        entity,
                        limit=spec["limit_count"],
                        offset_hours=spec["offset_hours"],
                    ),
                    TELEGRAM_TIMEOUT,
                    f"выборка сообщений {spec['chat_target']}",
                )
                return entity, messages

            try:
                # FloodWaitError не ретраится и не спит inline: ожидание на
                # тысячи секунд повесило бы воркера, то есть всех тенантов
                result = await flood_guarded_call(_work, on_flood_wait=_flood)
                if result is None:
                    return "flood_wait"
                entity, messages = result
            except Exception as exc:  # noqa: BLE001 — один канал не роняет источник
                await db.rollback()
                stale = await db.get(MonitorChannel, channel_id)
                if stale is not None:
                    stale.fail_streak += 1
                    if stale.fail_streak >= MAX_CHANNEL_FAILURES:
                        # Мёртвый канал не должен вечно тратить время прогона
                        stale.is_active = False
                    await db.commit()
                unparsed.append(name)
                why[name] = _reason(exc)
                await add_log(
                    db,
                    user_id,
                    "POLL_ERROR",
                    f"Ошибка извлечения: {_reason(exc)}",
                    status="ERROR",
                    chat_title=name,
                )
                logger.warning(
                    "канал %s источника %s тенанта %s: опрос упал — %s",
                    name,
                    source_public_id,
                    user_id,
                    # Причина — тип и текст, но НЕ трейсбек: он несёт
                    # окружение вызова, где встречаются учётные данные.
                    _reason(exc),
                )
                continue

            # Сохранение канала — под тем же правилом, что и выборка:
            # один канал не роняет источник. Раньше защита кончалась на
            # выборке, а запись, дедупликация и оба коммита шли голыми — и
            # любой отказ СУБД уносил ВЕСЬ прогон вместе с каналами, которые
            # уже разобрались. Дубль канала был одним из способов туда
            # попасть (закрыт отдельно, выше), но не единственным: гонка в
            # дедупликации и обрыв соединения дают ровно то же.
            try:
                channel = await db.get(MonitorChannel, channel_id)
                if channel is None:  # источник правили во время прогона
                    continue

                resolved_id = int(getattr(entity, "id", 0) or channel.chat_id or 0)
                twin = (
                    await db.scalars(
                        select(MonitorChannel)
                        .where(
                            MonitorChannel.monitor_id == source_id,
                            MonitorChannel.chat_id == resolved_id,
                            MonitorChannel.id != channel.id,
                        )
                        .limit(1)
                    )
                ).first()
                if twin is not None:
                    # Поле снимается в обычную строку СРАЗУ: ниже нет отката, но
                    # и без него обращение к ORM-объекту после чужого commit —
                    # ленивая загрузка, то есть MissingGreenlet в async-сессии.
                    twin_target = twin.chat_target
                    # Два адреса источника разрешились в ОДИН чат. Проверка на
                    # входе (12.x) ловит разные написания одного имени, но два
                    # РАЗНЫХ адреса — публичное имя и приглашение, старое имя
                    # переименованного канала — сходятся законно, и узнать об
                    # этом можно только здесь.
                    #
                    # Присваивать нельзя: ограничение (monitor_id, chat_id)
                    # выстрелит на commit, а исключение унесёт ВЕСЬ прогон
                    # источника вместе с уже разобранными каналами — ровно так
                    # источник владельца стоял 2026-09-13. Канал объявляется
                    # неразобранным, остальные идут своим ходом.
                    #
                    # Отката здесь нет намеренно: неудачного запроса не было —
                    # столкновение поймано ДО присваивания. Лишний rollback
                    # обесценил бы всю сессию (факт 4 CLAUDE.md).
                    unparsed.append(name)
                    await add_log(
                        db,
                        user_id,
                        "POLL_ERROR",
                        f"Канал «{name}» — дубль: он уже есть в источнике как "
                        f"«{twin_target}». Удалите лишний, иначе канал "
                        "опрашивался бы дважды и считался дважды",
                        status="ERROR",
                        chat_title=name,
                    )
                    logger.warning(
                        "канал %s источника %s тенанта %s — дубль %s",
                        name,
                        source_public_id,
                        user_id,
                        twin_target,
                    )
                    continue

                channel.chat_id = resolved_id
                channel.chat_title = (
                    getattr(entity, "title", None) or channel.chat_title
                )
                channel.chat_username = (
                    getattr(entity, "username", None) or channel.chat_username
                )
                channel.last_checked = _utcnow()
                channel.fail_streak = 0
                entities[channel.chat_id] = entity
                chat_id = channel.chat_id
                chat_title = channel.chat_title
                chat_username = channel.chat_username or ""
                await db.commit()

                fresh = await filter_new(
                    db,
                    user_id,
                    chat_id,
                    messages,
                    monitor_id=source_id,
                    commit=False,
                    processed=False,
                )
                fresh, filtered = split_by_stop_words(
                    fresh, parse_stop_words(source_stop_words)
                )
                if filtered:
                    await db.execute(
                        update(SentMessage)
                        .where(
                            SentMessage.monitor_id == source_id,
                            SentMessage.chat_id == chat_id,
                            SentMessage.message_id.in_([m["id"] for m in filtered]),
                        )
                        .values(processed=True)
                    )
                await db.commit()
                filtered_total += len(filtered)
                if not fresh:
                    continue
                for message in fresh:
                    # у поста своя принадлежность: в сводке из пяти каналов без
                    # неё нельзя ни сослаться, ни отметить обработанным
                    message["chat_id"] = chat_id
                    message["chat_title"] = chat_title
                groups.append(
                    {
                        "chat_id": chat_id,
                        "chat_title": chat_title,
                        "chat_username": chat_username,
                        "extract_prompt": spec["extract_prompt"],
                        "token_limit": spec.get("token_limit") or 0,
                        "filtered_count": len(filtered),
                        "messages": fresh,
                    }
                )
                await self._beat(db)
            except Exception as exc:  # noqa: BLE001 — один канал не роняет источник
                # Откат ОБЕСЦЕНИВАЕТ всю сессию (факт 4 CLAUDE.md), поэтому
                # ниже нет ни одного обращения к ORM-объектам этой итерации:
                # `name` — обычная строка из плана, канал перечитывается заново.
                await db.rollback()
                stale = await db.get(MonitorChannel, channel_id)
                if stale is not None:
                    stale.fail_streak += 1
                    if stale.fail_streak >= MAX_CHANNEL_FAILURES:
                        stale.is_active = False
                    await db.commit()
                unparsed.append(name)
                await add_log(
                    db,
                    user_id,
                    "POLL_ERROR",
                    f"Канал «{name}» не сохранён: {_reason(exc)}",
                    status="ERROR",
                    chat_title=name,
                )
                logger.warning(
                    "канал %s источника %s тенанта %s: сохранение упало — %s",
                    name,
                    source_public_id,
                    user_id,
                    _reason(exc),
                )
                continue

        source = await db.get(Monitor, source_id) or source
        source.last_run_at = _utcnow()
        if account is not None:
            account.retry_after = None
        await db.commit()

        if not groups:
            if unparsed and not filtered_total:
                # Ни один канал не удалось разобрать — это НЕ «новых нет».
                # Прогон, посчитанный успешным, скрыл бы отказ: снаружи
                # тишина выглядела бы нормой (контракт 11.0).
                #
                # Запись в журнале для этого мало: чтобы её увидеть, надо
                # зайти и посмотреть, а отказ выглядит как пустая лента
                # (13.3). Ключ тревоги — на источник: пять сломанных
                # источников дадут пять разных писем, один сломанный —
                # одно в час, а не по одному на каждый прогон.
                await alert_owner(
                    db,
                    user_id,
                    key=f"source-failed:{source_public_id}",
                    text=(
                        f"Источник «{source_title}» не дал ни одной находки. "
                        + "; ".join(
                            f"{channel} — {why.get(channel, 'причина в журнале')}"
                            for channel in unparsed
                        )
                    ),
                    **(
                        {"sender": senders["alert_sender"]}
                        if "alert_sender" in senders
                        else {}
                    ),
                )
                return "failed"
            # «Всё отсеяно» и «новых нет» — разные исходы: слишком широкое
            # стоп-слово иначе выглядит как замолчавший источник (11.3).
            if filtered_total:
                await add_log(
                    db,
                    user_id,
                    "SCHEDULER_POLL",
                    f"Опрос «{source_title}» завершён: {filtered_total} постов "
                    "отсеяно стоп-словами, до анализа не дошло ничего.",
                    status="SKIPPED_STOPWORDS",
                    chat_title=source_title,
                )
                return "filtered_out"
            await add_log(
                db,
                user_id,
                "SCHEDULER_POLL",
                f"Опрос «{source_title}» завершён: новых постов нет.",
                status="SKIPPED_DEDUP",
                chat_title=source_title,
            )
            return "no_new"

        total = sum(len(g["messages"]) for g in groups)
        job = Job(
            user_id=user_id,
            kind=KIND_BATCH,
            payload_json=json.dumps(
                {
                    "batch": {
                        "job_id": str(uuid.uuid4()),
                        "source_public_id": source_public_id,
                        "chat_title": source_title,
                        "messages_count": total,
                        "channels": groups,
                        "unparsed": unparsed,
                    },
                    "answer_prompt": source_answer_prompt,
                    "assembly_mode": source_assembly_mode,
                    "html_markup": source_html_markup,
                },
                ensure_ascii=False,
            ),
            status="running",
            started_at=_utcnow(),
        )
        db.add(job)
        await db.commit()
        job_id = job.id
        try:
            # Аватарка косметическая и не должна мешать разбору батча
            for chat_id, entity in entities.items():
                try:
                    avatar = await _within(
                        self.telegram.avatar(client, entity),
                        TELEGRAM_TIMEOUT,
                        "загрузка аватарки канала",
                    )
                    if avatar:
                        await store_avatar(db, chat_id, avatar)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("avatar unavailable: %s", redact(_reason(exc)))
                    await db.rollback()
            job = await db.get(Job, job_id)
            await self._run_job(db, job, **senders)
            await finish_job(db, job)
        except Exception as exc:  # noqa: BLE001 — батч ждёт повтора, а не теряется
            await db.rollback()
            job = await db.get(Job, job_id)
            if job is not None:
                job.status = "pending"
                job.started_at = None
                job.attempts = (job.attempts or 0) + 1
                job.error = redact(_reason(exc))[:MAX_ERROR_CHARS]
                job.retry_after = _retry_deadline(exc)
                await db.commit()
            logger.warning("batch %s awaiting retry: %s", job_id, redact(_reason(exc)))
        return "dispatched"

    # ------------------------------------------------------------------
    # 4. Автоочистка
    # ------------------------------------------------------------------

    async def run_expiry(self, db) -> int:
        """Черновики Комментатора, не подтверждённые за 24 часа, — «Устарел»
        (15.29). Сбой прохода не стоит тика: строки дождутся следующего."""
        try:
            return await expire_stale(db)
        except Exception as exc:  # noqa: BLE001 — проход не стоит тика
            await db.rollback()
            logger.warning(
                "проход устаревших черновиков упал: %s", redact(_reason(exc))
            )
            return 0

    async def run_cleanup(self, db) -> int:
        """Суточная автоочистка по каждому включившему её пользователю."""
        now = _utcnow()
        rows = list(
            await db.scalars(
                select(Integration).where(Integration.cleanup_enabled.is_(True))
            )
        )
        cleaned = 0
        for row in rows:
            last = _aware(row.cleanup_last_run)
            if last is not None and (now - last).total_seconds() < CLEANUP_INTERVAL:
                continue
            removed = await purge_older_than(db, row.user_id, row.cleanup_days)
            row.cleanup_last_run = now
            await db.commit()
            await add_log(
                db,
                row.user_id,
                "AUTO_CLEANUP",
                f"Автоочистка старше {row.cleanup_days} дн.: "
                f"логи {removed['logs']}, сообщения {removed['messages']}, "
                f"лента {removed['feed']}",
                status="SUCCESS",
            )
            cleaned += 1
        return cleaned

    # ------------------------------------------------------------------
    # Быстрая дорожка Комментатора (15.8б)
    # ------------------------------------------------------------------

    async def run_comment_lane(self, **senders) -> None:
        """Разбирать `comment_post` сразу, а не на тике.

        Первые комментарии под постом видят все, а тик приходит раз в 30 с —
        и задержка «от–до» ждала бы следующего. Дорожка — корутина рядом с
        циклом: спит на будильнике `_urgent`, который будят слушатель (после
        коммита постановки) и собственный таймер на ближайший `retry_after`
        отложенной задачи. Очередь при этом остаётся единственным источником
        правды: задача берётся тем же атомарным захватом, что у тика
        (`claim_next_job`, сужен видом), и исход пишется тем же
        `_execute_job`. Тик — страховка: всё, что дорожка не взяла, он
        подберёт как раньше.

        Задачи — по одной, в своей сессии (факт 4 CLAUDE.md): долгое в них —
        модель, а задержка «от–до» не ждётся, а откладывается, так что
        очередь из нескольких постов разбирается за секунды. Параллельные
        отправки одного аккаунта обошли бы суточный лимит 15.4.

        Отметку живости дорожка НЕ ставит: по ней видно, что идёт тик, и
        живая дорожка не должна прятать вставший тик. Ничего не делает, пока
        процесс не лидер — флаг выставляет цикл `run`.
        """
        while not self._stop.is_set():
            self._urgent.clear()
            wait: float | None = None
            if self._is_leader:
                try:
                    wait = await self._lane_pass(**senders)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — дорожка живёт дальше
                    logger.warning(
                        "быстрая дорожка Комментатора упала: %s", redact(_reason(exc))
                    )
                    wait = LANE_RETRY_INTERVAL
            if self._stop.is_set():
                break
            try:
                await asyncio.wait_for(self._urgent.wait(), timeout=wait)
            except TimeoutError:
                pass

    async def _lane_pass(self, **senders) -> float | None:
        """Один проход дорожки; через сколько секунд проснуться (None — до
        будильника)."""
        maker = self._sessionmaker or get_sessionmaker()
        async with maker() as db:
            for _ in range(LANE_MAX_JOBS):
                if self._stop.is_set() or not self._is_leader:
                    return None
                job = await claim_next_job(db, kind=LANE_KINDS)
                if job is None:
                    break
                await self._execute_job(db, job, **senders)
            else:
                return 0.0  # очередь не исчерпана — сразу новый проход
            due = await next_due(db, kind=LANE_KINDS)
        if due is None:
            return None
        left = (due - _utcnow()).total_seconds() + LANE_WAKE_SLACK
        return max(LANE_MIN_WAIT, left)

    def _ensure_lane(self, lane: asyncio.Task | None) -> asyncio.Task | None:
        """Поднять дорожку, если её нет или она умерла (ошибку — в лог)."""
        if not self._fast_lane:
            return None
        if lane is not None and lane.done():
            died = None if lane.cancelled() else lane.exception()
            if died is not None:
                logger.warning(
                    "быстрая дорожка Комментатора умерла: %s", redact(_reason(died))
                )
            lane = None
        if lane is None:
            lane = asyncio.create_task(self.run_comment_lane())
        return lane

    # ------------------------------------------------------------------
    # Цикл
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Цикл до request_stop; в finally — close пула ВСЕГДА (и при
        падении тика тоже): чужие MTProto-сессии нельзя бросать живыми."""
        lane: asyncio.Task | None = None
        try:
            while not self._stop.is_set():
                lane = self._ensure_lane(lane)
                # Guard failures terminate the process and close Telegram clients.
                # They must not be swallowed as recoverable poll errors.
                if self._leadership is not None and not await self._leadership():
                    self._is_leader = False
                    try:
                        await asyncio.wait_for(
                            self._stop.wait(), timeout=self._tick_interval
                        )
                    except TimeoutError:
                        pass
                    continue
                if not self._is_leader:
                    # стал лидером — дорожка разбирает то, что уже в очереди
                    self._is_leader = True
                    self.wake_comment_lane()
                try:
                    await self._tick()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — процесс живёт дальше
                    logger.warning("тик воркера упал: %s", redact(_reason(exc)))
                # спим, но просыпаемся от SIGTERM немедленно
                try:
                    await asyncio.wait_for(
                        self._stop.wait(), timeout=self._tick_interval
                    )
                except TimeoutError:
                    pass
        finally:
            self._is_leader = False
            if lane is not None:
                lane.cancel()
                try:
                    await lane
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass  # закрыть пул важнее исхода дорожки
            await self.pool.close()
            logger.info("воркер остановлен, пул закрыт")


async def _amain() -> None:
    # стартовые барьеры те же, что у web (3.4): без ключа шифрования
    # воркер не расшифрует сессии; без базы нечего опрашивать.
    validate_encryption_key()
    install_log_redaction()  # 9.4: секрет не уйдёт в stdout ни из чьего лога
    get_sessionmaker()  # громкий отказ без DATABASE_URL (урок 2026-09-02)

    worker = Worker()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, worker.request_stop)

    # flush=True: piped stdout буферизуется — супервайзер (и тест)
    # ждут строку готовности, без flush она не приедет до смерти процесса
    print("воркер стартовал: цикл опроса, SIGTERM — graceful shutdown", flush=True)
    logger.info("воркер запущен, интервал тика %.0fs", TICK_INTERVAL)
    maker = get_sessionmaker()
    async with maker() as db:
        engine = db.bind
        if not isinstance(engine, AsyncEngine):
            await worker.pool.close()
            raise RuntimeError("worker database is not an async engine")
        if engine.dialect.name == "postgresql":
            # Dedicated connection owns a session advisory lock throughout the
            # Telegram pool lifetime. Standby deployments do not connect clients.
            async with engine.connect() as connection:
                await connection.execution_options(isolation_level="AUTOCOMMIT")
                leadership = PostgresLeadership(connection)
                acquired = await leadership.acquire(
                    worker._stop, retry_interval=LEADER_RETRY_INTERVAL
                )
                if not acquired:
                    await worker.pool.close()
                    return
                worker._leadership = leadership.check
                await _listen_for_jobs(connection, worker)
                try:
                    await worker.run()
                finally:
                    try:
                        await leadership.release()
                    except Exception:  # noqa: BLE001 - invalidation releases lock
                        logger.warning("не удалось явно освободить leader lock")
                    finally:
                        # Discard physical connection; a pooled session must never
                        # retain our advisory lock after this process stops.
                        await connection.invalidate()
        else:
            from app.config import get_settings

            if get_settings().is_production:
                await worker.pool.close()
                raise RuntimeError(
                    "production worker requires PostgreSQL advisory leader lock"
                )
            logger.warning(
                "SQLite worker has no cross-process leader guarantee; "
                "development and tests only"
            )
            await worker.run()


async def _listen_for_jobs(connection, worker: Worker) -> None:
    """LISTEN на канале очереди: web ставит `bot_action` (15.9) и шлёт NOTIFY,
    воркер будит быструю дорожку — нажатие исполняется за секунды, а не на
    тике. Слушает соединение блокировки лидерства: оно выделенное, живёт
    ровно столько, сколько лидерство, и в AUTOCOMMIT. Не вышло — не беда:
    задачу подберёт тик.
    """
    try:
        raw = await connection.get_raw_connection()
        driver: Any = raw.driver_connection
        await driver.add_listener(
            JOBS_CHANNEL, lambda *_args: worker.wake_comment_lane()
        )
    except Exception as exc:  # noqa: BLE001 — страховка — тик
        logger.warning("LISTEN очереди не поставлен: %s", redact(_reason(exc)))


class PostgresLeadership:
    """Один активный воркер на базу. Потеря соединения трактуется как
    потеря лидерства: отказ в сторону остановки, а не двойной работы."""

    LOCK_ID = 846352910

    def __init__(self, connection):
        self.connection = connection
        self.acquired = False

    async def acquire(
        self, stop: asyncio.Event, *, retry_interval: float = LEADER_RETRY_INTERVAL
    ) -> bool:
        """Дождаться исключительного владения — до этого Worker.run не стартует.

        Блокировка привязана к этому выделенному соединению PostgreSQL.
        Поэтому при выкатке новый процесс простаивает, пока старый воркер
        не отключит все Telegram-клиенты и не отпустит блокировку — двух
        владельцев одного auth-key не возникает даже на секунду.
        """
        while not stop.is_set():
            self.acquired = bool(
                await self.connection.scalar(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": self.LOCK_ID}
                )
            )
            if self.acquired:
                return True
            if retry_interval <= 0:
                await asyncio.sleep(0)
                continue
            try:
                await asyncio.wait_for(stop.wait(), timeout=retry_interval)
            except TimeoutError:
                pass
        return False

    async def check(self) -> bool:
        if not self.acquired:
            return False
        await self.connection.execute(text("SELECT 1"))
        return True

    async def release(self) -> None:
        """Явно освободить блокировку до возврата физического соединения."""
        if not self.acquired:
            return
        try:
            await self.connection.scalar(
                text("SELECT pg_advisory_unlock(:key)"), {"key": self.LOCK_ID}
            )
        finally:
            self.acquired = False


def main() -> None:
    asyncio.run(_amain())


if __name__ == "__main__":
    main()
