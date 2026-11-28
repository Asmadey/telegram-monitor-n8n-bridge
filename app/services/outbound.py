"""Слой исходящих действий: запись в Telegram от аккаунта тенанта (задача 15.4).

До Фазы 15 аккаунт тенанта только читал. Запись — другое по риску: за второй
комментарий под тем же постом, за поток сообщений и за ссылки Telegram
ограничивает аккаунт (`PEER_FLOOD`) или банит его в группе, и сбросить это
удалённо нельзя. Поэтому все заслоны стоят ДО вызова Telegram, а сам вызов —
единственный, через шлюз (`tg_gateway.py`) и с потолком по времени.

Слой общий: Фаза 14 (личное сообщение) берёт отсюда чистые проверки
(`forbidden_content`, `pick_delay`, `is_paused`) и обёртку вызова
`guarded_call` — FloodWait, PEER_FLOOD, тайм-аут, понятная причина отказа.
Привязаны к Комментатору только `claim_post` / `publish_comment` /
`edit_comment`: они знают журнал `comment_log`.

**Кто пишет строку журнала.** Слой, а не вызывающий: «один комментарий на
пост» держится только тогда, когда отметка «отправка начата» ложится в ту же
строку, которую держит уникальный индекс, и коммитится ДО вызова Telegram.
Отметка — `sent_at` (новых статусов не заводится): строка с `sent_at`, но без
`comment_message_id` — «процесс умер посреди отправки, исход неизвестен», и
повторять такую отправку нельзя. Сбросить отметку можно только там, где
сообщение точно не ушло, — FloodWait (Telegram отклонил запрос). Строка
создаётся `claim_post` (там же код отсекает дубль до вызова Telegram), исход
дописывается `publish_comment` / `edit_comment`. Событие в `logs` — дело
конвейера (15.8): он знает сценарий, а слой — только исход.

**Задержка не спится здесь.** `pick_delay` только выбирает число. Очередь
`jobs` умеет отложенный запуск (`retry_after`, `JobDeferred` в воркере), и
ждать секунды внутри тика — значит держать всю очередь всех тенантов.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from telethon import errors

from app.db import TenantRepo
from app.models import CommenterSettings, CommentLog, TelegramAccount
from app.services.alerts import alert_owner
from app.services.tg_pool import flood_guarded_call

logger = logging.getLogger(__name__)

# Виды отказа: по ним вызывающий решает, что делать дальше (отложить задачу,
# записать пропуск, сообщить владельцу).
DUPLICATE = "duplicate"
QUOTA = "quota"
PAUSED = "paused"
FORBIDDEN_CONTENT = "forbidden_content"
FLOOD_WAIT = "flood_wait"
PEER_FLOOD = "peer_flood"
TELEGRAM_ERROR = "telegram_error"

# Статусы журнала, при которых сообщение ЛЕЖИТ в группе: отправлено, заменено
# и «не заменено» (заготовка осталась висеть). Только они входят в суточный
# лимит: пропуск, отказ человека, ошибка и ожидание сообщений не дали.
OUT_STATUSES = ("sent", "replaced", "not_replaced")

QUOTA_WINDOW = datetime.timedelta(hours=24)
PEER_FLOOD_PAUSE = datetime.timedelta(hours=24)
PAUSE_PEER_FLOOD = "peer_flood"
ALERT_PEER_FLOOD = "commenter-peer-flood"

# Равен TELEGRAM_TIMEOUT воркера (сверяет тест 15.4). Импортом не взят:
# воркер сам импортирует службы, и импорт обратно дал бы цикл.
SEND_TIMEOUT = 60.0


@dataclass(frozen=True)
class OutboundResult:
    """Исход записи. `ok=False` — `refusal` (вид) и `reason` (для журнала)."""

    ok: bool
    refusal: str | None = None
    reason: str = ""
    message_id: int | None = None
    discussion_chat_id: int | None = None
    comment_url: str = ""
    retry_after: datetime.datetime | None = None


def _refuse(kind: str, reason: str, **extra: Any) -> OutboundResult:
    return OutboundResult(ok=False, refusal=kind, reason=reason, **extra)


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _aware(value: datetime.datetime | None) -> datetime.datetime | None:
    # SQLite отдаёт время без зоны, Postgres — с ней: сравнение naive и aware
    # падает TypeError только в одной из двух сред
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


# --------------------------------------------------------------------------
# Чистые проверки
# --------------------------------------------------------------------------

_SCHEME = re.compile(r"(?i)(?:\b(?:https?|ftp|tg)://|\bwww\.)\S*")
# Домены — по списку зон, а не «слово.слово»: иначе под запрет попадают
# Node.js, «т.е.», «3.14» и опечатка без пробела после точки. Зоны из двух
# букв, совпадающие с частыми словами (in, it, to, is, at…), в список не
# входят: «do.it» в тексте — опечатка, а не адрес.
_ZONES = (
    "ru|su|ua|by|kz|uz|am|ge|com|net|org|info|biz|io|me|co|ai|app|dev|xyz|"
    "online|site|store|shop|pro|tv|cc|top|club|link|ly|gl|gg|uk|eu|de|fr|es|"
    "pl|nl|cn|jp|ws|fm|live|tech|space|website|blog|news|world|today|ink|page|"
    "one|lol|fun|life|art|cloud|digital|email|group|media|network|studio|dog"
)
_DOMAIN = re.compile(
    rf"(?i)(?<![\w.\-])(?:[a-z0-9](?:[a-z0-9\-]{{0,61}}[a-z0-9])?\.)+"
    rf"(?:{_ZONES})(?![\w\-])"
)
_CYR_DOMAIN = re.compile(
    r"(?i)(?<![\w.\-])(?:[а-яё0-9][а-яё0-9\-]*\.)+(?:рф|рус|онлайн|сайт|москва)"
    r"(?![\w\-])"
)
# Упоминание — «@» в начале слова. Адрес почты (`name@mail.ru`) ловит
# правило домена (поэтому «@» не в его просмотре назад), одинокое «@ 10 утра» — не упоминание.
_MENTION = re.compile(r"(?<![\w@])@\w")
# Телефон: 10–15 цифр, разделённых пробелом, дефисом или скобками. Точка в
# разделители не входит — иначе «28.11.2026 10.30» превращался в номер.
_PHONE = re.compile(r"(?<![\w+])\+?\d[\d  ()\-]{7,}\d(?![\w])")
_GROUPS = re.compile(r"\d+")
# не криптография: задержка лишь делает темп непохожим на скрипт
_RANDOM = random.Random()


def _looks_like_phone(fragment: str) -> bool:
    groups = _GROUPS.findall(fragment)
    digits = sum(len(g) for g in groups)
    if not 10 <= digits <= 15:
        return False
    if fragment.startswith("+"):
        return True
    # «1 000 000 000» — разряды числа, «2023 2024 2025» — перечень годов
    thousands = len(groups) > 1 and all(len(g) == 3 for g in groups[1:])
    years = len(groups) > 1 and all(len(g) == 4 for g in groups)
    return not (thousands and len(groups[0]) <= 3) and not years


def forbidden_content(text: str) -> str | None:
    """Причина, по которой текст нельзя публиковать, или None.

    Решение владельца: в публикуемом тексте (комментарий, заготовка, правка)
    нет ссылок, `@`-упоминаний и телефонов — за них Telegram и модераторы
    групп банят аккаунт как спамера.
    """
    for pattern in (_SCHEME, _DOMAIN, _CYR_DOMAIN):
        found = pattern.search(text)
        if found:
            return f"в тексте ссылка «{found.group(0)}»"
    found = _MENTION.search(text)
    if found:
        word = re.match(r"@\w+", text[found.start() :])
        return f"в тексте упоминание «{word.group(0) if word else '@'}»"
    for found in _PHONE.finditer(text):
        if _looks_like_phone(found.group(0)):
            return f"в тексте телефон «{found.group(0).strip()}»"
    return None


def pick_delay(settings, *, rng: random.Random | None = None) -> float:
    """Пауза перед публикацией, секунды: случайная в [от, до], 0 при 0–0.

    Только число: ждать — дело вызывающего (отложенный запуск задачи), сон
    внутри тика держал бы очередь всех тенантов.
    """
    low = max(0, int(settings.delay_min_seconds or 0))
    high = max(low, int(settings.delay_max_seconds or 0))
    if high == 0:
        return 0.0
    return (rng or _RANDOM).uniform(low, high)


def is_paused(settings, now: datetime.datetime | None = None) -> bool:
    """Источник на паузе (PEER_FLOOD, бан) — ничего не отправляет."""
    until = _aware(getattr(settings, "paused_until", None))
    return until is not None and until > (now or _utcnow())


def comment_link(username: str | None, post_id: int, message_id: int) -> str:
    """Ссылка на комментарий. У приватного канала публичного адреса нет —
    собрать ссылку нельзя, и пустая строка честнее выдуманной."""
    if not username:
        return ""
    return f"https://t.me/{username}/{post_id}?comment={message_id}"


# Понятные причины отказа Telegram. Ключ — имя класса Telethon: часть
# классов есть не в каждой версии, а getattr по имени не падает на старой.
_TELEGRAM_REASONS = {
    "ChatWriteForbiddenError": "аккаунту запрещено писать в группе обсуждения",
    "UserBannedInChannelError": "аккаунт заблокирован в группе обсуждения",
    "ChannelPrivateError": "канал или группа обсуждения недоступны аккаунту",
    "MsgIdInvalidError": "пост не найден или у канала нет обсуждения",
    "MessageIdInvalidError": "сообщение для правки не найдено",
    "ChatAdminRequiredError": "в группе нужны права администратора",
    "ChatRestrictedError": "группа обсуждения ограничена",
    "ChatGuestSendForbiddenError": "чтобы писать, нужно вступить в группу обсуждения",
    "ChatSendPlainForbiddenError": "в группе запрещены текстовые сообщения",
    "UserRestrictedError": "Telegram ограничил аккаунт (жалобы на спам)",
    "MessageEditTimeExpiredError": "срок правки сообщения истёк",
    "MessageAuthorRequiredError": "править можно только своё сообщение",
    "ChannelInvalidError": "канал не найден",
    "PeerIdInvalidError": "чат не найден",
}


def describe_telegram_error(exc: BaseException) -> str:
    """Причина отказа Telegram словами, а не именем класса."""
    if isinstance(exc, errors.SlowModeWaitError):
        return f"в группе медленный режим: следующее сообщение через {exc.seconds} с"
    for cls in type(exc).__mro__:
        reason = _TELEGRAM_REASONS.get(cls.__name__)
        if reason:
            return reason
    return f"Telegram отказал: {type(exc).__name__}"


# --------------------------------------------------------------------------
# Вызов Telegram под заслонами (общая часть)
# --------------------------------------------------------------------------


async def _account(db, user_id: int) -> TelegramAccount | None:
    return (await db.scalars(TenantRepo(db, user_id).query(TelegramAccount))).first()


async def account_retry_after(
    db, user_id: int, now: datetime.datetime | None = None
) -> datetime.datetime | None:
    """Срок FloodWait аккаунта, если он ещё не истёк."""
    account = await _account(db, user_id)
    until = _aware(account.retry_after) if account is not None else None
    return until if until is not None and until > (now or _utcnow()) else None


async def guarded_call(
    db,
    *,
    user_id: int,
    call: Callable[[], Awaitable[Any]],
    on_peer_flood: Callable[[], Awaitable[None]],
    timeout: float = SEND_TIMEOUT,
) -> tuple[Any, OutboundResult | None]:
    """Один вызов записи в Telegram: (результат, None) или (None, отказ).

    FloodWait — через существующий `flood_guarded_call`: срок ложится в
    `telegram_accounts.retry_after`, повтора нет. PEER_FLOOD — `on_peer_flood`
    (что ставить на паузу, решает вызывающий). Тайм-аут — исход неизвестен:
    сообщение могло уйти, поэтому это ошибка, а не повод повторить.
    """
    flood: dict[str, datetime.datetime] = {}

    async def _on_flood(exc: errors.FloodWaitError) -> None:
        until = _utcnow() + datetime.timedelta(seconds=max(1, exc.seconds or 1))
        account = await _account(db, user_id)
        if account is not None:
            account.retry_after = until
            await db.commit()
        flood["until"] = until

    guard = asyncio.timeout(timeout)
    try:
        async with guard:
            result = await flood_guarded_call(call, on_flood_wait=_on_flood)
    except TimeoutError:
        if not guard.expired():
            raise
        return None, _refuse(
            TELEGRAM_ERROR,
            f"Telegram не ответил за {timeout:g} с — ушло ли сообщение, "
            "неизвестно; повтора не будет",
        )
    except errors.PeerFloodError:
        await on_peer_flood()
        return None, _refuse(
            PEER_FLOOD, "Telegram ограничил аккаунт за частые сообщения (PEER_FLOOD)"
        )
    except errors.RPCError as exc:
        return None, _refuse(TELEGRAM_ERROR, describe_telegram_error(exc))
    except (OSError, ValueError) as exc:
        # сеть, неразрешённый адрес: исход тоже неизвестен — без повтора
        logger.warning("запись в Telegram не удалась: %s", type(exc).__name__)
        return None, _refuse(
            TELEGRAM_ERROR, f"сбой связи с Telegram: {type(exc).__name__}"
        )
    if "until" in flood:
        until = flood["until"]
        return None, _refuse(
            FLOOD_WAIT,
            f"Telegram просит подождать до {until:%H:%M} UTC (FloodWait)",
            retry_after=until,
        )
    return result, None


# --------------------------------------------------------------------------
# Комментатор
# --------------------------------------------------------------------------


async def claim_post(
    db,
    *,
    user_id: int,
    monitor_id: int,
    chat_id: int,
    post_id: int,
    status: str,
    kind: str = "comment",
    **fields: Any,
) -> CommentLog | None:
    """Занять пост: строка журнала или None, если пост уже занят.

    Код отсекает дубль до вызова Telegram (SELECT), база — гонку между
    SELECT и INSERT (частичный уникальный индекс 15.5). Ответов под одним
    постом может быть сколько угодно — для них проверки нет.

    IntegrityError откатывает ВСЮ сессию (факт 4 CLAUDE.md): после None по
    гонке вызывающий перечитывает свои объекты, а не трогает старые.
    """
    if kind == "comment":
        taken = (
            await db.scalars(
                TenantRepo(db, user_id)
                .query(CommentLog)
                .where(
                    CommentLog.monitor_id == monitor_id,
                    CommentLog.chat_id == chat_id,
                    CommentLog.post_id == post_id,
                    CommentLog.kind == "comment",
                )
                .limit(1)
            )
        ).first()
        if taken is not None:
            return None
    entry = CommentLog(
        user_id=user_id,
        monitor_id=monitor_id,
        chat_id=chat_id,
        post_id=post_id,
        kind=kind,
        status=status,
        **fields,
    )
    db.add(entry)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return None
    return entry


async def daily_quota_left(
    db,
    *,
    user_id: int,
    monitor_id: int,
    limit: int,
    now: datetime.datetime | None = None,
) -> int:
    """Сколько сообщений источник ещё может отправить: скользящие 24 часа.

    Считаются строки со статусом из OUT_STATUSES — и комментарии, и ответы
    (решение владельца: ответы входят в тот же лимит).
    """
    since = (now or _utcnow()) - QUOTA_WINDOW
    rows = (
        TenantRepo(db, user_id)
        .query(CommentLog)
        .where(
            CommentLog.monitor_id == monitor_id,
            CommentLog.status.in_(OUT_STATUSES),
            CommentLog.sent_at >= since,
        )
        .subquery()
    )
    used = await db.scalar(select(func.count()).select_from(rows))
    return max(0, limit - int(used or 0))


async def _gate(
    db,
    *,
    settings: CommenterSettings,
    user_id: int,
    text: str,
    now: datetime.datetime,
    count_quota: bool,
) -> OutboundResult | None:
    """Заслоны до вызова Telegram — по порядку от широкого к узкому."""
    until = _aware(settings.paused_until)
    if until is not None and is_paused(settings, now):
        return _refuse(
            PAUSED,
            f"источник на паузе до {until:%d.%m %H:%M} UTC"
            + (f" ({settings.pause_reason})" if settings.pause_reason else ""),
        )
    retry = await account_retry_after(db, user_id, now)
    if retry is not None:
        return _refuse(
            FLOOD_WAIT,
            f"Telegram просит подождать до {retry:%H:%M} UTC (FloodWait)",
            retry_after=retry,
        )
    if count_quota:
        left = await daily_quota_left(
            db,
            user_id=user_id,
            monitor_id=settings.monitor_id,
            limit=settings.daily_limit,
            now=now,
        )
        if left <= 0:
            return _refuse(
                QUOTA, f"суточный лимит {settings.daily_limit} сообщений исчерпан"
            )
    reason = forbidden_content(text)
    if reason:
        return _refuse(FORBIDDEN_CONTENT, reason)
    return None


def _pause_on_peer_flood(db, settings: CommenterSettings, user_id: int, alert):
    async def _pause() -> None:
        until = _utcnow() + PEER_FLOOD_PAUSE
        settings.paused_until = until
        settings.pause_reason = PAUSE_PEER_FLOOD
        await db.commit()
        try:
            await alert(
                db,
                user_id,
                key=ALERT_PEER_FLOOD,
                text=(
                    "Telegram ограничил аккаунт за частые сообщения (PEER_FLOOD). "
                    f"Комментатор приостановлен до {until:%d.%m %H:%M} UTC: "
                    "до этого срока ничего не отправляется."
                ),
            )
        except Exception:  # noqa: BLE001 — тревога не отменяет паузу
            logger.warning("тенант %s: тревога о PEER_FLOOD не ушла", user_id)

    return _pause


async def publish_comment(
    db,
    gateway,
    client,
    *,
    settings: CommenterSettings,
    entry: CommentLog,
    channel: Any,
    text: str,
    placeholder: bool = False,
    channel_username: str | None = None,
    now: datetime.datetime | None = None,
    alert=alert_owner,
    timeout: float = SEND_TIMEOUT,
) -> OutboundResult:
    """Опубликовать комментарий под постом `entry` (строка из `claim_post`).

    `placeholder=True` — это заготовка способа Б: текст ложится в
    `placeholder_text`, готовый текст потом приходит правкой.
    Исход пишется в `entry`; задержку выдерживает вызывающий (`pick_delay`).
    """
    now = now or _utcnow()
    if (
        entry.sent_at is not None
        or entry.comment_message_id is not None
        or entry.status in OUT_STATUSES
    ):
        return _refuse(DUPLICATE, "по этому посту сообщение уже отправлялось")

    refusal = await _gate(
        db,
        settings=settings,
        user_id=entry.user_id,
        text=text,
        now=now,
        count_quota=True,
    )
    if refusal is not None:
        if refusal.refusal != FLOOD_WAIT:
            # пост пропущен насовсем: свежесть поста к сроку не доживёт
            entry.status = "skipped"
            entry.skip_reason = refusal.reason
            await db.commit()
        return refusal

    # Отметка попытки — ДО вызова и закоммиченной: умри процесс посреди
    # отправки, повтор увидит её и не напишет второй комментарий.
    entry.sent_at = now
    await db.commit()

    async def _send():
        return await gateway.send_comment(client, channel, entry.post_id, text)

    message, failure = await guarded_call(
        db,
        user_id=entry.user_id,
        call=_send,
        on_peer_flood=_pause_on_peer_flood(db, settings, entry.user_id, alert),
        timeout=timeout,
    )
    if failure is not None:
        if failure.refusal == FLOOD_WAIT:
            entry.sent_at = None  # Telegram запрос отклонил — точно не ушло
        else:
            entry.status = "error"
        entry.error = failure.reason
        await db.commit()
        return failure

    sent_at = _utcnow()
    username = channel_username or getattr(channel, "username", None)
    url = comment_link(username, entry.post_id, message.id)
    entry.status = "sent"
    entry.sent_at = sent_at
    entry.comment_message_id = message.id
    entry.discussion_chat_id = message.chat_id
    entry.comment_url = url
    entry.error = None
    if placeholder:
        entry.placeholder_text = text
    else:
        entry.comment_text = text
    posted = _aware(entry.post_date)
    if posted is not None and entry.latency_ms is None:
        entry.latency_ms = max(0, int((sent_at - posted).total_seconds() * 1000))
    await db.commit()
    return OutboundResult(
        ok=True,
        message_id=message.id,
        discussion_chat_id=message.chat_id,
        comment_url=url,
    )


async def edit_comment(
    db,
    gateway,
    client,
    *,
    settings: CommenterSettings,
    entry: CommentLog,
    text: str,
    now: datetime.datetime | None = None,
    alert=alert_owner,
    timeout: float = SEND_TIMEOUT,
) -> OutboundResult:
    """Заменить опубликованное сообщение `entry` текстом `text`.

    Правка идёт в группу обсуждения по сохранённому `discussion_chat_id`.
    Нового сообщения она не создаёт — в суточный лимит не входит. Отказ
    (кроме FloodWait, после которого можно повторить) оставляет заготовку:
    статус `not_replaced`.
    """
    now = now or _utcnow()
    if entry.comment_message_id is None or entry.discussion_chat_id is None:
        return _refuse(TELEGRAM_ERROR, "править нечего: сообщение не отправлялось")

    def _keep_placeholder(reason: str) -> None:
        if entry.status == "sent":
            entry.status = "not_replaced"
        entry.error = reason

    refusal = await _gate(
        db,
        settings=settings,
        user_id=entry.user_id,
        text=text,
        now=now,
        count_quota=False,
    )
    if refusal is not None:
        if refusal.refusal != FLOOD_WAIT:
            _keep_placeholder(refusal.reason)
            await db.commit()
        return refusal

    chat_id, message_id = entry.discussion_chat_id, entry.comment_message_id

    async def _edit():
        try:
            return await gateway.edit_comment(client, chat_id, message_id, text)
        except errors.MessageNotModifiedError:
            return True  # тот же текст уже стоит — правка не нужна

    _, failure = await guarded_call(
        db,
        user_id=entry.user_id,
        call=_edit,
        on_peer_flood=_pause_on_peer_flood(db, settings, entry.user_id, alert),
        timeout=timeout,
    )
    if failure is not None:
        if failure.refusal == FLOOD_WAIT:
            entry.error = failure.reason
        else:
            _keep_placeholder(failure.reason)
        await db.commit()
        return failure

    entry.status = "replaced"
    entry.comment_text = text
    entry.error = None
    await db.commit()
    return OutboundResult(
        ok=True,
        message_id=message_id,
        discussion_chat_id=chat_id,
        comment_url=entry.comment_url or "",
    )
