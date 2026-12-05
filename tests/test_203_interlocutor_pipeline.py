"""«Собеседник» — конвейер и бот (задача 15.37).

Решения владельца (`docs/PLAN.md`, раздел 19, «Собеседник»):

- фильтр — d1.2-ultra видит контекст чата, сообщение, на которое ответили, и
  само сообщение; не подходит — молчим; сбой модели — тоже молчим (fail-closed)
  с пометкой;
- лимиты — пауза чата, пауза человека, суточный; до автора и ещё раз перед
  отправкой;
- автор с контекстом, промпт Собеседника («Помогающий эксперт»);
- режим: бот на подтверждение (цитата человека, 1–2 строки контекста,
  «Открыть сообщение», черновик, кнопки) или авто; ответ уходит reply на
  сообщение человека;
- текст человека и контекст хранятся, только если ответили или ответ ждёт
  подтверждения; у отсеянного — автор, время, причина.

Пример плана (Аня и Петя про n8n). Граница с Telegram — двойник клиента
под настоящим шлюзом и слоем 15.4; модель и Decisions — двойники; очередь,
журналы и бот — настоящие.
"""

import datetime
import json
import re
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_176_commenter_pipeline import FakeClient, Gateway, Recorder, Writer, _answer
from test_178_commenter_bot import _bot, _connect, _keyboard, _public
from test_201_interlocutor_filter import Ask

from app.models import (
    CommenterSettings,
    CommentLog,
    Integration,
    Job,
    LogEntry,
    Monitor,
    MonitorChannel,
    TelegramAccount,
)
from app.services import post_filter

pytestmark = pytest.mark.asyncio

KIND = "interlocutor_message"
BARE = 5550001
GROUP = -1000005550001
ANYA, PETYA = 11, 22
ANYA_TEXT = "Кто-нибудь связывал Telegram с CRM без программиста?"
PETYA_1 = "Я пробовал Zapier, дорого выходит"
PETYA_2 = "Подскажите, как в n8n настроить агента с памятью, чтобы он помнил диалог?"
FREE = "А он вообще бесплатный?"
WRITTEN = "В n8n у AI Agent есть узел Memory — подключите Window Buffer Memory."


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _line(n, minutes_ago, sender, name, text, reply_to=None):
    return {
        "id": n,
        "date": (_now() - datetime.timedelta(minutes=minutes_ago)).isoformat(),
        "sender_id": sender,
        "name": name,
        "text": text,
        "reply_to": reply_to,
    }


CONTEXT = [_line(101, 4, ANYA, "Аня", ANYA_TEXT), _line(102, 2, PETYA, "Петя", PETYA_1)]
PETYA_MSG = _line(103, 1, PETYA, "Петя", PETYA_2)


async def _seed(db, user, *, mode="auto", config=None, words="", **over):
    from app.security.crypto import encrypt

    source = Monitor(user_id=user.id, title="Собеседник", action_kind="interlocutor")
    db.add(source)
    await db.commit()
    channel = MonitorChannel(
        monitor_id=source.id,
        user_id=user.id,
        chat_target="@aichat",
        chat_title="ИИ-чат",
        chat_username="aichat",
        chat_id=BARE,
        is_active=True,
    )
    filter_config = config or {**post_filter.INTERLOCUTOR_TEMPLATE, "words": words}
    settings = CommenterSettings(
        user_id=user.id,
        monitor_id=source.id,
        mode=mode,
        filter_config=filter_config,
        delay_min_seconds=0,
        delay_max_seconds=0,
        **over,
    )
    db.add_all(
        [
            channel,
            settings,
            Integration(
                user_id=user.id,
                openrouter_enabled=True,
                openrouter_api_key_encrypted=encrypt("or-test-key"),
                openrouter_model="cabinet/model",
            ),
            TelegramAccount(
                user_id=user.id,
                phone="+70000000000",
                session_string_encrypted="x",
                tg_user_id=777,
            ),
        ]
    )
    await db.commit()
    return SimpleNamespace(
        id=source.id, public_id=source.public_id, channel_id=channel.id
    )


