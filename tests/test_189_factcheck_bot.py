"""Проверка фактов, шаг 3: бот и журнал (задача 15.21).

Решения владельца 2026-12-03 (`docs/PLAN.md`, раздел 19, «Проверка фактов»):

- в сообщении на подтверждение — блок «Проверка фактов»: строка на
  утверждение ✅/❌/⚠️/❔ и ссылки на источники; владельцу ссылки — ВСЕГДА,
  как бы ни стоял тумблер ссылок в комментарии; всё извне экранировано;
- сбой — «Проверка фактов не выполнена: причина»;
- то же в журнале источника (`GET /api/sources/{id}/comments` + `render.js`);
- «Отправить» ставит ссылки «(источник)» по пакету строки; «Изменить»
  переписывает с тем же пакетом — без нового поиска.

Граница — подставные LLM, Tavily (`httpx.MockTransport`), Bot API и клиент
Telegram под настоящим шлюзом и слоем 15.4.
"""

import json
import re

import pytest
from conftest import act_as
from test_176_commenter_pipeline import CHAT, POST_ID, Writer, _enqueue, _one
from test_178_commenter_bot import (
    Flow,
    _bot,
    _callback,
    _connect,
    _keyboard,
    _post,
    _public,
    _text,
    _worker,
)
from test_180_commenter_ui import _node
from test_187_factcheck_claims import CLAIMS_POST_2, NSA, POST_2, Tavily
from test_188_factcheck_author import _claims, _factcheck_seed, _verdict_answer

from app.models import CommentLog

pytestmark = pytest.mark.asyncio


async def _approve(
    db, db_engine, monkeypatch, user, *, links=False, tavily=None, author=None, more=()
):
    """Пост прошёл конвейер с проверкой фактов в режиме подтверждения."""
    bot = _bot(monkeypatch)
    _public(monkeypatch)
    source, channel, _ = await _factcheck_seed(db, user, links=links, mode="approve")
    path, secret = await _connect(db, user, bot)
    worker, client = _worker(db_engine)
    tavily = tavily or Tavily()
    worker.commenter.tavily_transport = tavily.transport()
    writer = Writer(
        _claims(), author or _verdict_answer("Угроза не сиюминутная [2] [9]."), *more
    )
    await _enqueue(db, user, source, channel, text=POST_2)
    flow = Flow(worker, client, bot, writer, path, secret)
    await flow.run(db)
    entry = await _one(db, user)
    assert entry.status == "awaiting", (entry.status, entry.error)
    return flow, tavily, entry


def _approval(flow) -> dict:
    sent = [m for m in flow.bot.of("sendMessage") if _keyboard(m)]
    assert sent, "сообщения на подтверждение нет"
    return sent[-1]


# --------------------------------------------------------------------------
# Бот: блок в сообщении на подтверждение
# --------------------------------------------------------------------------


async def test_block_has_verdicts_and_source_links_even_when_comment_links_are_off(
    db, db_engine, monkeypatch, user
):
    flow, _, entry = await _approve(db, db_engine, monkeypatch, user, links=False)
    text = _approval(flow)["text"]
    assert "Проверка фактов" in text
    assert "⚠️" in text and "✅" in text, text
    sources = {s["n"]: s["url"] for s in entry.factcheck_json["sources"]}
    # первому утверждению — источники 1 и 3, второму — 2 (99 вне пакета)
    for n in (1, 2, 3):
        assert f'<a href="{sources[n]}">[{n}]</a>' in text, text
    assert "[99]" not in text
    # комментарий при выключенных ссылках — без меток и адресов
    assert "Угроза не сиюминутная." in text
    assert entry.comment_text == "Угроза не сиюминутная."


async def test_bot_block_is_escaped(db, db_engine, monkeypatch, user):
    from app.services.commenter_bot import factcheck_block

    package = {
        "claims": [{"claim": "<b>x</b> & y", "query": "q"}],
        "sources": [{"n": 1, "url": 'https://a.example/"><script>', "title": "t"}],
        "verdicts": [
            {
                "claim": "<b>x</b> & y",
                "verdict": "refuted",
                "sources": [1],
                "note": "<i>n</i>",
            }
        ],
        "reason": None,
    }
    block = factcheck_block(package)
    assert "❌ &lt;b&gt;x&lt;/b&gt; &amp; y" in block, block
    assert "&lt;i&gt;n&lt;/i&gt;" in block
    assert 'href="https://a.example/&quot;&gt;&lt;script&gt;"' in block, block
    assert "<script>" not in block


