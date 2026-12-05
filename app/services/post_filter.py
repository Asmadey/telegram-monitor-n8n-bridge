"""Единый «Фильтр перед ответом» (задача 15.31).

Решения владельца (2026-12-05, `docs/PLAN.md`, «Следующее: единый фильтр»):

- режим — «Без фильтра» (`none`), «Стоп-слова» (`words`) или «Модель
  d1.2-ultra» (`model`); у модели стоп-слова — необязательный бесплатный
  предфильтр, срабатывает первым;
- стоп-слова — через запятую (старые построчные списки читаются так же),
  слово ищется как часть текста без учёта регистра: «ваканси» ловит
  «вакансия»;
- конструктор модели — три типа вопроса Decisions: «Да/Нет» (`noul`),
  «Варианты» (`choice`), «Шкала» (`score`); порог 1–10 с шагом 0,5. Для
  «Да/Нет» и «Вариантов» порог — вероятность (7,5 = 75%), для «Шкалы» — балл,
  приведённый к 0–10 (балл / (N−1) × 10);
- направление: «Отсеивает» (`exclude`) — пропуск, только если модель
  УВЕРЕННО (≥ порога) нашла лишнее, при сомнении — дальше; «Отбирает»
  (`include`) — дальше только при уверенном «подходит», при сомнении —
  пропуск. У «Вариантов» отметка на вариант: «Пропускать» / «Отвечать»;
- сбой модели — `passed=None`. Что с ним делать, решает вызывающий
  (`lets_through`): Комментатор пропускает шаг (fail-open), Собеседник
  будет молчать (fail-closed).

Модуль без Telethon и без базы: конфиг, сборка запроса, оценка ответа. Его
импортирует и веб (проверка формы, «Проверить на примере»), и воркер.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Literal

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from app.services import decisions
from app.services.decisions import DECISIONS_MODEL, MAX_POST_CHARS, NORMAL_CATEGORY
from app.services.stopwords import MAX_STOP_WORDS

logger = logging.getLogger(__name__)

# `keywords` — «Ключевые слова» Собеседника (15.35): слова отбирают, а не
# отсеивают; у Комментатора этого режима нет (проверяет API).
FILTER_MODES = ("none", "words", "keywords", "model")
FILTER_TYPES = ("noul", "choice", "score")
DIRECTIONS = ("exclude", "include")

# Один вопрос в запросе; ключ — ASCII, его возвращает модель.
QUESTION_ID = "filter"

# Потолки: каждый символ конфига едет в запросе с КАЖДЫМ постом (входные
# токены), а длинный список вариантов классификатор выбирает хуже.
MAX_QUESTION_CHARS = 2000
MAX_CRITERION_CHARS = 500
MAX_LABEL_CHARS = 100
MIN_ITEMS = 2
MAX_ITEMS = 10
MAX_WORDS_CHARS = 4000
THRESHOLD_MIN = 1.0
THRESHOLD_MAX = 10.0
DEFAULT_THRESHOLD = 7.0
# допуск сравнения с порогом: 1,4 / 2 × 10 в плавающей точке — не ровно 7
_EPS = 1e-9


# --------------------------------------------------------------------------
# Стоп-слова
# --------------------------------------------------------------------------


def split_words(text: str | None) -> list[str]:
    """Слова как написаны: запятые и переводы строк — разделители, без
    повторов (без учёта регистра), не больше `MAX_STOP_WORDS`."""
    out: list[str] = []
    seen: set[str] = set()
    for line in (text or "").splitlines():
        for raw in line.split(","):
            word = " ".join(raw.split())
            key = word.casefold()
            if not word or key in seen:
                continue
            seen.add(key)
            out.append(word)
    return out


def parse_words(text: str | None) -> list[str]:
    """Стоп-слова для сравнения: нижний регистр, без повторов, с потолком."""
    return [w.lower() for w in split_words(text)][:MAX_STOP_WORDS]


def word_hit(text: str | None, words: list[str]) -> str | None:
    """Первое стоп-слово, найденное в тексте как подстрока, или None."""
    lowered = (text or "").lower()
    return next((word for word in words if word in lowered), None)


# --------------------------------------------------------------------------
# Конфиг
# --------------------------------------------------------------------------


def _squash(value: Any) -> Any:
    return " ".join(value.split()) if isinstance(value, str) else value


class FilterOption(BaseModel):
    """Вариант «Вариантов»: как показывать → когда выбирать, и отметка
    («Пропускать» в «Отсеивает», «Отвечать» в «Отбирает»)."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(default="", max_length=MAX_LABEL_CHARS)
    when: str = Field(default="", max_length=MAX_CRITERION_CHARS)
    marked: bool = False

    @field_validator("label", "when", mode="before")
    @classmethod
    def _clean(cls, value: Any) -> Any:
        return _squash(value)


