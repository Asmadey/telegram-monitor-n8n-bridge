"""Источники: задача поиска и её каналы (задача 11.6).

Источник отвечает на вопрос «что ищем», канал — «где ищем». До Фазы 11 это
была одна строка, и пять каналов с общими критериями собрать было нечем.

Потолки здесь не аккуратность, а деньги и время: каждый канал — отдельный
запрос к модели, каждый символ промпта уходит в него целиком. Без потолков
прогон растягивается на часы, а счёт не ограничен ничем.

Запуск идемпотентен НА СЕРВЕРЕ. Кнопка в интерфейсе про чужой сеанс ничего
не знает, а два тапа означают двойной счёт за токены и две доставки одного
и того же.
"""

import json
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import delete, func, select

from app.db import TenantRepo, deleted_count
from app.deps import get_tenant_repo, require_user
from app.models import (
    COMMENT_STATUSES,
    DEFAULT_SKIP_CATEGORIES,
    CommenterSettings,
    CommentLog,
    Integration,
    Job,
    Monitor,
    MonitorChannel,
    SentMessage,
)
from app.security.ratelimit import allow
from app.services import decisions, factcheck, interlocutor, post_filter, tavily
from app.services.channels import CHECK_OK, normalize_channel_target
from app.services.commenter_prompts import (
    DEFAULT_FACTCHECK_PROMPT,
    DEFAULT_INTERLOCUTOR_FACTCHECK_PROMPT,
    DEFAULT_INTERLOCUTOR_PROMPT,
    DEFAULT_REPLY_PROMPT,
    DEFAULT_WRITER_PROMPT,
    INTERLOCUTOR_PRESETS,
    STYLE_PRESETS,
)
from app.services.content_guard import forbidden_content
from app.services.decisions import (
    MAX_CATEGORY_LEN,
    MAX_SKIP_CATEGORIES,
    NORMAL_CATEGORY,
    parse_skip_categories,
)
from app.services.drafts import drafts_of, edited_clause, journal_csv
from app.services.integrations import integration_secrets
from app.services.jobs import STATUS_DONE, STATUS_FAILED, STATUS_RUNNING
from app.services.journal import add_log
from app.services.llm import active_provider, model_provider
from app.services.stopwords import MAX_STOP_WORDS, parse_stop_words

router = APIRouter(dependencies=[Depends(require_user)])

# Каждый канал — отдельный запрос к модели: десять уже заметно и по времени,
# и по счёту. Потолок назван в тексте отказа, чтобы не гадать.
MAX_CHANNELS = 10
MAX_PROMPT_CHARS = 8000
# Потолок токенов канала (13.5) хранится в Integer: больше не сохранить.
# Прежняя граница — общий месячный потолок тенанта — снята вместе с ним (13.19).
MAX_CHANNEL_TOKEN_LIMIT = 2_147_483_647
KIND_POLL = "poll_monitor"
KIND_CHECK = "check_source"


# Режим сборки итога (13.9). Значения перечислены здесь, а не строкой в коде:
# опечатка в режиме тихо оставила бы источник на старом пути, и человек искал
# бы причину в промпте.
ASSEMBLY_MODES = ("prompt", "template")

# Тип действия (15.1). Комментатор работает от push-обновлений (15.7), поэтому
# расписание и ручной прогон сводки к нему не относятся.
KIND_DIGEST = "digest"
KIND_COMMENTER = "commenter"
# «Собеседник» (15.34): отвечает участникам групп. Тоже от push-обновлений,
# настройки — в той же `commenter_settings`, каналы — группы с проверкой.
KIND_INTERLOCUTOR = "interlocutor"
# Типы с настройками `commenter_settings` и проверкой каналов 15.6.
WRITER_KINDS = (KIND_COMMENTER, KIND_INTERLOCUTOR)
KIND_NAMES = {
    KIND_DIGEST: "Сводка",
    KIND_COMMENTER: "Комментатор",
    KIND_INTERLOCUTOR: "Собеседник",
}
# Заготовка уходит в Telegram сообщением: длиннее его потолка не отправить.
MAX_PLACEHOLDER_CHARS = 4096
# Счётчики настроек хранятся в Integer: больше не сохранить. Это потолок
# хранения, а не продукта — у суточного лимита потолка нет (решение владельца).
MAX_INT = 2_147_483_647
# Журнал в окне источника — последние сто строк (решение владельца): больше
# в окне не прочитать, а без потолка параметр вытащил бы всю историю разом.
JOURNAL_LIMIT = 100

# Умолчания настроек Комментатора. Совпадают с умолчаниями колонок
# `commenter_settings`: строка создаётся вместе с источником, и до flush у
# объекта SQLAlchemy этих значений ещё нет.
COMMENTER_DEFAULTS: dict[str, Any] = {
    "mode": "approve",
    "precheck_enabled": False,
    "skip_categories": DEFAULT_SKIP_CATEGORIES,
    "writer_model": None,
    "writer_provider": None,
    "writer_prompt": "",
    "daily_limit": 20,
    "delay_min_seconds": 2,
    "delay_max_seconds": 8,
    "replies_enabled": False,
    "replies_prompt": "",
    # проверка фактов (15.22): умолчания — как у колонок ревизии 0030
    "factcheck_enabled": False,
    "factcheck_links": False,
    "factcheck_max_claims": factcheck.DEFAULT_CLAIMS,
    "factcheck_prompt": "",
    # соцсети в поиске (15.26): по умолчанию ни одной — как у колонки 0031
    "factcheck_social": [],
}
# Свои поля Собеседника (15.34): умолчания — как у колонок ревизии 0034.
INTERLOCUTOR_DEFAULTS: dict[str, Any] = {
    "context_messages": 5,
    "chat_cooldown_minutes": 10,
    "person_cooldown_hours": 24,
}
MAX_CONTEXT_MESSAGES = 20
HINT_CONTEXT_MESSAGES = (
    "Сколько предыдущих сообщений чата видят фильтр и автор вместе с "
    "сообщением; если это ответ — ещё и сообщение, на которое ответили. 0 — "
    "только само сообщение. Больше контекста — точнее решение, но дороже."
)
HINT_COOLDOWNS = (
    "Проверяются до автора (токены не тратятся) и ещё раз перед отправкой. "
    "Частые ответы в одном чате выглядят как бот — за это банят."
)
HINT_INTERLOCUTOR_WORDS = (
    "Ответ — только если в сообщении есть хоть одно слово. Слово ищется как "
    "часть текста без учёта регистра. Пишите основу: «нейросет» поймает "
    "«нейросеть» и «нейросетями». Слишком короткая основа ловит лишнее: «ии» "
    "сработает на «линии»."
)
HINT_INTERLOCUTOR_WORDS_MODEL = (
    "Необязательно. Бесплатный предфильтр: срабатывает первым, до модели — "
    "модель видит только сообщения с хоть одним словом. " + HINT_INTERLOCUTOR_WORDS
)
HINT_INTERLOCUTOR_WRITER_PROMPT = (
    "Как отвечать участнику группы: тон, длина, о чём говорить и чего "
    "избегать. Показан шаблон платформы; пусто — действует он. Запреты "
    "ссылок, @упоминаний и телефонов и формат ответа модели система добавляет "
    "сама — писать их не нужно."
)

