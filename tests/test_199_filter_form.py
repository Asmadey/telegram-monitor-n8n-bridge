"""Форма «Фильтр перед ответом» (задача 15.33).

Решения владельца (`docs/PLAN.md`, «Следующее: единый фильтр»):

- блок в начале формы Комментатора: радио «Без фильтра · Стоп-слова · Модель
  d1.2-ultra». «Без фильтра» ничего не раскрывает; «Стоп-слова» — поле через
  запятую с подсказкой про основу слова; «Модель» — конструктор и
  необязательные стоп-слова. Старое поле «Стоп-слова» Комментатора убрано
  (у Сводки — как было);
- конструктор: вкладки «Да/Нет · Варианты · Шкала», «Форма / { } JSON»
  (JSON — только просмотр с «Копировать»), «Вопрос модели», поля типа,
  строки вариантов/уровней с «+ Добавить» и ✕, отметка варианта
  «Пропускать»/«Отвечать», ползунок «Порог» 1–10 шаг 0,5 с подписью,
  «Что делает фильтр» — «Отсеивает»/«Отбирает», «Проверить на примере»;
- сохранение — существующей кнопкой окна и созданием; несохранённая правка
  спрашивает при закрытии (15.24).

Разметка — НАСТОЯЩИМ исполнением `render.js` в node; поведение окна —
НАСТОЯЩИМ `sources.js` на подставном DOM и `fetch` (образец test_191).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
INDEX = (ROOT / "static" / "index.html").read_text(encoding="utf-8")

MOVED = {
    "mode": "model",
    "words": "казино, ставки",
    "type": "choice",
    "question": "Определи, к какой категории относится пост.",
    "yes": "",
    "no": "",
    "options": [
        {"label": "Реклама", "when": "", "marked": True},
        {"label": "Розыгрыш", "when": "", "marked": True},
        {"label": "Обычный пост", "when": "", "marked": False},
    ],
    "levels": [],
    "threshold": 7,
    "direction": "exclude",
}
DEFAULTS = {
    "hints": {"filter_words": "Слово ищется как часть текста без учёта регистра."},
    "availability": {
        "approve": {"ok": True, "hint": ""},
        "precheck": {"ok": True, "hint": ""},
        "factcheck": {"ok": True, "hint": ""},
    },
    "catalog": {"filter_default": {**MOVED, "mode": "none", "words": ""}},
}


def _node(body: str) -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node недоступен — render.js не исполнить")
    result = subprocess.run(
        [
            node,
            "--input-type=module",
            "--eval",
            "import * as R from './static/js/render.js';\n"
            "const need = (n) => { if (typeof R[n] !== 'function') "
            "{ console.log(JSON.stringify({ missing: n })); process.exit(0); } return R[n]; };\n"
            + body,
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=60,
    )
    assert result.returncode == 0, f"не исполнилось: {result.stderr}"
    return result.stdout


def _fields(settings, defaults=DEFAULTS) -> str:
    return _node(
        "process.stdout.write(R.commenterFieldsMarkup("
        f"{json.dumps(settings)}, {json.dumps(defaults)}, 'edit'));"
    )


def _call(name: str, *args) -> str:
    out = _node(
        f"const f = need({json.dumps(name)});\n"
        f"process.stdout.write(JSON.stringify(f(...{json.dumps(list(args))})));"
    )
    data = json.loads(out)
    assert not (isinstance(data, dict) and "missing" in data), (
        f"в render.js нет функции {name}"
    )
    return data


def _tag(markup: str, attr: str) -> str:
    match = re.search(rf"<[^>]*{re.escape(attr)}[^>]*>", markup)
    assert match, f"в разметке нет элемента с {attr}"
    return match.group(0)


def _base(**filter_over) -> dict:
    return {"mode": "auto", "filter_config": {**MOVED, **filter_over}}


# --------------------------------------------------------------------------
# Разметка
# --------------------------------------------------------------------------


def test_the_filter_block_opens_the_form():
    markup = _fields(_base(mode="none"))
    assert "Фильтр перед ответом" in markup, "нет блока фильтра"
    assert markup.index("Фильтр перед ответом") < markup.index(">Режим<"), (
        "блок фильтра не в начале формы"
    )
    for value, label in (
        ("none", "Без фильтра"),
        ("words", "Стоп-слова"),
        ("model", "Модель d1.2-ultra"),
    ):
        tag = _tag(markup, f'data-filter-mode value="{value}"')
        assert 'type="radio"' in tag
        assert label in markup
    assert "checked" in _tag(markup, 'data-filter-mode value="none"')
    assert 'role="radiogroup"' in markup


def test_the_old_precheck_fields_are_gone():
    markup = _fields(_base())
    for gone in ('data-cf="precheck_enabled"', 'data-cf="skip_categories"'):
        assert gone not in markup, f"в форме осталось {gone}"
    assert "Предварительная проверка" not in markup


def test_without_a_filter_nothing_opens():
    markup = _fields(_base(mode="none"))
    assert 'data-filter-field="words"' not in markup
    assert "data-filter-type" not in markup and 'type="range"' not in markup


def test_words_mode_shows_the_comma_field_and_its_hint():
    markup = _fields(_base(mode="words"), {**DEFAULTS, "hints": {}})
    words = _tag(markup, 'data-filter-field="words"')
    assert 'value="казино, ставки"' in words
    assert "Через запятую" in markup
    assert (
        "Слово ищется как часть текста без учёта регистра. Пишите основу: "
        "«ваканси» поймает «вакансия» и «вакансии». Слишком короткая основа "
        "ловит лишнее: «курс» сработает на «дискурс»"
    ) in markup
    assert "data-filter-type" not in markup, "конструктор раскрылся без «Модели»"


def test_model_mode_shows_the_constructor():
    markup = _fields(_base())
    assert "Стоп-слова (необязательно)" in markup
    for kind, label in (("noul", "Да/Нет"), ("choice", "Варианты"), ("score", "Шкала")):
        tab = _tag(markup, f'data-filter-type="{kind}"')
        assert 'role="tab"' in tab and label in markup
        assert f'aria-selected="{"true" if kind == "choice" else "false"}"' in tab
    assert 'role="tablist"' in markup and 'role="tabpanel"' in markup
    assert "Форма" in markup and "{ } JSON" in markup
    assert "Вопрос модели" in markup
    slider = _tag(markup, 'type="range"')
    for attr in ('min="1"', 'max="10"', 'step="0.5"', 'value="7"'):
        assert attr in slider, slider
    assert "Пропускаем пост, если «Реклама» или «Розыгрыш» ≥ 70%" in markup
    assert "Отсеивает" in markup and "Отбирает" in markup
    assert "checked" in _tag(markup, 'data-filter-direction value="exclude"')
    labels = re.findall(r'data-filter-option="label"[^>]*value="([^"]*)"', markup)
    assert labels == ["Реклама", "Розыгрыш", "Обычный пост"], labels
    assert markup.count("Пропускать") >= 3
    assert "+ Добавить вариант" in markup and "✕" in markup
    assert "Проверить на примере" in markup
    assert "tab-btn" not in markup, "tab-btn ловит переключатель разделов (main.js)"


def test_include_marks_answer():
    markup = _fields(_base(direction="include"))
    assert "Отвечать" in markup and "Пропускать" not in markup
    assert "Отвечаем, если «Реклама» или «Розыгрыш» ≥ 70%" in markup


def test_noul_and_score_fields():
    noul = _fields(_base(type="noul", yes="продают", no="новость", threshold=7.5))
    assert "Да, когда…" in noul and "Нет, когда…" in noul
    assert 'value="продают"' in _tag(noul, 'data-filter-field="yes"')
    assert "Пропускаем пост, если вероятность «да» ≥ 75%" in noul
    score = _fields(
        _base(type="score", levels=["Мало", "Средне", "Много"], direction="include")
    )
    levels = re.findall(r'data-filter-level[^>]*value="([^"]*)"', score)
    assert levels == ["Мало", "Средне", "Много"], levels
    assert "+ Добавить уровень" in score
    assert "Отвечаем, если балл ≥ 7 из 10" in score


def test_the_model_needs_a_key():
    no_key = {
        **DEFAULTS,
        "availability": {
            **DEFAULTS["availability"],
            "precheck": {"ok": False, "hint": "Нужен ключ OpenRouter"},
        },
    }
    markup = _fields(_base(mode="none"), no_key)
    assert "disabled" in _tag(markup, 'data-filter-mode value="model"')
    assert "Нужен ключ OpenRouter" in markup
    # сохранённую «Модель» можно выключить, но не потерять
    saved = _fields(_base(), no_key)
    assert "disabled" not in _tag(saved, 'data-filter-mode value="model"')


def test_user_text_is_escaped():
    evil = '<img src=x onerror="alert(1)">'
    markup = _fields(
        _base(options=[{"label": evil, "when": evil, "marked": True}], question=evil)
    )
    assert evil not in markup
    assert "&lt;img" in markup


def test_an_old_server_without_a_config_still_draws():
    """Окно выкладки: фронтенд новее API — конфига нет, блок рисуется
    «Без фильтра», форма не ломается."""
    markup = _fields({"mode": "auto"}, {"hints": {}, "availability": {}})
    assert "checked" in _tag(markup, 'data-filter-mode value="none"')


def test_threshold_captions():
    cap = lambda cfg: _call("thresholdCaption", cfg)  # noqa: E731
    assert cap({**MOVED, "options": MOVED["options"][:1]}) == (
        "Пропускаем пост, если «Реклама» ≥ 70%"
    )
    assert cap({**MOVED, "type": "noul", "threshold": 7.5, "direction": "include"}) == (
        "Отвечаем, если вероятность «да» ≥ 75%"
    )
    assert (
        cap({**MOVED, "type": "score", "threshold": 7.5, "direction": "include"})
        == "Отвечаем, если балл ≥ 7,5 из 10"
    )


def test_result_markup():
    shown = _call(
        "filterResultMarkup",
        {
            "passed": False,
            "outcome": "пропуск",
            "kind": "choice",
            "label": "Реклама",
            "probability": 0.93,
            "score": None,
            "threshold_met": True,
            "probabilities": {"Реклама": 0.93, "Обычный пост": 0.07},
            "reason": "Реклама (0,93)",
            "tokens": 10,
        },
        MOVED,
    )
    assert "«Реклама» — 93%" in shown
    assert "Обычный пост — 7%" in shown
    assert "пропуск" in shown and "пройден" in shown
    failed = _call(
        "filterResultMarkup",
        {"passed": None, "kind": "noul", "reason": "модель отказалась отвечать"},
        MOVED,
    )
    assert "Модель не ответила" in failed and "отказалась" in failed


def test_the_old_commenter_stop_words_field_is_gone():
    form = INDEX[INDEX.index('id="addCommenterForm"') :]
    form = form[: form.index("</form>")]
    assert 'id="commenterStopWords"' not in form, "старое поле стоп-слов осталось"
    # в окне источника поле стоп-слов — только у Сводки
    tag = _tag(INDEX, 'id="editSourceStopWords"')
    block = INDEX[: INDEX.index(tag)]
    group = block[block.rindex('<div class="form-group"') :]
    assert "data-digest-only" in group, "поле стоп-слов окна видно Комментатору"


# --------------------------------------------------------------------------
# Окно источника: настоящий sources.js
# --------------------------------------------------------------------------

HARNESS = r"""
const unescape = (s) => s.replace(/&lt;/g, '<').replace(/&gt;/g, '>')
  .replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&amp;/g, '&');

