"""«Собеседник» — фильтр перед ответом (задача 15.35).

Решения владельца (`docs/PLAN.md`, раздел 19, «Собеседник»):

- режим «Ключевые слова» (`keywords`): ответ, только если в сообщении есть
  хоть одно слово — подстрока без учёта регистра, слова через запятую;
- в режиме «Модель d1.2-ultra» те же слова — необязательный бесплатный
  предфильтр, срабатывает первым;
- модель видит сообщение, N предыдущих сообщений чата и, если это ответ, —
  сообщение, на которое ответили. State:
  «Контекст чата:\\n[чч:мм] Имя: текст …\\n\\nОтвет на сообщение Имя: «…»
  \\n\\nСообщение: [чч:мм] Имя: текст»;
- сбой d1.2-ultra у Собеседника — fail-closed: не отвечаем.

Пример плана: Аня и Петя про n8n. Решение считает настоящий фильтр,
подменён только вызов Decisions.
"""

import datetime
import importlib
import importlib.util

import pytest
from conftest import act_as
from pydantic import ValidationError

from app.services import post_filter

UTC = datetime.timezone.utc
DAY = datetime.datetime(2026, 12, 5, tzinfo=UTC)

ANYA = "Кто-нибудь связывал Telegram с CRM без программиста?"
PETYA_1 = "Я пробовал Zapier, дорого выходит"
PETYA_2 = "Подскажите, как в n8n настроить агента с памятью, чтобы он помнил диалог?"
FREE = "А он вообще бесплатный?"

EXPECTED_STATE = (
    "Контекст чата:\n"
    f"[14:02] Аня: {ANYA}\n"
    f"[14:04] Петя: {PETYA_1}\n"
    "\n"
    f"Сообщение: [14:06] Петя: {PETYA_2}"
)
EXPECTED_REPLY_STATE = (
    "Контекст чата:\n"
    f"[14:02] Аня: {ANYA}\n"
    f"[14:04] Петя: {PETYA_1}\n"
    f"[14:06] Петя: {PETYA_2}\n"
    "\n"
    f"Ответ на сообщение Петя: «{PETYA_2}»\n"
    "\n"
    f"Сообщение: [14:08] Аня: {FREE}"
)


def _module():
    spec = importlib.util.find_spec("app.services.interlocutor")
    assert spec is not None, "нет модуля app/services/interlocutor.py"
    return importlib.import_module("app.services.interlocutor")


def _pf(name: str):
    found = getattr(post_filter, name, None)
    assert found is not None, f"в post_filter нет {name}"
    return found


def _line(n: int, minute: int, name: str, text: str, sender: int = 0):
    mod = _module()
    return mod.ChatLine(
        id=n,
        date=DAY.replace(hour=14, minute=minute),
        sender_id=sender or n,
        name=name,
        text=text,
    )


def _template(**over) -> post_filter.FilterConfig:
    return post_filter.FilterConfig.model_validate(
        {**post_filter.INTERLOCUTOR_TEMPLATE, **over}
    )


class Ask:
    """Двойник Decisions: «да» с заданной вероятностью; None — сбой."""

    def __init__(self, p):
        self.p = p
        self.calls: list[dict] = []

    async def __call__(self, body, *, api_key, base_url=None, **kw):
        self.calls.append(body)
        if self.p is None:
            return None
        return {
            "answers": {"filter": {"type": "noul", "noul": self.p}},
            "usage": {"input_tokens": 300, "output_tokens": 5},
        }


# --------------------------------------------------------------------------
# Ключевые слова
# --------------------------------------------------------------------------


def test_keywords_mode_needs_at_least_one_word():
    config = post_filter.FilterConfig(mode="keywords", words="n8n, нейросет")
    assert config.mode == "keywords"
    with pytest.raises(ValidationError) as caught:
        post_filter.FilterConfig(mode="keywords", words=" , ")
    assert "ключев" in str(caught.value).lower()


