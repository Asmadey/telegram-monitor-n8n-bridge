"""Модели SQLAlchemy — многотенантная схема (задача 1.3 PLAN.md).

Тринадцать таблиц. Ключевое отличие от старой схемы: user_id NOT NULL + индекс
у каждой таблицы с данными тенанта — без индекса фильтр по пользователю
вырождается в full scan, без NOT NULL строка «без владельца» видна всем.

Секреты (MTProto-сессия, токены интеграций) хранятся только в
*_encrypted колонках; шифрование — задача 3.4.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
)
from sqlalchemy import text as sa_text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _now() -> datetime:
    return datetime.now(timezone.utc)


# BIGINT PK обязан автоинкрементиться на обеих СУБД. На SQLite автоинкремент
# даёт только INTEGER PRIMARY KEY (rowid-alias), на Postgres — Identity.
# Без этого вставка юзера падает «NOT NULL constraint failed: users.id»
# (поймано красным тестом test_21_sessions.py).
BigIntPK = BigInteger().with_variant(Integer, "sqlite")

# --- Перечни значений строковых колонок (Фаза 15) -------------------------
# Константами, а не строками по месту: опечатка в «approve» жила бы до первого
# прогона, а здесь её ловит любой импорт.
# Тип действия источника (15.1) — он же сценарий записи журнала (`logs`).
# `interlocutor` — «Собеседник» (15.34): отвечает участникам групп.
ACTION_KINDS = ("digest", "commenter", "interlocutor")
# Активный LLM-провайдер кабинета (15.2): через него пишется весь текст —
# и «Сводка», и комментарии. Классификация (15.3) всегда идёт через
# OpenRouter: structured output облако Ollama не умеет.
LLM_PROVIDERS = ("openrouter", "ollama")
# Режим Комментатора: `approve` — комментарий ждёт одобрения человека,
# `auto` — уходит сам.
COMMENTER_MODES = ("approve", "auto")
# Способ публикации у канала: `ready` — сразу готовый текст; `placeholder` —
# сначала заготовка (чтобы успеть первым), затем замена на готовый текст.
PUBLISH_WAYS = ("ready", "placeholder")
# Запись журнала: комментарий под постом, ответ на ответ под ним или ответ
# «Собеседника» на сообщение участника группы (`chat`, 15.34).
COMMENT_KINDS = ("comment", "reply", "chat")
COMMENT_STATUSES = (
    "skipped",
    "awaiting",
    "sent",
    "replaced",
    "not_replaced",
    "rejected",
    "error",
    # не подтверждён за 24 часа (15.29): кнопки бота сняты, ничего не ушло
    "expired",
)
# Статусы журнала, при которых наше сообщение ЛЕЖИТ в группе: отправлено,
# заменено и «не заменено» (заготовка осталась висеть). Константа модели, а не
# слоя исходящих действий: лимиты «Собеседника» (15.34) читает и web, которому
# пул Telethon из `outbound` не положен (test_40).
OUT_STATUSES = ("sent", "replaced", "not_replaced")
# Версия черновика (15.28): `model` — первый текст модели, `rewrite` — модель
# переписала по указанию владельца, `owner` — текст владельца через «=».
DRAFT_SOURCES = ("model", "rewrite", "owner")
# Чей текст ушёл в Telegram: `model` — черновик модели без правок, `edited` —
# после «Изменить» через модель, `owner` — последний текст владельца.
FINAL_SOURCES = ("model", "edited", "owner")
# Категории постов, под которыми не пишем, — по строке на категорию.
DEFAULT_SKIP_CATEGORIES = (
    "Реклама\nРозыгрыш\nПродажа курса или услуги\nРепост чужого канала"
)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    # по образцу Ruby/db/schema.rb:168

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    # email хранится в нижнем регистре; uniqueness проверяется приложением
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True)
    # nullable: вход только через Google OAuth
    password_hash: Mapped[str | None] = mapped_column(String(255))
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now
    )


class Session(Base):
    __tablename__ = "sessions"
    # по образцу Ruby/app/models/session.rb

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    ip_address: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    # lazy="joined": require_user трогает session.user после commit — ленивая
    # загрузка в async-контексте упадёт MissingGreenlet, поэтому сразу eager
    user: Mapped["User"] = relationship(lazy="joined")


class TelegramAccount(Base):
    __tablename__ = "telegram_accounts"
    # заменяет файл .session: сессия MTProto живёт в БД, шифрованная

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    # у пользователя один Telegram-аккаунт (сейчас; many — Phase 5+)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, unique=True, index=True
    )
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    # строка сессии Telethon — только зашифрованная (задача 3.4)
    session_string_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    tg_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    tg_username: Mapped[str | None] = mapped_column(String(64))
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )


class TelegramCredential(Base):
    """Ключи приложения MTProto, принадлежащие ПОЛЬЗОВАТЕЛЮ, а не сервису.

    Решение владельца 2026-09-07 по открытому вопросу №1 плана: каждый
    регистрирует своё приложение на my.telegram.org и вносит ключи в свой
    кабинет. Общий `api_id` на всех означал бы, что ограничение Telegram
    на одно приложение выключает вход сразу у всех.

    Отдельная таблица, а не колонки в `telegram_accounts`: ключи вносятся
    ДО подключения аккаунта и переживают отключение — при повторном входе
    вводить их заново не нужно.
    """

    __tablename__ = "telegram_credentials"

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, unique=True, index=True
    )
    api_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # api_hash — секрет уровня ключа OpenRouter: только зашифрованным (3.4)
    api_hash_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now
    )


class TgAuthAttempt(Base):
    __tablename__ = "tg_auth_attempts"
    # заменяет глобальный auth_state-словарь в server.py

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    phone_code_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    # Сессия, ЗАПРОСИВШАЯ код. Telegram привязывает попытку входа к auth-key
    # той сессии, что вызвала send_code_request: подтверждать код обязана
    # она же, иначе ответ — PHONE_CODE_EXPIRED (найдено 2026-09-07 на живом
    # Telegram). Строка — секрет: по ней можно завершить чужой вход,
    # поэтому хранится зашифрованной, как и сессия аккаунта (3.4).
    session_string_encrypted: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class Monitor(Base):
    __tablename__ = "monitors"

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    # публичный идентификатор для URL/интерфейса: BIGINT-PK наружу не светим
    public_id: Mapped[str] = mapped_column(
        String(36), nullable=False, default=lambda: str(uuid.uuid4())
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    interval_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )

    # --- Фаза 11: монитор становится ИСТОЧНИКОМ ---------------------------
    # Каналы уезжают в monitor_channels, здесь остаётся задача поиска.
    # Колонки выше (chat_target, prompt, limit_count, last_checked…) живут
    # до ревизии 0013: выкладка идёт в два шага, потому что миграции
    # поднимаются ДО старта нового кода — ревизия, которая создаёт и
    # удаляет разом, даёт минуту 500-х у ещё живого старого процесса.
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # промпт ОФОРМЛЕНИЯ (сведение по каналам). Пусто — значит при одном
    # канале сводить нечего и второй запрос к модели не нужен.
    answer_prompt: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # по строке на слово; отсев ДО обращения к модели, чтобы не жечь токены
    stop_words: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # 'prompt' — итог сочиняет модель по промпту оформления (как было);
    # 'template' — итог собирает КОД из находок каналов (13.9). Умолчание
    # прежнее: у существующих источников промпт написан, и менять им
    # поведение на выкладке было бы сюрпризом.
    assembly_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="prompt", server_default="prompt"
    )
    # Тип действия источника (15.1): `digest` — сводка (Фаза 11), `commenter` —
    # комментарий под постом канала (Фаза 15). Колонка, а не вывод из набора
    # полей: без явной метки воркер разобрал бы Комментатор как сводку. После
    # создания не меняется — у типов разные настройки и разный журнал.
    action_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default="digest", server_default="digest"
    )
    # Флажок «Применить HTML-разметку» (13.27): сервис дописывает к промпту
    # итогового шага правила оформления для Telegram. Умолчание — выключен:
    # включённый без спроса поменял бы вывод источникам, чей промпт уже
    # требует свой формат.
    html_markup: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    # Исход последнего прогона — и по расписанию, и ручного (13.32): `no_new`,
    # `filtered_out`, `dispatched`, `failed`… Без него исход по расписанию
    # оставался только в журнале, и замолчавший источник выглядел работающим.
    last_outcome: Mapped[str | None] = mapped_column(String(32))
    # собственные часы источника: `last_checked` уехал в канал, и без этого
    # поля расписание либо не сработает никогда, либо будет срабатывать
    # каждый тик (дефект, найденный аудитом плана, а не прогоном)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # прогон идёт: второй не начинается ни по расписанию, ни по кнопке
    running: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # public_id уникален В ПРЕДЕЛАХ пользователя, а не глобально: старые id
    # из SQLite — это имена каналов (`theyseeku`), и при глобальной
    # уникальности канал второго пользователя молча не переносился
    # (ON CONFLICT DO NOTHING). Тихая потеря данных хуже падения.
    __table_args__ = (UniqueConstraint("user_id", "public_id"),)


class MonitorChannel(Base):
    """Канал внутри источника: «где искать» + «что извлекать» именно отсюда.

    Промпт извлечения — свой у каждого канала (решение владельца): пять
    каналов с вакансиями и канал с тендерами описываются по-разному, и
    общий промпт для них был бы компромиссом в обе стороны.

    Лимит сообщений тоже свой: шумный канал публикует полсотни постов в
    день, тихий — пять, и разбирать их одинаково значит жечь токены.
    """

    __tablename__ = "monitor_channels"

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    monitor_id: Mapped[int] = mapped_column(
        BigInteger,
        # канал без источника не значит ничего и уезжает вместе с ним
        ForeignKey("monitors.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    chat_target: Mapped[str] = mapped_column(String(255), nullable=False)
    chat_title: Mapped[str | None] = mapped_column(String(512))
    chat_username: Mapped[str | None] = mapped_column(String(255))
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    limit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=20)
    # Потолок расхода токенов на ЭТОТ канал за период (13.5). Ноль — без
    # потолка. NOT NULL DEFAULT 0, а не NULL: «не задано» и «ноль токенов»
    # в запросах выглядели бы одинаково, а значат противоположное.
    token_limit: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    offset_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=24)
    extract_prompt: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # порядок каналов задаёт порядок в сводке, а значит и в сообщении
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_checked: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sent_message_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0
    )
    # сколько прогонов подряд канал не разбирается: мёртвый канал не должен
    # вечно тратить время прогона
    fail_streak: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Исход последней проверки (13.6): ok / no_posts / duplicate / not_found /
    # no_access / error. NULL — «не проверяли», и это ТРЕТЬЕ состояние, а не
    # синоним здоровья: пустое поле, читаемое как зелёный вердикт, — тот же
    # класс, что «совпадений нет» против «не смогли посмотреть» (фаза 9).
    check_status: Mapped[str | None] = mapped_column(String(32))
    # Причина словами: что нашлось по адресу и почему прогон отсюда не
    # прочитает. Смысл проверки в том, чтобы не отсылать человека в журнал.
    check_detail: Mapped[str | None] = mapped_column(String(512))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Способ публикации Комментатора (15.5), значения — PUBLISH_WAYS. Серверные
    # умолчания обязательны: миграция идёт до старта нового кода, и старый
    # процесс, создающий канал без этих колонок, иначе упал бы на NOT NULL.
    publish_way: Mapped[str] = mapped_column(
        String(16), nullable=False, default="ready", server_default="ready"
    )
    # текст заготовки для способа `placeholder`; у `ready` — пустая строка
    placeholder_text: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )

    # Дважды один канал в одном источнике — двойной опрос и двойной счёт.
    # Ключей два: chat_id известен не всегда (канал мог ни разу не
    # разрешиться), а chat_target известен с момента добавления.
    __table_args__ = (
        UniqueConstraint("monitor_id", "chat_target"),
        UniqueConstraint("monitor_id", "chat_id"),
    )


class SentMessage(Base):
    __tablename__ = "sent_messages"
    # строгая дедупликация — теперь в разрезе тенанта

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    # Дедупликация становится тенантной ПО ИСТОЧНИКУ (Фаза 11): один канал
    # может входить в несколько источников, и каждый разбирает его посты по
    # своим критериям. При удалении источника ссылка обнуляется, а строка
    # остаётся: каскад означал бы, что пересозданный источник зальёт в n8n
    # все старые посты заново — тот самый риск на 192 дубля.
    monitor_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("monitors.id", ondelete="SET NULL"), index=True
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sender: Mapped[str | None] = mapped_column(String(512))
    text: Mapped[str | None] = mapped_column(Text)
    views: Mapped[int | None] = mapped_column(Integer)
    post_url: Mapped[str | None] = mapped_column(String(512))
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    reactions_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    forwards: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    has_media: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reactions_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    processed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    # Ключ дедупликации — по ИСТОЧНИКУ (11.2): один канал может входить в
    # несколько источников, и каждый разбирает его посты по своим
    # критериям. Индекс частичный — строки без источника (история
    # удалённого) в ключ не входят и никому не мешают.
    # `text` здесь — имя колонки этой же таблицы, и внутри тела класса оно
    # затеняет sqlalchemy.text: отсюда алиас sa_text.
    __table_args__ = (
        Index(
            "uq_sent_messages_source_dedup",
            "monitor_id",
            "chat_id",
            "message_id",
            unique=True,
            postgresql_where=sa_text("monitor_id IS NOT NULL"),
            sqlite_where=sa_text("monitor_id IS NOT NULL"),
        ),
    )


class FeedItem(Base):
    __tablename__ = "feed_items"
    # бывшая analysis_feed; photo_base64 вынесена в chat_avatars (задача 5.4)

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    job_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    # лента — история и переживает источник, поэтому SET NULL, а не каскад
    monitor_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("monitors.id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    chat_title: Mapped[str | None] = mapped_column(String(512))
    chat_username: Mapped[str | None] = mapped_column(String(255))
    messages_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ai_analysis: Mapped[str | None] = mapped_column(Text)
    # Находки СТРУКТУРОЙ, а не отрисовкой (13.9): кабинет рисует карточки из
    # данных, n8n получает массив, переотрисовка не требует модели.
    findings_json: Mapped[str | None] = mapped_column(Text)
    raw_messages_json: Mapped[str | None] = mapped_column(Text)
    model_name: Mapped[str | None] = mapped_column(String(128))
    delivery_status: Mapped[str | None] = mapped_column(String(32))
    analysis_progress_json: Mapped[str | None] = mapped_column(Text)
    bot_status: Mapped[str | None] = mapped_column(String(32))
    webhook_status: Mapped[str | None] = mapped_column(String(32))


class LogEntry(Base):
    __tablename__ = "logs"

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    chat_title: Mapped[str | None] = mapped_column(String(512))
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    messages_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    details: Mapped[str | None] = mapped_column(Text)
    # Сценарий записи (15.5), значения — ACTION_KINDS: фильтр «Сценарий» на
    # вкладке «Логи». Всё, что писалось до Комментатора, — сводка.
    scenario: Mapped[str] = mapped_column(
        String(16), nullable=False, default="digest", server_default="digest"
    )


class Integration(Base):
    __tablename__ = "integrations"
    # бывшая integrations_config, но БЕЗ CHECK (id = 1): по строке на пользователя.
    # Ключи — только в *_encrypted колонках (шифрование — задача 3.4).

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, unique=True, index=True
    )
    telegram_bot_token_encrypted: Mapped[str] = mapped_column(
        Text, nullable=False, default=""
    )
    telegram_sender_id: Mapped[str] = mapped_column(
        String(64), nullable=False, default=""
    )
    telegram_forward_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    openrouter_api_key_encrypted: Mapped[str] = mapped_column(
        Text, nullable=False, default=""
    )
    openrouter_base_url: Mapped[str] = mapped_column(
        String(255), nullable=False, default="https://openrouter.ai/api/v1"
    )
    openrouter_model: Mapped[str] = mapped_column(
        String(128), nullable=False, default="deepseek/deepseek-v4-flash"
    )
    # Имя историческое: с 15.2 это «обработка ИИ включена» для ЛЮБОГО
    # провайдера, а не только OpenRouter. Не переименовывается: переименование
    # колонки — две ревизии в двух релизах (expand/contract), а смысл
    # описывается и здесь.
    openrouter_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    # Активный провайдер (LLM_PROVIDERS) — на весь кабинет (15.2).
    llm_provider: Mapped[str] = mapped_column(
        String(16), nullable=False, default="openrouter", server_default="openrouter"
    )
    # Ollama Cloud: ключ только зашифрованным, NULL — ключа нет.
    ollama_api_key_encrypted: Mapped[str | None] = mapped_column(Text)
    ollama_model: Mapped[str | None] = mapped_column(String(255))
    # Tavily — поиск для проверки фактов Комментатора (15.17): ключ только
    # зашифрованным, NULL — ключа нет.
    tavily_api_key_encrypted: Mapped[str | None] = mapped_column(Text)
    webhook_url_encrypted: Mapped[str] = mapped_column(Text, nullable=False, default="")
    auto_webhook_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True
    )
    # Входящий webhook бота (15.9). Путь — случайный токен в URL, по нему
    # web узнаёт тенанта (уникальный индекс); секрет заголовка
    # `X-Telegram-Bot-Api-Secret-Token` — только зашифрованным. NULL у обоих
    # — webhook не поставлен.
    bot_webhook_path: Mapped[str | None] = mapped_column(String(64))
    bot_webhook_secret_encrypted: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now
    )

    # Автоочистка — на тенанта: срок хранения данных выбирает их владелец,
    # общей настройки на весь сервис здесь быть не может (в монолите она
    # лежала в общей таблице settings)
    cleanup_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    cleanup_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    cleanup_last_run: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        Index("uq_integrations_bot_webhook_path", "bot_webhook_path", unique=True),
    )


class Job(Base):
    __tablename__ = "jobs"
    # ручной запуск задач из UI

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # потолок повторов: без него один навсегда сломанный канал держал бы
    # источник вечно — это и есть «воркер ждёт бесконечно»
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error: Mapped[str | None] = mapped_column(Text)


class LLMUsage(Base):
    __tablename__ = "llm_usage"
    # месячный счётчик токенов LLM на тенанта (задача 4.5): без него канал
    # с длинными постами и интервалом 15 минут — неограниченный счёт

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    period: Mapped[str] = mapped_column(String(7), nullable=False)  # YYYY-MM
    tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now
    )

    __table_args__ = (UniqueConstraint("user_id", "period"),)


class LLMUsageSlice(Base):
    """Тот же расход, но в разрезе источника и канала (задача 12.7).

    Отдельная таблица, а не колонки в `llm_usage`, — и это не вкусовое
    решение: месячный гейт читает ОДНУ строку на (тенант, период) через
    `scalar_one_or_none`, и строки по каналам в той же таблице уронили бы
    его на второй. Счётчик, на котором держится защита от неограниченного
    счёта, ломать ради отчёта нельзя.

    Источник назван публичным идентификатором, а не внешним ключом на
    `monitors`. Внешний ключ дал бы либо каскад (история трат исчезает
    вместе с источником), либо отказ удаления; вдобавок внутренние
    BIGINT наружу не отдаются (контракт 9.10), а эти строки и заводятся
    ради показа. Пустая строка — расход вне источника (переразбор из
    ленты), `chat_id = 0` — сведение по каналам: канала у него нет.
    """

    __tablename__ = "llm_usage_slices"

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    period: Mapped[str] = mapped_column(String(7), nullable=False)  # YYYY-MM
    source_public_id: Mapped[str] = mapped_column(
        String(36), nullable=False, default=""
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    # имя канала лежит здесь копией намеренно: канал удалят, а строка расхода
    # останется, и «-1001234567890» вместо названия делает отчёт нечитаемым
    chat_title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    tokens: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now
    )

    __table_args__ = (
        UniqueConstraint("user_id", "period", "source_public_id", "chat_id"),
    )


class ChatAvatar(Base):
    """Аватарка канала (задача 5.4 PLAN.md): раньше photo_base64 лежала
    в КАЖДОЙ строке ленты и уезжала клиенту списком — мегабайты на запрос.

    user_id здесь НЕТ и это не дыра: фото публичного канала одно на всех,
    дублировать его по тенантам — раздувание базы. Изоляция держится на
    чтении — эндпоинт отдаёт bytes только юзеру, который мониторит канал
    (иначе 404: существование канала произвольным клиентам не раскрываем)."""

    __tablename__ = "chat_avatars"

    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    image_bytes: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )


class UserIdentity(Base):
    """Внешние идентичности (Фаза 6 PLAN.md): связывание Google-аккаунта
    с пользователем. Имя — НЕ Identity: в модуле оно занято
    sqlalchemy.Identity (PK-конструктор), тень ломала бы mapped_column
    у моделей, объявленных ниже."""

    __tablename__ = "identities"

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    # uid у провайдера (Firebase sub): уникален в паре с provider — один
    # Google-аккаунт не может быть связан с двумя юзерами
    provider_uid: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )

    __table_args__ = (UniqueConstraint("provider", "provider_uid"),)


class WorkerHeartbeat(Base):
    """Отметка живости фонового процесса.

    Таблица не тенантная: воркер обслуживает всех, и его состояние —
    свойство сервиса, а не пользователя. Отметка ставится В ТИКЕ, а не при
    старте: процесс, зависший внутри тика, обязан выглядеть мёртвым, иначе
    проверка отвечает «жив» ровно тогда, когда помощь нужнее всего.
    """

    __tablename__ = "worker_heartbeats"

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    beat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    leader: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Отпечаток ключа шифрования (не сам ключ): по нему видно, одним ли
    # ключом работают web и воркер — иначе это выясняется перепиской.
    key_fingerprint: Mapped[str | None] = mapped_column(String(16))


class LegacyImportRow(Base):
    """Квитанция переноса в разрезе тенанта: повторный запуск не удваивает
    строки. Исходные настройки остаются зашифрованными."""

    __tablename__ = "legacy_import_rows"
    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    source_table: Mapped[str] = mapped_column(String(64), nullable=False)
    source_id: Mapped[str] = mapped_column(String(255), nullable=False)
    payload_encrypted: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("user_id", "source_table", "source_id"),)


class CommenterSettings(Base):
    """Настройки Комментатора — 1:1 с источником типа `commenter` (15.5).

    Отдельная таблица, а не колонки в `monitors`: у «Сводки» этих полей нет,
    и полтора десятка пустых колонок у каждой сводки — та же путаница
    конвейеров, от которой уберегает `action_kind`.

    Отдельной колонки стоп-слов нет: до 15.31 они брались из
    `monitors.stop_words`, с 15.31 живут в `filter_config.words` (и
    зеркалятся в `monitors.stop_words` при сохранении) — список один.
    """

    __tablename__ = "commenter_settings"

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    # настройки без источника не значат ничего и уезжают вместе с ним
    monitor_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("monitors.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="approve", server_default="approve"
    )
    precheck_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    skip_categories: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=DEFAULT_SKIP_CATEGORIES,
        server_default=DEFAULT_SKIP_CATEGORIES,
    )
    # «Фильтр перед ответом» (15.31): конфиг `post_filter.FilterConfig`.
    # NULL — строка старого кода (окно выкладки): действует перенос из
    # precheck_enabled/skip_categories и `monitors.stop_words`. Старые поля
    # остаются до отдельного релиза (expand/contract).
    filter_config: Mapped[dict | None] = mapped_column(JSON)
    # NULL — модель кабинета активного провайдера
    writer_model: Mapped[str | None] = mapped_column(String(255))
    # Провайдер (LLM_PROVIDERS), для которого выбрана writer_model (15.14). Не
    # совпал с активным — работает модель кабинета: ID одного провайдера
    # другому непонятен (404). NULL у строк до 15.14 — провайдер по форме ID.
    writer_provider: Mapped[str | None] = mapped_column(String(16))
    writer_prompt: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    daily_limit: Mapped[int] = mapped_column(
        Integer, nullable=False, default=20, server_default="20"
    )
    delay_min_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=2, server_default="2"
    )
    delay_max_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=8, server_default="8"
    )
    replies_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    replies_prompt: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    # Проверка фактов (15.20): Tavily ищет по утверждениям поста, автор пишет
    # с вердиктами. Ссылки «(источник)» в комментарии — отдельный тумблер:
    # без него в тексте нет ни адресов, ни меток. Пустой промпт — умолчание
    # платформы (`commenter_prompts.DEFAULT_FACTCHECK_PROMPT`).
    factcheck_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    factcheck_links: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    factcheck_max_claims: Mapped[int] = mapped_column(
        Integer, nullable=False, default=3, server_default="3"
    )
    factcheck_prompt: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    # Соцсети, в которых поиску проверки МОЖНО искать (15.26): ключи
    # `tavily.SOCIAL_NETWORKS`. Пусто — ни одной, их домены исключены.
    factcheck_social: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default=sa_text("'[]'")
    )
    # «Собеседник» (15.34): сколько предыдущих сообщений чата видят фильтр и
    # автор; в одном чате — не чаще 1 ответа в N минут; одному человеку — не
    # чаще 1 ответа в N часов. У Комментатора не действуют. Серверные
    # умолчания обязательны: старый код вставляет строки без этих колонок.
    context_messages: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default="5"
    )
    chat_cooldown_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=10, server_default="10"
    )
    person_cooldown_hours: Mapped[int] = mapped_column(
        Integer, nullable=False, default=24, server_default="24"
    )
    # пауза (лимит Telegram, бан в группе): до какого момента не писать и почему
    paused_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pause_reason: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now, onupdate=_now
    )

    # Ограничения держит база: настройки пишут и кабинет, и n8n, и проверка
    # в одном обработчике не защищает от второго.
    __table_args__ = (
        CheckConstraint(
            "mode IN ('approve', 'auto')", name="ck_commenter_settings_mode"
        ),
        CheckConstraint("daily_limit >= 1", name="ck_commenter_settings_daily_limit"),
        CheckConstraint(
            "delay_min_seconds >= 0 AND delay_min_seconds <= delay_max_seconds",
            name="ck_commenter_settings_delay",
        ),
        CheckConstraint(
            "factcheck_max_claims >= 1 AND factcheck_max_claims <= 5",
            name="ck_commenter_settings_factcheck_max_claims",
        ),
        CheckConstraint(
            "context_messages >= 0 AND context_messages <= 20",
            name="ck_commenter_settings_context_messages",
        ),
        CheckConstraint(
            "chat_cooldown_minutes >= 0 AND person_cooldown_hours >= 0",
            name="ck_commenter_settings_cooldowns",
        ),
    )


class CommentLog(Base):
    """Журнал Комментатора (15.5): что написано, под каким постом, чем кончилось.

    Журнал — история и переживает и источник, и канал: ссылки обнуляются,
    строка остаётся (как у `sent_messages` и ленты). Ответ (`reply`)
    ссылается на родительскую запись того же журнала.
    """

    __tablename__ = "comment_log"

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    monitor_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("monitors.id", ondelete="SET NULL"), index=True
    )
    channel_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("monitor_channels.id", ondelete="SET NULL")
    )
    parent_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("comment_log.id", ondelete="SET NULL")
    )
    # значения — COMMENT_KINDS
    kind: Mapped[str] = mapped_column(
        String(16), nullable=False, default="comment", server_default="comment"
    )
    # NOT NULL: оба входят в ключ «один комментарий на пост», а NULL в
    # уникальном индексе ничему не равен — ключ перестал бы держать
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    chat_title: Mapped[str | None] = mapped_column(String(512))
    channel_url: Mapped[str | None] = mapped_column(Text)
    post_id: Mapped[int] = mapped_column(Integer, nullable=False)
    post_url: Mapped[str | None] = mapped_column(Text)
    post_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    post_summary: Mapped[str | None] = mapped_column(Text)
    precheck_verdict: Mapped[str | None] = mapped_column(String(64))
    precheck_probability: Mapped[float | None] = mapped_column(Float)
    skip_reason: Mapped[str | None] = mapped_column(Text)
    placeholder_text: Mapped[str | None] = mapped_column(Text)
    comment_text: Mapped[str | None] = mapped_column(Text)
    # режим, в котором прошло решение (COMMENTER_MODES): настройку меняют, а
    # запись обязана помнить, писал ли сервис сам
    mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="approve", server_default="approve"
    )
    # значения — COMMENT_STATUSES
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    comment_message_id: Mapped[int | None] = mapped_column(Integer)
    # Комментарий лежит в группе обсуждения, а не в канале (15.4): без её id
    # `comment_message_id` ничего не адресует, и заготовку не поправить.
    discussion_chat_id: Mapped[int | None] = mapped_column(BigInteger)
    comment_url: Mapped[str | None] = mapped_column(Text)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # от поста до комментария: «успели первыми» — это число, а не ощущение
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    provider: Mapped[str | None] = mapped_column(String(16))
    model: Mapped[str | None] = mapped_column(String(255))
    tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    error: Mapped[str | None] = mapped_column(Text)
    # Бот подтверждения (15.9): id последнего сообщения с кнопками (его
    # кнопки снимаются, когда приходит новый вариант или итог) и шаг
    # диалога — `awaiting_input`, пока бот ждёт текст после «Изменить».
    bot_message_id: Mapped[int | None] = mapped_column(BigInteger)
    bot_state: Mapped[str | None] = mapped_column(String(16))
    # Ответ на ответ (15.10): сообщение человека в группе обсуждения, на
    # которое отвечаем, его автор (потолок «одному человеку — один ответ в
    # ветке») и сама реплика (её цитирует бот подтверждения).
    reply_to_message_id: Mapped[int | None] = mapped_column(BigInteger)
    reply_to_sender_id: Mapped[int | None] = mapped_column(BigInteger)
    reply_to_text: Mapped[str | None] = mapped_column(Text)
    # «Собеседник» (15.34): имя автора сообщения в группе (его id — в
    # `reply_to_sender_id`) и контекст беседы, который видели фильтр и автор.
    # Текст и контекст хранятся, только если сообщение прошло фильтр: у
    # отсеянного — автор, время и причина (решение владельца).
    reply_to_sender_name: Mapped[str | None] = mapped_column(String(255))
    chat_context: Mapped[str | None] = mapped_column(Text)
    # Проверка фактов (15.20): утверждения, источники пакета `[1]..[K]`,
    # вердикты автора, причина сбоя, кредиты Tavily — `factcheck.Evidence`.
    # Ответы на ответы берут пакет отсюда, у корня ветки (без нового поиска),
    # а код подставляет в «(источник)» только адреса из него.
    factcheck_json: Mapped[dict | None] = mapped_column(JSON)
    # Разбор ошибок модели (15.28). `comment_text` — текущий черновик (его
    # правят «Изменить» и «=»); здесь — то, что правка не трогает: полный
    # текст поста (у ответа реплика уже в `reply_to_text`), первый текст
    # модели (пишется один раз), текст, реально ушедший в Telegram, число
    # принятых правок и чей текст ушёл (FINAL_SOURCES). Версии — в
    # `comment_drafts`.
    post_text: Mapped[str | None] = mapped_column(Text)
    original_draft: Mapped[str | None] = mapped_column(Text)
    sent_text: Mapped[str | None] = mapped_column(Text)
    edits_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    final_source: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )

    # «Один комментарий на пост» держит БАЗА: Telegram при переподключении
    # отдаёт пропущенные апдейты повторно, и проверка в коде между SELECT и
    # INSERT пропускает второй комментарий — а за него банят аккаунт. Индекс
    # частичный: ответов под тем же постом может быть сколько угодно.
    __table_args__ = (
        Index(
            "uq_comment_log_one_comment_per_post",
            "monitor_id",
            "chat_id",
            "post_id",
            unique=True,
            postgresql_where=sa_text("kind = 'comment'"),
            sqlite_where=sa_text("kind = 'comment'"),
        ),
        # «Один ответ на сообщение человека» (15.10) — по той же причине:
        # повтор обновления Telegram не должен дать второй ответ.
        Index(
            "uq_comment_log_one_reply_per_message",
            "user_id",
            "discussion_chat_id",
            "reply_to_message_id",
            unique=True,
            postgresql_where=sa_text("kind = 'reply'"),
            sqlite_where=sa_text("kind = 'reply'"),
        ),
        # «Одно решение на сообщение группы» у источника-Собеседника (15.34):
        # ни повтор обновления Telegram, ни двойная задача не дают второго
        # ответа. Ключ — у каждой строки `chat`, и у отсеянной тоже: решение
        # «не отвечаем» по этому сообщению уже принято.
        Index(
            "uq_comment_log_one_chat_answer",
            "monitor_id",
            "chat_id",
            "post_id",
            unique=True,
            postgresql_where=sa_text("kind = 'chat'"),
            sqlite_where=sa_text("kind = 'chat'"),
        ),
        Index("ix_comment_log_user_created", "user_id", "created_at"),
    )


class CommentDraft(Base):
    """Версия черновика строки журнала Комментатора (15.28).

    Каждый шаг — новая строка, старые не меняются: первый текст модели,
    каждая правка моделью с указанием владельца, каждый текст владельца через
    «=». По ним владелец разбирает ошибки модели. Уходят вместе со строкой
    журнала (CASCADE) и стираются автоочисткой по сроку.
    """

    __tablename__ = "comment_drafts"

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id"), nullable=False, index=True
    )
    entry_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("comment_log.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # номер версии с 1, по порядку шагов
    n: Mapped[int] = mapped_column(Integer, nullable=False)
    # значения — DRAFT_SOURCES
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    # указание владельца для `rewrite`
    instruction: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    provider: Mapped[str | None] = mapped_column(String(16))
    model: Mapped[str | None] = mapped_column(String(255))
    tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_now
    )

    __table_args__ = (
        UniqueConstraint("entry_id", "n", name="uq_comment_drafts_entry_n"),
    )
