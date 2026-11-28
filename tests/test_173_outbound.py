"""Слой исходящих действий (задача 15.4): запись в Telegram от аккаунта тенанта.

До этой задачи аккаунт тенанта только читал. Теперь он пишет — и каждое
сообщение от живого аккаунта несёт риск для самого аккаунта: за второй
комментарий под тем же постом, за поток сообщений и за ссылки Telegram его
ограничивает (`PEER_FLOOD`) или банит в группе. Ограничение аккаунта сбросить
нельзя, поэтому все заслоны стоят ДО вызова Telegram и проверяются здесь без
живого MTProto: клиент — двойник, всё остальное (база, шлюз, лимиты) —
настоящее.

Решения владельца (`docs/PLAN.md`, раздел 19): один комментарий на пост;
суточный лимит у источника (по умолчанию 20) по скользящим 24 часам, ответы
входят в него же; задержка «от–до», можно 0; в тексте нет ссылок, `@` и
телефонов; FloodWait — `retry_after` без повтора; `PEER_FLOOD` — пауза
источника на сутки и тревога владельцу.
"""

import datetime
import importlib
import importlib.util
import random
import re
from pathlib import Path

import pytest
from sqlalchemy import func, select
from telethon import errors

from app.models import (
    CommenterSettings,
    CommentLog,
    Monitor,
    TelegramAccount,
)
from app.services.tg_gateway import TelegramGateway

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[1]

CHANNEL_ID = -1001234
DISCUSSION_ID = -1009876
POST_ID = 42


def _outbound():
    """Модуль слоя — через поиск, а не импорт: в красной фазе тест обязан
    упасть на assert с причиной, а не на ImportError при сборке."""
    spec = importlib.util.find_spec("app.services.outbound")
    assert spec is not None, "нет модуля app/services/outbound.py"
    return importlib.import_module("app.services.outbound")


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _aware(value: datetime.datetime | None) -> datetime.datetime | None:
    # SQLite отдаёт время без зоны, Postgres — с ней
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


# --------------------------------------------------------------------------
# Двойники
# --------------------------------------------------------------------------


class FakeEntity:
    def __init__(self, username: str | None = "chan"):
        self.id = 1234
        self.username = username


class FakeMessage:
    def __init__(self, message_id: int, chat_id: int):
        self.id = message_id
        self.chat_id = chat_id


class FakeClient:
    """Telethon-клиент: записывает каждую попытку записи в Telegram."""

    def __init__(self, *, fail=None, edit_fail=None):
        self.fail = fail
        self.edit_fail = edit_fail
        self.sent: list[dict] = []
        self.edited: list[dict] = []

    async def send_message(self, entity, message, **kwargs):
        self.sent.append({"entity": entity, "text": message, **kwargs})
        if self.fail is not None:
            raise self.fail
        # комментарий лежит В ГРУППЕ обсуждения, а не в канале
        return FakeMessage(500 + len(self.sent), DISCUSSION_ID)

    async def edit_message(self, entity, message=None, text=None, **kwargs):
        self.edited.append(
            {"entity": entity, "message_id": message, "text": text, **kwargs}
        )
        if self.edit_fail is not None:
            raise self.edit_fail
        return FakeMessage(message, DISCUSSION_ID)

    async def get_dialogs(self, limit=None):
        return []


class AlertRecorder:
    def __init__(self):
        self.calls: list[dict] = []

    async def __call__(self, db, user_id, *, key, text, **kwargs):
        self.calls.append({"user_id": user_id, "key": key, "text": text})
        return True


# --------------------------------------------------------------------------
# Посев
# --------------------------------------------------------------------------


async def _setup(db, user, **settings_over):
    source = Monitor(user_id=user.id, title="Комментатор", action_kind="commenter")
    db.add(source)
    await db.commit()
    values = dict(user_id=user.id, monitor_id=source.id)
    values.update(settings_over)
    settings = CommenterSettings(**values)
    account = TelegramAccount(
        user_id=user.id,
        phone="+70000000000",
        session_string_encrypted="x",
        tg_user_id=777,
    )
    db.add_all([settings, account])
    await db.commit()
    return source, settings, account


