"""«Собеседник» — слушатель групп и проверка группы (задача 15.36).

Решения владельца (`docs/PLAN.md`, раздел 19, «Собеседник»):

- каналы Собеседника — группы; проверка при добавлении (механика 15.6):
  это группа (не канал), аккаунт в ней состоит и может писать — иначе группа
  выключена с причиной;
- слушает тот же обработчик на аккаунт, что у Комментатора (закреплённый
  клиент, сверка на тике);
- дешёвые фильтры до очереди: не я, не бот, не от имени канала/группы, есть
  текст, не старше 15 минут, ключевые слова;
- контекст — кольцевой буфер последних сообщений чата в памяти воркера;
  короче N — дочитать `get_messages(max_id=…)` через шлюз, только для
  прошедших дешёвый отсев; сообщение, на которое ответили, — из буфера или
  `get_messages(ids=…)`;
- отсеянное (кроме «старше 15 минут») — строка журнала без текста: автор,
  время, причина;
- прошедшее — задача `interlocutor_message` с ключом дубля и будильник
  быстрой дорожки.

Граница с Telegram — двойник клиента и шлюза; слушатель, очередь и журнал —
настоящие.
"""

import datetime
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from telethon.tl import types
from test_58_worker_body import _worker
from test_112_map_reduce import _source
from test_139_source_check import CheckGateway, Entity, _channels
from test_176_commenter_pipeline import _now
from test_179_commenter_replies import ReplyClient, ReplyGateway

from app.models import (
    CommenterSettings,
    CommentLog,
    Integration,
    Job,
    Monitor,
    MonitorChannel,
    TelegramAccount,
)

KIND = "interlocutor_message"
BARE = 5550001  # entity.id супергруппы — так его запоминает проверка
# Тот же чат в событии Telegram — помеченный id супергруппы: -100 и id,
# дополненный до 12 знаков (`-1000005550001`). Задел писал `-1005550001` — это
# по правилам Telethon id обычной группы 1005550001, другой чат.
GROUP = -1000005550001
SELF = 777
ANYA, PETYA, BOT = 11, 22, 33
KEYWORDS = "n8n, нейросет"
QUESTION = "Подскажите, как в n8n настроить агента с памятью?"


def _message(
    message_id,
    text,
    *,
    sender=PETYA,
    name="Петя",
    minutes=1,
    to=None,
    bot=False,
    from_channel=False,
    out=False,
    chat=GROUP,
):
    """Поля как у `telethon.tl.custom.Message` в группе."""
    return SimpleNamespace(
        id=message_id,
        date=_now() - datetime.timedelta(minutes=minutes),
        message=text,
        reply_to=SimpleNamespace(reply_to_msg_id=to) if to else None,
        from_id=(
            types.PeerChannel(channel_id=sender)
            if from_channel
            else types.PeerUser(user_id=sender)
        ),
        sender_id=-sender if from_channel else sender,
        sender=SimpleNamespace(
            id=sender, bot=bot, first_name=name, last_name=None, username=None
        ),
        out=out,
        post=False,
        fwd_from=None,
        chat_id=chat,
    )


class TalkGateway(ReplyGateway):
    """Шлюз-двойник: история группы для дочитки контекста."""

    def __init__(self, client, history=()):
        super().__init__(client)
        self.history = list(history)
        self.history_calls: list[dict] = []
        self.message_calls: list[dict] = []

    async def chat_history(self, client, chat_id, *, limit, max_id):
        self.history_calls.append({"chat": chat_id, "limit": limit, "max_id": max_id})
        older = [m for m in self.history if m.id < max_id]
        return sorted(older, key=lambda m: m.id, reverse=True)[:limit]

    async def chat_message(self, client, chat_id, message_id):
        self.message_calls.append({"chat": chat_id, "id": message_id})
        return next((m for m in self.history if m.id == message_id), None)


async def _seed(
    db, user, *, mode="auto", words=KEYWORDS, context=2, active=True, bare=BARE, **over
):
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
        chat_id=bare,
        is_active=active,
    )
    config = {"mode": "keywords", "words": words}
    settings = CommenterSettings(
        user_id=user.id,
        monitor_id=source.id,
        mode=mode,
        filter_config=over.pop("filter_config", config),
        context_messages=context,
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
                tg_user_id=SELF,
            ),
        ]
    )
    await db.commit()
    return source, channel, settings