async def _enqueue(db, user, source, message=None, context=None, replied=None):
    from app.services.jobs import enqueue_job

    await enqueue_job(
        db,
        user_id=user.id,
        kind=KIND,
        payload={
            "monitor_public_id": source.public_id,
            "channel_id": source.channel_id,
            "chat_id": BARE,
            "group_chat_id": GROUP,
            "message": message or PETYA_MSG,
            "context": CONTEXT if context is None else context,
            "replied": replied,
        },
    )


def _worker(db_engine, p=0.86):
    from app.worker import Worker

    client = FakeClient()
    worker = Worker(
        pool=None,
        sessionmaker=async_sessionmaker(db_engine, expire_on_commit=False),
        telegram=Gateway(client),
    )
    ask = Ask(p)
    worker.interlocutor.decisions = ask
    worker.interlocutor.alert = Recorder()
    return worker, client, ask


async def _rows(db, user_id) -> list[CommentLog]:
    db.expire_all()
    return list(
        await db.scalars(
            select(CommentLog)
            .where(CommentLog.user_id == user_id, CommentLog.kind == "chat")
            .order_by(CommentLog.id)
        )
    )


async def _events(db, user_id) -> list[LogEntry]:
    return list(
        await db.scalars(
            select(LogEntry)
            .where(LogEntry.user_id == user_id, LogEntry.scenario == "interlocutor")
            .order_by(LogEntry.id)
        )
    )


async def _sent_before(db, user, source, *, sender, minutes_ago, chat_id=BARE, n=1):
    """Наш прошлый ответ Собеседника: в этой группе или этому человеку.
    `user` — объект или уже снятый id (после expire_all поле ORM — ленивая
    загрузка, MissingGreenlet)."""
    when = _now() - datetime.timedelta(minutes=minutes_ago)
    db.add(
        CommentLog(
            user_id=user if isinstance(user, int) else user.id,
            monitor_id=source.id,
            chat_id=chat_id,
            post_id=n,
            kind="chat",
            status="sent",
            sent_at=when,
            reply_to_sender_id=sender,
        )
    )
    await db.commit()


# --------------------------------------------------------------------------
# 1. Пример плана: Петя проходит, «А он вообще бесплатный?» — нет
# --------------------------------------------------------------------------


async def test_petya_passes_and_the_answer_replies_to_his_message(db, db_engine, user):
    uid = user.id
    source = await _seed(db, user)
    await _enqueue(db, user, source)
    worker, client, ask = _worker(db_engine, 0.86)
    writer = Writer(_answer(comment=WRITTEN))

    await worker.run_jobs(db, llm_caller=writer)

    assert ask.calls[0]["state"] == (
        "Контекст чата:\n"
        f"{_fmt(CONTEXT[0])}\n{_fmt(CONTEXT[1])}\n\n"
        f"Сообщение: {_fmt(PETYA_MSG)}"
    ), "модель видела не тот state"
    assert len(client.sent) == 1, client.sent
    sent = client.sent[0]
    assert sent["entity"] == GROUP and sent["reply_to"] == 103, sent
    assert sent["text"] == WRITTEN

    user_payload = json.loads(writer.calls[0]["messages"][1]["content"])
    assert user_payload["сообщение участника"].endswith(PETYA_2)
    assert len(user_payload["контекст чата"]) == 2
    system = writer.calls[0]["messages"][0]["content"]
    assert "участник Telegram-группы" in system, "не промпт Собеседника"

    (row,) = await _rows(db, uid)
    assert row.status == "sent", (row.status, row.error, row.skip_reason)
    assert row.reply_to_text == PETYA_2 and row.reply_to_sender_name == "Петя"
    assert row.reply_to_sender_id == PETYA and row.reply_to_message_id == 103
    assert ANYA_TEXT in (row.chat_context or "")
    assert row.sent_text == WRITTEN and row.final_source == "model"
    assert row.comment_url.startswith("https://t.me/aichat/"), row.comment_url
    assert row.post_url == "https://t.me/aichat/103"
    assert row.precheck_probability == pytest.approx(0.86)
    events = [e.event_type for e in await _events(db, uid)]
    assert "INTERLOCUTOR_SENT" in events, events


