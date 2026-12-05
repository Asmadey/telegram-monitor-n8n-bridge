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
