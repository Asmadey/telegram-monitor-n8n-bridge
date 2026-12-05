"""Конвейер `comment_post` Комментатора (задача 15.8).

Слушатель (15.7) ставит задачу `comment_post`; воркер проводит пост по схеме
владельца (`docs/PLAN.md`, раздел 19):

1. проверка d1.2-ultra — если включена и есть ключ OpenRouter (всегда
   OpenRouter, даже при активном Ollama). Пропуск — «Пропущен: <категория>
   (<вероятность>)»; нет ответа — шаг пропускается, пост идёт дальше;
2. способ канала: **А** «Сразу готовый» — автор пишет `{comment, summary}` или
   `{skip, reason}`; **Б** «Заготовка → правка» — сразу заготовка канала,
   потом правка текстом автора, права пропустить у автора нет; LLM упала или
   молчит 60 с — заготовка остаётся, «не заменена», тревога владельцу;
3. режим источника: «Авто» — отправка/правка после задержки; «С
   подтверждением» — `awaiting` и точка расширения для бота (15.9).

Граница с Telegram — двойник клиента под настоящим шлюзом и настоящим слоем
исходящих действий (15.4); модель и Decisions — подставные функции. Всё
остальное (очередь, отложенный запуск, журналы, учёт токенов) — настоящее.
"""

import asyncio
import datetime
import importlib
import importlib.util
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models import (
    CommenterSettings,
    CommentLog,
    Integration,
    Job,
    LLMUsage,
    LogEntry,
    Monitor,
    MonitorChannel,
    TelegramAccount,
)
from app.services.tg_gateway import TelegramGateway

pytestmark = pytest.mark.asyncio

CHAT = -1001234
DISCUSSION = -1009876
POST_ID = 42
PLACEHOLDER = "Интересно, сейчас прочитаю внимательно"
WRITTEN = "Хорошая мысль про сроки, особенно второй пункт."
SUMMARY = "Канал разбирает сроки релиза."


def _pipeline():
    """Модуль конвейера — через поиск, а не импорт: в красной фазе тест
    обязан упасть на assert с причиной, а не на ImportError при сборке."""
    spec = importlib.util.find_spec("app.services.commenter_pipeline")
    assert spec is not None, "нет модуля app/services/commenter_pipeline.py"
    return importlib.import_module("app.services.commenter_pipeline")


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _aware(value):
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


# --------------------------------------------------------------------------
# Двойники
# --------------------------------------------------------------------------


class FakeMessage:
    def __init__(self, message_id: int, chat_id: int):
        self.id = message_id
        self.chat_id = chat_id


class FakeClient:
    """Telethon-клиент: записывает каждую попытку записи в Telegram."""

    def __init__(self):
        self.sent: list[dict] = []
        self.edited: list[dict] = []

    async def send_message(self, entity, message, **kwargs):
        self.sent.append({"entity": entity, "text": message, **kwargs})
        return FakeMessage(500 + len(self.sent), DISCUSSION)

    async def edit_message(self, entity, message=None, text=None, **kwargs):
        self.edited.append({"entity": entity, "message_id": message, "text": text})
        return FakeMessage(message, DISCUSSION)


class Gateway(TelegramGateway):
    """Настоящий шлюз (send_comment / edit_comment), клиент — двойник."""

    def __init__(self, client):
        super().__init__(pool=None)
        self.client = client

    async def client_for(self, db, user_id):
        return self.client

    async def resolve(self, client, target):
        return SimpleNamespace(id=1234, username="chan")


class Writer:
    """Подставной LLM-caller: `caller(payload) -> (text, tokens)`."""

    def __init__(self, *answers, tokens=100, delay=0.0, fail=None):
        self.answers = list(answers) or [
            json.dumps(
                {"skip": False, "reason": "", "comment": WRITTEN, "summary": SUMMARY},
                ensure_ascii=False,
            )
        ]
        self.tokens = tokens
        self.delay = delay
        self.fail = fail
        self.calls: list[dict] = []

    async def __call__(self, payload):
        self.calls.append(payload)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        answer = self.answers[min(len(self.calls), len(self.answers)) - 1]
        return answer, self.tokens


