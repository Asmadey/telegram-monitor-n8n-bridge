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
каждый Комментатор, где канал включён.

**Отсеянный фильтром пост виден владельцу (15.27).** Стоп-слово, пересланный
пост, пост без текста — строка `comment_log` (`skipped`, `skip_reason`) через
`claim_post` с ключом поста и событие `COMMENTER_SKIPPED_FILTER` в «Логах».
Причины постоянные: пересланный пост не перестанет быть пересланным, и ключ,
закрывающий пост навсегда, здесь — то, что нужно (повтор события не плодит
строк). Пишется только свежий пост: «старше 15 минут» не пишется — догон
после перезапуска засорял бы журнал. Строка — на каждый источник, где канал
включён; выключенный источник отсеянного поста не видит. Ошибка записи
журнала обработчик не роняет.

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

**Ответы на ответы (15.10).** У тенанта, где хотя бы у одного активного
Комментатора включено «Отвечать на ответы», тот же обработчик слушает и
группы обсуждения — те, где лежат наши сообщения за последние
`REPLY_LISTEN_WINDOW` (строки `comment_log` с `comment_message_id`). Набор
групп сверяется на тике вместе с каналами, идемпотентно. Сообщение группы —
кандидат, только если оно ПРЯМО отвечает нашему сообщению
(`reply_to.reply_to_msg_id` = наш `comment_message_id` в этой группе).

**Ветка** — наш корневой комментарий под постом (`kind='comment'`) и наши
ответы с `parent_id` = он. Ответ на наш ответ принадлежит ветке его корня.
Потолки — 1 наш ответ одному человеку в ветке и 3 в ветке — проверяются до
постановки задачи (по строкам журнала и ещё не начатым задачам) и ещё раз
конвейером перед записью строки. Держит их код, а не база: «не больше трёх»
уникальным индексом не выражается, а задачи Комментатора исполняются строго
по одной (замок `_comment_lock` воркера) — между проверкой и вставкой
второго исполнителя нет. База держит только ключ «на это сообщение уже
отвечали» — от повтора обновления Telegram.

Догона у ответов нет: реплика старше 15 минут не отвечается, а к
перезапуску воркера свежих почти не остаётся.

**Собеседник (15.36).** Группы активных Собеседников (`interlocutor`) — в
том же наборе чатов того же обработчика (`talk`); их сообщения уходят в
`on_chat_message`, которое живёт в `interlocutor_listener.InterlocutorListener`
(подкласс: воркер создаёт его). Здесь — только сверка набора и развилка.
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
from app.services import post_filter
from app.services.factcheck import post_links
from app.services.jobs import (
    STATUS_FAILED,
    STATUS_PENDING,
    STATUS_RUNNING,
    enqueue_job,
)
from app.services.journal import add_log
from app.services.outbound import OUT_STATUSES, account_retry_after, claim_post
from app.services.tg_pool import flood_guarded_call

logger = logging.getLogger(__name__)

KIND_COMMENT_POST = "comment_post"
KIND_COMMENT_REPLY = "comment_reply"
ACTION_COMMENTER = "commenter"
ACTION_INTERLOCUTOR = "interlocutor"
# Событие «Логов» (сценарий `commenter`): пост отсеян фильтром слушателя
# (15.27). Остальные `COMMENTER_*` — в commenter_pipeline.
EVENT_SKIPPED_FILTER = "COMMENTER_SKIPPED_FILTER"
# Причины `skip_reason`, которые пишутся в журнал (решение владельца, 15.27).
# Стоп-слово пишется отдельно — оно у каждого источника своё.
FWD_REASON = "пересланный пост"
EMPTY_REASON = "пост без текста"
JOURNALED_REASONS = frozenset({FWD_REASON, EMPTY_REASON})

