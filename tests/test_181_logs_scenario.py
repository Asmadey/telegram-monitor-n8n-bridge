"""Вкладка «Логи»: сценарий, фильтр, события Комментатора, ссылки (задача 15.12).

Решения владельца, которые держит тест.

1. API журнала отдаёт `scenario` каждой записи и фильтрует по нему
   (`?scenario=digest|commenter`). Неизвестный сценарий — 422, а не пустой
   список: опечатка в фильтре не должна выглядеть как «событий нет».
2. Чужие записи не видны и через фильтр — изоляция тенантов.
3. Колонка «Сценарий» — тот же бейдж «Сводка» / «Комментатор», что на карточке
   источника. Бейдж живёт в общем модуле (`render.js`), а не второй таблицей
   подписей во вкладке.
4. Каждое событие Комментатора (`COMMENTER_*` в коде) показано русским
   названием. Константы собираются из `app/`, а не перечисляются здесь: новое
   событие без названия ломает тест, а не показывает пользователю код.
5. Ссылки на пост и комментарий в «Деталях» кликабельны. Их достаёт СЕРВЕР
   строгим шаблоном `https://t.me/...` в отдельное поле `links`; интерфейс
   превращает в ссылку только эти строки и только со схемой https. Свободный
   текст деталей ссылкой не становится никогда: `javascript:` в деталях —
   обычный экранированный текст.
"""

import json
import pathlib
import re
import shutil
import subprocess

import pytest
from conftest import act_as

from app.api import journal
from app.models import LogEntry

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP = ROOT / "app"
STATIC = ROOT / "static"
LOGS_JS = (STATIC / "js" / "logs.js").read_text(encoding="utf-8")
RENDER_JS = (STATIC / "js" / "render.js").read_text(encoding="utf-8")
INDEX = (STATIC / "index.html").read_text(encoding="utf-8")

POST = "https://t.me/somechan/42"
COMMENT = "https://t.me/somechan/42?comment=777"


def log_links(details):
    fn = getattr(journal, "log_links", None)
    assert fn is not None, "сервер не достаёт ссылки из деталей (нет log_links)"
    return fn(details)


def _commenter_events() -> set[str]:
    """Все значения событий Комментатора, записанные строкой в коде `app/`."""
    found: set[str] = set()
    for path in APP.rglob("*.py"):
        found |= set(
            # и Собеседника (15.37): его события — в той же вкладке «Логи»
            re.findall(
                r"[\"']((?:COMMENTER|INTERLOCUTOR)_[A-Z_]+)[\"']",
                path.read_text("utf-8"),
            )
        )
    return found


# --------------------------------------------------------------------------
# API: сценарий, фильтр, 422, изоляция
# --------------------------------------------------------------------------


async def _entry(db, user_id: int, scenario: str, details: str = "") -> int:
    entry = LogEntry(
        user_id=user_id,
        event_type="COMMENTER_SENT" if scenario == "commenter" else "SCHEDULER_POLL",
        status="SUCCESS",
        details=details or scenario,
        scenario=scenario,
    )
    db.add(entry)
    await db.commit()
    return entry.id


@pytest.mark.asyncio
async def test_api_returns_scenario_of_every_entry(anon_client, db, user):
    digest = await _entry(db, user.id, "digest")
    commenter = await _entry(db, user.id, "commenter")
    await act_as(anon_client, db, user)

    resp = await anon_client.get("/api/logs")

    assert resp.status_code == 200, resp.text
    got = {e["id"]: e.get("scenario") for e in resp.json()["logs"]}
    assert got.get(digest) == "digest", "запись сводки отдана без сценария"
    assert got.get(commenter) == "commenter", "запись Комментатора без сценария"


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["digest", "commenter"])
async def test_filter_by_scenario(anon_client, db, user, scenario):
    await _entry(db, user.id, "digest")
    await _entry(db, user.id, "digest")
    await _entry(db, user.id, "commenter")
    await act_as(anon_client, db, user)

    resp = await anon_client.get(f"/api/logs?scenario={scenario}")

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["logs"], "фильтр вернул пусто при записях этого сценария"
    assert {e.get("scenario") for e in data["logs"]} == {scenario}, (
        "фильтр по сценарию пропустил записи другого сценария"
    )
    expected = 2 if scenario == "digest" else 1
    assert data["total"] == expected, (
        "счётчик «всего» считает без фильтра — «Загрузить ещё» листает мимо"
    )