async def _claim(db, user, source, post_id=POST_ID, **fields):
    out = _outbound()
    return await out.claim_post(
        db,
        user_id=user.id,
        monitor_id=source.id,
        chat_id=CHANNEL_ID,
        post_id=post_id,
        status="awaiting",
        **fields,
    )


async def _publish(db, settings, entry, client, *, text="Хороший разбор", **kw):
    out = _outbound()
    kw.setdefault("alert", AlertRecorder())
    return await out.publish_comment(
        db,
        TelegramGateway(pool=None),
        client,
        settings=settings,
        entry=entry,
        channel=kw.pop("channel", FakeEntity()),
        text=text,
        **kw,
    )


async def _history(db, user, source, *, count, hours_ago, status="sent", start=1000):
    at = _now() - datetime.timedelta(hours=hours_ago)
    for n in range(count):
        db.add(
            CommentLog(
                user_id=user.id,
                monitor_id=source.id,
                kind="comment",
                chat_id=CHANNEL_ID,
                post_id=start + n,
                status=status,
                sent_at=at,
            )
        )
    await db.commit()


# --------------------------------------------------------------------------
# 1 комментарий на пост
# --------------------------------------------------------------------------


async def test_second_claim_on_the_same_post_is_refused_before_telegram(db, user):
    source, _, _ = await _setup(db, user)
    first = await _claim(db, user, source)
    second = await _claim(db, user, source)

    assert first is not None, "первый пост не занят"
    assert second is None, "второй комментарий к тому же посту не отсечён кодом"
    rows = await db.scalar(select(func.count()).select_from(CommentLog))
    assert rows == 1


async def test_a_reply_under_the_same_post_is_not_a_duplicate(db, user):
    source, _, _ = await _setup(db, user)
    parent = await _claim(db, user, source)
    reply = await _claim(db, user, source, kind="reply", parent_id=parent.id)
    assert reply is not None, "ответ под тем же постом законен"


async def test_republishing_a_sent_entry_does_not_call_telegram(db, user):
    source, settings, _ = await _setup(db, user)
    entry = await _claim(db, user, source)
    client = FakeClient()

    first = await _publish(db, settings, entry, client)
    second = await _publish(db, settings, entry, client)

    assert first.ok, first.reason
    assert not second.ok and second.refusal == "duplicate"
    assert len(client.sent) == 1, "второй комментарий ушёл в Telegram"


async def test_an_interrupted_send_is_never_repeated(db, user):
    """Попытка помечена до вызова Telegram: процесс умер посреди отправки —
    исход неизвестен, и повторить значит рискнуть вторым комментарием."""
    source, settings, _ = await _setup(db, user)
    entry = await _claim(db, user, source)
    entry.sent_at = _now() - datetime.timedelta(minutes=1)
    await db.commit()
    client = FakeClient()

    result = await _publish(db, settings, entry, client)

    assert result.refusal == "duplicate"
    assert client.sent == []


# --------------------------------------------------------------------------
# Суточный лимит
# --------------------------------------------------------------------------


async def test_the_21st_comment_of_the_day_does_not_go_out(db, user):
    source, settings, _ = await _setup(db, user, daily_limit=20)
    await _history(db, user, source, count=20, hours_ago=1)
    entry = await _claim(db, user, source)
    client = FakeClient()

    result = await _publish(db, settings, entry, client)

    assert not result.ok and result.refusal == "quota", result
    assert client.sent == [], "сверх лимита ушло в Telegram"
    await db.refresh(entry)
    assert entry.status == "skipped" and entry.skip_reason


