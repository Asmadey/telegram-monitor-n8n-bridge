"""Единый фильтр перед ответом: конфиг, три типа решений, перенос (15.31).

Решения владельца (2026-12-05, `docs/PLAN.md`, «Следующее: единый фильтр»):

- у Комментатора один блок «Фильтр перед ответом»: «Без фильтра · Стоп-слова ·
  Модель d1.2-ultra»; конфиг — `commenter_settings.filter_config` (JSON);
- стоп-слова — через запятую, совпадение — подстрока без учёта регистра;
  старые построчные списки читаются как раньше;
- модель: «Да/Нет» (`noul`), «Варианты» (`choice`), «Шкала» (`score`), порог
  1–10 с шагом 0,5 (для noul/choice — вероятность, 7,5 = 75%; для шкалы —
  балл, приведённый к 0–10), направление «Отсеивает» / «Отбирает»;
- сбой модели — `passed=None`; Комментатор пропускает шаг (fail-open),
  Собеседник будет молчать (fail-closed) — решает вызывающий;
- перенос: precheck_enabled → «Модель», «Варианты» из категорий пропуска,
  порог 7, «Отсеивает»; без проверки, но со стоп-словами — «Стоп-слова»;
  иначе — «Без фильтра». Старые колонки остаются (expand).

Регрессия: Комментатор с перенесённым конфигом на тех же ответах модели
ведёт себя как раньше (test_172, test_176).
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, inspect, select, text
from test_175_commenter_listener import (
    ListenerGateway,
    _commenter,
    _event,
    _jobs,
    _listener,
    _msg,
    _pool,
    _worker,
)
from test_176_commenter_pipeline import (
    Writer,
    _enqueue,
    _harness,
    _one,
    _run,
    _seed,
)

from app.models import DEFAULT_SKIP_CATEGORIES, CommenterSettings

ROOT = Path(__file__).resolve().parents[1]
QID = "filter"
KEY = "sk-" + "or-v1-" + "0a1b2c3d4e5f6789" * 2
CATS = ["Реклама", "Розыгрыш", "Продажа курса или услуги", "Репост чужого канала"]


def _pf():
    """Модуль фильтра — через поиск: в красной фазе тест падает на assert."""
    spec = importlib.util.find_spec("app.services.post_filter")
    assert spec is not None, "нет модуля app/services/post_filter.py"
    return importlib.import_module("app.services.post_filter")


def _cfg(**over):
    base = {
        "mode": "model",
        "type": "choice",
        "question": "Что это за пост?",
        "options": [
            {"label": "Реклама", "when": "продают товар", "marked": True},
            {"label": "Обычный пост", "when": "", "marked": False},
        ],
        "threshold": 7,
        "direction": "exclude",
    }
    base.update(over)
    return _pf().FilterConfig.model_validate(base)


def _noul(**over):
    base = {"type": "noul", "question": "Это вопрос про ИИ?", "yes": "про LLM"}
    return _cfg(**{**base, "no": "флуд", **over})


def _score(**over):
    base = {"type": "score", "question": "Насколько пост про ИИ?"}
    return _cfg(**{**base, "levels": ["Не про ИИ", "Немного", "Про ИИ"], **over})


# --------------------------------------------------------------------------
# Ответы Decisions
# --------------------------------------------------------------------------


def _choice_reply(body: dict, label: str, p: float, tokens: int = 30) -> dict:
    crit = body["questions"][QID]["criteria"]
    key = next(k for k, v in crit.items() if v.startswith(label))
    rest = (1 - p) / max(len(crit) - 1, 1)
    return {
        "answers": {
            QID: {
                "type": "choice",
                "choice": key,
                "probabilities": {k: (p if k == key else rest) for k in crit},
                "confidence": p,
            }
        },
        "usage": {"input_tokens": tokens, "output_tokens": 0},
    }


def _noul_reply(p: float) -> dict:
    return {
        "answers": {QID: {"type": "noul", "noul": p, "confidence": 0.9}},
        "usage": {"input_tokens": 400, "output_tokens": 20},
    }


def _score_reply(score: float) -> dict:
    return {
        "answers": {QID: {"type": "score", "score": score, "confidence": 0.8}},
        "usage": {"input_tokens": 400, "output_tokens": 20},
    }


# --------------------------------------------------------------------------
# Стоп-слова
# --------------------------------------------------------------------------


def test_words_split_by_commas_and_by_lines():
    pf = _pf()
    assert pf.parse_words("Ваканси, курс ,  ,казино") == ["ваканси", "курс", "казино"]
    # старые построчные — как раньше
    assert pf.parse_words("казино\nставки\n\n") == ["казино", "ставки"]
    assert pf.parse_words("казино, ставки\nКазино") == ["казино", "ставки"]
    assert pf.parse_words("") == [] and pf.parse_words(None) == []


def test_words_match_as_part_of_the_text_ignoring_case():
    pf = _pf()
    words = pf.parse_words("ваканси")
    assert pf.word_hit("Открыта ВАКАНСИЯ разработчика", words) == "ваканси"
    assert pf.word_hit("Новый релиз", words) is None


# --------------------------------------------------------------------------
# Конфиг
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "over",
    [
        pytest.param({"question": "  "}, id="no-question"),
        pytest.param({"question": "я" * 2001}, id="long-question"),
        pytest.param(
            {"options": [{"label": "Реклама", "marked": True}]}, id="one-option"
        ),
        pytest.param(
            {"options": [{"label": f"В{i}", "marked": i == 0} for i in range(11)]},
            id="eleven-options",
        ),
        pytest.param(
            {
                "options": [
                    {"label": "Реклама", "marked": True},
                    {"label": "реклама", "marked": False},
                ]
            },
            id="duplicate-option",
        ),
        pytest.param(
            {
                "options": [
                    {"label": "Реклама", "marked": False},
                    {"label": "Обычный", "marked": False},
                ]
            },
            id="nothing-marked",
        ),
        pytest.param({"threshold": 7.3}, id="threshold-step"),
        pytest.param({"threshold": 0.5}, id="threshold-low"),
        pytest.param({"threshold": 10.5}, id="threshold-high"),
        pytest.param({"direction": "sideways"}, id="direction"),
        pytest.param({"type": "maybe"}, id="type"),
        pytest.param({"type": "score", "levels": ["Один"]}, id="one-level"),
    ],
)
def test_a_broken_model_config_is_refused(over):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _cfg(**over)


def test_too_many_words_are_refused():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        _cfg(mode="words", words=", ".join(f"слово{i}" for i in range(101)))


def test_without_the_model_an_unfinished_constructor_is_kept():
    """«Без фильтра» и «Стоп-слова» конструктор не используют: недописанный
    вариант не мешает сохранить слова."""
    cfg = _cfg(mode="words", words="казино", question="", options=[])
    assert cfg.mode == "words"


def test_empty_rows_are_dropped():
    cfg = _cfg(
        options=[
            {"label": "Реклама", "marked": True},
            {"label": "  ", "when": "", "marked": False},
            {"label": "Обычный пост"},
        ]
    )
    assert [o.label for o in cfg.options] == ["Реклама", "Обычный пост"]


# --------------------------------------------------------------------------
# Запрос — точный JSON
# --------------------------------------------------------------------------


def test_choice_request():
    body = _pf().build_request(_cfg(), "Купите курс")
    assert body == {
        "model": "liquid/d1.2-ultra",
        "state": "Купите курс",
        "questions": {
            QID: {
                "type": "choice",
                "instructions": "Что это за пост?",
                "criteria": {
                    "option_1": "Реклама — продают товар",
                    "option_2": "Обычный пост",
                },
            }
        },
    }


def test_noul_request():
    body = _pf().build_request(_noul(), "Как настроить RAG?")
    assert body == {
        "model": "liquid/d1.2-ultra",
        "state": "Как настроить RAG?",
        "questions": {
            QID: {
                "type": "noul",
                "instructions": "Это вопрос про ИИ?",
                "criteria": {"true": "про LLM", "false": "флуд"},
            }
        },
    }
    # «Да, когда…» и «Нет, когда…» необязательны: пустые не едут
    bare = _pf().build_request(_noul(yes="", no=""), "т")
    assert "criteria" not in bare["questions"][QID]


def test_score_request():
    body = _pf().build_request(_score(), "Пост")
    assert body["questions"] == {
        QID: {
            "type": "score",
            "instructions": "Насколько пост про ИИ?",
            "criteria": ["Не про ИИ", "Немного", "Про ИИ"],
        }
    }
    keys = list(_pf().build_request(_cfg(), "т")["questions"][QID]["criteria"])
    assert all(k.isascii() and k.isidentifier() for k in keys)


# --------------------------------------------------------------------------
# Оценка ответа
# --------------------------------------------------------------------------


def _eval(cfg, reply):
    return _pf().evaluate(cfg, reply)


@pytest.mark.parametrize(
    ("direction", "p", "passed"),
    [
        ("exclude", 0.93, False),  # уверенно «Реклама» — пропуск
        ("exclude", 0.6, True),  # сомнение — дальше
        ("include", 0.93, True),  # уверенно «Отвечать» — дальше
        ("include", 0.6, False),  # сомнение — пропуск
    ],
)
def test_choice_by_direction(direction, p, passed):
    cfg = _cfg(direction=direction)
    body = _pf().build_request(cfg, "т")
    result = _eval(cfg, _choice_reply(body, "Реклама", p))
    assert result.passed is passed, result
    assert result.kind == "choice"
    assert result.label == "Реклама"
    assert result.probability == pytest.approx(p)
    assert result.probabilities["Реклама"] == pytest.approx(p)
    assert result.reason_text


def test_choice_unmarked_winner_never_hits():
    cfg = _cfg()
    body = _pf().build_request(cfg, "т")
    result = _eval(cfg, _choice_reply(body, "Обычный пост", 0.95))
    assert result.passed is True and result.label == "Обычный пост"
    included = _cfg(direction="include")
    result = _eval(included, _choice_reply(body, "Обычный пост", 0.95))
    assert result.passed is False, "неотмеченный вариант в «Отбирает» пропустил"


def test_choice_threshold_is_inclusive_and_skip_reason_reads_as_before():
    cfg = _cfg()
    body = _pf().build_request(cfg, "т")
    result = _eval(cfg, _choice_reply(body, "Реклама", 0.7))
    assert result.passed is False
    assert result.reason_text == "Реклама (0,70)"


@pytest.mark.parametrize(
    ("direction", "p", "passed"),
    [
        ("exclude", 0.82, False),
        ("exclude", 0.4, True),
        ("include", 0.82, True),
        ("include", 0.4, False),
    ],
)
def test_noul_by_direction(direction, p, passed):
    cfg = _noul(direction=direction, threshold=7.5)
    result = _eval(cfg, _noul_reply(p))
    assert result.passed is passed, result
    assert result.kind == "noul"
    assert result.label == "да"
    assert result.probability == pytest.approx(p)
    assert result.probabilities == pytest.approx({"да": p, "нет": 1 - p})


def test_noul_threshold_is_a_probability():
    cfg = _noul(direction="include", threshold=7.5)
    assert _eval(cfg, _noul_reply(0.75)).passed is True
    assert _eval(cfg, _noul_reply(0.74)).passed is False


@pytest.mark.parametrize(
    ("direction", "score", "passed"),
    [
        ("include", 1.6, True),  # 1,6 из 0..2 → 8 из 10 ≥ 7
        ("include", 1.0, False),  # 5 из 10
        ("exclude", 1.6, False),
        ("exclude", 1.0, True),
    ],
)
def test_score_by_direction(direction, score, passed):
    cfg = _score(direction=direction, threshold=7)
    result = _eval(cfg, _score_reply(score))
    assert result.passed is passed, result
    assert result.kind == "score"
    assert result.score == pytest.approx(score / 2 * 10)


def test_score_is_scaled_to_ten():
    cfg = _score(direction="include", threshold=7)
    assert _eval(cfg, _score_reply(1.4)).passed is True  # ровно 7
    assert _eval(cfg, _score_reply(2)).score == pytest.approx(10)
    assert _eval(cfg, _score_reply(0)).score == pytest.approx(0)


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param({"answers": {QID: {"type": "refusal"}}}, id="refusal"),
        pytest.param({}, id="empty"),
        pytest.param({"answers": None}, id="no-answers"),
        pytest.param([1, 2], id="list"),
        pytest.param({"answers": {QID: {"type": "noul", "noul": 1.5}}}, id="bad-p"),
        pytest.param({"answers": {QID: {"type": "noul", "noul": "0.9"}}}, id="str-p"),
        pytest.param({"answers": {QID: {"type": "choice", "choice": "x"}}}, id="type"),
    ],
)
def test_refusal_and_garbage_are_no_answer(reply):
    result = _eval(_noul(), reply)
    assert result.passed is None
    assert result.reason_text


def test_score_out_of_range_is_no_answer():
    assert _eval(_score(), _score_reply(3.5)).passed is None
    assert _eval(_score(), _score_reply(-1)).passed is None


def test_unknown_choice_is_no_answer():
    reply = {"answers": {QID: {"type": "choice", "choice": "nope", "confidence": 1}}}
    assert _eval(_cfg(), reply).passed is None


def test_failure_is_resolved_by_the_caller():
    """Комментатор — fail-open, Собеседник — fail-closed: параметр вызова."""
    pf = _pf()
    failed = pf.FilterResult(
        passed=None,
        kind="noul",
        label=None,
        probability=None,
        score=None,
        reason_text="модель не ответила",
    )
    assert pf.lets_through(failed, fail_open=True) is True
    assert pf.lets_through(failed, fail_open=False) is False
    ok = pf.FilterResult(
        passed=False,
        kind="noul",
        label="да",
        probability=0.9,
        score=None,
        reason_text="",
    )
    assert pf.lets_through(ok, fail_open=True) is False


@pytest.mark.asyncio
async def test_decide_over_the_network():
    pf = _pf()
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_noul_reply(0.9))

    cfg = _noul(direction="include")
    result = await pf.decide(
        cfg, "Как настроить RAG?", api_key=KEY, transport=httpx.MockTransport(handler)
    )
    assert result.passed is True and result.tokens == 420
    assert str(seen[0].url) == "https://openrouter.ai/api/alpha/decisions"
    assert seen[0].headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(seen[0].content) == pf.build_request(cfg, "Как настроить RAG?")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 429, 500])
async def test_decide_failure_is_no_answer(status):
    pf = _pf()
    transport = httpx.MockTransport(lambda r: httpx.Response(status, json={}))
    result = await pf.decide(_noul(), "т", api_key=KEY, transport=transport)
    assert result.passed is None and result.reason_text


@pytest.mark.asyncio
async def test_decide_without_key_or_text_makes_no_request():
    pf = _pf()
    seen = []
    transport = httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200))
    assert (
        await pf.decide(_noul(), "т", api_key="", transport=transport)
    ).passed is None
    assert (
        await pf.decide(_noul(), "  ", api_key=KEY, transport=transport)
    ).passed is None
    assert seen == []


# --------------------------------------------------------------------------
# Перенос сохранённых настроек
# --------------------------------------------------------------------------


def test_legacy_precheck_becomes_choice_options():
    cfg = _pf().legacy_config(True, DEFAULT_SKIP_CATEGORIES, "казино\nставки")
    assert cfg.mode == "model"
    assert cfg.type == "choice"
    assert cfg.direction == "exclude"
    assert cfg.threshold == 7
    assert [(o.label, o.marked) for o in cfg.options] == [
        *[(c, True) for c in CATS],
        ("Обычный пост", False),
    ]
    assert _pf().parse_words(cfg.words) == ["казино", "ставки"]


def test_legacy_without_precheck():
    pf = _pf()
    assert pf.legacy_config(False, DEFAULT_SKIP_CATEGORIES, "казино").mode == "words"
    assert pf.legacy_config(False, DEFAULT_SKIP_CATEGORIES, "").mode == "none"


def test_legacy_edited_categories_are_kept():
    cfg = _pf().legacy_config(True, "Вакансии\nРеклама", "")
    assert [(o.label, o.marked) for o in cfg.options] == [
        ("Вакансии", True),
        ("Реклама", True),
        ("Обычный пост", False),
    ]


def _revision() -> Path:
    found = sorted((ROOT / "alembic" / "versions").glob("0033_*.py"))
    assert found, "нет ревизии 0033 с filter_config"
    return found[0]


def test_revision_0033_only_expands():
    body = _revision().read_text("utf-8")
    assert 'down_revision = "0032_comment_drafts"' in body
    upgrade = body[body.find("def upgrade") : body.find("def downgrade")]
    for verb in ("drop_column", "drop_table", "alter_column", "drop_index"):
        assert verb not in upgrade, f"ревизия не только добавляет: {verb}"
    assert "filter_config" in upgrade
    down = next(
        n
        for n in ast.parse(body).body
        if isinstance(n, ast.FunctionDef) and n.name == "downgrade"
    )
    assert any(isinstance(n, ast.Raise) for n in ast.walk(down))


def test_revision_moves_the_three_cases(tmp_path):
    """Ревизия на схеме «до»: те таблицы и колонки, что она читает и пишет."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    spec = importlib.util.spec_from_file_location("rev_0033", _revision())
    assert spec and spec.loader
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)

    engine = create_engine(f"sqlite:///{tmp_path}/rev.db")
    rows = {
        # id: (precheck, категории, стоп-слова источника)
        1: (1, DEFAULT_SKIP_CATEGORIES, "казино\nставки"),
        2: (1, "Вакансии\nРеклама", ""),
        3: (0, DEFAULT_SKIP_CATEGORIES, "казино"),
        4: (0, DEFAULT_SKIP_CATEGORIES, ""),
    }
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE monitors (id INTEGER PRIMARY KEY, "
                "stop_words TEXT NOT NULL DEFAULT '')"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE commenter_settings (id INTEGER PRIMARY KEY, "
                "monitor_id INTEGER NOT NULL, precheck_enabled BOOLEAN NOT NULL, "
                "skip_categories TEXT NOT NULL)"
            )
        )
        for i, (precheck, cats, words) in rows.items():
            conn.execute(
                text("INSERT INTO monitors (id, stop_words) VALUES (:i, :w)"),
                {"i": i, "w": words},
            )
            conn.execute(
                text(
                    "INSERT INTO commenter_settings (id, monitor_id, "
                    "precheck_enabled, skip_categories) VALUES (:i, :i, :p, :c)"
                ),
                {"i": i, "p": precheck, "c": cats},
            )
        context = MigrationContext.configure(conn)
        with Operations.context(context):
            revision.upgrade()

    try:
        with engine.begin() as conn:
            columns = {
                c["name"] for c in inspect(conn).get_columns("commenter_settings")
            }
            assert {"filter_config", "precheck_enabled", "skip_categories"} <= columns
            got = {
                row.id: json.loads(row.filter_config)
                for row in conn.execute(
                    text("SELECT id, filter_config FROM commenter_settings")
                )
            }
            old = conn.execute(
                text("SELECT precheck_enabled, skip_categories FROM commenter_settings")
            ).all()
            assert len(old) == 4, "старые колонки тронуты"
    finally:
        engine.dispose()

    assert [got[i]["mode"] for i in (1, 2, 3, 4)] == ["model", "model", "words", "none"]
    pf = _pf()
    for i, (precheck, cats, words) in rows.items():
        expected = pf.legacy_config(bool(precheck), cats, words).model_dump()
        assert got[i] == expected, f"строка {i}: перенос разошёлся с кодом"
    # перенесённый конфиг читается моделью приложения
    pf.FilterConfig.model_validate(got[1])