@pytest.mark.parametrize(
    ("text", "passes"),
    [
        (PETYA_2, True),  # «n8n» в середине
        ("Какую НЕЙРОСЕТЬ взять для текстов?", True),  # основа, без регистра
        ("Всем привет, кто на митап в пятницу?", False),
        ("", False),
    ],
)
def test_keywords_let_through_only_messages_with_a_word(text, passes):
    config = post_filter.FilterConfig(mode="keywords", words="n8n, нейросет")
    miss = _pf("keyword_miss")(config, text)
    assert (miss is None) is passes, (text, miss)
    if not passes:
        assert "ключев" in miss, miss


def test_keywords_are_a_free_prefilter_of_the_model_mode():
    with_words = _template(words="n8n, gpt")
    assert _pf("keyword_miss")(with_words, "Как дела?") is not None
    assert _pf("keyword_miss")(with_words, PETYA_2) is None
    # без слов предфильтра нет — решает модель
    assert _pf("keyword_miss")(_template(), "Как дела?") is None


def test_keywords_are_not_stop_words():
    """У Комментатора слова отсеивают; ключевые слова Собеседника стоп-словами
    не становятся — `words_list` слушателя Комментатора их не видит."""
    config = post_filter.FilterConfig(mode="keywords", words="n8n")
    assert config.words_list() == []
    assert hasattr(config, "keywords_list"), "нет списка ключевых слов"
    assert config.keywords_list() == ["n8n"]


# --------------------------------------------------------------------------
# State с контекстом
# --------------------------------------------------------------------------


def test_state_is_built_as_in_the_plan():
    mod = _module()
    context = [_line(1, 2, "Аня", ANYA, 11), _line(2, 4, "Петя", PETYA_1, 22)]
    state = mod.build_state(_line(3, 6, "Петя", PETYA_2, 22), context, None)
    assert state == EXPECTED_STATE


def test_state_carries_the_message_that_was_answered():
    mod = _module()
    asked = _line(3, 6, "Петя", PETYA_2, 22)
    context = [_line(1, 2, "Аня", ANYA, 11), _line(2, 4, "Петя", PETYA_1, 22), asked]
    state = mod.build_state(_line(4, 8, "Аня", FREE, 11), context, asked)
    assert state == EXPECTED_REPLY_STATE


def test_state_without_context_is_just_the_message():
    mod = _module()
    state = mod.build_state(_line(3, 6, "Петя", PETYA_2), [], None)
    assert state == f"Сообщение: [14:06] Петя: {PETYA_2}"


def test_a_long_context_never_pushes_the_message_out():
    """Decisions берёт не больше 4096 символов: первым режется старый
    контекст, а не само сообщение."""
    mod = _module()
    context = [_line(n, n % 60, "Болтун", "бла " * 400) for n in range(1, 21)]
    state = mod.build_state(_line(99, 6, "Петя", PETYA_2), context, None)
    assert len(state) <= post_filter.MAX_POST_CHARS
    assert "Контекст чата:" in state, "контекст выброшен целиком, а не обрезан"
    assert state.endswith(f"Сообщение: [14:06] Петя: {PETYA_2}")


def test_sample_state_for_the_form():
    """«Проверить на примере»: сообщение и контекст по строке, можно пусто."""
    mod = _module()
    state = mod.sample_state(PETYA_2, f"Аня: {ANYA}\n\n  Петя: {PETYA_1}  \n")
    assert state == (
        f"Контекст чата:\nАня: {ANYA}\nПетя: {PETYA_1}\n\nСообщение: {PETYA_2}"
    )
    assert mod.sample_state(PETYA_2, "") == f"Сообщение: {PETYA_2}"