async def test_a_row_25_hours_old_does_not_count(db, user):
    source, settings, _ = await _setup(db, user, daily_limit=20)
    await _history(db, user, source, count=19, hours_ago=1)
    await _history(db, user, source, count=5, hours_ago=25, start=2000)
    out = _outbound()

    left = await out.daily_quota_left(
        db, user_id=user.id, monitor_id=source.id, limit=20
    )
    assert left == 1, "строки старше суток съели лимит"

    entry = await _claim(db, user, source)
    result = await _publish(db, settings, entry, FakeClient())
    assert result.ok, result.reason


async def test_only_messages_that_went_out_are_counted(db, user):
    """Ушло в Telegram — sent, replaced, not_replaced (заготовка осталась, но
    висит в группе). Пропуск, отказ, ошибка и ожидание — сообщений нет.
    Ответы входят в тот же лимит; чужой источник — нет."""
    source, _, _ = await _setup(db, user)
    for n, status in enumerate(["replaced", "not_replaced"]):
        await _history(db, user, source, count=1, hours_ago=2, status=status, start=n)
    for n, status in enumerate(["skipped", "rejected", "error", "awaiting"]):
        await _history(
            db, user, source, count=1, hours_ago=2, status=status, start=10 + n
        )
    db.add(
        CommentLog(
            user_id=user.id,
            monitor_id=source.id,
            kind="reply",
            chat_id=CHANNEL_ID,
            post_id=0,
            status="sent",
            sent_at=_now(),
        )
    )
    other = Monitor(user_id=user.id, title="Другой", action_kind="commenter")
    db.add(other)
    await db.commit()
    await _history(db, user, other, count=5, hours_ago=1)
    out = _outbound()

    left = await out.daily_quota_left(
        db, user_id=user.id, monitor_id=source.id, limit=10
    )
    assert left == 7, f"посчитано не то: осталось {left}, ждали 7"


# --------------------------------------------------------------------------
# Содержание: ссылки, @, телефоны
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Подробнее тут https://example.com/a",
        "смотри http://x.org",
        "заходите на www.example.com",
        "наш канал t.me/somechannel",
        "Пишите в telegram.me/joinchat/abc",
        "всё есть на site.ru",
        "магазин shop.example.io/catalog",
        "подробности на сайт.рф",
        "спроси у @durov",
        "звоните +7 999 123-45-67",
        "звоните 8 (999) 123-45-67",
        "номер 89991234567",
        "call +1 555 123 4567",
        "почта name@mail.ru",
    ],
)
async def test_forbidden_content_is_named(text):
    out = _outbound()
    assert out.forbidden_content(text), f"не пойман запрет: {text!r}"


@pytest.mark.parametrize(
    "text",
    [
        "Встреча в 10:30, итоги 2025 года",
        "Напишите на e-mail, если интересно",
        "Рост 3.14% — это т.е. почти ничего, и т.д.",
        "Бюджет 1 000 000 рублей на 2024-2025",
        "Отлично 👍🔥 согласен на 100%",
        "Дата 28.11.2026 в 10.30, пост №5",
        "Node.js и Vue.js — в 2023 2024 годах",
        "Цена 15 000 ₽, скидка 10-15%",
        "Конец.Начало новой мысли",
        "Встретимся @ 10 утра",
    ],
)
async def test_ordinary_text_is_not_flagged(text):
    out = _outbound()
    assert out.forbidden_content(text) is None, f"ложное срабатывание: {text!r}"


async def test_text_with_a_link_is_not_sent(db, user):
    source, settings, _ = await _setup(db, user)
    entry = await _claim(db, user, source)
    client = FakeClient()

    result = await _publish(db, settings, entry, client, text="Читай t.me/chan")

    assert result.refusal == "forbidden_content" and result.reason
    assert client.sent == []
    await db.refresh(entry)
    assert entry.status == "skipped" and entry.skip_reason


async def test_ordinary_text_with_time_and_numbers_goes_out(db, user):
    source, settings, _ = await _setup(db, user)
    entry = await _claim(db, user, source)
    client = FakeClient()

    text = "Встреча в 10:30, итоги 2025 — 3 из 5 👍"
    result = await _publish(db, settings, entry, client, text=text)

    assert result.ok, result.reason
    assert client.sent[0]["text"] == text
    assert client.sent[0]["comment_to"] == POST_ID, "ушло не комментарием к посту"


