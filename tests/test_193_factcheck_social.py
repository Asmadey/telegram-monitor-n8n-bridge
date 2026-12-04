"""15.26: соцсети в поиске проверки фактов — кнопками, по умолчанию выключены.

Решения владельца 2026-12-04:

- под «Проверка фактов в интернете» — кнопки Instagram, Threads, Facebook,
  LinkedIn, X (Twitter), TikTok, VK, YouTube; по умолчанию ВСЕ выключены —
  поиск в соцсетях не идёт. Включённая кнопка — эта соцсеть разрешена;
- в Tavily уходит `exclude_domains` — домены всех НЕ включённых соцсетей;
  соответствие ключ → домены — одна константа, её читают и web, и воркер;
- ссылки, которые автор сам дал в посте, читаются extract как раньше — даже
  из соцсетей: исключение касается только поиска;
- ревизия 0031 (expand): `commenter_settings.factcheck_social`, по умолчанию
  пусто; API принимает только известные ключи (иначе 422);
- кнопки активны только при включённой проверке, доступны с клавиатуры.

Запрос к Tavily проверяется по телу на подменённом транспорте, окно — исполнением
настоящего `sources.js` в node (стенд test_191).
"""

from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path

import httpx
import pytest
from conftest import act_as
from test_180_commenter_ui import _commenter, _create, _listed, _patch
from test_187_factcheck_claims import CLAIMS_POST_2, LLM, Tavily, _claims_answer, _fc
from test_190_factcheck_form import _tavily
from test_191_commenter_save_toggles import _run

ROOT = Path(__file__).resolve().parent.parent
KEY = "tvly" + "-dev-" + "a1b2c3d4e5f6a7b8" * 2

KEYS = ["instagram", "threads", "facebook", "linkedin", "x", "tiktok", "vk", "youtube"]
NAMES = [
    "Instagram",
    "Threads",
    "Facebook",
    "LinkedIn",
    "X (Twitter)",
    "TikTok",
    "VK",
    "YouTube",
]
ALL_DOMAINS = {
    "instagram.com",
    "threads.net",
    "threads.com",
    "facebook.com",
    "fb.com",
    "linkedin.com",
    "x.com",
    "twitter.com",
    "tiktok.com",
    "vk.com",
    "vk.ru",
    "youtube.com",
    "youtu.be",
}


def _tv():
    from app.services import tavily

    return tavily


def _social(fn):
    """Красный — на assert, а не на TypeError (протокол CDD)."""
    assert "social" in inspect.signature(fn).parameters, (
        f"{fn.__name__} не знает social"
    )
    return fn


def _networks() -> dict:
    networks = getattr(_tv(), "SOCIAL_NETWORKS", None)
    assert networks is not None, "в tavily нет SOCIAL_NETWORKS"
    return networks


class Wire:
    def __init__(self, body: dict):
        self.body = body
        self.sent: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(json.loads(request.content))
        return httpx.Response(200, json=self.body)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


SEARCH_OK = {
    "results": [{"title": "t", "url": "https://example.org/a", "content": "c"}],
    "usage": {"credits": 1},
}


# --------------------------------------------------------------------------
# Константа: ключ → домены
# --------------------------------------------------------------------------


def test_one_table_of_networks_and_domains():
    networks = _networks()
    assert list(networks) == KEYS
    assert [n["name"] for n in networks.values()] == NAMES
    assert {d for n in networks.values() for d in n["domains"]} == ALL_DOMAINS
    assert set(networks["x"]["domains"]) == {"x.com", "twitter.com"}
    assert set(networks["threads"]["domains"]) == {"threads.net", "threads.com"}


# --------------------------------------------------------------------------
# Запрос к Tavily
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_by_default_search_excludes_every_network():
    wire = Wire(SEARCH_OK)
    result = await _tv().search("NSA advisory", api_key=KEY, transport=wire.transport)
    assert result.ok
    sent = wire.sent[-1]
    assert set(sent.get("exclude_domains") or []) == ALL_DOMAINS, sent


