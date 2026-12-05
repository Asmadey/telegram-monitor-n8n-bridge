"""Ответы на ответы Комментатора: задача очереди `comment_reply` (15.10).

Слушатель (15.7) ставит задачу, когда человек в группе обсуждения ПРЯМО
отвечает нашему сообщению — корневому комментарию под постом или нашему
ответу в той же ветке, и реплика прошла отсев (не бот, не канал, не мы, с
текстом, моложе 15 минут, потолки ветки не выбраны). Здесь — то же, что у
комментария (15.8), по решениям владельца (`docs/PLAN.md`, раздел 19):

1. **Заслоны:** ответы у источника включены, источник не на паузе, реплика
   свежая, потолки ветки (1 человеку / 3 в ветке — ещё раз, уже под замком
   исполнения), суточный лимит — ОБЩИЙ с комментариями.
2. **Автор** получает суть поста, наши сообщения в ветке, то, на что
   ответили, и реплику человека; промпт — `replies_prompt` источника или
   шаблон по умолчанию, платформенные правила — всегда последними. Может
   отказаться (`skip`) — строка `skipped` с причиной.
3. **Режим источника:** «Авто» — после задержки «от–до» ответ уходит
   `send_message(<группа>, текст, reply_to=<сообщение человека>)` через шлюз
   и слой исходящих действий 15.4 (пауза, FloodWait, лимит, запреты в тексте,
   PEER_FLOOD); «С подтверждением» — `awaiting` и сообщение в бот с теми же
   тремя кнопками (15.9), с цитатой реплики.

Строка журнала — `kind='reply'`, `parent_id` = корень ветки. Ключ «на это
сообщение уже отвечали» держит база (ревизия 0027).
"""

from __future__ import annotations

import datetime
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.db import TenantRepo
from app.models import (
    CommenterSettings,
    CommentLog,
    Integration,
    Monitor,
    MonitorChannel,
)
from app.services import factcheck, outbound
from app.services.alerts import alert_owner
from app.services.commenter_listener import (
    ACTION_COMMENTER,
    FRESH_FOR,
    reply_cap_reason,
)
from app.services.commenter_pipeline import (
    AUTHOR_TIMEOUT,
    DEFER_GRACE,
    EVENT_PAUSED,
    EVENT_REPLY_AWAITING,
    EVENT_REPLY_ERROR,
    EVENT_REPLY_SENT,
    EVENT_REPLY_SKIPPED,
    SCENARIO,
    STAGE_PUBLISH,
    AuthorFailure,
    Step,
    _reason,
    compose,
    notify_approval,
    reply_system_prompt,
    resolve_writer,
)
from app.services.content_guard import keep_labels
from app.services.drafts import record_draft
from app.services.integrations import integration_secrets
from app.services.journal import add_log
from app.services.llm import _add_tokens

logger = logging.getLogger(__name__)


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


async def _first(db, stmt):
    return (await db.scalars(stmt.limit(1))).first()


@dataclass
class _ReplyRun:
    db: Any
    user_id: int
    payload: dict
    telegram: Any
    llm_caller: Any
    now: datetime.datetime
    root: CommentLog
    replied: CommentLog
    source: Monitor
    channel: MonitorChannel | None
    settings: CommenterSettings
    integration: Integration | None
    reply_date: datetime.datetime
    entry: CommentLog | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return self.payload.get("text") or ""

    @property
    def sender_id(self) -> int:
        return int(self.payload.get("reply_to_sender_id") or 0)

    @property
    def title(self) -> str:
        if self.channel is not None:
            return self.channel.chat_title or self.channel.chat_target
        return self.root.chat_title or str(self.root.chat_id)

    @property
    def username(self) -> str | None:
        return self.channel.chat_username if self.channel is not None else None


