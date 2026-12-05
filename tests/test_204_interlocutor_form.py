"""«Собеседник» — форма и журнал (задача 15.38).

Решения владельца (`docs/PLAN.md`, раздел 19, «Собеседник»):

- третья карточка выбора типа «Собеседник» при создании;
- фильтр «Ключевые слова · Модель d1.2-ultra» — без «Без фильтра» и
  «Стоп-слов»; по умолчанию шаблон «Да/Нет» про ИИ, «Отбирает», порог 7,5;
  «Проверить на примере» с полями «Сообщение» и «Контекст (по строке на
  сообщение, можно пусто)»;
- «Сколько сообщений контекста», паузы чата и человека, суточный лимит,
  режим, автор с пресетом «Помогающий эксперт», проверка фактов; ответов на
  ответы нет;
- журнал источника и CSV — группа, автор, сообщение, контекст; свой бейдж и
  цвет на карточке и во вкладке «Логи»;
- новых JS-модулей нет; несохранённая правка спрашивает при закрытии (15.24).

Разметка — настоящим `render.js` в node, поведение — настоящим `sources.js`
на подставном DOM (образец и подставной DOM — test_199).
"""

from __future__ import annotations

import csv
import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import act_as
from test_199_filter_form import HARNESS, MOVED, _node, _tag

from app.services import post_filter

ROOT = Path(__file__).resolve().parent.parent
INDEX = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
CSS = (ROOT / "static" / "css" / "main.css").read_text(encoding="utf-8")
TEMPLATE = dict(post_filter.INTERLOCUTOR_TEMPLATE)
HELPER = {
    "id": "helper",
    "name": "Помогающий эксперт",
    "hint": "Коротко и по сути",
    "writer_prompt": "Шаблон Собеседника",
    "factcheck_prompt": "Шаблон проверки Собеседника",
}
OWN = {
    "context_messages": 5,
    "chat_cooldown_minutes": 10,
    "person_cooldown_hours": 24,
    "context_messages_range": {"min": 0, "max": 20},
    "writer_prompt": HELPER["writer_prompt"],
    "factcheck_prompt": HELPER["factcheck_prompt"],
    "hints": {
        "context_messages": "Сколько предыдущих сообщений видят фильтр и автор.",
        "cooldowns": "Проверяются до автора.",
        "filter_words": "Ответ — только если в сообщении есть хоть одно слово.",
        "filter_words_model": "Необязательно. Бесплатный предфильтр.",
    },
}
DEFAULTS = {
    "writer_prompt": "Шаблон Комментатора",
    "factcheck_prompt": "Шаблон проверки",
    "hints": {"filter_words": "Слово ищется как часть текста."},
    "availability": {
        "approve": {"ok": True, "hint": ""},
        "precheck": {"ok": True, "hint": ""},
        "factcheck": {"ok": True, "hint": ""},
    },
    "catalog": {
        "presets": [],
        "interlocutor_presets": [HELPER],
        "filter_default": {**MOVED, "mode": "none", "words": ""},
        "filter_templates": {"commenter": MOVED, "interlocutor": TEMPLATE},
    },
    "interlocutor": OWN,
}


def _fields(settings, kind="interlocutor", scope="edit") -> str:
    return _node(
        "process.stdout.write(R.commenterFieldsMarkup("
        f"{json.dumps(settings)}, {json.dumps(DEFAULTS)}, '{scope}', '{kind}'));"
    )


def _modes(markup: str) -> list[str]:
    import re

    return re.findall(r'data-filter-mode value="(\w+)"', markup)


# --------------------------------------------------------------------------
# Разметка
# --------------------------------------------------------------------------


def test_the_third_kind_card_is_there():
    assert 'data-source-kind="interlocutor"' in INDEX, "нет карточки «Собеседник»"
    tag = _tag(INDEX, 'data-source-kind="interlocutor"')
    assert "btn" in tag
    assert ">Собеседник</button>" in INDEX


def test_a_new_interlocutor_gets_its_template_and_only_two_modes():
    markup = _fields(None, scope="add")
    assert _modes(markup) == ["keywords", "model"], _modes(markup)
    assert "Без фильтра" not in markup and "Стоп-слова" not in markup
    assert "Ключевые слова" in markup
    assert "checked" in _tag(markup, 'data-filter-mode value="model"')
    assert "checked" in _tag(markup, 'data-filter-direction value="include"')
    assert 'value="7.5"' in _tag(markup, 'data-filter-field="threshold"')
    assert "Отвечаем, если вероятность «да» ≥ 75%" in markup
    assert TEMPLATE["question"] in markup