class El {
  constructor(id = '', tag = 'div') {
    this.id = id; this.tagName = tag.toUpperCase(); this.dataset = {}; this.style = {};
    this.attrs = {}; this.hidden = false; this.value = ''; this.checked = false;
    this.disabled = false; this.readOnly = false; this.textContent = ''; this.className = '';
    this._html = ''; this._kids = []; this._ls = {};
    const cls = new Set();
    this.classList = {
      add: (...c) => c.forEach(x => cls.add(x)),
      remove: (...c) => c.forEach(x => cls.delete(x)),
      toggle: (c, f) => { const on = f === undefined ? !cls.has(c) : f; on ? cls.add(c) : cls.delete(c); return on; },
      contains: (c) => cls.has(c),
    };
  }
  addEventListener(type, fn) { (this._ls[type] ||= []).push(fn); }
  removeEventListener() {}
  async fire(type, target = this, extra = {}) {
    for (const fn of this._ls[type] || []) await fn({ target, preventDefault() {}, ...extra });
  }
  set innerHTML(v) { this._html = String(v); this._kids = parse(this._html); }
  get innerHTML() { return this._html; }
  querySelectorAll(sel) { return this._kids.filter(k => k.matches(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  // Как у test_191, плюс несколько условий на атрибуты подряд:
  // `[data-filter-mode][value="words"]`.
  matches(sel) {
    const m = /^(?:\.([\w-]+))?((?:\[[\w-]+(?:="[^"]*")?\])*)(:checked)?$/.exec(sel);
    if (!m) return false;
    if (m[1] && !String(this.attrs.class || '').split(/\s+/).includes(m[1])) return false;
    const conds = [...m[2].matchAll(/\[([\w-]+)(?:="([^"]*)")?\]/g)];
    for (const [, name, value] of conds) {
      if (!(name in this.attrs)) return false;
      if (value !== undefined && this.attrs[name] !== value) return false;
    }
    if (m[3] && !this.checked) return false;
    return Boolean(m[1] || conds.length);
  }
  closest(sel) { return this.matches(sel) ? this : null; }
  focus() { globalThis.focused = this; } blur() {} remove() {} appendChild() {} select() {}
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
}

function parse(markup) {
  const out = [];
  const re = /<(input|textarea|select|datalist|button|div|span|p|b)\b([^>]*)>/g;
  let m;
  while ((m = re.exec(markup))) {
    const attrs = {};
    for (const a of m[2].matchAll(/([\w-]+)(?:="([^"]*)")?/g)) attrs[a[1]] = a[2] === undefined ? '' : unescape(a[2]);
    if (!Object.keys(attrs).some(k => k.startsWith('data-') || k === 'class')) continue;
    const el = new El(attrs.id || '', m[1]);
    el.attrs = attrs;
    for (const [k, v] of Object.entries(attrs)) {
      if (k.startsWith('data-')) el.dataset[k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = v;
    }
    el.checked = 'checked' in attrs; el.disabled = 'disabled' in attrs; el.readOnly = 'readonly' in attrs;
    el.type = attrs.type || ''; el.value = attrs.value || '';
    if (m[1] === 'textarea') {
      const end = markup.indexOf('</textarea>', re.lastIndex);
      el.value = unescape(markup.slice(re.lastIndex, end));
    }
    out.push(el);
  }
  out.forEach((el, i) => { el._kids = out.slice(i + 1); });
  return out;
}

const elements = {};
globalThis.document = {
  cookie: '',
  getElementById: (id) => (elements[id] ||= new El(id)),
  querySelector: () => new El(),
  querySelectorAll: () => [],
  addEventListener() {},
  createElement: (tag) => new El('', tag),
  body: new El('body'),
};
globalThis.window = globalThis;
globalThis.location = { pathname: '/sources', search: '', replace() {} };
globalThis.history = { pushState() {}, replaceState() {} };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
const copied = [];
Object.defineProperty(globalThis, 'navigator', {
  value: { clipboard: { writeText: async (t) => { copied.push(t); } } },
  configurable: true,
});

let confirmAnswer = true;
const confirms = [];
globalThis.confirm = (text) => { confirms.push(text); return confirmAnswer; };

const MOVED = __MOVED__;
const COMMENTER = {
  mode: 'auto', precheck_enabled: true, skip_categories: 'Реклама', writer_model: null,
  writer_provider: null, writer_prompt: '', daily_limit: 20, delay_min_seconds: 2,
  delay_max_seconds: 8, replies_enabled: false, replies_prompt: '', factcheck_enabled: false,
  factcheck_links: false, factcheck_max_claims: 3, factcheck_prompt: '',
  paused_until: null, pause_reason: null, filter_config: MOVED,
};
const card = (commenter) => ({
  public_id: 'cmt1', title: 'Комментатор', action_kind: 'commenter', interval_minutes: 60,
  answer_prompt: '', assembly_mode: 'prompt', html_markup: false, stop_words: 'казино\nставки',
  is_active: true, running: false, last_run_at: null, last_outcome: null,
  created_at: '2026-11-29T10:00:00Z', commenter: JSON.parse(JSON.stringify(commenter)),
  channels: [{ channel_id: 1, chat_target: '@news', chat_title: 'Новости', chat_id: 7,
    limit: 20, is_active: true, check_status: 'ok', publish_way: 'ready', placeholder_text: '' }],
});
let saved = JSON.parse(JSON.stringify(COMMENTER));
const DEFAULTS = {
  ...COMMENTER, writer_prompt: 'Шаблон', replies_prompt: 'Шаблон ответов',
  factcheck_prompt: 'Шаблон проверки', factcheck_max_claims_range: { min: 1, max: 5 }, hints: {},
  availability: { approve: { ok: true, hint: '' }, precheck: { ok: true, hint: '' },
    factcheck: { ok: true, hint: '' } },
  active_provider: 'openrouter',
  catalog: { presets: [], social_networks: [], filter_default: { ...MOVED, mode: 'none', words: '' },
    filter_templates: { commenter: MOVED } },
};
delete DEFAULTS.filter_config;

const requests = [];
const routes = {};
const reply = (status, body) => ({ ok: status < 400, status, json: async () => body });
globalThis.fetch = async (url, opts = {}) => {
  const method = (opts.method || 'GET').toUpperCase();
  const path = url.split('?')[0];
  const body = opts.body ? JSON.parse(opts.body) : null;
  requests.push({ method, path, body });
  const route = routes[`${method} ${path}`];
  if (route) { const [s, b] = await route(body); return reply(s, b); }
  if (method === 'GET' && path === '/api/sources') return reply(200, { sources: [card(saved)] });
  if (method === 'GET' && path === '/api/commenter/defaults') return reply(200, DEFAULTS);
  if (method === 'PATCH' && path === '/api/sources/cmt1/commenter') {
    saved = { ...saved, ...body };
    return reply(200, card(saved));
  }
  if (method === 'POST' && path === '/api/filter/preview') {
    return reply(200, { request: { model: 'liquid/d1.2-ultra', state: 'пример', questions: { filter: { type: body.filter_config.type } } } });
  }
  if (method === 'POST' && path === '/api/filter/test') {
    return reply(200, { result: { passed: false, outcome: 'пропуск', kind: 'choice', label: 'Реклама',
      probability: 0.93, score: null, threshold_met: true,
      probabilities: { 'Реклама': 0.93, 'Обычный пост': 0.07 }, reason: 'Реклама (0,93)', tokens: 9 } });
  }
  if (method === 'POST' && path === '/api/sources') return reply(201, { ...card(saved), title: body.title });
  if (path.endsWith('/check')) return reply(500, {});
  if (path.endsWith('/comments')) return reply(200, { entries: [] });
  return reply(200, {});
};

const settle = async (n = 10) => { for (let i = 0; i < n; i++) await new Promise(r => setTimeout(r, 5)); };
const m = await import('./static/js/sources.js');
const $ = (id) => document.getElementById(id);
const fields = $('editCommenterFields');
const block = () => fields.querySelector('[data-filter-block]');
const q = (sel) => block().querySelector(sel);
const qa = (sel) => block().querySelectorAll(sel);
const modalOpen = () => $('sourceModal').classList.contains('active');
const toast = () => ({ text: $('toastMsg').textContent, error: $('toast').className.includes('error') });
const patches = () => requests.filter(r => r.method === 'PATCH');
const commenterPatch = () => patches().filter(p => p.path === '/api/sources/cmt1/commenter').pop();
async function openWindow() { m.openSourceModal('cmt1'); await settle(); }
async function change(el) { await fields.fire('change', el); await settle(2); }
async function input(el, value) { el.value = value; await fields.fire('input', el); await settle(2); }
async function click(el) { await fields.fire('click', el); await settle(); }
async function pick(selector) { const el = q(selector); el.checked = true; await change(el); }
const save = async () => { await $('saveSourceBtn').fire('click'); await settle(); };
const done = (data) => console.log(JSON.stringify(data));

await m.loadSources();
await settle();
"""


def _run(body: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node недоступен — окно источника не исполнить")
    script = HARNESS.replace("__MOVED__", json.dumps(MOVED, ensure_ascii=False))
    proc = subprocess.run(
        [node, "--input-type=module", "--eval", script + body],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_switching_to_words_saves_the_filter_and_not_the_old_fields():
    out = _run(
        """
await openWindow();
const hasBlock = Boolean(block());
if (hasBlock) {
  await pick('[data-filter-mode][value="words"]');
}
const tabsLeft = hasBlock ? qa('[data-filter-type]').length : -1;
if (hasBlock) await input(q('[data-filter-field="words"]'), 'лотерея, казино');
await save();
done({ hasBlock, tabsLeft, body: (commenterPatch() || {}).body || null,
  source: patches().filter(p => p.path === '/api/sources/cmt1').map(p => p.body) });
"""
    )
    assert out["hasBlock"], "в окне нет блока фильтра"
    assert out["tabsLeft"] == 0, "конструктор остался в «Стоп-слова»"
    body = out["body"]
    assert body and body["filter_config"]["mode"] == "words", body
    assert body["filter_config"]["words"] == "лотерея, казино"
    assert "precheck_enabled" not in body and "skip_categories" not in body, (
        "старые поля вернули бы фильтр к переносу"
    )
    assert all("stop_words" not in b for b in out["source"]), out["source"]


def test_constructor_noul_threshold_and_direction_reach_the_server():
    out = _run(
        """
await openWindow();
await click(q('[data-filter-type="noul"]'));
const selected = q('[data-filter-type="noul"]').getAttribute('aria-selected');
await input(q('[data-filter-field="question"]'), 'Это реклама?');
await input(q('[data-filter-field="yes"]'), 'продают товар');
await pick('[data-filter-direction][value="include"]');
await input(q('[data-filter-field="threshold"]'), '7.5');
const caption = q('[data-filter-caption]').textContent;
await save();
done({ selected, caption, body: commenterPatch().body, toast: toast() });
"""
    )
    assert out["selected"] == "true"
    assert out["caption"] == "Отвечаем, если вероятность «да» ≥ 75%", out["caption"]
    cfg = out["body"]["filter_config"]
    assert cfg["type"] == "noul" and cfg["question"] == "Это реклама?"
    assert cfg["yes"] == "продают товар"
    assert cfg["direction"] == "include" and cfg["threshold"] == 7.5
    # вкладка не стёрла набранное в «Вариантах»
    assert [o["label"] for o in cfg["options"]] == [
        "Реклама",
        "Розыгрыш",
        "Обычный пост",
    ]
    assert out["toast"] == {"text": "Источник сохранён", "error": False}


def test_rows_are_added_marked_and_removed():
    out = _run(
        """
await openWindow();
await click(q('[data-filter-add="option"]'));
const rows = qa('[data-filter-option="label"]').length;
const last = qa('[data-filter-option="label"]')[rows - 1];
await input(last, 'Вакансия');
const mark = qa('[data-filter-option="marked"]')[rows - 1];
mark.checked = true; await change(mark);
await click(qa('[data-filter-remove="option"]')[1]);
await click(q('[data-filter-type="score"]'));
await click(q('[data-filter-add="level"]'));
const levels = qa('[data-filter-level]');
for (const [i, el] of levels.entries()) await input(el, `Уровень ${i}`);
await click(q('[data-filter-type="choice"]'));
await save();
done({ rows, body: commenterPatch().body });
"""
    )
    assert out["rows"] == 4
    cfg = out["body"]["filter_config"]
    assert [(o["label"], o["marked"]) for o in cfg["options"]] == [
        ("Реклама", True),
        ("Обычный пост", False),
        ("Вакансия", True),
    ]
    assert len(cfg["levels"]) >= 2 and cfg["levels"][0] == "Уровень 0"
    assert cfg["type"] == "choice"


def test_tabs_move_with_arrow_keys():
    out = _run(
        """
await openWindow();
await fields.fire('keydown', q('[data-filter-type="choice"]'), { key: 'ArrowRight' });
await settle();
const right = q('[data-filter-type="score"]').getAttribute('aria-selected');
await fields.fire('keydown', q('[data-filter-type="score"]'), { key: 'ArrowRight' });
await settle();
const wrapped = q('[data-filter-type="noul"]').getAttribute('aria-selected');
done({ right, wrapped, focused: globalThis.focused && globalThis.focused.dataset.filterType });
"""
    )
    assert out == {"right": "true", "wrapped": "true", "focused": "noul"}


def test_an_unsaved_filter_asks_before_closing():
    out = _run(
        """
await openWindow();
await $('cancelSourceBtn').fire('click');
const clean = { asked: confirms.length, open: modalOpen() };
await openWindow();
await pick('[data-filter-mode][value="none"]');
confirmAnswer = false;
await $('cancelSourceBtn').fire('click');
done({ clean, asked: confirms.length, open: modalOpen(), patches: patches().length });
"""
    )
    assert out["clean"] == {"asked": 0, "open": False}, "без правки окно спросило"
    assert out["asked"] == 1 and out["open"] is True, "правка фильтра выброшена молча"
    assert out["patches"] == 0


def test_json_view_shows_the_request_and_copies_it():
    out = _run(
        """
await openWindow();
await click(q('[data-filter-view="json"]'));
const preview = requests.filter(r => r.path === '/api/filter/preview').pop();
const shown = q('[data-filter-json]').value;
await click(q('[data-filter-copy]'));
await click(q('[data-filter-view="form"]'));
const back = Boolean(q('[data-filter-field="question"]'));
done({ preview: preview && preview.body, shown, copied, back });
"""
    )
    assert out["preview"]["filter_config"]["type"] == "choice", out["preview"]
    shown = json.loads(out["shown"])
    assert shown["model"] == "liquid/d1.2-ultra"
    assert out["copied"] == [out["shown"]], "«Копировать» не скопировал JSON"
    assert out["back"], "из JSON не вернуться к форме"


def test_check_on_an_example_shows_the_verdict():
    out = _run(
        """
await openWindow();
await input(q('[data-filter-sample]'), 'Купите курс со скидкой');
await click(q('[data-filter-test]'));
const call = requests.filter(r => r.path === '/api/filter/test').pop();
done({ call: call && call.body, result: block().innerHTML });
"""
    )
    assert out["call"]["text"] == "Купите курс со скидкой"
    assert out["call"]["filter_config"]["options"][0]["label"] == "Реклама"
    assert "«Реклама» — 93%" in out["result"]
    assert "пропуск" in out["result"]


def test_new_commenter_is_created_with_its_filter():
    out = _run(
        """
$('sourceKindStep').fire('click', Object.assign(new El(), { dataset: { sourceKind: 'commenter' },
  closest() { return this; } }));
await settle();
const add = $('addCommenterFields');
const b = add.querySelector('[data-filter-block]');
const mode = b && b.querySelector('[data-filter-mode][value="words"]');
if (mode) { mode.checked = true; await add.fire('change', mode); await settle(); }
const w = b && b.querySelector('[data-filter-field="words"]');
if (w) { w.value = 'ваканси'; await add.fire('input', w); }
$('commenterTitle').value = 'Новый';
$('addCommenterForm').elements = { namedItem: () => $('commenterInitialChannel') };
$('addCommenterForm').querySelector = () => $('createCommenterBtn');
await $('addCommenterForm').fire('submit');
await settle();
const post = requests.filter(r => r.method === 'POST' && r.path === '/api/sources').pop();
done({ body: post && post.body });
"""
    )
    body = out["body"]
    assert body, "Комментатор не создан"
    assert body["commenter"]["filter_config"]["mode"] == "words"
    assert body["commenter"]["filter_config"]["words"] == "ваканси"
    assert "stop_words" not in body, "создание шлёт старое поле стоп-слов"
