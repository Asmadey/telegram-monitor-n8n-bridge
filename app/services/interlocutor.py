"""«Собеседник»: общее для web и воркера (задачи 15.34–15.38).

Третий тип источника (`docs/PLAN.md`, раздел 19, «Собеседник»): аккаунт
тенанта состоит в группах, слушает сообщения участников, отбирает фильтром
подходящие и отвечает reply на конкретное сообщение.

Модуль без Telethon и без пула клиентов: его читает и web (форма, «Проверить
на примере»), которому долгоживущие клиенты не положены (test_40). Здесь —
имена, строка контекста и state для d1.2-ultra:

    Контекст чата:
    [чч:мм] Имя: текст
    …

    Ответ на сообщение Имя: «…»

    Сообщение: [чч:мм] Имя: текст

Decisions берёт не больше `MAX_POST_CHARS` символов и режет с конца —
поэтому бюджет считается здесь: первым уходит старый контекст, а не само
сообщение.
"""

from __future__ import annotations

import datetime
from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import or_

from app.db import TenantRepo
from app.models import OUT_STATUSES, CommentLog
from app.services.decisions import MAX_POST_CHARS

ACTION_INTERLOCUTOR = "interlocutor"
# Задача очереди: сообщение участника прошло дешёвый отсев слушателя.
KIND_INTERLOCUTOR_MESSAGE = "interlocutor_message"
# Вид строки `comment_log`.
COMMENT_KIND_CHAT = "chat"
# Сценарий записей «Логов».
SCENARIO = ACTION_INTERLOCUTOR
# Сбой d1.2-ultra у Собеседника — молчим (решение владельца); у Комментатора
# наоборот — шаг пропускается, комментарий пишется.
FILTER_FAIL_OPEN = False

# --- События «Логов» (сценарий `interlocutor`, 15.36–15.37). Русские
# названия — в static/js/logs.js; test_181 собирает их из кода.
EVENT_SKIPPED_FILTER = "INTERLOCUTOR_SKIPPED_FILTER"  # бот, канал, нет ключевых слов
EVENT_SKIPPED_MODEL = "INTERLOCUTOR_SKIPPED_MODEL"  # модель: не подходит
EVENT_FILTER_FAILED = "INTERLOCUTOR_FILTER_FAILED"  # модель не ответила — молчим
EVENT_SKIPPED_LIMIT = "INTERLOCUTOR_SKIPPED_LIMIT"  # пауза чата, человека, суточный
EVENT_SKIPPED = "INTERLOCUTOR_SKIPPED"  # автор отказался, устарело, запрет в тексте
EVENT_AWAITING = "INTERLOCUTOR_AWAITING"  # ответ ждёт подтверждения
EVENT_SENT = "INTERLOCUTOR_SENT"  # ответ отправлен
EVENT_REJECTED = "INTERLOCUTOR_REJECTED"  # владелец нажал «Отклонить»
EVENT_EXPIRED = "INTERLOCUTOR_EXPIRED"  # не подтверждён за 24 часа
EVENT_ERROR = "INTERLOCUTOR_ERROR"  # автор не написал, сбой Telegram
EVENT_PAUSED = "INTERLOCUTOR_PAUSED"  # аккаунт на паузе

MAX_CONTEXT_MESSAGES = 20
# Строка контекста — чужая реплика целиком не нужна: модели хватает сути.
CONTEXT_LINE_CHARS = 300
# Сообщение человека — цитата для бота, модели и журнала.
MESSAGE_KEPT = 2000
UNKNOWN_NAME = "Участник"


def _squash(text: str | None, limit: int) -> str:
    """Одной строкой и не длиннее `limit`: перевод строки внутри реплики
    сломал бы формат «по строке на сообщение»."""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


@dataclass(frozen=True)
class ChatLine:
    """Сообщение чата для контекста: без Telethon, сериализуемо в задачу."""

    id: int
    date: datetime.datetime | None
    sender_id: int
    name: str
    text: str
    # id сообщения, на которое ответили (если ответ)
    reply_to: int | None = None

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["date"] = self.date.isoformat() if self.date else None
        return data

    @classmethod
    def from_json(cls, data: Any) -> ChatLine | None:
        if not isinstance(data, dict) or not isinstance(data.get("id"), int):
            return None
        try:
            date = (
                datetime.datetime.fromisoformat(str(data["date"]))
                if data.get("date")
                else None
            )
        except ValueError:
            date = None
        reply_to = data.get("reply_to")
        return cls(
            id=int(data["id"]),
            date=date,
            sender_id=int(data.get("sender_id") or 0),
            name=str(data.get("name") or UNKNOWN_NAME),
            text=str(data.get("text") or ""),
            reply_to=reply_to if isinstance(reply_to, int) else None,
        )


def format_line(line: ChatLine, limit: int = CONTEXT_LINE_CHARS) -> str:
    """«[чч:мм] Имя: текст». Время — UTC: так его пишет Telegram."""
    stamp = f"[{line.date:%H:%M}] " if line.date is not None else ""
    name = _squash(line.name, 64) or UNKNOWN_NAME
    return f"{stamp}{name}: {_squash(line.text, limit)}"


def context_block(context: list[ChatLine]) -> str:
    """Контекст для журнала и бота — те же строки, что видит модель."""
    return "\n".join(format_line(line) for line in context)


