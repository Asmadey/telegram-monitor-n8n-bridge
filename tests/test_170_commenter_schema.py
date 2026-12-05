"""Схема Комментатора (задача 15.5).

Комментатор (Фаза 15) — второй тип источника: он не сводит посты в сводку, а
пишет комментарий под постом канала. Для него нужны три вещи, которых у
«Сводки» нет: настройки (режим, проверка, автор, лимит, задержка, ответы),
способ публикации у канала и журнал написанного — `comment_log`.

Самое важное свойство схемы — **«один комментарий на пост» держит база, а не
код**. Слушатель (15.7) получает событие о посте, а Telegram при переподключении
отдаёт пропущенные апдейты повторно: проверка «уже писали?» в коде между
SELECT и INSERT пропускает второй комментарий под тем же постом, а второй
комментарий от живого аккаунта — это то, за что аккаунт банят. Поэтому —
частичный UNIQUE-индекс. Ответ на ответ (`reply`) под тот же пост — законен.

Стоп-слова у Комментатора свои не заводятся: они берутся из
`monitors.stop_words`, иначе у одного источника два списка и неясно, какой
действует.

Ревизия только РАСШИРЯЕТ схему (факт 2 CLAUDE.md): миграция идёт до старта
нового кода, и старый процесс про новые колонки не знает.
"""

import datetime
import importlib.util
import re
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, event, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models
from app.models import Base, LogEntry, Monitor, MonitorChannel, User

pytestmark = pytest.mark.asyncio

ROOT = Path(__file__).resolve().parents[1]

SETTINGS_COLUMNS = {
    "id",
    "user_id",
    "monitor_id",
    "mode",
    "precheck_enabled",
    "skip_categories",
    "writer_model",
    "writer_prompt",
    "daily_limit",
    "delay_min_seconds",
    "delay_max_seconds",
    "replies_enabled",
    "replies_prompt",
    "paused_until",
    "pause_reason",
    "created_at",
    "updated_at",
}

LOG_COLUMNS = {
    "id",
    "user_id",
    "monitor_id",
    "channel_id",
    "parent_id",
    "kind",
    "chat_id",
    "chat_title",
    "channel_url",
    "post_id",
    "post_url",
    "post_date",
    "post_summary",
    "precheck_verdict",
    "precheck_probability",
    "skip_reason",
    "placeholder_text",
    "comment_text",
    "mode",
    "status",
    "comment_message_id",
    "comment_url",
    "sent_at",
    "latency_ms",
    "provider",
    "model",
    "tokens",
    "error",
    "created_at",
}

DEFAULT_CATEGORIES = "Реклама\nРозыгрыш\nПродажа курса или услуги\nРепост чужого канала"


def _model(name: str):
    cls = getattr(models, name, None)
    assert cls is not None, f"в app.models нет модели {name}"
    return cls


def _table(name: str):
    assert name in Base.metadata.tables, f"нет таблицы {name}"
    return Base.metadata.tables[name]


def _fks(table, column: str) -> dict[str, str | None]:
    return {fk.column.table.name: fk.ondelete for fk in table.c[column].foreign_keys}


async def _source(db, user, title="Комментатор") -> Monitor:
    source = Monitor(user_id=user.id, title=title, action_kind="commenter")
    db.add(source)
    await db.commit()
    return source


def _entry(user, source, **over):
    values = dict(
        user_id=user.id,
        monitor_id=source.id if source is not None else None,
        kind="comment",
        chat_id=-1001,
        post_id=42,
        mode="approve",
        status="sent",
        comment_text="Хороший разбор",
    )
    values.update(over)
    return _model("CommentLog")(**values)


# --------------------------------------------------------------------------
# Метаданные: таблицы, колонки, ключи
# --------------------------------------------------------------------------


def test_the_settings_table_has_every_column():
    table = _table("commenter_settings")
    missing = SETTINGS_COLUMNS - set(table.c.keys())
    assert not missing, f"commenter_settings без колонок: {sorted(missing)}"
    assert "stop_words" not in table.c, (
        "стоп-слова продублированы: у источника стало два списка, и неясно, "
        "какой действует — они живут в monitors.stop_words"
    )


