"""15.28: история черновиков Комментатора.

Факт с прода (2026-12-05): «Изменить» и «=» в боте перезатирали
`comment_log.comment_text` — исходный черновик модели, указания владельца,
факт ручного текста и число кругов терялись; полного текста поста не было.
Решения владельца (`docs/PLAN.md`, раздел 19, «Разбор ошибок модели»):

- ревизия 0032 (expand): `comment_log` + `post_text`, `original_draft`,
  `sent_text`, `edits_count`, `final_source`; таблица `comment_drafts` —
  версия на каждом шаге (`model` → `rewrite` с указанием → `owner`);
- `original_draft` пишется один раз и после правок не меняется;
- успешная отправка (авто и «Отправить», комментарий и ответ, замена
  заготовки) пишет `sent_text` и `final_source` (`model` / `edited` / `owner`);
- таблица — в удалении аккаунта, выгрузке и автоочистке.

Стенды — из test_176/178/179: настоящие очередь, конвейер, бот и слой 15.4,
двойники Telegram, Bot API и модели.
"""

from __future__ import annotations

import ast
import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from test_176_commenter_pipeline import (
    PLACEHOLDER,
    WRITTEN,
    Writer,
    _enqueue,
    _harness,
    _one,
    _run,
    _seed,
    _uid,
)
from test_178_commenter_bot import (
    OWNER,
    REWRITTEN,
    _awaiting,
    _bot,
    _callback,
    _connect,
    _post,
    _public,
    _text,
)
from test_179_commenter_replies import (
    HUMAN_TEXT,
    REPLY,
    _human,
    _replies,
    _setup,
)

from app import models
from app.models import CommentLog

ROOT = Path(__file__).resolve().parents[1]
POST_TEXT = "Пост о сроках"  # текст поста из _enqueue
INSTRUCTION = "короче и закончи вопросом про тесты"
OWNER_TEXT = "Ровно так и отправь."


def _drafts_model():
    model = getattr(models, "CommentDraft", None)
    assert model is not None, "нет модели CommentDraft (таблица comment_drafts)"
    return model


async def _drafts(db, entry_id: int) -> list:
    model = _drafts_model()
    db.expire_all()
    return list(
        await db.scalars(
            select(model).where(model.entry_id == entry_id).order_by(model.n)
        )
    )


def _shape(drafts) -> list[tuple]:
    return [(d.n, d.source, d.instruction, d.text) for d in drafts]


# --------------------------------------------------------------------------
# Схема
# --------------------------------------------------------------------------


def test_revision_0032_only_expands():
    versions = sorted((ROOT / "alembic" / "versions").glob("0032_*.py"))
    assert versions, "нет ревизии 0032"
    text = versions[0].read_text("utf-8")
    assert "comment_drafts" in text and "create_table" in text
    for column in ("post_text", "original_draft", "sent_text", "edits_count"):
        assert column in text, f"ревизия не добавляет {column}"
    assert "final_source" in text
    assert "drop_column" not in text and "drop_table" not in text
    assert 'server_default="0"' in text or "server_default='0'" in text, (
        "edits_count без server_default: старый код вставляет строки без поля"
    )
    assert "CASCADE" in text, "версии не уходят вместе со строкой журнала"
    tree = ast.parse(text)
    down = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "downgrade"
    )
    assert any(isinstance(n, ast.Raise) for n in ast.walk(down))


def test_model_knows_the_new_fields_and_sources():
    columns = CommentLog.__table__.columns
    for name in ("post_text", "original_draft", "sent_text", "final_source"):
        assert name in columns, f"у comment_log нет {name}"
        assert columns[name].nullable
    assert "edits_count" in columns and not columns["edits_count"].nullable
    drafts = _drafts_model().__table__
    assert not drafts.c.user_id.nullable and drafts.c.user_id.index
    assert drafts.c.entry_id.index
    fk = next(iter(drafts.c.entry_id.foreign_keys))
    assert fk.column.table.name == "comment_log" and fk.ondelete == "CASCADE"
    assert tuple(getattr(models, "DRAFT_SOURCES", ())) == ("model", "rewrite", "owner")
    assert tuple(getattr(models, "FINAL_SOURCES", ())) == ("model", "edited", "owner")


