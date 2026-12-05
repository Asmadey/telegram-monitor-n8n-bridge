"""Ответы на ответы Комментатора (задача 15.10).

Решения владельца (`docs/PLAN.md`, раздел 19):

- у источника переключатель «Отвечать на ответы» и свой промпт; выключено —
  ничего не происходит;
- ответы идут в режиме источника: «Авто» или «С подтверждением» (бот, те же
  три кнопки);
- отвечаем только на ПРЯМОЙ ответ нашему сообщению (комментарию или нашему
  ответу) в группе обсуждения;
- одному человеку в ветке — не больше одного нашего ответа, в ветке — не
  больше трёх. Ветка — наш корневой комментарий под постом и всё, что
  отвечает на наши сообщения в ней;
- ботам, каналам (сообщение от имени канала или группы) и самому себе — нет;
- ответы входят в тот же суточный лимит, что и комментарии;
- в тексте ответа — те же запреты (ссылки, @, телефоны).

Граница с Telegram — двойник клиента под настоящим шлюзом, слоем исходящих
действий 15.4 и настоящим слушателем 15.7; модель — подставной caller; Bot
API — `httpx.MockTransport`. Очередь, журналы, лимит — настоящие.
"""

import datetime
import importlib
import importlib.util
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from telethon.tl import types
from test_176_commenter_pipeline import (
    CHAT,
    DISCUSSION,
    POST_ID,
    SUMMARY,
    WRITTEN,
    Classifier,
    FakeClient,
    Gateway,
    Recorder,
    Writer,
    _answer,
    _events,
    _now,
    _seed,
    _uid,
)
from test_178_commenter_bot import (
    OWNER,
    _bot,
    _callback,
    _connect,
    _keyboard,
    _post,
    _public,
)

from app.models import CommentLog, Job

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[1]
KIND = "comment_reply"
OUR_COMMENT = 501  # id нашего комментария в группе обсуждения
HUMAN = 424242
HUMAN_2 = 434343
SELF = 777  # tg_user_id аккаунта из _seed
HUMAN_TEXT = "А почему вы думаете, что сроки сорвут?"
REPLY = "Потому что во втором пункте нет запаса на тесты."


def _module(name: str):
    spec = importlib.util.find_spec(name)
    assert spec is not None, f"нет модуля {name.replace('.', '/')}.py"
    return importlib.import_module(name)


# --------------------------------------------------------------------------
# Двойники
# --------------------------------------------------------------------------


class ReplyClient(FakeClient):
    """Клиент, который умеет и писать, и слушать."""

    def __init__(self):
        super().__init__()
        self.handlers: list[tuple] = []

    def is_connected(self) -> bool:
        return True

    async def connect(self):
        return None

    def add_event_handler(self, callback, event=None):
        self.handlers.append((callback, event))

    def remove_event_handler(self, callback, event=None) -> int:
        before = len(self.handlers)
        self.handlers = [h for h in self.handlers if h[0] is not callback]
        return before - len(self.handlers)


class ReplyGateway(Gateway):
    async def recent_posts(self, client, entity, *, limit):
        return []


def _human(
    message_id=7001,
    *,
    to=OUR_COMMENT,
    sender=HUMAN,
    minutes=1,
    text=HUMAN_TEXT,
    bot=False,
    from_channel=False,
    out=False,
):
    """Поля как у `telethon.tl.custom.Message` в группе обсуждения."""
    from_id = (
        types.PeerChannel(channel_id=sender)
        if from_channel
        else types.PeerUser(user_id=sender)
    )
    return SimpleNamespace(
        id=message_id,
        date=_now() - datetime.timedelta(minutes=minutes),
        message=text,
        reply_to=SimpleNamespace(reply_to_msg_id=to, reply_to_top_id=9000),
        from_id=from_id,
        sender_id=-sender if from_channel else sender,
        sender=SimpleNamespace(id=sender, bot=bot),
        out=out,
        post=False,
        fwd_from=None,
        chat_id=DISCUSSION,
    )


def _group_event(message):
    return SimpleNamespace(
        message=message, chat_id=DISCUSSION, is_group=True, is_channel=True
    )


def _reply_answer(text=REPLY, **fields) -> str:
    return _answer(comment=text, summary="Собеседник спорит со сроками", **fields)


# --------------------------------------------------------------------------
# Посев
# --------------------------------------------------------------------------


