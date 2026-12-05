"""Форма и журнал Комментатора в SPA (задача 15.11).

Серверная часть Комментатора (15.1–15.10) была готова, а создать его из
кабинета было нельзя: форма знала один тип — «Сводку». Решения владельца
2026-11-28:

- вкладка одна — «Источники»; первый шаг «+ Создать источник» — выбор типа,
  от него зависит набор полей, и после создания тип не меняется;
- у Комментатора — режим «Авто» / «С подтверждением» (второй недоступен без
  бота на «Интеграции»), предварительная проверка (недоступна без ключа
  OpenRouter), категории пропуска, модель и промпт автора, стоп-слова,
  суточный лимит с подсказкой о риске, задержка «от–до», ответы на ответы;
- поле с ✏️ показывает текущий текст или умолчание только для чтения,
  карандаш делает его редактируемым, сохранение — вместе с формой;
- у канала Комментатора — способ публикации и текст заготовки, видна
  причина, по которой проверка канал не включила;
- в окне Комментатора — «Журнал»: последние 100 строк с фильтром по статусу;
- у карточки Комментатора нет «Запустить», «Разобрать заново» и интервала.

Серверные проверки — поведенческие (aiosqlite из conftest). Разметка —
НАСТОЯЩИМ исполнением чистых функций `render.js` в node: поиск подстроки по
исходнику подтверждает, что текст где-то написан, а не что человек его увидит
в нужном состоянии формы (урок 13.7).
"""

import json
import pathlib
import re
import shutil
import subprocess

import pytest
from conftest import act_as

ROOT = pathlib.Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"
INDEX = (STATIC / "index.html").read_text(encoding="utf-8")
SOURCES_JS = (STATIC / "js" / "sources.js").read_text(encoding="utf-8")

OWNER = 555000111

# --------------------------------------------------------------------------
# Помощники
# --------------------------------------------------------------------------


async def _create(client, **body):
    return await client.post("/api/sources", json={"title": "Комменты", **body})


async def _commenter(client, **settings) -> dict:
    body: dict = {"action_kind": "commenter"}
    if settings:
        body["commenter"] = settings
    created = await _create(client, **body)
    assert created.status_code == 201, created.text
    return created.json()


async def _bot(db, user, sender: str = str(OWNER), token: str = "123:abc"):
    from app.services.integrations import (
        save_integration_secrets,
        update_integration_config,
    )

    await save_integration_secrets(db, user.id, bot_token=token)
    await update_integration_config(db, user.id, {"telegram_sender_id": sender})


async def _openrouter(db, user):
    from app.services.integrations import save_integration_secrets

    await save_integration_secrets(db, user.id, openrouter_api_key="sk-or-test")


async def _patch(client, public_id: str, **body):
    return await client.patch(f"/api/sources/{public_id}/commenter", json=body)


async def _listed(client, public_id: str) -> dict:
    sources = (await client.get("/api/sources")).json()["sources"]
    return next(s for s in sources if s["public_id"] == public_id)


# --------------------------------------------------------------------------
# Создание и отдача настроек
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_new_commenter_gets_its_settings_with_defaults(anon_client, db, user):
    """Строка настроек создаётся вместе с источником: без неё конвейер
    отвечает «у источника нет настроек Комментатора» и не пишет ничего."""
    from app.models import DEFAULT_SKIP_CATEGORIES, CommenterSettings

    await act_as(anon_client, db, user)
    card = await _commenter(anon_client)
    settings = card.get("commenter")
    assert settings, f"у созданного Комментатора нет объекта настроек: {card}"
    assert settings["mode"] == "approve"
    assert settings["daily_limit"] == 20
    assert (settings["delay_min_seconds"], settings["delay_max_seconds"]) == (2, 8)
    assert settings["skip_categories"] == DEFAULT_SKIP_CATEGORIES
    assert settings["writer_model"] is None
    assert settings["precheck_enabled"] is False
    assert settings["replies_enabled"] is False

    from sqlalchemy import select

    rows = (await db.scalars(select(CommenterSettings))).all()
    assert len(rows) == 1, "строка commenter_settings не создана вместе с источником"

    listed = await _listed(anon_client, card["public_id"])
    assert listed.get("commenter", {}).get("daily_limit") == 20, listed