async def test_bot_block_icons_for_every_verdict_and_claims_without_verdict():
    from app.services.commenter_bot import factcheck_block

    claims = [{"claim": f"утверждение {i}", "query": "q"} for i in range(5)]
    package = {
        "claims": claims,
        "sources": [
            {"n": 1, "url": "https://a.example/1", "claims": [0]},
            {"n": 2, "url": "https://b.example/2", "claims": [4]},
        ],
        "verdicts": [
            {"claim": "утверждение 0", "verdict": "confirmed", "sources": [1]},
            {"claim": "утверждение 1", "verdict": "refuted", "sources": []},
            {"claim": "утверждение 2", "verdict": "partly", "sources": []},
            {"claim": "утверждение 3", "verdict": "no_data", "sources": []},
        ],
        "reason": None,
    }
    block = factcheck_block(package)
    lines = block.splitlines()
    assert lines[0] == "<b>Проверка фактов</b>"
    assert [line.split(" ")[0] for line in lines[1:]] == ["✅", "❌", "⚠️", "❔", "❔"]
    # утверждение без вердикта — с тем, что по нему нашлось
    assert lines[-1].endswith('<a href="https://b.example/2">[2]</a>'), lines[-1]
    assert factcheck_block({"claims": [], "sources": [], "reason": None}).endswith(
        "проверяемых утверждений в посте нет"
    )
    assert factcheck_block(None) == ""
    assert factcheck_block("мусор") == ""


@pytest.mark.parametrize(
    "status,reason",
    [(432, "исчерпан лимит кредитов"), (429, "слишком много запросов")],
)
async def test_tavily_failure_is_shown_in_the_bot(
    db, db_engine, monkeypatch, user, status, reason
):
    ok = json.dumps({"skip": False, "reason": "", "comment": "Ок.", "summary": "s"})
    flow, _, entry = await _approve(
        db, db_engine, monkeypatch, user, tavily=Tavily(status=status), author=ok
    )
    text = _approval(flow)["text"]
    assert "Проверка фактов не выполнена:" in text, text
    assert reason in text, text
    assert "Проверка фактов не выполнена" in (entry.error or "")


async def test_no_tavily_key_is_shown_in_the_bot(db, db_engine, monkeypatch, user):
    from test_178_commenter_bot import _connect as connect

    bot = _bot(monkeypatch)
    _public(monkeypatch)
    source, channel, _ = await _factcheck_seed(db, user, key=False, mode="approve")
    path, secret = await connect(db, user, bot)
    worker, client = _worker(db_engine)
    tavily = Tavily()
    worker.commenter.tavily_transport = tavily.transport()
    await _enqueue(db, user, source, channel, text=POST_2)
    flow = Flow(worker, client, bot, Writer(), path, secret)
    await flow.run(db)
    text = _approval(flow)["text"]
    assert "Проверка фактов не выполнена:</b> ключ Tavily не задан" in text, text
    assert not tavily.requests


# --------------------------------------------------------------------------
# Бот: кнопки
# --------------------------------------------------------------------------


async def test_send_puts_source_link_from_the_package(
    raw_client, db, db_engine, monkeypatch, user
):
    flow, _, entry = await _approve(db, db_engine, monkeypatch, user, links=True)
    assert entry.comment_text == "Угроза не сиюминутная [2].", entry.comment_text
    url2 = next(s["url"] for s in entry.factcheck_json["sources"] if s["n"] == 2)

    await _post(raw_client, flow, _callback(entry.id, "send"))
    await flow.run(db)

    sent = flow.client.sent[-1]
    assert sent["parse_mode"] == "html" and sent["link_preview"] is False
    assert sent["text"] == f'Угроза не сиюминутная <a href="{url2}">(источник)</a>.'
    done = await _one(db, user)
    assert done.status == "sent", (done.status, done.error)