def test_settings_are_one_per_source_and_leave_with_it():
    table = _table("commenter_settings")
    assert not table.c.monitor_id.nullable, "настройки без источника"
    assert _fks(table, "monitor_id") == {"monitors": "CASCADE"}, (
        f"настройки не уезжают вместе с источником: {_fks(table, 'monitor_id')}"
    )
    unique = {
        tuple(c.name for c in cons.columns)
        for cons in table.constraints
        if cons.__class__.__name__ == "UniqueConstraint"
    } | {tuple(c.name for c in i.columns) for i in table.indexes if i.unique}
    assert ("monitor_id",) in unique or table.c.monitor_id.unique, (
        "у одного источника могут оказаться два набора настроек"
    )


def test_the_journal_table_has_every_column():
    table = _table("comment_log")
    missing = LOG_COLUMNS - set(table.c.keys())
    assert not missing, f"comment_log без колонок: {sorted(missing)}"


def test_the_journal_outlives_the_source_and_the_channel():
    """Журнал — история. Удалили источник — написанное не исчезает."""
    table = _table("comment_log")
    assert _fks(table, "monitor_id") == {"monitors": "SET NULL"}
    assert _fks(table, "channel_id") == {"monitor_channels": "SET NULL"}
    assert _fks(table, "parent_id") == {"comment_log": "SET NULL"}, (
        "ответ не ссылается на родителя в том же журнале"
    )
    indexed = {tuple(c.name for c in i.columns) for i in table.indexes}
    assert ("monitor_id",) in indexed, "monitor_id журнала без индекса"
    assert ("user_id", "created_at") in indexed, (
        "журнал читается «моё, новые сверху» — без индекса это full scan"
    )


def test_one_comment_per_post_is_a_partial_unique_index():
    table = _table("comment_log")
    found = [
        i
        for i in table.indexes
        if i.unique
        and tuple(c.name for c in i.columns) == ("monitor_id", "chat_id", "post_id")
        # с 15.34 у тех же колонок второй частичный ключ — `kind = 'chat'`
        # («Собеседник»); первым в списке мог оказаться он
        and "'chat'" not in str(i.dialect_options["sqlite"]["where"])
    ]
    assert found, "«один комментарий на пост» не держит база"
    where = {
        str(found[0].dialect_options[d]["where"]) for d in ("postgresql", "sqlite")
    }
    assert all("kind" in w and "comment" in w for w in where), (
        f"индекс не частичный по kind='comment' на обеих СУБД: {where}"
    )


def test_channels_and_logs_get_their_columns():
    channels = _table("monitor_channels")
    for name, default in (("publish_way", "ready"), ("placeholder_text", "")):
        assert name in channels.c, f"monitor_channels без {name}"
        column = channels.c[name]
        assert not column.nullable, f"monitor_channels.{name} допускает NULL"
        assert column.server_default is not None, (
            f"monitor_channels.{name} без серверного умолчания: старый код, "
            "создающий канал без этой колонки, упадёт на NOT NULL"
        )
        assert str(column.server_default.arg) == default

    logs = _table("logs")
    assert "scenario" in logs.c, "logs без сценария — фильтр «Сценарий» не на чём"
    assert not logs.c.scenario.nullable
    assert logs.c.scenario.server_default is not None
    assert str(logs.c.scenario.server_default.arg) == "digest"


def test_enumerations_live_as_constants():
    """Опечатка в строке-значении не должна жить до первого прогона."""
    expected = {
        "COMMENTER_MODES": ("approve", "auto"),
        "PUBLISH_WAYS": ("ready", "placeholder"),
        # `chat` — ответ «Собеседника» участнику группы (15.34)
        "COMMENT_KINDS": ("comment", "reply", "chat"),
        "COMMENT_STATUSES": (
            "skipped",
            "awaiting",
            "sent",
            "replaced",
            "not_replaced",
            "rejected",
            "error",
            "expired",
        ),
    }
    for name, values in expected.items():
        assert tuple(getattr(models, name, ())) == values, f"{name}: нет или не то"
    assert getattr(models, "DEFAULT_SKIP_CATEGORIES", None) == DEFAULT_CATEGORIES


# --------------------------------------------------------------------------
# Поведение на базе
# --------------------------------------------------------------------------


async def test_settings_get_the_agreed_defaults(db, user):
    source = await _source(db, user)
    settings = _model("CommenterSettings")(user_id=user.id, monitor_id=source.id)
    db.add(settings)
    await db.commit()
    await db.refresh(settings)

    assert settings.mode == "approve", "по умолчанию — с одобрением, не сам"
    assert settings.precheck_enabled is False
    assert settings.skip_categories == DEFAULT_CATEGORIES
    assert settings.writer_model is None, "NULL — значит модель кабинета"
    assert settings.writer_prompt == ""
    assert (settings.daily_limit, settings.delay_min_seconds) == (20, 2)
    assert settings.delay_max_seconds == 8
    assert settings.replies_enabled is False
    assert settings.replies_prompt == ""
    assert settings.paused_until is None and settings.pause_reason is None
    assert settings.created_at is not None and settings.updated_at is not None


