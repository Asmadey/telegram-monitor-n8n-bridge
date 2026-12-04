"""Слушатель push-обновлений Комментатора (задача 15.7).

Решение владельца: новый пост приходит от Telegram сам — `events.NewMessage`,
как уведомление на телефоне, — а не опросом. Отсюда три требования к воркеру.

1. **Клиент тенанта с активным Комментатором держится подключённым
   постоянно.** Щётка простоя и LRU-вытеснение пула его не трогают: отключённый
   клиент не получает обновлений, и пост проходит мимо.
2. **Сверка на каждом тике.** Кто должен слушать и какие каналы — по базе;
   обработчик вешается один раз, снимается, когда Комментатор выключен.
3. **Обработчик только ставит задачу `comment_post`.** Фильтры — до очереди:
   пост старше 15 минут, пересланный, без текста, со стоп-словом. Задачи у
   отсеянного поста нет. Строку `skipped` журнала пишут только пересланный,
   без текста и со стоп-словом (решение владельца, 15.27 —
   `test_192_skip_journal.py`); пост старше 15 минут следа не оставляет.

`StringSession` не хранит состояние обновлений, поэтому после перезапуска
`catch_up` Telethon ничего не вернёт. Догон — лёгкий: при подключении по
каждому каналу несколько последних постов теми же фильтрами. Это не опрос:
повторная сверка канал не читает.

Граница с Telegram — двойник клиента (записывает `add_event_handler` /
`remove_event_handler`) и двойник шлюза. Пул — настоящий, с фабрикой двойников:
закрепление проверяется на живом коде пула, а не на подделке.
"""

import asyncio
import datetime
import json
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_112_map_reduce import _source

from app.models import (
    CommenterSettings,
    CommentLog,
    Job,
    Monitor,
    MonitorChannel,
    TelegramAccount,
    User,
)
from app.services.tg_pool import TelegramClientPool

pytestmark = pytest.mark.asyncio

CHAT = -1001  # канал в той форме, в какой его запомнила проверка 15.6
OTHER_CHAT = -1002
KIND = "comment_post"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


# --------------------------------------------------------------------------
# Двойники Telegram
# --------------------------------------------------------------------------


class FakeClient:
    """Поверхность Telethon, которую трогают пул и слушатель."""

    def __init__(self, user_id: int):
        self.user_id = user_id
        self.connected = False
        self.connects = 0
        self.handlers: list[tuple] = []
        self.removed = 0

    async def connect(self):
        self.connected = True
        self.connects += 1

    async def disconnect(self):
        self.connected = False

    def is_connected(self) -> bool:
        return self.connected

    def add_event_handler(self, callback, event=None):
        self.handlers.append((callback, event))

    def remove_event_handler(self, callback, event=None) -> int:
        before = len(self.handlers)
        self.handlers = [h for h in self.handlers if h[0] is not callback]
        found = before - len(self.handlers)
        self.removed += found
        return found


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _pool(clock=None, limit=20):
    return TelegramClientPool(
        client_factory=lambda user_id, session, **kw: FakeClient(user_id),
        limit=limit,
        idle_timeout=600.0,
        clock=clock or Clock(),
    )


class ListenerGateway:
    """Двойник шлюза: клиент — из настоящего пула, посты — из словаря."""

    def __init__(self, pool, recent=None):
        self.pool = pool
        self.recent: dict[int, list] = recent or {}
        self.fetches: list[tuple[int, int]] = []
        self.no_account: set[int] = set()
        self.broken: set[int] = set()

    async def client_for(self, db, user_id):
        if user_id in self.broken:
            raise ConnectionError("Telegram недоступен")
        if user_id in self.no_account:
            return None
        return await self.pool.get(user_id, f"session-{user_id}")

    async def resolve(self, client, target):
        if isinstance(target, int):
            return SimpleNamespace(id=target)
        raise LookupError(target)

    async def recent_posts(self, client, entity, *, limit):
        self.fetches.append((entity.id, limit))
        return list(self.recent.get(entity.id, []))


