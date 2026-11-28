"""Проверка канала Комментатора при добавлении (задача 15.6).

Комментатор пишет под постом канала от аккаунта человека. Канал для этого
годен при трёх условиях, и каждое — отдельная причина молчания:

1. **у канала есть группа обсуждения** (`linked_chat_id`) — иначе
   комментировать негде;
2. **аккаунт подписан на канал** — без подписки push-обновления о новых
   постах не приходят, слушатель (15.7) их не увидит;
3. **аккаунт может писать в группе** — нет запрета прав, а группа, которая
   пускает писать только участников (`join_to_send`), уже вступлена.

Решение владельца: аккаунт САМ ни во что не вступает и не подписывается —
это делает человек. Продукт только проверяет и называет причину словами.

Решение среды: `web` не ходит в Telegram (живой клиент только у воркера,
иначе `AUTH_KEY_DUPLICATED`). Поэтому канал не отклоняется при добавлении, а
сохраняется ВЫКЛЮЧЕННЫМ, и проверка уходит воркеру очередью. Прошла — канал
включается; нет — остаётся выключенным с причиной на плашке. Включить его
руками в обход проверки нельзя.

«Сводка» ничего из этого не видит: её добавление каналов не меняется.
"""

import json
from types import SimpleNamespace

import pytest
from conftest import act_as
from sqlalchemy import select
from test_58_worker_body import _worker
from test_112_map_reduce import _post, _source
from test_139_source_check import CheckGateway, Entity, _badge, _channels

from app.models import Job, MonitorChannel, TelegramAccount

pytestmark = pytest.mark.asyncio

CHANNEL = Entity(-1001, title="Крипто-новости", username="cryptonews", broadcast=True)
OTHER = Entity(-1002, title="Второй канал", username="second", broadcast=True)


def _status(**over):
    """Факты об обсуждении — то, что шлюз достаёт из Telegram."""
    fields = {
        "linked_chat_id": -2001,
        "subscribed": True,
        "group_title": "Крипто-чат",
        "in_group": True,
        "join_to_send": False,
        "write_banned": False,
    }
    fields.update(over)
    return SimpleNamespace(**fields)


class CommenterGateway(CheckGateway):
    """Двойник шлюза с проверкой обсуждения: у каждого канала своя судьба."""

    def __init__(self, resolves, discussions, **kw):
        super().__init__(resolves, **kw)
        self.discussions = discussions
        self.asked: list = []

    async def discussion_status(self, client, entity):
        self.asked.append(entity.id)
        outcome = self.discussions[entity.id]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def _commenter(db, user, targets=("@cryptonews",), *, active=False):
    source = await _source(
        db,
        user,
        channels=[(t, None, 20, "") for t in targets],
        action_kind="commenter",
    )
    for row in (await _channels(db, source)).values():
        row.is_active = active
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
    return source


async def _check(db, source, discussion, resolves=None):
    telegram = CommenterGateway(
        resolves or {"@cryptonews": CHANNEL}, {CHANNEL.id: discussion}
    )
    await _worker(db, telegram=telegram).check_source(db, source)
    row = (await _channels(db, source))["@cryptonews"]
    await db.refresh(row)
    return row, telegram


# --------------------------------------------------------------------------
# Три условия — три разные причины
# --------------------------------------------------------------------------


async def test_a_channel_without_discussion_is_refused_with_a_reason(db, user):
    source = await _commenter(db, user)
    row, _ = await _check(db, source, _status(linked_chat_id=None))
    assert row.check_status == "no_discussion", row.check_status
    assert "выключены комментарии" in (row.check_detail or ""), row.check_detail
    assert row.is_active is False, "канал без обсуждения включён"


async def test_an_unsubscribed_account_is_told_to_subscribe(db, user):
    source = await _commenter(db, user)
    row, _ = await _check(db, source, _status(subscribed=False))
    assert row.check_status == "not_subscribed", row.check_status
    detail = row.check_detail or ""
    assert "Подпишитесь на канал" in detail, detail
    assert "@owner_acc" in detail, (
        f"не назван аккаунт, с которого подписаться: {detail}"
    )
    assert row.is_active is False


async def test_a_write_ban_in_the_group_is_named(db, user):
    source = await _commenter(db, user)
    row, _ = await _check(db, source, _status(write_banned=True))
    assert row.check_status == "cant_write", row.check_status
    assert "запрещено писать" in (row.check_detail or ""), row.check_detail
    assert row.is_active is False


async def test_a_members_only_group_asks_to_join(db, user):
    source = await _commenter(db, user)
    row, _ = await _check(db, source, _status(in_group=False, join_to_send=True))
    assert row.check_status == "not_in_group", row.check_status
    assert "Вступите в группу" in (row.check_detail or ""), row.check_detail
    assert "Крипто-чат" in (row.check_detail or ""), "группа не названа"
    assert row.is_active is False


