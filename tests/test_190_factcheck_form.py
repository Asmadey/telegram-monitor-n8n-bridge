"""Проверка фактов, шаг 4: форма Комментатора и API (задача 15.22).

Решения владельца 2026-12-03 (`docs/PLAN.md`, раздел 19, «Проверка фактов»):

- тумблер «Проверка фактов в интернете» неактивен без ключа Tavily, с
  подсказкой «Добавьте ключ Tavily на «Интеграции»»;
- «Ссылки на источники в комментарии» — активен только при включённой
  проверке;
- «Сколько утверждений проверять» — 1..5, по умолчанию 3;
- промпт проверки фактов с ✏️, заполненный умолчанием платформы
  (`commenter_prompts.DEFAULT_FACTCHECK_PROMPT`, отдаёт
  `GET /api/commenter/defaults`);
- API: включить проверку без ключа Tavily — 400; ссылки без проверки — 400;
  число утверждений вне 1..5 — отказ; длина промпта — общий потолок.
"""

import pytest
from conftest import act_as
from test_180_commenter_ui import (
    SOURCES_JS,
    _commenter,
    _create,
    _fields,
    _patch,
    _tag,
)

pytestmark = pytest.mark.asyncio

NO_KEY = "Добавьте ключ Tavily на «Интеграции»"


async def _tavily(db, user):
    from app.services.integrations import save_integration_secrets

    await save_integration_secrets(db, user.id, tavily_api_key="tvly-test")


async def _defaults(anon_client, db, user, *, key=False) -> dict:
    await act_as(anon_client, db, user)
    if key:
        await _tavily(db, user)
    return (await anon_client.get("/api/commenter/defaults")).json()


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------


async def test_defaults_give_the_prompt_range_and_availability(anon_client, db, user):
    from app.services.commenter_prompts import DEFAULT_FACTCHECK_PROMPT

    defaults = await _defaults(anon_client, db, user)
    assert defaults["factcheck_prompt"] == DEFAULT_FACTCHECK_PROMPT
    assert defaults["factcheck_enabled"] is False
    assert defaults["factcheck_links"] is False
    assert defaults["factcheck_max_claims"] == 3
    # объект, а не список: список в корне ответа свип изоляции test_30
    # принимает за списочный маршрут
    assert defaults["factcheck_max_claims_range"] == {"min": 1, "max": 5}
    assert defaults["hints"]["factcheck_prompt"]
    assert defaults["availability"]["factcheck"] == {"ok": False, "hint": NO_KEY}
    await _tavily(db, user)
    again = (await anon_client.get("/api/commenter/defaults")).json()
    assert again["availability"]["factcheck"] == {"ok": True, "hint": ""}


async def test_values_are_saved_and_returned(anon_client, db, user):
    await act_as(anon_client, db, user)
    await _tavily(db, user)
    card = await _commenter(
        anon_client,
        mode="auto",
        factcheck_enabled=True,
        factcheck_links=True,
        factcheck_max_claims=5,
        factcheck_prompt="  Пиши сухо.  ",
    )
    c = card["commenter"]
    assert c["factcheck_enabled"] is True and c["factcheck_links"] is True
    assert c["factcheck_max_claims"] == 5
    assert c["factcheck_prompt"] == "Пиши сухо."
    saved = await _patch(anon_client, card["public_id"], factcheck_max_claims=1)
    assert saved.status_code == 200, saved.text
    c = saved.json()["commenter"]
    assert c["factcheck_max_claims"] == 1 and c["factcheck_links"] is True


async def test_default_prompt_is_stored_empty(anon_client, db, user):
    from app.services.commenter_prompts import DEFAULT_FACTCHECK_PROMPT

    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    assert card["commenter"]["factcheck_prompt"] == ""
    saved = await _patch(
        anon_client, card["public_id"], factcheck_prompt=DEFAULT_FACTCHECK_PROMPT
    )
    assert saved.json()["commenter"]["factcheck_prompt"] == ""


async def test_enabling_without_tavily_key_is_refused(anon_client, db, user):
    await act_as(anon_client, db, user)
    created = await _create(
        anon_client,
        action_kind="commenter",
        commenter={"mode": "auto", "factcheck_enabled": True},
    )
    assert created.status_code == 400, created.text
    assert NO_KEY in created.text
    card = await _commenter(anon_client, mode="auto")
    refused = await _patch(anon_client, card["public_id"], factcheck_enabled=True)
    assert refused.status_code == 400 and NO_KEY in refused.text


async def test_saved_check_survives_a_removed_key_and_can_be_turned_off(
    anon_client, db, user
):
    from app.services.integrations import save_integration_secrets

    await act_as(anon_client, db, user)
    await _tavily(db, user)
    card = await _commenter(
        anon_client, mode="auto", factcheck_enabled=True, factcheck_links=True
    )
    await save_integration_secrets(db, user.id, tavily_api_key="")
    # форма шлёт всё разом: сохранённое «включено» правке лимита не мешает
    kept = await _patch(
        anon_client, card["public_id"], factcheck_enabled=True, daily_limit=7
    )
    assert kept.status_code == 200, kept.text
    off = await _patch(anon_client, card["public_id"], factcheck_enabled=False)
    assert off.status_code == 200, off.text
    c = off.json()["commenter"]
    assert c["factcheck_enabled"] is False
    assert c["factcheck_links"] is False, "ссылки остались без проверки"


