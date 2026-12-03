"""Проверка фактов, шаг 2: автор с источниками и ссылки (задача 15.20).

Решения владельца 2026-12-03 (`docs/PLAN.md`, раздел 19, «Проверка фактов»):

- проверка включена и пакет есть — автор получает пост, утверждения и пакет
  и отвечает JSON `{verdicts, comment, summary}` (у способа А — ещё
  `skip/reason`); промпт стиля — РЕДАКТИРУЕМОЕ `factcheck_prompt`,
  платформенная часть — всегда последней;
- тумблер `factcheck_links` выключен — в тексте нет ни адресов, ни меток
  `[N]`; включён — валидная метка становится гиперссылкой «(источник)» на
  адрес источника N из пакета ЭТОГО поста, невалидная вырезается, любой иной
  URL/@/телефон — отказ `forbidden_content`;
- отправка с гиперссылкой — Telethon `parse_mode='html'`, прочий текст через
  `html.escape`, `link_preview=False`; заслон проверяет текст БЕЗ
  разрешённых гиперссылок;
- Tavily 432/429/нет ключа — комментарий без проверки, причина в журнале;
- ответ на ответ — пакет корневой строки без нового поиска;
- хранение — ревизия `0030`, `commenter_settings.factcheck_*`,
  `comment_log.factcheck_json`.

Граница — подставные LLM, Tavily (`httpx.MockTransport`) и клиент Telegram
под настоящим шлюзом и настоящим слоем 15.4.
"""

import json
import re
from pathlib import Path

import pytest
from sqlalchemy import inspect, select
from test_176_commenter_pipeline import (
    Writer,
    _enqueue,
    _harness,
    _one,
    _run,
    _seed,
)
from test_187_factcheck_claims import CLAIMS_POST_2, FILIPPO, NSA, POST_2, Tavily

from app.models import CommenterSettings, CommentLog, Integration

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[1]
MY_STYLE = "МОЙ СТИЛЬ: отвечай как бывалый криптограф."


def _claims(n=2) -> str:
    return json.dumps({"claims": CLAIMS_POST_2[:n]}, ensure_ascii=False)


def _verdict_answer(comment: str, **extra) -> str:
    body = {
        "skip": False,
        "reason": "",
        "verdicts": [
            {
                "claim": CLAIMS_POST_2[0]["claim"],
                "verdict": "partly",
                "sources": [1, 3],
                "note": "речь о части кривых",
            },
            {
                "claim": CLAIMS_POST_2[1]["claim"],
                "verdict": "confirmed",
                "sources": [2, 99],
                "note": "",
            },
        ],
        "comment": comment,
        "summary": "Пост об угрозе эллиптическим кривым",
    }
    body.update(extra)
    return json.dumps(body, ensure_ascii=False)


async def _factcheck_seed(db, user, *, links=False, key=True, **over):
    from app.security.crypto import encrypt

    source, channel, settings = await _seed(
        db,
        user,
        factcheck_enabled=True,
        factcheck_links=links,
        factcheck_max_claims=2,
        **over,
    )
    row = await db.scalar(
        select(Integration).where(Integration.user_id == settings.user_id)
    )
    assert row is not None
    row.tavily_api_key_encrypted = encrypt("tvly-test") if key else None
    await db.commit()
    return source, channel, settings


async def _go(db, db_engine, user, writer, tavily, **seed):
    source, channel, settings = await _factcheck_seed(db, user, **seed)
    await _enqueue(db, user, source, channel, text=POST_2)
    h = _harness(db_engine)
    h.worker.commenter.tavily_transport = tavily.transport()
    await _run(h, db, writer)
    return h, await _one(db, user)


# --------------------------------------------------------------------------
# Хранение
# --------------------------------------------------------------------------


