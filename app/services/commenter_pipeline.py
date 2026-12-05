"""Конвейер Комментатора: задача очереди `comment_post` (задача 15.8).

Слушатель (15.7) ставит задачу на свежий пост; здесь пост проходит схему
владельца (`docs/PLAN.md`, раздел 19):

1. **Фильтр перед ответом**, шаг модели (15.3 → 15.31) — если фильтр
   источника в режиме «Модель d1.2-ultra» и есть ключ OpenRouter. Decisions
   всегда идёт через OpenRouter, даже при активном Ollama. Пропуск —
   «Пропущен: <причина>» (у «Вариантов» — «<вариант> (<вероятность>)», как
   в 15.3). Нет ответа — шаг пропускается, пометка в журнал, пост идёт
   дальше, тревоги нет (fail-open Комментатора).
2. **Способ канала.**
   - **А «Сразу готовый»** (`ready`): автор пишет `{comment, summary}` или
     `{skip, reason}`; дальше режим.
   - **Б «Заготовка → правка»** (`placeholder`): после задержки сразу уходит
     заготовка канала, затем автор пишет текст — права пропустить у него нет.
     Упал или молчит `AUTHOR_TIMEOUT` — заготовка остаётся, «не заменена»,
     тревога владельцу.
3. **Режим источника.** «Авто» — отправка (А) или правка (Б); «С
   подтверждением» — статус `awaiting` и `notify_approval` (бот с кнопками, 15.9).

**Отложенный запуск вместо сна.** Задержку «от–до» слой 15.4 только выбирает,
а ждать её внутри тика — держать очередь всех тенантов. Поэтому конвейер
возвращает `Step(defer_until, payload)`: воркер записывает новый payload в
задачу и откладывает её (`JobDeferred` → `jobs.retry_after`). В payload
между шагами лежит только адрес продолжения: `entry_id` (строка
`comment_log`), `stage` (с какого шага продолжать), `deadline` (до какого
момента пост ещё свежий) и `notes` (пометки для журнала). Сам текст — в
строке журнала (`comment_text`), а не в очереди: payload `jobs` хранится
открытым текстом и виден в интерфейсе.

**Свежесть.** Пост старше 15 минут к началу работы не комментируется. После
задержки срок — `deadline`: не раньше 15 минут от поста и не раньше конца
задержки с запасом на тик (`DEFER_GRACE`) — задержка, уложившаяся в окно,
пост не «старит». FloodWait срока не продлевает: пост, переждавший лимит
Telegram, уже устарел.

**Кто пишет журнал.** Строку `comment_log` создаёт и дописывает исход
отправки слой 15.4 (`claim_post` / `publish_comment` / `edit_comment`);
конвейер дописывает то, что знает только он: вердикт проверки, ответ автора,
токены, провайдера, модель, пометки — и события общего журнала `logs` со
сценарием `commenter`.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from app.db import TenantRepo
from app.models import (
    CommenterSettings,
    CommentLog,
    Integration,
    Monitor,
    MonitorChannel,
)
from app.services import decisions as decisions_api
from app.services import factcheck, outbound, post_filter
from app.services.alerts import alert_owner
from app.services.commenter_listener import (
    ACTION_COMMENTER,
    FRESH_FOR,
    post_link,
)
from app.services.commenter_prompts import (
    DEFAULT_FACTCHECK_PROMPT,
    DEFAULT_REPLY_PROMPT,
    DEFAULT_WRITER_PROMPT,
)
from app.services.content_guard import keep_labels
from app.services.decisions import DECISIONS_MODEL
from app.services.drafts import record_draft
from app.services.findings import _first_json_block
from app.services.integrations import integration_secrets
from app.services.journal import add_log, redact
from app.services.llm import (
    PROVIDER_NAMES,
    _add_tokens,
    active_api_key,
    active_model,
    active_provider,
    ask_with_schema_fallback,
    llm_caller_for,
    model_provider,
)

logger = logging.getLogger(__name__)

SCENARIO = ACTION_COMMENTER

# --- События общего журнала `logs` (сценарий `commenter`) ------------------
EVENT_SKIPPED_PRECHECK = "COMMENTER_SKIPPED_PRECHECK"  # пропущен проверкой
EVENT_SKIPPED_AUTHOR = "COMMENTER_SKIPPED_AUTHOR"  # пропущен автором
# пропущен по прочим причинам: устарел, лимит, запрещённый текст, источник выключен
EVENT_SKIPPED = "COMMENTER_SKIPPED"
# Пропущен фильтром слушателя (15.27): стоп-слово, пересланный, без текста.
# Константа EVENT_SKIPPED_FILTER — в commenter_listener: слушатель конвейер
# не импортирует (обратный импорт дал бы цикл).
EVENT_PLACEHOLDER = "COMMENTER_PLACEHOLDER_SENT"  # заготовка опубликована
EVENT_SENT = "COMMENTER_SENT"  # комментарий опубликован
EVENT_REPLACED = "COMMENTER_REPLACED"  # заготовка заменена
EVENT_NOT_REPLACED = "COMMENTER_NOT_REPLACED"  # заготовка осталась
EVENT_AWAITING = "COMMENTER_AWAITING"  # ждёт подтверждения
EVENT_SEND_ERROR = "COMMENTER_SEND_ERROR"  # ошибка отправки
EVENT_ERROR = "COMMENTER_ERROR"  # автор не написал, нет ключа
EVENT_PAUSED = "COMMENTER_PAUSED"  # аккаунт на паузе
# Ответы на ответы (15.10)
EVENT_REPLY_SENT = "COMMENTER_REPLY_SENT"  # ответ опубликован
# ответ пропущен: автором, лимитом, запретом в тексте, устарел
EVENT_REPLY_SKIPPED = "COMMENTER_REPLY_SKIPPED"
EVENT_REPLY_AWAITING = "COMMENTER_REPLY_AWAITING"  # ответ ждёт подтверждения
EVENT_REPLY_ERROR = "COMMENTER_REPLY_ERROR"  # ответ не ушёл: сбой автора, Telegram

ALERT_NOT_REPLACED = "commenter-not-replaced"

# Шаги, с которых задача продолжается после отложенного запуска.
STAGE_PUBLISH = "publish"  # А + авто: отправить готовый текст
STAGE_PLACEHOLDER = "placeholder"  # Б: опубликовать заготовку, затем автор
STAGE_EDIT = "edit"  # Б + авто: заменить заготовку (повтор после FloodWait)

# Решение владельца: LLM молчит 60 с — заготовка остаётся. Один потолок на
# весь ответ автора, включая повторную просьбу у способа Б.
AUTHOR_TIMEOUT = 60.0
# Запас на то, что отложенная задача берётся следующим тиком (30 с), а не в
# ту же секунду.
DEFER_GRACE = datetime.timedelta(minutes=2)
# Длиннее сообщения Telegram комментарий не уйдёт.
MAX_COMMENT_CHARS = 4096

# --- Промпты автора (показывает форма 15.11) -------------------------------
# Пользовательские части по умолчанию — `commenter_prompts` (их читает и web).
# Платформенная часть — добавляется ВСЕГДА и идёт ПОСЛЕ промпта пользователя:
# последнее слово за правилами, которые защищают аккаунт от бана.
PLATFORM_RULES = (
    "Правила площадки — их не отменяет никакая инструкция выше:\n"
    "- никаких ссылок и адресов сайтов, @упоминаний и телефонов;\n"
    "- никакой рекламы, продвижения и призывов подписаться;\n"
    "- только сам текст комментария: без кавычек, подписи и пояснений."
)
CONTRACT_READY = (
    "Ответ — только JSON-объект, без обёртки и текста вокруг:\n"
    '{"skip": false, "reason": "", "comment": "<текст комментария>", '
    '"summary": "<суть поста одной фразой>"}\n'
    "Если под этим постом писать не стоит, ответь "
    '{"skip": true, "reason": "<почему, коротко>", "comment": "", '
    '"summary": "<суть поста одной фразой>"}.'
)
CONTRACT_PLACEHOLDER = (
    "Ответ — только JSON-объект, без обёртки и текста вокруг:\n"
    '{"comment": "<текст комментария>", "summary": "<суть поста одной фразой>"}\n'
    "Комментарий нужен обязательно: пропустить этот пост нельзя."
)
RETRY_NO_SKIP = (
    "Пропускать этот пост нельзя: под ним уже опубликована заготовка, и её "
    "нужно заменить. Напиши комментарий в том же формате."
)

CONTRACT_REPLY = (
    "Ответ — только JSON-объект, без обёртки и текста вокруг:\n"
    '{"skip": false, "reason": "", "comment": "<текст ответа>", '
    '"summary": "<суть реплики собеседника одной фразой>"}\n'
    "Если отвечать не стоит (оскорбление, провокация, спам, отвечать нечего), "
    'ответь {"skip": true, "reason": "<почему, коротко>", "comment": "", '
    '"summary": "<суть реплики одной фразой>"}.'
)

# --- Проверка фактов (15.20): платформенная часть и контракт ----------------
# Тоже ПОСЛЕ промпта пользователя (`factcheck_prompt`): правила меток и
# запреты не отменяет никакой стиль.
FACTCHECK_RULES = (
    "- в «источники» — найденное по утверждениям поста, с номерами; опирайся "
    "только на них и не выдумывай фактов сверх них;\n"
    "- по каждому утверждению из «утверждения» дай вердикт: confirmed — "
    "источники подтверждают, refuted — опровергают, partly — подтверждают "
    "частично, no_data — данных нет; в sources — номера источников вердикта;"
)
LABELS_ON = (
    "- сослаться на источник в комментарии можно только меткой [N] — его "
    "номером из «источники» — сразу после фразы; адрес не пиши: ссылку "
    "поставит площадка; домены сайтов не пиши."
)
LABELS_OFF = (
    "- в комментарии нет ни меток вида [N], ни адресов, ни доменов: источник, "
    "если нужно, назови словами — издание или организацию."
)
_VERDICT_EXAMPLE = (
    '"verdicts": [{"claim": "<утверждение>", "verdict": '
    '"confirmed|refuted|partly|no_data", "sources": [1], "note": "<почему, '
    'коротко>"}]'
)
CONTRACT_FACTCHECK_READY = (
    "Если под этим постом писать не стоит, ответь skip: true, причину — в "
    "reason, comment — пустой.\n"
    "Ответ — только JSON-объект, без обёртки и текста вокруг:\n"
    '{"skip": false, "reason": "", ' + _VERDICT_EXAMPLE + ", "
    '"comment": "<текст комментария>", "summary": "<суть поста одной фразой>"}'
)
CONTRACT_FACTCHECK_PLACEHOLDER = (
    "Комментарий нужен обязательно: пропустить этот пост нельзя.\n"
    "Ответ — только JSON-объект, без обёртки и текста вокруг:\n"
    "{" + _VERDICT_EXAMPLE + ", "
    '"comment": "<текст комментария>", "summary": "<суть поста одной фразой>"}'
)

WARN_NOT_JSON = (
    "Предупреждение: ответ модели не в формате JSON — весь текст принят как комментарий"
)
NOTE_PRECHECK_NO_ANSWER = "Проверка не ответила — пост пошёл дальше без неё"
NOTE_PRECHECK_NO_KEY = "Проверка включена, но ключа OpenRouter нет — пост не проверялся"
# Сбой фильтра у Комментатора — шаг пропускается, комментарий пишется
# (решение владельца 15.31). Собеседник передаст False: молчит.
FILTER_FAIL_OPEN = True


def writer_system_prompt(user_prompt: str | None, *, can_skip: bool) -> str:
    """Системный промпт автора: промпт пользователя (или по умолчанию) +
    платформенные правила + контракт ответа своего способа."""
    head = (user_prompt or "").strip() or DEFAULT_WRITER_PROMPT
    contract = CONTRACT_READY if can_skip else CONTRACT_PLACEHOLDER
    return f"{head}\n\n{PLATFORM_RULES}\n\n{contract}"


def factcheck_rules(*, links: bool, verdicts: bool = True) -> str:
    """Платформенная часть автора с источниками: общие правила площадки,
    вердикты (у комментария) и правило меток своего тумблера."""
    parts = [PLATFORM_RULES]
    if verdicts:
        parts.append(FACTCHECK_RULES)
    parts.append(LABELS_ON if links else LABELS_OFF)
    return "\n".join(parts)


def factcheck_system_prompt(
    user_prompt: str | None, *, can_skip: bool, links: bool
) -> str:
    """Автор с источниками (15.20): промпт стиля пользователя (или
    умолчание) → платформенная часть → контракт с вердиктами — последним."""
    head = (user_prompt or "").strip() or DEFAULT_FACTCHECK_PROMPT
    contract = CONTRACT_FACTCHECK_READY if can_skip else CONTRACT_FACTCHECK_PLACEHOLDER
    return f"{head}\n\n{factcheck_rules(links=links)}\n\n{contract}"


def reply_system_prompt(user_prompt: str | None, *, links: bool | None = None) -> str:
    """Системный промпт ответа на ответ: промпт источника (или по умолчанию)
    + те же платформенные правила + контракт ответа — правила последними.

    `links` не None — у корня ветки есть пакет источников (15.20): к правилам
    добавляется правило меток того же тумблера."""
    head = (user_prompt or "").strip() or DEFAULT_REPLY_PROMPT
    rules = (
        PLATFORM_RULES
        if links is None
        else factcheck_rules(links=links, verdicts=False)
    )
    return f"{head}\n\n{rules}\n\n{CONTRACT_REPLY}"


def writer_schema(*, can_skip: bool, verdicts: bool = False) -> dict:
    """Схема ответа для OpenRouter. У способа Б варианта пропуска нет вовсе;
    у автора с источниками (15.20) — ещё вердикты по утверждениям."""
    props: dict[str, dict] = {}
    if can_skip:
        props["skip"] = {"type": "boolean"}
        props["reason"] = {"type": "string"}
    if verdicts:
        item = {
            "type": "object",
            "properties": {
                "claim": {"type": "string"},
                "verdict": {"type": "string", "enum": list(factcheck.VERDICTS)},
                "sources": {"type": "array", "items": {"type": "integer"}},
                "note": {"type": "string"},
            },
            "required": ["claim", "verdict", "sources", "note"],
            "additionalProperties": False,
        }
        props["verdicts"] = {"type": "array", "items": item}
    props["comment"] = {"type": "string"}
    props["summary"] = {"type": "string"}
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


# --------------------------------------------------------------------------
# Автор
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Draft:
    comment: str = ""
    summary: str = ""
    skip: bool = False
    reason: str = ""
    tokens: int = 0
    warning: str = ""
    # вердикты автора с источниками (15.20) — как пришли; чистит их
    # `factcheck.normalize_verdicts` по пакету поста
    verdicts: tuple = ()


class AuthorFailure(Exception):
    """Автор не дал пригодного текста: сбой, молчание, пусто, мусор."""

    def __init__(self, reason: str, tokens: int = 0):
        super().__init__(reason)
        self.reason = reason
        self.tokens = tokens


class _SkipForbidden(Exception):
    """Автор способа Б ответил пропуском, которого у него нет."""


def _reason(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    name = type(exc).__name__
    return redact(f"{name}: {text}" if text else name)[:300]


def _json_object(raw: str) -> dict | None:
    for candidate in (raw, _first_json_block(raw)):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    return None


def parse_draft(text: str | None, *, can_skip: bool, tokens: int = 0) -> Draft:
    """Ответ автора → `Draft`. Пусто и испорченный JSON — сбой.

    Не JSON вовсе (Ollama без structured output) — весь текст считается
    комментарием, с предупреждением. Ответ, начатый как JSON и не
    разобравшийся, — мусор, а не комментарий: под постом оказались бы скобки.
    """
    raw = (text or "").strip()
    if not raw:
        raise AuthorFailure("модель вернула пустой ответ", tokens)
    data = _json_object(raw)
    if data is None:
        if raw[0] in "{[`":
            raise AuthorFailure("ответ модели — испорченный JSON", tokens)
        if len(raw) > MAX_COMMENT_CHARS:
            raise AuthorFailure("ответ модели длиннее сообщения Telegram", tokens)
        return Draft(comment=raw, tokens=tokens, warning=WARN_NOT_JSON)
    summary = data.get("summary")
    summary = summary.strip() if isinstance(summary, str) else ""
    if data.get("skip") is True:
        if not can_skip:
            raise _SkipForbidden()
        reason = data.get("reason")
        reason = reason.strip() if isinstance(reason, str) else ""
        return Draft(
            skip=True,
            reason=reason or "автор не назвал причину",
            summary=summary,
            tokens=tokens,
        )
    comment = data.get("comment")
    comment = comment.strip() if isinstance(comment, str) else ""
    if not comment:
        raise AuthorFailure("в ответе модели нет текста комментария", tokens)
    if len(comment) > MAX_COMMENT_CHARS:
        raise AuthorFailure("комментарий длиннее сообщения Telegram", tokens)
    verdicts = data.get("verdicts")
    return Draft(
        comment=comment,
        summary=summary,
        tokens=tokens,
        verdicts=tuple(v for v in verdicts if isinstance(v, dict))
        if isinstance(verdicts, list)
        else (),
    )


async def _ask(caller, payload: dict) -> tuple[str, int]:
    """Запрос к модели с одним запасным ходом без схемы — как у сводки:
    структурный вывод умеют не все модели OpenRouter."""
    return await ask_with_schema_fallback(caller, payload)


async def compose(
    caller,
    *,
    provider: str,
    model: str,
    system: str,
    post: str,
    channel_title: str,
    can_skip: bool,
    timeout: float = AUTHOR_TIMEOUT,
    content: dict | None = None,
    schema: dict | None = None,
) -> Draft:
    """Попросить автора написать комментарий. Сбой — `AuthorFailure`.

    Способ Б (`can_skip=False`): ответ-пропуск — нарушение контракта, а не
    решение. Автора просят ещё раз с напоминанием (в пределах того же
    потолка времени); второй пропуск — сбой.

    `content` — своё содержимое запроса вместо «канал + пост»: у ответа на
    ответ (15.10) это ветка и реплика человека. `schema` — своя схема
    ответа (автор с источниками, 15.20) вместо обычной.
    """
    if content is None:
        content = {"канал": channel_title, "пост": post}
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(content, ensure_ascii=False)},
    ]
    payload: dict[str, Any] = {"model": model, "messages": messages}
    if provider == "openrouter":
        # Облаку Ollama схема не уходит: structured output оно не умеет.
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "comment",
                "strict": True,
                "schema": schema or writer_schema(can_skip=can_skip),
            },
        }
        payload["provider"] = {"require_parameters": True}

    tokens = 0
    guard = asyncio.timeout(timeout)
    try:
        async with guard:
            for attempt in range(1 if can_skip else 2):
                text, used = await _ask(caller, payload)
                tokens += int(used or 0)
                try:
                    return parse_draft(text, can_skip=can_skip, tokens=tokens)
                except _SkipForbidden:
                    if attempt:
                        break
                    payload = {
                        **payload,
                        "messages": [
                            *messages,
                            {"role": "assistant", "content": text},
                            {"role": "user", "content": RETRY_NO_SKIP},
                        ],
                    }
    except AuthorFailure:
        raise
    except TimeoutError:
        if guard.expired():
            raise AuthorFailure(
                f"модель не ответила за {timeout:g} с", tokens
            ) from None
        raise AuthorFailure("модель не ответила: тайм-аут соединения", tokens) from None
    except Exception as exc:  # noqa: BLE001 — сбой провайдера = сбой автора
        raise AuthorFailure(f"сбой модели — {_reason(exc)}", tokens) from None
    raise AuthorFailure(
        "автор дважды отказался писать, хотя у способа «Заготовка» пропуска нет",
        tokens,
    )


# --------------------------------------------------------------------------
# Точка расширения бота (15.9)
# --------------------------------------------------------------------------


async def notify_approval(db, entry: CommentLog) -> None:
    """Сообщение владельцу в бот: суть поста, черновик, кнопки «Отправить /
    Изменить / Отклонить» — `app/services/commenter_bot.py` (15.9).

    Импорт внутри: модуль бота сам берёт отсюда промпты и разбор ответа
    автора, и импорт на уровне модуля дал бы цикл.
    """
    from app.services.commenter_bot import notify_approval as send

    await send(db, entry)


async def notify_draft_failed(db, entry: CommentLog, reason: str) -> None:
    """«Черновик не готов» владельцу в бот (15.14): режим «С
    подтверждением», автор не написал текст. Импорт внутри — по той же
    причине, что у `notify_approval`."""
    from app.services.commenter_bot import notify_draft_failed as send

    await send(db, entry, reason)


# --------------------------------------------------------------------------
# Конвейер
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Step:
    """Исход прогона: `defer_until` — отложить задачу до этого момента и
    продолжить с `payload` (воркер пишет его в задачу)."""

    defer_until: datetime.datetime | None = None
    payload: dict | None = None


@dataclass
class _Writer:
    provider: str
    model: str
    caller: Callable[[dict], Awaitable[tuple[str, int]]]
    # пометка для журнала строки: модель источника не подошла активному
    # провайдеру и заменена моделью кабинета (15.14)
    note: str = ""


def resolve_writer(
    integration: Integration | None,
    settings: CommenterSettings | None,
    secrets: dict[str, str],
    llm_caller=None,
) -> tuple[_Writer | None, str]:
    """Автор источника — провайдер, модель, вызов — или причина, почему его
    нет. Единственное место выбора: комментарий (15.8), ответ на ответ (15.10)
    и «Изменить» в боте (15.9).

    Модель источника берётся, только если выбрана для активного провайдера
    (15.14): ID OpenRouter облаку Ollama непонятен, и наоборот — автор падал
    с 404. Иначе — модель кабинета активного провайдера и пометка в журнал.
    """
    if integration is None or not integration.openrouter_enabled:
        return None, "обработка ИИ выключена на вкладке «Интеграции»"
    provider = active_provider(integration)
    if not active_api_key(integration, secrets):
        name = "Ollama" if provider == "ollama" else "OpenRouter"
        return None, f"нет ключа {name} на вкладке «Интеграции»"
    cabinet = active_model(integration)
    own = ((settings.writer_model if settings else "") or "").strip()
    chosen_for = model_provider(own, settings.writer_provider if settings else None)
    model, note = cabinet, ""
    if own and chosen_for == provider:
        model = own
    elif own and chosen_for is not None:
        note = (
            f"модель источника {own} выбрана для {PROVIDER_NAMES[chosen_for]}, "
            f"активен {PROVIDER_NAMES[provider]} — взята модель кабинета {cabinet}"
        )
    caller = llm_caller or llm_caller_for(integration, secrets)
    return _Writer(provider=provider, model=model, caller=caller, note=note), ""


@dataclass
class _Run:
    db: Any
    user_id: int
    payload: dict
    telegram: Any
    resolve: Callable[..., Awaitable[Any]]
    llm_caller: Any
    now: datetime.datetime
    source: Monitor
    channel: MonitorChannel
    settings: CommenterSettings
    integration: Integration | None
    post_date: datetime.datetime
    entry: CommentLog | None = None
    notes: list[str] = field(default_factory=list)
    secrets: dict[str, str] | None = None
    writer: _Writer | None = None

    @property
    def chat_id(self) -> int:
        return int(self.payload["chat_id"])

    @property
    def post_id(self) -> int:
        return int(self.payload["post_id"])

    @property
    def username(self) -> str | None:
        return self.payload.get("channel_username") or self.channel.chat_username

    @property
    def title(self) -> str:
        return self.channel.chat_title or self.channel.chat_target

    @property
    def text(self) -> str:
        return self.payload.get("text") or ""


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _aware(value: datetime.datetime | None) -> datetime.datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


def _when(raw: Any) -> datetime.datetime | None:
    try:
        return _aware(datetime.datetime.fromisoformat(str(raw)))
    except (TypeError, ValueError):
        return None


def _labelled(comment: str, evidence: factcheck.Evidence, settings) -> str:
    """Комментарий автора с источниками: метки — только с номерами пакета
    этого поста, а при выключенных ссылках — никаких. Так их видит и бот, и
    журнал; ссылками их делает слой 15.4 при отправке."""
    links = factcheck.send_links(evidence.to_json(), settings) or {}
    return keep_labels(comment, links)


async def _first(db, stmt):
    return (await db.scalars(stmt.limit(1))).first()


class CommenterPipeline:
    """Конвейер `comment_post`. Зависимости — атрибуты: тест подменяет их."""

    def __init__(
        self,
        *,
        decisions: post_filter.Ask = decisions_api.ask,
        alert=alert_owner,
        notify: Callable[[Any, CommentLog], Awaitable[None]] = notify_approval,
        notify_failed: Callable[
            [Any, CommentLog, str], Awaitable[None]
        ] = notify_draft_failed,
        author_timeout: float = AUTHOR_TIMEOUT,
        rng=None,
    ):
        # вызов Decisions (тело → ответ API): тест подставляет двойника
        self.decisions = decisions
        self.alert = alert
        self.notify = notify
        self.notify_failed = notify_failed
        self.author_timeout = author_timeout
        self.rng = rng
        # транспорт HTTP клиента Tavily (15.20): тест подставляет MockTransport
        self.tavily_transport = None

    # ------------------------------------------------------------------
    # Вход
    # ------------------------------------------------------------------

    async def run(
        self,
        db,
        user_id: int,
        payload: dict,
        *,
        telegram,
        resolve,
        llm_caller=None,
    ) -> Step:
        repo = TenantRepo(db, user_id)
        entry = None
        if payload.get("entry_id") is not None:
            entry = await _first(
                db, repo.query(CommentLog).where(CommentLog.id == payload["entry_id"])
            )
        loaded, problem = await self._load(db, user_id, payload)
        if loaded is None:
            # Источник выключен, удалён, канал выключен — без отправки. Строку
            # не плодим; уже заявленную закрываем понятной причиной.
            logger.info(
                "Комментатор: пост %s не комментируется — %s",
                payload.get("post_id"),
                problem,
            )
            if entry is not None:
                await self._abandon(db, user_id, entry, problem, payload)
            return Step()
        source, channel, settings, integration = loaded
        post_date = _when(payload.get("post_date"))
        if post_date is None:
            raise ValueError("в задаче comment_post нет даты поста")
        run = _Run(
            db=db,
            user_id=user_id,
            payload=dict(payload),
            telegram=telegram,
            resolve=resolve,
            llm_caller=llm_caller,
            now=_utcnow(),
            source=source,
            channel=channel,
            settings=settings,
            integration=integration,
            post_date=post_date,
            entry=entry,
            notes=list(payload.get("notes") or []),
        )
        stage = payload.get("stage")
        if stage is None:
            return await self._start(run)
        if entry is None:
            logger.warning("Комментатор: строка журнала задачи исчезла, шаг %s", stage)
            return Step()
        if stage == STAGE_PUBLISH:
            return await self._publish_ready(run)
        if stage == STAGE_PLACEHOLDER:
            return await self._placeholder(run)
        if stage == STAGE_EDIT:
            return await self._resume_edit(run)
        raise ValueError(f"неизвестный шаг конвейера Комментатора: {stage}")

    async def _load(self, db, user_id: int, payload: dict):
        repo = TenantRepo(db, user_id)
        source = await _first(
            db,
            repo.query(Monitor).where(
                Monitor.public_id == payload.get("monitor_public_id")
            ),
        )
        if source is None:
            return None, "источник удалён"
        if source.action_kind != ACTION_COMMENTER:
            return None, "источник не Комментатор"
        if not source.is_active:
            return None, "источник выключен"
        channel = await _first(
            db,
            repo.query(MonitorChannel).where(
                MonitorChannel.id == payload.get("channel_id"),
                MonitorChannel.monitor_id == source.id,
            ),
        )
        if channel is None:
            return None, "канал удалён из источника"
        if not channel.is_active:
            return None, "канал выключен"
        settings = await _first(
            db,
            repo.query(CommenterSettings).where(
                CommenterSettings.monitor_id == source.id
            ),
        )
        if settings is None:
            return None, "у источника нет настроек Комментатора"
        integration = await _first(db, repo.query(Integration))
        return (source, channel, settings, integration), ""

    # ------------------------------------------------------------------
    # Первый шаг: заслоны, проверка, способ
    # ------------------------------------------------------------------

    async def _start(self, run: _Run) -> Step:
        settings = run.settings
        if outbound.is_paused(settings, run.now):
            until = _aware(settings.paused_until)
            await self._log(
                run,
                EVENT_PAUSED,
                f"Аккаунт на паузе до {until:%d.%m %H:%M} UTC"
                + (f" ({settings.pause_reason})" if settings.pause_reason else "")
                + " — пост не комментируется",
                status="SKIPPED",
            )
            return Step()
        if run.now - run.post_date > FRESH_FOR:
            if await self._claim(run, status="skipped", skip_reason="пост устарел"):
                await self._log(run, EVENT_SKIPPED, "Пропущен: пост устарел", "SKIPPED")
            return Step()
        left = await outbound.daily_quota_left(
            run.db,
            user_id=run.user_id,
            monitor_id=run.source.id,
            limit=settings.daily_limit,
            now=run.now,
        )
        if left <= 0:
            reason = f"суточный лимит {settings.daily_limit} сообщений исчерпан"
            if await self._claim(run, status="skipped", skip_reason=reason):
                await self._log(run, EVENT_SKIPPED, f"Пропущен: {reason}", "SKIPPED")
            return Step()

        writer, problem = self._writer(run)
        entry = await self._claim(
            run,
            status="awaiting",
            provider=writer.provider if writer else None,
            model=writer.model if writer else None,
        )
        if entry is None:
            logger.info("Комментатор: пост %s уже в журнале", run.post_id)
            return Step()
        if writer is None:
            return await self._draft_failed(run, problem)
        run.writer = writer

        if await self._precheck(run):
            return Step()

        if run.channel.publish_way == "placeholder":
            return await self._delay_then(run, STAGE_PLACEHOLDER)

        try:
            draft = await self._compose(run, can_skip=True)
        except AuthorFailure as failure:
            return await self._draft_failed(
                run, f"автор не написал комментарий: {failure.reason}"
            )
        entry.post_summary = draft.summary or None
        if draft.skip:
            return await self._skip(
                run, f"Пропущен автором: {draft.reason}", event=EVENT_SKIPPED_AUTHOR
            )
        await self._first_version(run, draft)
        await run.db.commit()
        if settings.mode != "auto":
            return await self._await_approval(run)
        return await self._delay_then(run, STAGE_PUBLISH)

    async def _claim(self, run: _Run, *, status: str, **fields) -> CommentLog | None:
        entry = await outbound.claim_post(
            run.db,
            user_id=run.user_id,
            monitor_id=run.source.id,
            chat_id=run.chat_id,
            post_id=run.post_id,
            status=status,
            channel_id=run.channel.id,
            chat_title=run.title,
            channel_url=f"https://t.me/{run.username}" if run.username else None,
            post_url=post_link(run.username, run.chat_id, run.post_id),
            post_date=run.post_date,
            post_text=run.text or None,
            mode=run.settings.mode,
            **fields,
        )
        run.entry = entry
        return entry

    async def _first_version(self, run: _Run, draft: Draft) -> None:
        """Черновик автора — текущий текст строки и версия 1 истории (15.28):
        по ней потом видно, что написала модель до правок владельца."""
        entry, writer = run.entry, run.writer
        assert entry is not None
        entry.comment_text = draft.comment
        await record_draft(
            run.db,
            entry,
            source="model",
            text=draft.comment,
            provider=writer.provider if writer else None,
            model=writer.model if writer else None,
            tokens=draft.tokens,
        )

    def _secrets(self, run: _Run) -> dict[str, str]:
        if run.secrets is None:
            run.secrets = (
                integration_secrets(run.integration) if run.integration else {}
            )
        return run.secrets

    def _writer(self, run: _Run) -> tuple[_Writer | None, str]:
        writer, problem = resolve_writer(
            run.integration, run.settings, self._secrets(run), run.llm_caller
        )
        if writer is not None and writer.note and writer.note not in run.notes:
            run.notes.append(writer.note)
        return writer, problem

    async def _precheck(self, run: _Run) -> bool:
        """Фильтр перед ответом, шаг модели (15.31). True — пост пропущен.

        Стоп-слова отсеял слушатель (они бесплатны и срабатывают первыми);
        здесь — d1.2-ultra, если фильтр в режиме «Модель».
        """
        settings, entry = run.settings, run.entry
        assert entry is not None
        config = post_filter.config_of(settings, run.source.stop_words)
        if config.mode != "model":
            return False
        key = (self._secrets(run).get("openrouter_api_key") or "").strip()
        if not key:
            run.notes.append(NOTE_PRECHECK_NO_KEY)
            return False
        result = await post_filter.decide(
            config,
            run.text,
            api_key=key,
            base_url=run.integration.openrouter_base_url if run.integration else None,
            ask=self.decisions,
        )
        await self._tokens(run, result.tokens)
        if result.passed is None:
            logger.info("фильтр Комментатора: %s", result.reason_text)
            run.notes.append(NOTE_PRECHECK_NO_ANSWER)
            return not post_filter.lets_through(result, fail_open=FILTER_FAIL_OPEN)
        entry.precheck_verdict = result.verdict
        entry.precheck_probability = result.probability
        if result.passed:
            return False
        entry.provider = "openrouter"
        entry.model = DECISIONS_MODEL
        await self._skip(
            run, f"Пропущен: {result.reason_text}", event=EVENT_SKIPPED_PRECHECK
        )
        return True

    async def _compose(self, run: _Run, *, can_skip: bool) -> Draft:
        writer = run.writer or self._writer(run)[0]
        if writer is None:
            raise AuthorFailure(self._writer(run)[1])
        run.writer = writer
        settings = run.settings
        evidence = await self._evidence(run, writer)
        checked = evidence is not None and evidence.usable
        system = writer_system_prompt(settings.writer_prompt, can_skip=can_skip)
        content = schema = None
        if checked:
            assert evidence is not None
            system = factcheck_system_prompt(
                settings.factcheck_prompt,
                can_skip=can_skip,
                links=settings.factcheck_links,
            )
            content = {
                "канал": run.title,
                "пост": run.text,
                **factcheck.author_content(evidence),
            }
            schema = writer_schema(can_skip=can_skip, verdicts=True)
        try:
            draft = await compose(
                writer.caller,
                provider=writer.provider,
                model=writer.model,
                system=system,
                post=run.text,
                channel_title=run.title,
                can_skip=can_skip,
                timeout=self.author_timeout,
                content=content,
                schema=schema,
            )
        except AuthorFailure as failure:
            await self._tokens(run, failure.tokens)
            raise
        await self._tokens(run, draft.tokens)
        if draft.warning:
            run.notes.append(draft.warning)
        if checked and not draft.skip:
            assert evidence is not None and run.entry is not None
            data = evidence.to_json()
            data["verdicts"] = factcheck.normalize_verdicts(
                list(draft.verdicts), evidence
            )
            run.entry.factcheck_json = data
            draft = replace(draft, comment=_labelled(draft.comment, evidence, settings))
            if not draft.comment:
                raise AuthorFailure("в комментарии одни метки источников", draft.tokens)
        return draft

    async def _evidence(self, run: _Run, writer: _Writer) -> factcheck.Evidence | None:
        """Пакет доказательств поста (15.19) — или None, если проверка
        выключена. Пакет уже в строке (повтор шага) — берётся оттуда, без
        нового поиска. Сбой, лимит, нет ключа — пакет с причиной и пометка
        в журнале строки: комментарий пишется без проверки."""
        entry = run.entry
        if not run.settings.factcheck_enabled or entry is None:
            return None
        if entry.factcheck_json is not None:
            return factcheck.Evidence.from_json(entry.factcheck_json)
        links = run.payload.get("links")
        if not isinstance(links, list):
            links = factcheck.post_links(run.text)
        evidence = await factcheck.gather_evidence(
            post=run.text,
            links=links,
            api_key=self._secrets(run).get("tavily_api_key"),
            caller=writer.caller,
            provider=writer.provider,
            model=writer.model,
            max_claims=run.settings.factcheck_max_claims,
            social=run.settings.factcheck_social,
            transport=self.tavily_transport,
        )
        entry.factcheck_json = evidence.to_json()
        if evidence.reason is not None:
            run.notes.append(f"Проверка фактов не выполнена: {evidence.reason_text}")
        await self._tokens(run, evidence.tokens)
        await run.db.commit()
        return evidence

    async def _tokens(self, run: _Run, tokens: int) -> None:
        if tokens <= 0:
            return
        if run.entry is not None:
            run.entry.tokens = (run.entry.tokens or 0) + tokens
        await _add_tokens(
            run.db,
            run.user_id,
            tokens,
            now=run.now,
            commit=False,
            source_public_id=run.source.public_id,
            chat_id=run.chat_id,
            chat_title=run.title,
        )
        await run.db.commit()

    # ------------------------------------------------------------------
    # Задержка
    # ------------------------------------------------------------------

    async def _delay_then(self, run: _Run, stage: str) -> Step:
        delay = outbound.pick_delay(run.settings, rng=self.rng)
        if delay <= 0:
            return await self._continue(run, stage)
        until = run.now + datetime.timedelta(seconds=delay)
        deadline = max(run.post_date + FRESH_FOR, until + DEFER_GRACE)
        return self._defer(run, stage, until, deadline)

    async def _continue(self, run: _Run, stage: str) -> Step:
        if stage == STAGE_PUBLISH:
            return await self._publish_ready(run)
        return await self._placeholder(run)

    def _defer(
        self,
        run: _Run,
        stage: str,
        until: datetime.datetime,
        deadline: datetime.datetime | None = None,
    ) -> Step:
        assert run.entry is not None
        if deadline is None:
            deadline = _when(run.payload.get("deadline")) or (run.post_date + FRESH_FOR)
        return Step(
            defer_until=until,
            payload={
                **run.payload,
                "entry_id": run.entry.id,
                "stage": stage,
                "deadline": deadline.isoformat(),
                "notes": run.notes,
            },
        )

    def _stale(self, run: _Run) -> bool:
        if run.payload.get("stage") is None:
            return False  # первый проход: свежесть проверена в начале
        deadline = _when(run.payload.get("deadline")) or (run.post_date + FRESH_FOR)
        return run.now > deadline

    # ------------------------------------------------------------------
    # Способ А
    # ------------------------------------------------------------------

    async def _publish_ready(self, run: _Run) -> Step:
        entry = run.entry
        assert entry is not None
        if self._stale(run):
            return await self._skip(run, "пост устарел, пока выдерживалась пауза")
        target = await self._target(run)
        if target is None:
            return Step()
        client, entity = target
        result = await outbound.publish_comment(
            run.db,
            run.telegram,
            client,
            settings=run.settings,
            entry=entry,
            channel=entity,
            text=entry.comment_text or "",
            channel_username=run.username,
            alert=self.alert,
            allowed_links=factcheck.send_links(entry.factcheck_json, run.settings),
        )
        if not result.ok:
            return await self._refused(run, result, STAGE_PUBLISH)
        await self._finish(run)
        await self._log(run, EVENT_SENT, "Комментарий опубликован", "SENT")
        return Step()

    # ------------------------------------------------------------------
    # Способ Б
    # ------------------------------------------------------------------

    async def _placeholder(self, run: _Run) -> Step:
        entry = run.entry
        assert entry is not None
        if self._stale(run):
            return await self._skip(run, "пост устарел, пока выдерживалась пауза")
        writer, problem = self._writer(run)
        if writer is None:
            # без автора заготовка навсегда осталась бы заготовкой
            return await self._draft_failed(run, problem)
        run.writer = writer
        placeholder = (run.channel.placeholder_text or "").strip()
        if not placeholder:
            return await self._fail(
                run, "у канала не задан текст заготовки", event=EVENT_ERROR
            )
        target = await self._target(run)
        if target is None:
            return Step()
        client, entity = target
        result = await outbound.publish_comment(
            run.db,
            run.telegram,
            client,
            settings=run.settings,
            entry=entry,
            channel=entity,
            text=placeholder,
            placeholder=True,
            channel_username=run.username,
            alert=self.alert,
        )
        if not result.ok:
            return await self._refused(run, result, STAGE_PLACEHOLDER)
        await self._log(run, EVENT_PLACEHOLDER, "Заготовка опубликована", "SENT")

        try:
            draft = await self._compose(run, can_skip=False)
        except AuthorFailure as failure:
            return await self._not_replaced(
                run, f"автор не написал текст: {failure.reason}"
            )
        await self._first_version(run, draft)
        entry.post_summary = draft.summary or None
        await run.db.commit()
        if run.settings.mode != "auto":
            return await self._await_approval(run)
        return await self._replace(run, client)

    async def _resume_edit(self, run: _Run) -> Step:
        try:
            client = await run.telegram.client_for(run.db, run.user_id)
        except Exception as exc:  # noqa: BLE001 — исход записывается
            return await self._not_replaced(
                run, f"нет связи с Telegram: {_reason(exc)}"
            )
        if client is None:
            return await self._not_replaced(run, "Telegram-аккаунт не подключён")
        return await self._replace(run, client)

    async def _replace(self, run: _Run, client) -> Step:
        entry = run.entry
        assert entry is not None
        result = await outbound.edit_comment(
            run.db,
            run.telegram,
            client,
            settings=run.settings,
            entry=entry,
            text=entry.comment_text or "",
            alert=self.alert,
            allowed_links=factcheck.send_links(entry.factcheck_json, run.settings),
        )
        if result.ok:
            await self._finish(run)
            await self._log(run, EVENT_REPLACED, "Заготовка заменена", "SENT")
            return Step()
        if result.refusal == outbound.FLOOD_WAIT and result.retry_after:
            # заготовку заменить лучше поздно, чем никогда: срок свежести
            # на правку не действует
            return self._defer(run, STAGE_EDIT, result.retry_after)
        return await self._not_replaced(run, result.reason)

    # ------------------------------------------------------------------
    # Исходы
    # ------------------------------------------------------------------

    async def _target(self, run: _Run):
        """Клиент и сущность канала — или None (строка закрыта ошибкой)."""
        try:
            client = await run.telegram.client_for(run.db, run.user_id)
        except Exception as exc:  # noqa: BLE001 — исход записывается
            await self._fail(run, f"нет связи с Telegram: {_reason(exc)}")
            return None
        if client is None:
            await self._fail(run, "Telegram-аккаунт не подключён")
            return None
        spec = {"chat_id": run.chat_id, "chat_target": run.channel.chat_target}
        try:
            entity = await run.resolve(client, spec)
        except Exception as exc:  # noqa: BLE001 — исход записывается
            await self._fail(run, f"канал не открылся: {_reason(exc)}")
            return None
        return client, entity

    async def _refused(self, run: _Run, result: outbound.OutboundResult, stage: str):
        """Отказ публикации. Строку уже дописал слой 15.4."""
        if result.refusal == outbound.FLOOD_WAIT and result.retry_after:
            return self._defer(run, stage, result.retry_after)
        if result.refusal == outbound.DUPLICATE:
            return Step()
        await self._finish(run)
        if result.refusal == outbound.PAUSED:
            await self._log(run, EVENT_PAUSED, result.reason, "SKIPPED")
        elif result.refusal in (outbound.QUOTA, outbound.FORBIDDEN_CONTENT):
            await self._log(
                run, EVENT_SKIPPED, f"Не отправлен: {result.reason}", "SKIPPED"
            )
        else:
            await self._log(
                run, EVENT_SEND_ERROR, f"Ошибка отправки: {result.reason}", "ERROR"
            )
        return Step()

    async def _skip(
        self, run: _Run, reason: str, *, event: str = EVENT_SKIPPED
    ) -> Step:
        entry = run.entry
        assert entry is not None
        entry.status = "skipped"
        entry.skip_reason = reason
        await self._finish(run)
        await self._log(run, event, reason, "SKIPPED")
        return Step()

    async def _fail(
        self, run: _Run, reason: str, *, event: str = EVENT_SEND_ERROR
    ) -> Step:
        entry = run.entry
        assert entry is not None
        entry.status = "error"
        entry.error = reason
        await self._finish(run)
        await self._log(run, event, f"Ошибка: {reason}", "ERROR")
        return Step()

    async def _draft_failed(self, run: _Run, reason: str) -> Step:
        """Автор не написал черновик: строка — `error`. В режиме «С
        подтверждением» владелец ждёт сообщения в боте — без него о сбое он
        не узнал бы вовсе (прод, 2026-11-30); в «Авто» — только журнал."""
        step = await self._fail(run, reason, event=EVENT_ERROR)
        entry = run.entry
        if entry is not None and run.settings.mode != "auto":
            try:
                await self.notify_failed(run.db, entry, reason)
            except Exception as exc:  # noqa: BLE001 — исход уже записан
                logger.warning("сообщение о сбое черновика не ушло: %s", _reason(exc))
        return step

    async def _not_replaced(self, run: _Run, reason: str) -> Step:
        entry = run.entry
        assert entry is not None
        if entry.comment_message_id is not None:
            entry.status = "not_replaced"
        entry.error = reason
        await self._finish(run)
        try:
            await self.alert(
                run.db,
                run.user_id,
                key=ALERT_NOT_REPLACED,
                text=(
                    f"Комментатор «{run.source.title}»: заготовка под постом "
                    f"{entry.post_url} осталась без замены — {reason}."
                ),
            )
        except Exception:  # noqa: BLE001 — тревога не отменяет исход
            logger.warning("тенант %s: тревога о заготовке не ушла", run.user_id)
        await self._log(
            run, EVENT_NOT_REPLACED, f"Заготовка не заменена: {reason}", "ERROR"
        )
        return Step()

    async def _await_approval(self, run: _Run) -> Step:
        entry = run.entry
        assert entry is not None
        entry.status = "awaiting"
        await self._finish(run)
        try:
            await self.notify(run.db, entry)
        except Exception as exc:  # noqa: BLE001 — строка ждёт и без сообщения
            logger.warning("сообщение подтверждения не ушло: %s", _reason(exc))
        await self._log(run, EVENT_AWAITING, "Комментарий ждёт подтверждения", "INFO")
        return Step()

    async def _abandon(
        self, db, user_id: int, entry: CommentLog, problem: str, payload
    ):
        """Источник пропал между шагами: заявленная строка получает причину."""
        if entry.comment_message_id is not None:
            if entry.status == "sent":
                entry.status = "not_replaced"
            entry.error = f"заготовка не заменена: {problem}"
        elif entry.sent_at is None:
            entry.status = "skipped"
            entry.skip_reason = f"не отправлен: {problem}"
        await db.commit()
        await add_log(
            db,
            user_id,
            EVENT_SKIPPED,
            f"Пост не прокомментирован: {problem}. Пост: {entry.post_url}",
            status="SKIPPED",
            chat_id=entry.chat_id,
            chat_title=entry.chat_title,
            scenario=SCENARIO,
        )

    async def _finish(self, run: _Run) -> None:
        """Записать пометки (сбой проверки, ответ не JSON) и закоммитить.

        Только на последнем шаге: слой 15.4 при успехе обнуляет `error`."""
        entry = run.entry
        if entry is not None and run.notes:
            notes = "; ".join(dict.fromkeys(run.notes))
            entry.error = f"{entry.error}; {notes}" if entry.error else notes
        await run.db.commit()

    async def _log(self, run: _Run, event: str, what: str, status: str) -> None:
        entry = run.entry
        parts = [
            what,
            f"Источник «{run.source.title}», канал «{run.title}»",
            f"Пост: {post_link(run.username, run.chat_id, run.post_id)}",
        ]
        if entry is not None and entry.comment_url:
            parts.append(f"Комментарий: {entry.comment_url}")
        await add_log(
            run.db,
            run.user_id,
            event,
            ". ".join(parts),
            status=status,
            chat_id=run.chat_id,
            chat_title=run.title,
            scenario=SCENARIO,
        )