# Тексты под полями формы (15.11). Живут здесь, а не в скрипте: одна точка
# правды с умолчаниями, и смысл подсказки правится рядом с тем, что она
# объясняет.
HINT_SKIP_CATEGORIES = (
    "Одна строка — одна причина пропустить пост. Пишите коротко, как заголовок: "
    f"модель выбирает подходящую строку. Категорию «{NORMAL_CATEGORY}» система "
    "добавляет сама. Название выбранной категории попадает в журнал."
)
HINT_WRITER_PROMPT = (
    "Как писать комментарий: тон, длина, о чём говорить и чего избегать. Здесь "
    "же — всё про тему канала: отдельной подсказки о канале нет. Показан шаблон "
    "платформы; пусто — действует он. Запреты ссылок, @упоминаний и телефонов и "
    "формат ответа модели система добавляет сама — писать их не нужно."
)
HINT_REPLIES_PROMPT = (
    "Как отвечать человеку, который ответил на наш комментарий. Отвечаем только "
    "на прямой ответ нам: одному человеку — один раз, в ветке — не больше трёх "
    "наших сообщений, в общий суточный лимит. Показан шаблон платформы; пусто — "
    "действует он. Запреты ссылок, @упоминаний и телефонов и формат ответа "
    "система добавляет сама."
)
HINT_FACTCHECK_PROMPT = (
    "Каким тоном писать комментарий, сверившись с источниками: ирония, "
    "скепсис, вежливое расхождение. Показан шаблон платформы; пусто — действует "
    "он. Вердикты, метки источников, запреты ссылок, @упоминаний и телефонов и "
    "формат ответа система добавляет сама. Каждое утверждение — поиск Tavily "
    "(1 кредит)."
)
HINT_FACTCHECK_LINKS = (
    "Вместо метки источника в комментарии встанет ссылка «(источник)» — только "
    "на страницу, найденную проверкой. Выключено — источник назван словами."
)
HINT_NO_TAVILY = "Добавьте ключ Tavily на «Интеграции»"
HINT_FACTCHECK_LINKS_OFF = (
    "Ссылки на источники ставятся только при включённой проверке фактов"
)
HINT_DAILY_LIMIT = "больше 20–30 в сутки повышает риск ограничений от Telegram"
# «Фильтр перед ответом» (15.31–15.33): подсказки под полями конструктора.
HINT_FILTER_WORDS = (
    "Слово ищется как часть текста без учёта регистра. Пишите основу: "
    "«ваканси» поймает «вакансия» и «вакансии». Слишком короткая основа ловит "
    "лишнее: «курс» сработает на «дискурс»."
)
HINT_FILTER_WORDS_MODEL = (
    "Необязательно. Бесплатный предфильтр: срабатывает первым, до модели. "
    + HINT_FILTER_WORDS
)
HINT_FILTER_QUESTION = (
    "Один вопрос о посте, на который модель отвечает. Спрашивайте о самом "
    "посте, коротко и без двусмысленности: «Это реклама товара или услуги?»."
)
HINT_FILTER_TYPES = (
    "«Да/Нет» — когда признак один: реклама или нет. «Варианты» — когда "
    "пост относится к одной из нескольких групп, и часть из них лишняя. "
    "«Шкала» — когда важна степень: насколько пост по теме."
)
HINT_FILTER_NOUL = (
    "Необязательно. Опишите признаки, а не вывод: «продают товар, есть цена "
    "или ссылка на покупку» понятнее модели, чем «это реклама»."
)
HINT_FILTER_CHOICE = (
    "Название — как вариант будет виден в журнале. «Когда выбирать» — "
    "признаки поста. Добавьте вариант для обычных постов, чтобы модели было "
    "куда отнести нормальный пост. От 2 до 10 вариантов."
)
HINT_FILTER_SCORE = (
    "Уровни — от низшего к высшему, от 2 до 10. Порог сравнивается с баллом, "
    "приведённым к 0–10: верхний уровень — 10, нижний — 0."
)
HINT_FILTER_DIRECTION = (
    "Отсеивает — пост пропускается, только если модель уверенно нашла "
    "лишнее; при сомнении комментарий пишется. Отбирает — ответ только при "
    "уверенном «подходит»; при сомнении — пропуск."
)
HINT_DELAY = (
    "Пауза перед публикацией — случайная, в этих пределах. Действует и на "
    "заготовку, и на комментарий; 0 — без паузы."
)
HINT_MODEL = "Пусто — модель кабинета (вкладка «Интеграция»)."
HINT_NO_BOT = (
    "Подключите бота на странице «Интеграция»: нужен токен бота и ваш личный "
    "ID получателя — кнопки подтверждения работают только в личном чате."
)
HINT_NO_OPENROUTER = (
    "Нужен ключ OpenRouter на странице «Интеграция»: проверку делает OpenRouter "
    "Decisions, даже если тексты пишет Ollama."
)


class CommenterFields(BaseModel):
    """Настройки Комментатора; None — «поле не прислали, не трогать»."""

    mode: Literal["approve", "auto"] | None = None
    # «Фильтр перед ответом» (15.31/15.32): `post_filter.FilterConfig`.
    # Разбирается обработчиком, а не здесь: отказ нужен словами (строкой
    # `detail`), а не списком ошибок pydantic.
    filter_config: dict[str, Any] | None = None
    # Прежние поля проверки (15.3): их шлёт фронтенд до 15.33 в окно
    # выкладки. Присланные без `filter_config` возвращают фильтр к переносу.
    precheck_enabled: bool | None = None
    skip_categories: str | None = None
    # пусто — модель кабинета
    writer_model: str | None = Field(default=None, max_length=255)
    # Провайдер, чей список моделей показан при выборе (15.14). Не прислан —
    # активный провайдер кабинета. Без модели не значит ничего.
    writer_provider: Literal["openrouter", "ollama"] | None = None
    writer_prompt: str | None = None
    daily_limit: int | None = Field(default=None, ge=1, le=MAX_INT)
    delay_min_seconds: int | None = Field(default=None, ge=0, le=MAX_INT)
    delay_max_seconds: int | None = Field(default=None, ge=0, le=MAX_INT)
    replies_enabled: bool | None = None
    replies_prompt: str | None = None
    factcheck_enabled: bool | None = None
    factcheck_links: bool | None = None
    factcheck_max_claims: int | None = Field(
        default=None, ge=factcheck.MIN_CLAIMS, le=factcheck.MAX_CLAIMS
    )
    factcheck_prompt: str | None = None
    # Ключи соцсетей, где поиску можно искать (15.26). Незнакомый ключ — 422:
    # молча отброшенный клиент принял бы за включённую соцсеть.
    factcheck_social: list[str] | None = Field(
        default=None, max_length=len(tavily.SOCIAL_NETWORKS) * 2
    )
    # Свои поля Собеседника (15.34); Комментатору присланные — 400.
    context_messages: int | None = Field(default=None, ge=0, le=MAX_CONTEXT_MESSAGES)
    chat_cooldown_minutes: int | None = Field(default=None, ge=0, le=MAX_INT)
    person_cooldown_hours: int | None = Field(default=None, ge=0, le=MAX_INT)

    @field_validator("factcheck_social")
    @classmethod
    def _known_social(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        unknown = [key for key in value if key not in tavily.SOCIAL_NETWORKS]
        if unknown:
            raise ValueError(f"неизвестные соцсети: {', '.join(unknown)}")
        return tavily.social_keys(value)


class ChannelCreate(BaseModel):
    chat_target: str = Field(min_length=1, max_length=255)
    limit: int = Field(default=20, ge=1, le=200)
    offset_hours: int = Field(default=24, ge=1, le=720)
    extract_prompt: str = ""
    # Ноль — без потолка (13.5).
    token_limit: int = Field(default=0, ge=0, le=MAX_CHANNEL_TOKEN_LIMIT)
    # Способ публикации Комментатора (15.5/15.6). None — «не прислано»: у
    # Сводки присланное поле отвергается, а не молча теряется.
    publish_way: Literal["ready", "placeholder"] | None = None
    placeholder_text: str | None = Field(default=None, max_length=MAX_PLACEHOLDER_CHARS)


class SourceCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    action_kind: Literal["digest", "commenter", "interlocutor"] = "digest"
    # Начальные настройки Комментатора (и Собеседника, 15.34) — в том же
    # запросе (15.11): отказ
    # второго запроса оставил бы созданный источник с умолчаниями.
    commenter: CommenterFields | None = None
    interval_minutes: int = Field(default=60, ge=5, le=10080)
    answer_prompt: str = ""
    assembly_mode: Literal["prompt", "template"] = "prompt"
    # правила оформления для Telegram к итоговому шагу (13.27)
    html_markup: bool = False
    stop_words: str = ""
    is_active: bool = True


class SourceCreateWithChannel(SourceCreate):
    initial_channel: ChannelCreate


class SourceUpdate(BaseModel):
    title: str | None = None
    # Принимается только чтобы отвергнуть: молча проигнорированное поле клиент
    # принял бы за успех (15.1).
    action_kind: str | None = None
    interval_minutes: int | None = Field(default=None, ge=5, le=10080)
    answer_prompt: str | None = None
    assembly_mode: Literal["prompt", "template"] | None = None
    html_markup: bool | None = None
    stop_words: str | None = None
    is_active: bool | None = None


class ChannelUpdate(BaseModel):
    limit: int | None = Field(default=None, ge=1, le=200)
    offset_hours: int | None = Field(default=None, ge=1, le=720)
    extract_prompt: str | None = None
    is_active: bool | None = None
    position: int | None = Field(default=None, ge=0, le=MAX_CHANNELS)
    token_limit: int | None = Field(default=None, ge=0, le=MAX_CHANNEL_TOKEN_LIMIT)
    publish_way: Literal["ready", "placeholder"] | None = None
    placeholder_text: str | None = Field(default=None, max_length=MAX_PLACEHOLDER_CHARS)


def _check_publish(
    source: Monitor, way: str | None, text: str | None, current: tuple[str, str]
) -> tuple[str, str] | None:
    """Способ публикации канала после правки, или None — полей не прислали.

    Сводке поля Комментатора не нужны, и присланное поле — 400, а не молчание:
    проигнорированное поле клиент принял бы за сохранённое. У Комментатора
    заготовка без текста не сохраняется (публиковать нечего), а текст проходит
    тот же заслон, что и комментарий: за ссылки, `@` и телефоны Telegram и
    модераторы групп банят аккаунт как спамера.
    """
    if way is None and text is None:
        return None
    if source.action_kind != KIND_COMMENTER:
        raise HTTPException(
            status_code=400,
            detail="Способ публикации и заготовка есть только у Комментатора",
        )
    way = way if way is not None else current[0]
    text = (text if text is not None else current[1]).strip()
    if way == "placeholder":
        if not text:
            raise HTTPException(
                status_code=400,
                detail="Для способа «заготовка» нужен текст заготовки: без него "
                "публиковать нечего",
            )
        reason = forbidden_content(text)
        if reason:
            raise HTTPException(
                status_code=400,
                detail=f"Заготовку нельзя публиковать: {reason}. Ссылки, "
                "@-упоминания и телефоны — повод забанить аккаунт как спамера",
            )
    return way, text


def _check_prompt(text: str | None, what: str) -> str:
    value = (text or "").strip()
    if len(value) > MAX_PROMPT_CHARS:
        raise HTTPException(
            status_code=400,
            detail=f"{what} длиннее {MAX_PROMPT_CHARS} символов: каждый символ "
            "уходит в модель при каждом прогоне",
        )
    return value


def _check_stop_words(text: str | None) -> str:
    value = text or ""
    if len(parse_stop_words(value)) > MAX_STOP_WORDS:
        raise HTTPException(
            status_code=400,
            detail=f"Стоп-слов больше {MAX_STOP_WORDS}: каждое проверяется на "
            "каждом посте каждого канала",
        )
    return value


def _filter_config(raw: dict[str, Any]) -> post_filter.FilterConfig:
    """Конфиг фильтра из запроса; неверный — 422 с причиной словами."""
    try:
        return post_filter.FilterConfig.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Фильтр перед ответом: {post_filter.config_error(exc)}",
        ) from None