# Группы обсуждения слушаются, пока в них есть наше сообщение моложе недели.
# Обсуждение под постом живёт часы, редко дни: через неделю ответ на наш
# комментарий почти не приходит, а набор чатов и выборка сверки растут с
# каждым днём окна. Неделя — с запасом на пост, который обсуждают долго.
REPLY_LISTEN_WINDOW = datetime.timedelta(days=7)
# Потолки ветки (решение владельца).
MAX_REPLIES_PER_THREAD = 3
MAX_REPLIES_PER_PERSON = 1
# Реплика человека хранится для бота и модели не длиннее — это цитата.
REPLY_TEXT_KEPT = 2000
# get_sender по кэшу: если сущности нет, Telethon идёт в Telegram — недолго.
SENDER_TIMEOUT = 10.0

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
        return FWD_REASON
    if not post_text(message):
        return EMPTY_REASON
    date = _aware(getattr(message, "date", None))
    if date is None:
        return "у поста нет даты"
    if (now or _utcnow()) - date > FRESH_FOR:
        return "пост старше 15 минут"
    return None


def is_fresh(message, *, now: datetime.datetime | None = None) -> bool:
    date = _aware(getattr(message, "date", None))
    return date is not None and (now or _utcnow()) - date <= FRESH_FOR


def post_link(username: str | None, chat_id: int, post_id: int) -> str:
    """Ссылка на пост; у приватного канала — через `t.me/c/<id>`."""
    if username:
        return f"https://t.me/{username}/{post_id}"
    bare = utils.resolve_id(chat_id)[0] if chat_id < 0 else chat_id
    return f"https://t.me/c/{bare}/{post_id}"


def stop_word_hit(text: str, words: list[str]) -> str | None:
    return post_filter.word_hit(text, words)


def replied_to(message) -> int | None:
    """id сообщения, на которое ПРЯМО отвечает `message`, или None."""
    target = getattr(getattr(message, "reply_to", None), "reply_to_msg_id", None)
    return target if isinstance(target, int) else None


def reply_skip_reason(
    message, sender, *, now: datetime.datetime | None = None
) -> str | None:
    """Почему реплике в группе не отвечаем — или None. Без базы: «сам»
    по id аккаунта и потолки ветки проверяются потом."""
    if getattr(message, "out", False):
        return "своё сообщение"
    if not isinstance(getattr(message, "from_id", None), types.PeerUser):
        # от имени канала или группы (анонимный админ, связанный канал)
        return "сообщение от имени канала или группы"
    if sender is None:
        return "отправитель неизвестен"
    if getattr(sender, "bot", False):
        return "сообщение бота"
    if not post_text(message):
        return "реплика без текста"
    date = _aware(getattr(message, "date", None))
    if date is None:
        return "у реплики нет даты"
    if (now or _utcnow()) - date > FRESH_FOR:
        return "реплика старше 15 минут"
    return None


def counts_toward_caps(row: CommentLog) -> bool:
    """Наш ответ, который занимает место в потолках ветки: ушёл, ждёт
    подтверждения или ушёл ли — неизвестно. Пропуск, отказ владельца и
    ошибка до отправки места не занимают — сообщения от нас нет."""
    return (
        row.status == "awaiting"
        or row.status in OUT_STATUSES
        or row.sent_at is not None
        or row.comment_message_id is not None
    )


