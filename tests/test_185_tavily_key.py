"""Ключ Tavily на «Интеграции» (задача 15.17).

Решение владельца 2026-12-03: проверка фактов Комментатора ходит в Tavily
ключом тенанта. Ключ живёт по тем же правилам, что ключи OpenRouter и
Ollama Cloud (0.3, 9.13, 9.14):

1. В базе — только зашифрованным (`save_integration_secrets`).
2. Наружу в обычном ответе — маска и признак наличия; сам ключ — только
   отдельным `/reveal`, который оставляет след в журнале.
3. Отсутствующее поле ключ не трогает, `""` — стирает.
4. «Тест» тратит один кредит и отвечает «ок» или причиной словами; ни
   ключа, ни тела ответа Tavily в ответе нет.

Ключи тестов собираются в рантайме: секрет-скан CI не отличает выдуманный
ключ от живого.
"""

import json
import re
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest
from conftest import act_as
from sqlalchemy import select

from app.models import Integration
from app.security.crypto import decrypt
from app.services.integrations import integration_secrets, save_integration_secrets

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
TAVILY_KEY = "tvly" + "-dev-" + "0123456789abcdef" * 2


# --------------------------------------------------------------------------
# Схема и ревизия
# --------------------------------------------------------------------------


def test_integration_has_an_encrypted_tavily_key_column():
    columns = Integration.__table__.columns
    assert "tavily_api_key_encrypted" in columns, (
        "в integrations нет колонки tavily_api_key_encrypted"
    )
    assert columns["tavily_api_key_encrypted"].nullable, (
        "колонка добавляется expand-ревизией: NULL — «ключа нет», старый код "
        "о ней не знает и вставляет строки без неё"
    )


def test_revision_0029_only_adds_the_column_and_claude_md_knows_it():
    found = sorted((ROOT / "alembic" / "versions").glob("0029_*.py"))
    assert found, "нет ревизии 0029 с ключом Tavily"
    source = found[0].read_text(encoding="utf-8")
    assert 'down_revision = "0028_' in source, "0029 не продолжает 0028"
    assert "tavily_api_key_encrypted" in source and "add_column" in source
    assert "drop_column" not in source and "alter_column" not in source, (
        "expand-ревизия ничего не удаляет и не меняет: её применяет старый код"
    )
    assert re.search(r"def downgrade\(\):\s+raise", source), (
        "downgrade обязан бросать: миграции только вперёд"
    )
    claude = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    head = re.search(r"(\d+) ревизий, head `(\d{4})`", claude)
    assert head and int(head.group(2)) >= 29, "CLAUDE.md не знает о ревизии 0029"


# --------------------------------------------------------------------------
# Сервисный слой: только зашифрованным
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_key_is_stored_encrypted_and_read_back(db, user):
    await save_integration_secrets(db, user.id, tavily_api_key=TAVILY_KEY)
    row = (
        await db.execute(select(Integration).where(Integration.user_id == user.id))
    ).scalar_one()
    await db.refresh(row)
    assert row.tavily_api_key_encrypted, "ключ не записан"
    assert TAVILY_KEY not in row.tavily_api_key_encrypted, (
        "ключ лежит в базе открытым текстом"
    )
    assert decrypt(row.tavily_api_key_encrypted) == TAVILY_KEY
    assert integration_secrets(row)["tavily_api_key"] == TAVILY_KEY

    # None — «поле не передано»: другой секрет сохраняется, ключ Tavily цел
    await save_integration_secrets(db, user.id, ollama_api_key="x")
    await db.refresh(row)
    assert integration_secrets(row)["tavily_api_key"] == TAVILY_KEY

    # "" — «очистить»
    await save_integration_secrets(db, user.id, tavily_api_key="")
    await db.refresh(row)
    assert row.tavily_api_key_encrypted is None
    assert integration_secrets(row)["tavily_api_key"] == ""


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_key_comes_back_only_masked(anon_client, db, user):
    await act_as(anon_client, db, user)
    empty = (await anon_client.get("/api/tavily")).json()
    assert empty == {"has_key": False, "api_key_masked": ""}, empty

    saved = await anon_client.post("/api/tavily", json={"api_key": TAVILY_KEY})
    assert saved.status_code == 200, saved.text
    assert TAVILY_KEY not in saved.text, "ответ сохранения вернул сам ключ"

    body = (await anon_client.get("/api/tavily")).json()
    assert body["has_key"] is True
    assert body["api_key_masked"].endswith(TAVILY_KEY[-4:])
    assert body["api_key_masked"] != TAVILY_KEY
    for url in ("/api/tavily", "/api/openrouter", "/api/ollama", "/api/llm-provider"):
        resp = await anon_client.get(url)
        assert TAVILY_KEY not in resp.text, f"{url} отдал ключ Tavily наружу"