# --------------------------------------------------------------------------
# Конвейер: авто, способы А и Б
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_way_a_keeps_post_draft_and_what_was_sent(db, db_engine, user):
    source, channel, _ = await _seed(db, user)
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)

    await _run(h, db, Writer())

    entry = await _one(db, user)
    assert entry.status == "sent", (entry.status, entry.error)
    assert entry.post_text == POST_TEXT, "полный текст поста не сохранён"
    assert entry.original_draft == WRITTEN
    assert entry.sent_text == WRITTEN
    assert entry.final_source == "model"
    assert entry.edits_count == 0
    drafts = await _drafts(db, entry.id)
    assert _shape(drafts) == [(1, "model", None, WRITTEN)]
    assert drafts[0].model and drafts[0].provider == "openrouter"
    assert drafts[0].tokens == 100
    assert drafts[0].user_id == _uid(user)


@pytest.mark.asyncio
async def test_auto_way_b_replacement_writes_sent_text(db, db_engine, user):
    source, channel, _ = await _seed(db, user, way="placeholder")
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)

    await _run(h, db, Writer())

    entry = await _one(db, user)
    assert entry.status == "replaced", (entry.status, entry.error)
    assert entry.placeholder_text == PLACEHOLDER
    assert entry.original_draft == WRITTEN
    assert entry.sent_text == WRITTEN, "заготовка — не итог: итог — замена"
    assert entry.final_source == "model"
    assert _shape(await _drafts(db, entry.id)) == [(1, "model", None, WRITTEN)]


# --------------------------------------------------------------------------
# Бот: «Изменить» и «=»
# --------------------------------------------------------------------------


async def _edit(raw_client, flow, entry_id: int, text: str, db) -> None:
    await _post(raw_client, flow, _callback(entry_id, "edit"))
    await flow.run(db)
    await _post(raw_client, flow, _text(text))
    await flow.run(db)