def _answer(**fields) -> str:
    base = {"skip": False, "reason": "", "comment": WRITTEN, "summary": SUMMARY}
    base.update(fields)
    return json.dumps(base, ensure_ascii=False)


class Classifier:
    """Двойник вызова Decisions.

    До 15.31 подменялась функция `classify_post` целиком и возвращала готовый
    `Verdict` (со `skip`, посчитанным самим тестом). С 15.31 конвейер идёт
    через единый фильтр, и подменяется только HTTP-вызов: тело запроса →
    ответ API. Порог и решение считает настоящий код — поэтому тесты ниже
    стали строже, а не слабее: «Реклама 0,93 → пропуск» теперь вывод
    фильтра, а не ответ двойника.
    """

    def __init__(self, verdict=None):
        self.verdict = verdict
        self.calls: list[dict] = []

    async def __call__(self, body, *, api_key, base_url=None, **kw):
        question = body["questions"]["filter"]
        criteria = question.get("criteria") or {}
        self.calls.append(
            {"text": body["state"], "categories": list(criteria.values())}
        )
        if self.verdict is None:
            return None
        category, probability, tokens = self.verdict
        key = next(k for k, v in criteria.items() if v.startswith(category))
        rest = (1 - probability) / max(len(criteria) - 1, 1)
        return {
            "answers": {
                "filter": {
                    "type": "choice",
                    "choice": key,
                    "probabilities": {
                        k: (probability if k == key else rest) for k in criteria
                    },
                    "confidence": probability,
                }
            },
            "usage": {"input_tokens": tokens, "output_tokens": 0},
        }


class Recorder:
    def __init__(self):
        self.calls: list = []

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return True


def _verdict(category, probability, skip, tokens=30):
    """Ответ модели: победил `category` с вероятностью `probability`.
    `skip` — ожидание теста (порог 0,7), его проверяет уже фильтр."""
    assert skip == (category != "Обычный пост" and probability >= 0.7)
    return (category, probability, tokens)


# --------------------------------------------------------------------------
# Посев
# --------------------------------------------------------------------------


async def _seed(
    db,
    user,
    *,
    way="ready",
    mode="auto",
    precheck=False,
    provider="openrouter",
    openrouter_key=True,
    source_active=True,
    channel_active=True,
    **settings_over,
):
    from app.security.crypto import encrypt

    source = Monitor(
        user_id=user.id,
        title="Комментатор",
        action_kind="commenter",
        is_active=source_active,
    )
    db.add(source)
    await db.commit()
    channel = MonitorChannel(
        monitor_id=source.id,
        user_id=user.id,
        chat_target="chan",
        chat_title="Канал",
        chat_username="chan",
        chat_id=CHAT,
        is_active=channel_active,
        publish_way=way,
        placeholder_text=PLACEHOLDER if way == "placeholder" else "",
    )
    values = dict(
        user_id=user.id,
        monitor_id=source.id,
        mode=mode,
        precheck_enabled=precheck,
        delay_min_seconds=0,
        delay_max_seconds=0,
    )
    values.update(settings_over)
    settings = CommenterSettings(**values)
    integration = Integration(
        user_id=user.id,
        openrouter_enabled=True,
        openrouter_api_key_encrypted=encrypt("or-test-key") if openrouter_key else "",
        openrouter_model="cabinet/model",
        llm_provider=provider,
        ollama_api_key_encrypted=encrypt("ol-test-key")
        if provider == "ollama"
        else None,
        ollama_model="gpt-oss:120b" if provider == "ollama" else None,
    )
    account = TelegramAccount(
        user_id=user.id,
        phone="+70000000000",
        session_string_encrypted="x",
        tg_user_id=777,
    )
    db.add_all([channel, settings, integration, account])
    await db.commit()
    return source, channel, settings


