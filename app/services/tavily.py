"""Клиент Tavily: поиск и чтение страниц для проверки фактов (задача 15.18).

Решения владельца 2026-12-03 (раздел 19 `docs/PLAN.md`):

- проверка фактов — необязательный шаг Комментатора. Сбой Tavily (лимит,
  нет ключа, тайм-аут, ошибка) не роняет комментарий: он пишется без
  проверки, с пометкой в журнале и в боте. Поэтому наружу отсюда не выходит
  ни одно исключение — только ответ с `reason`, по которому журнал скажет
  человеку, что случилось (`REASON_TEXT`);
- параметры поиска зашиты: `search_depth=basic` (1 кредит, `advanced` — 2),
  до 5 результатов, для свежих событий — `topic=news` и окно в месяц
  (выбирает вызывающий, здесь — только белые списки значений).

Ключ тенанта уходит только в заголовок `Authorization`. В лог и в причину
пишутся HTTP-код и класс исключения — не текст исключения и не тело ответа:
Tavily на 401 может эхом вернуть присланное, а текст ошибки httpx несёт URL.

Модуль импортирует web (кнопка «Тест» на «Интеграции»), поэтому Telethon и
пул клиентов сюда не попадают даже косвенно.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

TAVILY_URL = "https://api.tavily.com"
SEARCH_URL = TAVILY_URL + "/search"
EXTRACT_URL = TAVILY_URL + "/extract"

# Тайм-ауты. Комментарий ценен, пока пост свежий, а сбой проверки не стоит
# ничего, кроме пометки «без проверки», — поэтому ждём коротко и без ретраев.
# Поиск basic отвечает за 1–2 с (`response_time` в ответе); 8 с покрывают
# медленный хвост, а утверждений несколько и они идут параллельно — общий
# потолок шага определяет один самый медленный запрос.
SEARCH_TIMEOUT = 8.0
# Extract скачивает чужие сайты — это дольше поиска. Tavily получает свой
# `timeout` (10 с) и по нему сам бросает медленные страницы, возвращая
# остальное в `results`, а брошенные — в `failed_results`. Клиент ждёт на 2 с
# дольше: обрежь он раньше — частичный ответ потерялся бы целиком.
EXTRACT_SERVER_TIMEOUT = 10
EXTRACT_TIMEOUT = 12.0
CONNECT_TIMEOUT = 4.0

# Обрезка. Всё найденное уйдёт автору одним пакетом (15.20): при N=3
# утверждениях × 5 результатов × 1000 символов это ~15 тыс. символов
# (~4–5 тыс. токенов) — заметно, но не дорого. Сниппет basic обычно короче
# 1000, обрезка — страховка от «сниппета» в целую статью.
MAX_CONTENT_CHARS = 1000
MAX_TITLE_CHARS = 300
# Страница из ссылки автора поста — главный свидетель «что источник говорит на
# самом деле». С `query` Tavily отдаёт самые релевантные куски, а не всю
# страницу; 4000 символов — несколько абзацев, этого хватает на суть.
MAX_PAGE_CHARS = 4000
# Tavily отвергает запрос длиннее 400 символов.
MAX_QUERY_CHARS = 400
# 1 кредит за каждые 5 успешных URL (basic): больше пяти ссылок в посте почти
# не бывает, а шестая удваивала бы цену.
MAX_EXTRACT_URLS = 5
MAX_SEARCH_RESULTS = 20  # потолок API
EXTRACT_CHUNKS = 3

# Соцсети в поиске (15.26, решение владельца 2026-12-04): по умолчанию поиск в
# них НЕ идёт — их домены уходят в `exclude_domains`. Включённая кнопка формы
# разрешает соцсеть. Одна точка правды: её читают форма (web, через
# `/api/commenter/defaults`), проверка API и воркер. Порядок — порядок кнопок.
# Ссылки, которые автор сам дал в посте, это не трогает: extract читает их
# как раньше.
SOCIAL_NETWORKS: dict[str, dict] = {
    "instagram": {"name": "Instagram", "domains": ("instagram.com",)},
    "threads": {"name": "Threads", "domains": ("threads.net", "threads.com")},
    "facebook": {"name": "Facebook", "domains": ("facebook.com", "fb.com")},
    "linkedin": {"name": "LinkedIn", "domains": ("linkedin.com",)},
    "x": {"name": "X (Twitter)", "domains": ("x.com", "twitter.com")},
    "tiktok": {"name": "TikTok", "domains": ("tiktok.com",)},
    "vk": {"name": "VK", "domains": ("vk.com", "vk.ru")},
    "youtube": {"name": "YouTube", "domains": ("youtube.com", "youtu.be")},
}
# Потолок Tavily на `exclude_domains`; доменов соцсетей заметно меньше.
MAX_EXCLUDE_DOMAINS = 150


def social_keys(keys: Iterable[object] | None) -> list[str]:
    """Известные ключи соцсетей без повторов, в порядке кнопок."""
    chosen = {k for k in (keys or ()) if isinstance(k, str)}
    return [key for key in SOCIAL_NETWORKS if key in chosen]


def excluded_social_domains(allowed: Iterable[object] | None) -> list[str]:
    """Домены всех соцсетей, которые НЕ разрешены: их поиск обходит."""
    keep = set(social_keys(allowed))
    return [
        domain
        for key, network in SOCIAL_NETWORKS.items()
        if key not in keep
        for domain in network["domains"]
    ][:MAX_EXCLUDE_DOMAINS]


TOPICS = ("general", "news", "finance")
TIME_RANGES = ("day", "week", "month", "year")

# Причины «нет данных». Тексты — для журнала и бота: без ключа и без тела
# ответа, но так, чтобы человек понял, что делать.
REASON_TEXT = {
    "no_key": "ключ Tavily не задан",
    "auth": "Tavily отверг ключ — проверьте его на «Интеграции»",
    "rate_limited": "Tavily: слишком много запросов, повторите позже",
    "quota": "Tavily: исчерпан лимит кредитов плана",
    "timeout": "Tavily не ответил вовремя",
    "empty": "Tavily ничего не нашёл",
    "error": "Tavily вернул ошибку",
}

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str
    content: str
    published_date: str | None
    score: float | None


@dataclass(frozen=True)
class ExtractedPage:
    url: str
    text: str


@dataclass(frozen=True)
class _Outcome:
    """Общее у ответов: `reason` None — данные есть; иначе — «нет данных»."""

    credits: float = 0.0
    reason: str | None = None
    status: int | None = None

    @property
    def ok(self) -> bool:
        return self.reason is None

    @property
    def reason_text(self) -> str:
        return REASON_TEXT.get(self.reason or "", "")


@dataclass(frozen=True)
class SearchResult(_Outcome):
    hits: tuple[SearchHit, ...] = ()


@dataclass(frozen=True)
class ExtractResult(_Outcome):
    pages: tuple[ExtractedPage, ...] = ()
    failed: tuple[str, ...] = ()


def is_http_url(value: object) -> bool:
    """Только http(s) с хостом: результат станет гиперссылкой (15.20), а
    ссылка из поста — адресом, который Tavily пойдёт скачивать."""
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def _reason_for(status: int) -> str:
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate_limited"
    if status in (432, 433):  # лимит плана / лимит pay-as-you-go
        return "quota"
    return "error"


def _text(value: object, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _credits(data: dict) -> float:
    usage = data.get("usage")
    value = usage.get("credits") if isinstance(usage, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return float(value)


async def _post(
    what: str,
    url: str,
    body: dict,
    *,
    api_key: str,
    timeout: float,
    transport: httpx.AsyncBaseTransport | None,
) -> tuple[dict | None, str | None, int | None]:
    """POST в Tavily → (тело, причина, код). Исключения не выпускает."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=CONNECT_TIMEOUT),
            follow_redirects=False,
            transport=transport,
        ) as client:
            resp = await client.post(url, headers=headers, json=body)
    except httpx.TimeoutException as e:
        logger.warning("tavily %s: %s", what, type(e).__name__)
        return None, "timeout", None
    except Exception as e:  # сбой сети или транспорта — «нет данных», не 500
        logger.warning("tavily %s: %s", what, type(e).__name__)
        return None, "error", None
    if resp.status_code != 200:
        reason = _reason_for(resp.status_code)
        logger.warning("tavily %s: HTTP %s (%s)", what, resp.status_code, reason)
        return None, reason, resp.status_code
    try:
        data = resp.json()
    except ValueError:
        logger.warning("tavily %s: ответ не JSON", what)
        return None, "error", resp.status_code
    if not isinstance(data, dict):
        logger.warning("tavily %s: ответ не объект", what)
        return None, "error", resp.status_code
    return data, None, resp.status_code


