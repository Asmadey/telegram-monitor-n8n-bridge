"""Реестр LLM-провайдеров: OpenRouter и Ollama Cloud (задача 15.2).

Решение владельца 2026-11-28: на «Интеграции» хранятся два провайдера, и
активный из них — на весь кабинет, включая «Сводку». С 2026-11-29 (15.2а)
оба — вкладки одной карточки «ИИ-провайдер», активный выбирается кнопкой
«Сделать активным» вместо выпадающего списка.
Ollama пишет только текст; классификация (15.3) всегда идёт через OpenRouter.

Главная ловушка — structured output. OpenRouter его умеет (строгая
`json_schema`), облако Ollama — нет: запрос со схемой там отвергается, и
«Сводка» на режиме шаблона молча перестала бы работать. Поэтому проверяется
не «вызвался ли caller», а сам HTTP-запрос: куда ушёл, с каким ключом и что
лежит в теле.

Ключи тестов собираются в рантайме — по той же причине, что в test_53:
секрет-скан CI не отличает выдуманный ключ от живого.
"""

import json
import re
from html.parser import HTMLParser
from pathlib import Path

import httpx
import pytest
from conftest import act_as
from sqlalchemy import select

from app import models
from app.models import Integration, LLMUsage
from app.security.crypto import decrypt
from app.services import llm
from app.services.findings import parse_findings, response_schema
from app.services.integrations import save_integration_secrets

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
OLLAMA_KEY = "olm" + "-test-" + "0123456789abcdef" * 2
OPENROUTER_KEY = "sk-" + "or-v1-" + "fedcba9876543210" * 2
OLLAMA_MODEL = "gpt-oss:120b"
OLLAMA_URL = "https://ollama.com/v1/chat/completions"


def _msgs(n: int = 2) -> list[dict]:
    return [
        {"id": i, "text": f"пост {i}", "post_url": f"https://t.me/c/{i}"}
        for i in range(1, n + 1)
    ]


class Wire:
    """Подмена транспорта httpx: что ушло в сеть — то и видно тесту."""

    def __init__(self, content: str = "ответ модели", tokens: int = 77):
        self.requests: list[httpx.Request] = []
        self.content = content
        self.tokens = tokens

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": self.content}}],
                "usage": {"total_tokens": self.tokens},
            },
        )

    def install(self, monkeypatch):
        real = httpx.AsyncClient
        transport = httpx.MockTransport(self.handler)

        def client(*args, **kwargs):
            kwargs["transport"] = transport
            return real(*args, **kwargs)

        monkeypatch.setattr(llm.httpx, "AsyncClient", client)
        return self

    def bodies(self) -> list[dict]:
        return [json.loads(r.content or b"{}") for r in self.requests]

    def urls(self) -> list[str]:
        return [str(r.url) for r in self.requests]


async def _integration(db, user_id: int, **fields) -> Integration:
    await save_integration_secrets(
        db,
        user_id,
        openrouter_api_key=fields.pop("openrouter_key", OPENROUTER_KEY),
        **(
            {"ollama_api_key": fields.pop("ollama_key")}
            if "ollama_key" in fields
            else {}
        ),
    )
    row = (
        await db.execute(select(Integration).where(Integration.user_id == user_id))
    ).scalar_one()
    row.openrouter_enabled = True
    for name, value in fields.items():
        setattr(row, name, value)
    await db.commit()
    return row


async def _tokens(db, user_id: int) -> int:
    rows = (
        await db.scalars(select(LLMUsage.tokens).where(LLMUsage.user_id == user_id))
    ).all()
    return sum(rows)


# --------------------------------------------------------------------------
# Схема
# --------------------------------------------------------------------------


def test_providers_are_a_named_list():
    assert getattr(models, "LLM_PROVIDERS", None) == ("openrouter", "ollama"), (
        "нет перечня LLM_PROVIDERS — значение колонки llm_provider не с чем сверить"
    )


def test_integration_keeps_the_second_provider():
    columns = Integration.__table__.columns
    for name in ("llm_provider", "ollama_api_key_encrypted", "ollama_model"):
        assert name in columns, f"в integrations нет колонки {name}"
    provider = columns["llm_provider"]
    assert not provider.nullable
    assert provider.server_default is not None, (
        "без умолчания на стороне базы старый код, создающий строку интеграций, "
        "упадёт на NOT NULL"
    )
    assert "openrouter" in str(provider.server_default.arg)