async def _enqueue(db, user, source, channel, *, minutes=1, text="Пост о сроках"):
    from app.services.jobs import enqueue_job

    return await enqueue_job(
        db,
        user_id=user.id,
        kind="comment_post",
        payload={
            "monitor_public_id": source.public_id,
            "channel_id": channel.id,
            "chat_id": CHAT,
            "post_id": POST_ID,
            "post_date": (_now() - datetime.timedelta(minutes=minutes)).isoformat(),
            "text": text,
            "channel_username": "chan",
        },
    )


class Harness:
    def __init__(self, worker, client, classify, alert, notify):
        self.worker = worker
        self.client = client
        self.classify = classify
        self.alert = alert
        self.notify = notify


def _harness(db_engine, *, verdict=None, author_timeout=None) -> Harness:
    from app.worker import Worker

    client = FakeClient()
    worker = Worker(
        pool=None,
        sessionmaker=async_sessionmaker(db_engine, expire_on_commit=False),
        telegram=Gateway(client),
    )
    pipeline = getattr(worker, "commenter", None)
    assert pipeline is not None, "у воркера нет конвейера Комментатора (15.8)"
    classify, alert, notify = Classifier(verdict), Recorder(), Recorder()
    pipeline.decisions = classify
    pipeline.alert = alert
    pipeline.notify = notify
    if author_timeout is not None:
        pipeline.author_timeout = author_timeout
    return Harness(worker, client, classify, alert, notify)


async def _run(h: Harness, db, writer):
    return await h.worker.run_jobs(db, llm_caller=writer)


def _uid(user) -> int:
    """id без обращения к полю: после `expire_all` поле `user.id` — ленивая
    загрузка, то есть MissingGreenlet в async-сессии."""
    return inspect(user).identity[0]


async def _rows(db, user) -> list[CommentLog]:
    user_id = _uid(user)
    db.expire_all()
    return list(
        await db.scalars(
            select(CommentLog)
            .where(CommentLog.user_id == user_id)
            .order_by(CommentLog.id)
        )
    )


async def _one(db, user) -> CommentLog:
    rows = await _rows(db, user)
    assert len(rows) == 1, f"ждали одну строку журнала, есть {len(rows)}"
    return rows[0]


async def _events(db, user) -> list[LogEntry]:
    return list(
        await db.scalars(
            select(LogEntry).where(LogEntry.user_id == _uid(user)).order_by(LogEntry.id)
        )
    )


async def _job(db, job) -> Job:
    db.expire_all()
    return await db.get(Job, _uid(job))


# --------------------------------------------------------------------------
# Заглушка снята
# --------------------------------------------------------------------------


async def test_worker_stub_is_gone():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "app" / "worker.py").read_text()
    assert "TODO(15.8)" not in source, "в воркере осталась заглушка comment_post"


# --------------------------------------------------------------------------
# 1. Проверка
# --------------------------------------------------------------------------


async def test_precheck_skip_writes_category_and_probability(_env, db, db_engine, user):
    source, channel, _ = await _seed(db, user, precheck=True)
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine, verdict=_verdict("Реклама", 0.93, True))
    writer = Writer()

    await _run(h, db, writer)

    entry = await _one(db, user)
    assert entry.status == "skipped"
    assert entry.skip_reason == "Пропущен: Реклама (0,93)", entry.skip_reason
    assert entry.precheck_verdict == "Реклама"
    assert entry.precheck_probability == pytest.approx(0.93)
    assert h.classify.calls, "проверка не вызвана"
    assert "Реклама" in h.classify.calls[0]["categories"]
    assert not writer.calls, "автор вызван по пропущенному посту"
    assert not h.client.sent, "пропущенный пост прокомментирован"


async def test_precheck_without_answer_lets_the_post_through(_env, db, db_engine, user):
    source, channel, _ = await _seed(db, user, precheck=True)
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine, verdict=None)

    await _run(h, db, Writer())

    entry = await _one(db, user)
    assert entry.status == "sent", (entry.status, entry.skip_reason, entry.error)
    assert h.classify.calls, "проверка не вызвана"
    assert "проверк" in (entry.error or "").lower(), (
        "сбой проверки не отмечен в журнале"
    )
    assert not h.alert.calls, "сбой проверки — без тревоги"


