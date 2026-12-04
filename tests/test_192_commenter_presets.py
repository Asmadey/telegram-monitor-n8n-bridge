"""15.25: пресеты стиля комментария и подпись «Сейчас пишет».

Владелец не понял, какой промпт пишет комментарий при включённой проверке
фактов, и попросил готовые стили. Решения владельца 2026-12-04:

- над промптами — список «Стиль комментария» из пяти пресетов; у каждого два
  текста — для `writer_prompt` и для `factcheck_prompt`; тексты живут в
  `commenter_prompts.py` и отдаются `GET /api/commenter/defaults`;
- «Живой читатель» — нынешнее умолчание: работающие источники с пустыми
  промптами показываются им и не меняются;
- выбор пресета ЗАПОЛНЯЕТ оба поля и ничего не сохраняет сам — сохраняет
  кнопка окна; поля совпадают с пресетом — в списке его название, правили —
  «Свой»;
- под промптами — «Сейчас пишет: …», меняется вместе с тумблером проверки.

Поведение окна проверяется исполнением НАСТОЯЩЕГО `sources.js` в node на
подставном DOM — тем же стендом, что и 15.24 (test_191).
"""

from __future__ import annotations

import pytest
from conftest import act_as
from test_191_commenter_save_toggles import _run

PRESET_IDS = ["live", "skeptic", "expert", "question", "support"]
PRESET_NAMES = [
    "Живой читатель",
    "Скептик-фактчекер",
    "Уточняющий эксперт",
    "Вопрос автору",
    "Поддержка с аргументом",
]


def _presets() -> list[dict]:
    from app.services import commenter_prompts

    presets = getattr(commenter_prompts, "STYLE_PRESETS", None)
    assert presets is not None, "в commenter_prompts нет STYLE_PRESETS"
    return [dict(p) for p in presets]


# --------------------------------------------------------------------------
# Тексты пресетов — одна точка правды
# --------------------------------------------------------------------------


def test_five_presets_with_two_texts_each():
    presets = _presets()
    assert [p["id"] for p in presets] == PRESET_IDS
    assert [p["name"] for p in presets] == PRESET_NAMES
    for p in presets:
        assert p["hint"].strip(), p["id"]
        assert p["writer_prompt"].strip() and p["factcheck_prompt"].strip(), p["id"]
        for text in (p["writer_prompt"], p["factcheck_prompt"]):
            assert "на языке поста" in text, (p["id"], text)
            assert "пересказ" in text, (p["id"], text)
    texts = [p[k] for p in presets for k in ("writer_prompt", "factcheck_prompt")]
    assert len(set(texts)) == len(texts), "у двух пресетов одинаковый текст"


def test_live_reader_is_the_current_default():
    """Работающие источники не меняются: умолчание и есть «Живой читатель»."""
    from app.services.commenter_prompts import (
        DEFAULT_FACTCHECK_PROMPT,
        DEFAULT_WRITER_PROMPT,
    )

    live = _presets()[0]
    assert live["writer_prompt"] == DEFAULT_WRITER_PROMPT
    assert live["factcheck_prompt"] == DEFAULT_FACTCHECK_PROMPT


def test_new_presets_forbid_insults():
    for p in _presets()[1:]:
        for text in (p["writer_prompt"], p["factcheck_prompt"]):
            assert "оскорблений" in text and "на личности" in text, (p["id"], text)


def test_skeptic_names_the_source_when_refuting():
    skeptic = _presets()[1]["factcheck_prompt"].lower()
    assert "ирони" in skeptic and "скепсис" in skeptic
    assert "назови источник" in skeptic


@pytest.mark.asyncio
async def test_defaults_endpoint_gives_the_presets(anon_client, db, user):
    await act_as(anon_client, db, user)
    defaults = (await anon_client.get("/api/commenter/defaults")).json()
    # Объект, а не список в корне: свип изоляции test_30 принял бы список в
    # корне за списочный маршрут с чужими данными.
    catalog = defaults.get("catalog")
    assert isinstance(catalog, dict), defaults.keys()
    presets = catalog.get("presets")
    assert [p["id"] for p in presets] == PRESET_IDS
    assert presets == [
        {k: p[k] for k in ("id", "name", "hint", "writer_prompt", "factcheck_prompt")}
        for p in _presets()
    ]
    assert presets[0]["writer_prompt"] == defaults["writer_prompt"]
    assert presets[0]["factcheck_prompt"] == defaults["factcheck_prompt"]