@pytest.mark.asyncio
async def test_form_without_the_field_keeps_the_key(anon_client, db, user):
    await act_as(anon_client, db, user)
    await anon_client.post("/api/tavily", json={"api_key": TAVILY_KEY})
    await anon_client.post("/api/tavily", json={})
    assert (await anon_client.get("/api/tavily")).json()["has_key"] is True, (
        "сохранение без поля ключа стёрло ключ"
    )
    await anon_client.post("/api/tavily", json={"api_key": ""})
    assert (await anon_client.get("/api/tavily")).json()["has_key"] is False


@pytest.mark.asyncio
async def test_key_stays_inside_its_tenant(anon_client, db, user, user_b):
    await act_as(anon_client, db, user)
    await anon_client.post("/api/tavily", json={"api_key": TAVILY_KEY})

    await act_as(anon_client, db, user_b)
    body = (await anon_client.get("/api/tavily")).json()
    assert body["has_key"] is False, "сосед видит, что у A есть ключ Tavily"
    shown = await anon_client.post("/api/tavily/reveal")
    assert shown.json()["secret"] == "", "показан чужой ключ Tavily"


@pytest.mark.asyncio
async def test_reveal_shows_the_key_to_its_owner_and_leaves_a_trace(
    anon_client, db, user
):
    await act_as(anon_client, db, user)
    await anon_client.post("/api/tavily", json={"api_key": TAVILY_KEY})
    shown = await anon_client.post("/api/tavily/reveal")
    assert shown.status_code == 200, shown.text
    assert shown.json()["secret"] == TAVILY_KEY

    journal = (await anon_client.get("/api/logs?limit=50")).text
    assert "ключ Tavily" in journal, "показ ключа Tavily не попал в журнал"
    assert TAVILY_KEY not in journal, "сам ключ утёк в журнал"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method, url",
    [
        ("get", "/api/tavily"),
        ("post", "/api/tavily"),
        ("post", "/api/tavily/reveal"),
        ("post", "/api/tavily/test"),
    ],
)
async def test_endpoints_are_closed_to_anonymous(anon_client, method, url):
    resp = await getattr(anon_client, method)(url)
    assert resp.status_code in (401, 403), resp.text


# --------------------------------------------------------------------------
# «Тест»: один кредит, ответ — «ок» или причина
# --------------------------------------------------------------------------


class Wire:
    """Подмена транспорта httpx — тест видит то, что ушло бы в Tavily."""

    def __init__(self, status: int = 200, json_body: dict | None = None, **kw):
        self.status = status
        self.json_body = json_body
        self.headers = kw.get("headers", {})
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status, json=self.json_body, headers=self.headers)

    def install(self, monkeypatch):
        from app.services import tavily

        real = httpx.AsyncClient
        transport = httpx.MockTransport(self.handler)

        def client(*args, **kwargs):
            kwargs["transport"] = transport
            return real(*args, **kwargs)

        monkeypatch.setattr(tavily.httpx, "AsyncClient", client)
        return self


OK_SEARCH = {
    "query": "Telegram",
    "results": [
        {
            "title": "Telegram",
            "url": "https://telegram.org/",
            "content": "Telegram is a cloud-based messaging app.",
            "score": 0.9,
        }
    ],
    "usage": {"credits": 1},
    "response_time": 0.8,
}


