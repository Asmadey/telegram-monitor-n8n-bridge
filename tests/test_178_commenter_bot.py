"""Бот с кнопками Комментатора (задача 15.9).

Режим «С подтверждением» (15.8) оставлял строку журнала `awaiting` и звал
заглушку. Здесь — настоящий бот, по решениям владельца (`docs/PLAN.md`,
раздел 19):

- сообщение на подтверждение: суть поста цитатой, канал, «Открыть пост»,
  черновик и три кнопки «Отправить / Изменить / Отклонить»;
- «Отправить»: способ А публикует, способ Б заменяет заготовку; «Отклонить» —
  `rejected`, заготовка Б остаётся; «Изменить» → «Введите комментарий» → текст
  → LLM переписывает черновик с учётом указания → снова три кнопки; ввод с `=`
  уходит дословно, без LLM; правка проходит `forbidden_content`;
- кнопки живут 24 часа; повторное «Отправить» второй раз не шлёт;
- webhook ставится при сохранении токена и снимается при удалении; вход
  проверяется путём, секретом заголовка и отправителем (`telegram_sender_id`);
- web только ставит задачу `bot_action`, выполняет воркер.

Граница с Bot API — `httpx.MockTransport` (живой Telegram не вызывается),
граница с MTProto — двойник клиента под настоящим шлюзом и слоем 15.4, модель
— подставной caller. Очередь, конвейер, webhook-маршрут и журналы настоящие.
"""

import datetime
import importlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_176_commenter_pipeline import (
    WRITTEN,
    Classifier,
    FakeClient,
    Gateway,
    Recorder,
    Writer,
    _answer,
    _enqueue,
    _now,
    _one,
    _seed,
    _uid,
)

from app.config import get_settings
from app.models import CommentLog, Integration, Job

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "123456:TEST-bot-token"
OWNER = 555000111  # личный id владельца = telegram_sender_id
STRANGER = 999000222
PUBLIC = "https://api.example.com"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
REWRITTEN = "Срок во втором пункте и правда смелый — а что с тестами?"


def _module(name: str):
    """Модуль — через поиск: в красной фазе тест падает на assert с
    причиной, а не на ImportError при сборке."""
    spec = importlib.util.find_spec(name)
    assert spec is not None, f"нет модуля {name.replace('.', '/')}.py"
    return importlib.import_module(name)


# --------------------------------------------------------------------------
# Двойник Bot API
# --------------------------------------------------------------------------


class BotApi:
    """Bot API по HTTPS: записывает каждый вызов, на sendMessage отдаёт id."""

    def __init__(self):
        self.calls: list[dict] = []
        self.next_id = 900

    def handler(self, request: httpx.Request) -> httpx.Response:
        head, method = request.url.path.rsplit("/", 1)
        token = head.lstrip("/").removeprefix("bot")
        body = json.loads(request.content or b"{}")
        self.calls.append({"method": method, "token": token, "json": body})
        if method == "sendMessage":
            self.next_id += 1
            return httpx.Response(
                200, json={"ok": True, "result": {"message_id": self.next_id}}
            )
        return httpx.Response(200, json={"ok": True, "result": True})

    def of(self, method: str) -> list[dict]:
        return [c["json"] for c in self.calls if c["method"] == method]

    def texts(self) -> list[str]:
        return [
            c["json"].get("text", "")
            for c in self.calls
            if c["method"] in ("sendMessage", "editMessageText")
        ]


def _bot(monkeypatch) -> BotApi:
    bot_api = _module("app.services.bot_api")
    assert hasattr(bot_api, "transport"), (
        "у bot_api нет точки подмены транспорта `transport` — тест не может "
        "перехватить Bot API"
    )
    fake = BotApi()
    monkeypatch.setattr(bot_api, "transport", httpx.MockTransport(fake.handler))
    return fake