def _check_filter_kind(config: post_filter.FilterConfig, kind: str) -> None:
    """Режим фильтра своего типа (15.34): у Собеседника фильтр обязателен —
    «Ключевые слова» или «Модель»; «Ключевые слова» — только его режим (у
    Комментатора слова отсеивают, а не отбирают)."""
    if kind == KIND_INTERLOCUTOR and config.mode not in ("keywords", "model"):
        raise HTTPException(
            status_code=422,
            detail="Фильтр перед ответом: у Собеседника он обязателен — "
            "«Ключевые слова» или «Модель d1.2-ultra»",
        )
    if kind != KIND_INTERLOCUTOR and config.mode == "keywords":
        raise HTTPException(
            status_code=422,
            detail="Фильтр перед ответом: «Ключевые слова» есть только у "
            "Собеседника — у Комментатора слова отсеивают («Стоп-слова»)",
        )


def _mirrored_words(config: post_filter.FilterConfig) -> str:
    """Стоп-слова источника по фильтру: их читают карточка («стоп-слова
    заданы») и старый код в окно выкладки. У «Без фильтра» — пусто."""
    if config.mode == "none":
        return ""
    return "\n".join(post_filter.split_words(config.words))


# --------------------------------------------------------------------------
# Настройки Комментатора (15.11)
# --------------------------------------------------------------------------


async def _cabinet_can(repo: TenantRepo) -> dict[str, dict[str, Any]]:
    """Что кабинет умеет сейчас: подтверждение через бота и проверку поста.

    Те же условия, что у исполнителей: бот подтверждения пишет только в
    личный чат (`commenter_bot.bot_chat` — положительный id получателя), а
    проверку делает OpenRouter Decisions, даже если тексты пишет Ollama.
    """
    row = (await repo.db.scalars(repo.query(Integration))).first()
    secrets = integration_secrets(row) if row is not None else {}
    sender = ((row.telegram_sender_id if row else "") or "").strip()
    approve = bool(secrets.get("telegram_bot_token")) and (
        sender.isdigit() and int(sender) > 0
    )
    precheck = bool(secrets.get("openrouter_api_key"))
    tavily = bool((secrets.get("tavily_api_key") or "").strip())
    return {
        "approve": {"ok": approve, "hint": "" if approve else HINT_NO_BOT},
        "precheck": {"ok": precheck, "hint": "" if precheck else HINT_NO_OPENROUTER},
        "factcheck": {"ok": tavily, "hint": "" if tavily else HINT_NO_TAVILY},
    }


async def _active_provider(repo: TenantRepo) -> str:
    """Активный провайдер кабинета — тем же правилом, что у конвейера."""
    row = (await repo.db.scalars(repo.query(Integration))).first()
    return active_provider(row) if row is not None else "openrouter"


def _commenter_card(
    settings: CommenterSettings | None,
    stop_words: str = "",
    kind: str = KIND_COMMENTER,
) -> dict[str, Any]:
    """Настройки для клиента. Строки нет (источник создан API до 15.11) —
    умолчания: ровно с ними конвейер и работал бы, будь строка создана.

    `filter_config` — всегда действующий конфиг (15.32): у строки без него —
    перенос из прежних полей, тот же, что читают конвейер и слушатель (у
    Собеседника — его шаблон). Свои поля Собеседника — только в его карточке."""
    config = post_filter.config_for(kind, settings, stop_words).model_dump()
    own = INTERLOCUTOR_DEFAULTS if kind == KIND_INTERLOCUTOR else {}
    if settings is None:
        return {
            **COMMENTER_DEFAULTS,
            **own,
            "factcheck_social": [],
            "filter_config": config,
            "paused_until": None,
            "pause_reason": None,
        }
    card = {name: getattr(settings, name) for name in (*COMMENTER_DEFAULTS, *own)}
    card["filter_config"] = config
    # из базы — только известные ключи и в порядке кнопок (15.26)
    card["factcheck_social"] = tavily.social_keys(settings.factcheck_social)
    # строка до 15.14 провайдера не знает — тот, что выведет и конвейер
    card["writer_provider"] = model_provider(
        settings.writer_model, settings.writer_provider
    )
    card["paused_until"] = settings.paused_until
    card["pause_reason"] = settings.pause_reason
    return card


def _check_categories(text: str) -> str:
    """Категории пропуска — тем же разбором, что и у проверки поста.

    Лишнее не обрезается молча, как это делает разбор у самой проверки:
    человек решил бы, что 21-я категория работает.
    """
    names: list[str] = []
    seen: set[str] = set()
    for line in text.splitlines():
        name = " ".join(line.split())
        if not name or name.casefold() in seen:
            continue
        if len(name) > MAX_CATEGORY_LEN:
            raise HTTPException(
                status_code=400,
                detail=f"Категория длиннее {MAX_CATEGORY_LEN} символов: пишите "
                f"коротко, как заголовок — «{name[:40]}…»",
            )
        seen.add(name.casefold())
        names.append(name)
    if len(names) > MAX_SKIP_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=f"Категорий пропуска больше {MAX_SKIP_CATEGORIES}: каждая едет "
            "в запросе с каждым постом, а длинный список ухудшает выбор",
        )
    return "\n".join(parse_skip_categories(text))


def _own_prompt(text: str, default: str, what: str) -> str:
    """Промпт Комментатора: потолок — как у промптов сводки; текст, равный
    шаблону платформы, хранится пустым — тогда правка шаблона доходит и до
    этого источника, а не застывает копией."""
    value = _check_prompt(text, what)
    return "" if value == default.strip() else value


