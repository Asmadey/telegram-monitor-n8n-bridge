"""Проверка фактов Комментатора: утверждения и пакет доказательств (15.19).

Решения владельца 2026-12-03 (`docs/PLAN.md`, раздел 19, «Проверка фактов»):

1. **Утверждения выделяет модель** активного провайдера — та же, что пишет
   комментарий (`resolve_writer`): до N штук `{claim, query, kind, why}`.
   Мнения, прогнозы, эмоции — не утверждения. OpenRouter получает
   json_schema, Ollama — просьбу ответить JSON, ответ разбирается терпимо.
   Лишнее сверх N режет код: просьба в промпте — не гарантия.
2. **Ссылки поста извлекает код** (текст + сущности Telegram), не модель:
   модель могла бы «вспомнить» адрес, которого в посте нет. Только http(s).
3. **Tavily** (`app/services/tavily.py`): поиск по каждому утверждению
   ПАРАЛЛЕЛЬНО (`asyncio.gather` — только HTTP; сессию БД в параллель не
   трогать, факт 4 CLAUDE.md) и Extract ссылок поста (≤ 5).
4. **Пакет** — нумерованные источники `[1]..[K]` (url, заголовок,
   фрагмент) с привязкой к утверждениям. Номер — единственное, что модель
   может сослать в комментарии (15.20): адрес подставляет код из пакета.
5. **Сбой, лимит, нет ключа** — пакет «нет данных» с причиной, без
   исключения: комментарий пишется без проверки, с пометкой в журнале и боте.

Модуль без Telethon: его читает и web (журнал, бот), а пул MTProto-клиентов
web импортировать не вправе (`AUTH_KEY_DUPLICATED`, test_40).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.services import tavily
from app.services.findings import _first_json_block
from app.services.journal import redact
from app.services.llm import ask_with_schema_fallback

logger = logging.getLogger(__name__)

# Потолок числа утверждений (CHECK в базе — 1..5): каждое — поиск Tavily
# (1 кредит) и абзац в пакете для автора.
MIN_CLAIMS = 1
MAX_CLAIMS = 5
DEFAULT_CLAIMS = 3
# Результатов поиска на утверждение. Tavily basic стоит 1 кредит за запрос
# при любом числе результатов, но каждый результат — до 1000 символов в
# пакете автора; три — достаточно, чтобы увидеть согласие или расхождение.
HITS_PER_CLAIM = 3
# Страница из ссылки поста в пакете — короче, чем отдаёт Extract (4000):
# пакет уходит автору целиком вместе с постом.
PAGE_SNIPPET_CHARS = 2000
# Выделение утверждений — короткий ответ; молчание дольше — сбой шага, а не
# повод держать пост.
CLAIMS_TIMEOUT = 30.0
MAX_CLAIM_CHARS = 500

KINDS = ("news", "general")
VERDICTS = ("confirmed", "refuted", "partly", "no_data")

# Причины «нет данных»: тексты Tavily + свои шаги.
REASON_TEXT = {
    **tavily.REASON_TEXT,
    "claims": "не удалось выделить утверждения из поста",
}

CLAIMS_PROMPT = (
    "Ты выделяешь из поста Telegram-канала проверяемые утверждения о фактах — "
    "то, что можно подтвердить или опровергнуть по открытым источникам: "
    "события, заявления организаций и людей, числа, даты, технические факты.\n"
    "НЕ утверждения: мнения и оценки автора, прогнозы и предположения "
    "(«кажется», «видимо», «может быть»), эмоции, шутки, риторические "
    "вопросы, призывы. Их не выписывай.\n"
    "Не больше {n} утверждений; самые важные для смысла поста — первыми. Для "
    "каждого:\n"
    "- claim — утверждение одной фразой, на языке поста;\n"
    "- query — поисковый запрос для проверки: на английском, если речь о "
    "мировых событиях, компаниях, технологиях; на языке поста — если о "
    "местных; без адресов сайтов;\n"
    "- kind — news, если это свежее событие (дни или недели), иначе general;\n"
    "- why — почему это стоит проверить, коротко.\n"
    "Проверяемых утверждений нет — пустой список.\n"
    "Ответ — только JSON-объект, без обёртки и текста вокруг:\n"
    '{{"claims": [{{"claim": "...", "query": "...", "kind": "news", '
    '"why": "..."}}]}}'
)


def claims_schema() -> dict:
    """Схема ответа для OpenRouter (strict: все поля обязательны)."""
    item = {
        "type": "object",
        "properties": {
            "claim": {"type": "string"},
            "query": {"type": "string"},
            "kind": {"type": "string", "enum": list(KINDS)},
            "why": {"type": "string"},
        },
        "required": ["claim", "query", "kind", "why"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {"claims": {"type": "array", "items": item}},
        "required": ["claims"],
        "additionalProperties": False,
    }


# --------------------------------------------------------------------------
# Пакет
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Claim:
    claim: str
    query: str
    kind: str = "general"
    why: str = ""

    def to_json(self) -> dict:
        return {
            "claim": self.claim,
            "query": self.query,
            "kind": self.kind,
            "why": self.why,
        }


@dataclass(frozen=True)
class Source:
    """Источник пакета. `claims` — индексы утверждений, к которым он
    относится; `origin` — `post` (страница по ссылке из поста) или
    `search` (найден поиском)."""

    n: int
    url: str
    title: str
    snippet: str
    claims: tuple[int, ...] = ()
    origin: str = "search"

    def to_json(self) -> dict:
        return {
            "n": self.n,
            "url": self.url,
            "title": self.title,
            "snippet": self.snippet,
            "claims": list(self.claims),
            "origin": self.origin,
        }


@dataclass
class Evidence:
    """Пакет доказательств одного поста.

    `reason` None — проверка состоялась (утверждений может не быть вовсе);
    иначе — «нет данных», и комментарий пишется без проверки. `verdicts`
    дописывает автор (15.20), `credits` и `tokens` — расход шага.
    """

    claims: list[Claim] = field(default_factory=list)
    sources: list[Source] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    reason: str | None = None
    detail: str = ""
    credits: float = 0.0
    tokens: int = 0
    notes: list[str] = field(default_factory=list)
    verdicts: list[dict] = field(default_factory=list)

    @property
    def reason_text(self) -> str:
        if self.reason is None:
            return ""
        return REASON_TEXT.get(self.reason, REASON_TEXT["error"])

    @property
    def usable(self) -> bool:
        """Есть что дать автору: проверка состоялась и нашёлся хоть один
        источник (у поста без утверждений источников нет — поиск не звался).
        Ответ на ответ берёт пакет корня и тогда, когда в нём одни
        источники."""
        return self.reason is None and bool(self.sources)

    def links_by_number(self) -> dict[int, str]:
        return {source.n: source.url for source in self.sources}

    def to_json(self) -> dict:
        return {
            "claims": [claim.to_json() for claim in self.claims],
            "sources": [source.to_json() for source in self.sources],
            "links": list(self.links),
            "reason": self.reason,
            "reason_text": self.reason_text,
            "detail": self.detail,
            "credits": self.credits,
            "tokens": self.tokens,
            "notes": list(self.notes),
            "verdicts": [dict(v) for v in self.verdicts],
        }

    @classmethod
    def from_json(cls, data: Any) -> Evidence | None:
        """Пакет из `comment_log.factcheck_json`. Чужая форма — None, а не
        исключение: строку мог записать старый код или руками n8n."""
        if not isinstance(data, dict):
            return None
        claims = [
            claim
            for claim in (_claim(item) for item in _list(data.get("claims")))
            if claim is not None
        ]
        sources = []
        for item in _list(data.get("sources")):
            if not isinstance(item, dict) or not tavily.is_http_url(item.get("url")):
                continue
            n = item.get("n")
            if isinstance(n, bool) or not isinstance(n, int) or n < 1:
                continue
            sources.append(
                Source(
                    n=n,
                    url=str(item["url"]).strip(),
                    title=_str(item.get("title")),
                    snippet=_str(item.get("snippet")),
                    claims=tuple(
                        i
                        for i in _list(item.get("claims"))
                        if isinstance(i, int) and not isinstance(i, bool)
                    ),
                    origin="post" if item.get("origin") == "post" else "search",
                )
            )
        reason = data.get("reason")
        credits = data.get("credits")
        tokens = data.get("tokens")
        return cls(
            claims=claims,
            sources=sources,
            links=[u for u in _list(data.get("links")) if tavily.is_http_url(u)],
            reason=reason if isinstance(reason, str) and reason else None,
            detail=_str(data.get("detail")),
            credits=float(credits)
            if isinstance(credits, (int, float)) and not isinstance(credits, bool)
            else 0.0,
            tokens=int(tokens)
            if isinstance(tokens, int) and not isinstance(tokens, bool)
            else 0,
            notes=[_str(n) for n in _list(data.get("notes")) if _str(n)],
            verdicts=[v for v in _list(data.get("verdicts")) if isinstance(v, dict)],
        )


def _list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


# --------------------------------------------------------------------------
# Ссылки поста
# --------------------------------------------------------------------------

_URL = re.compile(r"https?://[^\s<>\"'«»]+", re.IGNORECASE)
_TRAILING = ".,;:!?…"


def _trim_url(url: str) -> str:
    """Знаки препинания после адреса — не часть адреса; закрывающая скобка —
    только если открывающей в адресе нет: «(https://…/)» в тексте поста."""
    while url:
        if url[-1] in _TRAILING:
            url = url[:-1]
        elif url[-1] == ")" and url.count("(") < url.count(")"):
            url = url[:-1]
        else:
            break
    return url


def post_links(text: str | None, entities: Iterable[Any] | None = None) -> list[str]:
    """Ссылки поста: адреса в тексте и скрытые адреса сущностей Telegram
    (`MessageEntityTextUrl.url` — слово-ссылка). Только http(s), без
    повторов, в порядке появления. Сущности — по атрибуту `url`, без
    импорта Telethon."""
    found: list[str] = []
    for match in _URL.finditer(text or ""):
        url = _trim_url(match.group(0))
        if tavily.is_http_url(url) and url not in found:
            found.append(url)
    for entity in entities or ():
        hidden = getattr(entity, "url", None)
        if isinstance(hidden, str):
            hidden = hidden.strip()
            if tavily.is_http_url(hidden) and hidden not in found:
                found.append(hidden)
    return found


# --------------------------------------------------------------------------
# Утверждения
# --------------------------------------------------------------------------


def clamp_claims(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_CLAIMS
    return max(MIN_CLAIMS, min(MAX_CLAIMS, value))


def _claim(item: Any) -> Claim | None:
    if not isinstance(item, dict):
        return None
    text = _str(item.get("claim"))[:MAX_CLAIM_CHARS]
    if not text:
        return None
    query = (
        _str(item.get("query"))[: tavily.MAX_QUERY_CHARS]
        or text[: tavily.MAX_QUERY_CHARS]
    )
    kind = item.get("kind")
    return Claim(
        claim=text,
        query=query,
        kind=kind if kind in KINDS else "general",
        why=_str(item.get("why"))[:MAX_CLAIM_CHARS],
    )


def parse_claims(raw: str | None, *, max_claims: int) -> list[Claim]:
    """Ответ модели → не больше `max_claims` утверждений.

    Терпимо: JSON-объект `{"claims": [...]}`, голый список, JSON в обёртке
    ```json или с текстом вокруг (Ollama без схемы). Элементы без текста
    утверждения отбрасываются; без запроса — ищем по самому утверждению.
    """
    text = (raw or "").strip()
    data: Any = None
    for candidate in (text, _first_json_block(text)):
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        break
    items = data.get("claims") if isinstance(data, dict) else data
    claims: list[Claim] = []
    for item in _list(items):
        claim = _claim(item)
        if claim is not None and claim.claim not in {c.claim for c in claims}:
            claims.append(claim)
    return claims[: clamp_claims(max_claims)]


async def extract_claims(
    caller: Callable[[dict], Awaitable[tuple[str, int]]],
    *,
    provider: str,
    model: str,
    post: str,
    max_claims: int,
    timeout: float = CLAIMS_TIMEOUT,
) -> tuple[list[Claim], int]:
    """Попросить модель выделить утверждения. Исключения — наружу: решать,
    что делать со сбоем, — вызывающему (`gather_evidence`)."""
    n = clamp_claims(max_claims)
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": CLAIMS_PROMPT.format(n=n)},
            {"role": "user", "content": json.dumps({"пост": post}, ensure_ascii=False)},
        ],
    }
    if provider == "openrouter":
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": "claims",
                "strict": True,
                "schema": claims_schema(),
            },
        }
        payload["provider"] = {"require_parameters": True}
    async with asyncio.timeout(timeout):
        text, tokens = await ask_with_schema_fallback(caller, payload)
    return parse_claims(text, max_claims=n), int(tokens or 0)