async def _root(
    db,
    user,
    source,
    channel,
    *,
    days=0,
    message_id=OUR_COMMENT,
    post_id=POST_ID,
    group=DISCUSSION,
):
    """Наш корневой комментарий под постом — уже в группе обсуждения."""
    sent = _now() - datetime.timedelta(days=days, minutes=5)
    entry = CommentLog(
        user_id=_uid(user),
        monitor_id=source.id,
        channel_id=channel.id,
        kind="comment",
        chat_id=CHAT,
        chat_title="Канал",
        channel_url="https://t.me/chan",
        post_id=post_id,
        post_url=f"https://t.me/chan/{POST_ID}",
        post_date=sent - datetime.timedelta(minutes=1),
        post_summary=SUMMARY,
        comment_text=WRITTEN,
        mode="auto",
        status="sent",
        comment_message_id=message_id,
        discussion_chat_id=group,
        comment_url=f"https://t.me/chan/{post_id}?comment={message_id}",
        sent_at=sent,
    )
    db.add(entry)
    await db.commit()
    return entry


async def _our_reply(db, user, source, channel, root, *, to_sender, message_id):
    """Наш уже отправленный ответ в ветке."""
    entry = CommentLog(
        user_id=_uid(user),
        monitor_id=source.id,
        channel_id=channel.id,
        parent_id=root.id,
        kind="reply",
        chat_id=CHAT,
        chat_title="Канал",
        post_id=POST_ID,
        comment_text="Наш прошлый ответ",
        mode="auto",
        status="sent",
        comment_message_id=message_id,
        discussion_chat_id=DISCUSSION,
        reply_to_message_id=message_id - 100,
        reply_to_sender_id=to_sender,
        sent_at=_now() - datetime.timedelta(minutes=2),
    )
    db.add(entry)
    await db.commit()
    return entry


class Env(SimpleNamespace):
    async def fire(self, message):
        handlers = self.client.handlers
        assert len(handlers) == 1, f"обработчиков {len(handlers)}, ждали один"
        await handlers[0][0](_group_event(message))

    async def run(self, db, writer=None):
        return await self.worker.run_jobs(
            db, llm_caller=writer or Writer(_reply_answer())
        )


async def _setup(db, db_engine, user, *, replies=True, mode="auto", **over):
    from app.worker import Worker

    source, channel, settings = await _seed(
        db, user, mode=mode, replies_enabled=replies, **over
    )
    root = await _root(db, user, source, channel)
    client = ReplyClient()
    worker = Worker(
        sessionmaker=async_sessionmaker(db_engine, expire_on_commit=False),
        telegram=ReplyGateway(client),
    )
    worker.commenter.decisions = Classifier(None)
    worker.commenter.alert = Recorder()
    replies_pipeline = getattr(worker, "replies", None)
    assert replies_pipeline is not None, "у воркера нет конвейера ответов (15.10)"
    replies_pipeline.alert = Recorder()
    env = Env(
        source=source,
        channel=channel,
        settings=settings,
        root=root,
        root_id=root.id,
        client=client,
        worker=worker,
    )
    await worker.listener.reconcile(db)
    return env


async def _jobs(db, kind=KIND) -> list[Job]:
    return list(
        await db.scalars(
            select(Job)
            .where(Job.kind == kind)
            .order_by(Job.id)
            .execution_options(populate_existing=True)
        )
    )


async def _replies(db, user) -> list[CommentLog]:
    db.expire_all()
    return list(
        await db.scalars(
            select(CommentLog)
            .where(CommentLog.user_id == _uid(user), CommentLog.kind == "reply")
            .order_by(CommentLog.id)
        )
    )


def _listened(env) -> set[int]:
    chats: set[int] = set()
    for _, builder in env.client.handlers:
        chats |= set(builder.chats or [])
    return chats


def _replies_sent(env) -> list[dict]:
    return [m for m in env.client.sent if m.get("reply_to") is not None]


# --------------------------------------------------------------------------
# 0. Схема и шлюз
# --------------------------------------------------------------------------