@pytest.mark.parametrize("case", ["disabled", "no_openrouter_key"])
async def test_precheck_is_not_called_when_off_or_without_openrouter_key(
    _env, db, db_engine, user, case
):
    if case == "disabled":
        source, channel, _ = await _seed(db, user, precheck=False)
    else:
        # активен Ollama, ключа OpenRouter нет: Decisions — только OpenRouter
        source, channel, _ = await _seed(
            db, user, precheck=True, provider="ollama", openrouter_key=False
        )
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine, verdict=_verdict("Реклама", 0.99, True))

    await _run(h, db, Writer())

    assert not h.classify.calls, "Decisions вызван без включённой проверки/ключа"
    entry = await _one(db, user)
    assert entry.status == "sent", (entry.status, entry.skip_reason, entry.error)


async def test_precheck_goes_through_openrouter_even_when_ollama_is_active(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(db, user, precheck=True, provider="ollama")
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine, verdict=_verdict("Обычный пост", 0.9, False))

    await _run(h, db, Writer())

    assert h.classify.calls, "при активном Ollama проверка не вызвана"
    entry = await _one(db, user)
    assert entry.status == "sent"
    assert entry.provider == "ollama"


# --------------------------------------------------------------------------
# 2. Способ А «Сразу готовый»
# --------------------------------------------------------------------------


async def test_ready_auto_publishes_the_author_text_with_link(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(db, user)
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)
    writer = Writer()

    done = await _run(h, db, writer)

    assert done == 1
    assert [m["text"] for m in h.client.sent] == [WRITTEN]
    assert h.client.sent[0]["comment_to"] == POST_ID
    entry = await _one(db, user)
    assert entry.status == "sent"
    assert entry.mode == "auto"
    assert entry.comment_text == WRITTEN
    assert entry.post_summary == SUMMARY
    assert entry.comment_url == "https://t.me/chan/42?comment=501"
    assert entry.post_url == "https://t.me/chan/42"
    # схема ответа уходит OpenRouter-у
    assert "response_format" in writer.calls[0]


async def test_ready_author_skip_is_logged_with_reason(_env, db, db_engine, user):
    source, channel, _ = await _seed(db, user)
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)

    await _run(h, db, Writer(_answer(skip=True, reason="пост — объявление")))

    entry = await _one(db, user)
    assert entry.status == "skipped"
    assert "пост — объявление" in (entry.skip_reason or "")
    assert not h.client.sent


async def test_ready_approve_waits_without_sending_and_calls_the_bot_hook(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(db, user, mode="approve")
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)

    await _run(h, db, Writer())

    assert not h.client.sent, "в режиме подтверждения ушло без человека"
    entry = await _one(db, user)
    assert entry.status == "awaiting"
    assert entry.mode == "approve"
    assert entry.comment_text == WRITTEN
    assert entry.post_summary == SUMMARY
    assert len(h.notify.calls) == 1, "точка расширения бота (15.9) не вызвана"
    args, _ = h.notify.calls[0]
    assert any(getattr(a, "id", None) == entry.id for a in args)


async def test_forbidden_author_text_is_not_sent_and_reason_is_logged(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(db, user)
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)

    await _run(h, db, Writer(_answer(comment="Подробнее на example.com/promo")))

    assert not h.client.sent, "текст со ссылкой отправлен"
    entry = await _one(db, user)
    assert entry.status == "skipped"
    assert "ссылк" in (entry.skip_reason or "").lower(), entry.skip_reason


async def test_ollama_answer_without_json_becomes_the_comment_with_warning(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(db, user, provider="ollama")
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)
    plain = "Согласен, сроки тут главное."
    writer = Writer(plain)

    await _run(h, db, writer)

    assert "response_format" not in writer.calls[0], "Ollama получил схему"
    assert [m["text"] for m in h.client.sent] == [plain]
    entry = await _one(db, user)
    assert entry.status == "sent"
    assert entry.comment_text == plain
    assert "json" in (entry.error or "").lower(), "нет предупреждения о разборе"


