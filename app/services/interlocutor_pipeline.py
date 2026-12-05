"""Конвейер Собеседника: задача очереди `interlocutor_message` (задача 15.37).

Слушатель (15.36) ставит задачу на сообщение участника группы, прошедшее
дешёвый отсев. Здесь — схема владельца (`docs/PLAN.md`, раздел 19,
«Собеседник»), собранная из механики Комментатора, а не её копия:

1. **Фильтр** (15.35): в режиме «Модель» d1.2-ultra видит state с контекстом
   чата, сообщением, на которое ответили, и самим сообщением. Не подходит —
   молчим. Модель не ответила или нет ключа — тоже молчим (fail-closed),
   пометка в журнале. «Ключевые слова» уже отсеял слушатель (здесь — ещё раз:
   конфиг могли поменять, пока задача ждала).
2. **Лимиты** — до автора (токены не тратятся) и ещё раз перед отправкой:
   пауза чата (`chat_cooldown_minutes`), пауза человека
   (`person_cooldown_hours`), суточный лимит — общий слой 15.4.
3. **Автор** с контекстом: модель источника (выбор провайдера — 15.14),
   промпт с пресетами («Помогающий эксперт» — умолчание), проверка фактов по
   тумблеру (15.20); платформенная часть — последней.
4. **Режим**: «С подтверждением» (умолчание) — `awaiting` и бот с цитатой
   человека и контекстом (15.9: «Изменить», «=», «Отклонить», устаревание —
   общая механика); «Авто» — задержка и `send_reply(reply_to=<сообщение
   человека>)` через слой 15.4.

**Хранение (решение владельца).** Строка журнала `kind='chat'` — одна на
сообщение у источника (частичный уникальный индекс 15.34). Текст сообщения и
контекст пишутся в неё, только когда сообщение дошло до автора (ответ ждёт
подтверждения или ушёл); у отсеянного фильтром и лимитом — автор, время и
причина. Автор отказался или упал — текст стирается: ответа нет и не будет.
"""

from __future__ import annotations

import datetime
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
from app.services.commenter_listener import FRESH_FOR
from app.services.commenter_pipeline import (
    AUTHOR_TIMEOUT,
    DEFER_GRACE,
    PLATFORM_RULES,
    STAGE_PUBLISH,
    AuthorFailure,
    Draft,
    Step,
    _labelled,
    compose,
    factcheck_rules,
    notify_approval,
    notify_draft_failed,
    resolve_writer,
    writer_schema,
)
from app.services.commenter_prompts import (
    DEFAULT_INTERLOCUTOR_FACTCHECK_PROMPT,
    DEFAULT_INTERLOCUTOR_PROMPT,
)
from app.services.decisions import DECISIONS_MODEL
from app.services.drafts import record_draft
from app.services.integrations import integration_secrets
from app.services.interlocutor import (
    ACTION_INTERLOCUTOR,
    COMMENT_KIND_CHAT,
    EVENT_AWAITING,
    EVENT_ERROR,
    EVENT_FILTER_FAILED,
    EVENT_PAUSED,
    EVENT_SENT,
    EVENT_SKIPPED,
    EVENT_SKIPPED_FILTER,
    EVENT_SKIPPED_LIMIT,
    EVENT_SKIPPED_MODEL,
    FILTER_FAIL_OPEN,
    MESSAGE_KEPT,
    SCENARIO,
    ChatLine,
    build_state,
    context_block,
    format_line,
    limit_reason,
    message_link,
)
from app.services.journal import add_log
from app.services.llm import _add_tokens

logger = logging.getLogger(__name__)

CONTRACT_CHAT = (
    "Ответ — только JSON-объект, без обёртки и текста вокруг:\n"
    '{"skip": false, "reason": "", "comment": "<текст ответа участнику>", '
    '"summary": "<суть вопроса одной фразой>"}\n'
    "Если отвечать не стоит (вопрос уже решён, флуд, провокация, отвечать "
    'нечего), ответь {"skip": true, "reason": "<почему, коротко>", '
    '"comment": "", "summary": "<суть сообщения одной фразой>"}.'
)
CONTRACT_CHAT_FACTCHECK = (
    "Если отвечать не стоит, ответь skip: true, причину — в reason, comment — "
    "пустой.\n"
    "Ответ — только JSON-объект, без обёртки и текста вокруг:\n"
    '{"skip": false, "reason": "", "verdicts": [{"claim": "<утверждение>", '
    '"verdict": "confirmed|refuted|partly|no_data", "sources": [1], "note": '
    '"<почему, коротко>"}], "comment": "<текст ответа участнику>", "summary": '
    '"<суть вопроса одной фразой>"}'
)
NOTE_NO_KEY = "фильтр не сработал: нет ключа OpenRouter — молчим"