@pytest.mark.asyncio
async def test_unknown_scenario_is_422(anon_client, db, user):
    await act_as(anon_client, db, user)

    resp = await anon_client.get("/api/logs?scenario=digets")

    assert resp.status_code == 422, (
        f"неизвестный сценарий → {resp.status_code}: опечатка выглядела бы "
        "как «событий нет»"
    )


@pytest.mark.asyncio
async def test_foreign_entries_are_not_visible_through_filter(
    anon_client, db, user_a, user_b
):
    await _entry(db, user_a.id, "commenter", details=f"Пост: {POST}")
    await act_as(anon_client, db, user_b)

    resp = await anon_client.get("/api/logs?scenario=commenter")

    assert resp.status_code == 200, resp.text
    assert resp.json()["logs"] == [] and resp.json()["total"] == 0, (
        "фильтр сценария показал записи чужого кабинета"
    )


@pytest.mark.asyncio
async def test_api_returns_extracted_links(anon_client, db, user):
    entry = await _entry(
        db, user.id, "commenter", details=f"Пост: {POST}. Комментарий: {COMMENT}"
    )
    await act_as(anon_client, db, user)

    resp = await anon_client.get("/api/logs?scenario=commenter")

    row = next(e for e in resp.json()["logs"] if e["id"] == entry)
    assert row.get("links") == [
        {"kind": "post", "url": POST},
        {"kind": "comment", "url": COMMENT},
    ], "API не отдал ссылки на пост и комментарий отдельным полем"


# --------------------------------------------------------------------------
# Ссылки: строгий шаблон на сервере
# --------------------------------------------------------------------------


def test_links_are_extracted_by_strict_pattern():
    details = f"Пост: {POST}. Комментарий: {COMMENT}"
    assert log_links(details) == [
        {"kind": "post", "url": POST},
        {"kind": "comment", "url": COMMENT},
    ]
    # приватный канал — t.me/c/<id>/<post>
    assert log_links("Пост: https://t.me/c/123456/7") == [
        {"kind": "post", "url": "https://t.me/c/123456/7"}
    ]
    # одна ссылка дважды — одна запись
    assert log_links(f"{POST} и снова {POST}") == [{"kind": "post", "url": POST}]


@pytest.mark.parametrize(
    "details",
    [
        "javascript:alert(1)",
        'Пост: javascript:alert(document.cookie)//https://t.me/x/1"',
        "Пост: http://t.me/somechan/42",  # не https
        "Пост: https://evil.example/somechan/42",
        "Пост: https://t.me.evil.example/somechan/42",
        'Пост: https://t.me/x/1"onmouseover="alert(1)',
        None,
        "",
    ],
)
def test_nothing_but_t_me_https_becomes_a_link(details):
    for link in log_links(details):
        assert re.fullmatch(
            r"https://t\.me/[A-Za-z0-9_]+(/[A-Za-z0-9_]+)*(\?comment=\d+)?",
            link["url"],
        ), f"в ссылку попало лишнее: {link['url']!r}"
        assert link["url"].startswith("https://t.me/")


# --------------------------------------------------------------------------
# Интерфейс: колонка, фильтр, бейдж, названия событий
# --------------------------------------------------------------------------


def test_table_has_scenario_column_and_filter():
    assert "<th" in INDEX and ">Сценарий</th>" in INDEX, "нет колонки «Сценарий»"
    select = re.search(
        r'<select id="filterLogScenario"[^>]*>(.*?)</select>', INDEX, re.S
    )
    assert select, "нет фильтра по сценарию над журналом"
    options = dict(
        (v, t.strip())
        for v, t in re.findall(r'<option value="([^"]*)">([^<]*)</option>', select[1])
    )
    # третий сценарий — «Собеседник» (15.37)
    assert options == {
        "ALL": "Все",
        "digest": "Сводка",
        "commenter": "Комментатор",
        "interlocutor": "Собеседник",
    }, f"фильтр сценария: {options}"
    assert "filterLogScenario" in LOGS_JS and "scenario=" in LOGS_JS, (
        "фильтр есть в разметке, но запрос журнала его не передаёт"
    )
    assert 'colspan="6"' not in LOGS_JS and 'colspan="6"' not in INDEX, (
        "у журнала седьмая колонка, а пустая строка всё ещё на шесть"
    )


