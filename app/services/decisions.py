"""Клиент OpenRouter Decisions: проверка поста перед комментарием (задача 15.3).

Решения владельца 2026-11-28:

- модель одна — `liquid/d1.2-ultra` через OpenRouter Decisions API, даже если
  активный провайдер кабинета — Ollama (Ollama пишет только текст);
- категории пропуска — строки `commenter_settings.skip_categories`; код сам
  добавляет «Обычный пост», чтобы модели было куда отнести нормальный пост;
- пропуск — только если победила категория пропуска с вероятностью
  ≥ `SKIP_THRESHOLD` (константа, поля в настройках нет);
- любой сбой (HTTP-ошибка, тайм-аут, `refusal`, нет ответа, чужая форма) —
  «нет ответа», `None`: шаг пропускается, пост идёт дальше (fail-open),
  тревоги нет.

API в статусе alpha («the shape may change»), поэтому ответ разбирается
недоверчиво: всё, что не совпало с ожидаемой формой, — «нет ответа», а не
исключение у вызывающего.

Ключи criteria — ASCII (`skip_0`, …, `normal`): русский текст живёт только в
описаниях, ключ возвращается моделью и сравнивается побайтно.

Ключ тенанта уходит только в заголовок `Authorization`; в лог пишутся класс
исключения и HTTP-код, но не текст исключения и не тело ответа — в них может
оказаться что угодно, включая эхо заголовков.
"""

import logging
import math
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

DECISIONS_MODEL = "liquid/d1.2-ultra"
DECISIONS_PATH = "/api/alpha/decisions"
DEFAULT_DECISIONS_URL = "https://openrouter.ai" + DECISIONS_PATH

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
NORMAL_KEY = "normal"
QUESTION_ID = "post_kind"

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


def _criteria(categories: Iterable[str]) -> dict[str, str]:
    names = [
        c for c in _clean(categories) if c.casefold() != NORMAL_CATEGORY.casefold()
    ]
    criteria = {f"skip_{i}": name for i, name in enumerate(names)}
    criteria[NORMAL_KEY] = NORMAL_CATEGORY
    return criteria


def _probability(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    p = float(value)
    if not math.isfinite(p) or not 0.0 <= p <= 1.0:
        return None
    return p


def _tokens(usage: object) -> int:
    if not isinstance(usage, dict):
        return 0
    total = 0
    for field in ("input_tokens", "output_tokens"):
        v = usage.get(field)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            total += v
    return total


def _verdict(data: object, criteria: dict[str, str]) -> Verdict | None:
    if not isinstance(data, dict):
        return None
    answers = data.get("answers")
    if not isinstance(answers, dict):
        return None
    answer = answers.get(QUESTION_ID)
    if not isinstance(answer, dict) or answer.get("type") != "choice":
        return None  # сюда же попадает {"type": "refusal"}
    choice = answer.get("choice")
    if not isinstance(choice, str) or choice not in criteria:
        return None
    probs = answer.get("probabilities")
    raw = probs.get(choice) if isinstance(probs, dict) else None
    if raw is None:
        raw = answer.get("confidence")
    p = _probability(raw)
    if p is None:
        return None
    skip = choice != NORMAL_KEY and p >= SKIP_THRESHOLD
    return Verdict(
        category=criteria[choice],
        probability=p,
        skip=skip,
        tokens=_tokens(data.get("usage")),
    )


async def classify_post(
    text: str | None,
    categories: Iterable[str],
    *,
    api_key: str | None,
    base_url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Verdict | None:
    """Отнести пост к категории пропуска или к «Обычному посту».

    `None` — «нет ответа»: нет ключа или текста (без сетевого вызова), сбой
    HTTP, тайм-аут `DECISIONS_TIMEOUT`, отказ модели, неожиданная форма
    ответа. Исключения наружу не выходят: проверка — необязательный шаг.
    """
    if not api_key:
        return None
    state = (text or "").strip()[:MAX_POST_CHARS]
    if not state:
        return None
    criteria = _criteria(categories)
    body = {
        "model": DECISIONS_MODEL,
        "state": state,
        "questions": {
            QUESTION_ID: {
                "type": "choice",
                "instructions": INSTRUCTIONS,
                "criteria": criteria,
            }
        },
    }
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
            return None
        data = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("decisions: %s, check skipped", type(e).__name__)
        return None
    verdict = _verdict(data, criteria)
    if verdict is None:
        logger.info("decisions: no usable answer, check skipped")
    return verdict