def _apply_commenter(
    settings: CommenterSettings,
    req: CommenterFields,
    can: dict[str, dict[str, Any]],
    *,
    creating: bool,
    active: str = "openrouter",
    kind: str = KIND_COMMENTER,
) -> None:
    """Проверить присланные поля и записать их в строку настроек.

    Сначала всё проверяется, потом пишется: отказ на середине не должен
    оставить половину правки в объекте сессии.

    Режим и проверка поста сверяются с кабинетом, только когда их ВКЛЮЧАЮТ:
    сохранённое «С подтверждением» у кабинета, где бот потом отключили, не
    мешает поправить лимит — и не превращается молча в «Авто», то есть в
    публикацию без спроса.

    Собеседник (15.34) — та же строка настроек: свои поля (контекст, лимиты
    чата и человека), обязательный фильтр, свои промпты по умолчанию; ответов
    на ответы у него нет.
    """
    interlocutor = kind == KIND_INTERLOCUTOR
    if not interlocutor and any(
        getattr(req, name) is not None for name in INTERLOCUTOR_DEFAULTS
    ):
        raise HTTPException(
            status_code=400,
            detail="Контекст и лимиты чата и человека есть только у Собеседника",
        )
    if interlocutor and req.replies_enabled:
        raise HTTPException(
            status_code=400, detail="У Собеседника нет ответов на ответы"
        )
    if req.mode == "approve" and (creating or settings.mode != "approve"):
        if not can["approve"]["ok"]:
            raise HTTPException(status_code=400, detail=HINT_NO_BOT)
    if req.precheck_enabled and (creating or not settings.precheck_enabled):
        if not can["precheck"]["ok"]:
            raise HTTPException(status_code=400, detail=HINT_NO_OPENROUTER)
    # Фильтр (15.32): «Модель» сверяется с ключом OpenRouter, только когда её
    # ВКЛЮЧАЮТ — как прежняя проверка поста. Новый Собеседник без присланного
    # фильтра получает свой шаблон — без фильтра он не работает.
    raw_config = req.filter_config
    if raw_config is None and interlocutor and creating:
        raw_config = dict(post_filter.INTERLOCUTOR_TEMPLATE)
    config = _filter_config(raw_config) if raw_config is not None else None
    if config is not None:
        _check_filter_kind(config, kind)
    if config is not None and config.mode == "model":
        was = None if creating else post_filter.config_for(kind, settings, "").mode
        if was != "model" and not can["precheck"]["ok"]:
            raise HTTPException(status_code=400, detail=HINT_NO_OPENROUTER)
    # Проверка фактов (15.22) — тем же правилом: ключ Tavily сверяется, когда
    # её ВКЛЮЧАЮТ. Ссылки — только при проверке: без пакета им неоткуда взять
    # адрес. Проверку выключили, о ссылках не сказали — гаснут и они.
    if req.factcheck_enabled and (creating or not settings.factcheck_enabled):
        if not can["factcheck"]["ok"]:
            raise HTTPException(status_code=400, detail=HINT_NO_TAVILY)
    enabled = (
        settings.factcheck_enabled
        if req.factcheck_enabled is None
        else req.factcheck_enabled
    )
    if req.factcheck_links and not enabled:
        raise HTTPException(status_code=400, detail=HINT_FACTCHECK_LINKS_OFF)
    values: dict[str, Any] = {}
    if req.factcheck_enabled is not None:
        values["factcheck_enabled"] = req.factcheck_enabled
        if not req.factcheck_enabled and req.factcheck_links is None:
            values["factcheck_links"] = False
    if req.factcheck_links is not None:
        values["factcheck_links"] = req.factcheck_links
    if req.factcheck_max_claims is not None:
        values["factcheck_max_claims"] = req.factcheck_max_claims
    if req.factcheck_social is not None:
        # Без проверки фактов выбор хранится, но не действует: кнопки в форме
        # гаснут, а не сбрасываются — включённая снова проверка его вернёт.
        values["factcheck_social"] = list(req.factcheck_social)
    if req.factcheck_prompt is not None:
        values["factcheck_prompt"] = _own_prompt(
            req.factcheck_prompt,
            DEFAULT_INTERLOCUTOR_FACTCHECK_PROMPT
            if interlocutor
            else DEFAULT_FACTCHECK_PROMPT,
            "Промпт проверки фактов",
        )
    for name in INTERLOCUTOR_DEFAULTS:
        if getattr(req, name) is not None:
            values[name] = getattr(req, name)
    if req.mode is not None:
        values["mode"] = req.mode
    if req.precheck_enabled is not None:
        values["precheck_enabled"] = req.precheck_enabled
    if req.skip_categories is not None:
        values["skip_categories"] = _check_categories(req.skip_categories)
    if config is not None:
        values["filter_config"] = config.model_dump()
        # старое поле правдиво для выгрузки и старого кода в окно выкладки
        values["precheck_enabled"] = config.mode == "model"
    elif req.precheck_enabled is not None or req.skip_categories is not None:
        # старый клиент правит старые поля — действует перенос из них
        values["filter_config"] = None
    if req.writer_model is not None:
        # модель хранится вместе с провайдером, для которого выбрана (15.14):
        # переключение провайдера иначе делало её чужой — 404 у автора
        model = req.writer_model.strip() or None
        values["writer_model"] = model
        values["writer_provider"] = (req.writer_provider or active) if model else None
    if req.writer_prompt is not None:
        values["writer_prompt"] = _own_prompt(
            req.writer_prompt,
            DEFAULT_INTERLOCUTOR_PROMPT if interlocutor else DEFAULT_WRITER_PROMPT,
            "Промпт автора",
        )
    if req.replies_prompt is not None:
        values["replies_prompt"] = _own_prompt(
            req.replies_prompt, DEFAULT_REPLY_PROMPT, "Промпт ответов"
        )
    for name in ("daily_limit", "replies_enabled"):
        if getattr(req, name) is not None:
            values[name] = getattr(req, name)
    low = req.delay_min_seconds
    high = req.delay_max_seconds
    low = settings.delay_min_seconds if low is None else low
    high = settings.delay_max_seconds if high is None else high
    if low > high:
        # сравнение — с итогом правки: присланное «от» против СОХРАНЁННОГО «до»
        raise HTTPException(
            status_code=400,
            detail=f"Задержка «от» ({low} с) больше, чем «до» ({high} с)",
        )
    values["delay_min_seconds"], values["delay_max_seconds"] = low, high
    for name, value in values.items():
        setattr(settings, name, value)


def _new_settings(repo: TenantRepo, kind: str = KIND_COMMENTER) -> CommenterSettings:
    # Умолчания — явно: до flush у объекта SQLAlchemy их ещё нет, а проверка
    # задержки сравнивает с сохранёнными значениями.
    # Списки — копией: общий объект умолчаний не должен оказаться в строке.
    values = {
        k: list(v) if isinstance(v, list) else v for k, v in COMMENTER_DEFAULTS.items()
    }
    values.update(INTERLOCUTOR_DEFAULTS)
    if kind == KIND_INTERLOCUTOR:
        values["filter_config"] = dict(post_filter.INTERLOCUTOR_TEMPLATE)
    return CommenterSettings(user_id=repo.user_id, **values)


async def _settings_of(repo: TenantRepo, source_id: int) -> CommenterSettings | None:
    return (
        await repo.db.scalars(
            repo.query(CommenterSettings).where(
                CommenterSettings.monitor_id == source_id
            )
        )
    ).first()


def _channel_card(channel: MonitorChannel, sent_count: int = 0) -> dict[str, Any]:
    return {
        "channel_id": channel.id,
        "chat_target": channel.chat_target,
        "chat_title": channel.chat_title,
        "chat_username": channel.chat_username,
        "chat_id": channel.chat_id,
        "limit": channel.limit_count,
        "offset_hours": channel.offset_hours,
        "extract_prompt": channel.extract_prompt,
        "token_limit": channel.token_limit,
        "position": channel.position,
        "is_active": channel.is_active,
        "last_checked": channel.last_checked,
        "fail_streak": channel.fail_streak,
        "sent_count": sent_count,
        # Исход проверки (13.6). NULL — «не проверяли», и интерфейс обязан
        # показать это третьим состоянием, а не зелёным.
        "check_status": channel.check_status,
        "check_detail": channel.check_detail,
        "checked_at": channel.checked_at,
        "publish_way": channel.publish_way,
        "placeholder_text": channel.placeholder_text,
    }


def _source_card(
    source: Monitor,
    channels: list[MonitorChannel],
    counts: dict[int, int],
    settings: CommenterSettings | None = None,
) -> dict[str, Any]:
    return {
        "public_id": source.public_id,
        "title": source.title,
        "action_kind": source.action_kind,
        "interval_minutes": source.interval_minutes,
        "answer_prompt": source.answer_prompt,
        "assembly_mode": source.assembly_mode,
        "html_markup": source.html_markup,
        "stop_words": source.stop_words,
        "is_active": source.is_active,
        "running": source.running,
        "last_run_at": source.last_run_at,
        "last_outcome": source.last_outcome,
        "created_at": source.created_at,
        # Настройки — только у Комментатора и Собеседника (одна таблица,
        # 15.34): у Сводки их нет, и пустой объект выглядел бы настройками,
        # которые где-то действуют (15.11).
        "commenter": (
            _commenter_card(settings, source.stop_words, source.action_kind)
            if source.action_kind in WRITER_KINDS
            else None
        ),
        "channels": [
            _channel_card(c, counts.get(c.chat_id or 0, 0))
            for c in sorted(channels, key=lambda c: (c.position, c.id))
        ],
    }


