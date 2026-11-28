"""Клиент OpenRouter Decisions: проверка поста перед комментарием (задача 15.3).

Решения владельца 2026-11-28: модель — только `liquid/d1.2-ultra` через
OpenRouter, даже если активный провайдер кабинета — Ollama. Категории пропуска
приходят строками из `commenter_settings.skip_categories`, код сам добавляет
«Обычный пост». Пропуск — только если победила категория пропуска с
вероятностью ≥ 0,7. Любой сбой — «нет ответа» (`None`): шаг пропускается,
пост идёт дальше (fail-open), тревоги нет.

Проверяется сам HTTP-запрос через `httpx.MockTransport`: куда ушёл, что в
теле. Ключ собирается в рантайме — секрет-скан CI не отличает выдуманный ключ
от живого (как в test_53 и test_171).
"""

import json
import logging

import httpx
import pytest

from app.models import DEFAULT_SKIP_CATEGORIES
from app.services import decisions
from app.services.decisions import (
    DECISIONS_MODEL,
    SKIP_THRESHOLD,
    classify_post,
    parse_skip_categories,
)

KEY = "sk-" + "or-v1-" + "0a1b2c3d4e5f6789" * 2
DEFAULT_URL = "https://openrouter.ai/api/alpha/decisions"
CATS = ["Реклама", "Розыгрыш", "Продажа курса или услуги", "Репост чужого канала"]


class Net:
    """Подмена транспорта: каждый запрос записывается, ответ — из `reply`."""

    def __init__(self, reply):
        self.reply = reply
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        r = self.reply(request) if callable(self.reply) else self.reply
        if isinstance(r, httpx.Response):
            return r
        return httpx.Response(200, json=r)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def body(self) -> dict:
        return json.loads(self.requests[-1].content)


def _question_id(body: dict) -> str:
    (qid,) = body["questions"]
    return qid


def _criteria(body: dict) -> dict:
    return body["questions"][_question_id(body)]["criteria"]


def _key_for(body: dict, title: str) -> str:
    for k, v in _criteria(body).items():
        if v.startswith(title):
            return k
    raise AssertionError(f"категории {title!r} нет в criteria: {_criteria(body)}")


def _answer(title: str, prob: float, *, usage=None):
    """Ответ, где победила категория `title` с вероятностью `prob`."""

    def reply(request: httpx.Request) -> dict:
        body = json.loads(request.content)
        qid = _question_id(body)
        key = _key_for(body, title)
        keys = list(_criteria(body))
        rest = (1 - prob) / max(len(keys) - 1, 1)
        probs = {k: (prob if k == key else rest) for k in keys}
        return {
            "id": "dec-1",
            "model": DECISIONS_MODEL,
            "provider": "Liquid",
            "answers": {
                qid: {
                    "type": "choice",
                    "choice": key,
                    "probabilities": probs,
                    "confidence": prob,
                }
            },
            "usage": usage or {"input_tokens": 475, "output_tokens": 74, "cost": 2e-5},
        }

    return reply


async def _classify(net: Net, text: str = "Розыгрыш iPhone среди подписчиков!", **kw):
    kw.setdefault("api_key", KEY)
    return await classify_post(text, CATS, transport=net.transport, **kw)


# --- вердикт -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_confident_giveaway_is_skipped():
    v = await _classify(Net(_answer("Розыгрыш", 0.93)))
    assert v is not None
    assert v.skip is True
    assert v.category == "Розыгрыш"
    assert v.probability == pytest.approx(0.93)
    assert v.tokens == 475 + 74


@pytest.mark.asyncio
async def test_unsure_skip_category_lets_post_through():
    v = await _classify(Net(_answer("Реклама", 0.6)))
    assert v is not None
    assert v.category == "Реклама"
    assert v.skip is False


@pytest.mark.asyncio
async def test_threshold_is_inclusive():
    assert SKIP_THRESHOLD == 0.7
    v = await _classify(Net(_answer("Реклама", 0.7)))
    assert v is not None and v.skip is True


@pytest.mark.asyncio
async def test_normal_post_wins_not_skipped():
    v = await _classify(Net(_answer("Обычный пост", 0.95)), text="Вышла новая версия")
    assert v is not None
    assert v.category == "Обычный пост"
    assert v.skip is False


# --- «нет ответа» -------------------------------------------------------------


@pytest.mark.asyncio
async def test_refusal_is_no_answer():
    def reply(request):
        qid = _question_id(json.loads(request.content))
        return {"answers": {qid: {"type": "refusal"}}, "usage": {}}

    assert await _classify(Net(reply)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 402, 413, 429, 500, 502, 503, 524, 529])
async def test_http_error_is_no_answer(status):
    net = Net(httpx.Response(status, json={"error": {"message": "boom"}}))
    assert await _classify(net) is None
    assert len(net.requests) == 1  # не ретраим: проверка стоит на пути комментария


@pytest.mark.asyncio
async def test_timeout_is_no_answer():
    def reply(request):
        raise httpx.ReadTimeout("timed out", request=request)

    assert await _classify(Net(reply)) is None


