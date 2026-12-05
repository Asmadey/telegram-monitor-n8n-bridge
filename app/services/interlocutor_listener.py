"""Слушатель групп Собеседника (задача 15.36).

Решения владельца (`docs/PLAN.md`, раздел 19, «Собеседник»). Механика
Комментатора переиспользуется, а не копируется: тот же обработчик на аккаунт
(`CommenterListener` — закреплённый клиент, сверка на тике, своя сессия БД в
обработчике, замок на аккаунт, защита от дубля). Группы Собеседников — в его
наборе чатов (`talk`), сообщения из них приходят сюда, в `on_chat_message`.

**Дешёвый отсев — до очереди и до модели.** Молча (без строки журнала): своё
сообщение (`out` или id нашего аккаунта), без текста, старше 15 минут —
догон и повторы засоряли бы журнал. Со строкой журнала без текста (автор,
время, причина): от имени канала или группы, бот, нет ключевых слов (фильтр
15.35 — у «Ключевых слов» это сам фильтр, у «Модели» — предфильтр).

**Контекст — кольцевой буфер в памяти воркера.** Каждое сообщение слушаемой
группы (и отсеянное тоже — оно часть беседы) ложится в буфер чата. Для
прошедшего отсев берутся N (`context_messages`) предыдущих. Буфер короче N
(после перезапуска) — дочитка `get_messages(limit=N, max_id=…)` через шлюз
с тайм-аутом; сообщение, на которое ответили, — из буфера или
`get_messages(ids=…)`. В Telegram ходят только ради прошедших отсев: на
каждое «привет» в группе запрос к Telegram — прямая дорога к FloodWait.
Сбой дочитки — не повод молчать: идёт то, что есть в буфере.

**Дубль события.** Строка журнала `kind='chat'` этого сообщения (ключ —
частичный уникальный индекс 15.34) или задача `interlocutor_message` того же
источника и сообщения моложе получаса — уже решено. Проверка дважды: до
дочитки (не ходить в Telegram зря) и под замком перед постановкой.

Прошедшее — задача `interlocutor_message` на каждый Собеседник группы и
будильник быстрой дорожки (15.8б).
"""

from __future__ import annotations

import datetime
import json
import logging
from collections import OrderedDict
from typing import Any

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
from app.services.commenter_listener import (
    ACTION_INTERLOCUTOR,
    DEDUP_WINDOW,
    FRESH_FOR,
    CommenterListener,
    _aware,
    _timed,
    _utcnow,
    chat_keys,
    post_text,
    replied_to,
)
from app.services.interlocutor import (
    COMMENT_KIND_CHAT,
    EVENT_SKIPPED_FILTER,
    KIND_INTERLOCUTOR_MESSAGE,
    MAX_CONTEXT_MESSAGES,
    MESSAGE_KEPT,
    SCENARIO,
    ChatLine,
    display_name,
    message_link,
)
from app.services.jobs import STATUS_FAILED, enqueue_job
from app.services.journal import add_log
from app.services.outbound import claim_post

logger = logging.getLogger(__name__)

# Буфер чата — с запасом над потолком контекста: в нём и сообщения, которые
# придут, пока задача ждёт очереди.
BUFFER_SIZE = MAX_CONTEXT_MESSAGES + 10

# Причины дешёвого отсева. Первые три — молча: журнал не засоряется своими
# сообщениями, пустыми и догоном после перезапуска.
OWN = "своё сообщение"
EMPTY = "сообщение без текста"
OLD = "сообщение старше 15 минут"
FROM_CHAT = "сообщение от имени канала или группы"
FROM_BOT = "сообщение бота"
NO_SENDER = "отправитель неизвестен"
SILENT = frozenset({OWN, EMPTY, OLD})