def test_the_model_knows_the_column():
    column = CommenterSettings.__table__.columns.get("filter_config")
    assert column is not None, "у CommenterSettings нет filter_config"
    assert column.nullable, "expand: старый код вставляет строки без поля"


# --------------------------------------------------------------------------
# Конвейер Комментатора
# --------------------------------------------------------------------------


class Ask:
    """Подмена вызова Decisions: тело запроса → ответ API (или None)."""

    def __init__(self, reply):
        self.reply = reply
        self.bodies: list[dict] = []

    async def __call__(self, body, *, api_key, base_url=None, **kw):
        self.bodies.append(body)
        return self.reply(body) if callable(self.reply) else self.reply


async def _set_filter(db, settings, cfg) -> None:
    settings.filter_config = cfg.model_dump() if hasattr(cfg, "model_dump") else cfg
    await db.commit()


async def _pipeline_run(db, db_engine, user, cfg, reply, *, text="Пост о сроках"):
    source, channel, settings = await _seed(db, user)
    await _set_filter(db, settings, cfg)
    await _enqueue(db, user, source, channel, text=text)
    h = _harness(db_engine)
    ask = Ask(reply)
    h.worker.commenter.decisions = ask
    writer = Writer()
    await _run(h, db, writer)
    return await _one(db, user), ask, writer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("label", "p", "status"),
    [
        ("Реклама", 0.93, "skipped"),
        ("Реклама", 0.6, "sent"),
        ("Обычный пост", 0.9, "sent"),
    ],
)
async def test_moved_config_behaves_as_before(
    _env, db, db_engine, user, label, p, status
):
    cfg = _pf().legacy_config(True, DEFAULT_SKIP_CATEGORIES, "")
    entry, ask, writer = await _pipeline_run(
        db, db_engine, user, cfg, lambda body: _choice_reply(body, label, p)
    )
    assert ask.bodies, "фильтр не вызван"
    assert entry.status == status, (entry.status, entry.skip_reason, entry.error)
    assert entry.precheck_verdict == label
    assert entry.precheck_probability == pytest.approx(p)
    if status == "skipped":
        assert entry.skip_reason == f"Пропущен: {label} (0,93)"
        assert not writer.calls
        assert entry.model == "liquid/d1.2-ultra"