async def test_edit_rewrites_with_the_same_package_without_search(
    raw_client, db, db_engine, monkeypatch, user
):
    rewritten = json.dumps({"comment": "Короче: не сиюминутная [1] [42]."})
    flow, tavily, entry = await _approve(
        db, db_engine, monkeypatch, user, links=True, more=(rewritten,)
    )
    searched = len(tavily.requests)

    await _post(raw_client, flow, _callback(entry.id, "edit"))
    await flow.run(db)
    await _post(raw_client, flow, _text("короче"))
    await flow.run(db)

    assert len(tavily.requests) == searched, "«Изменить» позвал Tavily"
    call = flow.writer.calls[-1]
    system = call["messages"][0]["content"]
    assert "[N]" in system, "правка без правила меток"
    content = json.loads(call["messages"][1]["content"])
    assert content["источники"] and "url" not in content["источники"][0]
    assert content["утверждения"][0] == CLAIMS_POST_2[0]["claim"]
    done = await _one(db, user)
    assert done.comment_text == "Короче: не сиюминутная [1].", done.comment_text
    again = _approval(flow)["text"]
    assert "Проверка фактов" in again, "после правки блок пропал"


# --------------------------------------------------------------------------
# Журнал источника
# --------------------------------------------------------------------------


async def _log_row(db, user, source, channel, package, post_id) -> CommentLog:
    row = CommentLog(
        user_id=user.id,
        monitor_id=source.id,
        channel_id=channel.id,
        chat_id=CHAT,
        chat_title="Канал",
        post_id=post_id,
        comment_text="Текст",
        mode="auto",
        status="sent",
        factcheck_json=package,
    )
    db.add(row)
    await db.commit()
    return row


async def test_journal_api_returns_the_factcheck_report(anon_client, db, user):
    from app.services.factcheck import Evidence, Source

    source, channel, _ = await _factcheck_seed(db, user)
    package = Evidence(
        claims=[],
        sources=[Source(n=1, url=NSA, title="NSA", snippet="очень длинный фрагмент")],
        verdicts=[
            {"claim": "NSA: не сиюминутная", "verdict": "confirmed", "sources": [1, 7]}
        ],
    ).to_json()
    await _log_row(db, user, source, channel, package, POST_ID)
    await _log_row(db, user, source, channel, {"reason": "quota"}, POST_ID + 1)
    await act_as(anon_client, db, user)

    resp = await anon_client.get(f"/api/sources/{source.public_id}/comments")
    assert resp.status_code == 200, resp.text
    failed, ok = (e["factcheck"] for e in resp.json()["entries"])
    assert failed == {
        "ok": False,
        "reason": "Tavily: исчерпан лимит кредитов плана",
        "items": [],
    }
    assert ok["ok"] is True
    [item] = ok["items"]
    assert item["icon"] == "✅" and item["verdict"] == "confirmed"
    assert item["sources"] == [{"n": 1, "url": NSA, "title": "NSA"}]
    assert "фрагмент" not in json.dumps(ok, ensure_ascii=False)


async def test_journal_row_renders_the_block_with_links():
    entry = {
        "id": 1,
        "kind": "comment",
        "status": "sent",
        "comment_text": "Текст",
        "factcheck": {
            "ok": True,
            "reason": "",
            "items": [
                {
                    "claim": "<b>Угроза</b>",
                    "verdict": "refuted",
                    "icon": "❌",
                    "word": "опровергнуто",
                    "note": "источник пишет иное",
                    "sources": [
                        {"n": 1, "url": NSA, "title": "NSA"},
                        {"n": 2, "url": "javascript:alert(1)", "title": "x"},
                    ],
                }
            ],
        },
    }
    markup = _node(f"process.stdout.write(R.commentLogRowMarkup({json.dumps(entry)}));")
    assert "Проверка фактов" in markup
    assert "❌ &lt;b&gt;Угроза&lt;/b&gt; — источник пишет иное" in markup, markup
    assert re.search(rf'<a href="{re.escape(NSA)}"[^>]*>\[1\]</a>', markup), markup
    assert "javascript:" not in markup
    failed = dict(entry, factcheck={"ok": False, "reason": "ключ Tavily не задан"})
    markup = _node(
        f"process.stdout.write(R.commentLogRowMarkup({json.dumps(failed)}));"
    )
    assert "Проверка фактов не выполнена:" in markup
    assert "ключ Tavily не задан" in markup
    plain = dict(entry, factcheck=None)
    markup = _node(f"process.stdout.write(R.commentLogRowMarkup({json.dumps(plain)}));")
    assert "Проверка фактов" not in markup