async def search(
    query: str,
    *,
    api_key: str | None,
    topic: str = "general",
    time_range: str | None = None,
    max_results: int = 5,
    social: Iterable[object] | None = (),
    transport: httpx.AsyncBaseTransport | None = None,
) -> SearchResult:
    """Поиск по одному утверждению. Без ключа или запроса — без сетевого вызова.

    `social` — ключи разрешённых соцсетей (`SOCIAL_NETWORKS`); домены
    остальных уходят в `exclude_domains`. По умолчанию не разрешена ни одна.
    """
    if not api_key:
        return SearchResult(reason="no_key")
    query = (query or "").strip()[:MAX_QUERY_CHARS]
    if not query:
        return SearchResult(reason="empty")
    body: dict = {
        "query": query,
        "search_depth": "basic",
        "max_results": max(1, min(int(max_results), MAX_SEARCH_RESULTS)),
        "topic": topic if topic in TOPICS else "general",
        "include_answer": False,
        "include_raw_content": False,
        "include_usage": True,
    }
    if time_range in TIME_RANGES:
        body["time_range"] = time_range
    excluded = excluded_social_domains(social)
    if excluded:
        body["exclude_domains"] = excluded
    data, reason, status = await _post(
        "search",
        SEARCH_URL,
        body,
        api_key=api_key,
        timeout=SEARCH_TIMEOUT,
        transport=transport,
    )
    if data is None:
        return SearchResult(reason=reason, status=status)
    credits = _credits(data)
    results = data.get("results")
    if not isinstance(results, list):
        logger.warning("tavily search: нет списка results")
        return SearchResult(credits=credits, reason="error", status=status)
    hits = []
    for item in results:
        if not isinstance(item, dict) or not is_http_url(item.get("url")):
            continue
        score = item.get("score")
        published = item.get("published_date")
        hits.append(
            SearchHit(
                title=_text(item.get("title"), MAX_TITLE_CHARS),
                url=str(item["url"]).strip(),
                content=_text(item.get("content"), MAX_CONTENT_CHARS),
                published_date=published.strip()
                if isinstance(published, str) and published.strip()
                else None,
                score=float(score)
                if isinstance(score, (int, float)) and not isinstance(score, bool)
                else None,
            )
        )
    if not hits:
        return SearchResult(credits=credits, reason="empty", status=status)
    return SearchResult(credits=credits, status=status, hits=tuple(hits))


