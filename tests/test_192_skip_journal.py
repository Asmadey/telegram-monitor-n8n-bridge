"""Пропуски по фильтрам в журнале (задача 15.27).

Решение владельца: пост, который слушатель Комментатора отсеял фильтром,
виден владельцу. Раньше отсев писал только `logger.info` — владелец не знал,
что пост был и почему под ним нет комментария.

Три причины пишутся: «стоп-слово: <слово>», «пересланный пост», «пост без
текста». Пишутся в журнал источника (`comment_log`, статус `skipped`,
`skip_reason`) и в общий журнал «Логи» (`logs`, сценарий `commenter`).

«Старше 15 минут» НЕ пишется: догон после перезапуска читает последние посты
каждого канала, и журнал засорялся бы старыми постами на каждом рестарте.

Строка ставится через `claim_post` с ключом поста: повтор события не плодит
строк, а пост считается обработанным. Суточный лимит такие строки не тратят.
Канал, где источник выключен, — не «отсеян фильтром»: строки нет.
"""

import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_175_commenter_listener import (
    CHAT,
    ListenerGateway,
    _commenter,
    _event,
    _fire,
    _jobs,
    _listener,
    _msg,
    _pool,
    _setup,
    _worker,
)

from app.models import CommenterSettings, CommentLog, LogEntry, MonitorChannel
from app.services import outbound

pytestmark = pytest.mark.asyncio

STOP_WORDS = "казино\nставки"


async def _rows(db) -> list[CommentLog]:
    return list(
        await db.scalars(
            select(CommentLog)
            .order_by(CommentLog.id)
            .execution_options(populate_existing=True)
        )
    )


async def _events(db) -> list[LogEntry]:
    return list(
        await db.scalars(
            select(LogEntry)
            .where(LogEntry.scenario == "commenter")
            .order_by(LogEntry.id)
            .execution_options(populate_existing=True)
        )
    )


@pytest.mark.parametrize(
    "message, reason",
    [
        pytest.param(
            _msg(31, text="Реклама: Казино без вложений"),
            "стоп-слово: казино",
            id="stop-word",
        ),
        pytest.param(
            _msg(32, fwd=SimpleNamespace(from_id=1)),
            "пересланный пост",
            id="forwarded",
        ),
        pytest.param(_msg(33, text=""), "пост без текста", id="no-text"),
        pytest.param(_msg(34, text="   "), "пост без текста", id="blank-text"),
    ],
)
async def test_a_filtered_post_is_journaled_as_skipped(
    db, db_engine, user, message, reason
):
    env = await _setup(db, db_engine, user, stop_words=STOP_WORDS)
    await _fire(env, user, _event(message))

    assert await _jobs(db) == [], "отсеянный пост попал в очередь"
    rows = await _rows(db)
    assert len(rows) == 1, f"строк журнала источника {len(rows)}, ждали одну"
    row = rows[0]
    channel = await db.scalar(
        select(MonitorChannel).where(MonitorChannel.monitor_id == env.source.id)
    )
    assert row.status == "skipped"
    assert row.skip_reason == reason
    assert row.kind == "comment"
    assert row.user_id == user.id
    assert row.monitor_id == env.source.id
    assert row.channel_id == channel.id
    assert row.chat_id == CHAT
    assert row.post_id == message.id
    assert row.mode == "approve"
    assert row.post_url == f"https://t.me/cryptonews/{message.id}"
    assert row.channel_url == "https://t.me/cryptonews"
    assert row.chat_title
    post_date = row.post_date
    if post_date.tzinfo is None:
        post_date = post_date.replace(tzinfo=datetime.timezone.utc)
    assert post_date == message.date
    assert row.sent_at is None and row.comment_message_id is None

    events = await _events(db)
    assert len(events) == 1, f"событий в «Логах» {len(events)}, ждали одно"
    event = events[0]
    assert event.user_id == user.id
    assert event.event_type.startswith("COMMENTER_")
    assert reason in event.details
    assert f"https://t.me/cryptonews/{message.id}" in event.details