async def test_the_three_refusals_have_three_different_reasons(db, user):
    details = set()
    cases = ({"linked_chat_id": 0}, {"subscribed": False}, {"write_banned": True})
    for index, over in enumerate(cases):
        source = await _source(
            db,
            user,
            channels=[("@cryptonews", None, 20, "")],
            action_kind="commenter",
            public_id=f"src-{index}",
        )
        telegram = CommenterGateway(
            {"@cryptonews": CHANNEL}, {CHANNEL.id: _status(**over)}
        )
        await _worker(db, telegram=telegram).check_source(db, source)
        row = (await _channels(db, source))["@cryptonews"]
        details.add((row.check_status, row.check_detail))
    assert len({status for status, _ in details}) == 3, details
    assert len({detail for _, detail in details}) == 3, details


# --------------------------------------------------------------------------
# Успех включает канал; отказ одного не роняет остальных
# --------------------------------------------------------------------------


async def test_a_passed_check_switches_the_channel_on(db, user):
    source = await _commenter(db, user)
    row, telegram = await _check(db, source, _status())
    assert row.check_status == "ok", (row.check_status, row.check_detail)
    assert row.is_active is True, "прошедший проверку канал не включён"
    assert row.chat_id == CHANNEL.id, "разрешённый канал не запомнен"
    assert telegram.fetched == [], (
        "Комментатору проба чтения истории не нужна — он живёт от новых постов"
    )


async def test_an_open_group_needs_no_joining(db, user):
    """`join_to_send=False`: писать в группу можно и без вступления."""
    source = await _commenter(db, user)
    row, _ = await _check(db, source, _status(in_group=False, join_to_send=False))
    assert row.check_status == "ok", (row.check_status, row.check_detail)
    assert row.is_active is True


async def test_a_failing_condition_switches_an_active_channel_off(db, user):
    """Отписался — канал больше не работает, и это видно, а не молчит."""
    source = await _commenter(db, user, active=True)
    row, _ = await _check(db, source, _status(subscribed=False))
    assert row.is_active is False, "канал без подписки остался включённым"


async def test_a_deliberately_switched_off_channel_stays_off(db, user):
    """Канал, выключенный человеком после успешной проверки, повторная
    проверка не включает: включать — его решение, а не проверки."""
    source = await _commenter(db, user)
    row = (await _channels(db, source))["@cryptonews"]
    row.check_status = "ok"
    await db.commit()
    row, _ = await _check(db, source, _status())
    assert row.is_active is False, "проверка включила канал, выключенный человеком"


async def test_one_broken_channel_does_not_stop_the_others(db, user):
    source = await _commenter(db, user, targets=("@cryptonews", "@second"))
    telegram = CommenterGateway(
        {"@cryptonews": CHANNEL, "@second": OTHER},
        {CHANNEL.id: RuntimeError("сеть упала"), OTHER.id: _status()},
    )
    await _worker(db, telegram=telegram).check_source(db, source)
    rows = await _channels(db, source)
    for row in rows.values():
        await db.refresh(row)
    assert rows["@cryptonews"].check_status == "error", rows["@cryptonews"].check_status
    assert "сеть упала" in (rows["@cryptonews"].check_detail or "")
    assert rows["@second"].check_status == "ok", rows["@second"].check_detail
    assert rows["@second"].is_active is True


async def test_a_non_channel_address_is_refused(db, user):
    """Комментируют посты КАНАЛА: группа или человек по адресу — не он."""
    group = Entity(-1003, title="Болталка", username="chat", megagroup=True)
    source = await _commenter(db, user, targets=("@chat",))
    telegram = CommenterGateway({"@chat": group}, {})
    await _worker(db, telegram=telegram).check_source(db, source)
    row = (await _channels(db, source))["@chat"]
    assert row.check_status == "not_channel", row.check_status
    assert telegram.asked == [], "обсуждение спрошено у того, что не канал"


async def test_a_digest_check_is_unchanged(db, user):
    """Сводке три условия не нужны: она читает историю, а не пишет."""
    source = await _source(db, user, channels=[("@cryptonews", None, 20, "искать")])
    telegram = CommenterGateway(
        {"@cryptonews": CHANNEL}, {}, posts={CHANNEL.id: [_post(11)]}
    )
    await _worker(db, telegram=telegram).check_source(db, source)
    row = (await _channels(db, source))["@cryptonews"]
    assert row.check_status == "ok", row.check_detail
    assert telegram.asked == [], "у канала Сводки спрошено обсуждение"
    assert telegram.fetched == [CHANNEL.id], "проба чтения Сводки пропала"


# --------------------------------------------------------------------------
# Шлюз: какие поля Telethon что значат
# --------------------------------------------------------------------------