@pytest.mark.asyncio
async def test_noul_skip_is_journaled_in_plain_words(_env, db, db_engine, user):
    entry, _, writer = await _pipeline_run(
        db, db_engine, user, _noul(threshold=7.5), _noul_reply(0.82)
    )
    assert entry.status == "skipped"
    assert entry.precheck_verdict == "да"
    assert entry.precheck_probability == pytest.approx(0.82)
    assert "«да»" in entry.skip_reason and "0,82" in entry.skip_reason, (
        entry.skip_reason
    )
    assert not writer.calls


@pytest.mark.asyncio
async def test_score_verdict_is_journaled(_env, db, db_engine, user):
    entry, _, _ = await _pipeline_run(
        db, db_engine, user, _score(direction="include"), _score_reply(0.4)
    )
    assert entry.status == "skipped", (entry.status, entry.error)
    assert "2" in (entry.precheck_verdict or ""), entry.precheck_verdict
    assert "балл" in entry.skip_reason


@pytest.mark.asyncio
async def test_commenter_failure_lets_the_post_through(_env, db, db_engine, user):
    """Сбой d1.2-ultra у Комментатора — шаг пропускается даже в «Отбирает»."""
    entry, ask, writer = await _pipeline_run(
        db, db_engine, user, _noul(direction="include"), None
    )
    assert ask.bodies
    assert entry.status == "sent", (entry.status, entry.skip_reason)
    assert "проверк" in (entry.error or "").lower(), "сбой не отмечен в журнале"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["none", "words"])