@pytest.mark.asyncio
async def test_initial_settings_come_in_the_same_request(anon_client, db, user):
    """Один запрос, а не создание + правка: отказ во второй половине оставил
    бы созданный источник с чужими настройками и ошибку на экране."""
    await act_as(anon_client, db, user)
    card = await _commenter(
        anon_client,
        mode="auto",
        daily_limit=5,
        delay_min_seconds=0,
        delay_max_seconds=3,
        writer_prompt="Пиши как инженер",
        writer_model="openai/gpt-4o-mini",
        replies_enabled=True,
        replies_prompt="Отвечай кратко",
    )
    s = card["commenter"]
    assert s["mode"] == "auto"
    assert s["daily_limit"] == 5
    assert (s["delay_min_seconds"], s["delay_max_seconds"]) == (0, 3)
    assert s["writer_prompt"] == "Пиши как инженер"
    assert s["writer_model"] == "openai/gpt-4o-mini"
    assert s["replies_enabled"] is True
    assert s["replies_prompt"] == "Отвечай кратко"


@pytest.mark.asyncio
async def test_refused_initial_settings_create_nothing(anon_client, db, user):
    await act_as(anon_client, db, user)
    refused = await _create(
        anon_client, action_kind="commenter", commenter={"mode": "approve"}
    )
    assert refused.status_code == 400, refused.text
    assert "бот" in refused.json()["detail"].lower()
    sources = (await anon_client.get("/api/sources")).json()["sources"]
    assert sources == [], "источник создан, хотя его настройки отвергнуты"


@pytest.mark.asyncio
async def test_a_digest_has_no_commenter_settings(anon_client, db, user):
    await act_as(anon_client, db, user)
    digest = (await _create(anon_client)).json()
    assert digest.get("commenter") is None, digest
    refused = await _create(anon_client, commenter={"mode": "auto"})
    assert refused.status_code == 400, (
        "настройки Комментатора у Сводки приняты молча — клиент счёл бы их "
        f"сохранёнными: {refused.status_code}"
    )


# --------------------------------------------------------------------------
# Правка настроек: каждая проверка
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approve_mode_needs_a_bot_token(anon_client, db, user):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    refused = await _patch(anon_client, card["public_id"], mode="approve")
    assert refused.status_code == 400, refused.text
    assert "бот" in refused.json()["detail"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("sender", ["", "-1001234567890", "0", "@owner"])
async def test_approve_mode_needs_a_personal_sender_id(anon_client, db, user, sender):
    """Кнопки подтверждения принимаются только в личном чате: id канала или
    группы (отрицательный) и пустой id — не получатель."""
    await act_as(anon_client, db, user)
    await _bot(db, user, sender=sender)
    card = await _commenter(anon_client, mode="auto")
    refused = await _patch(anon_client, card["public_id"], mode="approve")
    assert refused.status_code == 400, f"{sender!r}: {refused.text}"


@pytest.mark.asyncio
async def test_approve_mode_with_a_bot_is_saved(anon_client, db, user):
    await act_as(anon_client, db, user)
    await _bot(db, user)
    card = await _commenter(anon_client, mode="auto")
    saved = await _patch(anon_client, card["public_id"], mode="approve")
    assert saved.status_code == 200, saved.text
    assert saved.json()["commenter"]["mode"] == "approve"


@pytest.mark.asyncio
async def test_a_saved_approve_mode_survives_a_missing_bot(anon_client, db, user):
    """Проверка режима — на ВКЛЮЧЕНИИ. Форма шлёт режим при каждом
    сохранении: если бы сохранённое «С подтверждением» без бота отвергалось,
    поправить лимит стало бы нельзя, а если бы форма молча ставила «Авто» —
    сервис начал бы публиковать без спроса."""
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client)  # умолчание — «С подтверждением»
    saved = await _patch(anon_client, card["public_id"], mode="approve", daily_limit=9)
    assert saved.status_code == 200, saved.text
    assert saved.json()["commenter"]["mode"] == "approve"


@pytest.mark.asyncio
async def test_the_platform_prompt_is_stored_empty(anon_client, db, user):
    """Показанный шаблон, сохранённый без правки, хранится пустым: иначе
    правка шаблона платформы до этого источника уже не дошла бы."""
    from app.services.commenter_pipeline import DEFAULT_WRITER_PROMPT

    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    saved = await _patch(
        anon_client, card["public_id"], writer_prompt=DEFAULT_WRITER_PROMPT + "\n"
    )
    assert saved.json()["commenter"]["writer_prompt"] == ""


@pytest.mark.asyncio
async def test_precheck_needs_an_openrouter_key(anon_client, db, user):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    refused = await _patch(anon_client, card["public_id"], precheck_enabled=True)
    assert refused.status_code == 400, refused.text
    assert "openrouter" in refused.json()["detail"].lower()

    await _openrouter(db, user)
    saved = await _patch(anon_client, card["public_id"], precheck_enabled=True)
    assert saved.status_code == 200, saved.text
    assert saved.json()["commenter"]["precheck_enabled"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["writer_prompt", "replies_prompt"])