class Env(SimpleNamespace):
    async def fire(self, message):
        handlers = self.client.handlers
        assert len(handlers) == 1, f"обработчиков {len(handlers)}, ждали один"
        event = SimpleNamespace(
            message=message, chat_id=message.chat_id, is_group=True, is_channel=True
        )
        await handlers[0][0](event)


async def _setup(db, db_engine, user, *, history=(), **seed):
    from app.worker import Worker

    source, channel, settings = await _seed(db, user, **seed)
    client = ReplyClient()
    gateway = TalkGateway(client, history)
    worker = Worker(
        sessionmaker=async_sessionmaker(db_engine, expire_on_commit=False),
        telegram=gateway,
    )
    woken: list[bool] = []
    worker.listener._on_enqueued = lambda: woken.append(True)
    await worker.listener.reconcile(db)
    return Env(
        source=source,
        # id — снят сразу: `_rows` делает expire_all, и после него поле ORM —
        # ленивая загрузка (MissingGreenlet)
        source_id=source.id,
        channel=channel,
        client=client,
        gateway=gateway,
        worker=worker,
        woken=woken,
    )


async def _jobs(db) -> list[dict]:
    rows = await db.scalars(
        select(Job)
        .where(Job.kind == KIND)
        .order_by(Job.id)
        .execution_options(populate_existing=True)
    )
    return [json.loads(job.payload_json) for job in rows]


async def _rows(db, user) -> list[CommentLog]:
    # id — до expire_all: после него `user.id` — ленивая загрузка вне
    # await, то есть MissingGreenlet (факт 4 CLAUDE.md)
    user_id = user.id
    db.expire_all()
    return list(
        await db.scalars(
            select(CommentLog)
            .where(CommentLog.user_id == user_id, CommentLog.kind == "chat")
            .order_by(CommentLog.id)
        )
    )


def _listened(env) -> set[int]:
    chats: set[int] = set()
    for _, builder in env.client.handlers:
        chats |= set(builder.chats or [])
    return chats


