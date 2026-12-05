"""История черновиков Комментатора (задача 15.28).

Каждый шаг черновика — новая версия в `comment_drafts`, старые не меняются:
первый текст модели (`model`), правка моделью по указанию владельца
(`rewrite`), текст владельца через «=» (`owner`). В строке журнала —
`original_draft` (первый текст модели, пишется один раз), `edits_count` и,
при отправке, `sent_text` и `final_source`.

Модуль без Telethon: его читают и воркер (конвейер, бот, слой 15.4), и web
(журнал, CSV).
"""

from __future__ import annotations

import csv
import io
from typing import Any

from sqlalchemy import func, or_

from app.db import TenantRepo
from app.models import CommentDraft, CommentLog
from app.services import factcheck

# источник последней версии → чей текст ушёл (FINAL_SOURCES)
_FINAL = {"model": "model", "rewrite": "edited", "owner": "owner"}


async def record_draft(
    db,
    entry: CommentLog,
    *,
    source: str,
    text: str,
    instruction: str | None = None,
    provider: str | None = None,
    model: str | None = None,
    tokens: int = 0,
) -> CommentDraft:
    """Записать новую версию черновика строки `entry` (без коммита).

    `model` — первый текст модели: он же `original_draft`, если тот ещё
    пуст. Остальные — правки: `edits_count` растёт на одну."""
    repo = TenantRepo(db, entry.user_id)
    last = await db.scalar(
        repo.query(CommentDraft)
        .with_only_columns(func.max(CommentDraft.n))
        .where(CommentDraft.entry_id == entry.id)
    )
    draft = CommentDraft(
        user_id=entry.user_id,
        entry_id=entry.id,
        n=int(last or 0) + 1,
        source=source,
        instruction=instruction,
        text=text,
        provider=provider,
        model=model,
        tokens=max(0, int(tokens or 0)),
    )
    db.add(draft)
    if source == "model":
        if entry.original_draft is None:
            entry.original_draft = text
    else:
        entry.edits_count = (entry.edits_count or 0) + 1
    return draft


async def final_source(db, entry: CommentLog) -> str:
    """Чей текст уходит: по источнику последней версии. Строка без версий
    (записана до 15.28) — по числу правок."""
    repo = TenantRepo(db, entry.user_id)
    last = await db.scalar(
        repo.query(CommentDraft)
        .with_only_columns(CommentDraft.source)
        .where(CommentDraft.entry_id == entry.id)
        .order_by(CommentDraft.n.desc())
        .limit(1)
    )
    if last is None:
        return "edited" if entry.edits_count else "model"
    return _FINAL.get(last, "model")


async def drafts_of(db, user_id: int, entry_ids: list[int]) -> dict[int, list]:
    """Версии нескольких строк журнала по порядку: {entry_id: [CommentDraft]}."""
    if not entry_ids:
        return {}
    repo = TenantRepo(db, user_id)
    rows = await db.scalars(
        repo.query(CommentDraft)
        .where(CommentDraft.entry_id.in_(entry_ids))
        .order_by(CommentDraft.entry_id, CommentDraft.n)
    )
    found: dict[int, list] = {}
    for row in rows:
        found.setdefault(row.entry_id, []).append(row)
    return found


# --------------------------------------------------------------------------
# Разбор ошибок (15.30): «Правленые» и CSV
# --------------------------------------------------------------------------


def edited_clause():
    """Строка «правленая»: принята хоть одна правка или ушёл не черновик
    модели (строки до 15.28 знают только итог)."""
    return or_(
        CommentLog.edits_count > 0,
        CommentLog.final_source.in_(("edited", "owner")),
    )


CSV_HEADER = (
    "Дата поста",
    "Канал",
    "Ссылка на пост",
    "Текст поста",
    "Решение фильтра",
    "Проверка фактов",
    "Черновик модели",
    "Указания",
    "Число правок",
    "Итоговый текст",
    "Источник итога",
    "Статус",
    "Модель",
    "Токены",
    "Задержка, мс",
)
# Собеседник (15.38): вместо поста — группа, автор, его сообщение и беседа.
CHAT_CSV_HEADER = (
    "Дата сообщения",
    "Группа",
    "Автор",
    "Ссылка на сообщение",
    "Сообщение",
    "Контекст",
    *CSV_HEADER[4:],
)
FINAL_SOURCE_LABELS = {
    "model": "черновик модели",
    "edited": "правка моделью",
    "owner": "ваш текст",
}
STATUS_LABELS = {
    "skipped": "пропущен",
    "awaiting": "ждёт подтверждения",
    "sent": "отправлен",
    "replaced": "заменён",
    "not_replaced": "не заменён",
    "rejected": "отклонён",
    "error": "ошибка",
    "expired": "устарел",
}
# Знаки, с которых Excel и LibreOffice начинают формулу (OWASP CSV injection).
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def csv_cell(value: Any) -> str:
    """Ячейка без формулы: текст из Telegram и модели — чужой ввод."""
    if value is None:
        return ""
    text = str(value)
    if text.startswith(_FORMULA_START):
        return "'" + text
    return text


def _verdict(row: CommentLog) -> str:
    if not row.precheck_verdict:
        return ""
    if row.precheck_probability is None:
        return row.precheck_verdict
    probability = f"{row.precheck_probability:.2f}".replace(".", ",")
    return f"{row.precheck_verdict} ({probability})"


def _factcheck(row: CommentLog) -> str:
    report = factcheck.report(row.factcheck_json)
    if report is None:
        return ""
    if not report.get("ok"):
        return f"не выполнена: {report.get('reason') or ''}".strip()
    items = report.get("items") or []
    if not items:
        return "проверяемых утверждений нет"
    return "; ".join(f"{item['word']}: {item['claim']}" for item in items)


def _final_text(row: CommentLog) -> str | None:
    if row.sent_text is not None:
        return row.sent_text
    # строки до 15.28: ушедший текст лежит в `comment_text`
    if row.status in ("sent", "replaced"):
        return row.comment_text
    return None


def journal_csv(
    rows: list[CommentLog], versions: dict[int, list], *, chat: bool = False
) -> bytes:
    """Журнал источника для Excel: UTF-8 с BOM, разделитель `;`. `chat` —
    журнал Собеседника (15.38): колонки группы, автора, сообщения, беседы."""
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";", lineterminator="\r\n")
    writer.writerow(CHAT_CSV_HEADER if chat else CSV_HEADER)
    for row in rows:
        instructions = [
            d.instruction for d in versions.get(row.id, []) if d.instruction
        ]
        head = [
            csv_cell(row.post_date.isoformat() if row.post_date else ""),
            csv_cell(row.chat_title),
        ]
        if chat:
            head += [
                csv_cell(row.reply_to_sender_name),
                csv_cell(row.post_url),
                csv_cell(row.reply_to_text),
                csv_cell(row.chat_context),
            ]
        else:
            head += [
                csv_cell(row.post_url),
                csv_cell(row.post_text or row.reply_to_text),
            ]
        writer.writerow(
            [
                *head,
                csv_cell(_verdict(row)),
                csv_cell(_factcheck(row)),
                csv_cell(row.original_draft),
                csv_cell(" | ".join(instructions)),
                str(row.edits_count or 0),
                csv_cell(_final_text(row)),
                csv_cell(FINAL_SOURCE_LABELS.get(row.final_source or "", "")),
                csv_cell(STATUS_LABELS.get(row.status, row.status)),
                csv_cell(row.model),
                str(row.tokens or 0),
                "" if row.latency_ms is None else str(row.latency_ms),
            ]
        )
    return ("﻿" + out.getvalue()).encode("utf-8")