def chat_line(message) -> ChatLine | None:
    """Сообщение Telethon → строка контекста; без текста или id — None."""
    message_id = getattr(message, "id", None)
    text = post_text(message)
    if not isinstance(message_id, int) or not text:
        return None
    sender_id = getattr(message, "sender_id", None)
    return ChatLine(
        id=message_id,
        date=_aware(getattr(message, "date", None)),
        sender_id=int(sender_id) if isinstance(sender_id, int) else 0,
        name=display_name(getattr(message, "sender", None)),
        text=text[:MESSAGE_KEPT],
        reply_to=replied_to(message),
    )


def cheap_reason(
    message, sender, *, now: datetime.datetime | None = None
) -> str | None:
    """Почему сообщение группы не идёт дальше — или None. Без базы: «сам по
    id аккаунта» и ключевые слова (свои у каждого источника) — потом."""
    if getattr(message, "out", False):
        return OWN
    if not post_text(message):
        return EMPTY
    date = _aware(getattr(message, "date", None))
    if date is None or (now or _utcnow()) - date > FRESH_FOR:
        return OLD
    if not isinstance(getattr(message, "from_id", None), types.PeerUser):
        # анонимный админ, связанный канал, «от имени группы»
        return FROM_CHAT
    if sender is None:
        return NO_SENDER
    if getattr(sender, "bot", False):
        return FROM_BOT
    return None


class ChatBuffer:
    """Последние сообщения каждого слушаемого чата — в памяти воркера.

    Ключ — (тенант, id чата из события). Повтор события ничего не добавляет:
    строки лежат по id сообщения."""

    def __init__(self, size: int = BUFFER_SIZE):
        self.size = size
        self._chats: dict[tuple[int, int], OrderedDict[int, ChatLine]] = {}

    def add(self, user_id: int, chat_id: int, line: ChatLine) -> None:
        lines = self._chats.setdefault((user_id, chat_id), OrderedDict())
        lines[line.id] = line
        if len(lines) > self.size:
            for message_id in sorted(lines)[: len(lines) - self.size]:
                del lines[message_id]

    def before(self, user_id: int, chat_id: int, message_id: int, n: int) -> list:
        if n <= 0:
            return []
        lines = self._chats.get((user_id, chat_id)) or OrderedDict()
        older = sorted((i for i in lines if i < message_id))[-n:]
        return [lines[i] for i in older]

    def get(self, user_id: int, chat_id: int, message_id: int) -> ChatLine | None:
        lines = self._chats.get((user_id, chat_id))
        return lines.get(message_id) if lines is not None else None