def _fmt(line: dict) -> str:
    when = datetime.datetime.fromisoformat(line["date"])
    return f"[{when:%H:%M}] {line['name']}: {line['text']}"


async def test_the_free_question_is_silent_and_keeps_no_text(db, db_engine, user):
    uid = user.id
    source = await _seed(db, user)
    free = _line(104, 1, ANYA, "Аня", FREE, reply_to=103)
    await _enqueue(
        db, user, source, message=free, context=[*CONTEXT, PETYA_MSG], replied=PETYA_MSG
    )
    worker, client, ask = _worker(db_engine, 0.31)
    writer = Writer()

    await worker.run_jobs(db, llm_caller=writer)

    assert "Ответ на сообщение Петя" in ask.calls[0]["state"]
    assert not client.sent and not writer.calls, "отвечено на неподходящее"
    (row,) = await _rows(db, uid)
    assert row.status == "skipped" and "не подходит" in row.skip_reason
    assert row.precheck_probability == pytest.approx(0.31)
    assert row.reply_to_text is None and row.chat_context is None, "текст сохранён"
    assert row.reply_to_sender_name == "Аня" and row.post_date is not None
    events = [e.event_type for e in await _events(db, uid)]
    assert events == ["INTERLOCUTOR_SKIPPED_MODEL"], events
    log = (await _events(db, uid))[0].details
    assert FREE not in log, "текст человека в «Логах»"


async def test_a_model_failure_means_silence_with_a_mark(db, db_engine, user):
    uid = user.id
    source = await _seed(db, user)
    await _enqueue(db, user, source)
    worker, client, _ = _worker(db_engine, None)
    writer = Writer()

    await worker.run_jobs(db, llm_caller=writer)

    assert not client.sent and not writer.calls
    (row,) = await _rows(db, uid)
    assert row.status == "skipped" and "фильтр не ответил" in row.skip_reason
    assert row.reply_to_text is None
    assert [e.event_type for e in await _events(db, uid)] == [
        "INTERLOCUTOR_FILTER_FAILED"
    ]


async def test_keywords_mode_answers_without_the_model(db, db_engine, user):
    uid = user.id
    source = await _seed(db, user, config={"mode": "keywords", "words": "n8n"})
    await _enqueue(db, user, source)
    worker, client, ask = _worker(db_engine, 0.1)
    await worker.run_jobs(db, llm_caller=Writer(_answer(comment=WRITTEN)))
    assert not ask.calls, "в «Ключевых словах» модель не зовётся"
    assert len(client.sent) == 1
    (row,) = await _rows(db, uid)
    assert row.status == "sent"


# --------------------------------------------------------------------------
# 2. Лимиты — до автора
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("what", "needle"),
    [("chat", "в этой группе"), ("person", "этому человеку"), ("daily", "суточный")],
)
async def test_limits_cut_before_the_author(db, db_engine, user, what, needle):
    uid = user.id
    source = await _seed(db, user, daily_limit=1 if what == "daily" else 20)
    if what == "chat":
        await _sent_before(db, user, source, sender=ANYA, minutes_ago=5)
    elif what == "person":
        # другая группа, три часа назад — пауза человека сутки
        await _sent_before(
            db, user, source, sender=PETYA, minutes_ago=180, chat_id=4242
        )
    else:
        await _sent_before(
            db, user, source, sender=ANYA, minutes_ago=60 * 20, chat_id=4242
        )
    await _enqueue(db, user, source)
    worker, client, _ = _worker(db_engine, 0.9)
    writer = Writer()

    await worker.run_jobs(db, llm_caller=writer)

    assert not writer.calls, f"{what}: автор вызван несмотря на лимит"
    assert not client.sent
    row = (await _rows(db, uid))[-1]
    assert row.status == "skipped" and needle in row.skip_reason, row.skip_reason
    assert row.reply_to_text is None
    assert "INTERLOCUTOR_SKIPPED_LIMIT" in [
        e.event_type for e in await _events(db, uid)
    ]