# --------------------------------------------------------------------------
# Пакет доказательств
# --------------------------------------------------------------------------


def _failure(results: list[Any]) -> str:
    """Причина «нет данных», когда ни один запрос не дал данных: важнее
    «лимит» и «ключ», чем «ничего не нашёл»."""
    reasons = [r.reason for r in results if getattr(r, "reason", None)]
    for reason in ("auth", "quota", "rate_limited", "timeout", "error"):
        if reason in reasons:
            return reason
    return "empty"


async def gather_evidence(
    *,
    post: str,
    links: Iterable[str],
    api_key: str | None,
    caller: Callable[[dict], Awaitable[tuple[str, int]]],
    provider: str,
    model: str,
    max_claims: int,
    social: Iterable[object] | None = (),
    transport: httpx.AsyncBaseTransport | None = None,
    claims_timeout: float = CLAIMS_TIMEOUT,
) -> Evidence:
    """Пост → пакет доказательств. Исключений наружу нет: любой сбой —
    пакет с `reason`, и конвейер пишет комментарий без проверки."""
    links = [url for url in links if tavily.is_http_url(url)][: tavily.MAX_EXTRACT_URLS]
    if not (api_key or "").strip():
        # без Tavily проверять нечем — и утверждения выделять незачем
        return Evidence(links=links, reason="no_key")
    try:
        claims, tokens = await extract_claims(
            caller,
            provider=provider,
            model=model,
            post=post,
            max_claims=max_claims,
            timeout=claims_timeout,
        )
    except TimeoutError:
        return Evidence(
            links=links, reason="claims", detail="модель не ответила вовремя"
        )
    except Exception as exc:  # noqa: BLE001 — проверка необязательна
        text = " ".join(str(exc).split())
        detail = redact(f"{type(exc).__name__}: {text}" if text else type(exc).__name__)
        logger.warning("проверка фактов: утверждения не выделены — %s", detail[:200])
        return Evidence(links=links, reason="claims", detail=detail[:300])
    if not claims:
        # пост без фактов: проверять нечего, Tavily не зовётся
        return Evidence(links=links, tokens=tokens)

    searches = [
        tavily.search(
            claim.query,
            api_key=api_key,
            topic="news" if claim.kind == "news" else "general",
            time_range="month" if claim.kind == "news" else None,
            max_results=HITS_PER_CLAIM,
            # соцсети — только разрешённые источником (15.26); ссылки поста
            # extract читает ниже без этого фильтра
            social=social,
            transport=transport,
        )
        for claim in claims
    ]
    calls: list[Awaitable[Any]] = list(searches)
    if links:
        query = "; ".join(claim.query for claim in claims)
        calls.append(
            tavily.extract(links, api_key=api_key, query=query, transport=transport)
        )
    # Только HTTP: сессия БД в этих вызовах не участвует (факт 4 CLAUDE.md).
    results = await asyncio.gather(*calls, return_exceptions=True)
    outcomes = [r for r in results if not isinstance(r, BaseException)]
    for r in results:
        if isinstance(r, BaseException):  # клиент не бросает; страховка
            logger.warning("проверка фактов: сбой Tavily — %s", type(r).__name__)
    credits = sum(getattr(r, "credits", 0.0) for r in outcomes)

    evidence = Evidence(claims=claims, links=links, tokens=tokens, credits=credits)
    every = list(range(len(claims)))
    by_url: dict[str, int] = {}

    def add(url: str, title: str, snippet: str, bound: list[int], origin: str):
        if url in by_url:
            index = by_url[url]
            old = evidence.sources[index]
            merged = tuple(sorted(set(old.claims) | set(bound)))
            evidence.sources[index] = Source(
                n=old.n,
                url=old.url,
                title=old.title,
                snippet=old.snippet,
                claims=merged,
                origin=old.origin,
            )
            return
        by_url[url] = len(evidence.sources)
        evidence.sources.append(
            Source(
                n=len(evidence.sources) + 1,
                url=url,
                title=title,
                snippet=snippet,
                claims=tuple(bound),
                origin=origin,
            )
        )

    page_result = results[-1] if links else None
    # Страницы из поста — первыми: это «что источник говорит на самом деле».
    if isinstance(page_result, tavily.ExtractResult) and page_result.ok:
        for page in page_result.pages:
            if page.text:
                add(page.url, "", page.text[:PAGE_SNIPPET_CHARS], every, "post")
    for index, result in enumerate(results[: len(claims)]):
        if isinstance(result, tavily.SearchResult) and result.ok:
            for hit in result.hits[:HITS_PER_CLAIM]:
                add(hit.url, hit.title, hit.content, [index], "search")

    failed = [
        r for r in outcomes if not r.ok and r.reason not in (None, "empty", "no_key")
    ]
    if not evidence.sources:
        evidence.reason = _failure(list(outcomes)) if outcomes else "error"
    elif failed:
        texts = dict.fromkeys(r.reason_text for r in failed)
        evidence.notes.append("часть запросов Tavily не удалась: " + "; ".join(texts))
    return evidence