async def test_ready_author_failure_is_an_error_not_a_silent_skip(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(db, user)
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)

    await _run(h, db, Writer(fail=RuntimeError("провайдер упал")))

    entry = await _one(db, user)
    assert entry.status == "error"
    assert entry.error
    assert not h.client.sent


# --------------------------------------------------------------------------
# 3. Способ Б «Заготовка → правка»
# --------------------------------------------------------------------------


async def test_placeholder_auto_sends_placeholder_then_edits(_env, db, db_engine, user):
    source, channel, _ = await _seed(db, user, way="placeholder")
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)
    writer = Writer()

    await _run(h, db, writer)

    assert [m["text"] for m in h.client.sent] == [PLACEHOLDER]
    assert [e["text"] for e in h.client.edited] == [WRITTEN]
    assert h.client.edited[0]["message_id"] == 501
    entry = await _one(db, user)
    assert entry.status == "replaced"
    assert entry.placeholder_text == PLACEHOLDER
    assert entry.comment_text == WRITTEN
    # у способа Б права пропустить нет — и в схеме тоже
    schema = json.dumps(writer.calls[0].get("response_format") or {})
    assert "skip" not in schema, "в схеме автора способа Б есть пропуск"


@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_placeholder_stays_when_the_author_fails(
    _env, db, db_engine, user, failure
):
    source, channel, _ = await _seed(db, user, way="placeholder")
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine, author_timeout=0.05)
    if failure == "error":
        writer = Writer(fail=RuntimeError("провайдер упал"))
    else:
        writer = Writer(delay=1.0)

    await _run(h, db, writer)

    assert [m["text"] for m in h.client.sent] == [PLACEHOLDER]
    assert not h.client.edited, "заготовку тронули"
    entry = await _one(db, user)
    assert entry.status == "not_replaced"
    assert entry.comment_message_id == 501, "заготовка потеряна"
    assert entry.error
    assert h.alert.calls, "владелец не узнал, что заготовка не заменена"


async def test_placeholder_author_skip_is_asked_again_and_still_writes(
    _env, db, db_engine, user
):
    """Решение: skip у способа Б — нарушение контракта (заготовка уже висит).
    Автора просят ещё раз с напоминанием; второй ответ публикуется."""
    source, channel, _ = await _seed(db, user, way="placeholder")
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)
    writer = Writer(json.dumps({"skip": True, "reason": "реклама"}), _answer())

    await _run(h, db, writer)

    assert len(writer.calls) == 2, "автора не попросили ещё раз"
    assert [e["text"] for e in h.client.edited] == [WRITTEN]
    entry = await _one(db, user)
    assert entry.status == "replaced"


async def test_placeholder_author_skipping_twice_is_a_failure_not_a_quiet_skip(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(db, user, way="placeholder")
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)
    writer = Writer(json.dumps({"skip": True, "reason": "реклама"}))

    await _run(h, db, writer)

    entry = await _one(db, user)
    assert entry.status == "not_replaced", entry.status
    assert entry.status != "skipped"
    assert not h.client.edited
    assert h.alert.calls


async def test_placeholder_approve_leaves_placeholder_and_waits(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(db, user, way="placeholder", mode="approve")
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)

    await _run(h, db, Writer())

    assert [m["text"] for m in h.client.sent] == [PLACEHOLDER]
    assert not h.client.edited, "заменено без подтверждения"
    entry = await _one(db, user)
    assert entry.status == "awaiting"
    assert entry.comment_message_id == 501
    assert entry.comment_text == WRITTEN
    assert len(h.notify.calls) == 1


async def test_hanging_placeholder_awaiting_approval_counts_toward_daily_limit(
    _env, db, db_engine, user
):
    """Заготовка Б+подтверждение висит в группе со статусом `awaiting`:
    сообщение есть — значит, оно в суточном лимите."""
    from app.services.outbound import daily_quota_left

    source, channel, _ = await _seed(db, user, way="placeholder", mode="approve")
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)
    await _run(h, db, Writer())

    left = await daily_quota_left(db, user_id=user.id, monitor_id=source.id, limit=5)
    assert left == 4, f"висящая заготовка не посчитана: осталось {left}"