@pytest.mark.asyncio
async def test_connect_error_is_no_answer():
    def reply(request):
        raise httpx.ConnectError("no route", request=request)

    assert await _classify(Net(reply)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [{}, {"answers": {}}, {"answers": {"x": "строка"}}, {"answers": None}, [1, 2, 3]],
)
async def test_unexpected_shape_is_no_answer(payload):
    assert await _classify(Net(payload)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("probability", ["0.9", None, True, 1.5, -0.1])
async def test_bad_probability_is_no_answer(probability):
    def reply(request):
        body = json.loads(request.content)
        key = _key_for(body, "Розыгрыш")
        return {
            "answers": {
                _question_id(body): {
                    "type": "choice",
                    "choice": key,
                    "probabilities": {key: probability},
                    "confidence": probability,
                }
            }
        }

    assert await _classify(Net(reply)) is None


@pytest.mark.asyncio
async def test_unknown_choice_key_is_no_answer():
    def reply(request):
        qid = _question_id(json.loads(request.content))
        return {"answers": {qid: {"type": "choice", "choice": "nope", "confidence": 1}}}

    assert await _classify(Net(reply)) is None


@pytest.mark.asyncio
async def test_not_json_is_no_answer():
    assert await _classify(Net(httpx.Response(200, text="<html>gw</html>"))) is None


@pytest.mark.asyncio
async def test_no_key_no_request():
    net = Net(_answer("Розыгрыш", 0.93))
    assert await _classify(net, api_key="") is None
    assert await _classify(net, api_key=None) is None
    assert net.requests == []


@pytest.mark.asyncio
async def test_empty_post_no_request():
    net = Net(_answer("Розыгрыш", 0.93))
    assert await _classify(net, text="   \n") is None
    assert await _classify(net, text=None) is None
    assert net.requests == []


@pytest.mark.asyncio
async def test_missing_usage_counts_zero_tokens():
    def reply(request):
        data = _answer("Розыгрыш", 0.93)(request)
        del data["usage"]
        return data

    v = await _classify(Net(reply))
    assert v is not None and v.tokens == 0 and v.skip is True


def test_timeout_is_short():
    assert 0 < decisions.DECISIONS_TIMEOUT <= 15


# --- запрос -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_request_shape():
    net = Net(_answer("Обычный пост", 0.9))
    await _classify(net, text="Текст поста")
    req = net.requests[0]
    assert str(req.url) == DEFAULT_URL
    assert req.method == "POST"
    assert req.headers["authorization"] == f"Bearer {KEY}"
    body = net.body()
    assert body["model"] == DECISIONS_MODEL == "liquid/d1.2-ultra"
    assert body["state"] == "Текст поста"
    q = body["questions"][_question_id(body)]
    assert q["type"] == "choice"
    assert q["instructions"]
    keys = list(q["criteria"])
    assert all(k.isascii() and k.isidentifier() for k in keys), keys
    titles = list(q["criteria"].values())
    for title in [*CATS, "Обычный пост"]:
        assert any(v.startswith(title) for v in titles), (title, titles)
    assert len(keys) == len(CATS) + 1


@pytest.mark.asyncio
async def test_long_post_is_trimmed():
    net = Net(_answer("Обычный пост", 0.9))
    await _classify(net, text="я" * 50_000)
    assert len(net.body()["state"]) == decisions.MAX_POST_CHARS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        (None, DEFAULT_URL),
        ("", DEFAULT_URL),
        ("https://openrouter.ai/api/v1", DEFAULT_URL),
        (
            "https://proxy.example.com/api/v1/",
            "https://proxy.example.com/api/alpha/decisions",
        ),
        ("не адрес", DEFAULT_URL),
        ("ftp://openrouter.ai/api/v1", DEFAULT_URL),
    ],
)
async def test_url_from_tenant_base_url(base_url, expected):
    net = Net(_answer("Обычный пост", 0.9))
    await _classify(net, base_url=base_url)
    assert str(net.requests[0].url) == expected


@pytest.mark.asyncio
async def test_key_not_in_logs(caplog):
    caplog.set_level(logging.DEBUG)

    def leaky(request):
        auth = request.headers["authorization"]
        raise httpx.ConnectError(f"failed {auth}", request=request)

    assert await _classify(Net(leaky)) is None
    assert await _classify(Net(httpx.Response(401, json={"error": KEY}))) is None
    assert caplog.records, "сбой должен оставить след в логе (без ключа)"
    assert KEY not in caplog.text


@pytest.mark.asyncio
async def test_user_normal_category_not_duplicated():
    net = Net(_answer("Обычный пост", 0.9))
    await classify_post(
        "текст", ["Реклама", "обычный пост"], api_key=KEY, transport=net.transport
    )
    titles = list(_criteria(net.body()).values())
    assert sum(v.lower().startswith("обычный пост") for v in titles) == 1


# --- parse_skip_categories ---------------------------------------------------


def test_parse_default_categories():
    assert parse_skip_categories(DEFAULT_SKIP_CATEGORIES) == CATS


def test_parse_cleans_lines():
    raw = "  Реклама \n\n\r\nРозыгрыш\nреклама\nРозыгрыш\n   \n"
    assert parse_skip_categories(raw) == ["Реклама", "Розыгрыш"]
    assert parse_skip_categories("") == []
    assert parse_skip_categories(None) == []


def test_parse_caps_count_and_length():
    raw = "\n".join(f"Категория {i}" for i in range(100))
    assert len(parse_skip_categories(raw)) == decisions.MAX_SKIP_CATEGORIES
    (long,) = parse_skip_categories("я" * 1000)
    assert len(long) == decisions.MAX_CATEGORY_LEN
