"""15.30: разбор ошибок модели — фильтр «Правленые» и выгрузка CSV.

Решения владельца (`docs/PLAN.md`, раздел 19, «Разбор ошибок модели»):

- в журнале источника — фильтр «Правленые» (`edits_count > 0` или итог
  `edited`/`owner`) и показ: черновик модели → итоговый текст, число правок,
  источник итога;
- «Выгрузить CSV» → `GET /api/sources/{id}/comments.csv` (чужой — 404):
  дата поста, канал, ссылка, текст поста, решение фильтра, проверка фактов,
  черновик модели, указания (через « | »), число правок, итоговый текст,
  источник итога, статус, модель, токены, задержка;
- защита от CSV-инъекции (`= + - @`, таб, CR — префикс `'`), UTF-8 с BOM,
  разделитель `;`.

API — на тестовой базе настоящими запросами; строка журнала — НАСТОЯЩИЙ
`render.js` в node (стенд test_180).
"""

from __future__ import annotations

import csv
import datetime
import io
import json
from pathlib import Path

import pytest
from conftest import act_as
from sqlalchemy import select
from test_176_commenter_pipeline import _uid
from test_180_commenter_ui import _commenter, _node

from app import models
from app.models import CommentLog, Monitor

ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "static" / "index.html").read_text("utf-8")
SOURCES_JS = (ROOT / "static" / "js" / "sources.js").read_text("utf-8")

HEADER = [
    "Дата поста",
    "Канал",
    "Ссылка на пост",
    "Текст поста",
    "Решение фильтра",
    "Проверка фактов",
    "Черновик модели",
    "Указания",
    "Число правок",
    "Итоговый текст",
    "Источник итога",
    "Статус",
    "Модель",
    "Токены",
    "Задержка, мс",
]


def _drafts_model():
    model = getattr(models, "CommentDraft", None)
    assert model is not None, "нет модели CommentDraft (15.28)"
    return model


async def _source(anon_client, db, user) -> tuple[str, int]:
    await act_as(anon_client, db, user)
    card = await _commenter(anon_client, mode="auto")
    source = (
        await db.scalars(select(Monitor).where(Monitor.public_id == card["public_id"]))
    ).one()
    return card["public_id"], source.id


async def _row(db, user, source_id: int, post_id: int, **fields) -> int:
    values = dict(
        user_id=_uid(user),
        monitor_id=source_id,
        chat_id=-1001234,
        chat_title="Канал",
        post_id=post_id,
        post_url=f"https://t.me/chan/{post_id}",
        post_date=datetime.datetime(2026, 12, 4, 10, 30, tzinfo=datetime.timezone.utc),
        status="sent",
        mode="approve",
        model="deepseek/deepseek-v3",
        tokens=321,
        latency_ms=4500,
    )
    values.update(fields)
    row = CommentLog(**values)
    db.add(row)
    await db.commit()
    return row.id


async def _versions(db, user, entry_id: int, *steps) -> None:
    model = _drafts_model()
    for n, (source, instruction, text) in enumerate(steps, 1):
        db.add(
            model(
                user_id=_uid(user),
                entry_id=entry_id,
                n=n,
                source=source,
                instruction=instruction,
                text=text,
            )
        )
    await db.commit()


async def _seed_three(db, user, source_id: int) -> dict[str, int]:
    plain = await _row(
        db,
        user,
        source_id,
        1,
        post_text="Пост без правок",
        original_draft="Черновик А",
        comment_text="Черновик А",
        sent_text="Черновик А",
        final_source="model",
    )
    edited = await _row(
        db,
        user,
        source_id,
        2,
        post_text="Пост с правкой",
        original_draft="Черновик Б",
        comment_text="Правка Б",
        sent_text="Правка Б",
        edits_count=1,
        final_source="edited",
        precheck_verdict="Обычный пост",
        precheck_probability=0.87,
    )
    owner = await _row(
        db,
        user,
        source_id,
        3,
        chat_title='=HYPERLINK("https://evil.example")',
        post_text="+7 999 000-00-00 звоните",
        original_draft="@spam черновик",
        comment_text="-1 ваш текст",
        sent_text="-1 ваш текст",
        edits_count=2,
        final_source="owner",
    )
    await _versions(
        db,
        user,
        owner,
        ("model", None, "@spam черновик"),
        ("rewrite", "короче", "Короче"),
        ("rewrite", "\tс вопросом", "С вопросом?"),
        ("owner", None, "-1 ваш текст"),
    )
    return {"plain": plain, "edited": edited, "owner": owner}


def _parse(body: bytes) -> list[list[str]]:
    assert body.startswith(b"\xef\xbb\xbf"), "нет BOM — Excel прочтёт кириллицу кашей"
    text = body.decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text), delimiter=";"))


# --------------------------------------------------------------------------
# API журнала: «Правленые» и новые поля
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_edited_filter_returns_only_edited_rows_with_draft_and_result(
    anon_client, db, user
):
    public_id, source_id = await _source(anon_client, db, user)
    ids = await _seed_three(db, user, source_id)

    resp = await anon_client.get(f"/api/sources/{public_id}/comments?edited=true")

    assert resp.status_code == 200, resp.text
    entries = resp.json()["entries"]
    assert sorted(e["id"] for e in entries) == sorted([ids["edited"], ids["owner"]])
    owner = next(e for e in entries if e["id"] == ids["owner"])
    assert owner["original_draft"] == "@spam черновик"
    assert owner["sent_text"] == "-1 ваш текст"
    assert owner["edits_count"] == 2
    assert owner["final_source"] == "owner"

    everything = await anon_client.get(f"/api/sources/{public_id}/comments")
    assert len(everything.json()["entries"]) == 3