def build_state(
    message: ChatLine,
    context: list[ChatLine],
    replied: ChatLine | None,
    *,
    budget: int = MAX_POST_CHARS,
) -> str:
    """State для d1.2-ultra (и содержимое автора): контекст, на что ответили,
    сообщение. Не влезает — уходят самые старые строки контекста."""
    tail: list[str] = []
    if replied is not None:
        name = _squash(replied.name, 64) or UNKNOWN_NAME
        tail.append(
            f"Ответ на сообщение {name}: «{_squash(replied.text, CONTEXT_LINE_CHARS)}»"
        )
    tail.append(f"Сообщение: {format_line(message, MESSAGE_KEPT)}")
    rest = "\n\n".join(tail)
    head = "Контекст чата:\n"
    room = budget - len(rest) - len(head) - 2
    lines: list[str] = []
    for line in reversed(context):
        text = format_line(line)
        if len(text) + 1 > room:
            break
        lines.insert(0, text)
        room -= len(text) + 1
    if not lines:
        return rest[:budget]
    return f"{head}{chr(10).join(lines)}\n\n{rest}"


def sample_state(text: str, context: str | None) -> str:
    """State для «Проверить на примере»: сообщение и контекст из формы — по
    строке на сообщение, как написал человек (пустые строки отброшены)."""
    lines = [" ".join(row.split()) for row in (context or "").splitlines()]
    lines = [row for row in lines if row]
    message = f"Сообщение: {text.strip()}"
    if not lines:
        return message
    return "Контекст чата:\n" + "\n".join(lines) + "\n\n" + message


def display_name(sender: Any) -> str:
    """Имя автора сообщения: имя и фамилия, иначе @username, иначе название
    (сообщение от имени канала), иначе «Участник»."""
    if sender is None:
        return UNKNOWN_NAME
    parts = [
        str(getattr(sender, field, "") or "") for field in ("first_name", "last_name")
    ]
    name = " ".join(part for part in parts if part).strip()
    if not name:
        username = getattr(sender, "username", None)
        name = f"@{username}" if username else str(getattr(sender, "title", "") or "")
    return _squash(name, 255) or UNKNOWN_NAME


def message_link(username: str | None, message_id: int) -> str | None:
    """Ссылка на сообщение группы — только у публичной (у приватной ссылка
    открылась бы лишь участнику, а собрать её честно нельзя)."""
    return f"https://t.me/{username}/{message_id}" if username else None


# --------------------------------------------------------------------------
# Лимиты (15.37): до автора и ещё раз перед отправкой
# --------------------------------------------------------------------------


async def limit_reason(
    db,
    user_id: int,
    *,
    chat_id: int,
    sender_id: int,
    chat_cooldown_minutes: int,
    person_cooldown_hours: int,
    now: datetime.datetime,
    exclude_id: int | None = None,
) -> str | None:
    """Пауза чата и пауза человека — или None.

    Считаются наши ответы Собеседника по всему кабинету (пишет один аккаунт,
    и «бот» видят по нему, а не по источнику): отправленные, ушедшие ли —
    неизвестно, и ждущие подтверждения (иначе два черновика одному человеку
    подряд оба ушли бы после двух «Отправить»). Пропуск, отказ, ошибка места
    не занимают. `exclude_id` — сама проверяемая строка (повтор перед
    отправкой). Суточный лимит — общий слой 15.4 (`daily_quota_left`)."""
    windows = []
    if chat_cooldown_minutes > 0:
        windows.append(datetime.timedelta(minutes=chat_cooldown_minutes))
    if person_cooldown_hours > 0:
        windows.append(datetime.timedelta(hours=person_cooldown_hours))
    if not windows:
        return None
    since = now - max(windows)
    stmt = (
        TenantRepo(db, user_id)
        .query(CommentLog)
        .where(
            CommentLog.kind == COMMENT_KIND_CHAT,
            or_(
                CommentLog.status.in_(("awaiting", *OUT_STATUSES)),
                CommentLog.sent_at.is_not(None),
                CommentLog.comment_message_id.is_not(None),
            ),
            or_(CommentLog.sent_at >= since, CommentLog.created_at >= since),
        )
    )
    if exclude_id is not None:
        stmt = stmt.where(CommentLog.id != exclude_id)
    chat_since = now - datetime.timedelta(minutes=chat_cooldown_minutes)
    person_since = now - datetime.timedelta(hours=person_cooldown_hours)
    for row in await db.scalars(stmt):
        when = _aware(row.sent_at) or _aware(row.created_at)
        if when is None:
            continue
        if chat_cooldown_minutes > 0 and row.chat_id == chat_id and when >= chat_since:
            return (
                f"в этой группе уже отвечали за последние {chat_cooldown_minutes} мин"
            )
        if (
            person_cooldown_hours > 0
            and row.reply_to_sender_id == sender_id
            and when >= person_since
        ):
            return f"этому человеку уже отвечали за последние {person_cooldown_hours} ч"
    return None


def _aware(value: datetime.datetime | None) -> datetime.datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


def scrub_payload(payload: dict) -> dict:
    """Payload задачи `interlocutor_message` без текста: id и дата сообщения,
    автор по id, адрес продолжения. `jobs` хранится открытым текстом и виден
    в интерфейсе, а текст человека нужен только до первого шага (дальше —
    строка журнала, и только у того, на что отвечаем)."""
    raw = payload.get("message")
    message: dict[str, Any] = raw if isinstance(raw, dict) else {}
    return {
        **payload,
        "message": {
            key: message.get(key)
            for key in ("id", "date", "sender_id", "name", "reply_to")
        },
        "context": [],
        "replied": None,
    }