async def test_prompts_have_the_digest_ceiling(anon_client, db, user, field):
    from app.api.sources import MAX_PROMPT_CHARS

    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    refused = await _patch(
        anon_client, card["public_id"], **{field: "я" * (MAX_PROMPT_CHARS + 1)}
    )
    assert refused.status_code == 400, refused.text


@pytest.mark.asyncio
async def test_categories_go_through_the_same_parser_as_the_check(
    anon_client, db, user
):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    saved = await _patch(
        anon_client,
        card["public_id"],
        skip_categories="  Реклама  \n\nреклама\nРозыгрыш   призов\n",
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["commenter"]["skip_categories"] == "Реклама\nРозыгрыш призов"


@pytest.mark.asyncio
async def test_too_many_categories_are_refused_not_cut(anon_client, db, user):
    """Обрезать молча нельзя: человек решил бы, что 21-я категория работает."""
    from app.services.decisions import MAX_CATEGORY_LEN, MAX_SKIP_CATEGORIES

    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    many = "\n".join(f"Категория {i}" for i in range(MAX_SKIP_CATEGORIES + 1))
    refused = await _patch(anon_client, card["public_id"], skip_categories=many)
    assert refused.status_code == 400, refused.text
    long = "я" * (MAX_CATEGORY_LEN + 1)
    refused = await _patch(anon_client, card["public_id"], skip_categories=long)
    assert refused.status_code == 400, refused.text


@pytest.mark.parametrize(
    "body",
    [
        {"daily_limit": 0},
        {"delay_min_seconds": -1},
        {"delay_min_seconds": 9, "delay_max_seconds": 3},
        # сравнение — с СОХРАНЁННЫМ «до», а не только с присланным
        {"delay_min_seconds": 9},
        {"mode": "spam"},
    ],
)
@pytest.mark.asyncio
async def test_limits_and_delays_are_checked(anon_client, db, user, body):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    refused = await _patch(anon_client, card["public_id"], **body)
    assert refused.status_code in (400, 422), f"{body}: {refused.text}"
    listed = await _listed(anon_client, card["public_id"])
    assert listed["commenter"]["daily_limit"] == 20
    assert listed["commenter"]["delay_min_seconds"] == 2


@pytest.mark.asyncio
async def test_no_ceiling_on_the_daily_limit_and_zero_delay_is_fine(
    anon_client, db, user
):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    saved = await _patch(
        anon_client,
        card["public_id"],
        daily_limit=500,
        delay_min_seconds=0,
        delay_max_seconds=0,
    )
    assert saved.status_code == 200, saved.text
    s = saved.json()["commenter"]
    assert (s["daily_limit"], s["delay_min_seconds"], s["delay_max_seconds"]) == (
        500,
        0,
        0,
    )


@pytest.mark.asyncio
async def test_an_empty_model_means_the_cabinet_model(anon_client, db, user):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto", writer_model="x/y")
    saved = await _patch(anon_client, card["public_id"], writer_model="  ")
    assert saved.json()["commenter"]["writer_model"] is None


@pytest.mark.asyncio
async def test_a_digest_has_no_commenter_patch(anon_client, db, user):
    await act_as(anon_client, db, user)
    digest = (await _create(anon_client)).json()
    refused = await _patch(anon_client, digest["public_id"], daily_limit=5)
    assert refused.status_code == 400, refused.text


@pytest.mark.asyncio
async def test_a_foreign_commenter_is_not_found(anon_client, db, user_a, user_b):
    await act_as(anon_client, db, user_a)
    card = await _commenter(anon_client, mode="auto")
    await act_as(anon_client, db, user_b)
    foreign = await _patch(anon_client, card["public_id"], daily_limit=5)
    assert foreign.status_code == 404, foreign.text
    journal = await anon_client.get(f"/api/sources/{card['public_id']}/comments")
    assert journal.status_code == 404, journal.text


@pytest.mark.asyncio
async def test_a_commenter_without_a_settings_row_gets_one_on_edit(
    anon_client, db, user
):
    """Источники, созданные API до 15.11, строки настроек не имеют."""
    from sqlalchemy import delete

    from app.models import CommenterSettings

    await act_as(anon_client, db, user)
    card = await _commenter(anon_client)
    await db.execute(delete(CommenterSettings))
    await db.commit()
    listed = await _listed(anon_client, card["public_id"])
    assert listed["commenter"]["daily_limit"] == 20, "без строки — умолчания"
    saved = await _patch(anon_client, card["public_id"], mode="auto", daily_limit=7)
    assert saved.status_code == 200, saved.text
    assert saved.json()["commenter"]["daily_limit"] == 7


# --------------------------------------------------------------------------
# Журнал
# --------------------------------------------------------------------------


async def _log(db, user, source_id, status: str, **extra):
    from app.models import CommentLog

    row = CommentLog(
        user_id=user.id,
        monitor_id=source_id,
        chat_id=extra.pop("chat_id", 1001),
        post_id=extra.pop("post_id", 1),
        status=status,
        kind=extra.pop("kind", "comment"),
        **extra,
    )
    db.add(row)
    await db.commit()
    return row


async def _source_row(db, public_id: str):
    from sqlalchemy import select

    from app.models import Monitor

    return (
        await db.scalars(select(Monitor).where(Monitor.public_id == public_id))
    ).one()


@pytest.mark.asyncio
async def test_the_journal_shows_this_source_newest_first(anon_client, db, user):
    await act_as(anon_client, db, user)
    mine = await _commenter(anon_client, mode="auto")
    other = await _commenter(anon_client, mode="auto")
    source = await _source_row(db, mine["public_id"])
    neighbour = await _source_row(db, other["public_id"])
    await _log(db, user, source.id, "skipped", post_id=1, skip_reason="Реклама")
    await _log(
        db,
        user,
        source.id,
        "sent",
        post_id=2,
        comment_text="Хорошая мысль",
        post_url="https://t.me/chan/2",
        comment_url="https://t.me/chan/2?comment=5",
        latency_ms=4200,
        post_summary="Пост о найме",
    )
    await _log(db, user, neighbour.id, "sent", post_id=3, comment_text="соседский")

    resp = await anon_client.get(f"/api/sources/{mine['public_id']}/comments")
    assert resp.status_code == 200, resp.text
    entries = resp.json()["entries"]
    assert [e["status"] for e in entries] == ["sent", "skipped"], entries
    first = entries[0]
    for field in (
        "post_date",
        "chat_title",
        "post_url",
        "kind",
        "post_summary",
        "precheck_verdict",
        "skip_reason",
        "comment_text",
        "placeholder_text",
        "mode",
        "comment_url",
        "latency_ms",
    ):
        assert field in first, f"в строке журнала нет поля {field}"
    assert first["latency_ms"] == 4200


@pytest.mark.asyncio
async def test_the_journal_filters_by_status(anon_client, db, user):
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    source = await _source_row(db, card["public_id"])
    await _log(db, user, source.id, "skipped", post_id=1)
    await _log(db, user, source.id, "sent", post_id=2)
    resp = await anon_client.get(
        f"/api/sources/{card['public_id']}/comments", params={"status": "skipped"}
    )
    assert [e["status"] for e in resp.json()["entries"]] == ["skipped"]
    unknown = await anon_client.get(
        f"/api/sources/{card['public_id']}/comments", params={"status": "spam"}
    )
    assert unknown.status_code == 422, unknown.text


@pytest.mark.asyncio
async def test_the_journal_returns_at_most_a_hundred(anon_client, db, user):
    from app.models import CommentLog

    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    source = await _source_row(db, card["public_id"])
    for post in range(105):
        db.add(
            CommentLog(
                user_id=user.id,
                monitor_id=source.id,
                chat_id=1001,
                post_id=post,
                status="skipped",
            )
        )
    await db.commit()
    resp = await anon_client.get(f"/api/sources/{card['public_id']}/comments")
    assert len(resp.json()["entries"]) == 100
    too_many = await anon_client.get(
        f"/api/sources/{card['public_id']}/comments", params={"limit": 500}
    )
    assert too_many.status_code == 422, "потолок журнала обходится параметром"


# --------------------------------------------------------------------------
# Умолчания — одна точка правды для формы
# --------------------------------------------------------------------------


SKIP_HINT = (
    "Одна строка — одна причина пропустить пост. Пишите коротко, как заголовок: "
    "модель выбирает подходящую строку. Категорию «Обычный пост» система "
    "добавляет сама. Название выбранной категории попадает в журнал"
)


@pytest.mark.asyncio
async def test_defaults_are_the_ones_the_pipeline_uses(anon_client, db, user):
    from app.models import DEFAULT_SKIP_CATEGORIES
    from app.services.commenter_pipeline import (
        DEFAULT_REPLY_PROMPT,
        DEFAULT_WRITER_PROMPT,
    )

    await act_as(anon_client, db, user)
    resp = await anon_client.get("/api/commenter/defaults")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["writer_prompt"] == DEFAULT_WRITER_PROMPT
    assert data["replies_prompt"] == DEFAULT_REPLY_PROMPT
    assert data["skip_categories"] == DEFAULT_SKIP_CATEGORIES
    hints = data["hints"]
    assert SKIP_HINT in hints["skip_categories"]
    assert "ссыл" in hints["writer_prompt"] and "формат" in hints["writer_prompt"]
    assert hints["replies_prompt"]
    assert "20–30" in hints["daily_limit"]
    assert data["daily_limit"] == 20
    assert (data["delay_min_seconds"], data["delay_max_seconds"]) == (2, 8)


@pytest.mark.asyncio
async def test_defaults_say_what_the_cabinet_can_do(anon_client, db, user):
    await act_as(anon_client, db, user)
    bare = (await anon_client.get("/api/commenter/defaults")).json()["availability"]
    assert bare["approve"]["ok"] is False
    assert "Подключите бота на странице «Интеграция»" in bare["approve"]["hint"]
    assert bare["precheck"]["ok"] is False
    assert bare["precheck"]["hint"]

    await _bot(db, user)
    await _openrouter(db, user)
    ready = (await anon_client.get("/api/commenter/defaults")).json()["availability"]
    assert ready["approve"]["ok"] is True
    assert ready["precheck"]["ok"] is True


# --------------------------------------------------------------------------
# Разметка: исполнение чистых функций render.js в node
# --------------------------------------------------------------------------


def _node(body: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node недоступен — разметку не исполнить")
    result = subprocess.run(
        [
            node,
            "--input-type=module",
            "--eval",
            "import * as R from './static/js/render.js';\n" + body,
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert result.returncode == 0, f"не исполнилось: {result.stderr}"
    return result.stdout


async def _defaults(anon_client, db, user, *, bot=False, key=False) -> dict:
    await act_as(anon_client, db, user)
    if bot:
        await _bot(db, user)
    if key:
        await _openrouter(db, user)
    return (await anon_client.get("/api/commenter/defaults")).json()


def _fields(settings: dict | None, defaults: dict) -> str:
    return _node(
        "process.stdout.write(R.commenterFieldsMarkup("
        f"{json.dumps(settings)}, {json.dumps(defaults)}));"
    )


def _tag(markup: str, attr: str) -> str:
    """Открывающий тег элемента с данным атрибутом."""
    match = re.search(rf"<[^>]*{re.escape(attr)}[^>]*>", markup)
    assert match, f"в разметке нет элемента с {attr}"
    return match.group(0)


@pytest.mark.asyncio
async def test_the_form_has_every_commenter_field(anon_client, db, user):
    """15.33 (решение владельца 2026-12-05): «Предварительная проверка» и
    «Категории пропуска» заменены блоком «Фильтр перед ответом» — категории
    стали «Вариантами» его конструктора (форма блока — test_199)."""
    markup = _fields(None, await _defaults(anon_client, db, user))
    for label in (
        "Авто",
        "С подтверждением",
        "Фильтр перед ответом",
        "Модель автора",
        "Промпт автора",
        "Суточный лимит",
        "Задержка",
        "от",
        "до",
        "Отвечать на ответы",
        "Промпт ответов",
    ):
        assert label in markup, f"в форме Комментатора нет поля «{label}»"
    assert "data-filter-mode" in markup, "фильтр не адресуем"
    for field in (
        "mode",
        "writer_model",
        "writer_prompt",
        "daily_limit",
        "delay_min_seconds",
        "delay_max_seconds",
        "replies_enabled",
        "replies_prompt",
    ):
        assert f'data-cf="{field}"' in markup, f"поле {field} не адресуемо"
    assert "Подсказки о канале" not in markup and "channel_hint" not in markup


@pytest.mark.asyncio
async def test_the_pencil_fields_show_defaults_read_only(anon_client, db, user):
    defaults = await _defaults(anon_client, db, user)
    markup = _fields(None, defaults)
    # 15.33: категории пропуска — уже не поле с ✏️, а «Варианты» фильтра
    for field in ("writer_prompt", "replies_prompt"):
        tag = _tag(markup, f'data-cf="{field}"')
        assert "readonly" in tag, f"{field}: поле с ✏️ редактируемо сразу"
        assert f'data-unlock="{field}"' in markup, f"{field}: нет карандаша"
    assert "✏️" in markup
    # умолчание показано текстом поля, а не плейсхолдером
    first_line = defaults["writer_prompt"].split("\n")[0][:40]
    assert first_line in markup
    for hint in ("writer_prompt", "replies_prompt"):
        assert defaults["hints"][hint][:40] in markup, f"нет мини-инструкции {hint}"


@pytest.mark.asyncio
async def test_the_pencil_fields_show_the_saved_text(anon_client, db, user):
    defaults = await _defaults(anon_client, db, user)
    settings = {
        "mode": "auto",
        "writer_prompt": "Мой промпт автора",
        "replies_prompt": "",
        # 15.33: сохранённые категории видны «Вариантами» фильтра
        "filter_config": {
            **defaults["catalog"]["filter_templates"]["commenter"],
            "options": [
                {"label": "Только реклама", "when": "", "marked": True},
                {"label": "Обычный пост", "when": "", "marked": False},
            ],
        },
        "daily_limit": 20,
        "delay_min_seconds": 2,
        "delay_max_seconds": 8,
        "precheck_enabled": False,
        "replies_enabled": False,
        "writer_model": None,
    }
    markup = _fields(settings, defaults)
    assert "Мой промпт автора" in markup
    assert "Только реклама" in markup


@pytest.mark.asyncio
async def test_approve_is_unavailable_without_a_bot(anon_client, db, user):
    markup = _fields(None, await _defaults(anon_client, db, user))
    approve = _tag(markup, 'value="approve"')
    auto = _tag(markup, 'value="auto"')
    assert "disabled" in approve, "«С подтверждением» доступен без бота"
    assert "checked" in auto, "без бота выбран недоступный режим"
    assert "Подключите бота на странице «Интеграция»" in markup
    # 15.33: проверка поста — режим «Модель d1.2-ultra» фильтра
    precheck = _tag(markup, 'data-filter-mode value="model"')
    assert "disabled" in precheck, "проверка доступна без ключа OpenRouter"


@pytest.mark.asyncio
async def test_a_saved_approve_is_not_switched_to_auto_by_the_form(
    anon_client, db, user
):
    markup = _fields({"mode": "approve"}, await _defaults(anon_client, db, user))
    approve = _tag(markup, 'value="approve"')
    assert "checked" in approve and "disabled" not in approve
    assert "checked" not in _tag(markup, 'value="auto"')


@pytest.mark.asyncio
async def test_approve_is_the_default_with_a_bot(anon_client, db, user):
    markup = _fields(None, await _defaults(anon_client, db, user, bot=True, key=True))
    approve = _tag(markup, 'value="approve"')
    assert "disabled" not in approve and "checked" in approve
    assert "Подключите бота" not in markup
    assert "disabled" not in _tag(markup, 'data-filter-mode value="model"')


@pytest.mark.asyncio
async def test_the_daily_limit_has_its_risk_hint_and_no_ceiling(anon_client, db, user):
    defaults = await _defaults(anon_client, db, user)
    markup = _fields(None, defaults)
    limit = _tag(markup, 'data-cf="daily_limit"')
    assert 'min="1"' in limit and "max=" not in limit
    assert 'value="20"' in limit
    assert "20–30 в сутки повышает риск ограничений от Telegram" in markup
    for field, value in (("delay_min_seconds", "2"), ("delay_max_seconds", "8")):
        tag = _tag(markup, f'data-cf="{field}"')
        assert 'min="0"' in tag and f'value="{value}"' in tag, tag


@pytest.mark.asyncio
async def test_the_model_offers_a_searchable_list_and_free_input(anon_client, db, user):
    markup = _fields(None, await _defaults(anon_client, db, user))
    model = _tag(markup, 'data-cf="writer_model"')
    assert "list=" in model, "у модели нет списка с поиском"
    assert "<datalist" in markup
    assert "модель кабинета" in markup.lower()


@pytest.mark.asyncio
async def test_user_text_in_the_form_is_escaped(anon_client, db, user):
    defaults = await _defaults(anon_client, db, user)
    settings = {"writer_prompt": "</textarea><img src=x onerror=alert(1)>"}
    markup = _fields(settings, defaults)
    assert "<img" not in markup


def test_a_commenter_channel_row_has_the_publish_fields():
    channel = {
        "channel_id": 7,
        "chat_target": "@ai",
        "chat_title": "AI",
        "is_active": False,
        "check_status": "not_subscribed",
        "check_detail": "Подпишитесь на канал от аккаунта кабинета",
        "publish_way": "placeholder",
        "placeholder_text": "Интересно, подумаю",
    }
    markup = _node(
        f"process.stdout.write(R.commenterChannelRowMarkup({json.dumps(channel)}));"
    )
    assert "Способ публикации" in markup
    assert "Сразу готовый" in markup and "Заготовка → правка" in markup
    assert "Текст заготовки" in markup
    assert "Интересно, подумаю" in markup
    assert re.search(r'<option[^>]*value="placeholder"[^>]*selected', markup)
    # причина видна текстом, а не только во всплывающей подсказке
    assert re.search(r">[^<]*Подпишитесь на канал от аккаунта кабинета", markup)
    assert "выключен" in markup
    assert 'data-channel-row="7"' in markup
    # полей Сводки у канала Комментатора нет
    assert "channel-token-limit" not in markup and "channel-prompt" not in markup


def test_an_unchecked_commenter_channel_says_it_waits_for_the_check():
    channel = {"channel_id": 8, "chat_target": "@new", "is_active": False}
    markup = _node(
        f"process.stdout.write(R.commenterChannelRowMarkup({json.dumps(channel)}));"
    )
    assert "провер" in markup.lower()
    assert re.search(r'<option[^>]*value="ready"[^>]*selected', markup)


def test_a_journal_row_shows_what_the_owner_asked_for():
    entry = {
        "id": 1,
        "kind": "comment",
        "status": "replaced",
        "mode": "auto",
        "post_date": "2026-11-28T10:00:00+00:00",
        "chat_title": "AI Jobs",
        "post_url": "https://t.me/aijobs/5",
        "comment_url": "https://t.me/aijobs/5?comment=9",
        "post_summary": "Пост о найме",
        "precheck_verdict": "Обычный пост",
        "precheck_probability": 0.91,
        "skip_reason": None,
        "placeholder_text": "Интересно",
        "comment_text": "Хорошая мысль про найм",
        "latency_ms": 4200,
    }
    markup = _node(f"process.stdout.write(R.commentLogRowMarkup({json.dumps(entry)}));")
    for text in (
        "AI Jobs",
        "Открыть пост",
        "https://t.me/aijobs/5",
        "комментарий",
        "Пост о найме",
        "Обычный пост",
        "Интересно",
        "Хорошая мысль про найм",
        "Авто",
        "заменён",
        "https://t.me/aijobs/5?comment=9",
        "4,2",
    ):
        assert text in markup, f"в строке журнала нет «{text}»"
    reply = dict(entry, kind="reply", status="skipped", skip_reason="Реклама")
    reply_markup = _node(
        f"process.stdout.write(R.commentLogRowMarkup({json.dumps(reply)}));"
    )
    assert "ответ" in reply_markup and "Реклама" in reply_markup
    assert "пропущен" in reply_markup


def test_a_journal_row_escapes_what_came_from_telegram():
    entry = {
        "id": 2,
        "kind": "comment",
        "status": "sent",
        "mode": "approve",
        "chat_title": "<img src=x onerror=alert(1)>",
        "post_summary": "<script>alert(1)</script>",
        "comment_text": "<b>жирно</b>",
        "post_url": "javascript:alert(1)",
    }
    markup = _node(f"process.stdout.write(R.commentLogRowMarkup({json.dumps(entry)}));")
    assert "<img" not in markup and "<script" not in markup and "<b>" not in markup
    assert "javascript:" not in markup, "ссылка не из t.me стала кликабельной"


def test_the_card_of_a_commenter_has_no_run_and_no_reparse():
    def actions(source: dict) -> str:
        return _node(
            f"process.stdout.write(R.sourceActionsMarkup({json.dumps(source)}));"
        )

    commenter = actions(
        {"public_id": "c1", "action_kind": "commenter", "is_active": True}
    )
    digest = actions({"public_id": "d1", "action_kind": "digest", "is_active": True})
    for action in ('data-action="run"', 'data-action="reparse"'):
        assert action in digest, f"у Сводки пропало {action}"
        assert action not in commenter, f"у Комментатора есть {action}"
    for action in ("edit", "delete", "check", "toggle"):
        assert f'data-action="{action}"' in commenter, f"у Комментатора нет {action}"


def test_the_card_of_a_commenter_shows_mode_and_pause():
    now = "2026-11-28T12:00:00Z"
    later = "2026-11-28T15:30:00Z"
    earlier = "2026-11-28T09:00:00Z"

    def status(commenter: dict) -> str:
        source = {"action_kind": "commenter", "is_active": True, "commenter": commenter}
        return _node(
            "process.stdout.write(R.commenterStatusText("
            f"{json.dumps(source)}, new Date({json.dumps(now)})));"
        )

    paused = status({"mode": "approve", "paused_until": later})
    assert "С подтверждением" in paused and "на паузе до" in paused
    running = status({"mode": "auto", "paused_until": earlier})
    assert "Авто" in running and "на паузе" not in running


def test_render_sources_uses_the_commenter_helpers():
    render = SOURCES_JS[SOURCES_JS.index("function renderSources()") :]
    render = render[: render.index("\n}\n")]
    assert "sourceActionsMarkup(" in render
    assert "commenterStatusText(" in render
    # интервал и обратный отсчёт — только у Сводки
    assert "formatIntervalHuman" in render and "commenter" in render


# --------------------------------------------------------------------------
# Разметка index.html: первый шаг формы и журнал
# --------------------------------------------------------------------------


def _element(markup: str, element_id: str) -> str:
    match = re.search(rf'<[^>]*id="{element_id}"[^>]*>', markup)
    assert match, f"в index.html нет #{element_id}"
    return match.group(0)


def test_the_first_step_of_creation_is_the_kind():
    drawer = INDEX[INDEX.index('id="addSourceDrawer"') :]
    drawer = drawer[: drawer.index("</form>", drawer.index('id="addCommenterForm"'))]
    step = drawer.index('id="sourceKindStep"')
    assert step < drawer.index('id="addSourceForm"'), "выбор типа стоит не первым"
    for kind, label in (("digest", "Сводка"), ("commenter", "Комментатор")):
        assert f'data-source-kind="{kind}"' in drawer, f"нет выбора «{label}»"
        assert label in drawer
    # формы скрыты разметкой до выбора типа
    assert "hidden" in _element(INDEX, "addSourceForm")
    assert "hidden" in _element(INDEX, "addCommenterForm")
    assert "sourceKindStep" in SOURCES_JS and "data-source-kind" in SOURCES_JS


def test_the_digest_form_is_unchanged():
    form = INDEX[INDEX.index('id="addSourceForm"') :]
    form = form[: form.index("</form>")]
    for field in (
        "sourceTitle",
        "sourceInterval",
        "sourceAssemblyMode",
        "sourceHtmlMarkup",
        "sourceStopWords",
        "sourceAnswerPrompt",
    ):
        assert f'id="{field}"' in form, f"из формы Сводки пропало {field}"


def test_the_commenter_form_has_a_title_and_stop_words():
    """15.33 (решение владельца 2026-12-05): стоп-слова Комментатора — в
    блоке «Фильтр перед ответом» (`data-filter-field="words"`, test_199);
    отдельное поле формы убрано, чтобы списков не было два."""
    form = INDEX[INDEX.index('id="addCommenterForm"') :]
    form = form[: form.index("</form>")]
    assert 'id="commenterTitle"' in form
    assert 'id="commenterStopWords"' not in form
    assert 'id="addCommenterFields"' in form
    assert "sourceInterval" not in form, "у Комментатора интервал опроса"


def test_the_source_window_has_a_journal_with_a_status_filter():
    from app.models import COMMENT_STATUSES

    journal = INDEX[INDEX.index('id="commenterJournal"') :]
    journal = journal[: journal.index('id="commenterJournalList"')]
    assert "Журнал" in journal
    options = re.findall(r'<option value="(\w*)"', journal)
    assert set(COMMENT_STATUSES) <= set(options), (
        f"фильтр журнала знает не все статусы: {options}"
    )
    for label in (
        "пропущен",
        "ждёт подтверждения",
        "отправлен",
        "заменён",
        "не заменён",
        "отклонён",
        "ошибка",
    ):
        assert label in journal.lower(), f"в фильтре нет «{label}»"
    assert "/comments" in SOURCES_JS and "commentLogRowMarkup" in SOURCES_JS


def test_the_window_speaks_to_the_commenter_endpoints():
    assert "/api/commenter/defaults" in SOURCES_JS
    assert "/commenter`" in SOURCES_JS, (
        "правка настроек не уходит в PATCH .../commenter"
    )
    assert "publish_way" in SOURCES_JS and "placeholder_text" in SOURCES_JS


def test_the_pause_is_compared_with_now():
    """Само время паузы проверяется исполнением выше; здесь — что «сейчас»
    передаётся параметром, а не берётся внутри (иначе не проверить)."""
    render = (STATIC / "js" / "render.js").read_text(encoding="utf-8")
    assert re.search(r"export function commenterStatusText\(\s*source,\s*now", render)
