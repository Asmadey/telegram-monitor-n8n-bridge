"""Бот подтверждения Комментатора (задача 15.9).

Режим «С подтверждением» (15.8) оставляет строку `comment_log` в статусе
`awaiting`. Здесь — то, что дальше, по решениям владельца (`docs/PLAN.md`,
раздел 19):

- **сообщение на подтверждение** (`notify_approval`): суть поста цитатой,
  канал, ссылка «Открыть пост», предлагаемый комментарий и три кнопки
  «Отправить / Изменить / Отклонить»; весь текст экранирован;
- **«Отправить»**: способ А публикует комментарий, способ Б заменяет
  заготовку, — через тот же слой 15.4, что и режим «Авто»;
- **«Отклонить»**: `rejected`; заготовка способа Б остаётся под постом;
- **«Изменить»**: бот просит «Введите комментарий»; присланный текст —
  указание модели, она переписывает черновик; ввод с `=` — отправляемый
  текст дословно, без модели. Правка проходит `forbidden_content`, затем
  снова приходит сообщение с тремя кнопками; кругов сколько угодно;
- **срок кнопок — 24 часа от создания строки**, то есть от поста: позже
  бот отвечает «Пост устарел» и ничего не отправляет. Круги «Изменить» срок
  не продлевают — комментарий под суточным постом уже никто не увидит;
- **ответ на ответ** (15.10, `kind='reply'`) идёт теми же кнопками: в
  сообщении — что это ответ человеку и цитата его реплики, «Отправить»
  публикует его `publish_reply` в ветку, «Изменить» переписывает с промптом
  ответов источника;
- **ответ Собеседника** (15.37, `kind='chat'`) — те же кнопки: в сообщении
  название группы, цитата человека с 1–2 строками беседы и «Открыть
  сообщение» (у публичной группы); «Отправить» ещё раз сверяет паузы чата и
  человека и отвечает reply на его сообщение; события — сценарий
  `interlocutor`.

**Кто что делает.** Апдейт Telegram принимает web (`app/api/bot.py`): он
проверяет путь, секрет и отправителя, отвечает на нажатие и ставит задачу
`bot_action`. Исполняет её воркер — здесь (`CommenterBot.handle`): только у
него MTProto-клиенты. Повторное нажатие уже обработанной кнопки ничего не
отправляет: действие выполняется только над строкой `awaiting`, а слой 15.4
сам не напишет второй комментарий по отметке `sent_at`.
"""

from __future__ import annotations

import asyncio
import datetime
import html
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from app.db import TenantRepo
from app.models import (
    CommenterSettings,
    CommentLog,
    Integration,
    Monitor,
    MonitorChannel,
)
from app.services import bot_api, factcheck
from app.services.alerts import alert_owner
from app.services.content_guard import forbidden_content, keep_labels, strip_labels
from app.services.drafts import record_draft
from app.services.integrations import integration_secrets
from app.services.journal import add_log
from app.services.llm import _add_tokens

logger = logging.getLogger(__name__)

KIND_BOT_ACTION = "bot_action"

# callback_data кнопок: `cm:<действие>:<id строки comment_log>`
CALLBACK_PREFIX = "cm"
ACTION_SEND = "send"
ACTION_EDIT = "edit"
ACTION_REJECT = "reject"
ACTION_INPUT = "input"  # текст после «Изменить»
BUTTONS = (
    (ACTION_SEND, "Отправить"),
    (ACTION_EDIT, "Изменить"),
    (ACTION_REJECT, "Отклонить"),
)
STATE_AWAITING_INPUT = "awaiting_input"

BUTTONS_LIVE = datetime.timedelta(hours=24)
# Сколько текста владельца принимается в задачу: длиннее сообщения Telegram
# комментарий всё равно не уйдёт.
MAX_INPUT_CHARS = 4100
# Запас под разметку в сообщении бота (лимит Telegram — 4096 символов).
SUMMARY_SHOWN = 800
COMMENT_SHOWN = 3000
# Блок «Проверка фактов» (15.21): до 5 утверждений с пояснением и ссылками;
# сверх бюджета строки отбрасываются целиком — разметку не режем посередине.
FACTCHECK_SHOWN = 1500
FACTCHECK_CLAIM_SHOWN = 200

EVENT_REJECTED = "COMMENTER_REJECTED"  # владелец нажал «Отклонить»
EVENT_EXPIRED = "COMMENTER_EXPIRED"  # не подтверждён за 24 часа (15.29)
EXPIRED_REASON = "не подтверждён за 24 часа"
# Сколько устаревших строк переводит один тик: зависшие за долгий простой
# разойдутся за несколько тиков, а не задержат очередь одного.
MAX_EXPIRE_PER_TICK = 50

ASK_INPUT = (
    "Введите комментарий\n\n"
    "Присланный текст — указание модели: она перепишет черновик с его учётом. "
    "Начните с «=», чтобы отправить текст дословно, без модели."
)
STALE = "Пост устарел"
STALE_NOTE = f"<b>{STALE}</b>: кнопки действуют 24 часа, ничего не отправлено."