async def test_without_the_model_decisions_are_not_called(
    _env, db, db_engine, user, mode
):
    entry, ask, _ = await _pipeline_run(
        db, db_engine, user, _cfg(mode=mode, words="зззз"), None
    )
    assert not ask.bodies, f"Decisions вызван в режиме {mode}"
    assert entry.status == "sent"


@pytest.mark.asyncio
async def test_the_stored_config_wins_over_the_old_switch(_env, db, db_engine, user):
    """precheck_enabled остался true, но владелец выбрал «Без фильтра»."""
    source, channel, settings = await _seed(db, user, precheck=True)
    await _set_filter(db, settings, _cfg(mode="none"))
    await _enqueue(db, user, source, channel)
    h = _harness(db_engine)
    ask = Ask(None)
    h.worker.commenter.decisions = ask
    await _run(h, db, Writer())
    assert not ask.bodies


# --------------------------------------------------------------------------
# Слушатель: стоп-слова из фильтра
# --------------------------------------------------------------------------


async def _listen(db, db_engine, user, cfg, stop_words=""):
    source = await _commenter(db, user, stop_words=stop_words)
    settings = await db.scalar(
        select(CommenterSettings).where(CommenterSettings.monitor_id == source.id)
    )
    if cfg is not None:
        await _set_filter(db, settings, cfg)
    pool = _pool()
    worker = _worker(db_engine, pool, ListenerGateway(pool))
    await _listener(worker).reconcile(db)
    return pool._entries[user.id].client.handlers[0][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["words", "model"])
async def test_comma_words_stop_the_post(db, db_engine, user, mode):
    handler = await _listen(
        db, db_engine, user, _cfg(mode=mode, words="казино, ставки")
    )
    await handler(_event(_msg(7, text="Лучшие СТАВКИ недели")))
    assert await _jobs(db) == [], f"стоп-слово режима {mode} не сработало"


@pytest.mark.asyncio
async def test_words_do_nothing_without_a_filter(db, db_engine, user):
    handler = await _listen(db, db_engine, user, _cfg(mode="none", words="ставки"))
    await handler(_event(_msg(7, text="Лучшие ставки недели")))
    assert len(await _jobs(db)) == 1, "«Без фильтра» отсеял пост"


@pytest.mark.asyncio
async def test_old_line_words_still_work_without_a_config(db, db_engine, user):
    handler = await _listen(db, db_engine, user, None, stop_words="казино\nставки")
    await handler(_event(_msg(7, text="Ставки на спорт")))
    assert await _jobs(db) == []