async def _get_or_404(repo: TenantRepo, public_id: str) -> Monitor:
    source = (
        await repo.db.scalars(repo.query(Monitor).where(Monitor.public_id == public_id))
    ).first()
    if source is None:
        # 404, а не 403: 403 подтверждает существование объекта
        raise HTTPException(status_code=404, detail="Источник не найден")
    return source


async def _channels_of(repo: TenantRepo, source_id: int) -> list[MonitorChannel]:
    return list(
        await repo.db.scalars(
            select(MonitorChannel)
            .where(MonitorChannel.monitor_id == source_id)
            .order_by(MonitorChannel.position, MonitorChannel.id)
        )
    )


async def _sent_counts(repo: TenantRepo, chat_ids: list[int]) -> dict[int, int]:
    if not chat_ids:
        return {}
    stmt = (
        repo.query(SentMessage)
        .with_only_columns(SentMessage.chat_id, func.count())
        .where(SentMessage.chat_id.in_(chat_ids))
        .group_by(SentMessage.chat_id)
    )
    return {chat_id: count for chat_id, count in (await repo.db.execute(stmt)).all()}


@router.get("/api/sources")
async def list_sources(repo: TenantRepo = Depends(get_tenant_repo)) -> dict:
    sources = list(await repo.db.scalars(repo.query(Monitor).order_by(Monitor.id)))
    channels = list(
        await repo.db.scalars(
            repo.query(MonitorChannel).order_by(
                MonitorChannel.position, MonitorChannel.id
            )
        )
    )
    counts = await _sent_counts(repo, [c.chat_id for c in channels if c.chat_id])
    by_source: dict[int, list[MonitorChannel]] = {}
    for channel in channels:
        by_source.setdefault(channel.monitor_id, []).append(channel)
    settings = {
        row.monitor_id: row
        for row in await repo.db.scalars(repo.query(CommenterSettings))
    }
    return {
        "sources": [
            _source_card(s, by_source.get(s.id, []), counts, settings.get(s.id))
            for s in sources
        ]
    }


