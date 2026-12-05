"""«Собеседник» — тип источника и схема (задача 15.34).

Решения владельца (`docs/PLAN.md`, раздел 19, подраздел «Собеседник»):

- третий тип источника `action_kind='interlocutor'`: аккаунт состоит в
  группах, слушает сообщения участников и отвечает reply на подходящие;
- тип задаётся при создании и не меняется; расписания сводки и ручного
  прогона у него нет;
- настройки — те же `commenter_settings` (режим, автор, пресеты, проверка
  фактов, лимит, задержка, фильтр) плюс свои поля: сколько сообщений
  контекста (по умолчанию 5, 0..20), не чаще 1 ответа в чате в N минут (10),
  одному человеку — не чаще 1 ответа в N часов (24);
- фильтр обязателен: у Собеседника нет «Без фильтра» и «Стоп-слов»;
- журнал — тот же `comment_log`, вид строки `chat`: автор сообщения (id,
  имя), контекст; «один ответ на сообщение» держит база.

Ревизия 0034 — только expand: миграции идут до старта нового кода.
"""

import re
from pathlib import Path

import pytest
from conftest import act_as
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app import models
from app.models import CommenterSettings, CommentLog, Monitor

ROOT = Path(__file__).resolve().parents[1]
MODEL = {
    "mode": "model",
    "words": "",
    "type": "noul",
    "question": "Это вопрос про ИИ?",
    "yes": "",
    "no": "",
    "threshold": 7.5,
    "direction": "include",
}


def _revision() -> Path:
    found = sorted((ROOT / "alembic" / "versions").glob("0034_*.py"))
    assert found, "нет ревизии 0034 (поля Собеседника)"
    return found[0]


async def _openrouter(db, user):
    from app.services.integrations import save_integration_secrets

    await save_integration_secrets(db, user.id, openrouter_api_key="sk-or-test")


async def _create(client, **settings):
    body = {"title": "Собеседник", "action_kind": "interlocutor"}
    if settings:
        body["commenter"] = settings
    return await client.post("/api/sources", json=body)


async def _source_row(db, user, kind="interlocutor") -> Monitor:
    source = Monitor(user_id=user.id, title="С", action_kind=kind)
    db.add(source)
    await db.commit()
    return source


# --------------------------------------------------------------------------
# Схема
# --------------------------------------------------------------------------


def test_the_new_kinds_are_constants():
    assert "interlocutor" in models.ACTION_KINDS, models.ACTION_KINDS
    assert "chat" in models.COMMENT_KINDS, models.COMMENT_KINDS
    # статусы «сообщение лежит в группе» — общая константа модели: её берут и
    # слой исходящих действий, и лимиты Собеседника, которым пул Telethon не нужен
    assert tuple(getattr(models, "OUT_STATUSES", ())) == (
        "sent",
        "replaced",
        "not_replaced",
    )


def test_settings_and_journal_have_the_interlocutor_columns():
    settings = CommenterSettings.__table__.c
    for name, default in (
        ("context_messages", "5"),
        ("chat_cooldown_minutes", "10"),
        ("person_cooldown_hours", "24"),
    ):
        assert name in settings, f"нет колонки commenter_settings.{name}"
        column = settings[name]
        assert not column.nullable, f"{name} допускает NULL"
        assert column.server_default is not None, f"{name} без серверного умолчания"
        assert str(column.server_default.arg) == default, (name, column.server_default)
    journal = CommentLog.__table__.c
    for name in ("reply_to_sender_name", "chat_context"):
        assert name in journal, f"нет колонки comment_log.{name}"
        assert journal[name].nullable, f"{name} обязана быть NULL у старых строк"


def test_one_answer_per_group_message_is_a_partial_unique_index():
    index = next(
        (
            i
            for i in CommentLog.__table__.indexes
            if i.unique and "kind = 'chat'" in str(i.dialect_options["sqlite"]["where"])
        ),
        None,
    )
    assert index is not None, "ключ «на это сообщение группы уже решали» не держит база"
    assert [c.name for c in index.columns] == ["monitor_id", "chat_id", "post_id"]


