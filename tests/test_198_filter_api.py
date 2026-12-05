"""API единого фильтра (задача 15.32).

Решения владельца (`docs/PLAN.md`, «Следующее: единый фильтр»):

- настройки Комментатора принимают и отдают `filter_config`; неверный конфиг
  — отказ с причиной словами; «Модель» без ключа OpenRouter — 400 (как
  прежняя проверка поста);
- `GET /api/commenter/defaults` — шаблоны конфигов в `catalog`: Комментатор
  (перенос категорий) и Собеседник («Да/Нет» про ИИ, порог 7,5, «Отбирает»);
- `POST /api/filter/preview` — итоговый JSON запроса без вызова модели (вид
  «{ } JSON» с «Копировать»);
- `POST /api/filter/test` — «Проверить на примере»: вызов d1.2-ultra ключом
  тенанта, без ключа — 400, не чаще 10 в минуту на кабинет.

Поведенческие — на тестовой базе conftest; Decisions подменяется
зависимостью `get_decisions_ask`, в сеть тест не ходит.
"""

import pytest
from conftest import act_as
from sqlalchemy import select

from app.models import DEFAULT_SKIP_CATEGORIES, CommenterSettings, Monitor

pytestmark = pytest.mark.asyncio

QID = "filter"

WORDS = {"mode": "words", "words": "казино, ставки"}
MODEL = {
    "mode": "model",
    "words": "",
    "type": "noul",
    "question": "Это реклама?",
    "yes": "продают товар",
    "no": "",
    "threshold": 7.5,
    "direction": "exclude",
}


async def _commenter(client, **settings) -> dict:
    body = {"title": "Комменты", "action_kind": "commenter", "commenter": settings}
    created = await client.post("/api/sources", json=body)
    assert created.status_code == 201, created.text
    return created.json()


async def _patch(client, public_id: str, **body):
    return await client.patch(f"/api/sources/{public_id}/commenter", json=body)


async def _openrouter(db, user):
    from app.services.integrations import save_integration_secrets

    await save_integration_secrets(db, user.id, openrouter_api_key="sk-or-test")


async def _listed(client, public_id: str) -> dict:
    sources = (await client.get("/api/sources")).json()["sources"]
    return next(s for s in sources if s["public_id"] == public_id)


async def _settings(db, public_id: str) -> CommenterSettings:
    source = await db.scalar(
        select(Monitor)
        .where(Monitor.public_id == public_id)
        .execution_options(populate_existing=True)
    )
    return await db.scalar(
        select(CommenterSettings)
        .where(CommenterSettings.monitor_id == source.id)
        .execution_options(populate_existing=True)
    )


class Ask:
    def __init__(self, reply):
        self.reply = reply
        self.calls: list[dict] = []

    async def __call__(self, body, *, api_key, base_url=None, **kw):
        self.calls.append({"body": body, "api_key": api_key})
        return self.reply


def _api(name: str):
    """Имя из app.api.sources — через getattr: красная фаза падает на assert."""
    from app.api import sources

    found = getattr(sources, name, None)
    assert found is not None, f"в app/api/sources.py нет {name}"
    return found


@pytest.fixture
def fake_ask(app):
    get_decisions_ask = _api("get_decisions_ask")

    ask = Ask(
        {
            "answers": {QID: {"type": "noul", "noul": 0.82, "confidence": 0.9}},
            "usage": {"input_tokens": 400, "output_tokens": 20},
        }
    )
    app.dependency_overrides[get_decisions_ask] = lambda: ask
    yield ask
    app.dependency_overrides.pop(get_decisions_ask, None)


# --------------------------------------------------------------------------
# Сохранение
# --------------------------------------------------------------------------


async def test_create_with_a_filter(anon_client, db, user):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto", filter_config=WORDS)
    cfg = card["commenter"].get("filter_config")
    assert cfg and cfg["mode"] == "words" and cfg["words"] == "казино, ставки", cfg
    # стоп-слова источника зеркалятся: их читает карточка и старый код
    source = await db.scalar(
        select(Monitor).where(Monitor.public_id == card["public_id"])
    )
    assert source.stop_words.split("\n") == ["казино", "ставки"]