def test_revision_0024_only_adds_columns():
    found = sorted((ROOT / "alembic" / "versions").glob("0024_*.py"))
    assert found, "нет ревизии 0024 с реестром провайдеров"
    source = found[0].read_text(encoding="utf-8")
    assert 'down_revision = "0023_' in source, "0024 не продолжает 0023"
    for column in ("llm_provider", "ollama_api_key_encrypted", "ollama_model"):
        assert column in source, f"ревизия не добавляет {column}"
    assert "drop_column" not in source and "alter_column" not in source, (
        "expand-ревизия ничего не удаляет и не меняет: её применяет старый код"
    )
    assert re.search(r"def downgrade\(\):\s+raise", source), (
        "downgrade обязан бросать: миграции только вперёд"
    )


# --------------------------------------------------------------------------
# Вызов Ollama
# --------------------------------------------------------------------------


async def test_ollama_caller_goes_to_the_cloud_without_a_schema(_env):
    maker = getattr(llm, "ollama_caller", None)
    assert maker is not None, "нет ollama_caller в app/services/llm.py"
    wire = Wire(tokens=4242)
    caller = maker(
        api_key=OLLAMA_KEY,
        model=OLLAMA_MODEL,
        transport=httpx.MockTransport(wire.handler),
    )
    text, tokens = await caller(
        {
            "model": OLLAMA_MODEL,
            "messages": [{"role": "user", "content": "привет"}],
            "response_format": {"type": "json_schema", "json_schema": {}},
            "provider": {"require_parameters": True},
        }
    )
    assert (text, tokens) == ("ответ модели", 4242)
    assert wire.urls() == [OLLAMA_URL]
    assert wire.requests[0].headers["Authorization"] == f"Bearer {OLLAMA_KEY}"
    body = wire.bodies()[0]
    assert "response_format" not in body, (
        "облако Ollama не умеет structured output — схема отвергнет запрос"
    )
    assert "provider" not in body, "маршрутизация OpenRouter Ollama ни к чему"
    assert body["model"] == OLLAMA_MODEL


async def test_summary_with_ollama_sends_no_schema(db, user, monkeypatch):
    await _integration(
        db,
        user.id,
        ollama_key=OLLAMA_KEY,
        llm_provider="ollama",
        ollama_model=OLLAMA_MODEL,
    )
    wire = Wire().install(monkeypatch)

    result = await llm.process_messages_batch_with_llm(
        db, user.id, _msgs(), schema=response_schema()
    )

    assert result == "ответ модели"
    assert wire.urls() == [OLLAMA_URL], f"запрос ушёл не туда: {wire.urls()}"
    assert wire.requests[0].headers["Authorization"] == f"Bearer {OLLAMA_KEY}"
    body = wire.bodies()[0]
    assert "response_format" not in body, body.keys()
    assert body["model"] == OLLAMA_MODEL, "в Ollama ушла модель OpenRouter"
    assert await _tokens(db, user.id) == 77, "расход Ollama не учтён"


async def test_openrouter_stays_as_it_was(db, user, monkeypatch):
    await _integration(db, user.id, ollama_key=OLLAMA_KEY)
    wire = Wire().install(monkeypatch)

    await llm.process_messages_batch_with_llm(
        db, user.id, _msgs(), schema=response_schema()
    )

    assert wire.urls() == ["https://openrouter.ai/api/v1/chat/completions"]
    assert wire.requests[0].headers["Authorization"] == f"Bearer {OPENROUTER_KEY}"
    body = wire.bodies()[0]
    assert body["response_format"]["type"] == "json_schema"
    assert body["model"] == "deepseek/deepseek-v4-flash"
    assert await _tokens(db, user.id) == 77


async def test_ollama_without_its_key_behaves_like_no_key(db, user, monkeypatch):
    """Ключ OpenRouter есть, но активен Ollama без ключа: тихо в OpenRouter
    не уходим — выбор провайдера владельца не подменяется за его спиной."""
    await _integration(db, user.id, llm_provider="ollama")
    wire = Wire().install(monkeypatch)

    assert await llm.process_messages_batch_with_llm(db, user.id, _msgs()) is None
    assert wire.requests == []
    with pytest.raises(RuntimeError, match="LLM enabled without API key"):
        await llm.process_messages_batch_with_llm(
            db, user.id, _msgs(), require_success=True
        )