def _tl_channel(chat_id, **flags):
    from telethon.tl import types

    return types.Channel(
        id=abs(chat_id),
        title=flags.pop("title", "чат"),
        photo=types.ChatPhotoEmpty(),
        date=None,
        access_hash=1,
        **flags,
    )


class _FakeClient:
    def __init__(self, result):
        self.result = result
        self.requests: list = []

    async def __call__(self, request):
        self.requests.append(request)
        return self.result


def _full(linked, chats):
    return SimpleNamespace(
        full_chat=SimpleNamespace(linked_chat_id=linked), chats=chats, users=[]
    )


@pytest.mark.parametrize(
    "linked, channel_flags, group_flags, expected",
    [
        (None, {}, None, {"linked_chat_id": None}),
        (2001, {"left": True}, {}, {"subscribed": False}),
        (2001, {}, {}, {"subscribed": True, "in_group": True, "write_banned": False}),
        (
            2001,
            {},
            {"left": True, "join_to_send": True},
            {"in_group": False, "join_to_send": True},
        ),
        (2001, {}, {"left": True}, {"in_group": False, "join_to_send": False}),
        (2001, {}, {"banned_rights": "self"}, {"write_banned": True}),
        (2001, {}, {"default_banned_rights": "all"}, {"write_banned": True}),
        (
            2001,
            {},
            {"default_banned_rights": "all", "admin_rights": "admin"},
            {"write_banned": False},
        ),
    ],
)
async def test_the_gateway_reads_the_discussion_from_telethon_fields(
    linked, channel_flags, group_flags, expected
):
    from telethon.tl import functions, types

    from app.services.tg_gateway import TelegramGateway

    gateway = TelegramGateway(pool=None)
    assert hasattr(gateway, "discussion_status"), "у шлюза нет проверки обсуждения"

    def _rights(value):
        if value == "admin":
            return types.ChatAdminRights(post_messages=True)
        return types.ChatBannedRights(until_date=None, send_messages=True)

    group_flags = dict(group_flags or {})
    for key in ("banned_rights", "default_banned_rights", "admin_rights"):
        if key in group_flags:
            group_flags[key] = _rights(group_flags[key])

    channel = _tl_channel(1001, broadcast=True, **channel_flags)
    chats = [channel]
    if linked:
        chats.append(
            _tl_channel(linked, megagroup=True, title="Крипто-чат", **group_flags)
        )
    client = _FakeClient(_full(linked, chats))

    status = await gateway.discussion_status(client, channel)

    assert isinstance(client.requests[0], functions.channels.GetFullChannelRequest)
    for key, value in expected.items():
        assert getattr(status, key) == value, (key, status)


# --------------------------------------------------------------------------
# API: выключенное сохранение, очередь, ручное включение, способ публикации
# --------------------------------------------------------------------------


async def _api_source(client, kind):
    created = await client.post(
        "/api/sources", json={"title": "Источник", "action_kind": kind}
    )
    assert created.status_code == 201, created.text
    return created.json()["public_id"]


async def _add(client, public_id, **body):
    return await client.post(
        f"/api/sources/{public_id}/channels",
        json={"chat_target": "@cryptonews", **body},
    )


async def _check_jobs(db):
    return list(await db.scalars(select(Job).where(Job.kind == "check_source")))


async def test_a_commenter_channel_is_saved_off_and_queues_a_check(
    anon_client, db, user
):
    await act_as(anon_client, db, user)
    public_id = await _api_source(anon_client, "commenter")
    added = await _add(anon_client, public_id)
    assert added.status_code == 201, added.text
    card = added.json()
    assert card["is_active"] is False, "канал Комментатора включён до проверки"
    assert card.get("publish_way") == "ready", card
    assert card.get("placeholder_text") == "", card

    jobs = await _check_jobs(db)
    assert len(jobs) == 1, f"проверка не поставлена в очередь: {jobs}"
    assert json.loads(jobs[0].payload_json)["monitor_public_id"] == public_id
    assert jobs[0].user_id == user.id


async def test_a_commenter_channel_cannot_be_switched_on_unchecked(
    anon_client, db, user
):
    await act_as(anon_client, db, user)
    public_id = await _api_source(anon_client, "commenter")
    channel_id = (await _add(anon_client, public_id)).json()["channel_id"]
    url = f"/api/sources/{public_id}/channels/{channel_id}"

    refused = await anon_client.patch(url, json={"is_active": True})
    assert refused.status_code == 400, refused.text
    assert "проверк" in refused.json()["detail"].lower(), refused.json()

    row = await db.get(MonitorChannel, channel_id)
    row.check_status = "not_subscribed"
    row.check_detail = "Подпишитесь на канал с аккаунта @owner_acc"
    await db.commit()
    refused = await anon_client.patch(url, json={"is_active": True})
    assert refused.status_code == 400, refused.text
    assert "Подпишитесь" in refused.json()["detail"], "причина отказа не названа"

    row.check_status = "ok"
    await db.commit()
    allowed = await anon_client.patch(url, json={"is_active": True})
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["is_active"] is True