async def test_a_second_settings_row_for_a_source_is_refused(db, user):
    source = await _source(db, user)
    cls = _model("CommenterSettings")
    db.add(cls(user_id=user.id, monitor_id=source.id))
    await db.commit()
    db.add(cls(user_id=user.id, monitor_id=source.id))
    with pytest.raises(IntegrityError):
        await db.commit()


@pytest.mark.parametrize(
    "bad",
    [
        {"mode": "spam"},
        {"daily_limit": 0},
        {"delay_min_seconds": -1},
        {"delay_min_seconds": 9, "delay_max_seconds": 8},
    ],
    ids=["mode", "daily_limit", "delay_min_negative", "delay_min_over_max"],
)
async def test_settings_checks_hold_in_the_database(db, user, bad):
    source = await _source(db, user)
    db.add(_model("CommenterSettings")(user_id=user.id, monitor_id=source.id, **bad))
    with pytest.raises(IntegrityError):
        await db.commit()


async def test_a_zero_delay_is_allowed(db, user):
    """«Без задержки» — законный выбор: граница включительная."""
    source = await _source(db, user)
    db.add(
        _model("CommenterSettings")(
            user_id=user.id,
            monitor_id=source.id,
            delay_min_seconds=0,
            delay_max_seconds=0,
        )
    )
    await db.commit()


async def test_a_second_comment_under_one_post_is_refused(db, user):
    source = await _source(db, user)
    db.add(_entry(user, source))
    await db.commit()
    db.add(_entry(user, source, comment_text="Ещё раз то же самое"))
    with pytest.raises(IntegrityError):
        await db.commit()


async def test_replies_under_one_post_are_allowed(db, user):
    source = await _source(db, user)
    first = _entry(user, source)
    db.add(first)
    await db.commit()
    for n in range(2):
        db.add(_entry(user, source, kind="reply", parent_id=first.id, post_id=42))
    await db.commit()
    count = await db.scalar(select(func.count()).select_from(_model("CommentLog")))
    assert count == 3


async def test_journal_rows_get_their_defaults(db, user):
    source = await _source(db, user)
    entry = _entry(user, source)
    db.add(entry)
    await db.commit()
    await db.refresh(entry)
    assert entry.tokens == 0
    assert entry.created_at is not None


async def test_a_log_entry_without_a_scenario_is_a_digest(db, user):
    entry = LogEntry(user_id=user.id, event_type="X", status="INFO")
    db.add(entry)
    await db.commit()
    await db.refresh(entry)
    assert getattr(entry, "scenario", None) == "digest"


async def test_a_channel_without_a_way_publishes_ready_text(db, user):
    source = await _source(db, user)
    channel = MonitorChannel(monitor_id=source.id, user_id=user.id, chat_target="@a")
    db.add(channel)
    await db.commit()
    await db.refresh(channel)
    assert (
        getattr(channel, "publish_way", None),
        getattr(channel, "placeholder_text", None),
    ) == ("ready", "")