# --------------------------------------------------------------------------
# 4. Заслоны до работы
# --------------------------------------------------------------------------


async def test_quota_exhausted_skips_without_calling_the_author(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(db, user, daily_limit=1)
    db.add(
        CommentLog(
            user_id=user.id,
            monitor_id=source.id,
            chat_id=CHAT,
            post_id=1,
            status="sent",
            sent_at=_now() - datetime.timedelta(hours=1),
        )
    )
    await db.commit()
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)
    writer = Writer()

    await _run(h, db, writer)

    assert not writer.calls, "токены потрачены при исчерпанном лимите"
    assert not h.client.sent
    rows = [r for r in await _rows(db, user) if r.post_id == POST_ID]
    assert len(rows) == 1 and rows[0].status == "skipped"
    assert "лимит" in (rows[0].skip_reason or "")


@pytest.mark.parametrize("case", ["source_off", "channel_off", "source_deleted"])
async def test_disabled_or_deleted_source_finishes_without_sending(
    _env, db, db_engine, user, case
):
    source, channel, _ = await _seed(
        db,
        user,
        source_active=case != "source_off",
        channel_active=case != "channel_off",
    )
    job = await _enqueue(db, user, source, channel)
    if case == "source_deleted":
        await db.delete(source)
        await db.commit()
    h = _harness(db_engine)
    writer = Writer()

    await _run(h, db, writer)

    assert not h.client.sent
    assert not writer.calls
    assert await _rows(db, user) == [], "строки журнала наплодились"
    assert (await _job(db, job)).status == "done"


async def test_paused_source_sends_nothing_and_logs_the_pause(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(
        db,
        user,
        paused_until=_now() + datetime.timedelta(hours=3),
        pause_reason="peer_flood",
    )
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)

    await _run(h, db, Writer())

    assert not h.client.sent
    assert await _rows(db, user) == []
    mod = _pipeline()
    events = [e for e in await _events(db, user) if e.event_type == mod.EVENT_PAUSED]
    assert events and events[0].scenario == "commenter"


async def test_stale_post_is_skipped(_env, db, db_engine, user):
    source, channel, _ = await _seed(db, user)
    await _enqueue(db, user, source, channel, minutes=20)
    h = _harness(db_engine)
    writer = Writer()

    await _run(h, db, writer)

    assert not writer.calls and not h.client.sent
    entry = await _one(db, user)
    assert entry.status == "skipped"
    assert "устар" in (entry.skip_reason or "")


# --------------------------------------------------------------------------
# 5. Задержка — отложенный запуск, а не сон в тике
# --------------------------------------------------------------------------