async def test_placeholder_without_text_is_refused(anon_client, db, user):
    await act_as(anon_client, db, user)
    public_id = await _api_source(anon_client, "commenter")
    added = await _add(anon_client, public_id, publish_way="placeholder")
    assert added.status_code == 400, added.text
    blank = await _add(
        anon_client, public_id, publish_way="placeholder", placeholder_text="   "
    )
    assert blank.status_code == 400, blank.text


async def test_a_placeholder_with_a_link_is_refused_with_the_reason(
    anon_client, db, user
):
    await act_as(anon_client, db, user)
    public_id = await _api_source(anon_client, "commenter")
    added = await _add(
        anon_client,
        public_id,
        publish_way="placeholder",
        placeholder_text="Подробнее на t.me/spam",
    )
    assert added.status_code == 400, added.text
    assert "ссылка" in added.json()["detail"], added.json()


async def test_a_clean_placeholder_is_saved_and_shown(anon_client, db, user):
    await act_as(anon_client, db, user)
    public_id = await _api_source(anon_client, "commenter")
    added = await _add(
        anon_client, public_id, publish_way="placeholder", placeholder_text="Читаю…"
    )
    assert added.status_code == 201, added.text
    assert added.json().get("publish_way") == "placeholder", added.json()
    assert added.json()["placeholder_text"] == "Читаю…"

    channel_id = added.json()["channel_id"]
    url = f"/api/sources/{public_id}/channels/{channel_id}"
    cleared = await anon_client.patch(url, json={"placeholder_text": ""})
    assert cleared.status_code == 400, "заготовку стёрли правкой при способе Б"
    linked = await anon_client.patch(url, json={"placeholder_text": "пишите @me"})
    assert linked.status_code == 400, linked.text
    back = await anon_client.patch(url, json={"publish_way": "ready"})
    assert back.status_code == 200, back.text
    assert back.json().get("publish_way") == "ready"


async def test_publish_fields_on_a_digest_are_refused(anon_client, db, user):
    await act_as(anon_client, db, user)
    public_id = await _api_source(anon_client, "digest")
    way = await _add(anon_client, public_id, publish_way="ready")
    assert way.status_code == 400, (
        f"поле Комментатора у Сводки принято молча: {way.text}"
    )
    text = await _add(anon_client, public_id, placeholder_text="x")
    assert text.status_code == 400, text.text

    channel_id = (await _add(anon_client, public_id)).json()["channel_id"]
    patched = await anon_client.patch(
        f"/api/sources/{public_id}/channels/{channel_id}",
        json={"publish_way": "placeholder"},
    )
    assert patched.status_code == 400, patched.text


async def test_digest_channels_are_added_as_before(anon_client, db, user):
    await act_as(anon_client, db, user)
    public_id = await _api_source(anon_client, "digest")
    added = await _add(anon_client, public_id)
    assert added.status_code == 201, added.text
    assert added.json()["is_active"] is True, "канал Сводки выключен при добавлении"
    assert await _check_jobs(db) == [], "у Сводки при добавлении поставлена проверка"

    channel_id = added.json()["channel_id"]
    off = await anon_client.patch(
        f"/api/sources/{public_id}/channels/{channel_id}", json={"is_active": False}
    )
    on = await anon_client.patch(
        f"/api/sources/{public_id}/channels/{channel_id}", json={"is_active": True}
    )
    assert off.status_code == on.status_code == 200, (off.text, on.text)


async def test_a_foreign_commenter_channel_is_404(anon_client, db, user):
    from app.models import User

    stranger = User(email="stranger@example.com")
    db.add(stranger)
    await db.commit()
    await act_as(anon_client, db, user)
    public_id = await _api_source(anon_client, "commenter")
    await act_as(anon_client, db, stranger)
    added = await _add(anon_client, public_id, publish_way="placeholder")
    assert added.status_code == 404, added.text


# --------------------------------------------------------------------------
# Плашка: причина видна в значке проверки
# --------------------------------------------------------------------------


def test_the_badge_shows_a_commenter_refusal_as_bad_with_its_reason():
    for status in ("no_discussion", "not_subscribed", "not_in_group", "cant_write"):
        badge = json.loads(
            _badge(f'{{check_status: "{status}", check_detail: "причина {status}"}}')
        )
        assert badge["cls"] == "check-dot-bad", (status, badge)
        assert badge["title"] == f"причина {status}", (status, badge)