async def test_an_old_post_is_not_journaled(db, db_engine, user):
    """Догон после рестарта засорял бы журнал старыми постами."""
    env = await _setup(db, db_engine, user, stop_words=STOP_WORDS)
    for message in (
        _msg(40, minutes=16),
        _msg(41, minutes=16, fwd=SimpleNamespace(from_id=1)),
        _msg(42, minutes=16, text=""),
        _msg(43, minutes=16, text="казино"),
    ):
        await _fire(env, user, _event(message))
    assert await _rows(db) == []
    assert await _events(db) == []


async def test_a_repeated_event_gives_one_row(db, db_engine, user):
    env = await _setup(db, db_engine, user, stop_words=STOP_WORDS)
    event = _event(_msg(50, text="ставки на спорт"))
    await _fire(env, user, event)
    await _fire(env, user, event)
    assert len(await _rows(db)) == 1
    assert len(await _events(db)) == 1


async def test_skipped_rows_do_not_spend_the_daily_quota(db, db_engine, user):
    env = await _setup(db, db_engine, user, stop_words=STOP_WORDS)
    for post_id in range(60, 63):
        await _fire(env, user, _event(_msg(post_id, text="казино")))
    assert len(await _rows(db)) == 3
    settings = await db.scalar(
        select(CommenterSettings).where(CommenterSettings.monitor_id == env.source.id)
    )
    left = await outbound.daily_quota_left(
        db, user_id=user.id, monitor_id=env.source.id, limit=settings.daily_limit
    )
    assert left == settings.daily_limit


async def test_an_ordinary_post_is_queued_as_before(db, db_engine, user):
    env = await _setup(db, db_engine, user, stop_words=STOP_WORDS)
    await _fire(env, user, _event(_msg(70, text="Биткоин обновил максимум")))
    assert len(await _jobs(db)) == 1
    assert await _rows(db) == [], "обычный пост не пишет строку skipped"
    assert await _events(db) == []


async def test_a_switched_off_source_writes_nothing(db, db_engine, user):
    env = await _setup(db, db_engine, user, stop_words=STOP_WORDS)
    channel = await db.scalar(
        select(MonitorChannel).where(MonitorChannel.monitor_id == env.source.id)
    )
    channel.is_active = False
    channel.check_status = "not_subscribed"
    await db.commit()
    await _fire(env, user, _event(_msg(80, fwd=SimpleNamespace(from_id=1))))
    await _fire(env, user, _event(_msg(81, text="казино")))
    assert await _rows(db) == []
    assert await _events(db) == []


async def test_one_channel_in_two_commenters_gives_a_row_per_source(
    db, db_engine, user
):
    first = await _commenter(db, user, public_id="cm-1")
    second = await _commenter(db, user, public_id="cm-2", account=False)
    pool = _pool()
    worker = _worker(db_engine, pool, ListenerGateway(pool))
    await _listener(worker).reconcile(db)
    client = pool._entries[user.id].client
    await client.handlers[0][0](_event(_msg(90, fwd=SimpleNamespace(from_id=1))))
    rows = await _rows(db)
    assert sorted(r.monitor_id for r in rows) == sorted([first.id, second.id])
    assert all(r.skip_reason == "пересланный пост" for r in rows)
    assert len(await _events(db)) == 2


async def test_a_journal_failure_does_not_break_the_handler(
    db, db_engine, user, monkeypatch
):
    env = await _setup(db, db_engine, user, stop_words=STOP_WORDS)

    async def _broken(*args, **kwargs):
        raise RuntimeError("база недоступна")

    monkeypatch.setattr("app.services.commenter_listener.claim_post", _broken)
    listener = _listener(env.worker)
    # прямой вызов: обработчик-обёртка глотает всё, а здесь нужно, чтобы
    # и сам on_message не падал
    assert await listener.on_message(user.id, CHAT, _msg(95, text="казино")) == 0
    # обычный пост после сбоя ставится как всегда
    assert await listener.on_message(user.id, CHAT, _msg(96)) == 1