async def test_revision_0030_only_expands_and_claude_md_knows_it():
    found = sorted((ROOT / "alembic" / "versions").glob("0030_*.py"))
    assert found, "нет ревизии 0030 (настройки и журнал проверки фактов)"
    source = found[0].read_text()
    assert 'down_revision = "0029_' in source
    assert "drop_column" not in source, "0030 обязана только расширять"
    for column in (
        "factcheck_enabled",
        "factcheck_links",
        "factcheck_max_claims",
        "factcheck_prompt",
        "factcheck_json",
    ):
        assert column in source, f"0030 не добавляет {column}"
    claude = (ROOT / "CLAUDE.md").read_text()
    head = re.search(r"\((\d+) ревизи\w*, head `(\d{4})`", claude)
    assert head and int(head.group(2)) >= 30, "CLAUDE.md не знает о ревизии 0030"


async def test_settings_have_factcheck_defaults(db, user):
    source, _, settings = await _seed(db, user)
    await db.refresh(settings)
    assert settings.factcheck_enabled is False
    assert settings.factcheck_links is False
    assert settings.factcheck_max_claims == 3
    assert settings.factcheck_prompt == ""
    assert "factcheck_json" in {c.key for c in inspect(CommentLog).columns}
    names = {c.name for c in CommenterSettings.__table__.constraints if c.name}
    assert "ck_commenter_settings_factcheck_max_claims" in names


# --------------------------------------------------------------------------
# Промпт
# --------------------------------------------------------------------------


async def test_user_prompt_goes_before_platform_part_and_package_reaches_author(
    db, db_engine, user
):
    writer = Writer(_claims(), _verdict_answer("Не всё так страшно [1]."))
    _, entry = await _go(
        db, db_engine, user, writer, Tavily(), factcheck_prompt=MY_STYLE
    )
    assert len(writer.calls) == 2, "ждали два вызова: утверждения и автор"
    system = writer.calls[1]["messages"][0]["content"]
    assert system.startswith(MY_STYLE), "промпт пользователя не первым"
    platform = system.index("Правила площадки")
    assert system.index(MY_STYLE) < platform
    assert "[N]" in system[platform:], "правило меток не в платформенной части"
    assert system.rstrip().endswith("}"), "контракт ответа не последним"
    user_part = json.loads(writer.calls[1]["messages"][1]["content"])
    assert user_part["утверждения"][0] == CLAIMS_POST_2[0]["claim"]
    assert user_part["источники"][0]["n"] == 1
    # адресов модель не видит: сослаться она может только номером
    assert "url" not in user_part["источники"][0]
    schema = writer.calls[1]["response_format"]["json_schema"]["schema"]
    assert "verdicts" in schema["properties"], "схема автора без вердиктов"
    assert entry.status == "sent", (entry.status, entry.skip_reason, entry.error)


async def test_default_factcheck_prompt_when_field_is_empty(db, db_engine, user):
    from app.services.commenter_prompts import DEFAULT_FACTCHECK_PROMPT

    writer = Writer(_claims(), _verdict_answer("Спокойно, по фактам."))
    await _go(db, db_engine, user, writer, Tavily())
    system = writer.calls[1]["messages"][0]["content"]
    assert system.startswith(DEFAULT_FACTCHECK_PROMPT.strip())
    low = DEFAULT_FACTCHECK_PROMPT.lower()
    for word in ("ирони", "скепси", "по фактам", "оскорб", "источник", "нет данных"):
        assert word in low, f"в умолчании нет «{word}»"


# --------------------------------------------------------------------------
# Ссылки выключены
# --------------------------------------------------------------------------


