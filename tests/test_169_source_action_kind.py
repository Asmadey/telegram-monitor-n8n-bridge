"""Тип действия у источника (задача 15.1).

Заказ владельца 2026-11-28: второй сценарий — «Комментатор», комментарий под
постом канала. До этой задачи у источника не было ТИПА: всё, что он делает,
подразумевалось одним конвейером «Сводки» (Фаза 11). Отсюда форма, где
каждое поле — поле одного конвейера, и отсюда же опасность: источник нового
типа без явной метки воркер разобрал бы как сводку — с расходом токенов и
доставкой в бот того, что владелец не заказывал.

Поэтому тип — колонка, а не вывод из набора полей, и он НЕ меняется после
создания: у двух типов разные настройки и разный журнал, и смена типа
посреди жизни оставила бы источник с настройками чужого конвейера.
"""

import re
from pathlib import Path

import pytest
from conftest import act_as
from test_58_worker_body import FakeTelegram, _monitor, _utc, _worker

pytestmark = pytest.mark.asyncio

STATIC = Path(__file__).resolve().parent.parent / "static"


async def _create(client, **body):
    return await client.post("/api/sources", json={"title": "Крипто", **body})


async def test_a_commenter_source_is_saved_with_its_kind(anon_client, db, user):
    await act_as(anon_client, db, user)
    created = await _create(anon_client, action_kind="commenter")
    assert created.status_code == 201, created.text
    assert created.json().get("action_kind") == "commenter", created.json()

    listed = (await anon_client.get("/api/sources")).json()["sources"]
    assert [s.get("action_kind") for s in listed] == ["commenter"], listed


async def test_a_source_without_a_kind_is_a_digest(anon_client, db, user):
    """Старые клиенты и n8n типа не шлют — для них ничего не меняется."""
    await act_as(anon_client, db, user)
    created = await _create(anon_client)
    assert created.json().get("action_kind") == "digest", created.json()


async def test_an_unknown_kind_is_refused(anon_client, db, user):
    await act_as(anon_client, db, user)
    created = await _create(anon_client, action_kind="spam")
    assert created.status_code == 422, (
        f"неизвестный тип принят — источник уехал бы в конвейер наугад: "
        f"{created.status_code} {created.text}"
    )


async def test_the_kind_does_not_change_after_creation(anon_client, db, user):
    await act_as(anon_client, db, user)
    public_id = (await _create(anon_client)).json()["public_id"]
    patched = await anon_client.patch(
        f"/api/sources/{public_id}", json={"action_kind": "commenter"}
    )
    assert patched.status_code == 400, (
        f"смена типа правкой не отвергнута ({patched.status_code}): молча "
        f"проигнорированное поле выглядит для клиента как успех"
    )
    listed = (await anon_client.get("/api/sources")).json()["sources"]
    assert [s.get("action_kind") for s in listed] == ["digest"], listed


async def test_the_schedule_does_not_run_a_commenter_as_a_digest(db, user):
    """Комментатор работает от push-обновлений (15.7), а не от расписания."""
    source = await _monitor(db, user, last_checked=_utc(hours=3))
    source.action_kind = "commenter"
    await db.commit()

    polled = await _worker(db, telegram=FakeTelegram()).run_schedule(db)

    assert polled == 0, "расписание прогнало Комментатор конвейером сводки"


async def test_a_commenter_has_no_manual_digest_run(anon_client, db, user):
    await act_as(anon_client, db, user)
    public_id = (await _create(anon_client, action_kind="commenter")).json()[
        "public_id"
    ]
    run = await anon_client.post(f"/api/sources/{public_id}/run")
    assert run.status_code == 400, (
        f"ручной прогон сводки поставлен Комментатору: {run.status_code} {run.text}"
    )


def test_the_card_shows_a_kind_badge_above_the_title():
    js = (STATIC / "js" / "sources.js").read_text(encoding="utf-8")
    # Таблица бейджей одна на карточку и вкладку «Логи» и живёт в render.js
    # (15.12): подписи и классы ищутся в обоих модулях, место бейджа над
    # названием — по-прежнему в renderSources.
    shared = js + (STATIC / "js" / "render.js").read_text(encoding="utf-8")
    css = (STATIC / "css" / "main.css").read_text(encoding="utf-8")
    render = js[js.index("function renderSources()") :]
    render = render[
        : render.index("\nfunction ", 1) if "\nfunction " in render[1:] else None
    ]
    # Бейдж может рисовать помощник: тогда в карточке стоит его вызов, а класс
    # живёт в помощнике. Искать только класс внутри renderSources — проверять
    # способ записи, а не то, что видит человек.
    hits = [
        i for i in (render.find("kind-badge"), render.find("kindBadge(")) if i != -1
    ]
    badge = min(hits) if hits else -1
    title = render.find('class="channel-title"')
    assert badge != -1, "на карточке нет бейджа типа"
    for kind in ("digest", "commenter"):
        assert f"kind-badge kind-badge-{kind}" in shared, (
            f"бейдж «{kind}» без класса типа"
        )
    assert badge < title, "бейдж типа стоит не над названием источника"
    for label in ("Сводка", "Комментатор"):
        assert label in shared, f"нет подписи бейджа «{label}»"
    for kind in ("digest", "commenter"):
        assert re.search(rf"\.kind-badge-{kind}\b", css), (
            f"у бейджа «{kind}» нет своего цвета в main.css"
        )