class InterlocutorListener(CommenterListener):
    """Слушатель аккаунта: Комментатор (15.7, 15.10) и группы Собеседника."""

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        self.buffer = ChatBuffer()

    async def on_chat_message(self, user_id: int, chat_id: int, message) -> int:
        """Поставить `interlocutor_message` по каждому Собеседнику группы.
        Сколько поставлено."""
        line = chat_line(message)
        if line is not None:
            self.buffer.add(user_id, chat_id, line)
        message_id = getattr(message, "id", None)
        if not isinstance(message_id, int):
            return 0
        sender = await self._sender(message)
        reason = cheap_reason(message, sender)
        if reason in SILENT:
            logger.info(
                "Собеседник: сообщение %s группы %s пропущено — %s",
                message_id,
                chat_id,
                reason,
            )
            return 0
        assert line is not None  # текст есть — строка есть
        author = {
            "sender_id": line.sender_id,
            "name": line.name,
            "date": line.date,
        }

        passing: list[dict] = []
        async with self._lock(user_id):
            maker = self._sessionmaker()
            async with maker() as db:
                targets = await self._talk_targets(db, user_id, chat_id)
                if not targets:
                    return 0
                if await self._own_id(db, user_id) == line.sender_id:
                    return 0  # сами себе не отвечаем
                for target in targets:
                    if await self._talk_already(db, user_id, target, message_id):
                        continue
                    miss = reason or post_filter.keyword_miss(
                        target["config"], line.text
                    )
                    if miss is not None:
                        await self._skip_chat(
                            db, user_id, target, chat_id, message_id, author, miss
                        )
                        continue
                    passing.append(target)
        if not passing:
            return 0

        depth = max(target["context_messages"] for target in passing)
        context = await self._context(user_id, chat_id, message_id, depth)
        replied = await self._replied(user_id, chat_id, message)

        queued = 0
        async with self._lock(user_id):
            maker = self._sessionmaker()
            async with maker() as db:
                for target in passing:
                    if await self._talk_already(db, user_id, target, message_id):
                        continue
                    depth = target["context_messages"]
                    await enqueue_job(
                        db,
                        user_id=user_id,
                        kind=KIND_INTERLOCUTOR_MESSAGE,
                        payload={
                            "monitor_public_id": target["monitor_public_id"],
                            "channel_id": target["channel_id"],
                            "chat_id": target["chat_id"],
                            "group_chat_id": int(chat_id),
                            "message": line.to_json(),
                            "context": [item.to_json() for item in context[-depth:]]
                            if depth
                            else [],
                            "replied": replied.to_json() if replied else None,
                        },
                    )
                    queued += 1
        if queued and self._on_enqueued is not None:
            self._on_enqueued()
        return queued

    # ------------------------------------------------------------------
    # Контекст
    # ------------------------------------------------------------------

    async def _client(self, user_id: int):
        registration = self._registered.get(user_id)
        return registration.client if registration is not None else None

    async def _context(
        self, user_id: int, chat_id: int, message_id: int, depth: int
    ) -> list[ChatLine]:
        """N предыдущих сообщений: из буфера, недостающее — из Telegram."""
        lines = self.buffer.before(user_id, chat_id, message_id, depth)
        if len(lines) >= depth:
            return lines
        client = await self._client(user_id)
        if client is None:
            return lines
        try:
            history = await _timed(
                self.telegram.chat_history(
                    client, chat_id, limit=depth, max_id=message_id
                ),
                "контекст группы",
            )
        except Exception as exc:  # noqa: BLE001 — без дочитки идёт то, что есть
            logger.info(
                "контекст группы %s тенанта %s не дочитан: %s",
                chat_id,
                user_id,
                type(exc).__name__,
            )
            return lines
        for item in history or []:
            fetched = chat_line(item)
            if fetched is not None:
                self.buffer.add(user_id, chat_id, fetched)
        return self.buffer.before(user_id, chat_id, message_id, depth)

    async def _replied(self, user_id: int, chat_id: int, message) -> ChatLine | None:
        """Сообщение, на которое ответили: из буфера или из Telegram."""
        target = replied_to(message)
        if target is None:
            return None
        found = self.buffer.get(user_id, chat_id, target)
        if found is not None:
            return found
        client = await self._client(user_id)
        if client is None:
            return None
        try:
            raw = await _timed(
                self.telegram.chat_message(client, chat_id, target),
                "сообщение, на которое ответили",
            )
        except Exception as exc:  # noqa: BLE001 — без него идёт само сообщение
            logger.info("сообщение %s не дочитано: %s", target, type(exc).__name__)
            return None
        found = chat_line(raw) if raw is not None else None
        if found is not None:
            self.buffer.add(user_id, chat_id, found)
        return found

    # ------------------------------------------------------------------
    # База
    # ------------------------------------------------------------------

    async def _own_id(self, db, user_id: int) -> int | None:
        account = (
            await db.scalars(TenantRepo(db, user_id).query(TelegramAccount).limit(1))
        ).first()
        return account.tg_user_id if account is not None else None

    async def _talk_targets(self, db, user_id: int, chat_id: int) -> list[dict]:
        """Включённые группы активных Собеседников владельца с этим чатом —
        перечитываются на каждом событии (группу могла выключить проверка).
        Поля сняты в словари: ниже бывают откаты (факт 4)."""
        repo = TenantRepo(db, user_id)
        sources = {
            source.id: source
            for source in await db.scalars(
                repo.query(Monitor).where(
                    Monitor.action_kind == ACTION_INTERLOCUTOR,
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
        now = _utcnow()
        targets = []
        for channel in await db.scalars(
            repo.query(MonitorChannel)
            .where(
                MonitorChannel.monitor_id.in_(sources),
                MonitorChannel.is_active.is_(True),
                MonitorChannel.chat_id.in_(chat_keys(int(chat_id))),
            )
            .order_by(MonitorChannel.monitor_id, MonitorChannel.id)
        ):
            row = settings.get(channel.monitor_id)
            until = _aware(row.paused_until) if row is not None else None
            if until is not None and until > now:
                continue
            source = sources[channel.monitor_id]
            targets.append(
                {
                    "monitor_id": source.id,
                    "monitor_public_id": source.public_id,
                    "monitor_title": source.title,
                    "mode": row.mode if row is not None else "approve",
                    "config": post_filter.config_for(
                        ACTION_INTERLOCUTOR, row, source.stop_words
                    ),
                    "context_messages": int(row.context_messages)
                    if row is not None
                    else 5,
                    "channel_id": channel.id,
                    "chat_id": int(channel.chat_id),
                    "title": channel.chat_title or channel.chat_target,
                    "username": channel.chat_username,
                }
            )
        return targets

    async def _talk_already(
        self, db, user_id: int, target: dict, message_id: int
    ) -> bool:
        """Решение по сообщению уже есть: строка журнала или задача."""
        repo = TenantRepo(db, user_id)
        logged = (
            await db.scalars(
                repo.query(CommentLog)
                .where(
                    CommentLog.kind == COMMENT_KIND_CHAT,
                    CommentLog.monitor_id == target["monitor_id"],
                    CommentLog.chat_id == target["chat_id"],
                    CommentLog.post_id == message_id,
                )
                .limit(1)
            )
        ).first()
        if logged is not None:
            return True
        since = _utcnow() - DEDUP_WINDOW
        for job in await db.scalars(
            repo.query(Job).where(
                Job.kind == KIND_INTERLOCUTOR_MESSAGE,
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
                and (payload.get("message") or {}).get("id") == message_id
            ):
                return True
        return False

    async def _skip_chat(
        self,
        db,
        user_id: int,
        target: dict,
        chat_id: int,
        message_id: int,
        author: dict,
        reason: str,
    ) -> None:
        """Строка `skipped` БЕЗ текста (автор, время, причина) и событие
        «Логов». Ошибка записи — предупреждение: отсев важнее журнала."""
        username = target["username"]
        try:
            entry = await claim_post(
                db,
                user_id=user_id,
                monitor_id=target["monitor_id"],
                chat_id=target["chat_id"],
                post_id=message_id,
                status="skipped",
                kind=COMMENT_KIND_CHAT,
                skip_reason=reason,
                channel_id=target["channel_id"],
                chat_title=target["title"],
                channel_url=f"https://t.me/{username}" if username else None,
                post_url=message_link(username, message_id),
                post_date=author["date"],
                mode=target["mode"],
                discussion_chat_id=int(chat_id),
                reply_to_message_id=message_id,
                reply_to_sender_id=author["sender_id"] or None,
                reply_to_sender_name=author["name"],
            )
            if entry is None:
                return  # решение уже есть — повтор события
            await add_log(
                db,
                user_id,
                EVENT_SKIPPED_FILTER,
                f"Пропущено: {reason}. Источник «{target['monitor_title']}», "
                f"группа «{target['title']}», автор {author['name']}",
                status="SKIPPED",
                chat_id=target["chat_id"],
                chat_title=target["title"],
                scenario=SCENARIO,
            )
        except Exception as exc:  # noqa: BLE001 — журнал не роняет обработчик
            await db.rollback()
            logger.warning(
                "пропуск сообщения %s тенанта %s не записан: %s",
                message_id,
                user_id,
                type(exc).__name__,
            )