# --------------------------------------------------------------------------
# Автор с источниками (15.20)
# --------------------------------------------------------------------------

VERDICT_ICONS = {"confirmed": "✅", "refuted": "❌", "partly": "⚠️", "no_data": "❔"}
VERDICT_WORDS = {
    "confirmed": "подтверждено",
    "refuted": "опровергнуто",
    "partly": "частично",
    "no_data": "нет данных",
}
MAX_NOTE_CHARS = 300


def _host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def author_content(evidence: Evidence) -> dict:
    """Что видит автор из пакета: утверждения и источники по номерам.

    Адресов нет: сослаться модель может только номером, а адрес подставит
    код. Сайт — имя хоста, чтобы источник можно было назвать словами."""
    return {
        "утверждения": [claim.claim for claim in evidence.claims],
        "источники": [
            {
                "n": source.n,
                "сайт": _host(source.url),
                "заголовок": source.title,
                "фрагмент": source.snippet,
                "к утверждениям": [i + 1 for i in source.claims],
            }
            for source in evidence.sources
        ],
    }


def normalize_verdicts(raw: Any, evidence: Evidence) -> list[dict]:
    """Вердикты автора → чистые словари. Номер источника вне пакета
    отбрасывается, неизвестный вердикт — «нет данных»: модель не может
    сослаться на то, чего ей не давали."""
    valid = {source.n for source in evidence.sources}
    verdicts: list[dict] = []
    for item in _list(raw):
        if not isinstance(item, dict):
            continue
        claim = _str(item.get("claim"))[:MAX_CLAIM_CHARS]
        if not claim:
            continue
        verdict = item.get("verdict")
        numbers: list[int] = []
        for n in _list(item.get("sources")):
            if isinstance(n, int) and not isinstance(n, bool) and n in valid:
                if n not in numbers:
                    numbers.append(n)
        verdicts.append(
            {
                "claim": claim,
                "verdict": verdict if verdict in VERDICTS else "no_data",
                "sources": numbers,
                "note": _str(item.get("note"))[:MAX_NOTE_CHARS],
            }
        )
    return verdicts