@pytest.mark.asyncio
async def test_enabled_network_is_taken_out_of_exclude():
    wire = Wire(SEARCH_OK)
    await _social(_tv().search)(
        "q", api_key=KEY, social=["x"], transport=wire.transport
    )
    excluded = set(wire.sent[-1]["exclude_domains"])
    assert excluded == ALL_DOMAINS - {"x.com", "twitter.com"}


@pytest.mark.asyncio
async def test_all_networks_enabled_means_no_exclude():
    wire = Wire(SEARCH_OK)
    await _social(_tv().search)("q", api_key=KEY, social=KEYS, transport=wire.transport)
    assert not wire.sent[-1].get("exclude_domains")


@pytest.mark.asyncio
async def test_unknown_key_does_not_open_anything():
    wire = Wire(SEARCH_OK)
    await _social(_tv().search)(
        "q", api_key=KEY, social=["myspace"], transport=wire.transport
    )
    assert set(wire.sent[-1]["exclude_domains"]) == ALL_DOMAINS


@pytest.mark.asyncio
async def test_post_link_to_x_is_still_extracted():
    """Исключение — только для поиска: ссылку автора на x.com читаем как раньше."""
    tweet = "https://x.com/someone/status/1"
    tv = Tavily()
    llm = LLM(_claims_answer(CLAIMS_POST_2[:1]))
    fc = _fc()
    text = f"Факт из твита {tweet}"
    await _social(fc.gather_evidence)(
        post=text,
        links=fc.post_links(text),
        api_key="tvly-test",
        caller=llm,
        provider="openrouter",
        model="writer/model",
        max_claims=3,
        social=[],
        transport=tv.transport(),
    )
    extracts = tv.paths("/extract")
    assert len(extracts) == 1 and extracts[0]["urls"] == [tweet]
    assert "exclude_domains" not in extracts[0]
    searches = tv.paths("/search")
    assert searches and set(searches[0]["exclude_domains"]) == ALL_DOMAINS


@pytest.mark.asyncio
async def test_evidence_passes_the_chosen_networks_to_search():
    tv = Tavily()
    llm = LLM(_claims_answer(CLAIMS_POST_2[:2]))
    await _social(_fc().gather_evidence)(
        post="Факт.",
        links=[],
        api_key="tvly-test",
        caller=llm,
        provider="openrouter",
        model="writer/model",
        max_claims=3,
        social=["vk", "youtube"],
        transport=tv.transport(),
    )
    for body in tv.paths("/search"):
        assert set(body["exclude_domains"]) == ALL_DOMAINS - {
            "vk.com",
            "vk.ru",
            "youtube.com",
            "youtu.be",
        }


def test_pipeline_gives_the_settings_to_the_evidence():
    """Конвейер передаёт выбор источника в сбор пакета (kwarg `social`)."""
    tree = ast.parse(
        (ROOT / "app" / "services" / "commenter_pipeline.py").read_text("utf-8")
    )
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "gather_evidence"
    ]
    assert calls, "конвейер не зовёт gather_evidence"
    kwargs = {kw.arg: ast.unparse(kw.value) for kw in calls[0].keywords}
    assert "factcheck_social" in kwargs.get("social", ""), kwargs


# --------------------------------------------------------------------------
# Миграция
# --------------------------------------------------------------------------


def test_revision_0031_only_expands():
    versions = sorted((ROOT / "alembic" / "versions").glob("0031_*.py"))
    assert versions, "нет ревизии 0031"
    text = versions[0].read_text("utf-8")
    assert "factcheck_social" in text and "add_column" in text
    assert "drop_column" not in text
    assert "server_default" in text, "старый код вставляет строки без поля"
    tree = ast.parse(text)
    down = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "downgrade"
    )
    assert any(isinstance(n, ast.Raise) for n in ast.walk(down))


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_new_source_has_no_networks_and_defaults_list_them(anon_client, db, user):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    assert card["commenter"]["factcheck_social"] == []
    defaults = (await anon_client.get("/api/commenter/defaults")).json()
    networks = defaults["catalog"]["social_networks"]
    assert [n["id"] for n in networks] == KEYS
    assert [n["name"] for n in networks] == NAMES