async def test_links_without_check_are_refused(anon_client, db, user):
    await act_as(anon_client, db, user)
    await _tavily(db, user)
    card = await _commenter(anon_client, mode="auto")
    refused = await _patch(anon_client, card["public_id"], factcheck_links=True)
    assert refused.status_code == 400, refused.text
    assert "проверке фактов" in refused.text
    both = await _patch(
        anon_client, card["public_id"], factcheck_enabled=False, factcheck_links=True
    )
    assert both.status_code == 400


@pytest.mark.parametrize("value", [0, 6, -1])
async def test_claims_out_of_range_are_refused(anon_client, db, user, value):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    refused = await _patch(anon_client, card["public_id"], factcheck_max_claims=value)
    assert refused.status_code == 422, refused.text


async def test_prompt_length_has_the_common_ceiling(anon_client, db, user):
    from app.api.sources import MAX_PROMPT_CHARS

    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    refused = await _patch(
        anon_client, card["public_id"], factcheck_prompt="я" * (MAX_PROMPT_CHARS + 1)
    )
    assert refused.status_code == 400, refused.text
    assert "Промпт проверки фактов" in refused.text


async def test_list_carries_the_fields_and_a_digest_refuses_them(anon_client, db, user):
    await act_as(anon_client, db, user)
    await _tavily(db, user)
    card = await _commenter(anon_client, mode="auto", factcheck_enabled=True)
    listed = (await anon_client.get("/api/sources")).json()["sources"]
    c = next(s for s in listed if s["public_id"] == card["public_id"])["commenter"]
    assert c["factcheck_enabled"] is True and c["factcheck_links"] is False
    assert c["factcheck_max_claims"] == 3 and c["factcheck_prompt"] == ""
    digest = (await _create(anon_client)).json()
    refused = await _patch(anon_client, digest["public_id"], factcheck_enabled=True)
    assert refused.status_code == 400, refused.text


async def test_a_foreign_source_is_not_found(anon_client, db, user_a, user_b):
    await act_as(anon_client, db, user_a)
    card = await _commenter(anon_client, mode="auto")
    await act_as(anon_client, db, user_b)
    await _tavily(db, user_b)
    foreign = await _patch(anon_client, card["public_id"], factcheck_enabled=True)
    assert foreign.status_code == 404, foreign.text


# --------------------------------------------------------------------------
# Разметка формы
# --------------------------------------------------------------------------


async def test_without_key_the_switch_is_disabled_with_the_hint(anon_client, db, user):
    markup = _fields(None, await _defaults(anon_client, db, user))
    for label in (
        "Проверка фактов в интернете",
        "Ссылки на источники в комментарии",
        "Сколько утверждений проверять",
        "Промпт проверки фактов",
    ):
        assert label in markup, f"в форме нет «{label}»"
    assert "disabled" in _tag(markup, 'data-cf="factcheck_enabled"')
    assert NO_KEY in markup
    # ссылки без проверки неактивны
    assert "disabled" in _tag(markup, 'data-cf="factcheck_links"')


async def test_with_key_the_switch_works_and_links_follow_it(anon_client, db, user):
    defaults = await _defaults(anon_client, db, user, key=True)
    markup = _fields(None, defaults)
    assert "disabled" not in _tag(markup, 'data-cf="factcheck_enabled"')
    assert NO_KEY not in markup
    assert "disabled" in _tag(markup, 'data-cf="factcheck_links"')
    on = _fields({"factcheck_enabled": True, "factcheck_links": True}, defaults)
    links = _tag(on, 'data-cf="factcheck_links"')
    assert "disabled" not in links and "checked" in links
    assert "checked" in _tag(on, 'data-cf="factcheck_enabled"')


async def test_saved_on_switch_stays_editable_without_key(anon_client, db, user):
    defaults = await _defaults(anon_client, db, user)
    markup = _fields({"factcheck_enabled": True}, defaults)
    tag = _tag(markup, 'data-cf="factcheck_enabled"')
    assert "checked" in tag and "disabled" not in tag


async def test_claims_field_and_prompt_with_pencil(anon_client, db, user):
    from app.services.commenter_prompts import DEFAULT_FACTCHECK_PROMPT

    defaults = await _defaults(anon_client, db, user)
    markup = _fields(None, defaults)
    claims = _tag(markup, 'data-cf="factcheck_max_claims"')
    assert 'value="3"' in claims and 'min="1"' in claims and 'max="5"' in claims
    prompt = _tag(markup, 'data-cf="factcheck_prompt"')
    assert "readonly" in prompt
    assert 'data-unlock="factcheck_prompt"' in markup
    assert DEFAULT_FACTCHECK_PROMPT.split(".")[0] in markup
    saved = _fields({"factcheck_max_claims": 5, "factcheck_prompt": "Мой"}, defaults)
    assert 'value="5"' in _tag(saved, 'data-cf="factcheck_max_claims"')
    assert ">Мой</textarea>" in saved


async def test_the_form_script_sends_the_fields_and_dims_links():
    for name in (
        "factcheck_enabled",
        "factcheck_links",
        "factcheck_max_claims",
        "factcheck_prompt",
    ):
        assert f"{name}:" in SOURCES_JS, f"форма не шлёт {name}"
    assert '[data-cf="factcheck_enabled"]' in SOURCES_JS
    assert "links.disabled" in SOURCES_JS
