"""Модель автора привязана к провайдеру; сбой черновика виден в боте (15.14).

Баг с прода (2026-11-30): у источника-Комментатора `writer_model =
'deepseek/deepseek-v4.1-flash-1017'` — её выбрали из списка OpenRouter. Потом
владелец сделал активным Ollama Cloud. Пост пришёл, проверка прошла, а автор
упал: в Ollama ушла OpenRouter-модель → `404 Not Found` на
`https://ollama.com/v1/chat/completions`. Владелец НИЧЕГО не получил: сбой
автора в режиме «С подтверждением» писался только в журнал.

Решения владельца:

1. модель источника хранится вместе с провайдером (`writer_provider`);
2. провайдер модели ≠ активному — берётся модель кабинета активного
   провайдера, в строке журнала пометка. Старые строки без провайдера: есть
   `/` — OpenRouter, нет — Ollama (`name:tag`). Выбор — в одном месте
   (`resolve_writer`): комментарий, ответ на ответ, «Изменить» в боте;
3. «С подтверждением» + автор не написал черновик → владельцу в бот короткое
   «Черновик не готов» (канал, ссылка, причина одной строкой), без кнопок,
   одно на строку. «Авто» — как раньше, только журнал;
4. форма показывает, для какого провайдера выбрана модель, и предупреждает,
   если активен другой.
"""

import json
import re
from pathlib import Path

import httpx
import pytest
from conftest import act_as
from sqlalchemy import select
from test_176_commenter_pipeline import (
    Writer,
    _answer,
    _enqueue,
    _harness,
    _one,
    _pipeline,
    _run,
    _seed,
    _uid,
)
from test_178_commenter_bot import _bot, _connect, _keyboard, _public, _worker
from test_180_commenter_ui import _commenter, _fields, _patch

from app.models import CommenterSettings, CommentLog, MonitorChannel

ROOT = Path(__file__).resolve().parents[1]
PROD_MODEL = "deepseek/deepseek-v4.1-flash-1017"  # ID OpenRouter: со слешем
OLLAMA_OWN = "deepseek-v4.1-flash:1017"  # имя Ollama: name:tag, без слеша
OLLAMA_CABINET = "gpt-oss:120b"  # модель кабинета Ollama из _seed
OPENROUTER_CABINET = "cabinet/model"  # модель кабинета OpenRouter из _seed
OLLAMA_URL = "https://ollama.com/v1/chat/completions"


def _has_provider_column() -> None:
    assert "writer_provider" in CommenterSettings.__table__.columns, (
        "у commenter_settings нет колонки writer_provider — модель источника "
        "хранится без провайдера"
    )


# --------------------------------------------------------------------------
# 1. Воспроизведение прода
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prod_openrouter_model_with_active_ollama_takes_the_cabinet_model(
    _env, db, db_engine, user, monkeypatch
):
    """Ровно прод: модель OpenRouter-формата, активен Ollama, режим «С
    подтверждением», способ А. Настоящий вызов Ollama под подменённым
    транспортом фиксирует фактический URL и модель запроса."""
    from app.services import llm

    pipeline = _pipeline()
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append({"url": str(request.url), "model": body.get("model")})
        if "/" in (body.get("model") or ""):
            # так ответило настоящее облако на чужую модель
            return httpx.Response(404, json={"error": "model not found"})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": _answer()}}],
                "usage": {"total_tokens": 50},
            },
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        pipeline,
        "llm_caller_for",
        lambda integration, secrets, **kw: llm.llm_caller_for(
            integration, secrets, transport=transport
        ),
    )
    source, channel, _ = await _seed(
        db, user, mode="approve", provider="ollama", writer_model=PROD_MODEL
    )
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)

    await _run(h, db, None)  # без подставного caller — настоящий путь

    assert seen, "автор не вызван"
    assert seen[0]["url"] == OLLAMA_URL, seen
    assert seen[0]["model"] == OLLAMA_CABINET, (
        f"в Ollama ушла модель {seen[0]['model']!r} — модель источника выбрана "
        "для OpenRouter, должна была уйти модель кабинета Ollama"
    )
    entry = await _one(db, user)
    assert entry.status == "awaiting", (entry.status, entry.error)
    assert (entry.provider, entry.model) == ("ollama", OLLAMA_CABINET)
    note = entry.error or ""
    assert "выбрана для OpenRouter" in note, note
    assert "Ollama Cloud" in note and "модель кабинета" in note, note
    assert OLLAMA_CABINET in note, note