# --------------------------------------------------------------------------
# PEER_FLOOD, пауза, FloodWait, права
# --------------------------------------------------------------------------


async def test_peer_flood_pauses_the_source_for_a_day_and_alerts(db, user):
    source, settings, _ = await _setup(db, user)
    entry = await _claim(db, user, source)
    alert = AlertRecorder()
    before = _now()

    result = await _publish(
        db,
        settings,
        entry,
        FakeClient(fail=errors.PeerFloodError(request=None)),
        alert=alert,
    )

    assert result.refusal == "peer_flood"
    await db.refresh(settings)
    until = _aware(settings.paused_until)
    assert until is not None, "PEER_FLOOD не поставил паузу"
    assert (
        before + datetime.timedelta(hours=23, minutes=59)
        <= until
        <= _now() + datetime.timedelta(hours=24, minutes=1)
    ), until
    assert settings.pause_reason == "peer_flood"
    assert [c["user_id"] for c in alert.calls] == [user.id], "тревога не ушла"


async def test_a_paused_source_sends_nothing(db, user):
    source, settings, _ = await _setup(
        db,
        user,
        paused_until=_now() + datetime.timedelta(hours=3),
        pause_reason="peer_flood",
    )
    entry = await _claim(db, user, source)
    client = FakeClient()

    result = await _publish(db, settings, entry, client)

    assert result.refusal == "paused"
    assert client.sent == []


async def test_an_expired_pause_does_not_block(db, user):
    source, settings, _ = await _setup(
        db, user, paused_until=_now() - datetime.timedelta(minutes=1)
    )
    entry = await _claim(db, user, source)
    assert (await _publish(db, settings, entry, FakeClient())).ok


async def test_flood_wait_sets_retry_after_without_a_retry(db, user):
    source, settings, account = await _setup(db, user)
    entry = await _claim(db, user, source)
    client = FakeClient(fail=errors.FloodWaitError(request=None, capture=120))

    result = await _publish(db, settings, entry, client)

    assert result.refusal == "flood_wait"
    assert len(client.sent) == 1, "FloodWait повторён сразу"
    await db.refresh(account)
    retry = _aware(account.retry_after)
    assert retry is not None and retry > _now() + datetime.timedelta(seconds=100)
    assert _aware(result.retry_after) == retry
    await db.refresh(entry)
    assert entry.sent_at is None, (
        "FloodWait — сообщение точно не ушло; пост обязан остаться доступным"
    )

    # до срока Telegram не трогается вовсе
    again = await _publish(db, settings, entry, client)
    assert again.refusal == "flood_wait"
    assert len(client.sent) == 1


async def test_a_ban_in_the_group_is_an_error_without_pausing_the_source(db, user):
    source, settings, _ = await _setup(db, user)
    entry = await _claim(db, user, source)
    alert = AlertRecorder()

    result = await _publish(
        db,
        settings,
        entry,
        FakeClient(fail=errors.ChatWriteForbiddenError(request=None)),
        alert=alert,
    )

    assert result.refusal == "telegram_error"
    assert result.reason and "ChatWriteForbidden" not in result.reason, (
        "причина обязана быть понятной человеку, а не именем класса"
    )
    await db.refresh(settings)
    await db.refresh(entry)
    assert settings.paused_until is None, "бан в одной группе остановил источник"
    assert entry.status == "error" and entry.error
    assert alert.calls == []


# --------------------------------------------------------------------------
# Правка, ссылка на комментарий
# --------------------------------------------------------------------------


