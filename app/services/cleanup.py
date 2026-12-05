"""Автоочистка базы (К2) — порт server.py:484.

Удаляет устаревшие журналы, сохранённые посты и карточки ленты. Отличий от
монолита два, и оба обязательны в мульти-тенанте.

1. Удаление ограничено одним пользователем. В оригинале это три `DELETE ...
   WHERE timestamp < ?` без user_id: запуск очистки одним клиентом стирал
   данные всех сразу.

2. Срок хранения — настройка тенанта, а не сервиса. Это выбор владельца
   данных, и он же обязательный элемент политики хранения для публичного
   сервиса.

Дедупликационные ключи сохраняются: очистка истории не делает прочитанный
пост новым. Незавершённый анализ и доставка остаются доступными для повтора.
"""

import datetime

from sqlalchemy import delete, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import TenantRepo, deleted_count
from app.models import CommentDraft, CommentLog, FeedItem, Job, LogEntry, SentMessage


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


async def purge_older_than(
    db: AsyncSession, user_id: int, days: int, *, now: datetime.datetime | None = None
) -> dict[str, int]:
    """Удалить данные пользователя старше `days` дней; вернуть счётчики."""
    cutoff = (now or _utcnow()) - datetime.timedelta(days=days)
    removed: dict[str, int] = {}
    repo = TenantRepo(db, user_id)
    for name, model, column in (
        ("logs", LogEntry, LogEntry.timestamp),
        ("feed", FeedItem, FeedItem.created_at),
    ):
        stmt = delete(model).where(
            model.id.in_(repo.query(model).with_only_columns(model.id)), column < cutoff
        )
        if model is FeedItem:
            stmt = stmt.where(
                or_(
                    FeedItem.delivery_status.is_(None),
                    FeedItem.delivery_status == "SUCCESS",
                )
            )
        result = await db.execute(stmt)
        removed[name] = deleted_count(result)
    result = await db.execute(
        update(SentMessage)
        .where(
            SentMessage.id.in_(
                repo.query(SentMessage).with_only_columns(SentMessage.id)
            ),
            SentMessage.sent_at < cutoff,
            SentMessage.processed.is_(True),
            or_(SentMessage.text.is_not(None), SentMessage.sender.is_not(None)),
        )
        .values(text=None, sender=None, reactions_json="[]", post_url=None)
    )
    removed["messages"] = deleted_count(result)
    # Журнал Комментатора — по образцу `sent_messages`: строка остаётся, потому
    # что она и есть ключ «под этим постом уже писали» (частичный уникальный
    # индекс). Удалить её — разрешить второй комментарий. Стареет текст.
    # Ждущий одобрения не трогается: его ещё читает человек.
    result = await db.execute(
        update(CommentLog)
        .where(
            CommentLog.id.in_(repo.query(CommentLog).with_only_columns(CommentLog.id)),
            CommentLog.created_at < cutoff,
            CommentLog.status != "awaiting",
            or_(
                CommentLog.post_summary.is_not(None),
                CommentLog.comment_text.is_not(None),
                CommentLog.placeholder_text.is_not(None),
                CommentLog.skip_reason.is_not(None),
                CommentLog.error.is_not(None),
                CommentLog.post_text.is_not(None),
                CommentLog.original_draft.is_not(None),
                CommentLog.sent_text.is_not(None),
            ),
        )
        .values(
            post_summary=None,
            comment_text=None,
            placeholder_text=None,
            skip_reason=None,
            error=None,
            post_text=None,
            original_draft=None,
            sent_text=None,
        )
    )
    removed["comments"] = deleted_count(result)
    # Версии черновиков (15.28) ключом ничего не держат — стареют целиком:
    # текст, указание владельца. Версии ждущего одобрения не трогаются.
    awaiting = (
        repo.query(CommentLog)
        .with_only_columns(CommentLog.id)
        .where(CommentLog.status == "awaiting")
    )
    await db.execute(
        delete(CommentDraft).where(
            CommentDraft.id.in_(
                repo.query(CommentDraft).with_only_columns(CommentDraft.id)
            ),
            CommentDraft.created_at < cutoff,
            CommentDraft.entry_id.not_in(awaiting),
        )
    )
    await db.execute(
        delete(Job).where(
            Job.id.in_(repo.query(Job).with_only_columns(Job.id)),
            Job.kind == "process_batch",
            Job.status == "done",
            Job.finished_at < cutoff,
        )
    )
    await db.commit()
    return removed