# --------------------------------------------------------------------------
# CSV
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_csv_has_the_agreed_columns_bom_and_semicolons(anon_client, db, user):
    public_id, source_id = await _source(anon_client, db, user)
    ids = await _seed_three(db, user, source_id)

    resp = await anon_client.get(f"/api/sources/{public_id}/comments.csv")

    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/csv")
    assert "attachment" in resp.headers.get("content-disposition", "")
    rows = _parse(resp.content)
    assert rows[0] == HEADER
    assert len(rows) == 4, rows
    by_url = {r[2]: dict(zip(HEADER, r, strict=True)) for r in rows[1:]}

    edited = by_url["https://t.me/chan/2"]
    assert edited["Текст поста"] == "Пост с правкой"
    assert "Обычный пост" in edited["Решение фильтра"]
    assert "0,87" in edited["Решение фильтра"] or "87" in edited["Решение фильтра"]
    assert edited["Черновик модели"] == "Черновик Б"
    assert edited["Итоговый текст"] == "Правка Б"
    assert edited["Число правок"] == "1"
    assert edited["Модель"] == "deepseek/deepseek-v3"
    assert edited["Токены"] == "321"
    assert edited["Задержка, мс"] == "4500"
    assert edited["Дата поста"].startswith("2026-12-04"), edited["Дата поста"]

    owner = by_url["https://t.me/chan/3"]
    # опасен только первый знак ячейки: таб внутри склейки формулой не станет
    assert owner["Указания"] == "короче | \tс вопросом"
    assert owner["Число правок"] == "2"
    assert owner["Источник итога"], "источник итога пуст"
    assert owner["Источник итога"] != edited["Источник итога"]
    assert ids["plain"]


@pytest.mark.asyncio
async def test_csv_cells_cannot_become_formulas(anon_client, db, user):
    public_id, source_id = await _source(anon_client, db, user)
    await _seed_three(db, user, source_id)

    resp = await anon_client.get(f"/api/sources/{public_id}/comments.csv")

    rows = _parse(resp.content)
    owner = dict(
        zip(
            HEADER, rows[[r[2] for r in rows].index("https://t.me/chan/3")], strict=True
        )
    )
    assert owner["Канал"].startswith("'="), owner["Канал"]
    assert owner["Текст поста"].startswith("'+"), owner["Текст поста"]
    assert owner["Черновик модели"].startswith("'@"), owner["Черновик модели"]
    assert owner["Итоговый текст"].startswith("'-"), owner["Итоговый текст"]
    for row in rows[1:]:
        for cell in row:
            assert not cell or cell[0] not in "=+-@\t\r", (
                f"ячейка открыта для формулы: {cell!r}"
            )


@pytest.mark.asyncio
async def test_csv_edited_filter_and_foreign_source(anon_client, db, user, user_b):
    public_id, source_id = await _source(anon_client, db, user)
    await _seed_three(db, user, source_id)

    edited = await anon_client.get(f"/api/sources/{public_id}/comments.csv?edited=true")
    assert len(_parse(edited.content)) == 3, "фильтр «Правленые» не дошёл до CSV"

    await act_as(anon_client, db, user_b)
    foreign = await anon_client.get(f"/api/sources/{public_id}/comments.csv")
    assert foreign.status_code == 404, "чужой журнал — 404, не 403 и не 200"
    assert "Пост с правкой" not in foreign.text


# --------------------------------------------------------------------------
# Окно источника
# --------------------------------------------------------------------------


def _markup(entry: dict) -> str:
    return _node(f"process.stdout.write(R.commentLogRowMarkup({json.dumps(entry)}));")


def test_edited_row_shows_model_draft_result_count_and_source():
    markup = _markup(
        {
            "id": 7,
            "status": "sent",
            "kind": "comment",
            "mode": "approve",
            "original_draft": "Черновик <script>alert(1)</script>",
            "comment_text": "Итог владельца",
            "sent_text": "Итог владельца",
            "edits_count": 2,
            "final_source": "owner",
        }
    )
    assert "Черновик модели" in markup
    assert "&lt;script&gt;" in markup and "<script>" not in markup
    assert "Итог владельца" in markup
    assert "2" in markup and "прав" in markup.lower()
    assert "ваш текст" in markup.lower(), "не видно, что итог — текст владельца"


def test_plain_row_has_no_review_block():
    markup = _markup(
        {
            "id": 8,
            "status": "sent",
            "kind": "comment",
            "mode": "auto",
            "original_draft": "Текст",
            "comment_text": "Текст",
            "sent_text": "Текст",
            "edits_count": 0,
            "final_source": "model",
        }
    )
    assert "Черновик модели" not in markup


def test_window_has_the_edited_filter_and_the_csv_button():
    journal = INDEX[INDEX.index('id="commenterJournal"') :]
    journal = journal[: journal.index('id="commenterJournalList"')]
    assert '<option value="edited">Правленые</option>' in journal
    assert 'id="commenterJournalCsv"' in journal and "Выгрузить CSV" in journal
    assert "comments.csv" in SOURCES_JS
    assert "edited=true" in SOURCES_JS
    assert "commenterJournalCsv" in SOURCES_JS
