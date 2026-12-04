"""15.24: окно Комментатора не теряет настройки при сохранении.

Баг с прода 2026-12-04. Владелец включил в окне Комментатора «Проверку
фактов» и «Ссылки на источники», а в базе осталось `false`, и в логах web —
ни одного `PATCH`. Воспроизведение в браузере (настоящие `index.html` и
`static/js/*`, API — заглушки) показало, где настройки теряются молча:

- поля ещё грузятся или `/api/commenter/defaults` отказал — «Сохранить»
  пропускал `PATCH …/commenter`, писал название и каналы и показывал
  «Источник сохранён»;
- тумблеры выглядят сохраняемыми сразу (переключатель на карточке так и
  работает), а «✕» и «Отмена» молча выбрасывали правку — ровно картина логов:
  окно открыто, `PATCH` нет;
- настройки записались, а следующий шаг (название, канал) отказал — окно,
  открытое снова, рисовало тумблеры из старого списка, то есть выключенными.

Проверка поведенческая: node исполняет НАСТОЯЩИЙ `sources.js` на подставном
DOM и подставном `fetch`, жмёт кнопки окна обработчиками, которые повесил
сам модуль, и смотрит, какие запросы ушли и что сказано человеку.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# Подставной DOM: ровно столько, сколько трогают модули при импорте и окно
# источника. Разметку, которую модуль кладёт в innerHTML, разбирает мини-
# разборщик: элементы с атрибутами `data-*` становятся узлами, которые
# находит querySelector по `[data-x]`, `[data-x="y"]` и `:checked`.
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
  async fire(type, target = this) {
    for (const fn of this._ls[type] || []) await fn({ target, preventDefault() {} });
  }
  set innerHTML(v) { this._html = String(v); this._kids = parse(this._html); }
  get innerHTML() { return this._html; }
  querySelectorAll(sel) { return this._kids.filter(k => k.matches(sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  matches(sel) {
    const m = /^(?:\.([\w-]+))?(?:\[([\w-]+)(?:="([^"]*)")?\])?(:checked)?$/.exec(sel);
    if (!m) return false;
    if (m[1] && !String(this.attrs.class || '').split(/\s+/).includes(m[1])) return false;
    if (m[2] && !(m[2] in this.attrs)) return false;
    if (m[2] && m[3] !== undefined && this.attrs[m[2]] !== m[3]) return false;
    if (m[4] && !this.checked) return false;
    return Boolean(m[1] || m[2]);
  }
  closest(sel) { return this.matches(sel) ? this : null; }
  focus() {} blur() {} remove() {} appendChild() {}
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
  // Вложенности разборщик не знает: потомками узла считаются все узлы после
  // него. Первым совпадением у строки канала всё равно оказывается своё поле.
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

let confirmAnswer = true;
const confirms = [];
globalThis.confirm = (text) => { confirms.push(text); return confirmAnswer; };

const COMMENTER = {
  mode: 'approve', precheck_enabled: false, skip_categories: 'Реклама', writer_model: null,
  writer_provider: null, writer_prompt: '', daily_limit: 20, delay_min_seconds: 2,
  delay_max_seconds: 8, replies_enabled: false, replies_prompt: '', factcheck_enabled: false,
  factcheck_links: false, factcheck_max_claims: 3, factcheck_prompt: '',
  paused_until: null, pause_reason: null,
};
const card = (commenter) => ({
  public_id: 'cmt1', title: 'Комментатор', action_kind: 'commenter', interval_minutes: 60,
  answer_prompt: '', assembly_mode: 'prompt', html_markup: false, stop_words: '',
  is_active: true, running: false, last_run_at: null, last_outcome: null,
  created_at: '2026-11-29T10:00:00Z', commenter: { ...commenter },
  channels: [{ channel_id: 1, chat_target: '@news', chat_title: 'Новости', chat_id: 7,
    limit: 20, is_active: true, check_status: 'ok', publish_way: 'ready', placeholder_text: '' }],
});
let saved = { ...COMMENTER };
const DEFAULTS = {
  ...COMMENTER, writer_prompt: 'Шаблон', replies_prompt: 'Шаблон ответов',
  factcheck_prompt: 'Шаблон проверки', factcheck_max_claims_range: { min: 1, max: 5 }, hints: {},
  availability: { approve: { ok: true, hint: '' }, precheck: { ok: true, hint: '' },
    factcheck: { ok: true, hint: '' } },
  active_provider: 'openrouter',
};

const requests = [];
const routes = {};   // 'METHOD /path' -> () => [status, body] | Promise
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
  // проверка каналов не нужна этим сценариям: отказ — и окно не ждёт вердиктов
  if (path.endsWith('/check')) return reply(500, {});
  if (path.endsWith('/comments')) return reply(200, { entries: [] });
  return reply(200, {});
};

const settle = async (n = 10) => { for (let i = 0; i < n; i++) await new Promise(r => setTimeout(r, 5)); };
const m = await import('./static/js/sources.js');
const $ = (id) => document.getElementById(id);
const fields = $('editCommenterFields');
const field = (name) => fields.querySelector(`[data-cf="${name}"]`);
const modalOpen = () => $('sourceModal').classList.contains('active');
const toast = () => ({ text: $('toastMsg').textContent, error: $('toast').className.includes('error') });
const patches = () => requests.filter(r => r.method === 'PATCH');
async function openWindow() {
  m.openSourceModal('cmt1');
  await settle();
}
async function flipFactcheck() {
  field('factcheck_enabled').checked = true;
  await fields.fire('change', field('factcheck_enabled'));
  field('factcheck_links').checked = true;
}
const save = () => $('saveSourceBtn').fire('click');
const done = (data) => console.log(JSON.stringify(data));

await m.loadSources();
await settle();
"""


