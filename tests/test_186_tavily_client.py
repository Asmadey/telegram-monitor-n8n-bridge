"""Клиент Tavily: search и extract (задача 15.18).

Решение владельца 2026-12-03: проверка фактов — необязательный шаг перед
комментарием. Сбой Tavily (лимит, нет ключа, тайм-аут, ошибка) не роняет
комментарий: он пишется без проверки, с пометкой. Поэтому клиент не бросает
исключений наружу никогда — он отвечает «нет данных» с причиной, по которой
журнал и бот скажут человеку, что произошло.

Проверяется не «вызвалась ли функция», а сам HTTP-запрос: куда ушёл, с каким
ключом и что лежит в теле — параметры зашиты владельцем (basic, 5 результатов,
месяц для свежих событий) и стоят денег.

Ключ тестов собирается в рантайме: секрет-скан CI не отличает выдуманный ключ
от живого.
"""

import ast
import importlib.util
import json
import logging
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "app" / "services" / "tavily.py"
KEY = "tvly" + "-dev-" + "a1b2c3d4e5f6a7b8" * 2


def _tavily():
    # красный — на assert, а не на ImportError (протокол CDD)
    assert importlib.util.find_spec("app.services.tavily"), "нет app/services/tavily.py"
    from app.services import tavily

    return tavily


class Wire:
    """MockTransport, который запоминает запросы и отвечает заготовкой."""

    def __init__(self, status: int = 200, body=None, *, raw: bytes | None = None):
        self.status = status
        self.body = body
        self.raw = raw
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raw is not None:
            return httpx.Response(self.status, content=self.raw)
        return httpx.Response(self.status, json=self.body)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def sent(self) -> dict:
        return json.loads(self.requests[-1].content)


def _raising(exc: Exception) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return httpx.MockTransport(handler)


SEARCH_OK = {
    "query": "NSA advisory elliptic curves",
    "answer": None,
    "results": [
        {
            "title": "NSA advisory on quantum readiness",
            "url": "https://www.nsa.gov/Press-Room/advisory",
            "content": "NSA, ONCD and CISA say the threat is not imminent.",
            "score": 0.91,
            "published_date": "2026-11-20",
        },
        {
            "title": "Filippo Valsorda: the NSA advisory",
            "url": "https://words.filippo.io/nsa-advisory/",
            "content": "A review of the advisory.",
            "score": 0.84,
        },
    ],
    "response_time": 1.1,
    "usage": {"credits": 1},
    "request_id": "req-1",
}


# --------------------------------------------------------------------------
# Граница модуля
# --------------------------------------------------------------------------


def test_module_does_not_reach_for_telethon():
    """web импортирует клиент для кнопки «Тест» — пул Telethon ему чужой."""
    assert MODULE.exists(), "нет app/services/tavily.py"
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    offenders = [m for m in imported if "telethon" in m or "tg_" in m]
    assert not offenders, f"клиент Tavily тянет Telethon: {offenders}"

    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, app.services.tavily; print('telethon' in sys.modules)",
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=60,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == "False", "импорт клиента загрузил telethon"


def test_timeouts_are_short_and_extract_outwaits_its_own_server_limit():
    t = _tavily()
    assert t.SEARCH_TIMEOUT <= 10, "поиск ждёт дольше, чем живёт ценность поста"
    assert t.EXTRACT_TIMEOUT <= 15
    assert t.EXTRACT_TIMEOUT > t.EXTRACT_SERVER_TIMEOUT, (
        "клиент обрывает extract раньше, чем Tavily успевает отдать частичный "
        "ответ по своему тайм-ауту"
    )


# --------------------------------------------------------------------------
# search
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_sends_the_fixed_parameters_with_a_bearer_key():
    t = _tavily()
    wire = Wire(200, SEARCH_OK)
    result = await t.search(
        "NSA advisory elliptic curves",
        api_key=KEY,
        topic="news",
        time_range="month",
        max_results=5,
        transport=wire.transport,
    )

    assert len(wire.requests) == 1
    request = wire.requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.tavily.com/search"
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    body = wire.sent()
    assert body["query"] == "NSA advisory elliptic curves"
    assert body["search_depth"] == "basic", "advanced стоит 2 кредита"
    assert body["max_results"] == 5
    assert body["topic"] == "news"
    assert body["time_range"] == "month"
    assert body["include_answer"] is False, "готовый ответ Tavily — не источник"
    assert body["include_raw_content"] is False
    assert body["include_usage"] is True, "без usage не посчитать кредиты"
    assert KEY not in request.content.decode(), "ключ ушёл в тело запроса"
    timeout = request.extensions.get("timeout", {})
    assert timeout.get("read") == t.SEARCH_TIMEOUT

    assert result.ok and result.reason is None
    assert result.credits == 1
    first, second = result.hits
    assert first.title == "NSA advisory on quantum readiness"
    assert first.url == "https://www.nsa.gov/Press-Room/advisory"
    assert first.content.startswith("NSA, ONCD and CISA")
    assert first.published_date == "2026-11-20"
    assert first.score == pytest.approx(0.91)
    assert second.published_date is None, "даты нет — None, а не выдумка"