class FilterConfig(BaseModel):
    """Конфиг фильтра — `commenter_settings.filter_config`.

    Поля всех трёх типов хранятся разом: переключение вкладки в форме не
    стирает уже набранное. Строго проверяется только то, что действует:
    конструктор — в режиме «Модель», и только выбранный тип.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["none", "words", "keywords", "model"] = "none"
    words: str = Field(default="", max_length=MAX_WORDS_CHARS)
    type: Literal["noul", "choice", "score"] = "choice"
    question: str = Field(default="", max_length=MAX_QUESTION_CHARS)
    yes: str = Field(default="", max_length=MAX_CRITERION_CHARS)
    no: str = Field(default="", max_length=MAX_CRITERION_CHARS)
    # сырой потолок — до чистки пустых строк; после неё — MAX_ITEMS
    options: list[FilterOption] = Field(default_factory=list, max_length=100)
    levels: list[str] = Field(default_factory=list, max_length=100)
    threshold: float = DEFAULT_THRESHOLD
    direction: Literal["exclude", "include"] = "exclude"

    @field_validator("question", "yes", "no", mode="before")
    @classmethod
    def _strip(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("options", mode="after")
    @classmethod
    def _options(cls, value: list[FilterOption]) -> list[FilterOption]:
        kept = [o for o in value if o.label or o.when]
        if len(kept) > MAX_ITEMS:
            raise ValueError(f"вариантов больше {MAX_ITEMS}")
        return kept

    @field_validator("levels", mode="before")
    @classmethod
    def _levels(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        kept = [_squash(v) for v in value if not isinstance(v, str) or v.strip()]
        if len(kept) > MAX_ITEMS:
            raise ValueError(f"уровней больше {MAX_ITEMS}")
        for level in kept:
            if isinstance(level, str) and len(level) > MAX_CRITERION_CHARS:
                raise ValueError(f"уровень длиннее {MAX_CRITERION_CHARS} символов")
        return kept

    @field_validator("threshold", mode="after")
    @classmethod
    def _threshold(cls, value: float) -> float:
        if not math.isfinite(value) or not THRESHOLD_MIN <= value <= THRESHOLD_MAX:
            raise ValueError("порог — от 1 до 10")
        if abs(value * 2 - round(value * 2)) > _EPS:
            raise ValueError("порог меняется с шагом 0,5")
        return round(value * 2) / 2

    @field_validator("words", mode="after")
    @classmethod
    def _words(cls, value: str) -> str:
        if len(split_words(value)) > MAX_STOP_WORDS:
            raise ValueError(
                f"стоп-слов больше {MAX_STOP_WORDS}: каждое проверяется на каждом посте"
            )
        return value.strip()

    @model_validator(mode="after")
    def _model_ready(self) -> FilterConfig:
        if self.mode == "keywords" and not split_words(self.words):
            raise ValueError("впишите хотя бы одно ключевое слово")
        if self.mode != "model":
            return self
        if not self.question:
            raise ValueError("напишите вопрос модели")
        if self.type == "choice":
            labels = [o.label for o in self.options]
            if any(not label for label in labels):
                raise ValueError("у варианта нет названия")
            if not MIN_ITEMS <= len(labels) <= MAX_ITEMS:
                raise ValueError(f"вариантов нужно от {MIN_ITEMS} до {MAX_ITEMS}")
            if len({label.casefold() for label in labels}) != len(labels):
                raise ValueError("два варианта с одним названием")
            if not any(o.marked for o in self.options):
                mark = "Пропускать" if self.direction == "exclude" else "Отвечать"
                raise ValueError(f"отметьте хотя бы один вариант «{mark}»")
        if self.type == "score":
            if not MIN_ITEMS <= len(self.levels) <= MAX_ITEMS:
                raise ValueError(f"уровней нужно от {MIN_ITEMS} до {MAX_ITEMS}")
            if len({level.casefold() for level in self.levels}) != len(self.levels):
                raise ValueError("два уровня с одним названием")
        return self

    def words_list(self) -> list[str]:
        """Действующие стоп-слова Комментатора: у «Без фильтра» и у
        «Ключевых слов» Собеседника их нет."""
        return parse_words(self.words) if self.mode in ("words", "model") else []

    def keywords_list(self) -> list[str]:
        """Ключевые слова Собеседника (15.35): в «Ключевых словах» — сам
        фильтр, в «Модели» — необязательный предфильтр."""
        return parse_words(self.words) if self.mode in ("keywords", "model") else []


def keyword_miss(config: FilterConfig, text: str | None) -> str | None:
    """Почему сообщение не прошло ключевые слова Собеседника — или None.

    Слов нет (у «Модели» они необязательны) — предфильтра нет. Бесплатно и
    до модели: решение владельца, «срабатывает первым»."""
    words = config.keywords_list()
    if not words or word_hit(text, words) is not None:
        return None
    return "нет ключевых слов"


def config_error(exc: ValidationError) -> str:
    """Первая причина отказа — по-русски, для ответа API."""
    for error in exc.errors():
        message = str(error.get("msg") or "")
        message = message.removeprefix("Value error, ")
        place = ".".join(str(p) for p in error.get("loc", ()) if p != "__root__")
        if error.get("type") == "value_error" or not place:
            return message
        return f"{place}: {message}"
    return "неверный конфиг фильтра"


def option_key(index: int) -> str:
    """ASCII-ключ варианта: его возвращает модель, сравнение побайтное."""
    return f"option_{index + 1}"


def _describe(option: FilterOption) -> str:
    return f"{option.label} — {option.when}" if option.when else option.label


# --------------------------------------------------------------------------
# Перенос настроек 15.3 и шаблоны
# --------------------------------------------------------------------------


def legacy_config(
    precheck_enabled: bool, skip_categories: str | None, stop_words: str | None
) -> FilterConfig:
    """Конфиг из прежних полей — тем же правилом, что ревизия 0033.

    precheck_enabled → «Модель», «Варианты»: категории пропуска — «Пропускать»,
    «Обычный пост» — без отметки, порог 7, «Отсеивает». Иначе — «Стоп-слова»,
    если они есть, или «Без фильтра». Строка без конфига (её создал старый код
    в окно выкладки) читается этим же правилом.
    """
    cats = [
        c
        for c in decisions.parse_skip_categories(skip_categories)
        if c.casefold() != NORMAL_CATEGORY.casefold()
    ][: MAX_ITEMS - 1]
    words = ", ".join(split_words(stop_words)[:MAX_STOP_WORDS])
    options = [FilterOption(label=c[:MAX_LABEL_CHARS], marked=True) for c in cats]
    options.append(FilterOption(label=NORMAL_CATEGORY))
    # без единой категории модели нечего отсеивать — и звать её незачем
    mode: Literal["none", "words", "model"]
    if precheck_enabled and cats:
        mode = "model"
    else:
        mode = "words" if words else "none"
    return FilterConfig(
        mode=mode,
        words=words,
        type="choice",
        question=decisions.INSTRUCTIONS,
        options=options,
        threshold=DEFAULT_THRESHOLD,
        direction="exclude",
    )


# Собеседник (15.34): «Да/Нет» про ИИ, порог 7,5, «Отбирает». Он же —
# фильтр нового Собеседника и строки без сохранённого конфига.
INTERLOCUTOR_TEMPLATE: dict[str, Any] = {
    "mode": "model",
    "words": "",
    "type": "noul",
    "question": (
        "Это вопрос или просьба о помощи, на которые эксперт по ИИ может "
        "ответить по существу?"
    ),
    "yes": "Спрашивают про ИИ, LLM, нейросети, автоматизацию, промпты, инструменты",
    "no": "Флуд, мемы, реклама, политика, вопрос не про ИИ или уже решён",
    "options": [],
    "levels": [],
    "threshold": 7.5,
    "direction": "include",
}


def commenter_template() -> dict[str, Any]:
    """Шаблон Комментатора — перенос категорий по умолчанию, режим «Модель»."""
    from app.models import DEFAULT_SKIP_CATEGORIES

    return legacy_config(True, DEFAULT_SKIP_CATEGORIES, "").model_dump()


def config_of(settings: Any, stop_words: str | None) -> FilterConfig:
    """Действующий конфиг Комментатора: сохранённый, а без него — перенос
    из прежних полей (`precheck_enabled`, `skip_categories`, стоп-слова
    источника)."""
    if settings is None:
        return legacy_config(False, "", stop_words)
    raw = getattr(settings, "filter_config", None)
    if raw is not None:
        try:
            return FilterConfig.model_validate(raw)
        except ValidationError:
            logger.warning("filter_config не читается — действует перенос")
    return legacy_config(
        bool(settings.precheck_enabled), settings.skip_categories, stop_words
    )


def interlocutor_template() -> FilterConfig:
    return FilterConfig.model_validate(INTERLOCUTOR_TEMPLATE)


def config_for(kind: str, settings: Any, stop_words: str | None) -> FilterConfig:
    """Действующий конфиг источника своего типа: у Собеседника без
    сохранённого (или нечитаемого) конфига — его шаблон, а не перенос полей
    Комментатора: фильтр у него обязателен."""
    if kind != "interlocutor":
        return config_of(settings, stop_words)
    raw = getattr(settings, "filter_config", None)
    if raw is not None:
        try:
            return FilterConfig.model_validate(raw)
        except ValidationError:
            logger.warning("filter_config Собеседника не читается — шаблон")
    return interlocutor_template()


# --------------------------------------------------------------------------
# Запрос
# --------------------------------------------------------------------------


def build_request(config: FilterConfig, state: str) -> dict[str, Any]:
    """Тело `POST /api/alpha/decisions` — без ключа (он в заголовке)."""
    question: dict[str, Any] = {"type": config.type, "instructions": config.question}
    if config.type == "noul":
        criteria = {}
        if config.yes:
            criteria["true"] = config.yes
        if config.no:
            criteria["false"] = config.no
        if criteria:
            question["criteria"] = criteria
    elif config.type == "choice":
        question["criteria"] = {
            option_key(i): _describe(o) for i, o in enumerate(config.options)
        }
    else:
        question["criteria"] = list(config.levels)
    return {
        "model": DECISIONS_MODEL,
        "state": state[:MAX_POST_CHARS],
        "questions": {QUESTION_ID: question},
    }


# --------------------------------------------------------------------------
# Оценка ответа
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class FilterResult:
    """Итог фильтра.

    `passed`: True — дальше (отвечаем), False — пропуск, None — модель не
    ответила (решает вызывающий, см. `lets_through`). `label` — вариант,
    «да» или уровень шкалы; `probability` — вероятность варианта или «да»
    (у шкалы None); `score` — балл шкалы, приведённый к 0–10.
    """

    passed: bool | None
    kind: str
    label: str | None
    probability: float | None
    score: float | None
    reason_text: str
    tokens: int = 0
    threshold_met: bool | None = None
    probabilities: dict[str, float] = field(default_factory=dict)

    @property
    def verdict(self) -> str | None:
        """Короткая запись для журнала (`comment_log.precheck_verdict`)."""
        if self.passed is None or self.label is None:
            return None
        if self.kind == "score" and self.score is not None:
            return f"{self.label} · {_num(self.score)} из 10"[:64]
        return self.label[:64]


def lets_through(result: FilterResult, *, fail_open: bool) -> bool:
    """Идёт ли сообщение дальше. Сбой решает `fail_open`: Комментатор —
    True (комментарий важнее проверки), Собеседник — False (молчит)."""
    return fail_open if result.passed is None else result.passed


def _failed(kind: str, reason: str, tokens: int = 0) -> FilterResult:
    return FilterResult(
        passed=None,
        kind=kind,
        label=None,
        probability=None,
        score=None,
        reason_text=reason,
        tokens=tokens,
    )


def _p(value: object) -> float | None:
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
    for name in ("input_tokens", "output_tokens"):
        v = usage.get(name)
        if isinstance(v, int) and not isinstance(v, bool) and v > 0:
            total += v
    return total


def _prob(p: float) -> str:
    """0.93 → «0,93» — как в журнале 15.3."""
    return f"{p:.2f}".replace(".", ",")


def _num(x: float) -> str:
    """7.0 → «7», 7.5 → «7,5»."""
    text = f"{x:.1f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def _decide(config: FilterConfig, hit: bool) -> bool:
    """Порог пройден → «Отсеивает» пропускает, «Отбирает» пропускает дальше."""
    return hit if config.direction == "include" else not hit


def evaluate(config: FilterConfig, data: object) -> FilterResult:
    """Ответ Decisions → итог по порогу и направлению. Недоверчиво: всё, что
    не совпало с ожидаемой формой, — «нет ответа» (`passed=None`)."""
    kind = config.type
    if not isinstance(data, dict):
        return _failed(kind, "ответ модели не того вида")
    tokens = _tokens(data.get("usage"))
    answers = data.get("answers")
    answer = answers.get(QUESTION_ID) if isinstance(answers, dict) else None
    if not isinstance(answer, dict):
        return _failed(kind, "в ответе модели нет решения", tokens)
    if answer.get("type") == "refusal":
        return _failed(kind, "модель отказалась отвечать", tokens)
    if answer.get("type") != kind:
        return _failed(kind, "ответ модели не того вида", tokens)
    threshold = config.threshold / 10
    if kind == "noul":
        return _noul(config, answer, threshold, tokens)
    if kind == "choice":
        return _choice(config, answer, threshold, tokens)
    return _score(config, answer, tokens)


def _noul(
    config: FilterConfig, answer: dict, threshold: float, tokens: int
) -> FilterResult:
    p = _p(answer.get("noul"))
    if p is None:
        return _failed("noul", "модель не дала вероятность «да»", tokens)
    hit = p >= threshold - _EPS
    sign = "≥" if hit else "<"
    return FilterResult(
        passed=_decide(config, hit),
        kind="noul",
        label="да",
        probability=p,
        score=None,
        reason_text=f"вероятность «да» {_prob(p)} {sign} {_prob(threshold)}",
        tokens=tokens,
        threshold_met=hit,
        probabilities={"да": p, "нет": 1 - p},
    )


def _choice(
    config: FilterConfig, answer: dict, threshold: float, tokens: int
) -> FilterResult:
    keys = {option_key(i): o for i, o in enumerate(config.options)}
    choice = answer.get("choice")
    if not isinstance(choice, str) or choice not in keys:
        return _failed("choice", "модель выбрала неизвестный вариант", tokens)
    raw = answer.get("probabilities")
    probs = raw if isinstance(raw, dict) else {}
    chosen_p = _p(probs.get(choice, answer.get("confidence")))
    if chosen_p is None:
        return _failed("choice", "модель не дала вероятность варианта", tokens)
    by_key = {k: p for k in keys if (p := _p(probs.get(k))) is not None}
    by_key[choice] = chosen_p
    # Порог — у варианта, а не у победителя: «Пропускаем, если «Реклама» ≥
    # 70%». При пороге выше 50% это и есть победитель, как в 15.3.
    marked = [
        (by_key[k], k)
        for k, o in keys.items()
        if o.marked and by_key.get(k) is not None
    ]
    best = max(marked, default=None)
    hit = best is not None and best[0] >= threshold - _EPS
    key, p = (best[1], best[0]) if hit and best else (choice, chosen_p)
    label = keys[key].label
    if hit or config.direction == "exclude":
        reason = f"{label} ({_prob(p)})"
    else:
        reason = (
            f"ни один вариант «Отвечать» не набрал {_prob(threshold)}: "
            f"{label} ({_prob(p)})"
        )
    return FilterResult(
        passed=_decide(config, hit),
        kind="choice",
        label=label,
        probability=p,
        score=None,
        reason_text=reason,
        tokens=tokens,
        threshold_met=hit,
        probabilities={keys[k].label: v for k, v in by_key.items()},
    )


def _score(config: FilterConfig, answer: dict, tokens: int) -> FilterResult:
    raw = answer.get("score")
    top = len(config.levels) - 1
    if isinstance(raw, bool) or not isinstance(raw, int | float) or top < 1:
        return _failed("score", "модель не дала балл", tokens)
    value = float(raw)
    if not math.isfinite(value) or not -_EPS <= value <= top + _EPS:
        return _failed("score", "балл модели вне шкалы", tokens)
    value = min(max(value, 0.0), float(top))
    scaled = value / top * 10
    hit = scaled >= config.threshold - _EPS
    sign = "≥" if hit else "<"
    label = config.levels[round(value)]
    probs = answer.get("probabilities")
    shown: dict[str, float] = {}
    if isinstance(probs, dict):
        for k, v in probs.items():
            p = _p(v)
            name = str(k)
            if name.isdigit() and int(name) <= top:
                name = config.levels[int(name)]
            if p is not None and name in config.levels:
                shown[name] = p
    return FilterResult(
        passed=_decide(config, hit),
        kind="score",
        label=label,
        probability=None,
        score=scaled,
        reason_text=f"балл {_num(scaled)} из 10 {sign} {_num(config.threshold)}",
        tokens=tokens,
        threshold_met=hit,
        probabilities=shown,
    )


# --------------------------------------------------------------------------
# Вызов
# --------------------------------------------------------------------------

Ask = Callable[..., Awaitable[dict | None]]


async def decide(
    config: FilterConfig,
    state: str | None,
    *,
    api_key: str | None,
    base_url: str | None = None,
    ask: Ask | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> FilterResult:
    """Спросить d1.2-ultra и оценить ответ. Исключения наружу не выходят.

    `state` — что видит модель: текст поста (у Собеседника — сообщение с
    контекстом). Нет ключа или текста — сбой без сетевого вызова.
    """
    kind = config.type
    if not api_key:
        return _failed(kind, "нет ключа OpenRouter")
    text = (state or "").strip()[:MAX_POST_CHARS]
    if not text:
        return _failed(kind, "пустой текст")
    call = ask or partial(decisions.ask, transport=transport)
    try:
        data = await call(
            build_request(config, text), api_key=api_key, base_url=base_url
        )
    except decisions.DecisionsError as exc:
        return _failed(kind, f"модель не ответила: {exc}")
    except Exception as exc:  # noqa: BLE001 — фильтр не роняет вызывающего
        logger.warning("фильтр: %s", type(exc).__name__)
        return _failed(kind, "модель не ответила")
    if data is None:
        return _failed(kind, "модель не ответила")
    result = evaluate(config, data)
    if result.passed is None:
        logger.info("фильтр: %s", result.reason_text)
    return result


def describe_result(result: FilterResult) -> dict[str, Any]:
    """Итог для «Проверить на примере»: ответ, вероятности, порог, исход."""
    if result.passed is None:
        outcome = "сбой"
    else:
        outcome = "дальше" if result.passed else "пропуск"
    return {
        "passed": result.passed,
        "outcome": outcome,
        "kind": result.kind,
        "label": result.label,
        "probability": result.probability,
        "score": result.score,
        "threshold_met": result.threshold_met,
        "probabilities": dict(result.probabilities),
        "reason": result.reason_text,
        "tokens": result.tokens,
    }
