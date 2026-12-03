"""Настройки интеграций (К2) — порт server.py:1530-1791: n8n, OpenRouter, бот.

С 15.2 — ещё Ollama Cloud и переключатель активного LLM-провайдера; с 15.17 —
ключ Tavily (поиск для проверки фактов Комментатора).

Самая опасная часть монолита: эндпоинты открыты всему интернету, отдают сырые
ключи (К3), хранят их открытым текстом (К4) и принимают произвольный
webhook_url без проверки (К5). Шифрование и валидацию уже держит сервисный
слой — задача роутера не растерять эти гарантии.

Три правила, каждое закреплено тестом:

1. Наружу уходит только маска и признак наличия. Никогда — само значение.
2. Отсутствующее в запросе поле НЕ затирает сохранённый секрет: фронтенд
   показывает маску-плейсхолдер и шлёт форму с пустым полем, а осознанная
   очистка — это явная пустая строка (контракт С16/0.3).
3. webhook_url проверяется на SSRF ДО записи. Сохранить адрес во внутреннюю
   сеть и ходить туда по расписанию — та же дыра, просто отложенная.
"""

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.db import TenantRepo
from app.deps import get_tenant_repo, require_user
from app.models import Integration
from app.services import bot_api
from app.services.integrations import (
    integration_secrets,
    save_integration_secrets,
    update_integration_config,
)
from app.services.journal import add_log
from app.services.llm import DEFAULT_OLLAMA_MODEL
from app.services.webhook import UnsafeWebhookURL, validate_webhook_url

router = APIRouter(dependencies=[Depends(require_user)])

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "deepseek/deepseek-v4-flash"


async def get_webhook_validator():
    """Проверка адреса вебхука — зависимостью: тест подставляет свою и не
    ходит в DNS (резолв обязателен в бою, см. задачу 4.4)."""
    return validate_webhook_url


class WebhookConfig(BaseModel):
    webhook_url: str | None = None
    auto_webhook_enabled: bool | None = None


class OpenRouterConfig(BaseModel):
    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None
    is_enabled: bool | None = None


class OllamaConfig(BaseModel):
    api_key: str | None = None
    model: str | None = None


class TavilyConfig(BaseModel):
    api_key: str | None = None


class LLMProviderChoice(BaseModel):
    # перечень — LLM_PROVIDERS (app/models); чужое значение — 422 до обработчика
    provider: Literal["openrouter", "ollama"]


class TelegramForwardConfig(BaseModel):
    bot_token: str | None = None
    sender_id: str | None = None
    is_enabled: bool | None = None


def mask(secret: str) -> str:
    """Маска для показа: достаточно узнать ключ, недостаточно им воспользоваться."""
    if not secret:
        return ""
    if len(secret) <= 12:
        return "******"
    return f"{secret[:6]}...{secret[-4:]}"


async def _row(repo: TenantRepo) -> Integration | None:
    return (await repo.db.scalars(repo.query(Integration))).first()


async def _secrets(repo: TenantRepo) -> tuple[Integration | None, dict[str, str]]:
    row = await _row(repo)
    return row, (integration_secrets(row) if row is not None else {})


async def _apply_config(repo: TenantRepo, data: dict[str, Any]) -> None:
    """Несекретные поля — только те, что реально переданы."""
    data = {k: v for k, v in data.items() if v is not None}
    if data:
        await update_integration_config(repo.db, repo.user_id, data)


# --------------------------------------------------------------------------
# n8n webhook
# --------------------------------------------------------------------------


@router.get("/api/webhook")
async def get_webhook(repo: TenantRepo = Depends(get_tenant_repo)) -> dict:
    row, secrets = await _secrets(repo)
    url = secrets.get("webhook_url", "")
    return {
        "has_webhook": bool(url),
        # Адрес вебхука — конфигурация, а не удостоверение: его задаёт сам
        # пользователь и сам же отзывает в n8n. Пряча его, мы не защищали
        # ничего, зато поле нельзя было ни проверить, ни починить (9.14).
        # Наружу он уходит только владельцу строки — как и всё остальное
        # здесь, ответ скоуплен TenantRepo.
        "webhook_url": url,
        "webhook_url_masked": mask(url),
        "auto_webhook_enabled": bool(row.auto_webhook_enabled) if row else False,
    }