@pytest.mark.asyncio
async def test_search_cleans_what_it_cannot_trust():
    """Ссылки результатов станут гиперссылками в комментарии (15.20) —
    в пакет источников попадает только http(s); длинный текст обрезается."""
    t = _tavily()
    long = "x" * (t.MAX_CONTENT_CHARS * 3)
    body = {
        "results": [
            {"title": "ok", "url": "https://example.org/a", "content": long},
            {"title": "js", "url": "javascript:alert(1)", "content": "bad"},
            {"title": "ftp", "url": "ftp://example.org/f", "content": "bad"},
            {"title": None, "url": "http://example.org/b", "content": None},
            {"url": "", "content": "no url"},
            "не объект",
        ],
        "usage": {"credits": 1},
    }
    result = await t.search(
        "q",
        api_key=KEY,
        topic="general",
        time_range=None,
        max_results=5,
        transport=Wire(200, body).transport,
    )
    assert result.ok
    assert [h.url for h in result.hits] == [
        "https://example.org/a",
        "http://example.org/b",
    ]
    assert len(result.hits[0].content) <= t.MAX_CONTENT_CHARS
    assert result.hits[1].title == "" and result.hits[1].content == ""


@pytest.mark.asyncio
async def test_search_clamps_its_inputs():
    t = _tavily()
    wire = Wire(200, SEARCH_OK)
    await t.search(
        "q" * 1000,
        api_key=KEY,
        topic="sports",
        time_range="decade",
        max_results=99,
        transport=wire.transport,
    )
    body = wire.sent()
    assert len(body["query"]) <= t.MAX_QUERY_CHARS, "Tavily отвергает длинный запрос"
    assert body["topic"] == "general", "чужая тема ушла в API"
    assert "time_range" not in body, "чужое окно ушло в API"
    assert body["max_results"] <= 20


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, reason",
    [
        (401, "auth"),
        (403, "auth"),
        (429, "rate_limited"),
        (432, "quota"),
        (433, "quota"),
        (400, "error"),
        (422, "error"),
        (500, "error"),
    ],
)
async def test_search_failures_are_no_data_not_exceptions(status, reason, caplog):
    t = _tavily()
    # Маркер тела — своё слово, а не «Unauthorized»: это же слово пишет в лог
    # сам httpx фразой статуса («HTTP/1.1 401 Unauthorized»), и проверка
    # ловила бы его, а не утечку тела.
    echo = {"detail": {"error": f"echo-marker: key {KEY}"}}
    with caplog.at_level(logging.DEBUG):
        result = await t.search(
            "q",
            api_key=KEY,
            topic="general",
            time_range=None,
            max_results=5,
            transport=Wire(status, echo).transport,
        )
    assert not result.ok
    assert result.reason == reason
    assert result.hits == ()
    assert result.status == status
    assert result.reason_text, "причина без человеческого текста"
    assert KEY not in result.reason_text
    assert "echo-marker" not in result.reason_text, "тело ответа ушло в причину"
    assert KEY not in caplog.text, "ключ попал в лог"
    assert "echo-marker" not in caplog.text, "тело ответа попало в лог"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc, reason",
    [
        (httpx.ReadTimeout("slow"), "timeout"),
        (httpx.ConnectTimeout("slow"), "timeout"),
        (httpx.ConnectError("down"), "error"),
        (RuntimeError("неожиданное"), "error"),
    ],
)
async def test_search_network_failures_are_no_data(exc, reason):
    t = _tavily()
    result = await t.search(
        "q",
        api_key=KEY,
        topic="general",
        time_range=None,
        max_results=5,
        transport=_raising(exc),
    )
    assert not result.ok and result.reason == reason


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wire, reason",
    [
        (Wire(200, {"results": [], "usage": {"credits": 1}}), "empty"),
        (Wire(200, {"results": "строка"}), "error"),
        (Wire(200, ["не объект"]), "error"),
        (Wire(200, raw=b"<html>not json</html>"), "error"),
    ],
    ids=["empty", "results-not-list", "body-not-object", "not-json"],
)
async def test_search_odd_answers_are_no_data(wire, reason):
    t = _tavily()
    result = await t.search(
        "q",
        api_key=KEY,
        topic="general",
        time_range=None,
        max_results=5,
        transport=wire.transport,
    )
    assert not result.ok and result.reason == reason