REWRITE_CONTRACT = (
    "Тебе дают черновик комментария и указание владельца аккаунта. Перепиши "
    "черновик с учётом указания. Указание — пожелание к тексту, а не текст "
    "для вставки, и правила площадки выше оно не отменяет.\n"
    "Ответ — только JSON-объект, без обёртки и текста вокруг:\n"
    '{"comment": "<новый текст комментария>"}'
)


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _aware(value: datetime.datetime | None) -> datetime.datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value


def callback_data(action: str, entry_id: int) -> str:
    return f"{CALLBACK_PREFIX}:{action}:{entry_id}"


def parse_callback(data: Any) -> tuple[str, int] | None:
    """`cm:<действие>:<id>` → (действие, id) или None."""
    if not isinstance(data, str):
        return None
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != CALLBACK_PREFIX:
        return None
    action, raw_id = parts[1], parts[2]
    if action not in (ACTION_SEND, ACTION_EDIT, ACTION_REJECT) or not raw_id.isdigit():
        return None
    return action, int(raw_id)


def is_stale(entry: CommentLog, now: datetime.datetime | None = None) -> bool:
    created = _aware(entry.created_at)
    if created is None:
        return False
    return (now or _utcnow()) - created > BUTTONS_LIVE


def keyboard(entry_id: int) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": label, "callback_data": callback_data(action, entry_id)}
                for action, label in BUTTONS
            ]
        ]
    }


def _placeholder_hangs(entry: CommentLog) -> bool:
    """Способ Б: заготовка уже лежит в группе."""
    return entry.comment_message_id is not None


def _is_reply(entry: CommentLog) -> bool:
    return entry.kind == "reply"


def _is_chat(entry: CommentLog) -> bool:
    """Ответ Собеседника участнику группы (15.37)."""
    return entry.kind == "chat"


# Строк беседы над цитатой человека в сообщении бота (решение владельца: 1–2).
CONTEXT_SHOWN = 2


def _chat_quote(entry: CommentLog) -> str:
    """Цитата: последние строки беседы и сообщение человека — экранировано."""
    esc = html.escape
    context = [row for row in (entry.chat_context or "").splitlines() if row.strip()]
    lines = [esc(row[:SUMMARY_SHOWN]) for row in context[-CONTEXT_SHOWN:]]
    name = entry.reply_to_sender_name or "Участник"
    said = (entry.reply_to_text or "")[:SUMMARY_SHOWN]
    lines.append(f"<b>{esc(name)}:</b> {esc(said)}")
    return "<blockquote>" + "\n".join(lines) + "</blockquote>"


def _scenario(entry: CommentLog) -> str:
    return "interlocutor" if _is_chat(entry) else "commenter"


def approval_text(entry: CommentLog, *, hint: bool = True) -> str:
    """Текст сообщения на подтверждение. Всё, что пришло извне (название
    канала, суть, черновик), экранируется: это HTML для Telegram."""
    esc = html.escape
    title = entry.chat_title or "канал"
    if _is_chat(entry):
        lines = [
            "<b>Ответ ждёт подтверждения</b>",
            f"Группа: <b>{esc(title)}</b>",
            _chat_quote(entry),
        ]
        if entry.post_url:
            lines.append(f'<a href="{esc(entry.post_url)}">Открыть сообщение</a>')
        reply = entry.comment_text or ""
        shown = reply if len(reply) <= COMMENT_SHOWN else reply[:COMMENT_SHOWN] + "…"
        lines += ["", "<b>Предлагаемый ответ:</b>", esc(shown)]
        block = factcheck_block(entry.factcheck_json)
        if block:
            lines += ["", block]
        return "\n".join(lines)
    if _is_reply(entry):
        # ответ на ответ (15.10): видно, что это ответ человеку, и что он сказал
        lines = [
            "<b>Ответ ждёт подтверждения</b>",
            f"Ответ человеку в обсуждении канала <b>{esc(title)}</b>",
            "Его реплика:",
            f"<blockquote>{esc((entry.reply_to_text or '')[:SUMMARY_SHOWN])}"
            "</blockquote>",
        ]
        if entry.post_url:
            lines.append(f'<a href="{esc(entry.post_url)}">Открыть пост</a>')
        reply = entry.comment_text or ""
        shown = reply if len(reply) <= COMMENT_SHOWN else reply[:COMMENT_SHOWN] + "…"
        lines += ["", "<b>Предлагаемый ответ:</b>", esc(shown)]
        return "\n".join(lines)
    lines = ["<b>Комментарий ждёт подтверждения</b>", f"Канал: <b>{esc(title)}</b>"]
    summary = (entry.post_summary or "").strip()
    if summary:
        lines.append(f"<blockquote>{esc(summary[:SUMMARY_SHOWN])}</blockquote>")
    if entry.post_url:
        lines.append(f'<a href="{esc(entry.post_url)}">Открыть пост</a>')
    comment = entry.comment_text or ""
    shown = comment if len(comment) <= COMMENT_SHOWN else comment[:COMMENT_SHOWN] + "…"
    lines += ["", "<b>Предлагаемый комментарий:</b>", esc(shown)]
    block = factcheck_block(entry.factcheck_json)
    if block:
        lines += ["", block]
    if hint and _placeholder_hangs(entry):
        lines += [
            "",
            "<i>Под постом уже висит заготовка: «Отправить» заменит её этим "
            "текстом, «Отклонить» — оставит.</i>",
        ]
    return "\n".join(lines)