@pytest.mark.asyncio
async def test_every_step_is_a_version_and_the_original_survives(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(
        db, db_engine, monkeypatch, user, answers=(f'{{"comment": "{REWRITTEN}"}}',)
    )
    first = await _one(db, user)
    assert first.post_text == POST_TEXT
    assert first.original_draft == WRITTEN
    assert first.sent_text is None, "до отправки итога нет"

    await _edit(raw_client, flow, entry.id, INSTRUCTION, db)
    await _edit(raw_client, flow, entry.id, "=" + OWNER_TEXT, db)

    row = await _one(db, user)
    assert row.comment_text == OWNER_TEXT, "текущий черновик — последняя версия"
    assert row.original_draft == WRITTEN, "исходный черновик модели перезаписан"
    assert row.edits_count == 2
    assert row.status == "awaiting"
    drafts = await _drafts(db, entry.id)
    assert _shape(drafts) == [
        (1, "model", None, WRITTEN),
        (2, "rewrite", INSTRUCTION, REWRITTEN),
        (3, "owner", None, OWNER_TEXT),
    ]
    assert drafts[1].tokens == 100 and drafts[1].model, "у правки модели нет модели"
    assert drafts[2].tokens == 0 and drafts[2].model is None

    await _post(raw_client, flow, _callback(entry.id, "send"))
    await flow.run(db)

    done = await _one(db, user)
    assert done.status == "sent", (done.status, done.error)
    assert done.sent_text == OWNER_TEXT
    assert done.final_source == "owner"
    assert done.original_draft == WRITTEN


@pytest.mark.asyncio
async def test_sent_after_model_rewrite_is_edited(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(
        db, db_engine, monkeypatch, user, answers=(f'{{"comment": "{REWRITTEN}"}}',)
    )
    await _edit(raw_client, flow, entry.id, INSTRUCTION, db)

    await _post(raw_client, flow, _callback(entry.id, "send"))
    await flow.run(db)

    done = await _one(db, user)
    assert done.status == "sent", (done.status, done.error)
    assert done.sent_text == REWRITTEN
    assert done.final_source == "edited"
    assert done.edits_count == 1


@pytest.mark.asyncio
async def test_sent_without_edits_from_the_bot_is_model(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)

    await _post(raw_client, flow, _callback(entry.id, "send"))
    await flow.run(db)

    done = await _one(db, user)
    assert done.sent_text == WRITTEN
    assert done.final_source == "model"
    assert done.edits_count == 0


@pytest.mark.asyncio
async def test_refused_edit_is_not_a_version(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)

    await _edit(raw_client, flow, entry.id, "=Подробности на https://example.com", db)

    row = await _one(db, user)
    assert row.edits_count == 0
    assert _shape(await _drafts(db, entry.id)) == [(1, "model", None, WRITTEN)]


# --------------------------------------------------------------------------
# Ответы на ответы
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reply_in_auto_mode_has_its_first_version(db, db_engine, user):
    env = await _setup(db, db_engine, user)
    await env.fire(_human())
    await env.run(db)

    row = (await _replies(db, user))[0]
    assert row.status == "sent", (row.status, row.error)
    assert row.reply_to_text == HUMAN_TEXT
    assert row.post_text is None, "у ответа текст реплики уже в reply_to_text"
    assert row.original_draft == REPLY
    assert row.sent_text == REPLY
    assert row.final_source == "model"
    assert _shape(await _drafts(db, row.id)) == [(1, "model", None, REPLY)]


@pytest.mark.asyncio
async def test_reply_sent_with_owner_text_is_owner(
    raw_client, db, db_engine, user, monkeypatch
):
    bot = _bot(monkeypatch)
    _public(monkeypatch)
    env = await _setup(db, db_engine, user, mode="approve")
    path, secret = await _connect(db, user, bot)
    await env.fire(_human())
    await env.run(db)
    row_id = (await _replies(db, user))[0].id
    flow = SimpleNamespace(path=path, secret=secret)

    await _post(raw_client, flow, _callback(row_id, "edit", sender=OWNER))
    await env.run(db)
    await _post(raw_client, flow, _text("=" + OWNER_TEXT))
    await env.run(db)
    await _post(raw_client, flow, _callback(row_id, "send", sender=OWNER))
    await env.run(db)

    done = (await _replies(db, user))[0]
    assert done.status == "sent", (done.status, done.error)
    assert done.original_draft == REPLY
    assert done.sent_text == OWNER_TEXT
    assert done.final_source == "owner"
    assert done.edits_count == 1
    assert _shape(await _drafts(db, row_id)) == [
        (1, "model", None, REPLY),
        (2, "owner", None, OWNER_TEXT),
    ]


# --------------------------------------------------------------------------
# Удаление аккаунта, выгрузка, автоочистка
# --------------------------------------------------------------------------


def test_account_deletion_removes_drafts_before_the_journal():
    from app.services.account import TENANT_TABLES

    model = _drafts_model()
    assert model in TENANT_TABLES, "версии черновиков переживут удаление аккаунта"
    assert TENANT_TABLES.index(model) < TENANT_TABLES.index(CommentLog), (
        "версии ссылаются на журнал — удаляются раньше него"
    )


async def _entry_with_versions(db, user, *, days_old=0, status="sent"):
    # красный — на assert, а не на TypeError конструктора (протокол CDD)
    assert "original_draft" in CommentLog.__table__.columns, "нет полей 15.28"
    created = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        days=days_old
    )
    entry = CommentLog(
        user_id=_uid(user),
        chat_id=-100555,
        post_id=7,
        status=status,
        post_text="Текст поста",
        original_draft="Черновик модели",
        comment_text="Итог",
        sent_text="Итог",
        edits_count=1,
        final_source="owner",
        created_at=created,
    )
    db.add(entry)
    await db.commit()
    model = _drafts_model()
    db.add_all(
        [
            model(
                user_id=_uid(user),
                entry_id=entry.id,
                n=1,
                source="model",
                text="Черновик модели",
                created_at=created,
            ),
            model(
                user_id=_uid(user),
                entry_id=entry.id,
                n=2,
                source="owner",
                text="Итог",
                created_at=created,
            ),
        ]
    )
    await db.commit()
    return entry.id


@pytest.mark.asyncio
async def test_export_carries_versions_and_new_fields(db, user):
    from app.services.account import export_account

    await _entry_with_versions(db, user)

    data = await export_account(db, user)

    comment = data["comments"][0]
    assert comment["post_text"] == "Текст поста"
    assert comment["original_draft"] == "Черновик модели"
    assert comment["sent_text"] == "Итог"
    assert comment["edits_count"] == 1
    assert comment["final_source"] == "owner"
    assert [(d["n"], d["source"], d["text"]) for d in comment["drafts"]] == [
        (1, "model", "Черновик модели"),
        (2, "owner", "Итог"),
    ]


@pytest.mark.asyncio
async def test_cleanup_wipes_old_texts_and_versions(db, user):
    from app.services.cleanup import purge_older_than

    old = await _entry_with_versions(db, user, days_old=40)
    fresh = await _entry_with_versions(db, user, days_old=0)

    await purge_older_than(db, _uid(user), 30)

    db.expire_all()
    row = await db.get(CommentLog, old)
    assert row is not None, "строка журнала — ключ «уже писали», она остаётся"
    assert row.post_text is None and row.original_draft is None
    assert row.sent_text is None
    assert await _drafts(db, old) == [], "старые версии черновиков не стёрты"
    assert len(await _drafts(db, fresh)) == 2, "свежие версии тронуты"
    kept = await db.get(CommentLog, fresh)
    assert kept.post_text == "Текст поста"