# --------------------------------------------------------------------------
# 2. Выбор модели
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_matching_provider_keeps_the_source_model(_env, db, db_engine, user):
    _has_provider_column()
    source, channel, _ = await _seed(
        db,
        user,
        provider="ollama",
        writer_model=OLLAMA_OWN,
        writer_provider="ollama",
    )
    await _enqueue(db, user, source, channel)
    writer = Writer()

    await _run(_harness(db_engine), db, writer)

    assert writer.calls[0]["model"] == OLLAMA_OWN
    entry = await _one(db, user)
    assert entry.model == OLLAMA_OWN
    assert "модель кабинета" not in (entry.error or "")


@pytest.mark.asyncio
async def test_stored_provider_beats_the_shape_of_the_id(_env, db, db_engine, user):
    """Сохранённый провайдер главнее формы ID: у Ollama бывают имена со
    слешем (`team/model:7b`)."""
    _has_provider_column()
    source, channel, _ = await _seed(
        db,
        user,
        provider="ollama",
        writer_model="team/model:7b",
        writer_provider="ollama",
    )
    await _enqueue(db, user, source, channel)
    writer = Writer()

    await _run(_harness(db_engine), db, writer)

    assert writer.calls[0]["model"] == "team/model:7b"


@pytest.mark.asyncio
async def test_old_row_with_slash_and_active_ollama_takes_the_cabinet_model(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(
        db, user, provider="ollama", writer_model="openai/gpt-4o-mini"
    )
    await _enqueue(db, user, source, channel)
    writer = Writer()

    await _run(_harness(db_engine), db, writer)

    assert writer.calls[0]["model"] == OLLAMA_CABINET
    assert "выбрана для OpenRouter" in ((await _one(db, user)).error or "")


@pytest.mark.asyncio
async def test_old_row_without_slash_and_active_openrouter_takes_the_cabinet_model(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(
        db, user, provider="openrouter", writer_model=OLLAMA_OWN
    )
    await _enqueue(db, user, source, channel)
    writer = Writer()

    await _run(_harness(db_engine), db, writer)

    assert writer.calls[0]["model"] == OPENROUTER_CABINET
    entry = await _one(db, user)
    assert entry.model == OPENROUTER_CABINET
    note = entry.error or ""
    assert "выбрана для Ollama Cloud" in note and "активен OpenRouter" in note, note


@pytest.mark.asyncio
async def test_a_reply_to_a_reply_uses_the_same_choice(db, db_engine, user):
    from test_179_commenter_replies import _human, _replies, _reply_answer, _setup

    env = await _setup(db, db_engine, user, provider="ollama", writer_model=PROD_MODEL)
    await env.fire(_human())
    writer = Writer(_reply_answer())

    await env.run(db, writer)

    assert writer.calls, "автор ответа не вызван"
    assert writer.calls[0]["model"] == OLLAMA_CABINET
    rows = await _replies(db, user)
    assert len(rows) == 1
    assert rows[0].model == OLLAMA_CABINET
    assert "модель кабинета" in (rows[0].error or ""), rows[0].error


@pytest.mark.asyncio
async def test_edit_in_the_bot_uses_the_same_choice(_env, db, user):
    from app.services.commenter_bot import CommenterBot

    source, channel, _ = await _seed(
        db, user, mode="approve", provider="ollama", writer_model=PROD_MODEL
    )
    entry = CommentLog(
        user_id=_uid(user),
        monitor_id=source.id,
        channel_id=channel.id,
        chat_id=channel.chat_id,
        post_id=42,
        chat_title="Канал",
        comment_text="Черновик",
        status="awaiting",
        mode="approve",
    )
    db.add(entry)
    await db.commit()
    writer = Writer(json.dumps({"comment": "Короче"}, ensure_ascii=False))

    text = (await CommenterBot()._rewrite(db, entry, "короче", writer)).text

    assert text == "Короче"
    assert writer.calls[0]["model"] == OLLAMA_CABINET, writer.calls[0]["model"]
    assert "response_format" not in writer.calls[0], "Ollama не умеет схему"


# --------------------------------------------------------------------------
# 3. Сохранение: модель вместе с провайдером
# --------------------------------------------------------------------------


async def _row(db) -> CommenterSettings:
    db.expire_all()
    return (await db.scalars(select(CommenterSettings))).one()


@pytest.mark.asyncio
async def test_saving_the_model_saves_its_provider(anon_client, db, user):
    _has_provider_column()
    from app.services.integrations import save_integration_secrets

    await act_as(anon_client, db, user)
    card = await _commenter(
        anon_client,
        mode="auto",
        writer_model="openai/gpt-4o-mini",
        writer_provider="openrouter",
    )
    assert card["commenter"]["writer_provider"] == "openrouter"
    assert (await _row(db)).writer_provider == "openrouter"

    saved = await _patch(
        anon_client,
        card["public_id"],
        writer_model=OLLAMA_OWN,
        writer_provider="ollama",
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["commenter"]["writer_provider"] == "ollama"
    row = await _row(db)
    assert (row.writer_model, row.writer_provider) == (OLLAMA_OWN, "ollama")

    # провайдер не прислан — тот, что активен в кабинете
    await save_integration_secrets(db, _uid(user), ollama_api_key="ol-key")
    switched = await anon_client.post("/api/llm-provider", json={"provider": "ollama"})
    assert switched.status_code == 200, switched.text
    saved = await _patch(anon_client, card["public_id"], writer_model="qwen3:32b")
    assert saved.json()["commenter"]["writer_provider"] == "ollama"
    assert (await _row(db)).writer_provider == "ollama"

    # правка без модели провайдер не трогает
    await _patch(anon_client, card["public_id"], daily_limit=7)
    assert (await _row(db)).writer_provider == "ollama"

    # пустая модель — провайдер тоже пуст
    saved = await _patch(anon_client, card["public_id"], writer_model="  ")
    assert saved.json()["commenter"]["writer_model"] is None
    assert saved.json()["commenter"]["writer_provider"] is None
    row = await _row(db)
    assert (row.writer_model, row.writer_provider) == (None, None)


@pytest.mark.asyncio
async def test_unknown_provider_is_refused(anon_client, db, user):
    await act_as(anon_client, db, user)
    created = await anon_client.post(
        "/api/sources",
        json={
            "title": "Комменты",
            "action_kind": "commenter",
            "commenter": {
                "mode": "auto",
                "writer_model": "x",
                "writer_provider": "gpt",
            },
        },
    )
    assert created.status_code == 422, created.text


@pytest.mark.asyncio
async def test_defaults_tell_the_form_the_active_provider(anon_client, db, user):
    await act_as(anon_client, db, user)
    defaults = (await anon_client.get("/api/commenter/defaults")).json()
    assert defaults.get("active_provider") == "openrouter", defaults


def test_migration_0028_only_expands_and_claude_md_knows_it():
    found = sorted((ROOT / "alembic" / "versions").glob("0028_*.py"))
    assert found, "нет ревизии 0028 (writer_provider)"
    source = found[0].read_text(encoding="utf-8")
    assert "writer_provider" in source and "add_column" in source
    assert "drop_column" not in source, "ревизия 0028 обязана только расширять"
    assert "raise" in source.split("def downgrade")[1], "downgrade обязан бросать"
    claude = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    # Точное «28 ревизий» стало ложью с 0029 (15.17) — как в test_179, здесь
    # только «0028 учтена»; число с деревом сверяют свипы test_120/test_164.
    head = re.search(r"(\d+) ревизий, head `(\d{4})`", claude)
    assert head and int(head.group(2)) >= 28, "CLAUDE.md не знает о ревизии 0028"


# --------------------------------------------------------------------------
# 4. «С подтверждением»: сбой автора приходит в бот
# --------------------------------------------------------------------------


def _http_404() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", OLLAMA_URL)
    response = httpx.Response(404, request=request)
    return httpx.HTTPStatusError(
        f"Client error '404 Not Found' for url '{OLLAMA_URL}'\nFor more "
        "information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/404",
        request=request,
        response=response,
    )


async def _failing(db, db_engine, user, monkeypatch, *, mode, **seed):
    bot = _bot(monkeypatch)
    _public(monkeypatch)
    source, channel, _ = await _seed(db, user, mode=mode, **seed)
    stored = await db.get(MonitorChannel, channel.id)
    stored.chat_title = "Канал <b>&"
    await db.commit()
    await _connect(db, user, bot)
    worker, _client = _worker(db_engine)
    await _enqueue(db, user, source, channel)
    return bot, worker


@pytest.mark.asyncio
async def test_approve_mode_author_failure_tells_the_owner_once(
    db, db_engine, user, monkeypatch
):
    bot, worker = await _failing(db, db_engine, user, monkeypatch, mode="approve")
    writer = Writer(fail=_http_404())

    await worker.run_jobs(db, llm_caller=writer)
    await worker.run_jobs(db, llm_caller=writer)  # повтор не дублирует

    entry = await _one(db, user)
    assert entry.status == "error", (entry.status, entry.error)
    sent = bot.of("sendMessage")
    assert len(sent) == 1, f"ждали одно сообщение о сбое, ушло {len(sent)}"
    text = sent[0]["text"]
    assert "Черновик не готов" in text, text
    assert "Канал &lt;b&gt;&amp;" in text, "название канала не экранировано"
    assert 'href="https://t.me/chan/42"' in text and "Открыть пост" in text, text
    assert "404" in text, "нет причины"
    assert "ollama.com" not in text and "mozilla" not in text, (
        "в причине URL API — владельцу он ничего не скажет"
    )
    assert "Traceback" not in text
    assert not _keyboard(sent[0]), "у сообщения о сбое кнопки"


@pytest.mark.asyncio
async def test_approve_mode_without_a_key_also_tells_the_owner(
    db, db_engine, user, monkeypatch
):
    bot, worker = await _failing(
        db, db_engine, user, monkeypatch, mode="approve", openrouter_key=False
    )

    await worker.run_jobs(db, llm_caller=Writer())

    sent = bot.of("sendMessage")
    assert len(sent) == 1, sent
    assert "Черновик не готов" in sent[0]["text"]
    assert "нет ключа OpenRouter" in sent[0]["text"]


@pytest.mark.asyncio
async def test_auto_mode_author_failure_stays_in_the_journal(
    db, db_engine, user, monkeypatch
):
    bot, worker = await _failing(db, db_engine, user, monkeypatch, mode="auto")

    await worker.run_jobs(db, llm_caller=Writer(fail=_http_404()))

    entry = await _one(db, user)
    assert entry.status == "error"
    assert not bot.of("sendMessage"), "в «Авто» о сбое черновика бот не пишет"


@pytest.mark.asyncio
async def test_author_skip_is_not_a_failure(db, db_engine, user, monkeypatch):
    bot, worker = await _failing(db, db_engine, user, monkeypatch, mode="approve")

    await worker.run_jobs(
        db, llm_caller=Writer(_answer(skip=True, reason="не про нас", comment=""))
    )

    assert (await _one(db, user)).status == "skipped"
    assert not bot.of("sendMessage"), "пропуск автором — решение, а не сбой"


# --------------------------------------------------------------------------
# 5. Форма
# --------------------------------------------------------------------------


def _defaults(active: str) -> dict:
    return {"hints": {}, "availability": {}, "active_provider": active}


def test_the_form_shows_the_provider_of_the_model_and_warns_on_mismatch():
    settings = {"writer_model": PROD_MODEL, "writer_provider": "openrouter"}

    other = _fields(settings, _defaults("ollama"))
    assert "· OpenRouter" in other, "не видно, для какого провайдера модель"
    assert "Активен другой провайдер — будет использована модель кабинета" in other

    same = _fields(settings, _defaults("openrouter"))
    assert "· OpenRouter" in same
    assert "Активен другой провайдер" not in same

    empty = _fields(
        {"writer_model": None, "writer_provider": None}, _defaults("ollama")
    )
    assert "Активен другой провайдер" not in empty
    assert "· OpenRouter" not in empty and "· Ollama" not in empty


def test_the_form_sends_the_provider_of_the_shown_list():
    js = (ROOT / "static" / "js" / "sources.js").read_text(encoding="utf-8")
    collect = re.search(r"function collectCommenterFields[\s\S]+?\n}\n", js)
    assert collect, "нет collectCommenterFields"
    assert "writer_provider" in collect.group(0), (
        "форма не передаёт провайдера, чей список моделей показан"
    )


@pytest.mark.asyncio
async def test_old_rows_get_their_provider_by_the_shape_of_the_id(
    anon_client, db, user
):
    """Строка до 15.14 (провайдера нет): карточка выводит его по форме ID —
    иначе форма не показала бы, что модель чужая."""
    _has_provider_column()
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto", writer_model=PROD_MODEL)
    row = await _row(db)
    row.writer_provider = None
    await db.commit()
    sources = (await anon_client.get("/api/sources")).json()["sources"]
    listed = next(s for s in sources if s["public_id"] == card["public_id"])
    assert listed["commenter"]["writer_provider"] == "openrouter"