class ReplyPipeline:
    """Конвейер `comment_reply`. Зависимости — атрибуты: тест их подменяет."""

    def __init__(
        self,
        *,
        alert=alert_owner,
        notify: Callable[[Any, CommentLog], Awaitable[None]] = notify_approval,
        author_timeout: float = AUTHOR_TIMEOUT,
        rng=None,
    ):
        self.alert = alert
        self.notify = notify
        self.author_timeout = author_timeout
        self.rng = rng

    async def run(
        self,
        db,
        user_id: int,
        payload: dict,
        *,
        telegram,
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
            # «Выключено — ничего не происходит»: без отправки и без новой
            # строки; уже заявленная получает причину
            logger.info(
                "Комментатор: на реплику %s не отвечаем — %s",
                payload.get("reply_to_message_id"),
                problem,
            )
            if entry is not None and entry.sent_at is None:
                entry.status = "skipped"
                entry.skip_reason = f"не отправлен: {problem}"
                await db.commit()
            return Step()
        root, replied, source, channel, settings, integration = loaded
        reply_date = _when(payload.get("reply_date"))
        if reply_date is None:
            raise ValueError("в задаче comment_reply нет даты реплики")
        run = _ReplyRun(
            db=db,
            user_id=user_id,
            payload=dict(payload),
            telegram=telegram,
            llm_caller=llm_caller,
            now=_utcnow(),
            root=root,
            replied=replied,
            source=source,
            channel=channel,
            settings=settings,
            integration=integration,
            reply_date=reply_date,
            entry=entry,
            notes=list(payload.get("notes") or []),
        )
        stage = payload.get("stage")
        if stage is None:
            return await self._start(run)
        if entry is None:
            logger.warning("Комментатор: строка ответа исчезла, шаг %s", stage)
            return Step()
        if stage == STAGE_PUBLISH:
            return await self._publish(run)
        raise ValueError(f"неизвестный шаг ответа Комментатора: {stage}")

    async def _load(self, db, user_id: int, payload: dict):
        repo = TenantRepo(db, user_id)
        root = await _first(
            db,
            repo.query(CommentLog).where(
                CommentLog.id == payload.get("root_id"), CommentLog.kind == "comment"
            ),
        )
        if root is None or root.monitor_id is None:
            return None, "комментарий ветки удалён"
        source = await _first(
            db, repo.query(Monitor).where(Monitor.id == root.monitor_id)
        )
        if source is None:
            return None, "источник удалён"
        if source.action_kind != ACTION_COMMENTER:
            return None, "источник не Комментатор"
        if not source.is_active:
            return None, "источник выключен"
        settings = await _first(
            db,
            repo.query(CommenterSettings).where(
                CommenterSettings.monitor_id == source.id
            ),
        )
        if settings is None:
            return None, "у источника нет настроек Комментатора"
        if not settings.replies_enabled:
            return None, "ответы на ответы у источника выключены"
        replied = root
        if payload.get("replied_id") not in (None, root.id):
            replied = (
                await _first(
                    db,
                    repo.query(CommentLog).where(
                        CommentLog.id == payload.get("replied_id")
                    ),
                )
            ) or root
        channel = None
        if root.channel_id is not None:
            channel = await _first(
                db,
                repo.query(MonitorChannel).where(MonitorChannel.id == root.channel_id),
            )
        integration = await _first(db, repo.query(Integration))
        return (root, replied, source, channel, settings, integration), ""

    # ------------------------------------------------------------------
    # Первый шаг
    # ------------------------------------------------------------------

    async def _start(self, run: _ReplyRun) -> Step:
        settings = run.settings
        if outbound.is_paused(settings, run.now):
            until = _aware(settings.paused_until)
            await self._log(
                run,
                EVENT_PAUSED,
                f"Аккаунт на паузе до {until:%d.%m %H:%M} UTC"
                + (f" ({settings.pause_reason})" if settings.pause_reason else "")
                + " — на реплику не отвечаем",
                "SKIPPED",
            )
            return Step()
        if run.now - run.reply_date > FRESH_FOR:
            return await self._skip_new(run, "реплика устарела")
        cap = await reply_cap_reason(run.db, run.user_id, run.root.id, run.sender_id)
        if cap is not None:
            return await self._skip_new(run, cap)
        left = await outbound.daily_quota_left(
            run.db,
            user_id=run.user_id,
            monitor_id=run.source.id,
            limit=settings.daily_limit,
            now=run.now,
        )
        if left <= 0:
            return await self._skip_new(
                run, f"суточный лимит {settings.daily_limit} сообщений исчерпан"
            )

        secrets = integration_secrets(run.integration) if run.integration else {}
        writer, problem = resolve_writer(
            run.integration, settings, secrets, run.llm_caller
        )
        entry = await self._claim(
            run,
            status="awaiting",
            provider=writer.provider if writer else None,
            model=writer.model if writer else None,
        )
        if entry is None:
            logger.info("Комментатор: на реплику уже отвечали")
            return Step()
        if writer is None:
            return await self._fail(run, problem)
        if writer.note:
            run.notes.append(writer.note)

        # Пакет источников корня ветки (15.20): без нового поиска, с тем же
        # тумблером ссылок. Нет пакета — ответ как до проверки фактов.
        links = factcheck.send_links(run.root.factcheck_json, settings)
        content = await self._content(run)
        if links is not None:
            package = factcheck.Evidence.from_json(run.root.factcheck_json)
            assert package is not None
            content.update(factcheck.author_content(package))
            content["вердикты по посту"] = package.verdicts
        try:
            draft = await compose(
                writer.caller,
                provider=writer.provider,
                model=writer.model,
                system=reply_system_prompt(
                    settings.replies_prompt,
                    links=None if links is None else bool(links),
                ),
                post="",
                channel_title=run.title,
                can_skip=True,
                timeout=self.author_timeout,
                content=content,
            )
        except AuthorFailure as failure:
            await self._tokens(run, failure.tokens)
            return await self._fail(run, f"автор не написал ответ: {failure.reason}")
        await self._tokens(run, draft.tokens)
        if draft.warning:
            run.notes.append(draft.warning)
        if draft.skip:
            return await self._skip(run, f"Пропущен автором: {draft.reason}")
        comment = draft.comment if links is None else keep_labels(draft.comment, links)
        if not comment:
            return await self._fail(
                run, "автор не написал ответ: в тексте одни метки источников"
            )
        entry.comment_text = comment
        # версия 1 истории черновиков (15.28) — как у комментария
        await record_draft(
            run.db,
            entry,
            source="model",
            text=comment,
            provider=writer.provider,
            model=writer.model,
            tokens=draft.tokens,
        )
        await run.db.commit()
        if settings.mode != "auto":
            return await self._await_approval(run)
        delay = outbound.pick_delay(settings, rng=self.rng)
        if delay <= 0:
            return await self._publish(run)
        until = run.now + datetime.timedelta(seconds=delay)
        deadline = max(run.reply_date + FRESH_FOR, until + DEFER_GRACE)
        return Step(
            defer_until=until,
            payload={
                **run.payload,
                "entry_id": entry.id,
                "stage": STAGE_PUBLISH,
                "deadline": deadline.isoformat(),
                "notes": run.notes,
            },
        )

    async def _claim(self, run: _ReplyRun, *, status: str, **fields):
        root = run.root
        entry = await outbound.claim_post(
            run.db,
            user_id=run.user_id,
            monitor_id=run.source.id,
            chat_id=root.chat_id,
            post_id=root.post_id,
            status=status,
            kind="reply",
            parent_id=root.id,
            channel_id=root.channel_id,
            chat_title=root.chat_title,
            channel_url=root.channel_url,
            post_url=root.post_url,
            post_date=root.post_date,
            post_summary=root.post_summary,
            mode=run.settings.mode,
            discussion_chat_id=int(run.payload["discussion_chat_id"]),
            reply_to_message_id=int(run.payload["reply_to_message_id"]),
            reply_to_sender_id=run.sender_id,
            reply_to_text=run.text,
            **fields,
        )
        run.entry = entry
        return entry

    async def _content(self, run: _ReplyRun) -> dict:
        """Что видит автор: суть поста, наши сообщения в ветке по порядку,
        на что ответил человек, и его реплика."""
        ours = [run.root.comment_text or run.root.placeholder_text or ""]
        for row in await run.db.scalars(
            TenantRepo(run.db, run.user_id)
            .query(CommentLog)
            .where(
                CommentLog.kind == "reply",
                CommentLog.parent_id == run.root.id,
                CommentLog.status.in_(outbound.OUT_STATUSES),
            )
            .order_by(CommentLog.id)
        ):
            ours.append(row.comment_text or "")
        replied = run.replied.comment_text or run.replied.placeholder_text or ""
        return {
            "канал": run.title,
            "суть поста": run.root.post_summary or "",
            "наши сообщения в ветке": [text for text in ours if text],
            "наше сообщение, на которое ответили": replied,
            "ответ собеседника": run.text,
        }

    async def _tokens(self, run: _ReplyRun, tokens: int) -> None:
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
            chat_id=run.root.chat_id,
            chat_title=run.title,
        )
        await run.db.commit()

    # ------------------------------------------------------------------
    # Отправка
    # ------------------------------------------------------------------

    async def _publish(self, run: _ReplyRun) -> Step:
        entry = run.entry
        assert entry is not None
        if run.payload.get("stage") is not None:
            deadline = _when(run.payload.get("deadline")) or (
                run.reply_date + FRESH_FOR
            )
            if run.now > deadline:
                return await self._skip(
                    run, "реплика устарела, пока выдерживалась пауза"
                )
        try:
            client = await run.telegram.client_for(run.db, run.user_id)
        except Exception as exc:  # noqa: BLE001 — исход записывается
            return await self._fail(run, f"нет связи с Telegram: {_reason(exc)}")
        if client is None:
            return await self._fail(run, "Telegram-аккаунт не подключён")
        result = await outbound.publish_reply(
            run.db,
            run.telegram,
            client,
            settings=run.settings,
            entry=entry,
            text=entry.comment_text or "",
            channel_username=run.username,
            alert=self.alert,
            allowed_links=factcheck.send_links(run.root.factcheck_json, run.settings),
        )
        if result.ok:
            await self._finish(run)
            await self._log(run, EVENT_REPLY_SENT, "Ответ опубликован", "SENT")
            return Step()
        if result.refusal == outbound.FLOOD_WAIT and result.retry_after:
            return Step(
                defer_until=result.retry_after,
                payload={
                    **run.payload,
                    "entry_id": entry.id,
                    "stage": STAGE_PUBLISH,
                    "deadline": run.payload.get("deadline")
                    or (run.reply_date + FRESH_FOR).isoformat(),
                    "notes": run.notes,
                },
            )
        if result.refusal == outbound.DUPLICATE:
            return Step()
        await self._finish(run)
        if result.refusal == outbound.PAUSED:
            await self._log(run, EVENT_PAUSED, result.reason, "SKIPPED")
        elif result.refusal in (outbound.QUOTA, outbound.FORBIDDEN_CONTENT):
            await self._log(
                run,
                EVENT_REPLY_SKIPPED,
                f"Ответ не отправлен: {result.reason}",
                "SKIPPED",
            )
        else:
            await self._log(
                run,
                EVENT_REPLY_ERROR,
                f"Ошибка отправки ответа: {result.reason}",
                "ERROR",
            )
        return Step()

    # ------------------------------------------------------------------
    # Исходы
    # ------------------------------------------------------------------

    async def _skip_new(self, run: _ReplyRun, reason: str) -> Step:
        """Пропуск до автора: строка сразу `skipped` — она же ключ «на эту
        реплику решение принято»."""
        if await self._claim(run, status="skipped", skip_reason=reason):
            await self._log(run, EVENT_REPLY_SKIPPED, f"Пропущен: {reason}", "SKIPPED")
        return Step()

    async def _skip(self, run: _ReplyRun, reason: str) -> Step:
        entry = run.entry
        assert entry is not None
        entry.status = "skipped"
        entry.skip_reason = reason
        await self._finish(run)
        await self._log(run, EVENT_REPLY_SKIPPED, reason, "SKIPPED")
        return Step()

    async def _fail(self, run: _ReplyRun, reason: str) -> Step:
        entry = run.entry
        assert entry is not None
        entry.status = "error"
        entry.error = reason
        await self._finish(run)
        await self._log(run, EVENT_REPLY_ERROR, f"Ошибка: {reason}", "ERROR")
        return Step()

    async def _await_approval(self, run: _ReplyRun) -> Step:
        entry = run.entry
        assert entry is not None
        entry.status = "awaiting"
        await self._finish(run)
        try:
            await self.notify(run.db, entry)
        except Exception as exc:  # noqa: BLE001 — строка ждёт и без сообщения
            logger.warning("сообщение подтверждения ответа не ушло: %s", _reason(exc))
        await self._log(run, EVENT_REPLY_AWAITING, "Ответ ждёт подтверждения", "INFO")
        return Step()

    async def _finish(self, run: _ReplyRun) -> None:
        entry = run.entry
        if entry is not None and run.notes:
            notes = "; ".join(dict.fromkeys(run.notes))
            entry.error = f"{entry.error}; {notes}" if entry.error else notes
        await run.db.commit()

    async def _log(self, run: _ReplyRun, event: str, what: str, status: str) -> None:
        entry = run.entry
        parts = [what, f"Источник «{run.source.title}», канал «{run.title}»"]
        if run.root.post_url:
            parts.append(f"Пост: {run.root.post_url}")
        if entry is not None and entry.comment_url:
            parts.append(f"Ответ: {entry.comment_url}")
        await add_log(
            run.db,
            run.user_id,
            event,
            ". ".join(parts),
            status=status,
            chat_id=run.root.chat_id,
            chat_title=run.title,
            scenario=SCENARIO,
        )