@pytest.mark.asyncio
async def test_check_without_a_key_is_400(anon_client, db, user):
    await act_as(anon_client, db, user)
    resp = await anon_client.post("/api/tavily/test")
    assert resp.status_code == 400, resp.text
    assert "Tavily" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_check_spends_one_basic_search(anon_client, db, user, monkeypatch):
    await act_as(anon_client, db, user)
    await anon_client.post("/api/tavily", json={"api_key": TAVILY_KEY})
    wire = Wire(200, OK_SEARCH).install(monkeypatch)

    resp = await anon_client.post("/api/tavily/test")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "ok"
    assert TAVILY_KEY not in resp.text

    assert len(wire.requests) == 1, "тест ключа сделал больше одного запроса"
    sent = wire.requests[0]
    assert str(sent.url) == "https://api.tavily.com/search"
    assert sent.headers["Authorization"] == f"Bearer {TAVILY_KEY}"
    body = json.loads(sent.content)
    assert body["search_depth"] == "basic", "тест обязан стоить 1 кредит, не 2"
    assert body["max_results"] == 1
    assert "api_key" not in body, "ключ ушёл в тело запроса, а не в заголовок"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, needle",
    [(401, "ключ"), (429, "запрос"), (432, "лимит"), (500, "ошибк")],
    ids=["auth", "rate", "quota", "server"],
)
async def test_failed_check_names_the_reason_without_the_key(
    anon_client, db, user, monkeypatch, status, needle
):
    await act_as(anon_client, db, user)
    await anon_client.post("/api/tavily", json={"api_key": TAVILY_KEY})
    # Tavily в ответе на ошибку может эхом вернуть что угодно — в том числе ключ
    Wire(status, {"detail": {"error": f"bad key {TAVILY_KEY}"}}).install(monkeypatch)

    resp = await anon_client.post("/api/tavily/test")
    assert resp.status_code == 502, resp.text
    detail = resp.json()["detail"]
    assert needle in detail.lower(), f"причина не названа: {detail}"
    assert TAVILY_KEY not in resp.text, "ключ утёк в ответ проверки"
    assert "bad key" not in resp.text, "тело ответа Tavily ушло наружу"

    journal = (await anon_client.get("/api/logs?limit=50")).text
    assert "Tavily" in journal and TAVILY_KEY not in journal


# --------------------------------------------------------------------------
# Интерфейс
# --------------------------------------------------------------------------


class _Ids(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids: dict[str, dict] = {}
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids[attrs["id"]] = {"tag": tag, **attrs}

    def handle_data(self, data):
        self.text.append(data)


def _markup() -> _Ids:
    parser = _Ids()
    parser.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    return parser


def test_integrations_tab_has_a_tavily_card():
    parser = _markup()
    text = " ".join(parser.text)
    assert "Поиск в интернете — Tavily" in text, "нет карточки Tavily"
    assert "app.tavily.com" in text, "нет подсказки, где взять ключ"
    for element in (
        "tavilyApiKey",
        "toggleTavilyKeyVisibility",
        "clearTavilyKeyBtn",
        "tavilyKeyStatus",
        "saveTavilyBtn",
        "testTavilyBtn",
    ):
        assert element in parser.ids, f"в карточке Tavily нет #{element}"
    key = parser.ids["tavilyApiKey"]
    assert key.get("type") == "password", "ключ Tavily виден в поле открытым"
    assert key.get("autocomplete") == "new-password"


def test_tavily_card_is_driven_by_integration_js():
    source = (STATIC / "js" / "integration.js").read_text(encoding="utf-8")
    for call in (
        "'/api/tavily'",
        "'/api/tavily/reveal'",
        "'/api/tavily/test'",
        "export async function loadTavilyConfig",
    ):
        assert call in source, f"integration.js не знает {call}"
    assert "withSecret(" in source and "tavilyApiKey" in source
    main = (STATIC / "js" / "main.js").read_text(encoding="utf-8")
    assert main.count("loadTavilyConfig()") >= 2, (
        "карточка Tavily не загружается ни при старте, ни при открытии вкладки"
    )