async def reply_cap_reason(
    db,
    user_id: int,
    root_id: int,
    sender_id: int,
    *,
    pending_senders: list[int] | None = None,
) -> str | None:
    """Потолки ветки: 1 наш ответ человеку, 3 — всего. `pending_senders` —
    кому уже поставлены, но ещё не начаты ответы."""
    senders = [
        row.reply_to_sender_id
        for row in await db.scalars(
            TenantRepo(db, user_id)
            .query(CommentLog)
            .where(CommentLog.kind == "reply", CommentLog.parent_id == root_id)
        )
        if counts_toward_caps(row)
    ]
    senders += list(pending_senders or [])
    if senders.count(sender_id) >= MAX_REPLIES_PER_PERSON:
        return "этому человеку в ветке уже ответили"
    if len(senders) >= MAX_REPLIES_PER_THREAD:
        return f"в ветке уже {MAX_REPLIES_PER_THREAD} наших ответа"
    return None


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
    # группы обсуждения (15.10) — подмножество `chats`
    groups: frozenset[int] = frozenset()
    # группы Собеседников (15.36) — подмножество `chats`, id как в базе
    talk: frozenset[int] = frozenset()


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

    async def _wanted_groups(self, db) -> dict[int, set[int]]:
        """{user_id: {id группы обсуждения}} — где ждать ответов (15.10).

        Группа — там, где лежит наше сообщение (`comment_message_id`),
        отправленное за `REPLY_LISTEN_WINDOW`, у источника-Комментатора,
        который включён, не на паузе и с «Отвечать на ответы».
        """
        now = _utcnow()
        rows = await db.execute(
            select(
                CommentLog.user_id,
                CommentLog.discussion_chat_id,
                CommenterSettings.paused_until,
            )
            .join(Monitor, Monitor.id == CommentLog.monitor_id)
            .join(CommenterSettings, CommenterSettings.monitor_id == Monitor.id)
            .where(
                Monitor.action_kind == ACTION_COMMENTER,
                Monitor.is_active.is_(True),
                CommenterSettings.replies_enabled.is_(True),
                CommentLog.discussion_chat_id.is_not(None),
                CommentLog.comment_message_id.is_not(None),
                CommentLog.sent_at >= now - REPLY_LISTEN_WINDOW,
            )
            .distinct()
        )
        groups: dict[int, set[int]] = {}
        for user_id, chat_id, paused_until in rows:
            until = _aware(paused_until)
            if until is not None and until > now:
                continue
            groups.setdefault(user_id, set()).add(int(chat_id))
        return groups

    async def _wanted_talk(self, db) -> dict[int, set[int]]:
        """{user_id: {id группы}} — группы Собеседников (15.36): источник
        включён и не на паузе, группа включена проверкой и с известным id.
        Мимо `TenantRepo` — по той же причине, что `_wanted`."""
        now = _utcnow()
        rows = await db.execute(
            select(
                Monitor.user_id,
                MonitorChannel.chat_id,
                CommenterSettings.paused_until,
            )
            .join(MonitorChannel, MonitorChannel.monitor_id == Monitor.id)
            .outerjoin(CommenterSettings, CommenterSettings.monitor_id == Monitor.id)
            .where(
                Monitor.action_kind == ACTION_INTERLOCUTOR,
                Monitor.is_active.is_(True),
                MonitorChannel.is_active.is_(True),
                MonitorChannel.chat_id.is_not(None),
            )
        )
        talk: dict[int, set[int]] = {}
        for user_id, chat_id, paused_until in rows:
            until = _aware(paused_until)
            if until is not None and until > now:
                continue
            talk.setdefault(user_id, set()).add(int(chat_id))
        return talk

    async def reconcile(self, db) -> dict[str, int]:
        """Привести обработчики к базе. Упавший тенант не роняет остальных."""
        wanted = await self._wanted(db)
        groups = await self._wanted_groups(db)
        talk = await self._wanted_talk(db)
        # снимок сделан — читающая транзакция тика не держится на время сети
        await db.commit()
        users = set(wanted) | set(groups) | set(talk)
        for user_id in sorted((self._pinned | set(self._registered)) - users):
            await self._detach(user_id)
        for user_id in sorted(users):
            channels = wanted.get(user_id, {})
            try:
                await self._attach(
                    db,
                    user_id,
                    channels,
                    frozenset(groups.get(user_id, ())),
                    frozenset(talk.get(user_id, ())),
                )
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

    async def _attach(
        self,
        db,
        user_id: int,
        channels: dict[int, dict],
        groups: frozenset[int] = frozenset(),
        talk: frozenset[int] = frozenset(),
    ) -> None:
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

        chats = frozenset(channels) | groups | talk
        if registration is not None and not fresh and registration.chats == chats:
            return  # уже слушает ровно это — повторный тик ничего не плодит

        if registration is not None:
            try:
                registration.client.remove_event_handler(registration.handler)
            except Exception as exc:  # noqa: BLE001 — старый клиент мог умереть
                logger.debug("старый обработчик не снят: %s", type(exc).__name__)
        handler = self._make_handler(user_id)
        client.add_event_handler(handler, events.NewMessage(chats=sorted(chats)))
        self._registered[user_id] = _Registration(client, handler, chats, groups, talk)
        logger.info(
            "слушатель тенанта %s: каналов %d, групп обсуждения %d, групп "
            "Собеседника %d",
            user_id,
            len(channels),
            len(groups),
            len(talk),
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
                    registration = self._registered.get(user_id)
                    if registration is not None and registration.talk.intersection(
                        chat_keys(int(event.chat_id))
                    ):
                        # группа Собеседника (15.36): сообщения участников
                        await self.on_chat_message(
                            user_id, event.chat_id, event.message
                        )
                        return
                    # группа обсуждения: только ответы на наши сообщения (15.10)
                    if registration is not None and registration.groups:
                        await self.on_reply(user_id, event.chat_id, event.message)
                    return
                await self.on_message(user_id, event.chat_id, event.message)
            except Exception as exc:  # noqa: BLE001 — цикл обновлений живёт дальше
                logger.warning(
                    "обработчик поста тенанта %s упал: %s", user_id, type(exc).__name__
                )

        return _on_new_message

    async def on_chat_message(self, user_id: int, chat_id: int, message) -> int:
        """Сообщение группы Собеседника — `InterlocutorListener` (15.36)."""
        return 0

    async def on_message(self, user_id: int, chat_id: int, message) -> int:
        """Поставить `comment_post` по каждому Комментатору канала. Сколько
        поставлено."""
        post_id = getattr(message, "id", None)
        reason = skip_reason(message)
        if reason is not None:
            logger.info(
                "Комментатор: пост %s канала %s пропущен — %s", post_id, chat_id, reason
            )
            if (
                reason in JOURNALED_REASONS
                and isinstance(post_id, int)
                and is_fresh(message)
            ):
                await self._journal_filtered(user_id, chat_id, message, reason)
            return 0
        text = post_text(message)
        # Ссылки поста — кодом и сразу (15.19): скрытый адрес слова-ссылки
        # живёт в сущностях сообщения, а в задачу уходит только текст.
        links = post_links(text, getattr(message, "entities", None))
        post_date = _aware(message.date)
        # skip_reason пост без даты уже отсёк; без id адресовать нечего
        if post_date is None or not isinstance(post_id, int):
            return 0

        queued = 0
        async with self._lock(user_id):
            maker = self._sessionmaker()
            async with maker() as db:
                for target in await self._targets(db, user_id, chat_id):
                    if await self._already(db, user_id, target, post_id):
                        continue
                    hit = stop_word_hit(text, target["stop_words"])
                    if hit is not None:
                        logger.info(
                            "Комментатор %s: пост %s пропущен — стоп-слово",
                            target["monitor_public_id"],
                            post_id,
                        )
                        await self._skip(
                            db,
                            user_id,
                            target,
                            post_id=post_id,
                            post_date=post_date,
                            reason=f"стоп-слово: {hit}",
                        )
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
                            "links": links,
                            "channel_username": target["channel_username"],
                        },
                    )
                    queued += 1
        if queued and self._on_enqueued is not None:
            # enqueue_job коммитит каждую задачу — здесь они уже в базе
            self._on_enqueued()
        return queued

    async def _journal_filtered(
        self, user_id: int, chat_id: int, message, reason: str
    ) -> None:
        """Пост отсеян фильтром до источников — строка на каждый источник."""
        async with self._lock(user_id):
            maker = self._sessionmaker()
            async with maker() as db:
                try:
                    targets = await self._targets(db, user_id, chat_id)
                except Exception as exc:  # noqa: BLE001 — журнал не роняет обработчик
                    logger.warning(
                        "пропуск поста тенанта %s не записан: %s",
                        user_id,
                        type(exc).__name__,
                    )
                    return
                for target in targets:
                    await self._skip(
                        db,
                        user_id,
                        target,
                        post_id=message.id,
                        post_date=_aware(message.date),
                        reason=reason,
                    )

    async def _skip(
        self,
        db,
        user_id: int,
        target: dict,
        *,
        post_id: int,
        post_date: datetime.datetime | None,
        reason: str,
    ) -> None:
        """Строка `skipped` журнала источника и событие «Логов» (15.27).

        Ключ поста — тот же, что у конвейера: повтор события строк не плодит.
        Ошибка записи — предупреждение, а не падение: отсев важнее журнала.
        """
        username = target["channel_username"]
        url = post_link(username, target["chat_id"], post_id)
        try:
            entry = await claim_post(
                db,
                user_id=user_id,
                monitor_id=target["monitor_id"],
                chat_id=target["chat_id"],
                post_id=post_id,
                status="skipped",
                skip_reason=reason,
                channel_id=target["channel_id"],
                chat_title=target["title"],
                channel_url=f"https://t.me/{username}" if username else None,
                post_url=url,
                post_date=post_date,
                mode=target["mode"],
            )
            if entry is None:
                return  # пост уже в журнале — повтор события
            await add_log(
                db,
                user_id,
                EVENT_SKIPPED_FILTER,
                f"Пропущен: {reason}. Источник «{target['monitor_title']}», "
                f"канал «{target['title']}». Пост: {url}",
                status="SKIPPED",
                chat_id=target["chat_id"],
                chat_title=target["title"],
                scenario=ACTION_COMMENTER,
            )
        except Exception as exc:  # noqa: BLE001 — журнал не роняет обработчик
            # откат аннулирует сессию целиком (факт 4) — цели сняты в словари
            await db.rollback()
            logger.warning(
                "пропуск поста %s тенанта %s не записан: %s",
                post_id,
                user_id,
                type(exc).__name__,
            )

    # ------------------------------------------------------------------
    # Ответы на ответы (15.10)
    # ------------------------------------------------------------------

    async def _sender(self, message):
        """Отправитель реплики: из события, иначе из кэша Telethon."""
        sender = getattr(message, "sender", None)
        get_sender = getattr(message, "get_sender", None)
        if sender is not None or not callable(get_sender):
            return sender
        try:
            async with asyncio.timeout(SENDER_TIMEOUT):
                return await get_sender()
        except Exception as exc:  # noqa: BLE001 — неизвестный = не отвечаем
            logger.info("отправитель реплики не узнан: %s", type(exc).__name__)
            return None

    async def on_reply(self, user_id: int, chat_id: int, message) -> int:
        """Поставить `comment_reply` на прямой ответ нашему сообщению в
        группе обсуждения. Сколько поставлено (0 или 1)."""
        message_id = getattr(message, "id", None)
        target = replied_to(message)
        if not isinstance(message_id, int) or target is None:
            return 0  # не ответ — обычная реплика в обсуждении
        reason = reply_skip_reason(message, await self._sender(message))
        if reason is not None:
            logger.info(
                "Комментатор: реплика %s в группе %s не отвечается — %s",
                message_id,
                chat_id,
                reason,
            )
            return 0
        sender_id = int(getattr(message, "sender_id", 0) or 0)
        reply_date = _aware(message.date)
        if reply_date is None or sender_id <= 0:
            return 0

        async with self._lock(user_id):
            maker = self._sessionmaker()
            async with maker() as db:
                thread = await self._thread(db, user_id, chat_id, target, sender_id)
                if thread is None:
                    return 0
                if await self._reply_already(db, user_id, chat_id, message_id):
                    return 0
                pending = await self._pending_replies(db, user_id, thread["root_id"])
                cap = await reply_cap_reason(
                    db,
                    user_id,
                    thread["root_id"],
                    sender_id,
                    pending_senders=pending,
                )
                if cap is not None:
                    logger.info(
                        "Комментатор %s: реплика %s не отвечается — %s",
                        thread["monitor_public_id"],
                        message_id,
                        cap,
                    )
                    return 0
                await enqueue_job(
                    db,
                    user_id=user_id,
                    kind=KIND_COMMENT_REPLY,
                    payload={
                        **thread,
                        "discussion_chat_id": int(chat_id),
                        "reply_to_message_id": message_id,
                        "reply_to_sender_id": sender_id,
                        "reply_date": reply_date.isoformat(),
                        "text": post_text(message)[:REPLY_TEXT_KEPT],
                    },
                )
        if self._on_enqueued is not None:
            self._on_enqueued()
        return 1

    async def _thread(
        self, db, user_id: int, chat_id: int, target: int, sender_id: int
    ) -> dict | None:
        """Ветка, в которую пришёл ответ, — или None, если отвечать не нам,
        не надо (ответы выключены, источник выключен или на паузе) или это
        мы сами."""
        repo = TenantRepo(db, user_id)
        ours = (
            await db.scalars(
                repo.query(CommentLog)
                .where(
                    CommentLog.discussion_chat_id.in_(chat_keys(chat_id)),
                    CommentLog.comment_message_id == target,
                )
                .order_by(CommentLog.id)
                .limit(1)
            )
        ).first()
        if ours is None:
            return None  # ответ на чужое сообщение
        root = ours
        if ours.kind == "reply":
            if ours.parent_id is None:
                return None
            root = (
                await db.scalars(
                    repo.query(CommentLog).where(CommentLog.id == ours.parent_id)
                )
            ).first()
        if root is None or root.kind != "comment" or root.monitor_id is None:
            return None
        source = (
            await db.scalars(
                repo.query(Monitor).where(
                    Monitor.id == root.monitor_id,
                    Monitor.action_kind == ACTION_COMMENTER,
                    Monitor.is_active.is_(True),
                )
            )
        ).first()
        settings = (
            await db.scalars(
                repo.query(CommenterSettings).where(
                    CommenterSettings.monitor_id == root.monitor_id
                )
            )
        ).first()
        if source is None or settings is None or not settings.replies_enabled:
            return None
        until = _aware(settings.paused_until)
        if until is not None and until > _utcnow():
            return None
        account = (await db.scalars(repo.query(TelegramAccount).limit(1))).first()
        own_id = account.tg_user_id if account is not None else None
        if own_id is not None and own_id == sender_id:
            return None  # сами себе не отвечаем
        return {
            "monitor_public_id": source.public_id,
            "root_id": root.id,
            "replied_id": ours.id,
        }

    async def _reply_already(
        self, db, user_id: int, chat_id: int, message_id: int
    ) -> bool:
        """На это сообщение уже отвечали или ответ уже в очереди."""
        repo = TenantRepo(db, user_id)
        keys = chat_keys(chat_id)
        logged = (
            await db.scalars(
                repo.query(CommentLog)
                .where(
                    CommentLog.kind == "reply",
                    CommentLog.discussion_chat_id.in_(keys),
                    CommentLog.reply_to_message_id == message_id,
                )
                .limit(1)
            )
        ).first()
        if logged is not None:
            return True
        since = _utcnow() - DEDUP_WINDOW
        for payload in await self._reply_jobs(db, user_id, since=since):
            if (
                payload.get("discussion_chat_id") in keys
                and payload.get("reply_to_message_id") == message_id
            ):
                return True
        return False

    async def _pending_replies(self, db, user_id: int, root_id: int) -> list[int]:
        """Кому в ветке ответ поставлен, но строки журнала ещё нет."""
        return [
            int(payload.get("reply_to_sender_id") or 0)
            for payload in await self._reply_jobs(
                db, user_id, statuses=(STATUS_PENDING, STATUS_RUNNING)
            )
            if payload.get("root_id") == root_id and payload.get("entry_id") is None
        ]

    async def _reply_jobs(
        self,
        db,
        user_id: int,
        *,
        since: datetime.datetime | None = None,
        statuses: tuple[str, ...] | None = None,
    ) -> list[dict]:
        stmt = TenantRepo(db, user_id).query(Job).where(Job.kind == KIND_COMMENT_REPLY)
        if statuses is not None:
            stmt = stmt.where(Job.status.in_(statuses))
        else:
            stmt = stmt.where(Job.status != STATUS_FAILED)
        if since is not None:
            stmt = stmt.where(Job.created_at >= since)
        payloads = []
        for job in await db.scalars(stmt):
            try:
                payload = json.loads(job.payload_json or "{}")
            except ValueError:
                continue
            if isinstance(payload, dict):
                payloads.append(payload)
        return payloads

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
        settings = {
            row.monitor_id: row
            for row in await db.scalars(
                repo.query(CommenterSettings).where(
                    CommenterSettings.monitor_id.in_(sources)
                )
            )
        }
        paused = {
            monitor_id
            for monitor_id, row in settings.items()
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
                "monitor_title": sources[channel.monitor_id].title,
                "mode": (
                    settings[channel.monitor_id].mode
                    if channel.monitor_id in settings
                    else "approve"
                ),
                "title": channel.chat_title or channel.chat_target,
                # Стоп-слова фильтра перед ответом (15.31): бесплатны и
                # срабатывают первыми — до очереди и до d1.2-ultra. У «Без
                # фильтра» их нет; строка без конфига — перенос из
                # `monitors.stop_words`, как читал слушатель до 15.31.
                "stop_words": post_filter.config_of(
                    settings.get(channel.monitor_id),
                    sources[channel.monitor_id].stop_words,
                ).words_list(),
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