# --------------------------------------------------------------------------
# 1. Подписка
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_group_is_listened_by_the_one_handler(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    assert BARE in _listened(env) or GROUP in _listened(env), (
        "группа Собеседника не слушается"
    )
    await env.worker.listener.reconcile(db)
    assert len(env.client.handlers) == 1, "повторная сверка плодит обработчики"


@pytest.mark.asyncio
async def test_a_disabled_group_or_source_is_not_listened(db, db_engine, user):
    env = await _setup(db, db_engine, user, active=False)
    assert not env.client.handlers, "выключенная группа слушается"


# --------------------------------------------------------------------------
# 2. Прошедшее сообщение — задача с контекстом
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_matching_message_is_queued_with_its_context(db, db_engine, user):
    env = await _setup(db, db_engine, user, context=2)
    await env.fire(
        _message(
            100,
            "Кто-нибудь связывал Telegram с CRM?",
            sender=ANYA,
            name="Аня",
            minutes=4,
        )
    )
    await env.fire(_message(101, "Я пробовал Zapier, дорого", minutes=3))
    await env.fire(_message(102, "Всем привет", sender=ANYA, name="Аня", minutes=2))
    assert not await _jobs(db), "сообщения без ключевых слов поставлены в очередь"

    await env.fire(_message(103, QUESTION))

    jobs = await _jobs(db)
    assert len(jobs) == 1, jobs
    payload = jobs[0]
    assert payload["monitor_public_id"] == env.source.public_id
    assert payload["message"]["id"] == 103
    assert payload["message"]["text"] == QUESTION
    assert payload["message"]["name"] == "Петя"
    assert payload["message"]["sender_id"] == PETYA
    # контекст — два предыдущих сообщения из буфера, по порядку
    assert [line["id"] for line in payload["context"]] == [101, 102]
    assert payload["group_chat_id"] == GROUP
    assert env.gateway.history_calls == [], "буфер полон — Telegram не нужен"
    assert env.woken, "быструю дорожку не разбудили"


@pytest.mark.asyncio
async def test_a_short_buffer_is_topped_up_from_telegram(db, db_engine, user):
    history = [
        _message(90, "Старое сообщение", sender=ANYA, name="Аня", minutes=30),
        _message(91, "Ещё одно", minutes=29),
        _message(92, "И третье", sender=ANYA, name="Аня", minutes=28),
    ]
    env = await _setup(db, db_engine, user, context=3, history=history)

    await env.fire(_message(103, QUESTION))

    assert env.gateway.history_calls == [{"chat": GROUP, "limit": 3, "max_id": 103}], (
        env.gateway.history_calls
    )
    payload = (await _jobs(db))[0]
    assert [line["id"] for line in payload["context"]] == [90, 91, 92]


@pytest.mark.asyncio
async def test_a_filtered_message_never_reads_telegram(db, db_engine, user):
    env = await _setup(db, db_engine, user, context=5)
    await env.fire(_message(103, "Привет всем, как выходные?"))
    assert env.gateway.history_calls == [], "дочитка для отсеянного сообщения"
    assert not await _jobs(db)


@pytest.mark.asyncio
async def test_the_answered_message_comes_from_the_buffer_or_telegram(
    db, db_engine, user
):
    env = await _setup(
        db,
        db_engine,
        user,
        context=0,
        history=[_message(50, "Как в n8n сделать память?", minutes=40)],
    )
    await env.fire(_message(60, "Про нейросети спрошу позже", minutes=2))
    await env.fire(_message(61, "Нейросети — это n8n?", sender=ANYA, name="Аня", to=60))
    await env.fire(_message(62, "А n8n бесплатный?", sender=ANYA, name="Аня", to=50))

    jobs = await _jobs(db)
    by_id = {job["message"]["id"]: job for job in jobs}
    assert by_id[61]["replied"]["id"] == 60, "ответ из буфера потерян"
    assert by_id[62]["replied"]["id"] == 50, "ответ не дочитан из Telegram"
    assert env.gateway.message_calls == [{"chat": GROUP, "id": 50}]
    assert by_id[61]["context"] == [], "контекст 0 — а он передан"


@pytest.mark.asyncio
async def test_a_basic_group_is_matched_by_its_marked_id(db, db_engine, user):
    env = await _setup(db, db_engine, user, bare=4242)
    await env.fire(_message(5, QUESTION, chat=-4242))
    assert len(await _jobs(db)) == 1, "сообщение обычной группы не узнано"


# --------------------------------------------------------------------------
# 3. Дешёвые фильтры и журнал отсеянного
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("how", "journaled"),
    [
        ("bot", True),
        ("channel", True),
        ("keywords", True),
        ("self_out", False),
        ("self_by_id", False),
        ("empty", False),
        ("old", False),
    ],
)
async def test_cheap_filters_queue_nothing(db, db_engine, user, how, journaled):
    env = await _setup(db, db_engine, user)
    message = {
        "bot": lambda: _message(7, QUESTION, sender=BOT, name="Бот", bot=True),
        "channel": lambda: _message(7, QUESTION, sender=BOT, from_channel=True),
        "keywords": lambda: _message(7, "Кто идёт на митап?"),
        "self_out": lambda: _message(7, QUESTION, sender=SELF, out=True),
        "self_by_id": lambda: _message(7, QUESTION, sender=SELF),
        "empty": lambda: _message(7, "   "),
        "old": lambda: _message(7, QUESTION, minutes=20),
    }[how]()
    await env.fire(message)
    assert not await _jobs(db), f"{how}: задача поставлена"
    rows = await _rows(db, user)
    if not journaled:
        assert not rows, f"{how}: в журнал записано то, что писать не нужно"
        return
    assert len(rows) == 1, [r.skip_reason for r in rows]
    row = rows[0]
    assert row.status == "skipped" and row.skip_reason, row.skip_reason
    assert row.post_id == 7 and row.monitor_id == env.source_id
    # без текста: автор, время, причина
    assert row.reply_to_text is None and row.chat_context is None
    assert row.comment_text is None and row.post_text is None
    assert row.post_date is not None
    if how != "channel":
        assert row.reply_to_sender_id in (BOT, PETYA)
        assert row.reply_to_sender_name