def _msg(post_id=10, *, minutes=1, text="Биткоин снова растёт", fwd=None, chat=CHAT):
    """Поля как у `telethon.tl.custom.Message` канала."""
    return SimpleNamespace(
        id=post_id,
        date=_now() - datetime.timedelta(minutes=minutes),
        message=text,
        fwd_from=fwd,
        post=True,
        chat_id=chat,
    )


def _event(message, chat=None):
    """Поля как у `events.NewMessage.Event`."""
    return SimpleNamespace(
        message=message,
        chat_id=chat if chat is not None else message.chat_id,
        is_channel=True,
        is_group=False,
    )


# --------------------------------------------------------------------------
# Посев
# --------------------------------------------------------------------------


async def _account(db, user):
    db.add(
        TelegramAccount(
            user_id=user.id,
            phone="+70000000000",
            session_string_encrypted="x",
            tg_user_id=777,
            tg_username="owner_acc",
        )
    )
    await db.commit()


async def _commenter(
    db,
    user,
    *,
    public_id="cm-1",
    channels=(("@cryptonews", CHAT),),
    stop_words="",
    account=True,
):
    source = await _source(
        db,
        user,
        channels=[(target, chat, 20, "") for target, chat in channels],
        action_kind="commenter",
        public_id=public_id,
        stop_words=stop_words,
    )
    for row in await db.scalars(
        select(MonitorChannel).where(MonitorChannel.monitor_id == source.id)
    ):
        row.check_status = "ok"
        row.chat_username = row.chat_target.lstrip("@")
        row.is_active = True
    db.add(CommenterSettings(user_id=user.id, monitor_id=source.id))
    await db.commit()
    if account:
        await _account(db, user)
    return source


def _worker(db_engine, pool, gateway):
    from app.worker import Worker

    return Worker(
        pool=pool,
        sessionmaker=async_sessionmaker(db_engine, expire_on_commit=False),
        telegram=gateway,
    )


def _listener(worker):
    listener = getattr(worker, "listener", None)
    assert listener is not None, "у воркера нет слушателя Комментатора"
    return listener


async def _setup(db, db_engine, user, recent=None, **kw):
    source = await _commenter(db, user, **kw)
    clock = Clock()
    pool = _pool(clock)
    gateway = ListenerGateway(pool, recent)
    worker = _worker(db_engine, pool, gateway)
    await _listener(worker).reconcile(db)
    return SimpleNamespace(
        source=source, pool=pool, gateway=gateway, worker=worker, clock=clock
    )


def _client(env, user) -> FakeClient:
    entry = env.pool._entries.get(user.id)
    assert entry is not None, "клиент тенанта с Комментатором не подключён"
    return entry.client


def _handler(env, user):
    handlers = _client(env, user).handlers
    assert len(handlers) == 1, f"обработчиков {len(handlers)}, ждали один"
    return handlers[0][0]


async def _jobs(db, kind=KIND) -> list[Job]:
    # Задачи ставит СВОЯ сессия обработчика; populate_existing, а не
    # expire_all: обесцененные объекты посева в async-сессии — это ленивая
    # загрузка (MissingGreenlet)
    return list(
        await db.scalars(
            select(Job)
            .where(Job.kind == kind)
            .order_by(Job.id)
            .execution_options(populate_existing=True)
        )
    )


async def _log_rows(db) -> int:
    return await db.scalar(select(func.count()).select_from(CommentLog))


async def _fire(env, user, event):
    await _handler(env, user)(event)


# --------------------------------------------------------------------------
# Пул: закреплённые клиенты
# --------------------------------------------------------------------------