async def test_links_off_text_has_no_urls_and_no_labels(db, db_engine, user):
    writer = Writer(
        _claims(), _verdict_answer("Угроза есть [1], но не сиюминутная [2][7].")
    )
    h, entry = await _go(db, db_engine, user, writer, Tavily(), links=False)
    assert entry.status == "sent", (entry.status, entry.skip_reason, entry.error)
    sent = h.client.sent[-1]
    assert "[" not in sent["text"] and "http" not in sent["text"], sent["text"]
    assert sent["text"] == "Угроза есть, но не сиюминутная.", sent["text"]
    assert sent.get("parse_mode") is None
    assert entry.comment_text == sent["text"]

    data = entry.factcheck_json
    assert data and data["reason"] is None
    assert [c["claim"] for c in data["claims"]] == [
        c["claim"] for c in CLAIMS_POST_2[:2]
    ]
    assert data["sources"] and data["sources"][0]["url"] in (FILIPPO, NSA)
    verdicts = {v["claim"]: v for v in data["verdicts"]}
    second = verdicts[CLAIMS_POST_2[1]["claim"]]
    assert second["verdict"] == "confirmed"
    assert second["sources"] == [2], "невалидный номер источника в вердикте"
    assert data["credits"] > 0
    # токены обоих вызовов — в учёт строки
    assert entry.tokens == 200, entry.tokens


# --------------------------------------------------------------------------
# Ссылки включены
# --------------------------------------------------------------------------


async def test_links_on_valid_label_becomes_source_link_invalid_is_cut(
    db, db_engine, user
):
    writer = Writer(
        _claims(),
        _verdict_answer("NSA пишет иначе [2] & <b>не</b> паникуйте [9]."),
    )
    h, entry = await _go(db, db_engine, user, writer, Tavily(), links=True)
    assert entry.status == "sent", (entry.status, entry.skip_reason, entry.error)
    url2 = next(s["url"] for s in entry.factcheck_json["sources"] if s["n"] == 2)
    sent = h.client.sent[-1]
    assert sent["parse_mode"] == "html"
    assert sent["link_preview"] is False
    assert sent["text"] == (
        f'NSA пишет иначе <a href="{url2}">(источник)</a> &amp; '
        "&lt;b&gt;не&lt;/b&gt; паникуйте."
    ), sent["text"]
    hrefs = re.findall(r'href="([^"]+)"', sent["text"])
    assert hrefs == [url2], "ссылка не на адрес из пакета"
    assert "[9]" not in (entry.comment_text or ""), "выдуманная метка осталась"
    assert "[2]" in (entry.comment_text or ""), "журнал хранит текст с меткой"


async def test_links_on_url_written_by_model_is_refused(db, db_engine, user):
    writer = Writer(
        _claims(), _verdict_answer("Подробнее: https://evil.example.com/x [1]")
    )
    h, entry = await _go(db, db_engine, user, writer, Tavily(), links=True)
    assert not h.client.sent, "комментарий с чужим адресом ушёл"
    assert entry.status == "skipped"
    assert "ссылка" in (entry.skip_reason or ""), entry.skip_reason


async def test_placeholder_edit_carries_the_source_link(db, db_engine, user):
    edits: list[dict] = []
    writer = Writer(_claims(), _verdict_answer("Смотрите [1].", skip=None))
    source, channel, _ = await _factcheck_seed(db, user, links=True, way="placeholder")
    await _enqueue(db, user, source, channel, text=POST_2)
    h = _harness(db_engine)
    h.worker.commenter.tavily_transport = Tavily().transport()

    async def edit_message(entity, message=None, text=None, **kwargs):
        edits.append({"text": text, **kwargs})
        return type("M", (), {"id": message, "chat_id": entity})()

    h.client.edit_message = edit_message
    await _run(h, db, writer)
    entry = await _one(db, user)
    assert entry.status == "replaced", (entry.status, entry.error)
    url1 = next(s["url"] for s in entry.factcheck_json["sources"] if s["n"] == 1)
    assert edits and edits[-1]["parse_mode"] == "html"
    assert f'<a href="{url1}">(источник)</a>' in edits[-1]["text"]


# --------------------------------------------------------------------------
# Сбой Tavily — без проверки
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status,reason", [(432, "quota"), (429, "rate_limited")])
async def test_tavily_limit_writes_comment_without_check(
    db, db_engine, user, status, reason
):
    writer = Writer(
        _claims(),
        json.dumps({"skip": False, "reason": "", "comment": "Ок.", "summary": "s"}),
    )
    h, entry = await _go(db, db_engine, user, writer, Tavily(status=status))
    assert entry.status == "sent", (entry.status, entry.error)
    assert h.client.sent[-1]["text"] == "Ок."
    assert entry.factcheck_json["reason"] == reason
    assert "Проверка фактов не выполнена" in (entry.error or ""), entry.error
    system = writer.calls[-1]["messages"][0]["content"]
    assert "[N]" not in system, "без пакета автор получил правила меток"