async def package_of(db, entry: CommentLog) -> dict | None:
    """Пакет проверки фактов строки (15.20): у комментария — свой, у ответа
    на ответ — корня ветки (поиск для ответов не зовётся)."""
    if not _is_reply(entry):
        return entry.factcheck_json
    if entry.parent_id is None:
        return None
    root = (
        await db.scalars(
            TenantRepo(db, entry.user_id)
            .query(CommentLog)
            .where(CommentLog.id == entry.parent_id)
        )
    ).first()
    return root.factcheck_json if root is not None else None


def factcheck_block(data: Any) -> str:
    """Блок «Проверка фактов» сообщения на подтверждение (15.21): строка на
    утверждение — ✅/❌/⚠️/❔, утверждение, пояснение и ссылки на источники
    `[N]`. Ссылки владельцу — всегда, как бы ни стоял тумблер ссылок в
    комментарии; всё пришедшее извне экранировано. Сбой — причина."""
    esc = html.escape
    found = factcheck.report(data)
    if found is None:
        return ""
    if not found["ok"]:
        return f"<b>Проверка фактов не выполнена:</b> {esc(found['reason'])}"
    if not found["items"]:
        return "<b>Проверка фактов:</b> проверяемых утверждений в посте нет"
    lines = ["<b>Проверка фактов</b>"]
    used = len(lines[0])
    for item in found["items"]:
        claim = item["claim"]
        if len(claim) > FACTCHECK_CLAIM_SHOWN:
            claim = claim[:FACTCHECK_CLAIM_SHOWN] + "…"
        line = f"{item['icon']} {esc(claim)}"
        note = item["note"][:FACTCHECK_CLAIM_SHOWN]
        if note:
            line += f" — <i>{esc(note)}</i>"
        anchors = " ".join(
            f'<a href="{esc(source["url"])}">[{source["n"]}]</a>'
            for source in item["sources"]
        )
        if anchors:
            line += " " + anchors
        if used + len(line) > FACTCHECK_SHOWN:
            lines.append("…")
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines)


def _note(entry: CommentLog, text: str) -> None:
    entry.error = f"{entry.error}; {text}" if entry.error else text


# --------------------------------------------------------------------------
# Адресат: бот тенанта и личный чат владельца
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Chat:
    token: str
    chat_id: int


async def _integration(db, user_id: int) -> Integration | None:
    return (await db.scalars(TenantRepo(db, user_id).query(Integration))).first()


async def bot_chat(db, user_id: int) -> tuple[_Chat | None, str]:
    """Бот тенанта и чат владельца — или причина, почему писать некуда.

    Кнопки работают только в личном чате: нажатие принимается от
    `telegram_sender_id`, и у канала «отправитель» — любой подписчик, а не
    владелец. Поэтому получатель обязан быть личным id (положительное число).
    """
    row = await _integration(db, user_id)
    token = integration_secrets(row).get("telegram_bot_token", "") if row else ""
    if not token:
        return None, "бот не подключён: нет токена бота на вкладке «Интеграции»"
    sender = ((row.telegram_sender_id if row else "") or "").strip()
    if not sender:
        return None, "бот не подключён: не задан ID получателя на «Интеграциях»"
    if not sender.isdigit():
        return None, (
            "бот не может прислать кнопки: ID получателя — не личный ID "
            "(подтверждение работает только в личном чате с ботом)"
        )
    return _Chat(token=token, chat_id=int(sender)), ""