@router.post("/api/sources", status_code=201)
async def create_source(
    req: SourceCreate, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    return await _create_source(req, repo)


@router.post("/api/sources/with-channel", status_code=201)
async def create_source_with_channel(
    req: SourceCreateWithChannel, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    return await _create_source(req, repo, req.initial_channel)


async def _create_source(
    req: SourceCreate, repo: TenantRepo, initial_channel: ChannelCreate | None = None
) -> dict:
    settings: CommenterSettings | None = None
    if req.action_kind in WRITER_KINDS:
        # Проверка — ДО записи: отвергнутые настройки не оставляют источника.
        settings = _new_settings(repo, req.action_kind)
        _apply_commenter(
            settings,
            req.commenter or CommenterFields(),
            await _cabinet_can(repo),
            creating=True,
            active=await _active_provider(repo),
            kind=req.action_kind,
        )
    elif req.commenter is not None:
        raise HTTPException(
            status_code=400,
            detail="Настройки ответов есть только у Комментатора и Собеседника",
        )
    source = Monitor(
        public_id=uuid.uuid4().hex[:8],
        user_id=repo.user_id,
        title=req.title.strip(),
        action_kind=req.action_kind,
        interval_minutes=req.interval_minutes,
        answer_prompt=_check_prompt(req.answer_prompt, "Промпт оформления"),
        assembly_mode=req.assembly_mode,
        html_markup=req.html_markup,
        stop_words=_check_stop_words(req.stop_words),
        is_active=req.is_active,
    )
    if (
        req.action_kind == KIND_COMMENTER
        and settings is not None
        and settings.filter_config is not None
    ):
        source.stop_words = _mirrored_words(
            post_filter.FilterConfig.model_validate(settings.filter_config)
        )
    repo.db.add(source)
    if settings is not None or initial_channel is not None:
        await repo.db.flush()
    if settings is not None:
        # Источник и его настройки — одной транзакцией: Комментатор без строки
        # настроек конвейер не обслуживает вовсе.
        settings.monitor_id = source.id
        repo.db.add(settings)
    channels: list[MonitorChannel] = []
    if initial_channel is not None:
        channel = _new_channel(source, initial_channel, position=0)
        channels.append(channel)
        repo.db.add(channel)
    if channels and source.action_kind in WRITER_KINDS:
        await _queue_check(repo, source)
    else:
        await repo.db.commit()
    await repo.db.refresh(source)
    for channel in channels:
        await repo.db.refresh(channel)
    if settings is not None:
        await repo.db.refresh(settings)
    await add_log(
        repo.db,
        repo.user_id,
        "SOURCE_ADDED",
        f"Создан источник «{source.title}»",
        "SUCCESS",
        chat_title=source.title,
    )
    return _source_card(source, channels, {}, settings)


@router.patch("/api/sources/{public_id}")
async def update_source(
    public_id: str, req: SourceUpdate, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    source = await _get_or_404(repo, public_id)
    if req.action_kind is not None and req.action_kind != source.action_kind:
        raise HTTPException(
            status_code=400,
            detail="Тип источника не меняется после создания: создайте новый источник",
        )
    if req.title is not None:
        source.title = req.title.strip()
    if req.interval_minutes is not None:
        source.interval_minutes = req.interval_minutes
    if req.answer_prompt is not None:
        source.answer_prompt = _check_prompt(req.answer_prompt, "Промпт оформления")
    if req.assembly_mode is not None:
        source.assembly_mode = req.assembly_mode
    if req.html_markup is not None:
        source.html_markup = req.html_markup
    if req.stop_words is not None:
        source.stop_words = _check_stop_words(req.stop_words)
        if source.action_kind == KIND_COMMENTER:
            await _words_into_filter(repo, source, req.stop_words)
    if req.is_active is not None:
        source.is_active = req.is_active
    await repo.db.commit()
    return await _full_card(repo, source)


async def _words_into_filter(repo: TenantRepo, source: Monitor, text: str) -> None:
    """Стоп-слова Комментатора, присланные общим полем источника (n8n,
    старый фронтенд), — в сохранённый фильтр: иначе слушатель их не увидит.
    Строка без конфига читает `monitors.stop_words` сама (перенос)."""
    settings = await _settings_of(repo, source.id)
    if settings is None or settings.filter_config is None:
        return
    current = post_filter.config_of(settings, source.stop_words).model_dump()
    words = ", ".join(post_filter.split_words(text))
    settings.filter_config = _filter_config({**current, "words": words}).model_dump()


async def _full_card(repo: TenantRepo, source: Monitor) -> dict[str, Any]:
    channels = await _channels_of(repo, source.id)
    counts = await _sent_counts(repo, [c.chat_id for c in channels if c.chat_id])
    return _source_card(source, channels, counts, await _settings_of(repo, source.id))


@router.patch("/api/sources/{public_id}/commenter")
async def update_commenter(
    public_id: str, req: CommenterFields, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    """Правка настроек Комментатора. Название и стоп-слова — общие поля
    источника и правятся `PATCH /api/sources/{id}`."""
    source = await _get_or_404(repo, public_id)  # чужой → 404, не 403
    if source.action_kind not in WRITER_KINDS:
        raise HTTPException(
            status_code=400,
            detail="Настройки ответов есть только у Комментатора и Собеседника",
        )
    settings = await _settings_of(repo, source.id)
    creating = settings is None
    if settings is None:
        # Источник создан API до 15.11 и строки не имеет: правка её заводит.
        settings = _new_settings(repo, source.action_kind)
        settings.monitor_id = source.id
    _apply_commenter(
        settings,
        req,
        await _cabinet_can(repo),
        creating=False,
        active=await _active_provider(repo),
        kind=source.action_kind,
    )
    if (
        source.action_kind == KIND_COMMENTER
        and req.filter_config is not None
        and settings.filter_config is not None
    ):
        source.stop_words = _mirrored_words(
            post_filter.FilterConfig.model_validate(settings.filter_config)
        )
    if creating:
        repo.db.add(settings)
    await repo.db.commit()
    return await _full_card(repo, source)


@router.get("/api/sources/{public_id}/comments")
async def commenter_journal(
    public_id: str,
    repo: TenantRepo = Depends(get_tenant_repo),
    status: str | None = None,
    edited: bool = False,
    limit: int = Query(default=JOURNAL_LIMIT, ge=1, le=JOURNAL_LIMIT),
) -> dict:
    """Журнал Комментатора в окне источника: новые сверху. `edited` —
    только «Правленые» (15.30)."""
    source = await _get_or_404(repo, public_id)  # чужой → 404, не 403
    stmt = _journal_query(repo, source.id, status, edited)
    rows = await repo.db.scalars(stmt.order_by(CommentLog.id.desc()).limit(limit))
    return {"entries": [_journal_entry(row) for row in rows]}


# Потолок выгрузки: журнал источника за срок хранения — тысячи строк, не
# миллионы; больше для разбора в Excel не нужно.
CSV_LIMIT = 10_000


@router.get("/api/sources/{public_id}/comments.csv")
async def commenter_journal_csv(
    public_id: str,
    repo: TenantRepo = Depends(get_tenant_repo),
    status: str | None = None,
    edited: bool = False,
) -> Response:
    """Журнал источника в CSV для разбора ошибок модели (15.30)."""
    source = await _get_or_404(repo, public_id)  # чужой → 404, не 403
    stmt = _journal_query(repo, source.id, status, edited)
    rows = list(
        await repo.db.scalars(stmt.order_by(CommentLog.id.desc()).limit(CSV_LIMIT))
    )
    versions = await drafts_of(repo.db, repo.user_id, [row.id for row in rows])
    return Response(
        content=journal_csv(
            rows, versions, chat=source.action_kind == KIND_INTERLOCUTOR
        ),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="comments-{public_id}.csv"'
        },
    )


def _journal_query(repo: TenantRepo, source_id: int, status: str | None, edited: bool):
    stmt = repo.query(CommentLog).where(CommentLog.monitor_id == source_id)
    if status:
        if status not in COMMENT_STATUSES:
            # 422, как у любого неверного параметра: пустой список вместо
            # отказа выглядел бы «таких записей нет»
            raise HTTPException(status_code=422, detail=f"Неизвестный статус: {status}")
        stmt = stmt.where(CommentLog.status == status)
    if edited:
        stmt = stmt.where(edited_clause())
    return stmt


def _journal_entry(row: CommentLog) -> dict[str, Any]:
    # Служебное (id сообщений бота, шаг диалога, автор реплики) наружу не идёт:
    # окну оно не нужно, а id чужого человека — тем более.
    return {
        "id": row.id,
        "kind": row.kind,
        "status": row.status,
        "mode": row.mode,
        "created_at": row.created_at,
        "post_date": row.post_date,
        "chat_title": row.chat_title,
        "post_url": row.post_url,
        "post_summary": row.post_summary,
        "precheck_verdict": row.precheck_verdict,
        "precheck_probability": row.precheck_probability,
        "skip_reason": row.skip_reason,
        "placeholder_text": row.placeholder_text,
        "comment_text": row.comment_text,
        "comment_url": row.comment_url,
        "sent_at": row.sent_at,
        "latency_ms": row.latency_ms,
        "error": row.error,
        # проверка фактов (15.21): вердикты и источники — отчётом, а не сырым
        # пакетом (фрагменты страниц окну не нужны)
        "factcheck": factcheck.report(row.factcheck_json),
        # разбор ошибок модели (15.28/15.30): черновик модели → итог
        "original_draft": row.original_draft,
        "sent_text": row.sent_text,
        "edits_count": row.edits_count or 0,
        "final_source": row.final_source,
        # Собеседник (15.38): автор (имя, не id), его сообщение и беседа.
        # Текст лежит только у дошедшего до автора (15.37) — у отсеянного None.
        "author": row.reply_to_sender_name if row.kind == "chat" else None,
        "message_text": row.reply_to_text if row.kind == "chat" else None,
        "chat_context": row.chat_context if row.kind == "chat" else None,
    }


@router.get("/api/commenter/defaults")
async def commenter_defaults(repo: TenantRepo = Depends(get_tenant_repo)) -> dict:
    """Умолчания и подсказки формы Комментатора — одна точка правды с
    конвейером, — и что из режимов доступно этому кабинету сейчас."""
    # Списков в корне нет (test_30, см. ниже): умолчание соцсетей — пусто, и
    # форма знает это сама; названия соцсетей — в `catalog`.
    fields = {k: v for k, v in COMMENTER_DEFAULTS.items() if k != "factcheck_social"}
    return {
        **fields,
        "writer_prompt": DEFAULT_WRITER_PROMPT,
        "replies_prompt": DEFAULT_REPLY_PROMPT,
        "factcheck_prompt": DEFAULT_FACTCHECK_PROMPT,
        # Объект, а не список: список в корне ответа свип изоляции
        # (test_30) принимает за списочный маршрут с чужими данными.
        "factcheck_max_claims_range": {
            "min": factcheck.MIN_CLAIMS,
            "max": factcheck.MAX_CLAIMS,
        },
        "hints": {
            "skip_categories": HINT_SKIP_CATEGORIES,
            "writer_prompt": HINT_WRITER_PROMPT,
            "replies_prompt": HINT_REPLIES_PROMPT,
            "factcheck_prompt": HINT_FACTCHECK_PROMPT,
            "factcheck_links": HINT_FACTCHECK_LINKS,
            "daily_limit": HINT_DAILY_LIMIT,
            "delay": HINT_DELAY,
            "writer_model": HINT_MODEL,
            "filter_words": HINT_FILTER_WORDS,
            "filter_words_model": HINT_FILTER_WORDS_MODEL,
            "filter_question": HINT_FILTER_QUESTION,
            "filter_types": HINT_FILTER_TYPES,
            "filter_noul": HINT_FILTER_NOUL,
            "filter_choice": HINT_FILTER_CHOICE,
            "filter_score": HINT_FILTER_SCORE,
            "filter_direction": HINT_FILTER_DIRECTION,
        },
        # Справочники формы (15.25) — в объекте, а не списками в корне (см.
        # выше про test_30): пресеты стиля заполняют оба промпта.
        "catalog": {
            "presets": [dict(preset) for preset in STYLE_PRESETS],
            # стили Собеседника (15.34) — свой список: отвечают человеку
            "interlocutor_presets": [dict(p) for p in INTERLOCUTOR_PRESETS],
            # кнопки соцсетей в поиске (15.26), в порядке кнопок
            "social_networks": [
                {"id": key, "name": network["name"]}
                for key, network in tavily.SOCIAL_NETWORKS.items()
            ],
            # Фильтр перед ответом (15.32): конфиг нового Комментатора и
            # шаблоны конструктора — Комментатор (перенос категорий) и
            # Собеседник («Да/Нет» про ИИ, порог 7,5, «Отбирает»).
            # «Без фильтра», но с категориями по умолчанию: переключение на
            # «Модель» сразу показывает готовые «Варианты», как прежде поле
            # категорий пропуска
            "filter_default": post_filter.legacy_config(
                False, DEFAULT_SKIP_CATEGORIES, ""
            ).model_dump(),
            "filter_templates": {
                "commenter": post_filter.commenter_template(),
                "interlocutor": dict(post_filter.INTERLOCUTOR_TEMPLATE),
            },
            "filter_limits": {
                "threshold_min": post_filter.THRESHOLD_MIN,
                "threshold_max": post_filter.THRESHOLD_MAX,
                "threshold_step": 0.5,
                "min_items": post_filter.MIN_ITEMS,
                "max_items": post_filter.MAX_ITEMS,
                "sample_text": FILTER_SAMPLE_TEXT,
            },
        },
        "availability": await _cabinet_can(repo),
        # форма сверяет с ним провайдера модели источника (15.14)
        "active_provider": await _active_provider(repo),
        # Собеседник (15.34): свои умолчания, промпты и подсказки — объектом
        "interlocutor": {
            **INTERLOCUTOR_DEFAULTS,
            "context_messages_range": {"min": 0, "max": MAX_CONTEXT_MESSAGES},
            "writer_prompt": DEFAULT_INTERLOCUTOR_PROMPT,
            "factcheck_prompt": DEFAULT_INTERLOCUTOR_FACTCHECK_PROMPT,
            "hints": {
                "context_messages": HINT_CONTEXT_MESSAGES,
                "cooldowns": HINT_COOLDOWNS,
                "filter_words": HINT_INTERLOCUTOR_WORDS,
                "filter_words_model": HINT_INTERLOCUTOR_WORDS_MODEL,
                "writer_prompt": HINT_INTERLOCUTOR_WRITER_PROMPT,
            },
        },
    }


# --------------------------------------------------------------------------
# Фильтр перед ответом: предпросмотр запроса и «Проверить на примере» (15.32)
# --------------------------------------------------------------------------

# Пример поста для вида «{ } JSON», пока поле примера пусто.
FILTER_SAMPLE_TEXT = (
    "Пример текста поста: «Запускаем курс по нейросетям — скидка 50% "
    "до пятницы, ссылка в профиле»."
)
# Пример сообщения участника группы — для Собеседника (15.35).
INTERLOCUTOR_SAMPLE_TEXT = (
    "Пример сообщения: «Подскажите, какую нейросеть взять, чтобы разбирать "
    "входящие письма?»"
)
# «Проверить на примере» тратит деньги кабинета (копейки за вызов) и время
# OpenRouter: 10 в минуту хватает подобрать порог, но не перебор в цикле.
FILTER_TEST_LIMIT = 10
FILTER_TEST_WINDOW = 60.0
MAX_FILTER_TEXT = decisions.MAX_POST_CHARS


class FilterProbe(BaseModel):
    filter_config: dict[str, Any]
    # пример текста: пост Комментатора или сообщение участника Собеседника
    text: str | None = Field(default=None, max_length=MAX_FILTER_TEXT)
    # Собеседник (15.35): контекст беседы — по строке на сообщение, можно пусто
    context: str | None = Field(default=None, max_length=MAX_FILTER_TEXT)
    kind: Literal["commenter", "interlocutor"] = "commenter"


def _probe_state(req: FilterProbe, text: str) -> str:
    """Что увидит модель: у Собеседника — сообщение с контекстом беседы в том
    же виде, что у слушателя."""
    if req.kind == KIND_INTERLOCUTOR:
        return interlocutor.sample_state(text, req.context)
    return text


def _model_config(raw: dict[str, Any]) -> post_filter.FilterConfig:
    """Конструктор проверяется как «Модель»: и предпросмотр, и пример — о нём,
    даже если режим в форме ещё не переключён."""
    return _filter_config({**raw, "mode": "model"})


async def get_decisions_ask() -> post_filter.Ask:
    """Вызов Decisions. Зависимостью — тест не ходит в сеть."""
    return decisions.ask


@router.post("/api/filter/preview")
async def filter_preview(req: FilterProbe) -> dict:
    """Итоговый JSON запроса к Decisions — без вызова и без ключа."""
    config = _model_config(req.filter_config)
    sample = (
        INTERLOCUTOR_SAMPLE_TEXT
        if req.kind == KIND_INTERLOCUTOR
        else FILTER_SAMPLE_TEXT
    )
    text = (req.text or "").strip() or sample
    return {"request": post_filter.build_request(config, _probe_state(req, text))}


@router.post("/api/filter/test")
async def filter_test(
    req: FilterProbe,
    repo: TenantRepo = Depends(get_tenant_repo),
    ask: post_filter.Ask = Depends(get_decisions_ask),
) -> dict:
    """«Проверить на примере»: d1.2-ultra ключом OpenRouter кабинета."""
    config = _model_config(req.filter_config)
    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="Вставьте текст примера")
    row = (await repo.db.scalars(repo.query(Integration))).first()
    secrets = integration_secrets(row) if row is not None else {}
    key = (secrets.get("openrouter_api_key") or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail=HINT_NO_OPENROUTER)
    if not allow(f"filter-test:{repo.user_id}", FILTER_TEST_LIMIT, FILTER_TEST_WINDOW):
        raise HTTPException(
            status_code=429,
            detail=f"Не чаще {FILTER_TEST_LIMIT} проверок в минуту — подождите немного",
        )
    result = await post_filter.decide(
        config,
        _probe_state(req, text),
        api_key=key,
        base_url=row.openrouter_base_url if row is not None else None,
        ask=ask,
    )
    return {"result": post_filter.describe_result(result)}


@router.delete("/api/sources/{public_id}")
async def delete_source(
    public_id: str, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    source = await _get_or_404(repo, public_id)
    title = source.title
    # Каналы уезжают каскадом; лента и история дедупликации остаются
    # (ON DELETE SET NULL, задача 11.1): каскад по ним означал бы повторную
    # заливку старых постов пересозданным источником.
    await repo.db.delete(source)
    await repo.db.commit()
    await add_log(
        repo.db,
        repo.user_id,
        "SOURCE_DELETED",
        f"Удалён источник «{title}»",
        "SUCCESS",
        chat_title=title,
    )
    return {"status": "deleted", "public_id": public_id}


def _new_channel(source: Monitor, req: ChannelCreate, position: int) -> MonitorChannel:
    prompt = _check_prompt(req.extract_prompt, "Промпт извлечения")
    # Сохраняем адрес в том виде, в котором его ввели. Нормализация нужна
    # для сравнения и разрешения канала в воркере.
    target = req.chat_target.strip()
    if not normalize_channel_target(target):
        raise HTTPException(status_code=400, detail="Укажите ссылку на канал")

    publish = _check_publish(
        source, req.publish_way, req.placeholder_text, ("ready", "")
    )
    # Каналы Комментатора и группы Собеседника включает только проверка 15.6.
    commenter = source.action_kind in WRITER_KINDS

    channel = MonitorChannel(
        monitor_id=source.id,
        user_id=source.user_id,
        chat_target=target,
        chat_title=target.lstrip("@"),
        chat_username=None,
        chat_id=None,
        limit_count=req.limit,
        offset_hours=req.offset_hours,
        extract_prompt=prompt,
        token_limit=req.token_limit,
        position=position,
        # Канал Комментатора включает только проверка (15.6): web в Telegram
        # не ходит и годность канала проверить не может, а неподходящий
        # включённый канал молчал бы без причины.
        is_active=not commenter,
    )
    if publish is not None:
        channel.publish_way, channel.placeholder_text = publish
    return channel


@router.post("/api/sources/{public_id}/channels", status_code=201)
async def add_channel(
    public_id: str,
    req: ChannelCreate,
    repo: TenantRepo = Depends(get_tenant_repo),
) -> dict:
    """Канал добавляется по ссылке; `chat_id` появится при первом опросе.

    Разрешать канал прямо здесь значило бы требовать живого подключения к
    Telegram на КАЖДОЕ добавление — и зависимость, которая его добывает,
    отвечает 400 раньше, чем эндпоинт успевает проверить владельца: на
    чужой источник приходило бы «аккаунт не подключён» вместо 404.

    Конвейер разрешает канал сам (`chat_id` → ссылка → обновить оба), а
    неудача становится видимым исходом с названной причиной, а не
    отказом на полпути добавления.
    """
    source = await _get_or_404(repo, public_id)
    existing = await _channels_of(repo, source.id)
    if len(existing) >= MAX_CHANNELS:
        raise HTTPException(
            status_code=400,
            detail=f"В источнике уже {MAX_CHANNELS} каналов — это потолок: "
            "каждый канал стоит отдельного запроса к модели",
        )
    channel = _new_channel(source, req, position=len(existing))
    # Сравнение по нормализованному адресу, а не по строке. Буквальное `==`
    # пропускало `@name` рядом с `t.me/name`: Telegram разрешает их в один
    # чат, и ограничение `(monitor_id, chat_id)` стреляло уже на ПРОГОНЕ,
    # унося с собой весь источник (найдено владельцем 2026-09-13).
    key = normalize_channel_target(channel.chat_target)
    if any(normalize_channel_target(c.chat_target) == key for c in existing):
        raise HTTPException(
            status_code=409,
            detail="Этот канал уже есть в источнике: он опрашивался бы дважды",
        )

    repo.db.add(channel)
    if source.action_kind in WRITER_KINDS:
        # Задача и канал — одной транзакцией: канал без поставленной
        # проверки остался бы выключенным без всякой причины.
        await _queue_check(repo, source)
    else:
        await repo.db.commit()
    await repo.db.refresh(channel)
    await add_log(
        repo.db,
        repo.user_id,
        "CHANNEL_ADDED",
        f"В источник «{source.title}» добавлен канал {channel.chat_title}",
        "SUCCESS",
        chat_title=channel.chat_title,
    )
    return _channel_card(channel)


@router.patch("/api/sources/{public_id}/channels/{channel_id}")
async def update_channel(
    public_id: str,
    channel_id: int,
    req: ChannelUpdate,
    repo: TenantRepo = Depends(get_tenant_repo),
) -> dict:
    source = await _get_or_404(repo, public_id)
    channel = (
        await repo.db.scalars(
            select(MonitorChannel).where(
                MonitorChannel.id == channel_id,
                MonitorChannel.monitor_id == source.id,
            )
        )
    ).first()
    if channel is None:
        raise HTTPException(status_code=404, detail="Канал не найден в источнике")
    if req.limit is not None:
        channel.limit_count = req.limit
    if req.offset_hours is not None:
        channel.offset_hours = req.offset_hours
    if req.extract_prompt is not None:
        channel.extract_prompt = _check_prompt(req.extract_prompt, "Промпт извлечения")
    if req.token_limit is not None:
        channel.token_limit = req.token_limit
    publish = _check_publish(
        source,
        req.publish_way,
        req.placeholder_text,
        (channel.publish_way, channel.placeholder_text),
    )
    if publish is not None:
        channel.publish_way, channel.placeholder_text = publish
    if req.is_active and source.action_kind in WRITER_KINDS:
        if channel.check_status != CHECK_OK:
            # Включить в обход проверки значит получить канал, который молчит
            # без причины: группы нет, подписки нет или писать нельзя.
            reason = channel.check_detail or "канал ещё не проверен"
            raise HTTPException(
                status_code=400,
                detail=f"Канал не прошёл проверку: {reason}. Исправьте и "
                "нажмите «Проверить»",
            )
    if req.is_active is not None:
        channel.is_active = req.is_active
        if req.is_active:
            # Возврат в строй сбрасывает счётчик отказов: иначе канал,
            # включённый после починки, отключится на первой же осечке.
            channel.fail_streak = 0
    if req.position is not None:
        channel.position = req.position
    await repo.db.commit()
    return _channel_card(channel)


@router.delete("/api/sources/{public_id}/channels/{channel_id}")
async def remove_channel(
    public_id: str, channel_id: int, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    source = await _get_or_404(repo, public_id)
    result = await repo.db.execute(
        delete(MonitorChannel).where(
            MonitorChannel.id == channel_id, MonitorChannel.monitor_id == source.id
        )
    )
    await repo.db.commit()
    if not deleted_count(result):
        raise HTTPException(status_code=404, detail="Канал не найден в источнике")
    return {"status": "removed", "channel_id": channel_id}


async def _live_job(
    repo: TenantRepo, public_id: str, kind: str = KIND_POLL
) -> Job | None:
    """Незавершённая задача этого вида по этому источнику.

    Вид — параметр, а не константа: прогон и проверка стоят в одной очереди,
    и общий поиск «живой задачи» принял бы идущую проверку за идущий прогон,
    то есть тихо проглотил бы нажатие «Запустить».
    """
    jobs = await repo.db.scalars(
        repo.query(Job)
        .where(Job.kind == kind, Job.status.not_in([STATUS_DONE, STATUS_FAILED]))
        .order_by(Job.id.desc())
    )
    for job in jobs:
        if f'"{public_id}"' in (job.payload_json or ""):
            return job
    return None


async def _last_run(repo: TenantRepo, public_id: str) -> dict | None:
    """Чем кончился последний ручной прогон источника (13.26).

    Исход пишет воркер в задачу; упавшая задача — исход `error`. Прогон по
    расписанию задачи не заводит, и его исход по-прежнему в журнале.
    """
    jobs = await repo.db.scalars(
        repo.query(Job)
        .where(
            Job.kind == KIND_POLL,
            Job.status.in_([STATUS_DONE, STATUS_FAILED]),
            Job.payload_json.contains(f'"{public_id}"', autoescape=True),
        )
        .order_by(Job.id.desc())
        .limit(1)
    )
    job = jobs.first()
    if job is None:
        return None
    try:
        payload = json.loads(job.payload_json or "{}")
    except ValueError:
        payload = {}
    outcome = "error" if job.status == STATUS_FAILED else payload.get("outcome")
    return {"job_id": job.id, "outcome": outcome, "finished_at": job.finished_at}


@router.post("/api/sources/{public_id}/run", status_code=202)
async def run_source(
    public_id: str, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    source = await _get_or_404(repo, public_id)
    if source.action_kind != KIND_DIGEST:
        raise HTTPException(
            status_code=400,
            detail=f"{KIND_NAMES.get(source.action_kind, source.action_kind)} работает "
            "от новых сообщений, ручного прогона у него нет",
        )
    live = await _live_job(repo, source.public_id)
    if live is not None:
        # Идемпотентность на сервере: кнопка про чужой сеанс не знает, а два
        # прогона — это двойной счёт за токены и две доставки одного и того же
        return {"status": "queued", "job_id": live.id, "public_id": public_id}

    from app.services.jobs import enqueue_job

    job = await enqueue_job(
        repo.db,
        user_id=repo.user_id,
        kind=KIND_POLL,
        payload={"monitor_public_id": source.public_id},
    )
    return {"status": "queued", "job_id": job.id, "public_id": public_id}


@router.post("/api/sources/{public_id}/check", status_code=202)
async def check_source(
    public_id: str, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    """Попросить воркера обойти каналы источника и сказать, читаются ли они.

    Задачей, а не в обработчике: живой Telethon-клиент есть только у воркера
    (второй процесс на том же auth-key даёт `AUTH_KEY_DUPLICATED` и выбивает
    владельца из его собственного аккаунта).
    """
    source = await _get_or_404(repo, public_id)  # чужой → 404, не 403
    live = await _live_job(repo, source.public_id, kind=KIND_CHECK)
    if live is not None:
        # Идемпотентность на сервере: кнопка про чужой сеанс не знает, а
        # каждая проверка — это обход всех каналов в Telegram.
        return {"status": "queued", "job_id": live.id, "public_id": public_id}
    job = await _queue_check(repo, source)
    return {"status": "queued", "job_id": job.id, "public_id": public_id}


async def _queue_check(repo: TenantRepo, source: Monitor) -> Job:
    """Поставить проверку источника; ждущая в очереди — переиспользуется.

    Ждущая (`pending`) обойдёт каналы, когда начнётся, — и новый канал
    тоже. Идущая (`running`) свой список уже сняла, и добавленного после
    канала не увидит: для него нужна своя задача.
    """
    live = await _live_job(repo, source.public_id, kind=KIND_CHECK)
    if live is not None and live.status != STATUS_RUNNING:
        await repo.db.commit()
        return live

    from app.services.jobs import enqueue_job

    return await enqueue_job(
        repo.db,
        user_id=repo.user_id,
        kind=KIND_CHECK,
        payload={"monitor_public_id": source.public_id},
    )


@router.post("/api/sources/{public_id}/reset-dedup")
async def reset_dedup(
    public_id: str,
    repo: TenantRepo = Depends(get_tenant_repo),
    channel_id: int | None = None,
) -> dict:
    """Забыть, какие посты уже прочитаны, и разобрать их заново.

    Единственный законный способ применить улучшенный промпт к тому, что
    уже прочитано: в обычном ходе дел пост разбирается один раз за жизнь
    источника.

    Удаление идёт в разрезе ИСТОЧНИКА: соседний источник, следящий за тем
    же каналом, свою историю сохраняет — иначе ему прилетели бы сотни
    старых постов повторно.
    """
    source = await _get_or_404(repo, public_id)
    channels = await _channels_of(repo, source.id)
    if channel_id is not None:
        channels = [c for c in channels if c.id == channel_id]
        if not channels:
            raise HTTPException(status_code=404, detail="Канал не найден в источнике")

    condition = SentMessage.monitor_id == source.id
    if channel_id is not None:
        condition = condition & (SentMessage.chat_id == channels[0].chat_id)
    result = await repo.db.execute(delete(SentMessage).where(condition))
    await repo.db.commit()
    removed = deleted_count(result)
    await add_log(
        repo.db,
        repo.user_id,
        "DEDUP_RESET",
        f"Сброшена история прочитанных постов источника «{source.title}» "
        f"({removed} записей)",
        "SUCCESS",
        chat_title=source.title,
    )
    return {"status": "reset", "removed": removed}


@router.get("/api/sources/{public_id}/status")
async def source_status(
    public_id: str, repo: TenantRepo = Depends(get_tenant_repo)
) -> dict:
    source = await _get_or_404(repo, public_id)
    channels = await _channels_of(repo, source.id)
    live = await _live_job(repo, source.public_id)
    checking = await _live_job(repo, source.public_id, kind=KIND_CHECK)
    return {
        "public_id": source.public_id,
        "title": source.title,
        "running": live is not None or bool(source.running),
        # Проверка — отдельное состояние, а не разновидность прогона: их
        # смешение погасило бы кнопку «Запустить» на время обхода.
        "checking": checking is not None,
        "job_id": live.id if live is not None else None,
        "last_run_at": source.last_run_at,
        "last_run": await _last_run(repo, source.public_id),
        "channels": [
            {
                "channel_id": c.id,
                "chat_target": c.chat_target,
                "chat_title": c.chat_title,
                "is_active": c.is_active,
                "last_checked": c.last_checked,
                "fail_streak": c.fail_streak,
            }
            for c in channels
        ],
    }