@pytest.mark.asyncio
async def test_a_repeated_event_gives_one_job(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    message = _message(103, QUESTION)
    await env.fire(message)
    await env.fire(message)
    assert len(await _jobs(db)) == 1, "повтор события поставил вторую задачу"

    keyword_miss = _message(104, "Привет")
    await env.fire(keyword_miss)
    await env.fire(keyword_miss)
    assert len(await _rows(db, user)) == 1, "повтор события записал вторую строку"


# --------------------------------------------------------------------------
# 4. Проверка группы при добавлении (механика 15.6)
# --------------------------------------------------------------------------

GROUP_ENTITY = Entity(BARE, title="ИИ-чат", username="aichat", megagroup=True)
CHANNEL_ENTITY = Entity(-1001, title="Канал", username="aichat", broadcast=True)


class GroupGateway(CheckGateway):
    def __init__(self, resolves, statuses):
        super().__init__(resolves)
        self.statuses = statuses

    async def group_status(self, client, entity):
        return self.statuses[entity.id]


async def _check(db, user, entity, status=None):
    source = await _source(
        db, user, channels=[("@aichat", None, 20, "")], action_kind="interlocutor"
    )
    for row in (await _channels(db, source)).values():
        row.is_active = False
    db.add(
        TelegramAccount(
            user_id=user.id,
            phone="+70000000000",
            session_string_encrypted="x",
            tg_user_id=SELF,
            tg_username="owner_acc",
        )
    )
    await db.commit()
    telegram = GroupGateway({"@aichat": entity}, {entity.id: status})
    await _worker(db, telegram=telegram).check_source(db, source)
    row = (await _channels(db, source))["@aichat"]
    await db.refresh(row)
    return row


@pytest.mark.asyncio
async def test_a_group_where_the_account_can_write_is_enabled(db, user):
    row = await _check(
        db, user, GROUP_ENTITY, SimpleNamespace(in_group=True, write_banned=False)
    )
    assert row.check_status == "ok", (row.check_status, row.check_detail)
    assert row.is_active is True
    assert row.chat_id == BARE


@pytest.mark.asyncio
async def test_a_channel_is_not_a_group(db, user):
    row = await _check(db, user, CHANNEL_ENTITY)
    assert row.check_status == "not_group", row.check_status
    assert "не группа" in (row.check_detail or ""), row.check_detail
    assert row.is_active is False


@pytest.mark.asyncio
async def test_not_a_member_is_told_to_join(db, user):
    row = await _check(
        db, user, GROUP_ENTITY, SimpleNamespace(in_group=False, write_banned=False)
    )
    assert row.check_status == "not_in_group", row.check_status
    assert "Вступите" in (row.check_detail or "") and "@owner_acc" in row.check_detail
    assert row.is_active is False


@pytest.mark.asyncio
async def test_a_write_ban_disables_the_group(db, user):
    row = await _check(
        db, user, GROUP_ENTITY, SimpleNamespace(in_group=True, write_banned=True)
    )
    assert row.check_status == "cant_write", row.check_status
    assert "запрещено писать" in (row.check_detail or "")
    assert row.is_active is False


@pytest.mark.asyncio
async def test_gateway_reads_membership_and_rights_of_a_supergroup():
    from app.services.tg_gateway import TelegramGateway

    gateway = TelegramGateway(pool=None)
    assert hasattr(gateway, "group_status"), "у шлюза нет проверки группы"

    group = types.Channel(
        id=BARE,
        title="ИИ-чат",
        photo=types.ChatPhotoEmpty(),
        date=_now(),
        megagroup=True,
        access_hash=1,
        left=False,
        default_banned_rights=types.ChatBannedRights(
            until_date=None, send_messages=True
        ),
    )

    class Client:
        async def __call__(self, request):
            return SimpleNamespace(full_chat=SimpleNamespace(), chats=[group])

    status = await gateway.group_status(Client(), group)
    assert status.in_group is True
    assert status.write_banned is True, "общий запрет писать не увиден"

    left = types.Chat(
        id=4242,
        title="Старая группа",
        photo=types.ChatPhotoEmpty(),
        participants_count=3,
        date=_now(),
        version=1,
        left=True,
    )
    status = await gateway.group_status(Client(), left)
    assert status.in_group is False