async def test_delay_defers_the_job_and_publishes_on_the_next_run(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(db, user, delay_min_seconds=5, delay_max_seconds=5)
    job = await _enqueue(db, user, source, channel)
    h = _harness(db_engine)
    writer = Writer()

    started = _now()
    await _run(h, db, writer)

    assert not h.client.sent, "задержка не выдержана"
    stored = await _job(db, job)
    assert stored.status == "pending"
    wait = (_aware(stored.retry_after) - started).total_seconds()
    assert 4 <= wait <= 7, wait
    payload = json.loads(stored.payload_json)
    assert payload.get("stage"), "в задаче не записано, с какого шага продолжать"
    entry = await _one(db, user)
    assert entry.comment_text == WRITTEN, "черновик автора не сохранён до отправки"

    stored.retry_after = _now() - datetime.timedelta(seconds=1)
    await db.commit()
    await _run(h, db, writer)

    assert [m["text"] for m in h.client.sent] == [WRITTEN]
    assert len(writer.calls) == 1, "автор вызван повторно после задержки"
    entry = await _one(db, user)
    assert entry.status == "sent"
    assert (await _job(db, job)).status == "done"


async def test_placeholder_delay_defers_before_the_placeholder(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(
        db, user, way="placeholder", delay_min_seconds=3, delay_max_seconds=3
    )
    job = await _enqueue(db, user, source, channel)
    h = _harness(db_engine)
    writer = Writer()

    await _run(h, db, writer)
    assert not h.client.sent and not writer.calls

    stored = await _job(db, job)
    stored.retry_after = _now() - datetime.timedelta(seconds=1)
    await db.commit()
    await _run(h, db, writer)

    assert [m["text"] for m in h.client.sent] == [PLACEHOLDER]
    assert [e["text"] for e in h.client.edited] == [WRITTEN]
    assert (await _one(db, user)).status == "replaced"


# --------------------------------------------------------------------------
# 6. Учёт: токены, задержка, провайдер, модель, журнал logs
# --------------------------------------------------------------------------


async def test_tokens_latency_provider_and_model_are_recorded(
    _env, db, db_engine, user
):
    source, channel, _ = await _seed(
        db, user, precheck=True, writer_model="writer/special"
    )
    await _enqueue(db, user, source, channel, minutes=2)
    h = _harness(db_engine, verdict=_verdict("Обычный пост", 0.8, False, tokens=30))
    writer = Writer(tokens=100)

    await _run(h, db, writer)

    entry = await _one(db, user)
    assert entry.status == "sent"
    assert entry.tokens == 130, entry.tokens
    assert entry.provider == "openrouter"
    assert entry.model == "writer/special"
    assert writer.calls[0]["model"] == "writer/special"
    assert entry.latency_ms is not None and 110_000 <= entry.latency_ms <= 140_000
    used = await db.scalar(
        select(func.sum(LLMUsage.tokens)).where(LLMUsage.user_id == _uid(user))
    )
    assert used == 130, f"в llm_usage {used}"


async def test_writer_model_defaults_to_the_cabinet_model(_env, db, db_engine, user):
    source, channel, _ = await _seed(db, user)
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)
    writer = Writer()

    await _run(h, db, writer)

    assert writer.calls[0]["model"] == "cabinet/model"
    assert (await _one(db, user)).model == "cabinet/model"


async def test_events_go_to_logs_with_commenter_scenario_and_links(
    _env, db, db_engine, user
):
    mod = _pipeline()
    source, channel, _ = await _seed(db, user, way="placeholder")
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)

    await _run(h, db, Writer())

    events = await _events(db, user)
    kinds = [e.event_type for e in events if e.scenario == "commenter"]
    assert mod.EVENT_PLACEHOLDER in kinds, kinds
    assert mod.EVENT_REPLACED in kinds, kinds
    replaced = next(e for e in events if e.event_type == mod.EVENT_REPLACED)
    assert "https://t.me/chan/42" in (replaced.details or "")
    assert "comment=501" in (replaced.details or "")


async def test_add_log_scenario_defaults_to_digest(db, user):
    from app.services.journal import add_log

    plain = await add_log(db, user.id, "X", "сводка")
    tagged = await add_log(db, user.id, "Y", "комментатор", scenario="commenter")
    assert plain.scenario == "digest"
    assert tagged.scenario == "commenter"


async def test_event_names_and_default_prompts_are_constants():
    mod = _pipeline()
    for name in (
        "EVENT_SKIPPED_PRECHECK",
        "EVENT_SKIPPED_AUTHOR",
        "EVENT_PLACEHOLDER",
        "EVENT_SENT",
        "EVENT_REPLACED",
        "EVENT_AWAITING",
        "EVENT_SEND_ERROR",
        "EVENT_PAUSED",
    ):
        assert isinstance(getattr(mod, name, None), str), name
    assert mod.DEFAULT_WRITER_PROMPT.strip()
    # платформенная часть — всегда, и запреты в ней названы
    prompt = mod.writer_system_prompt("Пиши как пират", can_skip=True)
    assert prompt.startswith("Пиши как пират")
    assert "ссыл" in prompt.lower() and "json" in prompt.lower()
    assert mod.DEFAULT_WRITER_PROMPT in mod.writer_system_prompt("", can_skip=True)
    assert "skip" not in mod.writer_system_prompt("", can_skip=False)