# --------------------------------------------------------------------------
# Решение модели: прошло, не прошло, сбой
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_petya_passes_and_the_free_question_does_not():
    mod = _module()
    config = _template()
    context = [_line(1, 2, "Аня", ANYA, 11), _line(2, 4, "Петя", PETYA_1, 22)]
    petya = _line(3, 6, "Петя", PETYA_2, 22)

    ask = Ask(0.86)
    state = mod.build_state(petya, context, None)
    result = await post_filter.decide(config, state, api_key="k", ask=ask)
    assert ask.calls[0]["state"] == EXPECTED_STATE, "модель видела не тот state"
    assert result.passed is True, result
    assert post_filter.lets_through(result, fail_open=mod.FILTER_FAIL_OPEN)

    ask = Ask(0.31)
    state = mod.build_state(_line(4, 8, "Аня", FREE, 11), [*context, petya], petya)
    result = await post_filter.decide(config, state, api_key="k", ask=ask)
    assert "Ответ на сообщение Петя" in ask.calls[0]["state"]
    assert result.passed is False, result
    assert not post_filter.lets_through(result, fail_open=mod.FILTER_FAIL_OPEN)


@pytest.mark.asyncio
async def test_a_model_failure_means_silence():
    mod = _module()
    assert mod.FILTER_FAIL_OPEN is False, "сбой фильтра у Собеседника — молчим"
    result = await post_filter.decide(
        _template(), f"Сообщение: {PETYA_2}", api_key="k", ask=Ask(None)
    )
    assert result.passed is None
    assert post_filter.lets_through(result, fail_open=mod.FILTER_FAIL_OPEN) is False


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------


async def _openrouter(db, user):
    from app.services.integrations import save_integration_secrets

    await save_integration_secrets(db, user.id, openrouter_api_key="sk-or-test")


@pytest.mark.asyncio
async def test_api_saves_keywords_and_refuses_them_without_words(anon_client, db, user):
    await act_as(anon_client, db, user)
    body = {
        "title": "Собеседник",
        "action_kind": "interlocutor",
        "commenter": {
            "mode": "auto",
            "filter_config": {"mode": "keywords", "words": "n8n, нейросет"},
        },
    }
    created = await anon_client.post("/api/sources", json=body)
    assert created.status_code == 201, created.text
    cfg = created.json()["commenter"]["filter_config"]
    assert cfg["mode"] == "keywords" and cfg["words"] == "n8n, нейросет", cfg

    body["commenter"]["filter_config"] = {"mode": "keywords", "words": ""}
    refused = await anon_client.post("/api/sources", json=body)
    assert refused.status_code == 422, refused.text

    # у Комментатора «Ключевых слов» нет
    body = {
        "title": "Комменты",
        "action_kind": "commenter",
        "commenter": {
            "mode": "auto",
            "filter_config": {"mode": "keywords", "words": "n8n"},
        },
    }
    refused = await anon_client.post("/api/sources", json=body)
    assert refused.status_code == 422, refused.text


@pytest.mark.asyncio
async def test_check_on_a_sample_sees_the_context(app, anon_client, db, user):
    from app.api import sources

    await act_as(anon_client, db, user)
    await _openrouter(db, user)
    ask = Ask(0.86)
    app.dependency_overrides[sources.get_decisions_ask] = lambda: ask
    try:
        resp = await anon_client.post(
            "/api/filter/test",
            json={
                "filter_config": dict(post_filter.INTERLOCUTOR_TEMPLATE),
                "text": PETYA_2,
                "context": f"Аня: {ANYA}",
                "kind": "interlocutor",
            },
        )
    finally:
        app.dependency_overrides.pop(sources.get_decisions_ask, None)
    assert resp.status_code == 200, resp.text
    assert resp.json()["result"]["passed"] is True
    assert ask.calls[0]["state"] == (
        f"Контекст чата:\nАня: {ANYA}\n\nСообщение: {PETYA_2}"
    )

    preview = await anon_client.post(
        "/api/filter/preview",
        json={
            "filter_config": dict(post_filter.INTERLOCUTOR_TEMPLATE),
            "text": PETYA_2,
            "context": "",
            "kind": "interlocutor",
        },
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["request"]["state"] == f"Сообщение: {PETYA_2}"