@pytest.mark.asyncio
async def test_search_without_key_or_query_does_not_go_out():
    t = _tavily()
    wire = Wire(200, SEARCH_OK)
    no_key = await t.search(
        "q",
        api_key="",
        topic="general",
        time_range=None,
        max_results=5,
        transport=wire.transport,
    )
    no_query = await t.search(
        "   ",
        api_key=KEY,
        topic="general",
        time_range=None,
        max_results=5,
        transport=wire.transport,
    )
    assert wire.requests == [], "запрос ушёл без ключа или без запроса"
    assert no_key.reason == "no_key"
    assert no_query.reason == "empty"


# --------------------------------------------------------------------------
# extract
# --------------------------------------------------------------------------


EXTRACT_OK = {
    "results": [
        {
            "url": "https://www.anthropic.com/news/joint-statement-post-quantum-cryptography",
            "raw_content": "Joint statement on post-quantum cryptography. " * 3,
        }
    ],
    "failed_results": [{"url": "https://www.nsa.gov/x", "error": "timeout"}],
    "response_time": 2.0,
    "usage": {"credits": 1},
}


@pytest.mark.asyncio
async def test_extract_takes_only_http_links_and_asks_with_the_query():
    t = _tavily()
    wire = Wire(200, EXTRACT_OK)
    result = await t.extract(
        [
            "https://www.anthropic.com/news/joint-statement-post-quantum-cryptography",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "ftp://example.org/f",
            "nsa.gov",
            "https://www.nsa.gov/x",
            "https://www.nsa.gov/x",
            "  ",
        ],
        api_key=KEY,
        query="post-quantum joint statement",
        transport=wire.transport,
    )
    request = wire.requests[0]
    assert str(request.url) == "https://api.tavily.com/extract"
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    body = wire.sent()
    assert body["urls"] == [
        "https://www.anthropic.com/news/joint-statement-post-quantum-cryptography",
        "https://www.nsa.gov/x",
    ], "в extract ушла не-http ссылка или дубль"
    assert body["query"] == "post-quantum joint statement"
    assert body["extract_depth"] == "basic"
    assert body["format"] == "text"
    assert body["timeout"] == t.EXTRACT_SERVER_TIMEOUT
    assert body["include_usage"] is True
    assert request.extensions["timeout"]["read"] == t.EXTRACT_TIMEOUT

    assert result.ok
    (page,) = result.pages
    assert page.url.startswith("https://www.anthropic.com/")
    assert page.text.startswith("Joint statement")
    assert result.failed == ("https://www.nsa.gov/x",)
    assert result.credits == 1


@pytest.mark.asyncio
async def test_extract_caps_links_and_page_text():
    t = _tavily()
    urls = [f"https://example.org/{i}" for i in range(t.MAX_EXTRACT_URLS + 4)]
    huge = {
        "results": [{"url": urls[0], "raw_content": "y" * (t.MAX_PAGE_CHARS * 5)}],
        "usage": {"credits": 1},
    }
    wire = Wire(200, huge)
    result = await t.extract(urls, api_key=KEY, transport=wire.transport)
    body = wire.sent()
    assert len(body["urls"]) == t.MAX_EXTRACT_URLS
    assert "query" not in body and "chunks_per_source" not in body
    assert len(result.pages[0].text) <= t.MAX_PAGE_CHARS


@pytest.mark.asyncio
async def test_extract_with_nothing_usable_does_not_go_out():
    t = _tavily()
    wire = Wire(200, EXTRACT_OK)
    bad = await t.extract(
        ["javascript:x", "mailto:a@b.c"], api_key=KEY, transport=wire.transport
    )
    no_key = await t.extract(
        ["https://example.org"], api_key="", transport=wire.transport
    )
    assert wire.requests == []
    assert bad.reason == "empty" and no_key.reason == "no_key"


@pytest.mark.asyncio
async def test_extract_with_only_failures_is_no_data_but_keeps_them():
    """200 с пустыми results — штатный ответ Tavily, а не успех."""
    t = _tavily()
    body = {
        "results": [],
        "failed_results": [{"url": "https://example.org/a", "error": "403"}],
    }
    result = await t.extract(
        ["https://example.org/a"], api_key=KEY, transport=Wire(200, body).transport
    )
    assert not result.ok and result.reason == "empty"
    assert result.failed == ("https://example.org/a",)
    assert result.pages == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "transport, reason",
    [
        (Wire(429, {}).transport, "rate_limited"),
        (Wire(432, {}).transport, "quota"),
        (Wire(401, {}).transport, "auth"),
        (_raising(httpx.ReadTimeout("slow")), "timeout"),
        (Wire(200, raw=b"oops").transport, "error"),
    ],
    ids=["rate", "quota", "auth", "timeout", "not-json"],
)
async def test_extract_failures_are_no_data(transport, reason, caplog):
    t = _tavily()
    with caplog.at_level(logging.DEBUG):
        result = await t.extract(
            ["https://example.org/a"], api_key=KEY, transport=transport
        )
    assert not result.ok and result.reason == reason
    assert KEY not in caplog.text and KEY not in result.reason_text
