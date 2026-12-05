"""Клиент OpenRouter Decisions (задача 15.3; с 15.31 — транспорт фильтра).

С 15.31 смысл решений живёт в `post_filter` (единый «Фильтр перед ответом»:
три типа вопросов, порог, направление). Здесь — то, что от смысла не зависит:
адрес, модель, один HTTP-запрос (`ask`) и прежний вход `classify_post` —
обёртка над фильтром с перенесённым конфигом (категории → «Варианты», порог
7, «Отсеивает»), чтобы поведение 15.3 держалось тем же тестом (test_172).

Решения владельца 2026-11-28, которые остаются в силе:

- модель одна — `liquid/d1.2-ultra` через OpenRouter Decisions API, даже если
  активный провайдер кабинета — Ollama (Ollama пишет только текст);
- любой сбой (HTTP-ошибка, тайм-аут, `refusal`, нет ответа, чужая форма) —
  «нет ответа»; что с ним делать (fail-open/closed), решает вызывающий.

API в статусе alpha («the shape may change»), поэтому ответ разбирается
недоверчиво: всё, что не совпало с ожидаемой формой, — «нет ответа», а не
исключение у вызывающего.

Ключ тенанта уходит только в заголовок `Authorization`; в лог пишутся класс
исключения и HTTP-код, но не текст исключения и не тело ответа — в них может
оказаться что угодно, включая эхо заголовков.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

DECISIONS_MODEL = "liquid/d1.2-ultra"
DECISIONS_PATH = "/api/alpha/decisions"
DEFAULT_DECISIONS_URL = "https://openrouter.ai" + DECISIONS_PATH

# Порог прежней проверки (15.3); перенесённый конфиг — порог 7 из 10.
SKIP_THRESHOLD = 0.7

# Проверка стоит на пути комментария, который ценен, пока пост свежий. Ответ
# короткий (~75 выходных токенов), обычная задержка — секунды; 10 с с запасом
# покрывают медленный ответ, а дольше ждать нет смысла: при сбое пост всё
# равно идёт дальше без проверки. Ретраев нет по той же причине.
DECISIONS_TIMEOUT = 10.0
DECISIONS_CONNECT_TIMEOUT = 5.0

# Каждая категория уходит в criteria с КАЖДЫМ постом — это входные токены за
# каждый пост, а выбор из длинного списка у классификатора хуже. 20 с запасом
# покрывают осмысленные настройки (по умолчанию 4); 100 символов хватает на
# название с коротким уточнением, а длиннее — уже промпт, а не категория.
MAX_SKIP_CATEGORIES = 20
MAX_CATEGORY_LEN = 100

# Длиннее подписи/сообщения Telegram (4096) пост не бывает; обрезка — страховка
# от 413 и от счёта за мегабайтный state, если вызывающий склеит что-то лишнее.
MAX_POST_CHARS = 4096

NORMAL_CATEGORY = "Обычный пост"

INSTRUCTIONS = (
    "Определи, к какой категории относится пост Telegram-канала. "
    "Выбери ровно одну категорию. Если пост не подходит ни под одну "
    f"категорию пропуска, выбери «{NORMAL_CATEGORY}»."
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Verdict:
    """Ответ классификатора.

    `category` — русское название победившей категории (для журнала
    «Пропущен: Розыгрыш (0,93)»); `skip` — пропустить ли пост.
    """

    category: str | None
    probability: float
    skip: bool
    tokens: int


def _clean(lines: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in lines:
        name = " ".join(str(raw).split())[:MAX_CATEGORY_LEN].strip()
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        out.append(name)
        if len(out) >= MAX_SKIP_CATEGORIES:
            break
    return out


def parse_skip_categories(text: str | None) -> list[str]:
    """Строки настройки `skip_categories` → список категорий пропуска.

    Пробелы по краям обрезаются (внутренние схлопываются), пустые строки и
    дубли (без учёта регистра) выкидываются. Потолки — `MAX_SKIP_CATEGORIES`
    = 20 штук и `MAX_CATEGORY_LEN` = 100 символов: каждая категория едет в
    запросе с каждым постом, а длинный список ухудшает выбор.
    """
    if not text:
        return []
    return _clean(text.splitlines())


def decisions_url(base_url: str | None) -> str:
    """Адрес Decisions: origin `integrations.openrouter_base_url` + путь.

    `https://openrouter.ai/api/v1` → `https://openrouter.ai/api/alpha/decisions`.
    Пусто или не http(s)-адрес — адрес OpenRouter по умолчанию.
    """
    if not base_url:
        return DEFAULT_DECISIONS_URL
    try:
        parts = urlsplit(base_url.strip())
    except ValueError:
        return DEFAULT_DECISIONS_URL
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return DEFAULT_DECISIONS_URL
    return f"{parts.scheme}://{parts.netloc}{DECISIONS_PATH}"


class DecisionsError(Exception):
    """Сбой вызова Decisions; текст — короткая причина без тела ответа."""


async def ask(
    body: dict,
    *,
    api_key: str,
    base_url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict:
    """Один запрос к Decisions; JSON ответа или `DecisionsError`.

    Ретраев нет: фильтр стоит на пути ответа, который ценен, пока свежий.
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    timeout = httpx.Timeout(DECISIONS_TIMEOUT, connect=DECISIONS_CONNECT_TIMEOUT)
    try:
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, transport=transport
        ) as client:
            resp = await client.post(
                decisions_url(base_url), headers=headers, json=body
            )
        if resp.status_code != 200:
            logger.warning("decisions: HTTP %s, check skipped", resp.status_code)
            raise DecisionsError(f"HTTP {resp.status_code}")
        data = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("decisions: %s, check skipped", type(e).__name__)
        raise DecisionsError(type(e).__name__) from None
    if not isinstance(data, dict):
        raise DecisionsError("ответ не того вида")
    return data


async def classify_post(
    text: str | None,
    categories: Iterable[str],
    *,
    api_key: str | None,
    base_url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Verdict | None:
    """Отнести пост к категории пропуска или к «Обычному посту» (15.3).

    С 15.31 — обёртка над единым фильтром (`post_filter`): категории
    превращаются в «Варианты» перенесённого конфига, порог 7, «Отсеивает».
    `None` — «нет ответа»: нет ключа или текста (без сетевого вызова), сбой
    HTTP, тайм-аут, отказ модели, неожиданная форма ответа.
    """
    # импорт здесь: post_filter сам импортирует этот модуль (клиент HTTP)
    from app.services import post_filter

    config = post_filter.legacy_config(True, "\n".join(categories), "")
    if config.mode != "model":
        return None  # нет ни одной категории пропуска — пропускать нечего
    result = await post_filter.decide(
        config, text, api_key=api_key, base_url=base_url, transport=transport
    )
    if result.passed is None:
        return None
    return Verdict(
        category=result.label,
        probability=result.probability or 0.0,
        skip=result.passed is False,
        tokens=result.tokens,
    )