async def test_switched_off_processing_stops_ollama_too(db, user, monkeypatch):
    """`openrouter_enabled` — «обработка ИИ включена» для любого провайдера."""
    row = await _integration(db, user.id, ollama_key=OLLAMA_KEY, llm_provider="ollama")
    row.openrouter_enabled = False
    await db.commit()
    wire = Wire().install(monkeypatch)

    assert await llm.process_messages_batch_with_llm(db, user.id, _msgs()) is None
    assert wire.requests == []


def test_summary_parser_survives_an_answer_without_a_schema():
    """Без схемы модель любит ограждение и пояснение — разбор их переживает."""
    answer = (
        "Вот что нашлось:\n```json\n"
        + json.dumps(
            {
                "findings": [
                    {
                        "title": "Python-разработчик",
                        "post_url": "https://t.me/c/1",
                    }
                ]
            },
            ensure_ascii=False,
        )
        + "\n```"
    )
    items, rest = parse_findings(answer)
    assert [i["title"] for i in items] == ["Python-разработчик"], (items, rest)


async def test_the_pipeline_writes_through_the_active_provider(db, user, monkeypatch):
    """«Сводка» через настоящий конвейер — без подменённого caller."""
    from test_58_worker_body import _worker
    from test_112_map_reduce import ChannelTelegram, _post, _source

    await _integration(
        db,
        user.id,
        ollama_key=OLLAMA_KEY,
        llm_provider="ollama",
        ollama_model=OLLAMA_MODEL,
    )
    source = await _source(
        db,
        user,
        channels=[("@alpha", -1001, 5, "искать вакансии")],
        answer_prompt="",
    )
    wire = Wire().install(monkeypatch)
    telegram = ChannelTelegram({-1001: ("@alpha", [_post(11)])})

    await _worker(db, telegram=telegram).poll_source(db, source)

    calls = [u for u in wire.urls() if u.endswith("/chat/completions")]
    assert calls and set(calls) == {OLLAMA_URL}, (
        f"конвейер не пошёл в активного провайдера: {wire.urls()}"
    )
    assert all(b.get("model") == OLLAMA_MODEL for b in wire.bodies() if "messages" in b)


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------


async def test_ollama_key_comes_back_only_masked(anon_client, db, user):
    await act_as(anon_client, db, user)
    saved = await anon_client.post(
        "/api/ollama", json={"api_key": OLLAMA_KEY, "model": OLLAMA_MODEL}
    )
    assert saved.status_code == 200, saved.text

    body = (await anon_client.get("/api/ollama")).json()
    assert body["has_key"] is True
    assert body["model"] == OLLAMA_MODEL
    assert body["api_key_masked"].endswith(OLLAMA_KEY[-4:])
    assert "api_key" not in body
    for url in ("/api/ollama", "/api/openrouter", "/api/llm-provider"):
        resp = await anon_client.get(url)
        assert OLLAMA_KEY not in resp.text, f"{url} отдал ключ Ollama наружу"

    row = (
        await db.execute(select(Integration).where(Integration.user_id == user.id))
    ).scalar_one()
    await db.refresh(row)
    assert OLLAMA_KEY not in (row.ollama_api_key_encrypted or "")
    assert decrypt(row.ollama_api_key_encrypted) == OLLAMA_KEY


async def test_ollama_form_without_key_keeps_it(anon_client, db, user):
    await act_as(anon_client, db, user)
    await anon_client.post("/api/ollama", json={"api_key": OLLAMA_KEY})
    await anon_client.post("/api/ollama", json={"model": "qwen3-coder:480b"})
    body = (await anon_client.get("/api/ollama")).json()
    assert body["has_key"] is True, "сохранение без поля ключа стёрло ключ"
    assert body["model"] == "qwen3-coder:480b"

    await anon_client.post("/api/ollama", json={"api_key": ""})
    assert (await anon_client.get("/api/ollama")).json()["has_key"] is False