def test_check_on_an_example_has_message_and_context():
    markup = _fields(None, scope="add")
    assert ">Сообщение</label>" in markup
    assert ">Контекст (по строке на сообщение, можно пусто)</label>" in markup
    assert "data-filter-context" in markup and "data-filter-sample" in markup


def test_keywords_mode_has_the_words_field_without_the_constructor():
    markup = _fields({"filter_config": {"mode": "keywords", "words": "n8n"}})
    assert "checked" in _tag(markup, 'data-filter-mode value="keywords"')
    tag = _tag(markup, 'data-filter-field="words"')
    assert 'value="n8n"' in tag
    assert "data-filter-type" not in markup, "конструктор в «Ключевых словах»"
    assert OWN["hints"]["filter_words"] in markup


def test_own_fields_limits_and_the_helper_preset():
    markup = _fields(None)
    tag = _tag(markup, 'data-cf="context_messages"')
    assert 'min="0"' in tag and 'max="20"' in tag and 'value="5"' in tag
    assert "Сколько сообщений контекста" in markup
    assert 'value="10"' in _tag(markup, 'data-cf="chat_cooldown_minutes"')
    assert 'value="24"' in _tag(markup, 'data-cf="person_cooldown_hours"')
    assert 'data-cf="daily_limit"' in markup and 'data-cf="mode"' in markup
    assert 'data-cf="factcheck_enabled"' in markup
    assert 'data-cf="replies_enabled"' not in markup, (
        "у Собеседника нет ответов на ответы"
    )
    assert "Стиль ответа" in markup
    assert "selected" in _tag(markup, 'option value="helper"')
    assert "Шаблон Собеседника" in markup, "промпт автора не Собеседника"


def test_the_commenter_form_is_unchanged():
    markup = _fields({"filter_config": MOVED}, kind="commenter")
    assert _modes(markup) == ["none", "words", "model"]
    assert 'data-cf="context_messages"' not in markup
    assert 'data-cf="replies_enabled"' in markup
    assert "data-filter-context" not in markup


def test_the_badge_has_its_own_class_and_colour():
    out = _node("process.stdout.write(R.scenarioBadge('interlocutor'));")
    assert "Собеседник" in out and "kind-badge-interlocutor" in out, out
    assert ".kind-badge-interlocutor" in CSS, "у бейджа нет своего цвета"
    assert "kind-badge-interlocutor" in (ROOT / "static/js/render.js").read_text()


def test_a_group_that_is_not_a_group_is_named():
    out = _node(
        "process.stdout.write(JSON.stringify(R.checkBadge({check_status: 'not_group'})));"
    )
    assert "не группа" in json.loads(out)["title"]


def test_the_journal_row_shows_author_message_and_context():
    entry = {
        "id": 1,
        "kind": "chat",
        "status": "sent",
        "mode": "approve",
        "chat_title": "ИИ-чат",
        "author": "Петя",
        "message_text": "Как в n8n настроить память?",
        "chat_context": "[14:02] Аня: Кто связывал CRM?",
        "post_url": "https://t.me/aichat/103",
        "comment_url": "https://t.me/aichat/104",
        "comment_text": "Подключите Window Buffer Memory.",
    }
    out = _node(f"process.stdout.write(R.commentLogRowMarkup({json.dumps(entry)}));")
    for text in ("Петя", "Как в n8n настроить память?", "Кто связывал CRM?"):
        assert text in out, text
    assert "Открыть сообщение" in out and ">Ответ</a>" in out
    assert "ответ в группе" in out
    skipped = {**entry, "status": "skipped", "message_text": None, "chat_context": None}
    out = _node(f"process.stdout.write(R.commentLogRowMarkup({json.dumps(skipped)}));")
    assert "Петя" in out and "Сообщение:" not in out


def test_no_new_js_modules():
    modules = sorted(p.name for p in (ROOT / "static" / "js").glob("*.js"))
    assert len(modules) == 13, modules


# --------------------------------------------------------------------------
# Поведение: настоящий sources.js
# --------------------------------------------------------------------------