async def test_an_old_answer_does_not_hold_the_chat(db, db_engine, user):
    source = await _seed(db, user)
    await _sent_before(db, user, source, sender=ANYA, minutes_ago=30)
    await _enqueue(db, user, source)
    worker, client, _ = _worker(db_engine, 0.9)
    await worker.run_jobs(db, llm_caller=Writer())
    assert len(client.sent) == 1, "пауза чата 10 мин держит и через полчаса"


# --------------------------------------------------------------------------
# 3. Дубль, отказ автора, очередь без текста
# --------------------------------------------------------------------------


async def test_a_duplicate_job_gives_one_answer(db, db_engine, user):
    uid = user.id
    source = await _seed(db, user)
    await _enqueue(db, user, source)
    await _enqueue(db, user, source)
    worker, client, _ = _worker(db_engine, 0.9)
    await worker.run_jobs(db, llm_caller=Writer())
    assert len(client.sent) == 1, client.sent
    assert len(await _rows(db, uid)) == 1


async def test_author_skip_forgets_the_text(db, db_engine, user):
    uid = user.id
    source = await _seed(db, user)
    await _enqueue(db, user, source)
    worker, client, _ = _worker(db_engine, 0.9)
    await worker.run_jobs(
        db, llm_caller=Writer(_answer(skip=True, reason="уже ответили", comment=""))
    )
    assert not client.sent
    (row,) = await _rows(db, uid)
    assert row.status == "skipped" and "автором" in row.skip_reason
    assert row.reply_to_text is None and row.chat_context is None


async def test_the_queue_keeps_no_text_after_the_step(db, db_engine, user):
    uid = user.id
    source = await _seed(db, user)
    await _enqueue(db, user, source)
    worker, _, _ = _worker(db_engine, 0.31)
    await worker.run_jobs(db, llm_caller=Writer())
    db.expire_all()
    (job,) = list(await db.scalars(select(Job).where(Job.user_id == uid)))
    assert job.status == "done", (job.status, job.error)
    assert PETYA_2 not in job.payload_json and ANYA_TEXT not in job.payload_json
    assert json.loads(job.payload_json)["message"]["id"] == 103


# --------------------------------------------------------------------------
# 4. Бот: подтверждение, отправка, повторная проверка лимитов, отклонение
# --------------------------------------------------------------------------


async def _awaiting(db, db_engine, user, monkeypatch, answers=()):
    bot = _bot(monkeypatch)
    _public(monkeypatch)
    source = await _seed(db, user, mode="approve")
    await _connect(db, user, bot)
    await _enqueue(db, user, source)
    worker, client, _ = _worker(db_engine, 0.9)
    writer = Writer(_answer(comment=WRITTEN), *answers)
    await worker.run_jobs(db, llm_caller=writer)
    (row,) = await _rows(db, user.id)
    assert row.status == "awaiting", (row.status, row.error, row.skip_reason)
    return SimpleNamespace(
        bot=bot,
        worker=worker,
        client=client,
        writer=writer,
        source=source,
        entry_id=row.id,
    )


async def _press(flow, db, user_id, action, **extra):
    return await flow.worker.commenter_bot.handle(
        db,
        user_id,
        {"entry_id": flow.entry_id, "action": action, **extra},
        telegram=flow.worker.telegram,
        resolve=flow.worker._resolve_channel,
        llm_caller=flow.writer,
    )