async def test_no_tavily_key_writes_comment_without_check(db, db_engine, user):
    tavily = Tavily()
    writer = Writer(
        json.dumps({"skip": False, "reason": "", "comment": "Ок.", "summary": "s"})
    )
    h, entry = await _go(db, db_engine, user, writer, tavily, key=False)
    assert entry.status == "sent"
    assert len(writer.calls) == 1, "без ключа Tavily лишний вызов модели"
    assert not tavily.requests
    assert entry.factcheck_json["reason"] == "no_key"
    assert "ключ Tavily не задан" in (entry.error or ""), entry.error


async def test_factcheck_off_changes_nothing(db, db_engine, user):
    tavily = Tavily()
    source, channel, _ = await _seed(db, user)
    await _enqueue(db, user, source, channel, text=POST_2)
    h = _harness(db_engine)
    h.worker.commenter.tavily_transport = tavily.transport()
    writer = Writer()
    await _run(h, db, writer)
    entry = await _one(db, user)
    assert entry.status == "sent"
    assert entry.factcheck_json is None
    assert len(writer.calls) == 1 and not tavily.requests


# --------------------------------------------------------------------------
# Ответ на ответ — пакет корня, без поиска
# --------------------------------------------------------------------------


async def test_reply_uses_root_package_without_tavily(db, db_engine, user):
    from test_179_commenter_replies import _human, _replies, _replies_sent, _setup

    from app.services.factcheck import Evidence, Source

    env = await _setup(
        db, db_engine, user, factcheck_enabled=True, factcheck_links=True
    )
    tavily = Tavily()
    env.worker.commenter.tavily_transport = tavily.transport()
    package = Evidence(
        claims=[],
        sources=[Source(n=1, url=NSA, title="NSA", snippet="not imminent")],
    ).to_json()
    root = await db.get(CommentLog, env.root_id)
    root.factcheck_json = package
    await db.commit()

    await env.fire(_human())
    writer = Writer(
        json.dumps(
            {
                "skip": False,
                "reason": "",
                "comment": "Так сказано тут [1] [4].",
                "summary": "s",
            },
            ensure_ascii=False,
        )
    )
    await env.run(db, writer)
    rows = await _replies(db, user)
    assert rows and rows[0].status == "sent", [(r.status, r.error) for r in rows]
    sent = _replies_sent(env)[-1]
    assert sent["parse_mode"] == "html"
    assert sent["text"] == f'Так сказано тут <a href="{NSA}">(источник)</a>.', sent
    assert not tavily.requests, "ответ на ответ позвал Tavily"
    user_part = json.loads(writer.calls[0]["messages"][1]["content"])
    assert user_part.get("источники"), "пакет корня не дошёл до автора ответа"


# --------------------------------------------------------------------------
# Чистые функции слоя
# --------------------------------------------------------------------------


async def test_render_labels_escapes_and_links_only_known_numbers():
    from app.services.content_guard import forbidden_content, render_labels

    plain, markup = render_labels(
        'a <i>"x"</i> [1] b [2, 5] c [3]',
        {1: "https://a.example/?q=1&r=2", 2: 'https://b.example/"'},
    )
    assert plain == 'a <i>"x"</i> b c', plain
    assert markup == (
        'a &lt;i&gt;"x"&lt;/i&gt; <a href="https://a.example/?q=1&amp;r=2">(источник)</a>'
        ' b <a href="https://b.example/&quot;">(источник)</a> c'
    ), markup
    assert forbidden_content(plain) is None
    # без валидной метки — без HTML вовсе
    assert render_labels("просто [4] текст", {1: "https://a.example"}) == (
        "просто текст",
        None,
    )