def test_revision_0034_only_expands_and_claude_md_knows_it():
    body = _revision().read_text(encoding="utf-8")
    assert 'down_revision = "0033_filter_config"' in body
    for name in (
        "context_messages",
        "chat_cooldown_minutes",
        "person_cooldown_hours",
        "reply_to_sender_name",
        "chat_context",
    ):
        assert name in body, f"ревизия 0034 не добавляет {name}"
    assert "drop_column" not in body and "drop_table" not in body, (
        "ревизия 0034 обязана только расширять"
    )
    assert "server_default" in body, "старый код вставляет строки без новых колонок"
    assert "kind = 'chat'" in body and "unique=True" in body
    assert "raise" in body.split("def downgrade")[1], "downgrade обязан бросать"
    claude = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    head = re.search(r"(\d+) ревизий, head `(\d{4})`", claude)
    assert head and head.groups() == ("34", "0034"), "CLAUDE.md не знает о 0034"


@pytest.mark.asyncio
async def test_settings_get_the_interlocutor_defaults(db, user):
    source = await _source_row(db, user)
    db.add(CommenterSettings(user_id=user.id, monitor_id=source.id))
    await db.commit()
    row = await db.scalar(
        select(CommenterSettings).where(CommenterSettings.monitor_id == source.id)
    )
    assert (
        row.context_messages,
        row.chat_cooldown_minutes,
        row.person_cooldown_hours,
    ) == (5, 10, 24)


@pytest.mark.parametrize(
    "bad",
    [
        {"context_messages": 21},
        {"context_messages": -1},
        {"chat_cooldown_minutes": -1},
        {"person_cooldown_hours": -1},
    ],
)
@pytest.mark.asyncio
async def test_settings_checks_hold_in_the_database(db, user, bad):
    source = await _source_row(db, user)
    db.add(CommenterSettings(user_id=user.id, monitor_id=source.id, **bad))
    with pytest.raises(IntegrityError):
        await db.commit()
    await db.rollback()


@pytest.mark.asyncio
async def test_the_database_refuses_a_second_row_for_one_group_message(db, user):
    source = await _source_row(db, user)
    fields = dict(
        user_id=user.id,
        monitor_id=source.id,
        kind="chat",
        chat_id=-100555,
        post_id=7,
        status="skipped",
    )
    db.add(CommentLog(**fields))
    await db.commit()
    db.add(CommentLog(**fields))
    with pytest.raises(IntegrityError):
        await db.commit()
    await db.rollback()
    # другое сообщение той же группы — можно
    db.add(CommentLog(**{**fields, "post_id": 8}))
    await db.commit()


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_an_interlocutor_with_its_defaults(anon_client, db, user):
    await act_as(anon_client, db, user)
    await _openrouter(db, user)
    created = await _create(anon_client, mode="auto")
    assert created.status_code == 201, created.text
    card = created.json()
    assert card["action_kind"] == "interlocutor"
    settings = card.get("commenter")
    assert settings, "у карточки Собеседника нет настроек"
    assert settings["context_messages"] == 5
    assert settings["chat_cooldown_minutes"] == 10
    assert settings["person_cooldown_hours"] == 24
    # фильтр по умолчанию — шаблон Собеседника: «Да/Нет» про ИИ, 7,5, «Отбирает»
    cfg = settings["filter_config"]
    assert cfg["mode"] == "model" and cfg["type"] == "noul", cfg
    assert cfg["direction"] == "include" and cfg["threshold"] == 7.5, cfg
    assert "эксперт по ИИ" in cfg["question"], cfg["question"]
    # ответов на ответы у Собеседника нет (решение владельца: пока не делаем)
    assert settings.get("replies_enabled") is False