@pytest_asyncio.fixture
async def fk_db(_env, tmp_path):
    """База с включёнными внешними ключами: SQLite по умолчанию их не держит,
    а без них проверка каскада проверяла бы ничего."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/fk.db")

    @event.listens_for(engine.sync_engine, "connect")
    def _fk_on(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session
    await engine.dispose()


async def test_deleting_a_source_takes_settings_and_keeps_the_journal(fk_db):
    db = fk_db
    user = User(email="fk@example.com")
    db.add(user)
    await db.commit()
    source = await _source(db, user)
    channel = MonitorChannel(monitor_id=source.id, user_id=user.id, chat_target="@a")
    db.add(channel)
    await db.commit()
    db.add(_model("CommenterSettings")(user_id=user.id, monitor_id=source.id))
    parent = _entry(user, source, channel_id=channel.id)
    db.add(parent)
    await db.commit()
    db.add(_entry(user, source, kind="reply", parent_id=parent.id))
    await db.commit()

    await db.execute(text("DELETE FROM monitors WHERE id = :i"), {"i": source.id})
    await db.commit()

    settings = await db.scalar(
        select(func.count()).select_from(_model("CommenterSettings"))
    )
    assert settings == 0, "настройки пережили свой источник"
    rows = (
        await db.execute(text("SELECT monitor_id, channel_id FROM comment_log"))
    ).all()
    assert len(rows) == 2, "журнал написанного исчез вместе с источником"
    assert all(r == (None, None) for r in rows), f"ссылки не обнулены: {rows}"


# --------------------------------------------------------------------------
# Ревизия 0023
# --------------------------------------------------------------------------


def _revision() -> Path:
    found = sorted((ROOT / "alembic" / "versions").glob("0023_*.py"))
    assert found, "нет ревизии 0023 со схемой Комментатора"
    return found[0]


def test_the_revision_only_expands():
    body = _revision().read_text(encoding="utf-8")
    assert 'down_revision = "0022_source_action_kind"' in body
    upgrade = body[body.find("def upgrade") : body.find("def downgrade")]
    assert not re.search(r"drop_column|drop_table|alter_column|drop_index", upgrade), (
        "ревизия не только добавляет: миграция идёт до старта нового кода (факт 2)"
    )
    downgrade = body[body.find("def downgrade") :]
    assert "raise" in downgrade, "downgrade обязан отказывать: миграции только вперёд"


def test_the_revision_applies_on_sqlite(tmp_path):
    """Ревизия поднимается на схеме 0022 и не ломает уже лежащие строки.

    Вся цепочка на SQLite не поднимается (ранние ревизии делают ALTER COLUMN),
    поэтому схема «до» собрана руками — ровно те таблицы, на которые 0023
    ссылается или которые трогает. Строки «до» — проверка expand: старые
    каналы и записи журнала обязаны получить умолчание, а не NULL.
    """
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    spec = importlib.util.spec_from_file_location("rev_0023", _revision())
    assert spec and spec.loader
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    engine = create_engine(f"sqlite:///{tmp_path}/rev.db")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT)"))
        conn.execute(
            text(
                "CREATE TABLE monitors (id INTEGER PRIMARY KEY, user_id INTEGER "
                "NOT NULL REFERENCES users(id), stop_words TEXT NOT NULL DEFAULT '')"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE monitor_channels (id INTEGER PRIMARY KEY, "
                "monitor_id INTEGER NOT NULL REFERENCES monitors(id), "
                "user_id INTEGER NOT NULL, chat_target TEXT NOT NULL)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE logs (id INTEGER PRIMARY KEY, user_id INTEGER "
                "NOT NULL, event_type TEXT NOT NULL, status TEXT NOT NULL)"
            )
        )
        conn.execute(text("INSERT INTO users (id, email) VALUES (1, 'a@b.c')"))
        conn.execute(text("INSERT INTO monitors (id, user_id) VALUES (1, 1)"))
        conn.execute(
            text(
                "INSERT INTO monitor_channels (monitor_id, user_id, chat_target) "
                "VALUES (1, 1, '@old')"
            )
        )
        conn.execute(
            text("INSERT INTO logs (user_id, event_type, status) VALUES (1, 'X', 'OK')")
        )

        context = MigrationContext.configure(conn)
        with Operations.context(context):
            revision.upgrade()

    try:
        with engine.begin() as conn:
            inspector = inspect(conn)
            tables = set(inspector.get_table_names())
            assert {"commenter_settings", "comment_log"} <= tables, tables
            settings = {c["name"] for c in inspector.get_columns("commenter_settings")}
            assert SETTINGS_COLUMNS <= settings, SETTINGS_COLUMNS - settings
            journal = {c["name"] for c in inspector.get_columns("comment_log")}
            assert LOG_COLUMNS <= journal, LOG_COLUMNS - journal

            old_channel = conn.execute(
                text("SELECT publish_way, placeholder_text FROM monitor_channels")
            ).one()
            assert tuple(old_channel) == ("ready", ""), old_channel
            assert conn.execute(text("SELECT scenario FROM logs")).scalar() == "digest"

            conn.execute(
                text(
                    "INSERT INTO commenter_settings (user_id, monitor_id) VALUES (1, 1)"
                )
            )
            row = conn.execute(
                text(
                    "SELECT mode, precheck_enabled, skip_categories, writer_model, "
                    "daily_limit, delay_min_seconds, delay_max_seconds, "
                    "replies_enabled FROM commenter_settings"
                )
            ).one()
            assert tuple(row) == (
                "approve",
                0,
                DEFAULT_CATEGORIES,
                None,
                20,
                2,
                8,
                0,
            ), f"серверные умолчания не те: {row}"

            insert = text(
                "INSERT INTO comment_log (user_id, monitor_id, kind, chat_id, "
                "post_id, mode, status) VALUES (1, 1, :k, -1001, 42, 'auto', 'sent')"
            )
            conn.execute(insert, {"k": "comment"})
            conn.execute(insert, {"k": "reply"})
            assert (
                conn.execute(text("SELECT tokens FROM comment_log LIMIT 1")).scalar()
                == 0
            )
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(insert, {"k": "comment"})
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text("UPDATE commenter_settings SET daily_limit = 0 WHERE id = 1")
                )
    finally:
        engine.dispose()


# --------------------------------------------------------------------------
# Свипы: удаление аккаунта, выгрузка, автоочистка
# --------------------------------------------------------------------------


def test_account_deletion_knows_every_tenant_table():
    """Таблица с `user_id`, забытая в удалении, — не просто остаток данных:
    на Postgres её внешний ключ на `users` уронит удаление аккаунта целиком,
    и человек не сможет уйти."""
    from app.services.account import TENANT_TABLES

    known = {model.__table__.name for model in TENANT_TABLES}
    tenant = {
        name
        for name, table in Base.metadata.tables.items()
        if "user_id" in table.c and name != "users"
    }
    assert tenant <= known, f"удаление аккаунта не знает таблиц: {tenant - known}"


async def test_account_deletion_takes_commenter_data(db, user, user_b):
    from app.services.account import delete_account

    for owner in (user, user_b):
        source = await _source(db, owner)
        db.add(_model("CommenterSettings")(user_id=owner.id, monitor_id=source.id))
        db.add(_entry(owner, source))
        await db.commit()

    await delete_account(db, user)

    for name in ("CommenterSettings", "CommentLog"):
        cls = _model(name)
        mine = await db.scalar(
            select(func.count()).select_from(cls).where(cls.user_id == user.id)
        )
        theirs = await db.scalar(
            select(func.count()).select_from(cls).where(cls.user_id == user_b.id)
        )
        assert mine == 0, f"{name}: строки ушедшего остались"
        assert theirs == 1, f"{name}: удаление задело чужого тенанта"


async def test_export_carries_what_the_commenter_wrote(db, user, user_b):
    from app.services.account import export_account

    for owner in (user, user_b):
        source = await _source(db, owner)
        db.add(
            _model("CommenterSettings")(
                user_id=owner.id, monitor_id=source.id, writer_prompt=f"п-{owner.id}"
            )
        )
        db.add(_entry(owner, source, comment_text=f"текст-{owner.id}"))
        await db.commit()

    body = await export_account(db, user)
    assert [c["comment_text"] for c in body.get("comments", [])] == [
        f"текст-{user.id}"
    ], f"выгрузка не несёт написанного или несёт чужое: {body.get('comments')}"
    commenter = body["sources"][0].get("commenter")
    assert commenter and commenter["writer_prompt"] == f"п-{user.id}", (
        f"настройки Комментатора не выгружены: {commenter}"
    )


async def test_cleanup_keeps_the_one_comment_key_and_drops_old_text(db, user):
    """По образцу `sent_messages`: строка — ключ «уже писали под этим постом»,
    и удалить её значит разрешить второй комментарий. Поэтому стареет
    текст, а не строка. Ждущий одобрения не трогается — его ещё читают."""
    from app.services.cleanup import purge_older_than

    source = await _source(db, user)
    old = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=90)
    db.add(_entry(user, source, post_id=1, created_at=old, post_summary="о чём"))
    db.add(_entry(user, source, post_id=2, created_at=old, status="awaiting"))
    db.add(_entry(user, source, post_id=3))
    await db.commit()

    removed = await purge_older_than(db, user.id, days=30)
    assert removed.get("comments") == 1, removed

    cls = _model("CommentLog")
    rows = {
        r.post_id: (r.comment_text, r.post_summary)
        for r in await db.scalars(select(cls).execution_options(populate_existing=True))
    }
    assert set(rows) == {1, 2, 3}, "очистка удалила строку — пост снова «новый»"
    assert rows[1] == (None, None), f"старый текст не очищен: {rows[1]}"
    assert rows[2][0] == "Хороший разбор", "очищен комментарий, ждущий одобрения"
    assert rows[3][0] == "Хороший разбор", "очищен свежий комментарий"