@router.post("/api/webhook")
async def save_webhook(
    req: WebhookConfig,
    repo: TenantRepo = Depends(get_tenant_repo),
    validate=Depends(get_webhook_validator),
) -> dict:
    if req.webhook_url:
        try:
            await validate(req.webhook_url)
        except UnsafeWebhookURL as exc:
            # 400 до записи: сохранённый небезопасный адрес — отложенная SSRF
            raise HTTPException(
                status_code=400, detail=f"Небезопасный адрес вебхука: {exc}"
            ) from exc

    if req.webhook_url is not None:
        await save_integration_secrets(
            repo.db, repo.user_id, webhook_url=req.webhook_url
        )
    await _apply_config(repo, {"auto_webhook_enabled": req.auto_webhook_enabled})
    await add_log(
        repo.db, repo.user_id, "SETTINGS", "Сохранены настройки n8n-вебхука", "SUCCESS"
    )
    return await get_webhook(repo)


# --------------------------------------------------------------------------
# OpenRouter
# --------------------------------------------------------------------------


@router.get("/api/openrouter")
async def get_openrouter(repo: TenantRepo = Depends(get_tenant_repo)) -> dict:
    row, secrets = await _secrets(repo)
    key = secrets.get("openrouter_api_key", "")
    return {
        "has_key": bool(key),
        "api_key_masked": mask(key),
        "base_url": (row.openrouter_base_url if row else "") or DEFAULT_BASE_URL,
        "model": (row.openrouter_model if row else "") or DEFAULT_MODEL,
        "is_enabled": bool(row.openrouter_enabled) if row else False,
    }