def _usable_urls(urls: Iterable[object]) -> list[str]:
    seen: list[str] = []
    for url in urls:
        if is_http_url(url):
            clean = str(url).strip()
            if clean not in seen:
                seen.append(clean)
    return seen[:MAX_EXTRACT_URLS]


async def extract(
    urls: Iterable[str],
    *,
    api_key: str | None,
    query: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> ExtractResult:
    """Что на самом деле написано по ссылкам, которые привёл автор поста.

    Принимаются только http(s); остальное (`javascript:`, `file:`, адрес без
    схемы) отбрасывается до запроса. Нечего читать — без сетевого вызова.
    """
    if not api_key:
        return ExtractResult(reason="no_key")
    usable = _usable_urls(urls)
    if not usable:
        return ExtractResult(reason="empty")
    body: dict = {
        "urls": usable,
        "extract_depth": "basic",
        "format": "text",
        "timeout": EXTRACT_SERVER_TIMEOUT,
        "include_usage": True,
    }
    query = (query or "").strip()[:MAX_QUERY_CHARS]
    if query:
        # с запросом Tavily отдаёт самые релевантные куски, а не всю страницу
        body["query"] = query
        body["chunks_per_source"] = EXTRACT_CHUNKS
    data, reason, status = await _post(
        "extract",
        EXTRACT_URL,
        body,
        api_key=api_key,
        timeout=EXTRACT_TIMEOUT,
        transport=transport,
    )
    if data is None:
        return ExtractResult(reason=reason, status=status)
    credits = _credits(data)
    results = data.get("results")
    failed_raw = data.get("failed_results")
    if not isinstance(results, list):
        logger.warning("tavily extract: нет списка results")
        return ExtractResult(credits=credits, reason="error", status=status)
    pages = tuple(
        ExtractedPage(
            url=str(item["url"]).strip(),
            text=_text(item.get("raw_content"), MAX_PAGE_CHARS),
        )
        for item in results
        if isinstance(item, dict) and is_http_url(item.get("url"))
    )
    failed = tuple(
        str(item["url"]).strip()
        for item in (failed_raw if isinstance(failed_raw, list) else [])
        if isinstance(item, dict) and is_http_url(item.get("url"))
    )
    # 200 с пустыми results — штатный ответ «ни одна страница не скачалась»
    if not any(page.text for page in pages):
        return ExtractResult(
            credits=credits, reason="empty", status=status, failed=failed
        )
    return ExtractResult(credits=credits, status=status, pages=pages, failed=failed)
