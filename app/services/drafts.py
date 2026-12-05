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

from sqlalchemy import func

from app.db import TenantRepo
from app.models import CommentDraft, CommentLog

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