async def test_provider_switch_needs_the_key(anon_client, db, user):
    await act_as(anon_client, db, user)
    assert (await anon_client.get("/api/llm-provider")).json()["provider"] == (
        "openrouter"
    )

    refused = await anon_client.post("/api/llm-provider", json={"provider": "ollama"})
    assert refused.status_code == 400, refused.text
    assert "Ollama" in refused.json()["detail"]
    assert (await anon_client.get("/api/llm-provider")).json()["provider"] == (
        "openrouter"
    )

    bogus = await anon_client.post("/api/llm-provider", json={"provider": "gpt"})
    assert bogus.status_code in (400, 422), bogus.text

    await anon_client.post("/api/ollama", json={"api_key": OLLAMA_KEY})
    switched = await anon_client.post("/api/llm-provider", json={"provider": "ollama"})
    assert switched.status_code == 200, switched.text
    assert (await anon_client.get("/api/llm-provider")).json()["provider"] == "ollama"


async def test_ollama_models_come_from_the_tags_api(anon_client, app, db, user):
    from app.api.integrations import get_ollama_model_lister

    seen: list[str] = []

    async def lister(api_key: str) -> list[dict]:
        seen.append(api_key)
        return [{"name": "gpt-oss:120b", "size": 1}, {"name": "qwen3-coder:480b"}]

    await act_as(anon_client, db, user)
    no_key = await anon_client.get("/api/ollama/models")
    assert no_key.status_code == 400, no_key.text

    app.dependency_overrides[get_ollama_model_lister] = lambda: lister
    try:
        await anon_client.post("/api/ollama", json={"api_key": OLLAMA_KEY})
        body = (await anon_client.get("/api/ollama/models")).json()
    finally:
        app.dependency_overrides.pop(get_ollama_model_lister, None)
    assert seen == [OLLAMA_KEY], "список запрошен не ключом тенанта"
    assert [m["id"] for m in body["models"]] == ["gpt-oss:120b", "qwen3-coder:480b"]
    assert body["total"] == 2


async def test_ollama_models_failure_is_502_not_500(anon_client, app, db, user):
    from app.api.integrations import get_ollama_model_lister

    async def lister(api_key: str) -> list[dict]:
        raise httpx.ConnectError("нет сети")

    await act_as(anon_client, db, user)
    await anon_client.post("/api/ollama", json={"api_key": OLLAMA_KEY})
    app.dependency_overrides[get_ollama_model_lister] = lambda: lister
    try:
        resp = await anon_client.get("/api/ollama/models")
    finally:
        app.dependency_overrides.pop(get_ollama_model_lister, None)
    assert resp.status_code == 502, resp.text
    assert OLLAMA_KEY not in resp.text


async def test_default_lister_asks_tags_with_the_bearer_key(monkeypatch):
    from app.api.integrations import get_ollama_model_lister

    wire = Wire()

    def handler(request: httpx.Request) -> httpx.Response:
        wire.requests.append(request)
        return httpx.Response(200, json={"models": [{"name": "gpt-oss:20b"}]})

    real = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    lister = await get_ollama_model_lister()
    models_ = await lister(OLLAMA_KEY)
    assert models_ == [{"name": "gpt-oss:20b"}]
    assert wire.urls() == ["https://ollama.com/api/tags"]
    assert wire.requests[0].headers["Authorization"] == f"Bearer {OLLAMA_KEY}"


# --------------------------------------------------------------------------
# Интерфейс
# --------------------------------------------------------------------------


# Заказ владельца 2026-11-29 (задача 15.2а): провайдеры — ОДНА карточка
# «ИИ-провайдер» с вкладками OpenRouter | Ollama Cloud. Выпадающего списка
# «Активный провайдер» больше нет: активный выбирается кнопкой «Сделать
# активным» во вкладке неактивного провайдера. Вкладка только показывает
# настройки, провайдера она не меняет.

OPENROUTER_FIELDS = (
    "openrouterBaseUrl",
    "openrouterModel",
    "openrouterModelsDropdown",
    "refreshModelsBtn",
    "openrouterApiKey",
    "toggleApiKeyVisibility",
    "clearApiKeyBtn",
    "openrouterKeyStatus",
    "saveOpenRouterBtn",
    "testOpenRouterBtn",
    "openrouterTestResultBox",
)
OLLAMA_FIELDS = (
    "ollamaModel",
    "ollamaModelsDropdown",
    "ollamaModelsStatus",
    "refreshOllamaModelsBtn",
    "ollamaApiKey",
    "toggleOllamaKeyVisibility",
    "clearOllamaKeyBtn",
    "ollamaKeyStatus",
    "saveOllamaBtn",
    "testOllamaBtn",
    "ollamaTestResultBox",
)
# вкладка: (панель, метка «● активен», кнопка «Сделать активным», подсказка)
PROVIDER_TABS = {
    "providerTabOpenrouter": (
        "providerPanelOpenrouter",
        "openrouterActiveMark",
        "activateOpenrouterBtn",
        "activateOpenrouterHint",
    ),
    "providerTabOllama": (
        "providerPanelOllama",
        "ollamaActiveMark",
        "activateOllamaBtn",
        "activateOllamaHint",
    ),
}