@pytest.mark.asyncio
async def test_interlocutor_fields_are_saved_and_checked(anon_client, db, user):
    await act_as(anon_client, db, user)
    await _openrouter(db, user)
    created = await _create(
        anon_client,
        mode="auto",
        context_messages=0,
        chat_cooldown_minutes=30,
        person_cooldown_hours=0,
    )
    assert created.status_code == 201, created.text
    card = created.json()
    assert card["commenter"]["context_messages"] == 0
    public_id = card["public_id"]

    for bad in (
        {"context_messages": 21},
        {"context_messages": -1},
        {"chat_cooldown_minutes": -5},
        {"person_cooldown_hours": -1},
    ):
        resp = await anon_client.patch(f"/api/sources/{public_id}/commenter", json=bad)
        assert resp.status_code == 422, (bad, resp.text)

    saved = await anon_client.patch(
        f"/api/sources/{public_id}/commenter", json={"context_messages": 20}
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["commenter"]["context_messages"] == 20


@pytest.mark.parametrize("mode", ["none", "words"])
@pytest.mark.asyncio
async def test_the_filter_is_mandatory(anon_client, db, user, mode):
    await act_as(anon_client, db, user)
    await _openrouter(db, user)
    refused = await _create(
        anon_client, mode="auto", filter_config={"mode": mode, "words": "ии"}
    )
    assert refused.status_code == 422, refused.text
    assert "Собеседник" in refused.json()["detail"], refused.json()["detail"]

    created = await _create(anon_client, mode="auto", filter_config=MODEL)
    assert created.status_code == 201, created.text
    public_id = created.json()["public_id"]
    resp = await anon_client.patch(
        f"/api/sources/{public_id}/commenter",
        json={"filter_config": {"mode": mode, "words": "ии"}},
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_interlocutor_fields_belong_to_the_interlocutor(anon_client, db, user):
    await act_as(anon_client, db, user)
    body = {
        "title": "Комменты",
        "action_kind": "commenter",
        "commenter": {"mode": "auto", "context_messages": 3},
    }
    refused = await anon_client.post("/api/sources", json=body)
    assert refused.status_code == 400, refused.text
    assert "Собеседник" in refused.json()["detail"]


@pytest.mark.asyncio
async def test_the_kind_never_changes_and_there_is_no_manual_run(anon_client, db, user):
    await act_as(anon_client, db, user)
    await _openrouter(db, user)
    card = (await _create(anon_client, mode="auto")).json()
    public_id = card["public_id"]
    for other in ("digest", "commenter"):
        resp = await anon_client.patch(
            f"/api/sources/{public_id}", json={"action_kind": other}
        )
        assert resp.status_code == 400, resp.text
    run = await anon_client.post(f"/api/sources/{public_id}/run")
    assert run.status_code == 400, run.text


@pytest.mark.asyncio
async def test_the_scheduler_never_polls_an_interlocutor(db, user):
    """Расписание сводки берёт только `digest`: Собеседник живёт от событий."""
    import app.worker as worker_module

    source = await _source_row(db, user)
    source.interval_minutes = 5
    await db.commit()
    text = Path(worker_module.__file__).read_text(encoding="utf-8")
    assert 'Monitor.action_kind == "digest"' in text, (
        "расписание выбирает источники не по типу «Сводка»"
    )


@pytest.mark.asyncio
async def test_foreign_interlocutor_is_404(anon_client, db, user, user_b):
    await act_as(anon_client, db, user_b)
    await _openrouter(db, user_b)
    foreign = (await _create(anon_client, mode="auto")).json()["public_id"]

    await act_as(anon_client, db, user)
    for method, path, body in (
        ("patch", f"/api/sources/{foreign}/commenter", {"context_messages": 1}),
        ("get", f"/api/sources/{foreign}/comments", None),
        ("get", f"/api/sources/{foreign}/comments.csv", None),
    ):
        call = getattr(anon_client, method)
        resp = await (call(path, json=body) if body is not None else call(path))
        assert resp.status_code == 404, (path, resp.status_code, resp.text)


@pytest.mark.asyncio
async def test_defaults_carry_the_interlocutor_block(anon_client, db, user):
    await act_as(anon_client, db, user)
    data = (await anon_client.get("/api/commenter/defaults")).json()
    block = data.get("interlocutor")
    assert isinstance(block, dict), "в умолчаниях нет блока Собеседника"
    assert block["context_messages"] == 5
    assert block["chat_cooldown_minutes"] == 10
    assert block["person_cooldown_hours"] == 24
    assert block["context_messages_range"] == {"min": 0, "max": 20}
    assert block["writer_prompt"], "нет промпта автора Собеседника по умолчанию"
    presets = data["catalog"].get("interlocutor_presets") or []
    names = [p["name"] for p in presets]
    assert "Помогающий эксперт" in names, names
    # в корне ответа нет списков: свип test_30 принял бы их за чужие данные
    assert not any(isinstance(v, list) for v in data.values())
    assert not any(isinstance(v, list) for v in block.values())