# --------------------------------------------------------------------------
# Окно источника: выбор, «Свой», «Сейчас пишет»
# --------------------------------------------------------------------------

# Пресеты стенда: первый совпадает с умолчаниями стенда («Шаблон»), как на
# сервере «Живой читатель» совпадает с умолчанием платформы.
PRESETS_JS = r"""
DEFAULTS.catalog = {
  presets: [
    { id: 'live', name: 'Живой читатель', hint: 'Как подписчик', writer_prompt: 'Шаблон', factcheck_prompt: 'Шаблон проверки' },
    { id: 'skeptic', name: 'Скептик-фактчекер', hint: 'Ирония', writer_prompt: 'Скепсис автора', factcheck_prompt: 'Скепсис проверки' },
  ],
  social_networks: [],
};
const preset = () => fields.querySelector('[data-style-preset]');
const writesNow = () => fields.querySelector('[data-writes-now]');
async function choose(id) {
  preset().value = id;
  await fields.fire('change', preset());
}
"""


def test_saved_default_prompts_show_the_live_preset():
    out = _run(
        PRESETS_JS
        + """
await openWindow();
done({ value: preset() && preset().value, html: fields.innerHTML });
"""
    )
    assert out["value"] == "live", out
    assert "Стиль комментария" in out["html"]
    assert "Скептик-фактчекер" in out["html"]
    assert "Свой" in out["html"]


def test_choosing_a_preset_fills_both_fields_and_saves_nothing():
    out = _run(
        PRESETS_JS
        + """
await openWindow();
await choose('skeptic');
await settle();
const before = patches().length;
const filled = {
  writer: field('writer_prompt').value,
  factcheck: field('factcheck_prompt').value,
  value: preset().value,
};
await save();
const sent = patches().filter(p => p.path === '/api/sources/cmt1/commenter');
done({ before, filled, sent });
"""
    )
    assert out["before"] == 0, "выбор пресета сам что-то сохранил"
    assert out["filled"] == {
        "writer": "Скепсис автора",
        "factcheck": "Скепсис проверки",
        "value": "skeptic",
    }
    assert len(out["sent"]) == 1
    body = out["sent"][0]["body"]
    assert body["writer_prompt"] == "Скепсис автора"
    assert body["factcheck_prompt"] == "Скепсис проверки"


def test_a_chosen_preset_is_an_unsaved_change():
    out = _run(
        PRESETS_JS
        + """
await openWindow();
await choose('skeptic');
confirmAnswer = false;
await $('cancelSourceBtn').fire('click');
done({ asked: confirms.length, open: modalOpen() });
"""
    )
    assert out == {"asked": 1, "open": True}


def test_edited_text_turns_the_list_to_custom():
    out = _run(
        PRESETS_JS
        + """
await openWindow();
await choose('skeptic');
field('writer_prompt').value = 'Скепсис автора, но короче';
await fields.fire('input', field('writer_prompt'));
const edited = preset().value;
field('writer_prompt').value = 'Скепсис автора';
await fields.fire('input', field('writer_prompt'));
done({ edited, back: preset().value });
"""
    )
    assert out == {"edited": "custom", "back": "skeptic"}


def test_saved_own_text_opens_as_custom():
    out = _run(
        PRESETS_JS
        + """
saved = { ...saved, writer_prompt: 'Пиши сухо' };
await m.loadSources();
await settle();
await openWindow();
done({ value: preset().value });
"""
    )
    assert out == {"value": "custom"}


def test_writes_now_follows_the_factcheck_switch():
    out = _run(
        PRESETS_JS
        + """
await openWindow();
const off = writesNow().textContent;
field('factcheck_enabled').checked = true;
await fields.fire('change', field('factcheck_enabled'));
const on = writesNow().textContent;
field('factcheck_enabled').checked = false;
await fields.fire('change', field('factcheck_enabled'));
done({ off, on, again: writesNow().textContent, html: fields.innerHTML });
"""
    )
    assert out["off"] == "Сейчас пишет: промпт автора", out
    assert out["on"] == (
        "Сейчас пишет: промпт проверки фактов, если Tavily нашёл источники; "
        "иначе — промпт автора"
    ), out
    assert out["again"] == out["off"]
    # подпись видна и без скрипта — в разметке
    assert "Сейчас пишет: промпт автора" in out["html"]