def chat_system_prompt(
    user_prompt: str | None, *, factcheck_prompt: str | None = None, links=None
) -> str:
    """Системный промпт автора Собеседника: стиль (пресет или свой) →
    платформенные правила → контракт. `links` не None — с источниками."""
    if links is None:
        head = (user_prompt or "").strip() or DEFAULT_INTERLOCUTOR_PROMPT
        return f"{head}\n\n{PLATFORM_RULES}\n\n{CONTRACT_CHAT}"
    head = (factcheck_prompt or "").strip() or DEFAULT_INTERLOCUTOR_FACTCHECK_PROMPT
    return (
        f"{head}\n\n{factcheck_rules(links=bool(links))}\n\n{CONTRACT_CHAT_FACTCHECK}"
    )


def author_content(
    title: str,
    message: ChatLine,
    context: list[ChatLine],
    replied: ChatLine | None,
) -> dict[str, Any]:
    """Что видит автор: группа, беседа, на что ответили, сообщение."""
    return {
        "группа": title,
        "контекст чата": [format_line(line) for line in context],
        "сообщение, на которое ответили": format_line(replied) if replied else "",
        "сообщение участника": format_line(message, MESSAGE_KEPT),
    }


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
class _Talk:
    db: Any
    user_id: int
    payload: dict
    telegram: Any
    llm_caller: Any
    now: datetime.datetime
    source: Monitor
    channel: MonitorChannel
    settings: CommenterSettings
    integration: Integration | None
    message: ChatLine
    context: list[ChatLine]
    replied: ChatLine | None
    entry: CommentLog | None = None
    notes: list[str] = field(default_factory=list)
    secrets: dict[str, str] | None = None
    # решение фильтра — в строку, когда она появится
    verdict: dict[str, Any] = field(default_factory=dict)

    @property
    def chat_id(self) -> int:
        return int(self.payload.get("chat_id") or self.channel.chat_id or 0)

    @property
    def group_chat_id(self) -> int:
        return int(self.payload.get("group_chat_id") or self.chat_id)

    @property
    def title(self) -> str:
        return self.channel.chat_title or self.channel.chat_target

    @property
    def username(self) -> str | None:
        return self.channel.chat_username

    @property
    def date(self) -> datetime.datetime:
        return _aware(self.message.date) or self.now