async def test_a_pinned_client_is_not_swept_or_evicted():
    clock = Clock()
    pool = _pool(clock, limit=1)
    assert hasattr(pool, "pin") and hasattr(pool, "unpin"), "у пула нет закрепления"
    pool.pin(1)
    pinned = await pool.get(1, "s1")
    clock.t += 3600
    assert await pool.sweep_idle() == 0, "щётка выключила закреплённого клиента"
    await pool.get(2, "s2")
    await pool.get(3, "s3")
    assert pinned.connected, "LRU вытеснил закреплённого клиента"
    assert pool._entries.get(1) is not None
    # обычные клиенты живут по-прежнему: лимит 1 — второй вытеснен третьим
    assert 2 not in pool._entries and 3 in pool._entries


async def test_an_unpinned_client_returns_to_the_usual_rules():
    clock = Clock()
    pool = _pool(clock)
    pool.pin(1)
    client = await pool.get(1, "s1")
    pool.unpin(1)
    clock.t += 3600
    assert await pool.sweep_idle() == 1
    assert not client.connected


# --------------------------------------------------------------------------
# Сверка
# --------------------------------------------------------------------------


async def test_an_active_commenter_pins_and_listens(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    assert env.pool.is_pinned(user.id), "клиент тенанта с Комментатором не закреплён"
    client = _client(env, user)
    _, builder = client.handlers[0]
    from telethon import events

    assert isinstance(builder, events.NewMessage), builder
    assert CHAT in list(builder.chats or []), builder.chats
    env.clock.t += 3600
    assert await env.pool.sweep_idle() == 0
    assert client.connected


async def test_a_second_reconcile_does_not_duplicate_the_handler(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    await env.worker.listener.reconcile(db)
    await env.worker.listener.reconcile(db)
    assert len(_client(env, user).handlers) == 1


@pytest.mark.parametrize("how", ["inactive", "paused", "no_channels", "deleted"])
async def test_a_switched_off_commenter_detaches(db, db_engine, user, how):
    env = await _setup(db, db_engine, user)
    client = _client(env, user)
    if how == "inactive":
        env.source.is_active = False
    elif how == "paused":
        settings = await db.scalar(
            select(CommenterSettings).where(
                CommenterSettings.monitor_id == env.source.id
            )
        )
        settings.paused_until = _now() + datetime.timedelta(hours=2)
    elif how == "no_channels":
        for row in await db.scalars(
            select(MonitorChannel).where(MonitorChannel.monitor_id == env.source.id)
        ):
            row.is_active = False
    else:
        for row in await db.scalars(
            select(CommenterSettings).where(
                CommenterSettings.monitor_id == env.source.id
            )
        ):
            await db.delete(row)
        for row in await db.scalars(
            select(MonitorChannel).where(MonitorChannel.monitor_id == env.source.id)
        ):
            await db.delete(row)
        await db.delete(env.source)
    await db.commit()

    await env.worker.listener.reconcile(db)
    assert client.handlers == [], "обработчик не снят"
    assert not env.pool.is_pinned(user.id), "клиент остался закреплённым"


async def test_a_digest_source_does_not_pin(db, db_engine, user):
    await _source(db, user, channels=[("@news", CHAT, 20, "")])
    await _account(db, user)
    pool = _pool()
    worker = _worker(db_engine, pool, ListenerGateway(pool))
    await _listener(worker).reconcile(db)
    assert not pool.is_pinned(user.id)
    assert pool.size() == 0, "сводке постоянный клиент не нужен"


async def test_no_account_no_pin(db, db_engine, user):
    await _commenter(db, user, account=False)
    pool = _pool()
    gateway = ListenerGateway(pool)
    gateway.no_account.add(user.id)
    worker = _worker(db_engine, pool, gateway)
    await _listener(worker).reconcile(db)
    assert not pool.is_pinned(user.id)


async def test_a_broken_tenant_does_not_stop_the_others(db, db_engine, user):
    other = User(email="second@example.com")
    db.add(other)
    await db.commit()
    await _commenter(db, user)
    await _commenter(db, other, public_id="cm-2")
    # id — до сверки: откат упавшего тенанта обесценивает объекты сессии
    other_id = other.id
    pool = _pool()
    gateway = ListenerGateway(pool)
    gateway.broken.add(user.id)
    worker = _worker(db_engine, pool, gateway)
    await _listener(worker).reconcile(db)
    entry = pool._entries.get(other_id)
    assert entry is not None and len(entry.client.handlers) == 1, (
        "упавший клиент одного тенанта сорвал слушателя другого"
    )


# --------------------------------------------------------------------------
# Обработчик
# --------------------------------------------------------------------------


async def test_a_fresh_post_becomes_a_comment_post_job(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    message = _msg(42, minutes=2, text="Биткоин обновил максимум")
    await _fire(env, user, _event(message))
    jobs = await _jobs(db)
    assert len(jobs) == 1, jobs
    job = jobs[0]
    assert job.user_id == user.id and job.status == "pending"
    payload = json.loads(job.payload_json)
    channel = await db.scalar(
        select(MonitorChannel).where(MonitorChannel.monitor_id == env.source.id)
    )
    assert payload["monitor_public_id"] == "cm-1"
    assert payload["channel_id"] == channel.id
    assert payload["chat_id"] == CHAT
    assert payload["post_id"] == 42
    assert payload["text"] == "Биткоин обновил максимум"
    assert payload["channel_username"] == "cryptonews"
    assert datetime.datetime.fromisoformat(payload["post_date"]) == message.date
    assert await _log_rows(db) == 0, "постановка задачи не должна писать журнал"


async def test_the_event_chat_id_may_be_marked(db, db_engine, user):
    """Проверка 15.6 запоминает `entity.id` (голый id канала), а событие
    Telegram несёт помеченный (`-100…`). Это один и тот же канал."""
    env = await _setup(db, db_engine, user, channels=(("@cryptonews", 777),))
    await _fire(env, user, _event(_msg(5, chat=-1000000000777)))
    jobs = await _jobs(db)
    assert len(jobs) == 1
    assert json.loads(jobs[0].payload_json)["chat_id"] == 777


@pytest.mark.parametrize(
    "message",
    [
        pytest.param(_msg(minutes=16), id="older-than-15-min"),
        pytest.param(_msg(fwd=SimpleNamespace(from_id=1)), id="forwarded"),
        pytest.param(_msg(text=""), id="no-text"),
        pytest.param(_msg(text="   "), id="blank-text"),
        pytest.param(_msg(text="Реклама: казино без вложений"), id="stop-word"),
    ],
)
async def test_filtered_posts_are_not_queued(db, db_engine, user, message):
    # 15.27: требование «отсеянный не пишет comment_log» отменено владельцем —
    # пересланный, без текста и со стоп-словом пишут строку `skipped`
    # (test_192). Здесь остаётся то, что не изменилось: в очередь не идут.
    env = await _setup(db, db_engine, user, stop_words="казино\nставки")
    await _fire(env, user, _event(message))
    assert await _jobs(db) == [], "отфильтрованный пост попал в очередь"


async def test_an_old_post_leaves_no_trace(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    await _fire(env, user, _event(_msg(minutes=16)))
    assert await _jobs(db) == []
    assert await _log_rows(db) == 0, "пост старше 15 минут записан в comment_log"


async def test_a_group_message_is_not_a_post(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    message = _msg()
    message.post = False
    event = _event(message)
    event.is_group = True
    await _fire(env, user, event)
    assert await _jobs(db) == []


async def test_a_channel_switched_off_by_the_check_is_ignored(db, db_engine, user):
    env = await _setup(
        db,
        db_engine,
        user,
        channels=(("@cryptonews", CHAT), ("@second", OTHER_CHAT)),
    )
    second = await db.scalar(
        select(MonitorChannel).where(MonitorChannel.chat_id == OTHER_CHAT)
    )
    second.is_active = False
    second.check_status = "not_subscribed"
    await db.commit()
    await env.worker.listener.reconcile(db)
    _, builder = _client(env, user).handlers[0]
    assert OTHER_CHAT not in list(builder.chats or []), "выключенный канал слушается"
    # даже если событие дошло (обработчик ещё старый) — задачи нет
    await _fire(env, user, _event(_msg(chat=OTHER_CHAT)))
    assert await _jobs(db) == []


async def test_one_channel_in_two_commenters_gives_two_jobs(db, db_engine, user):
    first = await _commenter(db, user, public_id="cm-1")
    second = await _commenter(db, user, public_id="cm-2", account=False)
    pool = _pool()
    worker = _worker(db_engine, pool, ListenerGateway(pool))
    await _listener(worker).reconcile(db)
    client = pool._entries[user.id].client
    assert len(client.handlers) == 1, "на один аккаунт — один обработчик"
    await client.handlers[0][0](_event(_msg(7)))
    jobs = await _jobs(db)
    assert sorted(json.loads(j.payload_json)["monitor_public_id"] for j in jobs) == [
        first.public_id,
        second.public_id,
    ]


async def test_a_stop_word_is_per_source(db, db_engine, user):
    await _commenter(db, user, public_id="cm-1", stop_words="казино")
    await _commenter(db, user, public_id="cm-2", account=False)
    pool = _pool()
    worker = _worker(db_engine, pool, ListenerGateway(pool))
    await _listener(worker).reconcile(db)
    client = pool._entries[user.id].client
    await client.handlers[0][0](_event(_msg(7, text="Казино и крипта")))
    jobs = await _jobs(db)
    assert [json.loads(j.payload_json)["monitor_public_id"] for j in jobs] == ["cm-2"]


async def test_a_repeated_event_gives_one_job(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    event = _event(_msg(9))
    await _fire(env, user, event)
    await _fire(env, user, event)
    # и одновременно — Telegram шлёт повтор, пока первый ещё в работе
    await asyncio.gather(_fire(env, user, event), _fire(env, user, event))
    assert len(await _jobs(db)) == 1


async def test_a_post_already_in_comment_log_is_not_queued(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    db.add(
        CommentLog(
            user_id=user.id,
            monitor_id=env.source.id,
            chat_id=CHAT,
            post_id=9,
            status="sent",
        )
    )
    await db.commit()
    await _fire(env, user, _event(_msg(9)))
    assert await _jobs(db) == []


# --------------------------------------------------------------------------
# Догон при подключении
# --------------------------------------------------------------------------


async def test_catch_up_on_connect_queues_only_the_missed_fresh_post(
    db, db_engine, user
):
    recent = {
        CHAT: [
            _msg(13, minutes=1),  # свежий, пропущенный — в очередь
            _msg(12, minutes=3),  # уже в журнале — нет
            _msg(11, minutes=40),  # старый — нет
            _msg(10, minutes=2, fwd=SimpleNamespace(from_id=1)),  # пересланный
        ]
    }
    source = await _commenter(db, user)
    db.add(
        CommentLog(
            user_id=user.id,
            monitor_id=source.id,
            chat_id=CHAT,
            post_id=12,
            status="sent",
        )
    )
    await db.commit()
    pool = _pool()
    gateway = ListenerGateway(pool, recent)
    worker = _worker(db_engine, pool, gateway)
    await _listener(worker).reconcile(db)

    assert gateway.fetches and all(limit <= 5 for _, limit in gateway.fetches)
    jobs = await _jobs(db)
    assert [json.loads(j.payload_json)["post_id"] for j in jobs] == [13]

    # Повторная сверка — не опрос: канал не читается снова, дублей нет
    fetched = len(gateway.fetches)
    await worker.listener.reconcile(db)
    assert len(gateway.fetches) == fetched, "догон превратился в опрос"
    assert len(await _jobs(db)) == 1


async def test_catch_up_does_not_requeue_a_pending_job(db, db_engine, user):
    """Пост уже стоит в очереди (поставлен до перезапуска) — второй не нужен."""
    recent = {CHAT: [_msg(21, minutes=1)]}
    pool = _pool()
    gateway = ListenerGateway(pool, recent)
    await _commenter(db, user)
    worker = _worker(db_engine, pool, gateway)
    await _listener(worker).reconcile(db)
    assert len(await _jobs(db)) == 1
    # «перезапуск»: новый воркер, новый пул — догон снова читает канал
    pool2 = _pool()
    gateway2 = ListenerGateway(pool2, recent)
    worker2 = _worker(db_engine, pool2, gateway2)
    await worker2.listener.reconcile(db)
    assert gateway2.fetches, "после перезапуска догона не было"
    assert len(await _jobs(db)) == 1


async def test_a_reconnected_client_catches_up(db, db_engine, user):
    recent = {CHAT: []}
    env = await _setup(db, db_engine, user, recent=recent)
    client = _client(env, user)
    await client.disconnect()
    recent[CHAT].append(_msg(31, minutes=1))
    await env.worker.listener.reconcile(db)
    assert client.connected, "разорванный закреплённый клиент не переподключён"
    assert [json.loads(j.payload_json)["post_id"] for j in await _jobs(db)] == [31]
    assert len(client.handlers) == 1


# --------------------------------------------------------------------------
# Задача comment_post — дальше её ведёт конвейер 15.8
# --------------------------------------------------------------------------


async def test_the_comment_post_job_goes_into_the_pipeline(db, db_engine, user):
    """До 15.8 здесь проверялась заглушка: задача выполняется, `comment_log`
    не трогается. Заглушку заменил конвейер (тесты — test_176), и прежнее
    утверждение стало бы ложным по замыслу: пост, попавший в конвейер, обязан
    занять строку-ключ «один комментарий на пост». Здесь остаётся стык
    слушателя и конвейера: задача слушателя выполняется и оставляет ровно
    одну строку журнала (у тенанта без ключа модели — с понятной причиной),
    а не падает на формате payload."""
    env = await _setup(db, db_engine, user)
    await _fire(env, user, _event(_msg(50)))
    done = await env.worker.run_jobs(db)
    assert done == 1
    job = (await _jobs(db))[0]
    assert job.status == "done", (job.status, job.error)
    assert await _log_rows(db) == 1, "задача слушателя не дошла до журнала"
    row = (await db.scalars(select(CommentLog))).one()
    assert row.post_id == 50
    assert row.status == "error" and row.error, (row.status, row.error)


# --------------------------------------------------------------------------
# Тревога: больше 100 постоянных клиентов
# --------------------------------------------------------------------------


async def test_too_many_pinned_clients_raise_an_alarm_once(
    db, db_engine, user, caplog, monkeypatch
):
    import app.services.commenter_listener as listener_module

    monkeypatch.setattr(listener_module, "MAX_PINNED_CLIENTS", 1)
    other = User(email="second@example.com")
    db.add(other)
    await db.commit()
    await _commenter(db, user)
    await _commenter(db, other, public_id="cm-2")
    pool = _pool()
    worker = _worker(db_engine, pool, ListenerGateway(pool))
    with caplog.at_level(logging.WARNING):
        await worker.listener.reconcile(db)
        await worker.listener.reconcile(db)
    alarms = [
        r for r in caplog.records if "постоянных клиентов" in r.getMessage().lower()
    ]
    assert len(alarms) == 1, [r.getMessage() for r in caplog.records]
    assert alarms[0].levelno >= logging.ERROR


async def test_the_tick_runs_the_listener(db, db_engine, user):
    """Сверку зовёт тик лидера, а не отдельный цикл."""
    await _commenter(db, user)
    pool = _pool()
    worker = _worker(db_engine, pool, ListenerGateway(pool))
    await worker._default_tick()
    assert pool.is_pinned(user.id)
    assert (await db.scalar(select(Monitor).where(Monitor.public_id == "cm-1"))).id
