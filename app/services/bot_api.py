"""Bot API тенанта по HTTPS и входящий webhook бота (задача 15.9).

Это не MTProto: вызывать Bot API может и web, и воркер. MTProto-клиенты —
по-прежнему только у воркера.

**Webhook ставится сам**, когда тенант сохраняет токен бота, и снимается,
когда токен удаляют. Адрес — `<публичный адрес API>/api/bot/webhook/<путь>`:
путь — случайный токен на тенанта (по нему web находит строку
`integrations`), а секрет заголовка `X-Telegram-Bot-Api-Secret-Token` —
второй случайный токен, в базе только зашифрованным. Путь сам по себе
ничего не даёт: без секрета вход отвечает 404.

**Публичный адрес** — `API_ORIGIN` (собственный адрес API, его же читает
политика cookie), иначе `APP_BASE_URL` (адрес фронтенда: Vercel проксирует
`/api` на Railway). Только `https://` — Telegram на другой адрес webhook не
ставит. Нет адреса — webhook не ставится, «Интеграции» называют причину.

**Токен в URL метода.** Текст исключения httpx несёт адрес запроса, то есть
токен бота, — поэтому наружу отсюда уходит только `BotApiError` с описанием
Telegram или именем класса сбоя, но не исходное исключение.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

import httpx

from app.config import get_settings
from app.db import TenantRepo
from app.models import Integration
from app.security.crypto import encrypt
from app.services.integrations import integration_secrets

logger = logging.getLogger(__name__)

BOT_API = "https://api.telegram.org"
BOT_TIMEOUT = 15.0
WEBHOOK_ROUTE = "/api/bot/webhook"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
ALLOWED_UPDATES = ["message", "callback_query"]

# Точка подмены транспорта: тест ставит httpx.MockTransport и не ходит в сеть.
transport: httpx.AsyncBaseTransport | None = None

REASON_NO_TOKEN = "токен бота не сохранён"
REASON_NO_ADDRESS = (
    "не задан публичный адрес сервиса: администратору нужно задать "
    "переменную API_ORIGIN (https://…) — без неё Telegram некуда слать нажатия"
)
REASON_NOT_SET = "webhook не поставлен — сохраните настройки бота ещё раз"


class BotApiError(Exception):
    """Отказ или сбой Bot API. Текст — без токена."""


async def call(token: str, method: str, payload: dict | None = None) -> Any:
    """Вызвать метод Bot API; `result` или `BotApiError`."""
    try:
        async with httpx.AsyncClient(
            timeout=BOT_TIMEOUT, transport=transport, follow_redirects=False
        ) as client:
            response = await client.post(
                f"{BOT_API}/bot{token}/{method}", json=payload or {}
            )
    except httpx.HTTPError as exc:
        # str(exc) несёт URL с токеном — наружу только имя класса
        raise BotApiError(f"Bot API недоступен ({type(exc).__name__})") from None
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code != 200 or not data.get("ok"):
        description = str(data.get("description") or f"HTTP {response.status_code}")
        raise BotApiError(f"Telegram отказал в {method}: {description[:200]}")
    return data.get("result")


def public_base_url() -> str | None:
    """Публичный адрес для webhook или None (нет адреса / не https)."""
    settings = get_settings()
    for raw in (settings.api_origin, settings.app_base_url):
        value = (raw or "").strip().rstrip("/")
        if value.startswith("https://"):
            return value
    return None


def webhook_status(row: Integration | None, token: str) -> dict:
    """Статус для «Интеграций»: поставлен ли webhook, а если нет — почему."""
    if not token:
        return {"active": False, "reason": REASON_NO_TOKEN}
    if row is not None and row.bot_webhook_path and row.bot_webhook_secret_encrypted:
        return {"active": True, "reason": ""}
    if public_base_url() is None:
        return {"active": False, "reason": REASON_NO_ADDRESS}
    return {"active": False, "reason": REASON_NOT_SET}


async def _row(db, user_id: int) -> Integration | None:
    repo = TenantRepo(db, user_id)
    return (await db.scalars(repo.query(Integration))).first()


def _forget(row: Integration) -> None:
    row.bot_webhook_path = None
    row.bot_webhook_secret_encrypted = None


async def install_webhook(db, user_id: int) -> dict:
    """Поставить webhook бота тенанта; новый путь и секрет на каждый вызов.

    Возвращает статус (`webhook_status`) и, при отказе Telegram, `error`.
    """
    row = await _row(db, user_id)
    token = integration_secrets(row).get("telegram_bot_token", "") if row else ""
    base = public_base_url()
    if row is None or not token or base is None:
        if row is not None:
            _forget(row)
            await db.commit()
        return webhook_status(row, token)
    path = secrets.token_urlsafe(32)
    secret = secrets.token_urlsafe(32)
    try:
        await call(
            token,
            "setWebhook",
            {
                "url": f"{base}{WEBHOOK_ROUTE}/{path}",
                "secret_token": secret,
                "allowed_updates": ALLOWED_UPDATES,
                "drop_pending_updates": True,
            },
        )
    except BotApiError as exc:
        logger.warning("тенант %s: webhook бота не поставлен: %s", user_id, exc)
        _forget(row)
        await db.commit()
        return {**webhook_status(row, token), "error": str(exc)}
    row.bot_webhook_path = path
    row.bot_webhook_secret_encrypted = encrypt(secret)
    await db.commit()
    return webhook_status(row, token)


async def remove_webhook(db, user_id: int, token: str) -> None:
    """Снять webhook (токеном, который был до удаления) и забыть путь."""
    if token:
        try:
            await call(token, "deleteWebhook", {"drop_pending_updates": True})
        except BotApiError as exc:
            # токен могли отозвать в BotFather — тогда снимать уже нечего
            logger.warning("тенант %s: webhook бота не снят: %s", user_id, exc)
    row = await _row(db, user_id)
    if row is not None:
        _forget(row)
        await db.commit()