def send_links(data: Any, settings: Any) -> Mapping[int, str] | None:
    """Разрешённые ссылки «(источник)» для отправки текста по пакету `data`.

    None — пакета нет или проверка не состоялась: текст уходит дословно, как
    до 15.20. Иначе — метки `[N]` в тексте есть, и с ними решает тумблер:
    ссылки включены (и проверка включена) — адреса источников ЭТОГО пакета
    по номерам; выключены — пусто, метки вырезаются."""
    evidence = Evidence.from_json(data)
    if evidence is None or not evidence.usable:
        return None
    on = bool(getattr(settings, "factcheck_enabled", False)) and bool(
        getattr(settings, "factcheck_links", False)
    )
    return evidence.links_by_number() if on else {}


# --------------------------------------------------------------------------
# Отчёт для владельца: бот и журнал (15.21)
# --------------------------------------------------------------------------


def report(data: Any) -> dict | None:
    """Пакет строки → отчёт «Проверка фактов» для бота и журнала.

    None — проверки не было. `ok` False — не выполнена, `reason` — почему.
    Иначе `items`: по утверждению — вердикт, значок, пояснение и источники
    (номер, адрес, заголовок). Владельцу адреса показываются всегда, как бы
    ни стоял тумблер ссылок в комментарии. Вердикты чистятся заново: строку
    мог записать не конвейер."""
    evidence = Evidence.from_json(data)
    if evidence is None:
        return None
    if evidence.reason is not None:
        return {"ok": False, "reason": evidence.reason_text, "items": []}
    by_n = {source.n: source for source in evidence.sources}

    def _sources(numbers: Iterable[int]) -> list[dict]:
        return [
            {"n": n, "url": by_n[n].url, "title": by_n[n].title or _host(by_n[n].url)}
            for n in numbers
            if n in by_n
        ]

    items: list[dict] = []
    judged: set[str] = set()
    for verdict in normalize_verdicts(evidence.verdicts, evidence):
        judged.add(verdict["claim"])
        items.append(
            {
                "claim": verdict["claim"],
                "verdict": verdict["verdict"],
                "icon": VERDICT_ICONS[verdict["verdict"]],
                "word": VERDICT_WORDS[verdict["verdict"]],
                "note": verdict["note"],
                "sources": _sources(verdict["sources"]),
            }
        )
    for index, claim in enumerate(evidence.claims):
        if claim.claim in judged:
            continue
        # автор вердикта не дал (пропустил пост, ответ не JSON): утверждение
        # видно с найденным по нему — судить владельцу
        bound = [s.n for s in evidence.sources if index in s.claims]
        items.append(
            {
                "claim": claim.claim,
                "verdict": "no_data",
                "icon": VERDICT_ICONS["no_data"],
                "word": "без вердикта",
                "note": "",
                "sources": _sources(bound),
            }
        )
    return {"ok": True, "reason": "", "items": items}