async def test_the_bot_shows_group_quote_context_and_link(
    db, db_engine, user, monkeypatch
):
    flow = await _awaiting(db, db_engine, user, monkeypatch)
    assert not flow.client.sent, "в режиме подтверждения ушло без спроса"
    (message,) = flow.bot.of("sendMessage")
    text = message["text"]
    assert "ИИ-чат" in text, text
    quote = re.search(r"<blockquote>(.*)</blockquote>", text, re.S)
    assert quote, f"нет цитаты: {text}"
    assert PETYA_2 in quote.group(1) and "Петя" in quote.group(1)
    assert PETYA_1 in quote.group(1), "нет строки контекста над цитатой"
    assert 'href="https://t.me/aichat/103"' in text and "Открыть сообщение" in text
    assert WRITTEN in text
    labels = [b["text"] for b in _keyboard(message)]
    assert labels == ["Отправить", "Изменить", "Отклонить"], labels


async def test_send_from_the_bot_replies_to_the_person(
    db, db_engine, user, monkeypatch
):
    uid = user.id
    flow = await _awaiting(db, db_engine, user, monkeypatch)
    await _press(flow, db, uid, "send")
    assert len(flow.client.sent) == 1
    assert flow.client.sent[0]["reply_to"] == 103
    assert flow.client.sent[0]["entity"] == GROUP
    (row,) = await _rows(db, uid)
    assert row.status == "sent" and row.sent_text == WRITTEN
    events = await _events(db, uid)
    assert "INTERLOCUTOR_SENT" in [e.event_type for e in events]


async def test_owner_text_then_send_is_final_source_owner(
    db, db_engine, user, monkeypatch
):
    uid = user.id
    flow = await _awaiting(db, db_engine, user, monkeypatch)
    await _press(flow, db, uid, "edit")
    await _press(flow, db, uid, "input", text="=Подключите Window Buffer Memory.")
    await _press(flow, db, uid, "send")
    (row,) = await _rows(db, uid)
    assert row.status == "sent", (row.status, row.error)
    assert row.final_source == "owner"
    assert flow.client.sent[0]["text"] == "Подключите Window Buffer Memory."


async def test_rewrite_uses_the_interlocutor_prompt(db, db_engine, user, monkeypatch):
    uid = user.id
    flow = await _awaiting(
        db, db_engine, user, monkeypatch, answers=('{"comment": "Короче."}',)
    )
    await _press(flow, db, uid, "edit")
    await _press(flow, db, uid, "input", text="покороче")
    system = flow.writer.calls[-1]["messages"][0]["content"]
    assert "участник Telegram-группы" in system, system[:200]
    content = json.loads(flow.writer.calls[-1]["messages"][1]["content"])
    assert content["сообщение участника"] == PETYA_2
    (row,) = await _rows(db, uid)
    assert row.comment_text == "Короче." and row.status == "awaiting"


async def test_limits_are_checked_again_before_sending(
    db, db_engine, user, monkeypatch
):
    uid = user.id
    flow = await _awaiting(db, db_engine, user, monkeypatch)
    # пока черновик ждал, аккаунт ответил в этой же группе
    await _sent_before(db, uid, flow.source, sender=ANYA, minutes_ago=1, n=99)
    await _press(flow, db, uid, "send")
    assert not flow.client.sent, "пауза чата не проверена перед отправкой"
    row = next(r for r in await _rows(db, uid) if r.id == flow.entry_id)
    assert row.status == "awaiting", "кнопки должны остаться — пауза кончится"
    assert "в этой группе" in flow.bot.texts()[-1]


async def test_reject_is_logged_in_the_interlocutor_scenario(
    db, db_engine, user, monkeypatch
):
    uid = user.id
    flow = await _awaiting(db, db_engine, user, monkeypatch)
    await _press(flow, db, uid, "reject")
    (row,) = await _rows(db, uid)
    assert row.status == "rejected"
    assert "INTERLOCUTOR_REJECTED" in [e.event_type for e in await _events(db, uid)]