class _Tree(HTMLParser):
    """Для каждого элемента с id — его атрибуты и id всех предков.

    Подстрочный поиск по разметке не отличает «поле внутри вкладки» от «поле
    где-то ниже по файлу» — а здесь проверяется именно вложенность.
    """

    VOID = {"input", "br", "img", "meta", "link", "hr", "source", "area", "wbr"}

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str | None] = []
        self.attrs: dict[str, dict[str, str | None]] = {}
        self.ancestors: dict[str, list[str]] = {}

    def _remember(self, attrs: list[tuple[str, str | None]]) -> str | None:
        found = dict(attrs)
        own = found.get("id")
        if own:
            self.attrs[own] = found
            self.ancestors[own] = [a for a in self.stack if a]
        return own

    def handle_starttag(self, tag, attrs):
        own = self._remember(attrs)
        if tag not in self.VOID:
            self.stack.append(own)

    def handle_startendtag(self, tag, attrs):
        self._remember(attrs)

    def handle_endtag(self, tag):
        if tag not in self.VOID and self.stack:
            self.stack.pop()


def _tree() -> _Tree:
    tree = _Tree()
    tree.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    return tree


def test_the_tree_parser_sees_nesting():
    """Self-test разборщика: пустой разбор не должен выглядеть как «всё внутри»."""
    tree = _Tree()
    tree.feed(
        '<div id="a"><input id="b"><div id="c"><svg><path d="x"/></svg>'
        '<span id="d"></span></div></div><p id="e"></p>'
    )
    assert tree.ancestors["b"] == ["a"]
    assert tree.ancestors["d"] == ["a", "c"]
    assert tree.ancestors["e"] == [], "разборщик не закрыл элементы"


def test_providers_live_in_one_card_with_tabs():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    tree = _tree()
    assert "llmProviderCard" in tree.attrs, "нет общей карточки «ИИ-провайдер»"
    assert '<div class="card-title">ИИ-провайдер</div>' in html
    assert "OpenRouter LLM" not in html, "отдельная карточка OpenRouter осталась"
    assert '<div class="card-title">Ollama Cloud</div>' not in html, (
        "отдельная карточка Ollama Cloud осталась"
    )
    # тумблер «AI Обработка» — в заголовке общей карточки, вне вкладок
    assert "llmProviderCard" in tree.ancestors["openrouterEnabled"]
    for panel, *_ in PROVIDER_TABS.values():
        assert panel not in tree.ancestors["openrouterEnabled"], (
            "тумблер «AI Обработка» спрятан во вкладку — он общий для провайдеров"
        )
    for fields, panel in (
        (OPENROUTER_FIELDS, "providerPanelOpenrouter"),
        (OLLAMA_FIELDS, "providerPanelOllama"),
    ):
        for field in fields:
            assert field in tree.attrs, f"нет поля {field}"
            assert panel in tree.ancestors[field], f"{field} не во вкладке {panel}"
            assert "llmProviderCard" in tree.ancestors[field]


def test_the_dropdown_switch_is_gone():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "js" / "integration.js").read_text(encoding="utf-8")
    assert "llmProviderSelect" not in html, "выпадающий список провайдера остался"
    assert "llmProviderSelect" not in js, "integration.js ищет снятый список"
    assert "Активный провайдер:" not in html