async def test_the_model_needs_an_openrouter_key(anon_client, db, user):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    refused = await _patch(anon_client, card["public_id"], filter_config=MODEL)
    assert refused.status_code == 400, refused.text
    assert "openrouter" in refused.json()["detail"].lower()

    await _openrouter(db, user)
    saved = await _patch(anon_client, card["public_id"], filter_config=MODEL)
    assert saved.status_code == 200, saved.text
    commenter = saved.json()["commenter"]
    assert commenter["filter_config"]["type"] == "noul"
    assert commenter["filter_config"]["threshold"] == 7.5
    assert commenter["precheck_enabled"] is True, "старое поле не отражает «Модель»"
    listed = await _listed(anon_client, card["public_id"])
    assert listed["commenter"]["filter_config"]["question"] == "Это реклама?"


@pytest.mark.parametrize(
    ("over", "word"),
    [
        ({"threshold": 7.3}, "0,5"),
        ({"question": ""}, "вопрос"),
        (
            {"type": "choice", "options": [{"label": "Реклама", "marked": True}]},
            "вариант",
        ),
        ({"type": "score", "levels": ["один"]}, "уров"),
    ],
)
async def test_a_broken_filter_is_refused_with_a_reason(
    anon_client, db, user, over, word
):
    await act_as(anon_client, db, user)
    await _openrouter(db, user)
    card = await _commenter(anon_client, mode="auto")
    refused = await _patch(
        anon_client, card["public_id"], filter_config={**MODEL, **over}
    )
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert isinstance(detail, str), f"причина не словами: {detail}"
    assert word in detail, detail


async def test_an_old_commenter_shows_its_moved_filter(anon_client, db, user):
    """Строка без конфига (её создал старый код) — перенос на лету."""
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    settings = await _settings(db, card["public_id"])
    settings.precheck_enabled = True
    settings.filter_config = None
    await db.commit()
    cfg = (await _listed(anon_client, card["public_id"]))["commenter"]["filter_config"]
    assert cfg["mode"] == "model" and cfg["type"] == "choice"
    assert [o["label"] for o in cfg["options"]][-1] == "Обычный пост"
    assert cfg["threshold"] == 7 and cfg["direction"] == "exclude"


