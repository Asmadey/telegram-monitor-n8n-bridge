"""Слушатель push-обновлений Комментатора (задача 15.7).

Решение владельца: новый пост канала приходит от Telegram сам —
`events.NewMessage`, как уведомление на телефоне, — а не опросом. Отсюда
устройство.

**Закреплённый клиент.** Клиент тенанта, у которого есть хотя бы один
активный Комментатор (источник `commenter`, включён, не на паузе, хотя бы
один включённый канал с известным `chat_id`), закреплён в пуле: щётка простоя
и LRU его не трогают. Отключённый клиент обновлений не получает.

**Сверка на каждом тике лидера** (`reconcile`). Кто должен слушать и какие
каналы — по базе; с тем, что зарегистрировано, сравнивается по множеству
каналов и по самому объекту клиента. Совпало — ничего не делается (повторный
тик обработчиков не плодит). Набор каналов изменился — обработчик
перевешивается. Комментатор выключен — обработчик снимается, клиент
открепляется. Обработчик один на аккаунт, а не на источник: один канал в
двух Комментаторах — одно событие, две задачи.

**Обработчик** быстрый: ни Telegram, ни модели он не ждёт. Отсев — до
очереди (пост канала, не пересланный, с текстом, моложе 15 минут, без
стоп-слова своего источника). Прошедший пост — задача `comment_post` на
каждый Комментатор, где канал включён. Отсеянный НЕ пишет `comment_log`:
строка-ключ «один комментарий на пост» заблокировала бы пост навсегда.

Сессия БД у обработчика СВОЯ: он вызывается из цикла обновлений Telethon
параллельно тику, а `AsyncSession` одновременных операций не выдерживает
(факт 4 CLAUDE.md).

**Дубль события** (Telegram повторяет обновления при переподключении, догон
пересекается с push) отсекается дважды:

1. замок на аккаунт в процессе: два одновременных повтора иначе оба прошли
   бы проверку до вставки. Слушатель живёт только у лидера, процесс один —
   замка в памяти достаточно;
2. проверка по базе: строка `comment_log` этого поста (её пишет конвейер
   15.8 — постоянный ключ) ИЛИ задача `comment_post` того же (источник,
   канал, пост) в статусе кроме `failed`, созданная за последние полчаса.
   Окно ограничено свежестью: задача ставится только по посту моложе
   15 минут, и старее поста её быть не может. `done` учитывается намеренно:
   конвейер (15.8) завершает без строки журнала задачу, чей источник выключен
   или на паузе, и без неё догон после перезапуска ставил бы пост заново.
   `failed` не учитывается: упавшая задача повтору не мешает.

**Догон.** `StringSession` состояния обновлений не хранит, и `catch_up`
Telethon после перезапуска ничего не вернёт. Поэтому при (пере)подключении —
и только тогда — по каждому каналу читаются последние `CATCH_UP_LIMIT`
постов и проходят тот же путь, что push-событие. Это не опрос: повторная
сверка канал не читает.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from telethon import errors, events, utils
from telethon.tl import types

from app.db import TenantRepo
from app.models import (
    CommenterSettings,
    CommentLog,
    Job,
    Monitor,
    MonitorChannel,
    TelegramAccount,
)
from app.services.jobs import STATUS_FAILED, enqueue_job
from app.services.outbound import account_retry_after
from app.services.stopwords import parse_stop_words
from app.services.tg_pool import flood_guarded_call

logger = logging.getLogger(__name__)

KIND_COMMENT_POST = "comment_post"
ACTION_COMMENTER = "commenter"

# Пост старше — не комментируется (решение владельца): комментарий через
# полчаса после поста уже никто не прочтёт первым.
FRESH_FOR = datetime.timedelta(minutes=15)
# Окно поиска задачи-двойника: вдвое больше свежести, с запасом на расхождение
# часов Telegram и сервера.
DEDUP_WINDOW = datetime.timedelta(minutes=30)
# Догон читает столько последних постов канала — лёгкая сверка, а не опрос.
CATCH_UP_LIMIT = 5
# Постоянных клиентов больше — тревога: каждый держит соединение MTProto, и
# процесс воркера один.
MAX_PINNED_CLIENTS = 100
# Тревога повторяется не чаще раза в час, а не на каждом тике.
PINNED_ALARM_EVERY = 3600.0
# Равен TELEGRAM_TIMEOUT воркера: тот импортирует слушателя, обратный импорт
# дал бы цикл.
TELEGRAM_TIMEOUT = 60.0


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _aware(value: datetime.datetime | None) -> datetime.datetime | None:
    # SQLite отдаёт время без зоны, Postgres — с ней
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


def chat_keys(chat_id: int) -> list[int]:
    """Обе формы id канала: голая (`entity.id`) и помеченная (`-100…`).

    Проверка 15.6 запоминает `entity.id` — голый id, а событие Telegram
    несёт помеченный. Сравнение одной формы с другой молча теряло бы все
    посты канала.
    """
    keys = {chat_id}
    if chat_id < 0:
        keys.add(utils.resolve_id(chat_id)[0])
    else:
        keys.add(utils.get_peer_id(types.PeerChannel(chat_id)))
    return sorted(keys)


def post_text(message) -> str:
    """Текст поста без разметки (у медиа — подпись)."""
    return (getattr(message, "message", None) or "").strip()


def skip_reason(message, *, now: datetime.datetime | None = None) -> str | None:
    """Почему пост не идёт в очередь — или None. Стоп-слова — отдельно:
    они у каждого источника свои."""
    if not getattr(message, "post", False):
        return "не пост канала"
    if getattr(message, "fwd_from", None) is not None:
        return "пересланный пост"
    if not post_text(message):
        return "пост без текста"
    date = _aware(getattr(message, "date", None))
    if date is None:
        return "у поста нет даты"
    if (now or _utcnow()) - date > FRESH_FOR:
        return "пост старше 15 минут"
    return None


def stop_word_hit(text: str, words: list[str]) -> str | None:
    lowered = text.lower()
    return next((word for word in words if word in lowered), None)


async def _timed(awaitable: Awaitable, what: str):
    guard = asyncio.timeout(TELEGRAM_TIMEOUT)
    try:
        async with guard:
            return await awaitable
    except TimeoutError:
        if guard.expired():
            raise TimeoutError(f"тайм-аут {TELEGRAM_TIMEOUT:g} с: {what}") from None
        raise


@dataclass
class _Registration:
    """Обработчик, висящий на клиенте аккаунта, и каналы, которые он слушает."""

    client: Any
    handler: Callable[[Any], Awaitable[None]]
    chats: frozenset[int]


class CommenterListener:
    def __init__(
        self,
        *,
        pool,
        telegram,
        sessionmaker: Callable[[], Any],
        resolve: Callable[[Any, dict], Awaitable[Any]],
        clock: Callable[[], float] = time.monotonic,
        on_enqueued: Callable[[], None] | None = None,
    ):
        self.pool = pool
        # Будильник быстрой дорожки (15.8б): зовётся ПОСЛЕ коммита постановки,
        # иначе дорожка проснётся раньше, чем задача станет видна.
        self._on_enqueued = on_enqueued
        self.telegram = telegram
        # фабрика фабрики: сессиймейкер воркера разрешается лениво
        self._sessionmaker = sessionmaker
        self._resolve = resolve
        self._clock = clock
        self._registered: dict[int, _Registration] = {}
        self._pinned: set[int] = set()
        self._locks: dict[int, asyncio.Lock] = {}
        self._alarmed_at: float | None = None

    def _lock(self, user_id: int) -> asyncio.Lock:
        lock = self._locks.get(user_id)
        if lock is None:
            lock = self._locks[user_id] = asyncio.Lock()
        return lock

    # ------------------------------------------------------------------
    # Сверка
    # ------------------------------------------------------------------

    async def _wanted(self, db) -> dict[int, dict[int, dict]]:
        """{user_id: {chat_id: канал}} — кто должен слушать и что.

        Запрос по всем тенантам, мимо `TenantRepo` — как у расписания: это
        обход работы воркера, а не чтение данных одного тенанта. Обработчик
        перечитывает каналы уже через `TenantRepo` своего владельца.
        """
        now = _utcnow()
        rows = await db.execute(
            select(
                Monitor.user_id,
                MonitorChannel.chat_id,
                MonitorChannel.chat_target,
                CommenterSettings.paused_until,
            )
            .join(MonitorChannel, MonitorChannel.monitor_id == Monitor.id)
            .outerjoin(CommenterSettings, CommenterSettings.monitor_id == Monitor.id)
            .where(
                Monitor.action_kind == ACTION_COMMENTER,
                Monitor.is_active.is_(True),
                MonitorChannel.is_active.is_(True),
                MonitorChannel.chat_id.is_not(None),
            )
        )
        wanted: dict[int, dict[int, dict]] = {}
        for user_id, chat_id, chat_target, paused_until in rows:
            until = _aware(paused_until)
            if until is not None and until > now:
                continue
            wanted.setdefault(user_id, {}).setdefault(
                int(chat_id), {"chat_id": int(chat_id), "chat_target": chat_target}
            )
        return wanted

    async def reconcile(self, db) -> dict[str, int]:
        """Привести обработчики к базе. Упавший тенант не роняет остальных."""
        wanted = await self._wanted(db)
        # снимок сделан — читающая транзакция тика не держится на время сети
        await db.commit()
        for user_id in sorted((self._pinned | set(self._registered)) - set(wanted)):
            await self._detach(user_id)
        for user_id, channels in wanted.items():
            try:
                await self._attach(db, user_id, channels)
            except Exception as exc:  # noqa: BLE001 — один аккаунт не роняет тик
                # каналы сняты в словари до цикла — откат их не обесценит
                await db.rollback()
                logger.warning(
                    "слушатель тенанта %s не поднят: %s", user_id, type(exc).__name__
                )
        self._alarm()
        return {"listening": len(self._registered), "pinned": len(self._pinned)}

    async def _detach(self, user_id: int) -> None:
        registration = self._registered.pop(user_id, None)
        if registration is not None:
            try:
                registration.client.remove_event_handler(registration.handler)
            except Exception as exc:  # noqa: BLE001 — откреплять всё равно
                logger.warning(
                    "обработчик тенанта %s не снят: %s", user_id, type(exc).__name__
                )
        self._pinned.discard(user_id)
        self.pool.unpin(user_id)
        logger.info("слушатель Комментатора тенанта %s снят", user_id)

    async def _attach(self, db, user_id: int, channels: dict[int, dict]) -> None:
        registration = self._registered.get(user_id)
        if registration is None and await account_retry_after(db, user_id):
            # FloodWait ещё идёт: подключение — тоже запрос к Telegram
            return
        # закрепить ДО подключения: свежий клиент не должен попасть под LRU
        self.pool.pin(user_id)
        self._pinned.add(user_id)

        flooded: list[bool] = []

        async def _flood(exc: errors.FloodWaitError) -> None:
            flooded.append(True)
            await self._remember_flood(db, user_id, exc)

        client = await flood_guarded_call(
            lambda: _timed(
                self.telegram.client_for(db, user_id), "подключение аккаунта"
            ),
            on_flood_wait=_flood,
        )
        if client is None:
            if not flooded:
                # аккаунт не подключён — слушать нечем
                await self._detach(user_id)
            return

        fresh = registration is None or registration.client is not client
        is_connected = getattr(client, "is_connected", None)
        if callable(is_connected) and not is_connected():
            # Telethon сдался переподключаться — поднять заново
            await flood_guarded_call(
                lambda: _timed(client.connect(), "переподключение аккаунта"),
                on_flood_wait=_flood,
            )
            if flooded:
                return
            fresh = True

        chats = frozenset(channels)
        if registration is not None and not fresh and registration.chats == chats:
            return  # уже слушает ровно это — повторный тик ничего не плодит

        if registration is not None:
            try:
                registration.client.remove_event_handler(registration.handler)
            except Exception as exc:  # noqa: BLE001 — старый клиент мог умереть
                logger.debug("старый обработчик не снят: %s", type(exc).__name__)
        handler = self._make_handler(user_id)
        client.add_event_handler(handler, events.NewMessage(chats=sorted(chats)))
        self._registered[user_id] = _Registration(client, handler, chats)
        logger.info(
            "слушатель Комментатора тенанта %s: каналов %d", user_id, len(chats)
        )
        if fresh:
            await self._catch_up(db, client, user_id, list(channels.values()))

    async def _remember_flood(self, db, user_id: int, exc) -> None:
        account = (
            await db.scalars(TenantRepo(db, user_id).query(TelegramAccount))
        ).first()
        if account is not None:
            account.retry_after = _utcnow() + datetime.timedelta(
                seconds=max(1, getattr(exc, "seconds", 60) or 1)
            )
            await db.commit()
        logger.info("слушатель тенанта %s: FloodWait, ждём", user_id)

    def _alarm(self) -> None:
        count = len(self._pinned)
        if count <= MAX_PINNED_CLIENTS:
            self._alarmed_at = None
            return
        now = self._clock()
        if self._alarmed_at is not None and now - self._alarmed_at < PINNED_ALARM_EVERY:
            return
        self._alarmed_at = now
        logger.error(
            "Постоянных клиентов Комментатора %d — больше %d: каждый держит "
            "соединение MTProto в одном процессе воркера. Пора делить воркер "
            "или поднимать потолок осознанно.",
            count,
            MAX_PINNED_CLIENTS,
        )

    # ------------------------------------------------------------------
    # Догон при подключении
    # ------------------------------------------------------------------

    async def _catch_up(self, db, client, user_id: int, channels: list[dict]) -> int:
        """Последние посты каждого канала — тем же путём, что push-событие."""
        queued = 0
        flooded: list[bool] = []

        async def _flood(exc: errors.FloodWaitError) -> None:
            flooded.append(True)
            await self._remember_flood(db, user_id, exc)

        for spec in channels:

            async def _read(spec=spec):
                entity = await self._resolve(client, spec)
                return await _timed(
                    self.telegram.recent_posts(client, entity, limit=CATCH_UP_LIMIT),
                    f"догон канала {spec['chat_target']}",
                )

            try:
                messages = await flood_guarded_call(_read, on_flood_wait=_flood)
            except Exception as exc:  # noqa: BLE001 — канал не роняет догон
                logger.warning(
                    "догон канала %s тенанта %s не удался: %s",
                    spec["chat_id"],
                    user_id,
                    type(exc).__name__,
                )
                continue
            if flooded:
                break  # FloodWait — про весь аккаунт
            # старые сначала: очередь разбирается по порядку постановки
            for message in sorted(messages or [], key=lambda m: m.id):
                queued += await self.on_message(user_id, spec["chat_id"], message)
        if queued:
            logger.info("догон тенанта %s: в очередь %d постов", user_id, queued)
        return queued

    # ------------------------------------------------------------------
    # Обработчик
    # ------------------------------------------------------------------

    def _make_handler(self, user_id: int):
        async def _on_new_message(event) -> None:
            try:
                if getattr(event, "is_group", False):
                    return
                await self.on_message(user_id, event.chat_id, event.message)
            except Exception as exc:  # noqa: BLE001 — цикл обновлений живёт дальше
                logger.warning(
                    "обработчик поста тенанта %s упал: %s", user_id, type(exc).__name__
                )

        return _on_new_message

    async def on_message(self, user_id: int, chat_id: int, message) -> int:
        """Поставить `comment_post` по каждому Комментатору канала. Сколько
        поставлено."""
        post_id = getattr(message, "id", None)
        reason = skip_reason(message)
        if reason is not None:
            logger.info(
                "Комментатор: пост %s канала %s пропущен — %s", post_id, chat_id, reason
            )
            return 0
        text = post_text(message)
        post_date = _aware(message.date)
        # skip_reason пост без даты уже отсёк; без id адресовать нечего
        if post_date is None or not isinstance(post_id, int):
            return 0

        queued = 0
        async with self._lock(user_id):
            maker = self._sessionmaker()
            async with maker() as db:
                for target in await self._targets(db, user_id, chat_id):
                    hit = stop_word_hit(text, target["stop_words"])
                    if hit is not None:
                        logger.info(
                            "Комментатор %s: пост %s пропущен — стоп-слово",
                            target["monitor_public_id"],
                            post_id,
                        )
                        continue
                    if await self._already(db, user_id, target, post_id):
                        continue
                    await enqueue_job(
                        db,
                        user_id=user_id,
                        kind=KIND_COMMENT_POST,
                        payload={
                            "monitor_public_id": target["monitor_public_id"],
                            "channel_id": target["channel_id"],
                            "chat_id": target["chat_id"],
                            "post_id": post_id,
                            "post_date": post_date.isoformat(),
                            "text": text,
                            "channel_username": target["channel_username"],
                        },
                    )
                    queued += 1
        if queued and self._on_enqueued is not None:
            # enqueue_job коммитит каждую задачу — здесь они уже в базе
            self._on_enqueued()
        return queued

    async def _targets(self, db, user_id: int, chat_id: int) -> list[dict]:
        """Включённые каналы активных Комментаторов владельца с этим чатом.

        Перечитывается на каждом событии, а не берётся из снимка сверки:
        канал, выключенный проверкой 15.6 между тиками, не должен получить
        комментарий.
        """
        repo = TenantRepo(db, user_id)
        sources = {
            source.id: source
            for source in await db.scalars(
                repo.query(Monitor).where(
                    Monitor.action_kind == ACTION_COMMENTER,
                    Monitor.is_active.is_(True),
                )
            )
        }
        if not sources:
            return []
        paused = {
            row.monitor_id
            for row in await db.scalars(
                repo.query(CommenterSettings).where(
                    CommenterSettings.monitor_id.in_(sources)
                )
            )
            if (until := _aware(row.paused_until)) is not None and until > _utcnow()
        }
        channels = await db.scalars(
            repo.query(MonitorChannel)
            .where(
                MonitorChannel.monitor_id.in_(sources),
                MonitorChannel.is_active.is_(True),
                MonitorChannel.chat_id.in_(chat_keys(chat_id)),
            )
            .order_by(MonitorChannel.monitor_id, MonitorChannel.id)
        )
        return [
            {
                "monitor_id": channel.monitor_id,
                "monitor_public_id": sources[channel.monitor_id].public_id,
                "stop_words": parse_stop_words(
                    sources[channel.monitor_id].stop_words or ""
                ),
                "channel_id": channel.id,
                "chat_id": channel.chat_id,
                "channel_username": channel.chat_username,
            }
            for channel in channels
            if channel.monitor_id not in paused
        ]

    async def _already(self, db, user_id: int, target: dict, post_id: int) -> bool:
        """Пост уже в журнале или уже в очереди (см. «Дубль события»)."""
        repo = TenantRepo(db, user_id)
        logged = (
            await db.scalars(
                repo.query(CommentLog)
                .where(
                    CommentLog.monitor_id == target["monitor_id"],
                    CommentLog.chat_id == target["chat_id"],
                    CommentLog.post_id == post_id,
                    CommentLog.kind == "comment",
                )
                .limit(1)
            )
        ).first()
        if logged is not None:
            return True
        since = _utcnow() - DEDUP_WINDOW
        for job in await db.scalars(
            repo.query(Job).where(
                Job.kind == KIND_COMMENT_POST,
                Job.status != STATUS_FAILED,
                Job.created_at >= since,
            )
        ):
            try:
                payload = json.loads(job.payload_json or "{}")
            except ValueError:
                continue
            if (
                payload.get("monitor_public_id") == target["monitor_public_id"]
                and payload.get("chat_id") == target["chat_id"]
                and payload.get("post_id") == post_id
            ):
                return True
        return False