def test_the_tabs_speak_aria():
    tree = _tree()
    # разборщик видит элементы с id — у списка вкладок он обязан быть
    tablists = [i for i, a in tree.attrs.items() if a.get("role") == "tablist"]
    assert len(tablists) == 1, f"ожидался один role=tablist с id, найдено {tablists}"
    for tab, (panel, mark, _, _) in PROVIDER_TABS.items():
        assert tab in tree.attrs, f"нет вкладки {tab}"
        attrs = tree.attrs[tab]
        assert attrs.get("role") == "tab", f"{tab}: нет role=tab"
        assert attrs.get("aria-controls") == panel, f"{tab}: aria-controls мимо панели"
        assert attrs.get("aria-selected") in ("true", "false"), f"{tab}: aria-selected"
        assert tablists[0] in tree.ancestors[tab], f"{tab} не внутри role=tablist"
        assert "llmProviderCard" in tree.ancestors[tab]
        assert panel in tree.attrs, f"нет панели {panel}"
        assert tree.attrs[panel].get("role") == "tabpanel", f"{panel}: нет tabpanel"
        assert tree.attrs[panel].get("aria-labelledby") == tab
        assert mark in tree.attrs and tab in tree.ancestors[mark], (
            f"метка {mark} не на вкладке {tab}"
        )
    # ровно одна вкладка выбрана в разметке, её панель видна, другая скрыта
    selected = [t for t in PROVIDER_TABS if tree.attrs[t]["aria-selected"] == "true"]
    assert len(selected) == 1, f"выбрано вкладок: {selected}"
    for tab, (panel, *_) in PROVIDER_TABS.items():
        hidden = "hidden" in tree.attrs[panel]
        assert hidden is (tab not in selected), f"{panel}: видимость мимо выбора"


def test_the_tabs_are_driven_by_integration_js():
    js = (STATIC / "js" / "integration.js").read_text(encoding="utf-8")
    css = (STATIC / "css" / "main.css").read_text(encoding="utf-8")
    for tab, ids in PROVIDER_TABS.items():
        for element in (tab, *ids):
            assert element in js, f"{element} не связан с integration.js"
    assert "aria-selected" in js, "вкладки не переключают aria-selected"
    assert "ArrowRight" in js and "ArrowLeft" in js, "нет переключения стрелками"
    assert "tabIndex" in js, "фокус не ходит по вкладкам (roving tabindex)"
    assert re.search(r"\.provider-tab:focus-visible\s*\{", css), (
        "фокус вкладки не виден"
    )


def test_make_active_button_switches_the_provider():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "js" / "integration.js").read_text(encoding="utf-8")
    tree = _tree()
    for panel, _, button, hint in PROVIDER_TABS.values():
        assert button in tree.attrs, f"нет кнопки {button}"
        assert panel in tree.ancestors[button], f"{button} не в своей вкладке"
        assert hint in tree.attrs and panel in tree.ancestors[hint]
    assert html.count("Сделать активным") >= 2
    assert html.count("Сначала сохраните ключ") >= 2
    assert html.count("● активен") >= 2
    assert "включая «Сводку» и «Комментатор»" in html
    assert "Проверка постов (d1.2-ultra) всегда идёт через OpenRouter" in html
    # кнопка неактивна без ключа — по флагам сервера, а не по полю ввода
    assert "has_openrouter_key" in js and "has_ollama_key" in js
    assert ".disabled = " in js
    # переключение — тем же эндпоинтом, с тостом и перерисовкой меток
    switch = js[js.index("async function makeProviderActive") :][:1500]
    assert "'/api/llm-provider'" in switch and "method: 'POST'" in switch
    assert "showToast" in switch and "showProvider" in switch
    for url in ("/api/llm-provider", "/api/ollama/models", "/api/ollama"):
        assert url in js, f"integration.js не обращается к {url}"


async def test_ollama_check_button_uses_the_tenant_key(anon_client, app, db, user):
    """Кнопка «Тест Ollama»: ключ и модель тенанта, без ключа — понятный 400."""
    from app.api.checks import get_outbound

    calls: list[tuple] = []

    async def outbound(kind, target, payload=None):
        calls.append((kind, target, payload))
        return {"model": payload["model"], "response": "OK", "tokens": 3}

    await act_as(anon_client, db, user)
    app.dependency_overrides[get_outbound] = lambda: outbound
    try:
        missing = await anon_client.post("/api/ollama/test")
        await anon_client.post(
            "/api/ollama", json={"api_key": OLLAMA_KEY, "model": OLLAMA_MODEL}
        )
        done = await anon_client.post("/api/ollama/test")
    finally:
        app.dependency_overrides.pop(get_outbound, None)
    assert missing.status_code == 400, missing.text
    assert done.status_code == 200, done.text
    assert calls == [("ollama", OLLAMA_KEY, {"model": OLLAMA_MODEL})]
    assert OLLAMA_KEY not in done.text