def _run(body: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node недоступен — окно источника не исполнить")
    script = HARNESS.replace("__MOVED__", json.dumps(MOVED, ensure_ascii=False))
    # окно — Собеседника: тип карточки, его настройки и умолчания
    script = script.replace(
        "public_id: 'cmt1', title: 'Комментатор', action_kind: 'commenter',",
        "public_id: 'cmt1', title: 'Собеседник', action_kind: 'interlocutor',",
    )
    script = script.replace(
        "paused_until: null, pause_reason: null, filter_config: MOVED,",
        "paused_until: null, pause_reason: null, filter_config: __TEMPLATE__, "
        "context_messages: 5, chat_cooldown_minutes: 10, person_cooldown_hours: 24,",
    )
    script = script.replace(
        "filter_templates: { commenter: MOVED } },",
        "filter_templates: { commenter: MOVED, interlocutor: __TEMPLATE__ }, "
        "interlocutor_presets: [__HELPER__] }, interlocutor: __OWN__,",
    )
    for key, value in (
        ("__TEMPLATE__", TEMPLATE),
        ("__HELPER__", HELPER),
        ("__OWN__", OWN),
    ):
        script = script.replace(key, json.dumps(value, ensure_ascii=False))
    assert "action_kind: 'interlocutor'" in script and "__" not in script.replace(
        "__proto__", ""
    ), "подстановка в подставной DOM test_199 не сработала"
    proc = subprocess.run(
        [node, "--input-type=module", "--eval", script + body],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_a_new_interlocutor_is_created_with_its_fields():
    out = _run(
        """
$('sourceKindStep').fire('click', Object.assign(new El(), { dataset: { sourceKind: 'interlocutor' },
  closest() { return this; } }));
await settle();
const add = $('addCommenterFields');
const ctx = add.querySelector('[data-cf="context_messages"]');
if (ctx) { ctx.value = '3'; }
$('commenterTitle').value = 'Собеседник';
$('addCommenterForm').elements = { namedItem: () => $('commenterInitialChannel') };
$('addCommenterForm').querySelector = () => $('createCommenterBtn');
await $('addCommenterForm').fire('submit');
await settle();
const post = requests.filter(r => r.method === 'POST' && r.path === '/api/sources').pop();
done({ body: post && post.body, button: $('createCommenterBtn').textContent,
  hidden: $('addCommenterForm').hidden });
"""
    )
    body = out["body"]
    assert body, "Собеседник не создан"
    assert body["action_kind"] == "interlocutor"
    c = body["commenter"]
    assert c["context_messages"] == 3
    assert c["chat_cooldown_minutes"] == 10 and c["person_cooldown_hours"] == 24
    assert c["filter_config"]["mode"] == "model"
    assert c["filter_config"]["direction"] == "include"
    assert "replies_enabled" not in c and "replies_prompt" not in c
    assert c["writer_prompt"] == "Шаблон Собеседника"
    assert out["button"] == "Создать Собеседника"


def test_the_window_saves_keywords_and_context():
    out = _run(
        """
await openWindow();
await pick('[data-filter-mode][value="keywords"]');
const tabs = qa('[data-filter-type]').length;
await input(q('[data-filter-field="words"]'), 'n8n, нейросет');
const ctx = fields.querySelector('[data-cf="context_messages"]');
ctx.value = '7';
const rows = $('editChannelsList').querySelectorAll('[data-publish-way]').length;
await save();
done({ tabs, rows, body: (commenterPatch() || {}).body || null, toast: toast(),
  channelPatches: patches().filter(p => p.path.includes('/channels/')).length });
"""
    )
    assert out["tabs"] == 0, "конструктор остался в «Ключевых словах»"
    body = out["body"]
    assert body["filter_config"]["mode"] == "keywords"
    assert body["filter_config"]["words"] == "n8n, нейросет"
    assert body["context_messages"] == 7
    assert out["rows"] == 0, "у группы нет способа публикации"
    assert out["channelPatches"] == 0
    assert out["toast"] == {"text": "Источник сохранён", "error": False}


def test_back_to_the_model_gets_the_template():
    out = _run(
        """
await openWindow();
await pick('[data-filter-mode][value="keywords"]');
await pick('[data-filter-mode][value="model"]');
await save();
done({ cfg: commenterPatch().body.filter_config });
"""
    )
    cfg = out["cfg"]
    assert cfg["type"] == "noul" and cfg["direction"] == "include"
    assert cfg["threshold"] == 7.5


def test_check_on_an_example_sends_message_and_context():
    out = _run(
        """
await openWindow();
await input(q('[data-filter-sample]'), 'Как в n8n сделать память?');
await input(q('[data-filter-context]'), 'Аня: Кто связывал CRM?');
await click(q('[data-filter-test]'));
const call = requests.filter(r => r.path === '/api/filter/test').pop();
done({ call: call && call.body });
"""
    )
    call = out["call"]
    assert call["kind"] == "interlocutor"
    assert call["text"] == "Как в n8n сделать память?"
    assert call["context"] == "Аня: Кто связывал CRM?"


def test_an_unsaved_change_asks_before_closing():
    out = _run(
        """
await openWindow();
await $('cancelSourceBtn').fire('click');
const clean = { asked: confirms.length, open: modalOpen() };
await openWindow();
const ctx = fields.querySelector('[data-cf="context_messages"]');
ctx.value = '9';
confirmAnswer = false;
await $('cancelSourceBtn').fire('click');
done({ clean, asked: confirms.length, open: modalOpen() });
"""
    )
    assert out["clean"] == {"asked": 0, "open": False}
    assert out["asked"] == 1 and out["open"] is True, "правка выброшена молча"


# --------------------------------------------------------------------------
# API: журнал и CSV, изоляция
# --------------------------------------------------------------------------


async def _source_with_rows(anon_client, db, user):
    from app.models import CommentLog, Monitor

    await act_as(anon_client, db, user)
    created = await anon_client.post(
        "/api/sources",
        json={
            "title": "Собеседник",
            "action_kind": "interlocutor",
            "commenter": {
                "mode": "auto",
                "filter_config": {"mode": "keywords", "words": "n8n"},
            },
        },
    )
    assert created.status_code == 201, created.text
    public_id = created.json()["public_id"]
    from sqlalchemy import select

    source_id = (
        await db.scalars(select(Monitor.id).where(Monitor.public_id == public_id))
    ).one()
    db.add_all(
        [
            CommentLog(
                user_id=user.id,
                monitor_id=source_id,
                chat_id=5550001,
                post_id=103,
                kind="chat",
                status="sent",
                chat_title="ИИ-чат",
                post_url="https://t.me/aichat/103",
                reply_to_sender_id=22,
                reply_to_sender_name="Петя",
                reply_to_text="Как в n8n настроить память?",
                chat_context="[14:02] Аня: Кто связывал CRM?",
                comment_text="Подключите Window Buffer Memory.",
            ),
            CommentLog(
                user_id=user.id,
                monitor_id=source_id,
                chat_id=5550001,
                post_id=104,
                kind="chat",
                status="skipped",
                skip_reason="сообщение бота",
                chat_title="ИИ-чат",
                reply_to_sender_id=33,
                reply_to_sender_name="Бот",
            ),
        ]
    )
    await db.commit()
    return public_id


@pytest.mark.asyncio
async def test_journal_api_returns_author_message_and_context(anon_client, db, user):
    public_id = await _source_with_rows(anon_client, db, user)
    resp = await anon_client.get(f"/api/sources/{public_id}/comments")
    assert resp.status_code == 200, resp.text
    entries = {e["status"]: e for e in resp.json()["entries"]}
    sent = entries["sent"]
    assert sent["author"] == "Петя"
    assert sent["message_text"] == "Как в n8n настроить память?"
    assert "Кто связывал CRM?" in sent["chat_context"]
    skipped = entries["skipped"]
    assert skipped["author"] == "Бот" and skipped["message_text"] is None
    assert "22" not in json.dumps(sent).replace("2026", ""), "id человека наружу"


@pytest.mark.asyncio
async def test_csv_has_group_author_message_and_context(anon_client, db, user):
    public_id = await _source_with_rows(anon_client, db, user)
    resp = await anon_client.get(f"/api/sources/{public_id}/comments.csv")
    assert resp.status_code == 200, resp.text
    rows = list(
        csv.reader(io.StringIO(resp.content.decode("utf-8-sig")), delimiter=";")
    )
    header = rows[0]
    for column in ("Группа", "Автор", "Сообщение", "Контекст"):
        assert column in header, header
    sent = next(r for r in rows[1:] if "Петя" in r)
    assert sent[header.index("Сообщение")] == "Как в n8n настроить память?"
    assert "Кто связывал CRM?" in sent[header.index("Контекст")]


@pytest.mark.asyncio
async def test_a_foreign_interlocutor_journal_is_404(anon_client, db, user, user_b):
    public_id = await _source_with_rows(anon_client, db, user)
    await act_as(anon_client, db, user_b)
    for path in (
        f"/api/sources/{public_id}/comments",
        f"/api/sources/{public_id}/comments.csv",
    ):
        resp = await anon_client.get(path)
        assert resp.status_code == 404, (path, resp.status_code)