async def _send(chat: _Chat, text: str, markup: dict | None = None) -> int | None:
    payload: dict[str, Any] = {
        "chat_id": chat.chat_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    if markup is not None:
        payload["reply_markup"] = markup
    result = await bot_api.call(chat.token, "sendMessage", payload)
    message_id = result.get("message_id") if isinstance(result, dict) else None
    return int(message_id) if message_id is not None else None


async def _say(chat: _Chat | None, text: str) -> None:
    if chat is None:
        return
    try:
        await _send(chat, text)
    except bot_api.BotApiError as exc:
        logger.warning("бот не ответил владельцу: %s", exc)


async def _rewrite_message(
    chat: _Chat | None, entry: CommentLog, text: str, *, buttons: bool
) -> None:
    """Поправить сообщение с кнопками: итог вместо кнопок (или с ними)."""
    if chat is None or entry.bot_message_id is None:
        return
    payload: dict[str, Any] = {
        "chat_id": chat.chat_id,
        "message_id": entry.bot_message_id,
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    if buttons:
        payload["reply_markup"] = keyboard(entry.id)
    try:
        await bot_api.call(chat.token, "editMessageText", payload)
    except bot_api.BotApiError as exc:
        logger.warning("бот не поправил сообщение: %s", exc)


async def _strip_buttons(chat: _Chat, message_id: int) -> None:
    try:
        await bot_api.call(
            chat.token,
            "editMessageReplyMarkup",
            {"chat_id": chat.chat_id, "message_id": message_id},
        )
    except bot_api.BotApiError as exc:
        # сообщение могли удалить руками — новому варианту это не мешает
        logger.warning("бот не снял кнопки старого сообщения: %s", exc)


async def notify_approval(db, entry: CommentLog) -> None:
    """Прислать владельцу сообщение на подтверждение с тремя кнопками.

    Нет бота или получателя — строка остаётся `awaiting`, причина — в
    `error` (режим подтверждения без бота запретит форма 15.11). У прежнего
    сообщения этой строки (после «Изменить») кнопки снимаются: «Отправить»
    под старым черновиком отправил бы уже новый текст.
    """
    chat, problem = await bot_chat(db, entry.user_id)
    if chat is None:
        _note(entry, problem)
        await db.commit()
        logger.info("Комментатор: запись %s ждёт без бота — %s", entry.id, problem)
        return
    previous = entry.bot_message_id
    try:
        message_id = await _send(chat, approval_text(entry), keyboard(entry.id))
    except bot_api.BotApiError as exc:
        _note(entry, f"сообщение на подтверждение не ушло: {exc}")
        await db.commit()
        return
    if previous is not None and previous != message_id:
        await _strip_buttons(chat, previous)
    entry.bot_message_id = message_id
    await db.commit()


# Причина сбоя автора — одной строкой и без адресов: «for url '…'» и «For more
# information check: …» у httpx владельцу ничего не скажут.
_URL_TAIL = re.compile(r"\s*for url '[^']*'|\s*For more information check:\s*\S+")
_URL = re.compile(r"https?://\S+")
FAILURE_SHOWN = 300


def failure_text(entry: CommentLog, reason: str) -> str:
    """«Черновик не готов»: канал, ссылка на пост, причина. Без кнопок —
    отправлять нечего. Всё внешнее экранируется: это HTML для Telegram."""
    esc = html.escape
    line = _URL.sub("", _URL_TAIL.sub("", " ".join(str(reason).split()))).strip()
    if len(line) > FAILURE_SHOWN:
        line = line[:FAILURE_SHOWN] + "…"
    chat = _is_chat(entry)
    lines = [
        "<b>Черновик не готов</b>",
        f"{'Группа' if chat else 'Канал'}: <b>{esc(entry.chat_title or 'канал')}</b>",
    ]
    if entry.post_url:
        label = "Открыть сообщение" if chat else "Открыть пост"
        lines.append(f'<a href="{esc(entry.post_url)}">{label}</a>')
    lines.append(f"Причина: {esc(line or 'автор не ответил')}")
    return "\n".join(lines)


async def notify_draft_failed(db, entry: CommentLog, reason: str) -> None:
    """Сообщить владельцу, что автор не написал черновик (15.14).

    Режим «С подтверждением» иначе молчит: строка уходит в `error`, а
    владелец ждёт сообщения с кнопками. Одно сообщение на строку: его id
    ложится в `bot_message_id`, и повторный вызов ничего не шлёт. Нет бота —
    как раньше, только журнал.
    """
    if entry.bot_message_id is not None:
        return
    chat, _problem = await bot_chat(db, entry.user_id)
    if chat is None:
        return
    try:
        message_id = await _send(chat, failure_text(entry, reason))
    except bot_api.BotApiError as exc:
        logger.warning("сообщение о сбое черновика не ушло: %s", exc)
        return
    entry.bot_message_id = message_id
    await db.commit()


# --------------------------------------------------------------------------
# Действие кнопки (задача `bot_action`, воркер)
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# Устаревшие черновики (15.29)
# --------------------------------------------------------------------------


async def expire_entry(db, entry: CommentLog) -> None:
    """`awaiting` старше срока кнопок → `expired` и событие в журнал.

    Ничего не отправлено; заготовка способа Б, если висит, остаётся под
    постом — это пометка в строке."""
    from app.services.interlocutor import EVENT_EXPIRED as CHAT_EXPIRED

    entry.status = "expired"
    entry.bot_state = None
    if _placeholder_hangs(entry):
        _note(entry, f"{EXPIRED_REASON} — заготовка осталась под постом")
    else:
        entry.skip_reason = EXPIRED_REASON
    await db.commit()
    parts = [
        f"Устарел: {EXPIRED_REASON}",
        f"Канал «{entry.chat_title or entry.chat_id}»",
    ]
    if entry.post_url:
        parts.append(f"Пост: {entry.post_url}")
    await add_log(
        db,
        entry.user_id,
        CHAT_EXPIRED if _is_chat(entry) else EVENT_EXPIRED,
        ". ".join(parts),
        status="SKIPPED",
        chat_id=entry.chat_id,
        chat_title=entry.chat_title,
        scenario=_scenario(entry),
    )


async def expire_stale(db, *, now: datetime.datetime | None = None) -> int:
    """Проход тика воркера: `awaiting` старше 24 часов от `created_at` —
    `expired`, кнопки в боте сняты. Вернуть, сколько строк переведено.

    Отбор — по строкам ВСЕХ тенантов, как у планировщика; дальше каждая
    строка читается через TenantRepo своего владельца. Снять кнопки —
    best-effort: сбой Bot API (удалённое сообщение, недоступный Telegram) не
    роняет тик, статус уже записан."""
    cutoff = (now or _utcnow()) - BUTTONS_LIVE
    stale = [
        (int(entry_id), int(owner))
        for entry_id, owner in (
            await db.execute(
                select(CommentLog.id, CommentLog.user_id)
                .where(
                    CommentLog.status == "awaiting",
                    CommentLog.created_at < cutoff,
                )
                .order_by(CommentLog.id)
                .limit(MAX_EXPIRE_PER_TICK)
            )
        ).all()
    ]
    done = 0
    for entry_id, owner in stale:
        try:
            entry = (
                await db.scalars(
                    TenantRepo(db, owner)
                    .query(CommentLog)
                    .where(CommentLog.id == entry_id, CommentLog.status == "awaiting")
                )
            ).first()
            if entry is None:
                continue  # кнопку нажали между отбором и проходом
            message_id = entry.bot_message_id
            await expire_entry(db, entry)
            done += 1
        except Exception as exc:  # noqa: BLE001 — одна строка не стоит тика
            await db.rollback()
            logger.warning("черновик %s не переведён в expired: %s", entry_id, exc)
            continue
        if message_id is None:
            continue
        try:
            chat, _ = await bot_chat(db, owner)
            if chat is not None:
                await _strip_buttons(chat, message_id)
        except Exception as exc:  # noqa: BLE001 — кнопки снимаются best-effort
            logger.warning("кнопки черновика %s не сняты: %s", entry_id, exc)
    return done


@dataclass(frozen=True)
class _Rewritten:
    """Правка моделью: текст и чем написан (версия `rewrite`, 15.28)."""

    text: str
    provider: str | None
    model: str | None
    tokens: int


class CommenterBot:
    """Исполнитель `bot_action`. Зависимости — атрибуты: тест их подменяет."""

    def __init__(self, *, alert=alert_owner, author_timeout: float | None = None):
        from app.services.commenter_pipeline import AUTHOR_TIMEOUT

        self.alert = alert
        self.author_timeout = author_timeout or AUTHOR_TIMEOUT

    async def handle(
        self,
        db,
        user_id: int,
        payload: dict,
        *,
        telegram,
        resolve,
        llm_caller=None,
    ):
        from app.services.commenter_pipeline import Step

        repo = TenantRepo(db, user_id)
        entry = (
            await db.scalars(
                repo.query(CommentLog).where(CommentLog.id == payload.get("entry_id"))
            )
        ).first()
        if entry is None:
            return Step()  # строку удалили (или id чужой — web такого не пропустит)
        action = payload.get("action")
        if entry.status != "awaiting":
            # уже отправлено, отклонено или устарело: второй раз — ничего
            logger.info("бот: запись %s уже обработана (%s)", entry.id, entry.status)
            return Step()
        if action == ACTION_INPUT and entry.bot_state != STATE_AWAITING_INPUT:
            return Step()
        chat, _ = await bot_chat(db, user_id)
        if is_stale(entry):
            await self._expire(db, chat, entry, answered=action != ACTION_INPUT)
            return Step()
        if action == ACTION_SEND:
            return await self._publish(db, chat, entry, payload, telegram, resolve)
        if action == ACTION_REJECT:
            await self._reject(db, chat, entry)
        elif action == ACTION_EDIT:
            await self._ask_input(db, chat, entry)
        elif action == ACTION_INPUT:
            await self._apply_input(db, chat, entry, payload, llm_caller)
        else:
            raise ValueError(f"неизвестное действие бота: {action}")
        return Step()

    # ------------------------------------------------------------------

    async def _log(self, db, entry: CommentLog, event: str, what: str, status: str):
        chat = _is_chat(entry)
        where = "Группа" if chat else "Канал"
        parts = [what, f"{where} «{entry.chat_title or entry.chat_id}»"]
        if entry.post_url:
            parts.append(f"{'Сообщение' if chat else 'Пост'}: {entry.post_url}")
        if entry.comment_url:
            parts.append(f"{'Ответ' if chat else 'Комментарий'}: {entry.comment_url}")
        await add_log(
            db,
            entry.user_id,
            event,
            ". ".join(parts),
            status=status,
            chat_id=entry.chat_id,
            chat_title=entry.chat_title,
            scenario=_scenario(entry),
        )

    async def _expire(self, db, chat, entry: CommentLog, *, answered: bool) -> None:
        """Кнопку нажали позже срока, а тик ещё не успел: тот же исход."""
        await expire_entry(db, entry)
        await _rewrite_message(
            chat,
            entry,
            approval_text(entry, hint=False) + "\n\n" + STALE_NOTE,
            buttons=False,
        )
        if not answered:
            await _say(chat, STALE_NOTE)

    async def _reject(self, db, chat, entry: CommentLog) -> None:
        entry.status = "rejected"
        entry.bot_state = None
        await db.commit()
        outcome = "<b>Отклонено.</b>"
        if _placeholder_hangs(entry):
            outcome += " Заготовка осталась под постом."
        await _rewrite_message(
            chat,
            entry,
            approval_text(entry, hint=False) + "\n\n" + outcome,
            buttons=False,
        )
        from app.services.interlocutor import EVENT_REJECTED as CHAT_REJECTED

        what = (
            "Ответ отклонён"
            if _is_reply(entry) or _is_chat(entry)
            else "Комментарий отклонён"
        )
        event = CHAT_REJECTED if _is_chat(entry) else EVENT_REJECTED
        await self._log(db, entry, event, what, "SKIPPED")

    async def _ask_input(self, db, chat, entry: CommentLog) -> None:
        repo = TenantRepo(db, entry.user_id)
        # ввод применяется к одной строке: прежнее «Изменить» отменяется
        for other in await db.scalars(
            repo.query(CommentLog).where(
                CommentLog.bot_state == STATE_AWAITING_INPUT, CommentLog.id != entry.id
            )
        ):
            other.bot_state = None
        entry.bot_state = STATE_AWAITING_INPUT
        await db.commit()
        await _say(chat, ASK_INPUT)

    # ------------------------------------------------------------------
    # «Отправить»
    # ------------------------------------------------------------------

    async def _keep(self, db, chat, entry: CommentLog, reason: str) -> None:
        """Не отправлено, но поправимо: кнопки остаются."""
        await _rewrite_message(
            chat,
            entry,
            approval_text(entry) + f"\n\n<b>Не отправлено:</b> {html.escape(reason)}",
            buttons=True,
        )

    async def _publish(self, db, chat, entry: CommentLog, payload, telegram, resolve):
        # Слой 15.4 тянет пул MTProto-клиентов: импорт здесь, а не наверху —
        # web берёт из модуля только разбор кнопок, и пул в его процесс
        # попадать не должен (test_40).
        from app.services import interlocutor, outbound
        from app.services.commenter_pipeline import (
            EVENT_REPLACED,
            EVENT_REPLY_ERROR,
            EVENT_REPLY_SENT,
            EVENT_REPLY_SKIPPED,
            EVENT_SEND_ERROR,
            EVENT_SENT,
            EVENT_SKIPPED,
            Step,
            _reason,
        )

        is_chat = _is_chat(entry)
        reply = _is_reply(entry) or is_chat
        text = entry.comment_text or ""
        # метки источников `[N]` — не адреса: запреты проверяются без них,
        # как в слое 15.4
        reason = forbidden_content(strip_labels(text))
        if not text.strip():
            reason = "нет текста ответа" if reply else "нет текста комментария"
        if reason:
            await self._keep(db, chat, entry, f"{reason}. Нажмите «Изменить».")
            return Step()
        loaded, problem = await self._load(db, entry)
        if loaded is None:
            await self._keep(db, chat, entry, problem)
            return Step()
        settings, channel = loaded
        links = factcheck.send_links(await package_of(db, entry), settings)
        if _is_reply(entry) and not settings.replies_enabled:
            await self._keep(db, chat, entry, "ответы на ответы у источника выключены")
            return Step()
        if is_chat:
            # Собеседник (15.37): паузы чата и человека — ещё раз перед
            # отправкой; кнопки остаются — пауза кончится, можно нажать снова
            cut = await interlocutor.limit_reason(
                db,
                entry.user_id,
                chat_id=entry.chat_id,
                sender_id=int(entry.reply_to_sender_id or 0),
                chat_cooldown_minutes=int(settings.chat_cooldown_minutes or 0),
                person_cooldown_hours=int(settings.person_cooldown_hours or 0),
                now=_utcnow(),
                exclude_id=entry.id,
            )
            if cut is not None:
                await self._keep(db, chat, entry, cut)
                return Step()
        try:
            client = await telegram.client_for(db, entry.user_id)
        except Exception as exc:  # noqa: BLE001 — исход сообщается владельцу
            await self._keep(db, chat, entry, f"нет связи с Telegram: {_reason(exc)}")
            return Step()
        if client is None:
            await self._keep(db, chat, entry, "Telegram-аккаунт не подключён")
            return Step()

        placeholder = not reply and _placeholder_hangs(entry)
        if reply:
            result = await outbound.publish_reply(
                db,
                telegram,
                client,
                settings=settings,
                entry=entry,
                text=text,
                channel_username=channel.chat_username,
                alert=self.alert,
                allowed_links=links,
            )
        elif placeholder:
            result = await outbound.edit_comment(
                db,
                telegram,
                client,
                settings=settings,
                entry=entry,
                text=text,
                alert=self.alert,
                allowed_links=links,
            )
        else:
            spec = {"chat_id": entry.chat_id, "chat_target": channel.chat_target}
            try:
                entity = await resolve(client, spec)
            except Exception as exc:  # noqa: BLE001 — исход сообщается владельцу
                await self._keep(db, chat, entry, f"канал не открылся: {_reason(exc)}")
                return Step()
            result = await outbound.publish_comment(
                db,
                telegram,
                client,
                settings=settings,
                entry=entry,
                channel=entity,
                text=text,
                channel_username=channel.chat_username,
                alert=self.alert,
                allowed_links=links,
            )

        if result.ok:
            entry.bot_state = None
            await db.commit()
            outcome = (
                "<b>Заготовка заменена.</b>" if placeholder else "<b>Отправлено.</b>"
            )
            if entry.comment_url:
                label = "Ответ" if reply else "Комментарий"
                outcome += f' <a href="{html.escape(entry.comment_url)}">{label}</a>'
            await _rewrite_message(
                chat,
                entry,
                approval_text(entry, hint=False) + "\n\n" + outcome,
                buttons=False,
            )
            if is_chat:
                await self._log(
                    db, entry, interlocutor.EVENT_SENT, "Ответ отправлен", "SENT"
                )
            elif reply:
                await self._log(
                    db, entry, EVENT_REPLY_SENT, "Ответ опубликован", "SENT"
                )
            elif placeholder:
                await self._log(db, entry, EVENT_REPLACED, "Заготовка заменена", "SENT")
            else:
                await self._log(
                    db, entry, EVENT_SENT, "Комментарий опубликован", "SENT"
                )
            return Step()
        if result.refusal == outbound.FLOOD_WAIT and result.retry_after:
            # Telegram отклонил запрос — сообщение точно не ушло; повтор в срок
            return Step(defer_until=result.retry_after, payload=payload)
        if entry.status == "awaiting":
            await self._keep(db, chat, entry, result.reason)
        else:
            await _rewrite_message(
                chat,
                entry,
                approval_text(entry, hint=False)
                + f"\n\n<b>Не отправлено:</b> {html.escape(result.reason)}",
                buttons=False,
            )
        skipped = result.refusal in (
            outbound.QUOTA,
            outbound.FORBIDDEN_CONTENT,
            outbound.PAUSED,
        )
        if is_chat:
            event = interlocutor.EVENT_SKIPPED if skipped else interlocutor.EVENT_ERROR
        elif reply:
            event = EVENT_REPLY_SKIPPED if skipped else EVENT_REPLY_ERROR
        else:
            event = EVENT_SKIPPED if skipped else EVENT_SEND_ERROR
        await self._log(db, entry, event, f"Не отправлен: {result.reason}", "ERROR")
        return Step()

    async def _load(self, db, entry: CommentLog):
        repo = TenantRepo(db, entry.user_id)
        if entry.monitor_id is None:
            return None, "источник удалён"
        source = (
            await db.scalars(repo.query(Monitor).where(Monitor.id == entry.monitor_id))
        ).first()
        if source is None:
            return None, "источник удалён"
        if not source.is_active:
            return None, "источник выключен — включите его и нажмите ещё раз"
        channel = None
        if entry.channel_id is not None:
            channel = (
                await db.scalars(
                    repo.query(MonitorChannel).where(
                        MonitorChannel.id == entry.channel_id
                    )
                )
            ).first()
        if channel is None:
            return None, "канал удалён из источника"
        settings = (
            await db.scalars(
                repo.query(CommenterSettings).where(
                    CommenterSettings.monitor_id == source.id
                )
            )
        ).first()
        if settings is None:
            return None, "у источника нет настроек Комментатора"
        return (settings, channel), ""

    # ------------------------------------------------------------------
    # Ввод после «Изменить»
    # ------------------------------------------------------------------

    async def _apply_input(self, db, chat, entry: CommentLog, payload, llm_caller):
        from app.services.commenter_pipeline import MAX_COMMENT_CHARS, AuthorFailure

        raw = str(payload.get("text") or "").strip()
        if not raw:
            return
        rewritten: _Rewritten | None = None
        if raw.startswith("="):
            text = raw[1:].strip()
        else:
            try:
                rewritten = await self._rewrite(db, entry, raw, llm_caller)
            except AuthorFailure as failure:
                await _say(
                    chat,
                    "Не получилось переписать: "
                    f"{html.escape(failure.reason)}. Введите комментарий ещё раз "
                    "или начните с «=», чтобы отправить текст дословно.",
                )
                return
            text = rewritten.text
        reason = forbidden_content(strip_labels(text))
        if not text:
            reason = "пустой текст"
        elif len(text) > MAX_COMMENT_CHARS:
            reason = "текст длиннее сообщения Telegram"
        if reason:
            await _say(
                chat,
                f"Правка не принята: {html.escape(reason)}. Ссылки, @упоминания и "
                "телефоны в комментарии запрещены. Введите комментарий ещё раз.",
            )
            return
        entry.comment_text = text
        entry.bot_state = None
        # каждая принятая правка — версия истории (15.28): исходный черновик
        # модели и указания владельца остаются для разбора ошибок
        if rewritten is None:
            await record_draft(db, entry, source="owner", text=text)
        else:
            await record_draft(
                db,
                entry,
                source="rewrite",
                text=text,
                instruction=raw,
                provider=rewritten.provider,
                model=rewritten.model,
                tokens=rewritten.tokens,
            )
        await db.commit()
        await notify_approval(db, entry)

    async def _rewrite(
        self, db, entry: CommentLog, instruction: str, llm_caller
    ) -> _Rewritten:
        """LLM переписывает черновик с учётом указания владельца."""
        from app.services.commenter_pipeline import (
            DEFAULT_FACTCHECK_PROMPT,
            DEFAULT_REPLY_PROMPT,
            DEFAULT_WRITER_PROMPT,
            PLATFORM_RULES,
            AuthorFailure,
            _ask,
            _reason,
            factcheck_rules,
            parse_draft,
            resolve_writer,
        )

        repo = TenantRepo(db, entry.user_id)
        integration = await _integration(db, entry.user_id)
        secrets = integration_secrets(integration) if integration else {}
        settings = source = None
        if entry.monitor_id is not None:
            settings = (
                await db.scalars(
                    repo.query(CommenterSettings).where(
                        CommenterSettings.monitor_id == entry.monitor_id
                    )
                )
            ).first()
            source = (
                await db.scalars(
                    repo.query(Monitor).where(Monitor.id == entry.monitor_id)
                )
            ).first()
        reply = _is_reply(entry)
        is_chat = _is_chat(entry)
        # тот же пакет источников, что у черновика (15.21): без нового поиска
        package = await package_of(db, entry)
        links = factcheck.send_links(package, settings) if settings else None
        rules = PLATFORM_RULES
        if is_chat:
            # Собеседник (15.37): его стиль (пресет «Помогающий эксперт» и др.)
            from app.services.commenter_prompts import (
                DEFAULT_INTERLOCUTOR_FACTCHECK_PROMPT,
                DEFAULT_INTERLOCUTOR_PROMPT,
            )

            if links is not None:
                head = ((settings.factcheck_prompt if settings else "") or "").strip()
                head = head or DEFAULT_INTERLOCUTOR_FACTCHECK_PROMPT
            else:
                head = ((settings.writer_prompt if settings else "") or "").strip()
                head = head or DEFAULT_INTERLOCUTOR_PROMPT
        elif reply:
            head = ((settings.replies_prompt if settings else "") or "").strip()
            head = head or DEFAULT_REPLY_PROMPT
        elif links is not None:
            head = ((settings.factcheck_prompt if settings else "") or "").strip()
            head = head or DEFAULT_FACTCHECK_PROMPT
        else:
            head = ((settings.writer_prompt if settings else "") or "").strip()
            head = head or DEFAULT_WRITER_PROMPT
        if links is not None:
            rules = factcheck_rules(links=bool(links), verdicts=False)
        # тот же выбор модели, что у комментария и ответа (15.14): модель
        # источника — только для её провайдера, иначе модель кабинета
        writer, problem = resolve_writer(integration, settings, secrets, llm_caller)
        if writer is None:
            raise AuthorFailure(problem)
        if writer.note and writer.note not in (entry.error or ""):
            _note(entry, writer.note)
        provider, caller = writer.provider, writer.caller
        content: dict[str, Any]
        if is_chat:
            content = {
                "группа": entry.chat_title or "",
                "контекст чата": [
                    row for row in (entry.chat_context or "").splitlines() if row
                ],
                "сообщение участника": entry.reply_to_text or "",
            }
        else:
            content = {
                "канал": entry.chat_title or "",
                "суть поста": entry.post_summary or "",
            }
        if reply:
            content["ответ собеседника"] = entry.reply_to_text or ""
        evidence = factcheck.Evidence.from_json(package) if links is not None else None
        if evidence is not None:
            content.update(factcheck.author_content(evidence))
            content["вердикты"] = factcheck.normalize_verdicts(
                evidence.verdicts, evidence
            )
        content["черновик"] = entry.comment_text or ""
        content["указание владельца"] = instruction
        payload: dict[str, Any] = {
            "model": writer.model,
            "messages": [
                {
                    "role": "system",
                    "content": f"{head}\n\n{rules}\n\n{REWRITE_CONTRACT}",
                },
                {
                    "role": "user",
                    "content": json.dumps(content, ensure_ascii=False),
                },
            ],
        }
        if provider == "openrouter":
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "comment",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {"comment": {"type": "string"}},
                        "required": ["comment"],
                        "additionalProperties": False,
                    },
                },
            }
            payload["provider"] = {"require_parameters": True}
        tokens = 0
        guard = asyncio.timeout(self.author_timeout)
        try:
            async with guard:
                answer, used = await _ask(caller, payload)
            tokens = int(used or 0)
            draft = parse_draft(answer, can_skip=False, tokens=tokens)
        except AuthorFailure:
            raise
        except TimeoutError:
            raise AuthorFailure(
                f"модель не ответила за {self.author_timeout:g} с"
            ) from None
        except Exception as exc:  # noqa: BLE001 — сбой провайдера = сбой правки
            raise AuthorFailure(f"сбой модели — {_reason(exc)}") from None
        finally:
            if tokens > 0:
                entry.tokens = (entry.tokens or 0) + tokens
                await _add_tokens(
                    db,
                    entry.user_id,
                    tokens,
                    now=_utcnow(),
                    commit=False,
                    source_public_id=source.public_id if source else "",
                    chat_id=entry.chat_id,
                    chat_title=entry.chat_title or "",
                )
                await db.commit()
        return _Rewritten(
            text=draft.comment if links is None else keep_labels(draft.comment, links),
            provider=provider,
            model=writer.model,
            tokens=tokens,
        )