def test_badge_is_shared_not_copied():
    """Подписи и классы бейджа — в общем `render.js`, вкладка их не дублирует."""
    assert "export function scenarioBadge" in RENDER_JS
    assert "scenarioBadge" in LOGS_JS, "вкладка «Логи» не рисует бейдж сценария"
    for copy in ("kind-badge-digest", "kind-badge-commenter", "'Сводка'"):
        assert copy not in LOGS_JS, f"вкладка завела свою копию бейджа: {copy}"
    # классы целыми именами (test_138): склейка не находится свипом стилей
    assert "'kind-badge kind-badge-digest'" in RENDER_JS
    assert "'kind-badge kind-badge-commenter'" in RENDER_JS


def test_every_commenter_event_has_a_russian_name():
    events = _commenter_events()
    assert len(events) >= 15, f"сборщик констант ослеп: {sorted(events)}"
    labels = dict(
        re.findall(r"\b((?:COMMENTER|INTERLOCUTOR)_[A-Z_]+):\s*'([^']+)'", LOGS_JS)
    )
    missing = sorted(events - labels.keys())
    assert not missing, f"события Комментатора без русского названия: {missing}"
    for event in events:
        assert re.search("[а-яё]", labels[event], re.I), (
            f"{event}: название не по-русски — {labels[event]!r}"
        )
    for phrase in (
        "Пропущен проверкой",
        "Пропущен автором",
        "Заготовка опубликована",
        "Комментарий опубликован",
        "Заготовка заменена",
        "Ждёт подтверждения",
        "Отклонён",
        "Ответ опубликован",
        "Ошибка отправки",
        "Аккаунт на паузе",
        # Собеседник (15.37)
        "Ответ отправлен",
        "Не подошёл по фильтру",
        "Фильтр не ответил",
        "Пропущен по лимиту",
    ):
        assert phrase in labels.values(), f"нет названия «{phrase}»"


# --------------------------------------------------------------------------
# Исполнение в node: бейдж и ссылки в деталях
# --------------------------------------------------------------------------


def _node(body: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node недоступен — разметку не исполнить")
    result = subprocess.run(
        [
            node,
            "--input-type=module",
            "--eval",
            "import { scenarioBadge, linkifyDetails } from './static/js/render.js';\n"
            + body,
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert result.returncode == 0, f"не исполнилось: {result.stderr}"
    return result.stdout


def test_badge_markup_matches_the_card():
    out = _node(
        "process.stdout.write(JSON.stringify(["
        "scenarioBadge('digest'), scenarioBadge('commenter'),"
        " scenarioBadge('<img src=x onerror=1>')]));"
    )
    digest, commenter, unknown = json.loads(out)
    assert digest == '<span class="kind-badge kind-badge-digest">Сводка</span>'
    assert commenter == (
        '<span class="kind-badge kind-badge-commenter">Комментатор</span>'
    )
    assert "<img" not in unknown, "неизвестный сценарий вставлен без экранирования"


def _linkify(details, links) -> str:
    return _node(
        "process.stdout.write(linkifyDetails("
        f"{json.dumps(details)}, {json.dumps(links)}));"
    )


def test_details_links_are_clickable():
    details = f"Пост: {POST}. Комментарий: {COMMENT}"
    out = _linkify(
        details, [{"kind": "post", "url": POST}, {"kind": "comment", "url": COMMENT}]
    )
    assert f'href="{POST}"' in out, "ссылка на пост не кликабельна"
    assert f'href="{COMMENT}"' in out, "ссылка на комментарий не кликабельна"
    assert out.count("<a ") == 2, out
    assert 'rel="noopener noreferrer"' in out and 'target="_blank"' in out
    assert "Пост: " in out and "Комментарий: " in out, "текст деталей потерян"


def test_javascript_never_becomes_a_link():
    evil = "javascript:alert(1)"
    out = _linkify(f"Пост: {evil} <script>x</script>", [{"kind": "post", "url": evil}])
    assert "<a" not in out, "javascript: стал ссылкой"
    assert "<script>" not in out and "&lt;script&gt;" in out, "детали не экранированы"
    # даже если сервер ошибётся — схема проверяется ещё раз в интерфейсе
    out = _linkify("x http://t.me/a/1 y", [{"kind": "post", "url": "http://t.me/a/1"}])
    assert "<a" not in out, "ссылка без https стала кликабельной"
    out = _linkify('x" onclick="1', [{"kind": "post", "url": 'x" onclick="1'}])
    assert "<a" not in out and 'onclick="1' not in out