def _run(body: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node недоступен — окно источника не исполнить")
    proc = subprocess.run(
        [node, "--input-type=module", "--eval", HARNESS + body],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_switched_on_toggles_reach_the_server():
    """Штатный путь — тот, что владелец ждал: оба тумблера уходят `true`."""
    out = _run(
        """
await openWindow();
await flipFactcheck();
await save();
done({ patches: patches(), toast: toast() });
"""
    )
    sent = [p for p in out["patches"] if p["path"] == "/api/sources/cmt1/commenter"]
    assert len(sent) == 1, out["patches"]
    assert sent[0]["body"]["factcheck_enabled"] is True
    assert sent[0]["body"]["factcheck_links"] is True
    assert out["toast"] == {"text": "Источник сохранён", "error": False}


def test_save_while_fields_load_sends_nothing_and_says_why():
    """Поля ещё грузятся — «Сохранить» не пишет половину окна и не врёт
    «Источник сохранён»: настройки Комментатора при этом не ушли бы вовсе."""
    out = _run(
        """
let release;
routes['GET /api/commenter/defaults'] = () => new Promise(r => { release = () => r([200, DEFAULTS]); });
await openWindow();
await save();
await settle();
const result = { patches: patches(), toast: toast(), open: modalOpen() };
release();
await settle();
done(result);
"""
    )
    assert out["patches"] == [], "сохранение без полей Комментатора ушло на сервер"
    assert out["toast"]["error"] is True
    assert "Комментатор" in out["toast"]["text"], out["toast"]
    assert out["open"] is True, "окно закрылось — правка потеряна"


def test_failed_defaults_are_visible_and_block_the_save():
    """`/api/commenter/defaults` отказал — в окне сказано, что настройки не
    загрузились, а «Сохранить» не превращается в «Источник сохранён»."""
    out = _run(
        """
routes['GET /api/commenter/defaults'] = () => [502, { detail: 'Bad gateway' }];
await openWindow();
const shown = fields.innerHTML;
await save();
await settle();
done({ shown, patches: patches(), toast: toast() });
"""
    )
    assert "не загрузились" in out["shown"], out["shown"]
    assert out["patches"] == []
    assert out["toast"]["error"] is True
    assert out["toast"]["text"] != "Источник сохранён"


@pytest.mark.parametrize("button", ["closeSourceModalBtn", "cancelSourceBtn"])
def test_closing_with_unsaved_toggles_asks_first(button):
    """Тумблер выглядит сохранённым сразу (переключатель карточки так и
    работает). «✕»/«Отмена» с несохранённой правкой спрашивают, а не молча
    выбрасывают её. Без правки — закрывают без вопроса."""
    out = _run(
        f"""
await openWindow();
await $('{button}').fire('click');
const cleanClose = {{ asked: confirms.length, open: modalOpen() }};
await openWindow();
await flipFactcheck();
confirmAnswer = false;
await $('{button}').fire('click');
const refused = {{ asked: confirms.length, open: modalOpen() }};
confirmAnswer = true;
await $('{button}').fire('click');
done({{ cleanClose, refused, closed: !modalOpen(), patches: patches() }});
"""
    )
    assert out["cleanClose"] == {"asked": 0, "open": False}
    assert out["refused"]["asked"] == 1, "несохранённые тумблеры выброшены без вопроса"
    assert out["refused"]["open"] is True
    assert out["closed"] is True
    assert out["patches"] == []


def test_reopened_window_shows_what_was_saved():
    """Настройки записались, следующий шаг отказал — окно, открытое снова,
    показывает записанное, а не старый список: иначе выглядит «не сохранилось»."""
    out = _run(
        """
routes['PATCH /api/sources/cmt1'] = () => [400, { detail: 'Название занято' }];
await openWindow();
await flipFactcheck();
await save();
const failed = toast();
confirmAnswer = true;
await $('cancelSourceBtn').fire('click');
await openWindow();
done({
  failed,
  enabled: field('factcheck_enabled').checked,
  links: field('factcheck_links').checked,
  linksDisabled: field('factcheck_links').disabled,
});
"""
    )
    assert out["failed"] == {"text": "Название занято", "error": True}
    assert out["enabled"] is True, "окно рисует проверку фактов выключенной"
    assert out["links"] is True
    assert out["linksDisabled"] is False


def test_toggles_follow_the_tavily_key_on_every_open():
    """Состояние тумблеров — от ключа Tavily на момент открытия: ключ убрали
    между открытиями — выключенная проверка не включается, ссылки погашены."""
    out = _run(
        """
await openWindow();
const withKey = field('factcheck_enabled').disabled;
await $('closeSourceModalBtn').fire('click');
DEFAULTS.availability.factcheck = { ok: false, hint: 'Добавьте ключ Tavily на «Интеграции»' };
await openWindow();
done({
  withKey,
  withoutKey: field('factcheck_enabled').disabled,
  links: field('factcheck_links').disabled,
  hint: fields.innerHTML.includes('Добавьте ключ Tavily'),
});
"""
    )
    assert out == {"withKey": False, "withoutKey": True, "links": True, "hint": True}
