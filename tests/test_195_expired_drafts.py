"""15.29: устаревшие черновики.

Факт с прода (2026-12-05): четыре строки висели `awaiting` со 2–3.12, хотя
кнопки бота живут 24 часа. Решения владельца (`docs/PLAN.md`, раздел 19,
«Разбор ошибок модели»):

- статус `expired` («Устарел»);
- тик воркера переводит `awaiting` старше 24 часов от `created_at` в
  `expired` и снимает кнопки бота (`editMessageReplyMarkup`, best-effort —
  сбой Bot API тик не роняет); зависшие строки переводятся первым проходом;
- нажатие кнопки на `expired` — «Пост устарел», ничего не отправляется;
- «Устарел» — в журнале источника, в фильтре статусов и во вкладке «Логи».
"""

from __future__ import annotations

import datetime
import inspect
import json
import re
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from test_176_commenter_pipeline import _now, _one, _uid
from test_178_commenter_bot import _awaiting, _callback, _post
from test_180_commenter_ui import _node

from app import models
from app.models import CommentLog, LogEntry

ROOT = Path(__file__).resolve().parents[1]


async def _age(db, user, hours: float) -> None:
    row = await _one(db, user)
    row.created_at = _now() - datetime.timedelta(hours=hours)
    await db.commit()


def _expiry(worker):
    run = getattr(worker, "run_expiry", None)
    assert run is not None, "у воркера нет прохода по устаревшим черновикам"
    return run


async def _events(db, user) -> list[str]:
    db.expire_all()
    return [
        e.event_type
        for e in await db.scalars(
            select(LogEntry).where(LogEntry.user_id == _uid(user)).order_by(LogEntry.id)
        )
    ]


# --------------------------------------------------------------------------
# Статус и тик
# --------------------------------------------------------------------------


def test_expired_is_a_status():
    assert "expired" in models.COMMENT_STATUSES


def test_the_tick_runs_the_expiry():
    from app.worker import Worker

    assert "run_expiry" in inspect.getsource(Worker._default_tick), (
        "тик воркера не переводит устаревшие черновики"
    )


@pytest.mark.asyncio
async def test_stale_awaiting_becomes_expired_and_loses_its_buttons(
    db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)
    await _age(db, user, 25)

    done = await _expiry(flow.worker)(db)

    assert done == 1
    row = await _one(db, user)
    assert row.status == "expired", row.status
    assert row.bot_state is None
    stripped = [
        c
        for c in flow.bot.of("editMessageReplyMarkup")
        if c["message_id"] == entry.bot_message_id
    ]
    assert stripped, "кнопки устаревшего черновика остались в боте"
    assert not flow.client.sent, "устаревший черновик отправлен"
    assert "COMMENTER_EXPIRED" in await _events(db, user)

    again = await _expiry(flow.worker)(db)
    assert again == 0, "устаревшую строку перевели второй раз"


@pytest.mark.asyncio
async def test_fresh_awaiting_is_not_touched(db, db_engine, user, monkeypatch):
    flow, _ = await _awaiting(db, db_engine, monkeypatch, user)
    await _age(db, user, 23)

    assert await _expiry(flow.worker)(db) == 0

    row = await _one(db, user)
    assert row.status == "awaiting"
    assert not flow.bot.of("editMessageReplyMarkup")


@pytest.mark.asyncio
async def test_bot_api_failure_does_not_stop_the_expiry(
    db, db_engine, user, monkeypatch
):
    flow, _ = await _awaiting(db, db_engine, monkeypatch, user)
    await _age(db, user, 30)
    from app.services import bot_api

    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Bot API лежит")

    monkeypatch.setattr(bot_api, "transport", httpx.MockTransport(broken))

    done = await _expiry(flow.worker)(db)

    assert done == 1
    assert (await _one(db, user)).status == "expired"


@pytest.mark.asyncio
async def test_a_button_on_an_expired_draft_says_stale_and_sends_nothing(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)
    await _age(db, user, 25)
    await _expiry(flow.worker)(db)

    resp = await _post(raw_client, flow, _callback(entry.id, "send"))
    await flow.run(db)

    assert resp.status_code == 200, resp.text
    assert "Пост устарел" in (resp.json() or {}).get("text", ""), resp.json()
    assert not flow.client.sent
    assert (await _one(db, user)).status == "expired"


@pytest.mark.asyncio
async def test_a_button_before_the_tick_also_expires(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)
    await _age(db, user, 25)

    await _post(raw_client, flow, _callback(entry.id, "send"))
    await flow.run(db)

    row = await _one(db, user)
    assert row.status == "expired", "нажатие на просроченный черновик — тот же исход"
    assert not flow.client.sent


# --------------------------------------------------------------------------
# Названия
# --------------------------------------------------------------------------


def test_journal_row_says_expired():
    entry = {"id": 1, "status": "expired", "kind": "comment", "mode": "approve"}
    markup = _node(f"process.stdout.write(R.commentLogRowMarkup({json.dumps(entry)}));")
    assert "устарел" in markup.lower(), markup


def test_status_filter_and_logs_tab_name_expired():
    index = (ROOT / "static" / "index.html").read_text("utf-8")
    journal = index[index.index('id="commenterJournal"') :]
    journal = journal[: journal.index('id="commenterJournalList"')]
    assert re.search(r'<option value="expired">Устарел</option>', journal), (
        "в фильтре журнала нет «Устарел»"
    )
    logs = (ROOT / "static" / "js" / "logs.js").read_text("utf-8")
    labels = dict(re.findall(r"\b(COMMENTER_[A-Z_]+):\s*'([^']+)'", logs))
    assert "устарел" in labels.get("COMMENTER_EXPIRED", "").lower(), labels


@pytest.mark.asyncio
async def test_journal_api_filters_expired(anon_client, db, user):
    from conftest import act_as
    from test_180_commenter_ui import _commenter

    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    source = (
        await db.scalars(
            select(models.Monitor).where(models.Monitor.public_id == card["public_id"])
        )
    ).one()
    db.add(
        CommentLog(
            user_id=_uid(user),
            monitor_id=source.id,
            chat_id=-1001,
            post_id=1,
            status="expired",
        )
    )
    await db.commit()

    resp = await anon_client.get(
        f"/api/sources/{card['public_id']}/comments?status=expired"
    )

    assert resp.status_code == 200, resp.text
    assert [e["status"] for e in resp.json()["entries"]] == ["expired"]