class InterlocutorPipeline:
    """Конвейер `interlocutor_message`. Зависимости — атрибуты: тест их
    подменяет."""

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
        self.decisions = decisions
        self.alert = alert
        self.notify = notify
        self.notify_failed = notify_failed
        self.author_timeout = author_timeout
        self.rng = rng
        self.tavily_transport = None

    async def run(
        self, db, user_id: int, payload: dict, *, telegram, llm_caller=None
    ) -> Step:
        repo = TenantRepo(db, user_id)
        entry = None
        if payload.get("entry_id") is not None:
            entry = await _first(
                db, repo.query(CommentLog).where(CommentLog.id == payload["entry_id"])
            )
        loaded, problem = await self._load(db, user_id, payload)
        if loaded is None:
            logger.info("Собеседник: сообщение не отвечается — %s", problem)
            if entry is not None and entry.sent_at is None:
                entry.status = "skipped"
                entry.skip_reason = f"не отправлен: {problem}"
                await db.commit()
            return Step()
        source, channel, settings, integration = loaded
        message = ChatLine.from_json(payload.get("message"))
        if message is None:
            raise ValueError("в задаче interlocutor_message нет сообщения")
        context = [
            line
            for line in (
                ChatLine.from_json(item) for item in payload.get("context") or []
            )
            if line is not None
        ]
        talk = _Talk(
            db=db,
            user_id=user_id,
            payload=dict(payload),
            telegram=telegram,
            llm_caller=llm_caller,
            now=_utcnow(),
            source=source,
            channel=channel,
            settings=settings,
            integration=integration,
            message=message,
            context=context,
            replied=ChatLine.from_json(payload.get("replied")),
            entry=entry,
            notes=list(payload.get("notes") or []),
        )
        stage = payload.get("stage")
        if stage is None:
            return await self._start(talk)
        if entry is None:
            logger.warning("Собеседник: строка журнала задачи исчезла, шаг %s", stage)
            return Step()
        if stage == STAGE_PUBLISH:
            return await self._publish(talk)
        raise ValueError(f"неизвестный шаг конвейера Собеседника: {stage}")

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
        if source.action_kind != ACTION_INTERLOCUTOR:
            return None, "источник не Собеседник"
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
            return None, "группа удалена из источника"
        if not channel.is_active:
            return None, "группа выключена"
        settings = await _first(
            db,
            repo.query(CommenterSettings).where(
                CommenterSettings.monitor_id == source.id
            ),
        )
        if settings is None:
            return None, "у источника нет настроек"
        integration = await _first(db, repo.query(Integration))
        return (source, channel, settings, integration), ""

    # ------------------------------------------------------------------
    # Первый шаг: заслоны, фильтр, лимиты, автор
    # ------------------------------------------------------------------

    async def _start(self, talk: _Talk) -> Step:
        settings = talk.settings
        if outbound.is_paused(settings, talk.now):
            until = _aware(settings.paused_until)
            await self._log(
                talk,
                EVENT_PAUSED,
                f"Аккаунт на паузе до {until:%d.%m %H:%M} UTC"
                + (f" ({settings.pause_reason})" if settings.pause_reason else "")
                + " — сообщение не отвечается",
                "SKIPPED",
            )
            return Step()
        if talk.now - talk.date > FRESH_FOR:
            return await self._skip_new(talk, "сообщение устарело", EVENT_SKIPPED)
        config = post_filter.config_for(
            ACTION_INTERLOCUTOR, settings, talk.source.stop_words
        )
        miss = post_filter.keyword_miss(config, talk.message.text)
        if miss is not None:
            return await self._skip_new(talk, miss, EVENT_SKIPPED_FILTER)
        if config.mode == "model" and await self._filter_says_no(talk, config):
            return Step()
        cut = await self._limits(talk)
        if cut is not None:
            return await self._skip_new(talk, cut, EVENT_SKIPPED_LIMIT)

        writer, problem = resolve_writer(
            talk.integration, settings, self._secrets(talk), talk.llm_caller
        )
        if writer is not None and writer.note:
            talk.notes.append(writer.note)
        entry = await self._claim(
            talk,
            status="awaiting",
            provider=writer.provider if writer else None,
            model=writer.model if writer else None,
            # прошло фильтр и лимиты — дошло до автора: текст хранится
            reply_to_text=talk.message.text,
            chat_context=context_block(talk.context) or None,
            **talk.verdict,
        )
        if entry is None:
            logger.info("Собеседник: по сообщению %s решение уже есть", talk.message.id)
            return Step()
        if writer is None:
            return await self._fail(talk, problem, notify=True)
        try:
            draft = await self._compose(talk, writer)
        except AuthorFailure as failure:
            return await self._fail(
                talk, f"автор не написал ответ: {failure.reason}", notify=True
            )
        entry.post_summary = draft.summary or None
        if draft.skip:
            return await self._skip(talk, f"Пропущен автором: {draft.reason}")
        entry.comment_text = draft.comment
        # версия 1 истории черновиков (15.28)
        await record_draft(
            talk.db,
            entry,
            source="model",
            text=draft.comment,
            provider=writer.provider,
            model=writer.model,
            tokens=draft.tokens,
        )
        await talk.db.commit()
        if settings.mode != "auto":
            return await self._await_approval(talk)
        delay = outbound.pick_delay(settings, rng=self.rng)
        if delay <= 0:
            return await self._publish(talk)
        until = talk.now + datetime.timedelta(seconds=delay)
        deadline = max(talk.date + FRESH_FOR, until + DEFER_GRACE)
        return Step(
            defer_until=until,
            payload={
                **talk.payload,
                "entry_id": entry.id,
                "stage": STAGE_PUBLISH,
                "deadline": deadline.isoformat(),
                "notes": talk.notes,
            },
        )

    def _secrets(self, talk: _Talk) -> dict[str, str]:
        if talk.secrets is None:
            talk.secrets = (
                integration_secrets(talk.integration) if talk.integration else {}
            )
        return talk.secrets

    async def _filter_says_no(self, talk: _Talk, config) -> bool:
        """d1.2-ultra с контекстом. True — молчим (не подходит или сбой)."""
        key = (self._secrets(talk).get("openrouter_api_key") or "").strip()
        if not key:
            await self._skip_new(talk, NOTE_NO_KEY, EVENT_FILTER_FAILED)
            return True
        state = build_state(talk.message, talk.context, talk.replied)
        result = await post_filter.decide(
            config,
            state,
            api_key=key,
            base_url=talk.integration.openrouter_base_url if talk.integration else None,
            ask=self.decisions,
        )
        await self._usage(talk, result.tokens)
        talk.verdict = {
            "precheck_verdict": result.verdict,
            "precheck_probability": result.probability,
            "tokens": result.tokens or None,
        }
        if post_filter.lets_through(result, fail_open=FILTER_FAIL_OPEN):
            return False
        if result.passed is None:
            await self._skip_new(
                talk,
                f"фильтр не ответил — молчим ({result.reason_text})",
                EVENT_FILTER_FAILED,
                **talk.verdict,
            )
        else:
            await self._skip_new(
                talk,
                f"не подходит: {result.reason_text}",
                EVENT_SKIPPED_MODEL,
                provider="openrouter",
                model=DECISIONS_MODEL,
                **talk.verdict,
            )
        return True

    async def _limits(self, talk: _Talk) -> str | None:
        """Пауза чата, пауза человека, суточный лимит — или None."""
        settings = talk.settings
        reason = await limit_reason(
            talk.db,
            talk.user_id,
            chat_id=talk.chat_id,
            sender_id=talk.message.sender_id,
            chat_cooldown_minutes=int(settings.chat_cooldown_minutes or 0),
            person_cooldown_hours=int(settings.person_cooldown_hours or 0),
            now=talk.now,
            exclude_id=talk.entry.id if talk.entry is not None else None,
        )
        if reason is not None:
            return reason
        left = await outbound.daily_quota_left(
            talk.db,
            user_id=talk.user_id,
            monitor_id=talk.source.id,
            limit=settings.daily_limit,
            now=talk.now,
        )
        if left <= 0:
            return f"суточный лимит {settings.daily_limit} сообщений исчерпан"
        return None

    async def _compose(self, talk: _Talk, writer) -> Draft:
        settings = talk.settings
        content = author_content(talk.title, talk.message, talk.context, talk.replied)
        evidence = await self._evidence(talk, writer)
        links = None
        schema = None
        if evidence is not None and evidence.usable:
            links = factcheck.send_links(evidence.to_json(), settings) or {}
            content.update(factcheck.author_content(evidence))
            schema = writer_schema(can_skip=True, verdicts=True)
        try:
            draft = await compose(
                writer.caller,
                provider=writer.provider,
                model=writer.model,
                system=chat_system_prompt(
                    settings.writer_prompt,
                    factcheck_prompt=settings.factcheck_prompt,
                    links=links,
                ),
                post="",
                channel_title=talk.title,
                can_skip=True,
                timeout=self.author_timeout,
                content=content,
                schema=schema,
            )
        except AuthorFailure as failure:
            await self._tokens(talk, failure.tokens)
            raise
        await self._tokens(talk, draft.tokens)
        if draft.warning:
            talk.notes.append(draft.warning)
        if links is not None and not draft.skip:
            assert evidence is not None and talk.entry is not None
            data = evidence.to_json()
            data["verdicts"] = factcheck.normalize_verdicts(
                list(draft.verdicts), evidence
            )
            talk.entry.factcheck_json = data
            draft = replace(draft, comment=_labelled(draft.comment, evidence, settings))
            if not draft.comment:
                raise AuthorFailure("в ответе одни метки источников", draft.tokens)
        return draft

    async def _evidence(self, talk: _Talk, writer) -> factcheck.Evidence | None:
        """Пакет доказательств по сообщению — если тумблер включён (15.20).
        Сбой — пакет с причиной и пометка: ответ пишется без проверки."""
        entry = talk.entry
        if not talk.settings.factcheck_enabled or entry is None:
            return None
        if entry.factcheck_json is not None:
            return factcheck.Evidence.from_json(entry.factcheck_json)
        evidence = await factcheck.gather_evidence(
            post=talk.message.text,
            links=factcheck.post_links(talk.message.text),
            api_key=self._secrets(talk).get("tavily_api_key"),
            caller=writer.caller,
            provider=writer.provider,
            model=writer.model,
            max_claims=talk.settings.factcheck_max_claims,
            social=talk.settings.factcheck_social,
            transport=self.tavily_transport,
        )
        entry.factcheck_json = evidence.to_json()
        if evidence.reason is not None:
            talk.notes.append(f"Проверка фактов не выполнена: {evidence.reason_text}")
        await self._tokens(talk, evidence.tokens)
        await talk.db.commit()
        return evidence

    async def _usage(self, talk: _Talk, tokens: int) -> None:
        """Токены в учёт кабинета (строки ещё может не быть)."""
        if tokens <= 0:
            return
        await _add_tokens(
            talk.db,
            talk.user_id,
            tokens,
            now=talk.now,
            commit=False,
            source_public_id=talk.source.public_id,
            chat_id=talk.chat_id,
            chat_title=talk.title,
        )
        await talk.db.commit()

    async def _tokens(self, talk: _Talk, tokens: int) -> None:
        if tokens <= 0:
            return
        if talk.entry is not None:
            talk.entry.tokens = (talk.entry.tokens or 0) + tokens
        await self._usage(talk, tokens)

    async def _claim(self, talk: _Talk, *, status: str, **fields) -> CommentLog | None:
        username = talk.username
        entry = await outbound.claim_post(
            talk.db,
            user_id=talk.user_id,
            monitor_id=talk.source.id,
            chat_id=talk.chat_id,
            post_id=talk.message.id,
            status=status,
            kind=COMMENT_KIND_CHAT,
            channel_id=talk.channel.id,
            chat_title=talk.title,
            channel_url=f"https://t.me/{username}" if username else None,
            post_url=message_link(username, talk.message.id),
            post_date=talk.date,
            mode=talk.settings.mode,
            discussion_chat_id=talk.group_chat_id,
            reply_to_message_id=talk.message.id,
            reply_to_sender_id=talk.message.sender_id or None,
            reply_to_sender_name=talk.message.name,
            **fields,
        )
        talk.entry = entry
        return entry

    # ------------------------------------------------------------------
    # Отправка
    # ------------------------------------------------------------------

    async def _publish(self, talk: _Talk) -> Step:
        entry = talk.entry
        assert entry is not None
        if talk.payload.get("stage") is not None:
            deadline = _when(talk.payload.get("deadline")) or (talk.date + FRESH_FOR)
            if talk.now > deadline:
                return await self._skip(
                    talk, "сообщение устарело, пока выдерживалась пауза"
                )
        cut = await self._limits(talk)
        if cut is not None:
            return await self._skip(talk, cut, event=EVENT_SKIPPED_LIMIT)
        try:
            client = await talk.telegram.client_for(talk.db, talk.user_id)
        except Exception as exc:  # noqa: BLE001 — исход записывается
            return await self._fail(talk, f"нет связи с Telegram: {type(exc).__name__}")
        if client is None:
            return await self._fail(talk, "Telegram-аккаунт не подключён")
        result = await outbound.publish_reply(
            talk.db,
            talk.telegram,
            client,
            settings=talk.settings,
            entry=entry,
            text=entry.comment_text or "",
            channel_username=talk.username,
            alert=self.alert,
            allowed_links=factcheck.send_links(entry.factcheck_json, talk.settings),
        )
        if result.ok:
            await self._finish(talk)
            await self._log(talk, EVENT_SENT, "Ответ отправлен", "SENT")
            return Step()
        if result.refusal == outbound.FLOOD_WAIT and result.retry_after:
            return Step(
                defer_until=result.retry_after,
                payload={
                    **talk.payload,
                    "entry_id": entry.id,
                    "stage": STAGE_PUBLISH,
                    "deadline": talk.payload.get("deadline")
                    or (talk.date + FRESH_FOR).isoformat(),
                    "notes": talk.notes,
                },
            )
        if result.refusal == outbound.DUPLICATE:
            return Step()
        await self._finish(talk)
        if result.refusal == outbound.PAUSED:
            await self._log(talk, EVENT_PAUSED, result.reason, "SKIPPED")
        elif result.refusal in (outbound.QUOTA, outbound.FORBIDDEN_CONTENT):
            await self._log(
                talk, EVENT_SKIPPED, f"Ответ не отправлен: {result.reason}", "SKIPPED"
            )
        else:
            await self._log(
                talk, EVENT_ERROR, f"Ошибка отправки: {result.reason}", "ERROR"
            )
        return Step()

    # ------------------------------------------------------------------
    # Исходы
    # ------------------------------------------------------------------

    async def _skip_new(self, talk: _Talk, reason: str, event: str, **fields) -> Step:
        """Решение «не отвечаем» до автора: строка сразу `skipped` и БЕЗ
        текста — она же ключ «по этому сообщению решение принято»."""
        if await self._claim(talk, status="skipped", skip_reason=reason, **fields):
            await self._log(talk, event, f"Пропущено: {reason}", "SKIPPED")
        return Step()

    @staticmethod
    def _forget(entry: CommentLog) -> None:
        """Ответа нет и не будет — текст человека и беседа не хранятся."""
        entry.reply_to_text = None
        entry.chat_context = None

    async def _skip(self, talk: _Talk, reason: str, event: str = EVENT_SKIPPED) -> Step:
        entry = talk.entry
        assert entry is not None
        entry.status = "skipped"
        entry.skip_reason = reason
        self._forget(entry)
        await self._finish(talk)
        await self._log(talk, event, f"Пропущено: {reason}", "SKIPPED")
        return Step()

    async def _fail(self, talk: _Talk, reason: str, *, notify: bool = False) -> Step:
        entry = talk.entry
        assert entry is not None
        entry.status = "error"
        entry.error = reason
        if entry.sent_at is None:
            self._forget(entry)
        await self._finish(talk)
        await self._log(talk, EVENT_ERROR, f"Ошибка: {reason}", "ERROR")
        if notify and talk.settings.mode != "auto":
            try:
                await self.notify_failed(talk.db, entry, reason)
            except Exception as exc:  # noqa: BLE001 — журнал уже записан
                logger.warning("сбой черновика не сообщён: %s", type(exc).__name__)
        return Step()

    async def _await_approval(self, talk: _Talk) -> Step:
        entry = talk.entry
        assert entry is not None
        entry.status = "awaiting"
        await self._finish(talk)
        try:
            await self.notify(talk.db, entry)
        except Exception as exc:  # noqa: BLE001 — строка ждёт и без сообщения
            logger.warning("сообщение подтверждения не ушло: %s", type(exc).__name__)
        await self._log(talk, EVENT_AWAITING, "Ответ ждёт подтверждения", "INFO")
        return Step()

    async def _finish(self, talk: _Talk) -> None:
        entry = talk.entry
        if entry is not None and talk.notes:
            notes = "; ".join(dict.fromkeys(talk.notes))
            entry.error = f"{entry.error}; {notes}" if entry.error else notes
        await talk.db.commit()

    async def _log(self, talk: _Talk, event: str, what: str, status: str) -> None:
        """Событие «Логов»: без текста человека — источник, группа, автор и
        ссылки (если группа публичная)."""
        entry = talk.entry
        parts = [
            what,
            f"Источник «{talk.source.title}», группа «{talk.title}», "
            f"автор {talk.message.name}",
        ]
        link = message_link(talk.username, talk.message.id)
        if link:
            parts.append(f"Сообщение: {link}")
        if entry is not None and entry.comment_url:
            parts.append(f"Ответ: {entry.comment_url}")
        await add_log(
            talk.db,
            talk.user_id,
            event,
            ". ".join(parts),
            status=status,
            chat_id=talk.chat_id,
            chat_title=talk.title,
            scenario=SCENARIO,
        )