@router.post("/api/openrouter")
async def save_openrouter(
    req: OpenRouterConfig, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    if req.api_key is not None:
        await save_integration_secrets(
            repo.db, repo.user_id, openrouter_api_key=req.api_key
        )
    await _apply_config(
        repo,
        {
            "openrouter_base_url": req.base_url,
            "openrouter_model": req.model,
            "openrouter_enabled": req.is_enabled,
        },
    )
    await add_log(
        repo.db, repo.user_id, "SETTINGS", "Сохранены настройки OpenRouter", "SUCCESS"
    )
    return await get_openrouter(repo)


# --------------------------------------------------------------------------
# Ollama Cloud и активный провайдер (15.2)
# --------------------------------------------------------------------------
#
# Ключ Ollama живёт по тем же трём правилам, что ключ OpenRouter: наружу —
# маска и признак наличия, отсутствующее поле не затирает, "" — очищает.


@router.get("/api/ollama")
async def get_ollama(repo: TenantRepo = Depends(get_tenant_repo)) -> dict:
    row, secrets = await _secrets(repo)
    key = secrets.get("ollama_api_key", "")
    return {
        "has_key": bool(key),
        "api_key_masked": mask(key),
        "model": ((row.ollama_model if row else "") or "") or DEFAULT_OLLAMA_MODEL,
    }


@router.post("/api/ollama")
async def save_ollama(
    req: OllamaConfig, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    if req.api_key is not None:
        await save_integration_secrets(
            repo.db, repo.user_id, ollama_api_key=req.api_key
        )
    model = req.model.strip() if req.model is not None else None
    await _apply_config(repo, {"ollama_model": model or None})
    await add_log(
        repo.db, repo.user_id, "SETTINGS", "Сохранены настройки Ollama Cloud", "SUCCESS"
    )
    return await get_ollama(repo)


# --------------------------------------------------------------------------
# Tavily — поиск для проверки фактов (15.17)
# --------------------------------------------------------------------------
#
# Те же три правила, что у ключей ИИ: наружу — маска и признак наличия,
# отсутствующее поле не затирает, "" — очищает.


@router.get("/api/tavily")
async def get_tavily(repo: TenantRepo = Depends(get_tenant_repo)) -> dict:
    _, secrets = await _secrets(repo)
    key = secrets.get("tavily_api_key", "")
    return {"has_key": bool(key), "api_key_masked": mask(key)}


@router.post("/api/tavily")
async def save_tavily(
    req: TavilyConfig, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    if req.api_key is not None:
        await save_integration_secrets(
            repo.db, repo.user_id, tavily_api_key=req.api_key.strip()
        )
    await add_log(
        repo.db, repo.user_id, "SETTINGS", "Сохранены настройки Tavily", "SUCCESS"
    )
    return await get_tavily(repo)


@router.get("/api/llm-provider")
async def get_llm_provider(repo: TenantRepo = Depends(get_tenant_repo)) -> dict:
    row, secrets = await _secrets(repo)
    provider = (row.llm_provider if row else "") or "openrouter"
    return {
        "provider": provider,
        # готовность каждого — чтобы переключатель мог сказать, чего не хватает
        "has_openrouter_key": bool(secrets.get("openrouter_api_key")),
        "has_ollama_key": bool(secrets.get("ollama_api_key")),
    }


@router.post("/api/llm-provider")
async def save_llm_provider(
    req: LLMProviderChoice, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    """Активный провайдер — на весь кабинет, включая «Сводку».

    Ollama без ключа не включается: иначе каждый следующий прогон молча
    пропускал бы разбор, и узнал бы об этом владелец по пустой ленте.
    """
    _, secrets = await _secrets(repo)
    if req.provider == "ollama" and not secrets.get("ollama_api_key"):
        raise HTTPException(
            status_code=400,
            detail="Сначала сохраните ключ Ollama Cloud — без него писать нечем",
        )
    await _apply_config(repo, {"llm_provider": req.provider})
    names = {"openrouter": "OpenRouter", "ollama": "Ollama Cloud"}
    await add_log(
        repo.db,
        repo.user_id,
        "SETTINGS",
        f"Активный провайдер ИИ: {names[req.provider]}",
        "SUCCESS",
    )
    return await get_llm_provider(repo)


# --------------------------------------------------------------------------
# Пересылка ботом
# --------------------------------------------------------------------------


@router.get("/api/telegram-forward")
async def get_telegram_forward(repo: TenantRepo = Depends(get_tenant_repo)) -> dict:
    row, secrets = await _secrets(repo)
    token = secrets.get("telegram_bot_token", "")
    return {
        "has_token": bool(token),
        "bot_token_masked": mask(token),
        "sender_id": (row.telegram_sender_id if row else "") or "",
        "is_enabled": bool(row.telegram_forward_enabled) if row else False,
        # Статус входящего webhook (15.9): поставлен ли и почему нет. Ни путь,
        # ни секрет наружу не уходят — это удостоверение входа Telegram.
        "webhook": bot_api.webhook_status(row, token),
    }


@router.post("/api/telegram-forward")
async def save_telegram_forward(
    req: TelegramForwardConfig, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    row, before = await _secrets(repo)
    old_token = before.get("telegram_bot_token", "")
    # снимок ДО коммитов ниже: после них поле строки — ленивая загрузка
    had_webhook = bool(row is not None and row.bot_webhook_path)
    if req.bot_token is not None:
        await save_integration_secrets(repo.db, repo.user_id, bot_token=req.bot_token)
    await _apply_config(
        repo,
        {
            "telegram_sender_id": req.sender_id,
            "telegram_forward_enabled": req.is_enabled,
        },
    )
    # Webhook бота (15.9) следует за токеном: удалили — снимаем тем токеном,
    # что был; сменили — снимаем со старого бота и ставим на новый; токен
    # есть, а webhook нет (сохранён до 15.9 или Telegram отказал) — ставим.
    new_token = req.bot_token if req.bot_token is not None else old_token
    webhook_error = ""
    if old_token and old_token != new_token:
        await bot_api.remove_webhook(repo.db, repo.user_id, old_token)
    if new_token and (req.bot_token is not None or not had_webhook):
        status = await bot_api.install_webhook(repo.db, repo.user_id)
        webhook_error = status.get("error", "")
    await add_log(
        repo.db,
        repo.user_id,
        "SETTINGS",
        "Сохранены настройки пересылки в Telegram",
        "SUCCESS",
    )
    if webhook_error:
        await add_log(
            repo.db,
            repo.user_id,
            "SETTINGS",
            f"Webhook бота не поставлен: {webhook_error}",
            "ERROR",
        )
    result = await get_telegram_forward(repo)
    if webhook_error:
        result["webhook"] = {**result["webhook"], "error": webhook_error}
    return result


# --------------------------------------------------------------------------
# Показ секрета владельцу (9.14)
# --------------------------------------------------------------------------
#
# Обычный ответ настроек секрета не несёт: он приходит при каждом открытии
# вкладки, и попадать в него удостоверению незачем. Показ — отдельный
# вызов, и он оставляет след: секрет, показанный молча, ничем не отличается
# от секрета, вынутого через угнанную сессию.
#
# Метод POST, а не GET, намеренно: у вызова есть последствие (запись в
# журнал), он проходит проверку CSRF и не попадает ни в историю браузера,
# ни в кэши, ни в лог доступа как «просто ссылка».


async def _reveal(repo: TenantRepo, key: str, what: str) -> dict:
    _, secrets = await _secrets(repo)
    secret = secrets.get(key, "")
    if secret:
        await add_log(repo.db, repo.user_id, "SETTINGS", f"Показан {what}", "SUCCESS")
    return {"secret": secret}


@router.post("/api/openrouter/reveal")
async def reveal_openrouter_key(repo: TenantRepo = Depends(get_tenant_repo)) -> dict:
    return await _reveal(repo, "openrouter_api_key", "ключ OpenRouter")


@router.post("/api/ollama/reveal")
async def reveal_ollama_key(repo: TenantRepo = Depends(get_tenant_repo)) -> dict:
    return await _reveal(repo, "ollama_api_key", "ключ Ollama Cloud")


@router.post("/api/tavily/reveal")
async def reveal_tavily_key(repo: TenantRepo = Depends(get_tenant_repo)) -> dict:
    return await _reveal(repo, "tavily_api_key", "ключ Tavily")


@router.post("/api/telegram-forward/reveal")
async def reveal_bot_token(repo: TenantRepo = Depends(get_tenant_repo)) -> dict:
    return await _reveal(repo, "telegram_bot_token", "токен Telegram-бота")


async def get_model_lister():
    """Список моделей OpenRouter. Зависимостью — тест не ходит в сеть."""
    import httpx

    async def lister(api_key: str, base_url: str) -> list[dict]:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"{base_url.rstrip('/')}/models", headers=headers)
            resp.raise_for_status()
            return resp.json().get("data", [])

    return lister


@router.get("/api/openrouter/models")
async def openrouter_models(
    repo: TenantRepo = Depends(get_tenant_repo), lister=Depends(get_model_lister)
) -> dict:
    """Каталог моделей. Ключ не обязателен — список публичный; но если он
    задан, шлём его, чтобы получить доступные именно этому аккаунту."""
    row, secrets = await _secrets(repo)
    base_url = (row.openrouter_base_url if row else "") or DEFAULT_BASE_URL
    try:
        models = await lister(secrets.get("openrouter_api_key", ""), base_url)
    except Exception as exc:  # сбой чужого сервиса — 502, а не наша 500
        raise HTTPException(
            status_code=502, detail=f"OpenRouter не ответил: {exc}"
        ) from exc
    # наружу — только то, что нужно выпадающему списку
    items = [{"id": m.get("id"), "name": m.get("name")} for m in models if m.get("id")]
    return {"total": len(items), "models": items}


OLLAMA_TAGS_URL = "https://ollama.com/api/tags"


async def get_ollama_model_lister():
    """Список моделей Ollama Cloud (`/api/tags`). Зависимостью — тест не
    ходит в сеть."""
    import httpx

    async def lister(api_key: str) -> list[dict]:
        headers = {"Authorization": f"Bearer {api_key}"}
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            resp = await client.get(OLLAMA_TAGS_URL, headers=headers)
            resp.raise_for_status()
            return resp.json().get("models", [])

    return lister


@router.get("/api/ollama/models")
async def ollama_models(
    repo: TenantRepo = Depends(get_tenant_repo),
    lister=Depends(get_ollama_model_lister),
) -> dict:
    """Каталог моделей облака — ключом тенанта. Не загрузился — интерфейс
    даёт ввести ID вручную, поэтому отказ здесь понятный, а не 500."""
    _, secrets = await _secrets(repo)
    key = secrets.get("ollama_api_key", "")
    if not key:
        raise HTTPException(status_code=400, detail="Ключ Ollama Cloud не задан")
    try:
        models = await lister(key)
    except Exception as exc:  # сбой чужого сервиса — 502, а не наша 500
        # текст исключения httpx несёт адрес, но не заголовки — и всё равно
        # наружу уходит только имя класса: ключ в ответ попасть не должен
        raise HTTPException(
            status_code=502,
            detail=f"Ollama Cloud не ответил ({type(exc).__name__}). "
            "Введите ID модели вручную.",
        ) from exc
    names = [m.get("name") or m.get("model") for m in models if isinstance(m, dict)]
    items = [{"id": n, "name": n} for n in names if n]
    return {"total": len(items), "models": items}