def _public(monkeypatch, value: str | None = PUBLIC) -> None:
    for name in ("API_ORIGIN", "APP_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    if value is not None:
        monkeypatch.setenv("API_ORIGIN", value)
    get_settings.cache_clear()


def _keyboard(payload: dict) -> list[dict]:
    markup = payload.get("reply_markup") or {}
    if isinstance(markup, str):
        markup = json.loads(markup)
    return [b for row in markup.get("inline_keyboard") or [] for b in row]


async def _jobs(db, kind: str = "bot_action") -> list[Job]:
    db.expire_all()
    return list(await db.scalars(select(Job).where(Job.kind == kind)))


async def _integration(db, user) -> Integration:
    db.expire_all()
    return (
        await db.scalars(select(Integration).where(Integration.user_id == _uid(user)))
    ).one()


# --------------------------------------------------------------------------
# Посев: источник в режиме подтверждения, бот подключён
# --------------------------------------------------------------------------


async def _connect(db, user, bot: BotApi, sender: str = str(OWNER)):
    """Сохранить токен и получателя и поставить webhook тем же путём, что и
    «Интеграции»; путь и секрет — из настоящего вызова setWebhook."""
    from app.services.integrations import (
        save_integration_secrets,
        update_integration_config,
    )

    bot_api = _module("app.services.bot_api")
    await save_integration_secrets(db, _uid(user), bot_token=TOKEN)
    await update_integration_config(db, _uid(user), {"telegram_sender_id": sender})
    await bot_api.install_webhook(db, _uid(user))
    hooks = bot.of("setWebhook")
    assert hooks, "webhook не поставлен"
    url, secret = hooks[-1]["url"], hooks[-1]["secret_token"]
    return url.rsplit("/", 1)[-1], secret


class Flow:
    def __init__(self, worker, client, bot, writer, path, secret):
        self.worker = worker
        self.client = client
        self.bot = bot
        self.writer = writer
        self.path = path
        self.secret = secret

    async def run(self, db):
        return await self.worker.run_jobs(db, llm_caller=self.writer)


def _worker(db_engine):
    from app.worker import Worker

    client = FakeClient()
    worker = Worker(
        pool=None,
        sessionmaker=async_sessionmaker(db_engine, expire_on_commit=False),
        telegram=Gateway(client),
    )
    worker.commenter.decisions = Classifier(None)
    worker.commenter.alert = Recorder()
    return worker, client


async def _awaiting(db, db_engine, monkeypatch, user, *, way="ready", answers=()):
    """Пост прошёл конвейер в режиме подтверждения: строка `awaiting`, бот
    прислал сообщение с кнопками."""
    bot = _bot(monkeypatch)
    _public(monkeypatch)
    source, channel, _ = await _seed(db, user, way=way, mode="approve")
    path, secret = await _connect(db, user, bot)
    worker, client = _worker(db_engine)
    writer = Writer(_answer(), *answers)
    await _enqueue(db, user, source, channel)
    flow = Flow(worker, client, bot, writer, path, secret)
    await flow.run(db)
    entry = await _one(db, user)
    assert entry.status == "awaiting", (entry.status, entry.error)
    # снимок полей: после `expire_all` обращение к ORM-полю — ленивая
    # загрузка, то есть MissingGreenlet в async-сессии
    return flow, SimpleNamespace(id=entry.id, bot_message_id=entry.bot_message_id)


def _callback(entry_id: int, action: str, *, sender: int = OWNER, message_id=None):
    return {
        "update_id": 1,
        "callback_query": {
            "id": f"cb-{action}-{entry_id}",
            "from": {"id": sender, "is_bot": False, "first_name": "Owner"},
            "message": {
                "message_id": message_id or 901,
                "chat": {"id": sender, "type": "private"},
            },
            "data": f"cm:{action}:{entry_id}",
        },
    }


def _text(text: str, *, sender: int = OWNER):
    return {
        "update_id": 2,
        "message": {
            "message_id": 77,
            "from": {"id": sender, "is_bot": False, "first_name": "Owner"},
            "chat": {"id": sender, "type": "private"},
            "date": 1,
            "text": text,
        },
    }


async def _post(client, flow: Flow, update: dict, *, secret=None, path=None):
    return await client.post(
        f"/api/bot/webhook/{path or flow.path}",
        json=update,
        headers={SECRET_HEADER: flow.secret if secret is None else secret},
    )


# --------------------------------------------------------------------------
# 1. Webhook: постановка и снятие
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_saving_token_installs_webhook_with_secret_and_random_path(
    anon_client, db, user, monkeypatch
):
    from tests.conftest import act_as

    bot = _bot(monkeypatch)
    _public(monkeypatch)
    await act_as(anon_client, db, user)

    resp = await anon_client.post(
        "/api/telegram-forward", json={"bot_token": TOKEN, "sender_id": str(OWNER)}
    )

    assert resp.status_code == 200, resp.text
    hooks = bot.of("setWebhook")
    assert len(hooks) == 1, f"сохранение токена не поставило webhook: {bot.calls}"
    hook = hooks[0]
    assert [c["token"] for c in bot.calls if c["method"] == "setWebhook"] == [TOKEN]
    prefix = f"{PUBLIC}/api/bot/webhook/"
    assert hook["url"].startswith(prefix), hook["url"]
    path = hook["url"][len(prefix) :]
    assert len(path) >= 32, "путь webhook не похож на случайный токен"
    assert len(hook.get("secret_token") or "") >= 32, "у webhook нет секрета"
    assert set(hook.get("allowed_updates") or []) == {"message", "callback_query"}

    row = await _integration(db, user)
    assert row.bot_webhook_path == path
    from app.security.crypto import decrypt

    assert row.bot_webhook_secret_encrypted, "секрет не сохранён"
    assert row.bot_webhook_secret_encrypted != hook["secret_token"], (
        "секрет webhook лежит в базе открытым текстом"
    )
    assert decrypt(row.bot_webhook_secret_encrypted) == hook["secret_token"]

    body = resp.json()
    assert body["webhook"]["active"] is True, body
    assert hook["secret_token"] not in resp.text, "секрет webhook ушёл в ответ"
    assert path not in resp.text, "путь webhook ушёл в ответ"


@pytest.mark.asyncio
async def test_without_public_address_webhook_is_not_set_and_reason_is_shown(
    anon_client, db, user, monkeypatch
):
    from tests.conftest import act_as

    bot = _bot(monkeypatch)
    _public(monkeypatch, None)
    await act_as(anon_client, db, user)

    resp = await anon_client.post(
        "/api/telegram-forward", json={"bot_token": TOKEN, "sender_id": str(OWNER)}
    )

    assert resp.status_code == 200, resp.text
    assert not bot.of("setWebhook"), "webhook поставлен без публичного адреса"
    status = resp.json()["webhook"]
    assert status["active"] is False
    assert "API_ORIGIN" in status["reason"], status


@pytest.mark.asyncio
async def test_clearing_token_removes_webhook(anon_client, db, user, monkeypatch):
    from tests.conftest import act_as

    bot = _bot(monkeypatch)
    _public(monkeypatch)
    await act_as(anon_client, db, user)
    await anon_client.post(
        "/api/telegram-forward", json={"bot_token": TOKEN, "sender_id": str(OWNER)}
    )

    resp = await anon_client.post("/api/telegram-forward", json={"bot_token": ""})

    assert resp.status_code == 200, resp.text
    removed = [c for c in bot.calls if c["method"] == "deleteWebhook"]
    assert removed, "удаление токена не сняло webhook"
    assert removed[-1]["token"] == TOKEN, "webhook снимали не тем токеном"
    row = await _integration(db, user)
    assert row.bot_webhook_path is None
    assert row.bot_webhook_secret_encrypted is None
    assert resp.json()["webhook"]["active"] is False


# --------------------------------------------------------------------------
# 2. Вход webhook: путь, секрет, отправитель
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_rejects_unknown_path_and_wrong_secret(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)
    update = _callback(entry.id, "send")

    unknown = await _post(raw_client, flow, update, path="x" * 43)
    wrong = await _post(raw_client, flow, update, secret="not-the-secret")
    missing = await raw_client.post(f"/api/bot/webhook/{flow.path}", json=update)

    # чужое — 404 (правило проекта): ответ не подтверждает, что путь есть
    assert unknown.status_code == 404, unknown.text
    assert wrong.status_code == 404, wrong.text
    assert missing.status_code == 404, missing.text
    assert not await _jobs(db), "апдейт без верного пути/секрета поставил задачу"


@pytest.mark.asyncio
async def test_update_from_foreign_chat_is_accepted_and_dropped(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)

    button = await _post(raw_client, flow, _callback(entry.id, "send", sender=STRANGER))
    text = await _post(raw_client, flow, _text("=Мой текст", sender=STRANGER))

    # 200, а не отказ: иначе Telegram будет повторять апдейт
    assert button.status_code == 200, button.text
    assert text.status_code == 200, text.text
    assert not await _jobs(db), "апдейт чужого chat_id поставил задачу"
    assert not (button.json() or {}).get("method"), "чужому ответили через бота"


@pytest.mark.asyncio
async def test_callback_with_foreign_entry_id_does_nothing(
    raw_client, db, db_engine, user, user_b, monkeypatch
):
    flow, _ = await _awaiting(db, db_engine, monkeypatch, user)
    foreign = CommentLog(
        user_id=_uid(user_b),
        chat_id=-100777,
        post_id=1,
        status="awaiting",
        comment_text="чужой черновик",
    )
    db.add(foreign)
    await db.commit()

    resp = await _post(raw_client, flow, _callback(foreign.id, "send"))

    assert resp.status_code == 200, resp.text
    assert not await _jobs(db), "кнопка с id чужой строки поставила задачу"


@pytest.mark.asyncio
async def test_button_is_answered_by_web_and_executed_by_worker(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)

    resp = await _post(raw_client, flow, _callback(entry.id, "send"))

    assert resp.status_code == 200, resp.text
    # кнопка не «крутится»: ответ на callback уходит сразу, в ответе webhook
    assert resp.json().get("method") == "answerCallbackQuery", resp.json()
    assert resp.json().get("callback_query_id") == f"cb-send-{entry.id}"
    jobs = await _jobs(db)
    assert len(jobs) == 1 and jobs[0].status == "pending", "web не поставил задачу"
    assert json.loads(jobs[0].payload_json)["entry_id"] == entry.id
    assert not flow.client.sent, (
        "web отправил комментарий сам — MTProto только у воркера"
    )


# --------------------------------------------------------------------------
# 3. Сообщение на подтверждение
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notify_approval_sends_quote_channel_link_draft_and_three_buttons(
    db, user, monkeypatch
):
    bot = _bot(monkeypatch)
    _public(monkeypatch)
    from app.services.integrations import (
        save_integration_secrets,
        update_integration_config,
    )

    await save_integration_secrets(db, _uid(user), bot_token=TOKEN)
    await update_integration_config(db, _uid(user), {"telegram_sender_id": str(OWNER)})
    entry = CommentLog(
        user_id=_uid(user),
        chat_id=-1001234,
        post_id=42,
        chat_title="Канал <script>",
        post_url="https://t.me/chan/42",
        post_summary="Суть: <b>жирно</b> & сроки",
        comment_text="Черновик <i>с тегом</i>",
        status="awaiting",
    )
    db.add(entry)
    await db.commit()

    from app.services.commenter_pipeline import notify_approval

    await notify_approval(db, entry)

    sent = bot.of("sendMessage")
    assert len(sent) == 1, bot.calls
    msg = sent[0]
    assert str(msg["chat_id"]) == str(OWNER)
    assert msg.get("parse_mode") == "HTML"
    text = msg["text"]
    assert "<blockquote>Суть: &lt;b&gt;жирно&lt;/b&gt; &amp; сроки</blockquote>" in text
    assert "Канал &lt;script&gt;" in text and "<script>" not in text
    assert '<a href="https://t.me/chan/42">Открыть пост</a>' in text
    assert "Черновик &lt;i&gt;с тегом&lt;/i&gt;" in text
    buttons = _keyboard(msg)
    assert [b["text"] for b in buttons] == ["Отправить", "Изменить", "Отклонить"]
    assert [b["callback_data"] for b in buttons] == [
        f"cm:send:{entry.id}",
        f"cm:edit:{entry.id}",
        f"cm:reject:{entry.id}",
    ]
    stored = await _one(db, user)
    assert stored.bot_message_id == 901
    assert stored.status == "awaiting"


@pytest.mark.asyncio
async def test_notify_without_bot_keeps_awaiting_with_reason(db, user, monkeypatch):
    bot = _bot(monkeypatch)
    entry = CommentLog(
        user_id=_uid(user), chat_id=-1001234, post_id=42, status="awaiting"
    )
    db.add(entry)
    await db.commit()

    from app.services.commenter_pipeline import notify_approval

    await notify_approval(db, entry)

    assert not bot.calls
    stored = await _one(db, user)
    assert stored.status == "awaiting"
    assert "бот" in (stored.error or "").lower(), stored.error


@pytest.mark.asyncio
async def test_pipeline_in_approve_mode_sends_the_bot_message(
    db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)

    sent = flow.bot.of("sendMessage")
    assert len(sent) == 1, "конвейер не прислал сообщение на подтверждение"
    assert WRITTEN in sent[0]["text"]
    assert entry.bot_message_id == 901


# --------------------------------------------------------------------------
# 4. Кнопки
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_way_a_publishes_and_edits_bot_message(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)

    await _post(raw_client, flow, _callback(entry.id, "send"))
    await flow.run(db)

    assert [m["text"] for m in flow.client.sent] == [WRITTEN]
    done = await _one(db, user)
    assert done.status == "sent", (done.status, done.error)
    edits = flow.bot.of("editMessageText")
    assert edits, "бот не поправил своё сообщение"
    last = edits[-1]
    assert last["message_id"] == entry.bot_message_id
    assert "Отправлено" in last["text"]
    assert done.comment_url and done.comment_url in last["text"]
    assert not _keyboard(last), "после отправки кнопки остались"
    jobs = await _jobs(db)
    assert [j.status for j in jobs] == ["done"]


@pytest.mark.asyncio
async def test_send_way_b_replaces_placeholder(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user, way="placeholder")
    assert len(flow.client.sent) == 1, "заготовка способа Б не висит в группе"

    await _post(raw_client, flow, _callback(entry.id, "send"))
    await flow.run(db)

    assert len(flow.client.sent) == 1, "«Отправить» способа Б написал второе сообщение"
    assert [e["text"] for e in flow.client.edited] == [WRITTEN]
    done = await _one(db, user)
    assert done.status == "replaced", (done.status, done.error)
    assert "заменена" in flow.bot.of("editMessageText")[-1]["text"].lower()


@pytest.mark.asyncio
async def test_reject_marks_rejected_and_placeholder_stays(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user, way="placeholder")

    await _post(raw_client, flow, _callback(entry.id, "reject"))
    await flow.run(db)

    done = await _one(db, user)
    assert done.status == "rejected"
    assert done.comment_message_id is not None, "заготовка пропала из журнала"
    assert not flow.client.edited, "«Отклонить» тронул заготовку"
    assert len(flow.client.sent) == 1
    last = flow.bot.of("editMessageText")[-1]
    assert "Отклонено" in last["text"]
    assert not _keyboard(last)


@pytest.mark.asyncio
async def test_edit_asks_for_input_then_llm_rewrites_with_instruction(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(
        db,
        db_engine,
        monkeypatch,
        user,
        answers=(json.dumps({"comment": REWRITTEN}, ensure_ascii=False),),
    )
    first_message = entry.bot_message_id

    await _post(raw_client, flow, _callback(entry.id, "edit"))
    await flow.run(db)

    asked = flow.bot.of("sendMessage")[-1]
    assert "Введите комментарий" in asked["text"]
    waiting = await _one(db, user)
    assert waiting.bot_state == "awaiting_input"
    assert waiting.status == "awaiting"

    instruction = "короче и закончи вопросом про тесты"
    resp = await _post(raw_client, flow, _text(instruction))
    assert resp.status_code == 200
    await flow.run(db)

    assert len(flow.writer.calls) == 2, "LLM не вызвана для правки"
    prompt = json.dumps(flow.writer.calls[-1], ensure_ascii=False)
    assert WRITTEN in prompt, "LLM не получила черновик"
    assert instruction in prompt, "LLM не получила указание владельца"
    done = await _one(db, user)
    assert done.comment_text == REWRITTEN
    assert done.bot_state is None
    assert done.status == "awaiting"
    again = flow.bot.of("sendMessage")[-1]
    assert REWRITTEN in again["text"]
    assert [b["text"] for b in _keyboard(again)] == [
        "Отправить",
        "Изменить",
        "Отклонить",
    ]
    assert done.bot_message_id != first_message
    stripped = [
        c
        for c in flow.bot.of("editMessageReplyMarkup")
        if c["message_id"] == first_message
    ]
    assert stripped, "у прежнего сообщения остались кнопки"
    assert not flow.client.sent, "правка отправила комментарий без «Отправить»"


@pytest.mark.asyncio
async def test_input_starting_with_equals_goes_verbatim_without_llm(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)
    await _post(raw_client, flow, _callback(entry.id, "edit"))
    await flow.run(db)

    await _post(raw_client, flow, _text("=Ровно так и отправь."))
    await flow.run(db)

    assert len(flow.writer.calls) == 1, "ввод с «=» ушёл в LLM"
    done = await _one(db, user)
    assert done.comment_text == "Ровно так и отправь."
    again = flow.bot.of("sendMessage")[-1]
    assert "Ровно так и отправь." in again["text"]
    assert len(_keyboard(again)) == 3

    await _post(raw_client, flow, _callback(entry.id, "send"))
    await flow.run(db)
    assert [m["text"] for m in flow.client.sent] == ["Ровно так и отправь."]


@pytest.mark.asyncio
async def test_edit_with_link_is_refused_with_reason(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)
    await _post(raw_client, flow, _callback(entry.id, "edit"))
    await flow.run(db)

    await _post(raw_client, flow, _text("=Подробности на https://example.com"))
    await flow.run(db)

    done = await _one(db, user)
    assert done.comment_text == WRITTEN, "правка со ссылкой принята"
    assert done.bot_state == "awaiting_input", "после отказа бот перестал ждать ввод"
    refusal = flow.bot.texts()[-1]
    assert "ссылка" in refusal, refusal
    assert not flow.client.sent


@pytest.mark.asyncio
async def test_button_after_25_hours_says_post_is_stale_and_sends_nothing(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)
    row = await _one(db, user)
    row.created_at = _now() - datetime.timedelta(hours=25)
    await db.commit()

    resp = await _post(raw_client, flow, _callback(entry.id, "send"))
    await flow.run(db)

    assert "Пост устарел" in (resp.json() or {}).get("text", ""), resp.json()
    assert not flow.client.sent, "устаревшая кнопка отправила комментарий"
    assert any("Пост устарел" in t for t in flow.bot.texts()), flow.bot.texts()
    done = await _one(db, user)
    assert done.status != "sent"


@pytest.mark.asyncio
async def test_second_send_does_not_publish_twice(
    raw_client, db, db_engine, user, monkeypatch
):
    flow, entry = await _awaiting(db, db_engine, monkeypatch, user)

    await _post(raw_client, flow, _callback(entry.id, "send"))
    await _post(raw_client, flow, _callback(entry.id, "send"))
    await flow.run(db)
    await _post(raw_client, flow, _callback(entry.id, "send"))
    await flow.run(db)

    assert len(flow.client.sent) == 1, "повторное «Отправить» отправило ещё раз"
    jobs = await _jobs(db)
    assert {j.status for j in jobs} == {"done"}


# --------------------------------------------------------------------------
# 5. Устройство
# --------------------------------------------------------------------------


def test_stub_is_gone_and_web_does_not_touch_mtproto():
    pipeline = (ROOT / "app" / "services" / "commenter_pipeline.py").read_text()
    assert "TODO(15.9)" not in pipeline, "в конвейере осталась заглушка бота"
    route = ROOT / "app" / "api" / "bot.py"
    assert route.exists(), "нет маршрута webhook app/api/bot.py"
    source = route.read_text(encoding="utf-8")
    for banned in ("telethon", "tg_gateway", "tg_pool", "TelegramClient"):
        assert banned not in source, f"web-маршрут бота трогает MTProto ({banned})"
    assert "compare_digest" in source, "секрет webhook сравнивается не constant-time"


def test_integrations_page_warns_about_single_webhook_and_shows_status():
    page = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    script = (ROOT / "static" / "js" / "integration.js").read_text(encoding="utf-8")
    warning = "Этот бот не должен быть подключён к другим сервисам"
    assert warning in page or warning in script, "нет предупреждения у карточки бота"
    assert "webhook" in script and "data.webhook" in script, (
        "«Интеграции» не показывают статус webhook"
    )


@pytest.mark.asyncio
async def test_web_wakes_the_worker_lane_only_through_the_queue(db, user):
    """Задача `bot_action` берётся быстрой дорожкой, а не ждёт тика."""
    jobs = _module("app.services.jobs")
    from app.services.jobs import claim_next_job, enqueue_job

    await enqueue_job(db, user_id=_uid(user), kind="bot_action", payload={})
    lane = getattr(_module("app.worker"), "LANE_KINDS", None)
    assert lane is not None and "bot_action" in lane, (
        "быстрая дорожка не берёт bot_action"
    )
    job = await claim_next_job(db, kind=lane)
    assert job is not None and job.kind == "bot_action"
    assert hasattr(jobs, "notify_workers"), "web не будит воркер после постановки"
    count = await db.scalar(select(func.count()).select_from(Job))
    assert count == 1