async def test_old_fields_put_the_filter_back_on_the_move_rule(anon_client, db, user):
    """Старый клиент (фронтенд до 15.33 в окно выкладки) шлёт precheck_enabled
    и категории — действует перенос из них, а не застывший конфиг."""
    await act_as(anon_client, db, user)
    await _openrouter(db, user)
    card = await _commenter(anon_client, mode="auto", filter_config=MODEL)
    saved = await _patch(
        anon_client,
        card["public_id"],
        precheck_enabled=False,
        skip_categories="Реклама",
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["commenter"]["filter_config"]["mode"] == "none"
    assert (await _settings(db, card["public_id"])).filter_config is None


async def test_source_stop_words_reach_a_stored_filter(anon_client, db, user):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto", filter_config=WORDS)
    patched = await anon_client.patch(
        f"/api/sources/{card['public_id']}", json={"stop_words": "лотерея\nказино"}
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["commenter"]["filter_config"]["words"] == "лотерея, казино"


async def test_digest_has_no_filter(anon_client, db, user):
    await act_as(anon_client, db, user)
    created = await anon_client.post("/api/sources", json={"title": "Сводка"})
    assert created.json()["commenter"] is None


# --------------------------------------------------------------------------
# Шаблоны
# --------------------------------------------------------------------------


async def test_defaults_carry_filter_templates(anon_client, db, user):
    await act_as(anon_client, db, user)
    data = (await anon_client.get("/api/commenter/defaults")).json()
    assert not any(isinstance(v, list) for v in data.values()), (
        "список в корне ответа свип test_30 примет за данные пользователя"
    )
    templates = data["catalog"]["filter_templates"]
    commenter = templates["commenter"]
    assert commenter["type"] == "choice" and commenter["threshold"] == 7
    assert [(o["label"], o["marked"]) for o in commenter["options"]] == [
        *[(c, True) for c in DEFAULT_SKIP_CATEGORIES.split("\n")],
        ("Обычный пост", False),
    ]
    talk = templates["interlocutor"]
    assert talk["type"] == "noul" and talk["threshold"] == 7.5
    assert talk["direction"] == "include"
    assert talk["question"].startswith("Это вопрос или просьба о помощи")
    default = data["catalog"]["filter_default"]
    assert default["mode"] == "none"
    # переключение на «Модель» сразу показывает категории по умолчанию
    assert default["options"] == commenter["options"]


# --------------------------------------------------------------------------
# Предпросмотр JSON
# --------------------------------------------------------------------------


async def test_preview_is_the_exact_request_without_a_call(
    anon_client, db, user, fake_ask
):
    await act_as(anon_client, db, user)
    resp = await anon_client.post(
        "/api/filter/preview", json={"filter_config": MODEL, "text": "Купите курс"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["request"] == {
        "model": "liquid/d1.2-ultra",
        "state": "Купите курс",
        "questions": {
            QID: {
                "type": "noul",
                "instructions": "Это реклама?",
                "criteria": {"true": "продают товар"},
            }
        },
    }
    assert not fake_ask.calls, "предпросмотр вызвал модель"


async def test_preview_has_a_sample_post_without_text(anon_client, db, user):
    await act_as(anon_client, db, user)
    resp = await anon_client.post("/api/filter/preview", json={"filter_config": MODEL})
    assert resp.status_code == 200, resp.text
    assert resp.json()["request"]["state"].strip()


async def test_preview_refuses_a_broken_filter(anon_client, db, user):
    await act_as(anon_client, db, user)
    resp = await anon_client.post(
        "/api/filter/preview", json={"filter_config": {**MODEL, "question": ""}}
    )
    assert resp.status_code == 422 and isinstance(resp.json()["detail"], str)


# --------------------------------------------------------------------------
# Проверить на примере
# --------------------------------------------------------------------------


async def test_check_without_a_key_is_refused(anon_client, db, user, fake_ask):
    await act_as(anon_client, db, user)
    resp = await anon_client.post(
        "/api/filter/test", json={"filter_config": MODEL, "text": "Купите курс"}
    )
    assert resp.status_code == 400, resp.text
    assert "openrouter" in resp.json()["detail"].lower()
    assert not fake_ask.calls


async def test_check_on_an_example(anon_client, db, user, fake_ask):
    await act_as(anon_client, db, user)
    await _openrouter(db, user)
    resp = await anon_client.post(
        "/api/filter/test", json={"filter_config": MODEL, "text": "Купите курс"}
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert result["label"] == "да"
    assert result["probability"] == pytest.approx(0.82)
    assert result["threshold_met"] is True
    assert result["outcome"] == "пропуск"  # «Отсеивает»: уверенное «да» — пропуск
    assert result["probabilities"]["да"] == pytest.approx(0.82)
    assert result["reason"]
    (call,) = fake_ask.calls
    assert call["api_key"] == "sk-or-test", "вызов не ключом тенанта"
    assert call["body"]["state"] == "Купите курс"


async def test_check_reports_a_failure(anon_client, db, user, fake_ask):
    await act_as(anon_client, db, user)
    await _openrouter(db, user)
    fake_ask.reply = {"answers": {QID: {"type": "refusal"}}}
    resp = await anon_client.post(
        "/api/filter/test", json={"filter_config": MODEL, "text": "Купите курс"}
    )
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert result["passed"] is None and result["outcome"] == "сбой"


async def test_check_needs_a_text(anon_client, db, user, fake_ask):
    await act_as(anon_client, db, user)
    await _openrouter(db, user)
    resp = await anon_client.post(
        "/api/filter/test", json={"filter_config": MODEL, "text": "   "}
    )
    assert resp.status_code == 422, resp.text
    assert not fake_ask.calls


async def test_check_is_rate_limited(anon_client, db, user, fake_ask):
    limit = _api("FILTER_TEST_LIMIT")
    await act_as(anon_client, db, user)
    await _openrouter(db, user)
    body = {"filter_config": MODEL, "text": "Купите курс"}
    for _ in range(limit):
        assert (
            await anon_client.post("/api/filter/test", json=body)
        ).status_code == 200
    over = await anon_client.post("/api/filter/test", json=body)
    assert over.status_code == 429, over.text
    assert len(fake_ask.calls) == limit
    assert limit <= 10