async def test_migration_0027_only_expands_with_the_reply_key():
    path = ROOT / "alembic" / "versions"
    found = sorted(path.glob("0027_*.py"))
    assert found, "нет ревизии 0027 (ключ «на это сообщение уже отвечали»)"
    source = found[0].read_text()
    assert "reply_to_message_id" in source
    assert "drop_column" not in source, "ревизия 0027 обязана только расширять"
    assert "unique=True" in source and "kind = 'reply'" in source, (
        "ключ дубля ответа не держит база (частичный UNIQUE по kind='reply')"
    )
    assert "raise" in source.split("def downgrade")[1], "downgrade обязан бросать"
    # Число ревизий в CLAUDE.md сверяют свипы test_120/test_164 с деревом:
    # здесь — только что 0027 им учтена (15.14 добавила 0028, и точное
    # «27 ревизий» стало бы ложью).
    claude = (ROOT / "CLAUDE.md").read_text()
    head = re.search(r"(\d+) ревизий, head `(\d{4})`", claude)
    assert head and int(head.group(2)) >= 27, "CLAUDE.md не знает о ревизии 0027"


async def test_gateway_sends_a_reply_into_the_discussion_group():
    from app.services.tg_gateway import TelegramGateway

    assert hasattr(TelegramGateway, "send_reply"), "у шлюза нет send_reply"
    client = FakeClient()
    await TelegramGateway(pool=None).send_reply(client, DISCUSSION, 7001, REPLY)
    sent = client.sent[-1]
    assert sent["entity"] == DISCUSSION and sent["reply_to"] == 7001
    assert sent["text"] == REPLY
    assert sent.get("parse_mode") is None and sent.get("link_preview") is False


# --------------------------------------------------------------------------
# 1. Слушатель
# --------------------------------------------------------------------------


async def test_replies_off_does_not_listen_to_the_group_and_does_not_answer(
    db, db_engine, user
):
    env = await _setup(db, db_engine, user, replies=False)

    assert DISCUSSION not in _listened(env), (
        "ответы выключены, а обработчик повешен на группу обсуждения"
    )
    queued = await env.worker.listener.on_reply(user.id, DISCUSSION, _human())
    assert queued == 0
    assert not await _jobs(db)


