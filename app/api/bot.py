"""Вход webhook бота тенанта (задача 15.9): апдейты Telegram — без сессии.

Это вход Telegram, а не пользователя: cookie сессии и CSRF-токена у него
нет, и `require_user` здесь неприменим (маршрут — явное исключение в
test_22 и в CSRF-middleware). Вместо сессии — три заслона по порядку:

1. **Путь** — случайный токен на тенанта (`integrations.bot_webhook_path`).
   Неизвестный путь — 404.
2. **Секрет** заголовка `X-Telegram-Bot-Api-Secret-Token` — сравнение
   constant-time с расшифрованным `bot_webhook_secret_encrypted`. Неверный
   или пустой — тоже 404, а не 403: по правилу проекта чужое — 404, и ответ
   не подтверждает, что такой путь вообще есть.
3. **Отправитель** — только `telegram_sender_id`. Всё остальное молча
   отбрасывается с ответом 200: иначе Telegram повторял бы апдейт.

Web ничего не отправляет от аккаунта тенанта: он ставит задачу `bot_action`
и будит воркер (MTProto — только там). На нажатие кнопки отвечает сам —
методом в теле ответа webhook (`answerCallbackQuery`), так что кнопка не
«крутится», а web не ходит в сеть и не расшифровывает токен бота.

Текст ввода после «Изменить» лежит в payload задачи открытым текстом — как
и сам черновик в `comment_log`: это собственный текст владельца, не секрет.
"""

import hmac
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import TenantRepo, get_db
from app.models import CommentLog, Integration
from app.security.crypto import decrypt
from app.services.bot_api import SECRET_HEADER
from app.services.commenter_bot import (
    ACTION_EDIT,
    ACTION_INPUT,
    ACTION_REJECT,
    ACTION_SEND,
    KIND_BOT_ACTION,
    MAX_INPUT_CHARS,
    STALE,
    STATE_AWAITING_INPUT,
    is_stale,
    parse_callback,
)
from app.services.jobs import enqueue_job, notify_workers

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_PATH = 64
ANSWERS = {
    ACTION_SEND: "Отправляю…",
    ACTION_EDIT: "Жду текст",
    ACTION_REJECT: "Отклоняю…",
}


def _answer(callback: dict, text: str = "") -> dict:
    """Ответ на нажатие — методом в теле ответа webhook."""
    reply = {"method": "answerCallbackQuery", "callback_query_id": callback.get("id")}
    if text:
        reply["text"] = text
    return reply


def _sender_of(item: dict) -> str:
    sender = item.get("from")
    if not isinstance(sender, dict) or sender.get("is_bot"):
        return ""
    return str(sender.get("id") or "")


async def _tenant(db: AsyncSession, path: str, secret: str) -> Integration:
    if not path or len(path) > MAX_PATH:
        raise HTTPException(status_code=404)
    # Поиск по пути, а не по владельцу: тенант ещё не известен, его и
    # определяет путь (как токен сброса пароля). Дальше — только TenantRepo.
    row = (
        await db.scalars(
            select(Integration).where(Integration.bot_webhook_path == path).limit(1)
        )
    ).first()
    expected = ""
    if row is not None and row.bot_webhook_secret_encrypted:
        expected = decrypt(row.bot_webhook_secret_encrypted)
    if row is None or not expected:
        raise HTTPException(status_code=404)
    if not hmac.compare_digest(secret.encode(), expected.encode()):
        raise HTTPException(status_code=404)
    return row


@router.post("/api/bot/webhook/{path}", include_in_schema=False)
async def bot_webhook(
    path: str, request: Request, db: AsyncSession = Depends(get_db)
) -> dict:
    row = await _tenant(db, path, request.headers.get(SECRET_HEADER, ""))
    user_id, owner = row.user_id, (row.telegram_sender_id or "").strip()
    try:
        update = await request.json()
    except ValueError:
        return {}
    if not isinstance(update, dict) or not owner:
        return {}
    callback, message = update.get("callback_query"), update.get("message")
    if isinstance(callback, dict):
        if _sender_of(callback) != owner:
            return {}
        return await _on_callback(db, user_id, callback)
    if isinstance(message, dict):
        chat = message.get("chat")
        private = isinstance(chat, dict) and str(chat.get("id") or "") == owner
        if _sender_of(message) != owner or not private:
            return {}
        await _on_message(db, user_id, message)
    return {}


async def _on_callback(db: AsyncSession, user_id: int, callback: dict) -> dict:
    parsed = parse_callback(callback.get("data"))
    if parsed is None:
        return _answer(callback)  # чужая кнопка: просто снять «часики»
    action, entry_id = parsed
    repo = TenantRepo(db, user_id)
    entry = (
        await db.scalars(repo.query(CommentLog).where(CommentLog.id == entry_id))
    ).first()
    if entry is None:
        return {}  # id чужой (или удалённой) строки — ничего
    if entry.status == "expired":
        return _answer(callback, STALE)
    if entry.status != "awaiting":
        return _answer(callback, "Уже обработано")
    text = STALE if is_stale(entry) else ANSWERS[action]
    message = callback.get("message")
    await enqueue_job(
        db,
        user_id=user_id,
        kind=KIND_BOT_ACTION,
        payload={
            "action": action,
            "entry_id": entry_id,
            "message_id": message.get("message_id")
            if isinstance(message, dict)
            else None,
        },
    )
    await notify_workers(db, KIND_BOT_ACTION)
    return _answer(callback, text)


async def _on_message(db: AsyncSession, user_id: int, message: dict) -> None:
    text = message.get("text")
    if not isinstance(text, str) or not text.strip():
        return
    if text.startswith("/"):
        return  # команды бота (/start) — не ввод комментария
    repo = TenantRepo(db, user_id)
    entry = (
        await db.scalars(
            repo.query(CommentLog)
            .where(CommentLog.bot_state == STATE_AWAITING_INPUT)
            .order_by(CommentLog.id.desc())
            .limit(1)
        )
    ).first()
    if entry is None:
        return  # бот ничего не ждал
    await enqueue_job(
        db,
        user_id=user_id,
        kind=KIND_BOT_ACTION,
        payload={
            "action": ACTION_INPUT,
            "entry_id": entry.id,
            "text": text[:MAX_INPUT_CHARS],
        },
    )
    await notify_workers(db, KIND_BOT_ACTION)