async def test_the_edit_goes_to_the_discussion_group_by_the_stored_id(db, user):
    source, settings, _ = await _setup(db, user)
    entry = await _claim(db, user, source)
    client = FakeClient()
    out = _outbound()

    sent = await _publish(
        db, settings, entry, client, text="Заготовка", placeholder=True
    )
    assert sent.ok and sent.discussion_chat_id == DISCUSSION_ID
    await db.refresh(entry)
    assert entry.discussion_chat_id == DISCUSSION_ID, "id группы не сохранён"
    assert entry.placeholder_text == "Заготовка"

    edited = await out.edit_comment(
        db,
        TelegramGateway(pool=None),
        client,
        settings=settings,
        entry=entry,
        text="Готовый комментарий",
        alert=AlertRecorder(),
    )

    assert edited.ok, edited.reason
    assert client.edited[0]["entity"] == DISCUSSION_ID, "правка ушла не в группу"
    assert client.edited[0]["message_id"] == sent.message_id
    assert client.edited[0]["text"] == "Готовый комментарий"
    await db.refresh(entry)
    assert entry.status == "replaced" and entry.comment_text == "Готовый комментарий"


async def test_an_edit_with_a_link_is_not_sent(db, user):
    source, settings, _ = await _setup(db, user)
    entry = await _claim(db, user, source)
    client = FakeClient()
    out = _outbound()
    await _publish(db, settings, entry, client, text="Заготовка", placeholder=True)

    edited = await out.edit_comment(
        db,
        TelegramGateway(pool=None),
        client,
        settings=settings,
        entry=entry,
        text="см. www.example.com",
        alert=AlertRecorder(),
    )

    assert edited.refusal == "forbidden_content"
    assert client.edited == []
    await db.refresh(entry)
    assert entry.status == "not_replaced", "заготовка осталась — так и записано"


async def test_comment_link_for_public_and_private_channels(db, user):
    out = _outbound()
    assert (
        out.comment_link("chan", POST_ID, 501)
        == f"https://t.me/chan/{POST_ID}?comment=501"
    )
    assert out.comment_link(None, POST_ID, 501) == "", "приватный канал — пусто"

    source, settings, _ = await _setup(db, user)
    public = await _publish(db, settings, await _claim(db, user, source), FakeClient())
    assert (
        public.comment_url == f"https://t.me/chan/{POST_ID}?comment={public.message_id}"
    )

    private = await _publish(
        db,
        settings,
        await _claim(db, user, source, post_id=POST_ID + 1),
        FakeClient(),
        channel=FakeEntity(username=None),
    )
    assert private.ok and private.comment_url == ""


# --------------------------------------------------------------------------
# Задержка и тайм-аут
# --------------------------------------------------------------------------


async def test_delay_lies_within_the_range_and_zero_means_zero():
    out = _outbound()
    rng = random.Random(7)
    spread = CommenterSettings(delay_min_seconds=2, delay_max_seconds=8)
    picks = [out.pick_delay(spread, rng=rng) for _ in range(200)]
    assert all(2 <= p <= 8 for p in picks), (min(picks), max(picks))
    assert max(picks) - min(picks) > 3, "задержка не случайная"

    zero = CommenterSettings(delay_min_seconds=0, delay_max_seconds=0)
    assert out.pick_delay(zero) == 0


async def test_send_timeout_matches_the_worker():
    out = _outbound()
    worker = importlib.import_module("app.worker")
    assert out.SEND_TIMEOUT == worker.TELEGRAM_TIMEOUT


# --------------------------------------------------------------------------
# Ревизия 0025
# --------------------------------------------------------------------------


async def test_revision_0025_only_adds_the_discussion_chat_column():
    found = sorted((ROOT / "alembic" / "versions").glob("0025_*.py"))
    assert found, "нет ревизии 0025 с comment_log.discussion_chat_id"
    source = found[0].read_text(encoding="utf-8")
    assert 'down_revision = "0024_' in source, "0025 не продолжает 0024"
    assert "discussion_chat_id" in source
    assert not re.search(r"drop_column|drop_table|alter_column", source), (
        "ревизия не только расширяет схему"
    )
    assert "raise" in source.split("def downgrade")[1], "downgrade не бросает"
    assert "discussion_chat_id" in CommentLog.__table__.c