async def test_replies_on_listens_to_recent_discussion_groups_only(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    assert DISCUSSION in _listened(env), "группа обсуждения не слушается"
    assert CHAT in _listened(env), "канал перестал слушаться"

    # повторная сверка обработчиков не плодит
    await env.worker.listener.reconcile(db)
    assert len(env.client.handlers) == 1

    # строка старше окна — её группа не слушается
    old_group = -1005555
    await _root(
        db,
        user,
        env.source,
        env.channel,
        days=8,
        message_id=900,
        post_id=POST_ID + 1,
        group=old_group,
    )
    await env.worker.listener.reconcile(db)
    assert old_group not in _listened(env), "слушается группа недельной давности"

    # наш свежий комментарий в новой группе — сверка добавляет её, не плодя
    new_group = -1006666
    await _root(
        db,
        user,
        env.source,
        env.channel,
        message_id=901,
        post_id=POST_ID + 2,
        group=new_group,
    )
    await env.worker.listener.reconcile(db)
    assert new_group in _listened(env) and DISCUSSION in _listened(env)
    assert len(env.client.handlers) == 1


async def test_direct_reply_to_our_comment_is_answered_in_auto_mode(
    db, db_engine, user
):
    env = await _setup(db, db_engine, user)

    await env.fire(_human())

    jobs = await _jobs(db)
    assert len(jobs) == 1, "прямой ответ нашему комментарию не поставил задачу"
    payload = json.loads(jobs[0].payload_json)
    assert payload["reply_to_message_id"] == 7001

    writer = Writer(_reply_answer())
    await env.run(db, writer)

    sent = _replies_sent(env)
    assert len(sent) == 1, f"ответ не ушёл: {env.client.sent}"
    assert sent[0]["entity"] == DISCUSSION
    assert sent[0]["reply_to"] == 7001, "ответ не адресован сообщению человека"
    assert sent[0]["text"] == REPLY

    rows = await _replies(db, user)
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "sent", (row.status, row.error, row.skip_reason)
    assert row.parent_id == env.root_id, "ответ не привязан к корню ветки"
    assert row.reply_to_message_id == 7001
    assert row.discussion_chat_id == DISCUSSION
    assert row.comment_message_id is not None
    assert row.comment_url and "?comment=" in row.comment_url, row.comment_url

    # автор видел наш комментарий, реплику человека и шаблон по умолчанию,
    # и платформенные правила стоят после промпта пользователя
    system = writer.calls[0]["messages"][0]["content"]
    user_part = writer.calls[0]["messages"][1]["content"]
    assert HUMAN_TEXT in user_part and WRITTEN in user_part
    pipeline = _module("app.services.commenter_pipeline")
    assert pipeline.PLATFORM_RULES in system
    assert pipeline.DEFAULT_REPLY_PROMPT in system
    assert system.index(pipeline.DEFAULT_REPLY_PROMPT) < system.index(
        pipeline.PLATFORM_RULES
    )

    events = [e for e in await _events(db, user) if e.scenario == "commenter"]
    assert any(e.event_type == pipeline.EVENT_REPLY_SENT for e in events), [
        e.event_type for e in events
    ]


async def test_own_replies_prompt_goes_before_platform_rules(db, db_engine, user):
    env = await _setup(db, db_engine, user, replies_prompt="Отвечай как инженер")
    await env.fire(_human())
    writer = Writer(_reply_answer())
    await env.run(db, writer)
    system = writer.calls[0]["messages"][0]["content"]
    pipeline = _module("app.services.commenter_pipeline")
    assert system.startswith("Отвечай как инженер")
    assert pipeline.DEFAULT_REPLY_PROMPT not in system
    assert system.index("Отвечай как инженер") < system.index(pipeline.PLATFORM_RULES)


async def test_reply_to_someone_else_is_ignored(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    await env.fire(_human(to=OUR_COMMENT + 77))
    assert not await _jobs(db), "ответ на чужое сообщение поставил задачу"


@pytest.mark.parametrize(
    "how", ["bot", "channel", "self_by_id", "self_out", "empty", "old"]
)
async def test_bots_channels_self_empty_and_old_are_not_answered(
    db, db_engine, user, how
):
    env = await _setup(db, db_engine, user)
    message = {
        "bot": lambda: _human(bot=True),
        "channel": lambda: _human(from_channel=True),
        "self_by_id": lambda: _human(sender=SELF),
        "self_out": lambda: _human(out=True),
        "empty": lambda: _human(text="   "),
        "old": lambda: _human(minutes=20),
    }[how]()
    await env.fire(message)
    assert not await _jobs(db), f"{how}: задача поставлена"


async def test_second_reply_to_the_same_person_in_the_thread_is_not_made(
    db, db_engine, user
):
    env = await _setup(db, db_engine, user)
    ours = await _our_reply(
        db, user, env.source, env.channel, env.root, to_sender=HUMAN, message_id=601
    )

    # тот же человек отвечает на наш ответ — ему мы уже ответили
    await env.fire(_human(7002, to=601, sender=HUMAN))
    assert not await _jobs(db), "второй ответ тому же человеку в ветке"

    # другой человек на тот же наш ответ — ветка та же, ответ можно
    await env.fire(_human(7003, to=601, sender=HUMAN_2))
    jobs = await _jobs(db)
    assert len(jobs) == 1
    await env.run(db)
    rows = [r for r in await _replies(db, user) if r.id != ours.id]
    assert len(rows) == 1 and rows[0].status == "sent", [
        (r.status, r.error) for r in rows
    ]
    assert rows[0].parent_id == env.root_id, (
        "ответ на наш ответ привязан не к корню ветки"
    )


async def test_fourth_reply_in_a_thread_is_not_made(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    for n, person in enumerate((1001, 1002, 1003)):
        await _our_reply(
            db,
            user,
            env.source,
            env.channel,
            env.root,
            to_sender=person,
            message_id=601 + n,
        )
    await env.fire(_human(7010, sender=HUMAN))
    assert not await _jobs(db), "четвёртый наш ответ в ветке"


async def test_repeated_event_gives_one_job_and_one_row(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    message = _human()
    await env.fire(message)
    await env.fire(message)
    assert len(await _jobs(db)) == 1, "повтор события поставил вторую задачу"

    await env.run(db)
    await env.fire(message)
    await env.run(db)
    assert len(await _replies(db, user)) == 1
    assert len(_replies_sent(env)) == 1, "на одно сообщение ответили дважды"


async def test_the_database_holds_one_reply_per_message(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    outbound = _module("app.services.outbound")
    fields = dict(
        user_id=_uid(user),
        monitor_id=env.source.id,
        chat_id=CHAT,
        post_id=POST_ID,
        status="awaiting",
        kind="reply",
        parent_id=env.root_id,
        discussion_chat_id=DISCUSSION,
        reply_to_message_id=7001,
    )
    first = await outbound.claim_post(db, **fields)
    assert first is not None
    assert await outbound.claim_post(db, **fields) is None, (
        "второй ответ на то же сообщение занят"
    )


# --------------------------------------------------------------------------
# 2. Режим подтверждения
# --------------------------------------------------------------------------


async def test_approve_mode_asks_the_bot_with_a_quote_and_send_publishes(
    raw_client, db, db_engine, user, monkeypatch
):
    bot = _bot(monkeypatch)
    _public(monkeypatch)
    env = await _setup(db, db_engine, user, mode="approve")
    path, secret = await _connect(db, user, bot)

    await env.fire(_human())
    await env.run(db)

    rows = await _replies(db, user)
    assert len(rows) == 1 and rows[0].status == "awaiting", [
        (r.status, r.error) for r in rows
    ]
    assert not _replies_sent(env), "в режиме подтверждения ответ ушёл сам"
    row_id = rows[0].id
    messages = bot.of("sendMessage")
    assert len(messages) == 1, "бот не прислал ответ на подтверждение"
    text = messages[0]["text"]
    assert "Ответ" in text and "ответ" in text.lower()
    assert f"<blockquote>{HUMAN_TEXT}</blockquote>" in text, (
        "в сообщении бота нет цитаты реплики человека"
    )
    assert REPLY in text
    buttons = _keyboard(messages[0])
    assert [b["text"] for b in buttons] == ["Отправить", "Изменить", "Отклонить"]

    flow = SimpleNamespace(path=path, secret=secret)
    resp = await _post(raw_client, flow, _callback(row_id, "send", sender=OWNER))
    assert resp.status_code == 200, resp.text
    await env.run(db)

    sent = _replies_sent(env)
    assert len(sent) == 1 and sent[0]["reply_to"] == 7001, env.client.sent
    done = (await _replies(db, user))[0]
    assert done.status == "sent", (done.status, done.error)
    pipeline = _module("app.services.commenter_pipeline")
    events = [e.event_type for e in await _events(db, user)]
    assert pipeline.EVENT_REPLY_AWAITING in events
    assert pipeline.EVENT_REPLY_SENT in events


# --------------------------------------------------------------------------
# 3. Лимит, запреты, пропуск
# --------------------------------------------------------------------------


async def test_replies_share_the_daily_limit(db, db_engine, user):
    env = await _setup(db, db_engine, user, daily_limit=20)
    # корень + 19 комментариев = 20 сообщений за сутки
    for n in range(19):
        db.add(
            CommentLog(
                user_id=_uid(user),
                monitor_id=env.source.id,
                kind="comment",
                chat_id=CHAT,
                post_id=POST_ID + 100 + n,
                status="sent",
                comment_message_id=2000 + n,
                discussion_chat_id=-1007777,
                sent_at=_now() - datetime.timedelta(hours=1),
            )
        )
    await db.commit()

    await env.fire(_human())
    await env.run(db)

    assert not _replies_sent(env), "21-й за сутки ответ ушёл при лимите 20"
    rows = await _replies(db, user)
    assert len(rows) == 1 and rows[0].status == "skipped"
    assert "лимит" in (rows[0].skip_reason or ""), rows[0].skip_reason


async def test_a_sent_reply_is_counted_by_the_daily_limit(db, db_engine, user):
    env = await _setup(db, db_engine, user, daily_limit=5)
    outbound = _module("app.services.outbound")
    before = await outbound.daily_quota_left(
        db, user_id=_uid(user), monitor_id=env.source.id, limit=5
    )
    await env.fire(_human())
    await env.run(db)
    after = await outbound.daily_quota_left(
        db, user_id=_uid(user), monitor_id=env.source.id, limit=5
    )
    assert after == before - 1, (before, after)


async def test_forbidden_text_is_not_sent_and_the_reason_is_logged(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    await env.fire(_human())
    await env.run(db, Writer(_reply_answer("Подробнее тут: https://spam.example")))

    assert not _replies_sent(env), "ответ со ссылкой ушёл"
    row = (await _replies(db, user))[0]
    assert row.status == "skipped"
    assert "ссыл" in (row.skip_reason or "").lower(), row.skip_reason


async def test_author_skip_marks_the_reply_skipped(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    await env.fire(_human())
    await env.run(db, Writer(_reply_answer("", skip=True, reason="провокация")))

    assert not _replies_sent(env)
    row = (await _replies(db, user))[0]
    assert row.status == "skipped"
    assert "провокация" in (row.skip_reason or ""), row.skip_reason
    pipeline = _module("app.services.commenter_pipeline")
    events = [e.event_type for e in await _events(db, user)]
    assert pipeline.EVENT_REPLY_SKIPPED in events, events