@pytest.mark.asyncio
async def test_patch_saves_known_networks_in_canonical_order(anon_client, db, user):
    await act_as(anon_client, db, user)
    await _tavily(db, user)
    card = await _commenter(anon_client, mode="auto", factcheck_enabled=True)
    saved = await _patch(
        anon_client, card["public_id"], factcheck_social=["vk", "x", "vk"]
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["commenter"]["factcheck_social"] == ["x", "vk"]
    listed = await _listed(anon_client, card["public_id"])
    assert listed["commenter"]["factcheck_social"] == ["x", "vk"]
    # другое поле — выбор не трогается
    again = await _patch(anon_client, card["public_id"], daily_limit=5)
    assert again.json()["commenter"]["factcheck_social"] == ["x", "vk"]
    cleared = await _patch(anon_client, card["public_id"], factcheck_social=[])
    assert cleared.json()["commenter"]["factcheck_social"] == []


@pytest.mark.asyncio
async def test_unknown_network_is_422(anon_client, db, user):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    bad = await _patch(anon_client, card["public_id"], factcheck_social=["myspace"])
    assert bad.status_code == 422, bad.text
    created = await _create(
        anon_client,
        action_kind="commenter",
        commenter={"mode": "auto", "factcheck_social": ["x", "orkut"]},
    )
    assert created.status_code == 422, created.text


@pytest.mark.asyncio
async def test_create_takes_networks(anon_client, db, user):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto", factcheck_social=["youtube"])
    assert card["commenter"]["factcheck_social"] == ["youtube"]


# --------------------------------------------------------------------------
# Окно источника: кнопки
# --------------------------------------------------------------------------

SOCIAL_JS = r"""
DEFAULTS.catalog = {
  presets: [],
  social_networks: [
    { id: 'instagram', name: 'Instagram' }, { id: 'x', name: 'X (Twitter)' },
    { id: 'vk', name: 'VK' },
  ],
};
const chips = () => fields.querySelectorAll('[data-social]');
const chip = (id) => fields.querySelector(`[data-social="${id}"]`);
const state = () => chips().map(c => ({
  id: c.dataset.social, pressed: c.getAttribute('aria-pressed'), disabled: c.disabled,
}));
"""


def test_buttons_are_off_and_inactive_without_the_check():
    out = _run(
        SOCIAL_JS
        + """
await openWindow();
const before = state();
await fields.fire('click', chip('x'));
done({ before, after: state(), html: fields.innerHTML });
"""
    )
    assert [c["id"] for c in out["before"]] == ["instagram", "x", "vk"]
    assert all(c["pressed"] == "false" and c["disabled"] for c in out["before"])
    assert out["after"] == out["before"], "неактивная кнопка нажалась"
    assert "<button" in out["html"] and 'type="button"' in out["html"]


def test_pressed_network_reaches_the_server():
    out = _run(
        SOCIAL_JS
        + """
await openWindow();
field('factcheck_enabled').checked = true;
await fields.fire('change', field('factcheck_enabled'));
const enabled = state().every(c => !c.disabled);
await fields.fire('click', chip('x'));
const pressed = chip('x').getAttribute('aria-pressed');
await save();
const sent = patches().filter(p => p.path === '/api/sources/cmt1/commenter');
done({ enabled, pressed, sent });
"""
    )
    assert out["enabled"] is True
    assert out["pressed"] == "true"
    assert len(out["sent"]) == 1
    assert out["sent"][0]["body"]["factcheck_social"] == ["x"]


def test_saved_networks_open_pressed_and_a_click_is_an_unsaved_change():
    out = _run(
        SOCIAL_JS
        + """
saved = { ...saved, factcheck_enabled: true, factcheck_social: ['vk'] };
await m.loadSources();
await settle();
await openWindow();
const opened = state();
await fields.fire('click', chip('vk'));
confirmAnswer = false;
await $('cancelSourceBtn').fire('click');
done({ opened, asked: confirms.length, vk: chip('vk').getAttribute('aria-pressed') });
"""
    )
    vk = next(c for c in out["opened"] if c["id"] == "vk")
    assert vk == {"id": "vk", "pressed": "true", "disabled": False}
    assert out["vk"] == "false"
    assert out["asked"] == 1, "отжатая кнопка выброшена без вопроса"
