// sources.js — вкладка «Источники»: задача поиска и её каналы (11.7).
//
// До Фазы 11 интерфейс знал только «канал = монитор»: одна ссылка, один
// промпт, один лимит. Источник отвечает на вопрос «что ищем», канал — «где
// ищем», и у каждого канала свои лимит и промпт извлечения: шумный канал
// публикует полсотни постов в день, тихий — пять, и искать в них надо
// разное.
//
// Обработчики вешаются делегированием, а не атрибутом в разметке: при
// script-src 'self' инлайновый обработчик не исполняется, и кнопка молча
// мертва (9.8). Подстановки идут через html``, который экранирует: имя
// канала пишет его владелец, а не сервис (0.4).

import { apiFetch, apiGet } from './api.js';
import { html, raw, formatIntervalHuman, formatNextRun, checkBadge, promptBadge, channelRowMarkup, commenterFieldsMarkup, commenterChannelRowMarkup, commenterCheckText, commentLogRowMarkup, presetFor, styleHint, writesNowText, filterBlockMarkup, filterConfigOf, formatThreshold, thresholdCaption, FILTER_MAX_ITEMS, FILTER_TYPES, sourceActionsMarkup, commenterStatusText, showToast, openModalAnimated, closeModalAnimated, scenarioBadge, isWriterKind } from './render.js';
import { withSecret, clearSecret, fillSecretField } from './secrets.js';
import { setFilterChatOptions } from './messages.js';

const sourcesList = document.getElementById('sourcesList');
const sourcesCount = document.getElementById('sourcesCount');
const tabSourcesCount = document.getElementById('tabSourcesCount');

const addSourceDrawer = document.getElementById('addSourceDrawer');
const toggleAddSourceBtn = document.getElementById('toggleAddSourceBtn');
const closeAddSourceBtn = document.getElementById('closeAddSourceBtn');
const addSourceForm = document.getElementById('addSourceForm');
const sourceKindStep = document.getElementById('sourceKindStep');
const addCommenterForm = document.getElementById('addCommenterForm');
const addCommenterFields = document.getElementById('addCommenterFields');

const sourceModal = document.getElementById('sourceModal');
const sourceModalTitle = document.getElementById('sourceModalTitle');
const editSourceId = document.getElementById('editSourceId');
const editSourceTitle = document.getElementById('editSourceTitle');
const editSourceInterval = document.getElementById('editSourceInterval');
const editSourceStopWords = document.getElementById('editSourceStopWords');
const editSourceAnswerPrompt = document.getElementById('editSourceAnswerPrompt');
const editChannelsList = document.getElementById('editChannelsList');
const editChannelsCount = document.getElementById('editChannelsCount');
const newChannelTarget = document.getElementById('newChannelTarget');
const addChannelBtn = document.getElementById('addChannelBtn');
const saveSourceBtn = document.getElementById('saveSourceBtn');
const editCommenterFields = document.getElementById('editCommenterFields');
const commenterJournalStatus = document.getElementById('commenterJournalStatus');
const commenterJournalList = document.getElementById('commenterJournalList');
const commenterJournalCsv = document.getElementById('commenterJournalCsv');

// Webhook n8n (живёт на вкладке «Интеграция», обслуживается отсюда)
const webhookUrlInput = document.getElementById('webhookUrl');
const autoWebhookInput = document.getElementById('autoWebhook');
const saveWebhookBtn = document.getElementById('saveWebhookBtn');
const testWebhookBtn = document.getElementById('testWebhookBtn');
const clearWebhookBtn = document.getElementById('clearWebhookBtn');
const webhookUrlStatus = document.getElementById('webhookUrlStatus');

// Выбор канала из диалогов аккаунта
const dialogsModal = document.getElementById('dialogsModal');
const dialogsModalBody = document.getElementById('dialogsModalBody');

let currentSources = [];
let editing = null;

toggleAddSourceBtn.addEventListener('click', () => {
  const isOpen = addSourceDrawer.classList.toggle('open');
  toggleAddSourceBtn.textContent = isOpen ? '✕ Закрыть форму' : '+ Создать источник';
  if (isOpen) chooseSourceKind(null);
});

// Первый шаг создания — тип (15.11). Формы скрыты разметкой, пока тип не
// выбран: поля Сводки и Комментатора разные, и показывать их вперемешку
// значит спрашивать интервал у того, у кого его нет.
// Тип формы создания ответов: Комментатор или Собеседник (15.38) — одна
// форма, поля строит commenterFieldsMarkup своего типа.
let addKind = 'commenter';
// Подписи формы создания по типу: у Собеседника адрес — группа.
const ADD_LABELS = {
  commenter: {
    title: 'Комментарии в каналах про ИИ',
    channel: 'Канал (необязательно):',
    target: '@channel или https://t.me/...',
    submit: 'Создать Комментатор',
  },
  interlocutor: {
    title: 'Ответы в чатах про ИИ',
    channel: 'Группа (необязательно):',
    target: '@group или https://t.me/...',
    submit: 'Создать Собеседника',
  },
};

function chooseSourceKind(kind) {
  for (const button of sourceKindStep.querySelectorAll('[data-source-kind]')) {
    const chosen = button.dataset.sourceKind === kind;
    button.classList.toggle('btn-primary', chosen);
    button.classList.toggle('btn-secondary', !chosen);
  }
  addSourceForm.hidden = kind !== 'digest';
  addCommenterForm.hidden = !isWriterKind(kind);
  if (kind === 'digest') document.getElementById('sourceTitle').focus();
  if (isWriterKind(kind)) {
    addKind = kind;
    const labels = ADD_LABELS[kind];
    document.getElementById('commenterTitle').placeholder = labels.title;
    document.getElementById('commenterChannelLabel').textContent = labels.channel;
    document.getElementById('commenterInitialChannel').placeholder = labels.target;
    document.getElementById('createCommenterBtn').textContent = labels.submit;
    void prepareCommenterForm(kind);
  }
}

sourceKindStep.addEventListener('click', (event) => {
  const button = event.target.closest('[data-source-kind]');
  if (button) chooseSourceKind(button.dataset.sourceKind);
});

// Умолчания и доступность режимов — с сервера и каждый раз заново: бота
// могли подключить на «Интеграции» минуту назад.
async function loadCommenterDefaults() {
  const res = await apiGet('/api/commenter/defaults');
  if (!res.ok) throw new Error('Не удалось загрузить настройки Комментатора');
  const data = await res.json();
  const catalog = data.catalog || {};
  stylePresets = { commenter: catalog.presets || [], interlocutor: catalog.interlocutor_presets || [] };
  return data;
}

// Пресеты стиля (15.25) — из последних загруженных умолчаний, по типу: у
// Собеседника свой список (15.38).
let stylePresets = { commenter: [], interlocutor: [] };
// Тип формы на контейнере: создание и окно источника могут быть разных типов.
const formKinds = new Map();

function presetsOf(container) {
  return stylePresets[formKinds.get(container) || 'commenter'] || [];
}

// Список «Стиль комментария» и подпись «Сейчас пишет» — по тому, что сейчас
// в полях: правка текста превращает пресет в «Свой», тумблер меняет подпись.
function syncStyle(container) {
  const select = container.querySelector('[data-style-preset]');
  const writer = container.querySelector('[data-cf="writer_prompt"]');
  const factcheck = container.querySelector('[data-cf="factcheck_prompt"]');
  if (!select || !writer || !factcheck) return;
  const presets = presetsOf(container);
  select.value = presetFor(writer.value, factcheck.value, presets);
  const hint = container.querySelector('[data-style-hint]');
  if (hint) hint.textContent = styleHint(select.value, presets);
}

function syncWritesNow(container) {
  const label = container.querySelector('[data-writes-now]');
  const toggle = container.querySelector('[data-cf="factcheck_enabled"]');
  if (label && toggle) label.textContent = writesNowText(toggle.checked);
}

function syncCommenterForm(container) {
  syncStyle(container);
  syncWritesNow(container);
}

async function prepareCommenterForm(kind = 'commenter') {
  addCommenterFields.innerHTML = html`<div class="u-c-mute u-fs-caption u-p-sm-0">Загрузка…</div>`;
  try {
    const defaults = await loadCommenterDefaults();
    if (addKind !== kind) return;  // пока грузилось, выбрали другой тип
    formKinds.set(addCommenterFields, kind);
    addCommenterFields.innerHTML = commenterFieldsMarkup(null, defaults, 'add', kind);
    initFilter(addCommenterFields, null, defaults, kind);
    syncCommenterForm(addCommenterFields);
    void fillModelList(addCommenterFields);
    document.getElementById('commenterTitle').focus();
  } catch (e) {
    addCommenterFields.innerHTML = '';
    showToast(e.message, true);
  }
}

// Список моделей активного провайдера — в <datalist>: поиск по вводу даёт
// сам браузер, и ID, которого нет в списке, вписывается вручную. Список не
// загрузился — поле остаётся обычным вводом, это не ошибка формы.
async function fillModelList(container) {
  const list = container.querySelector('[data-models]');
  if (!list) return;
  try {
    let name = list.dataset.provider;
    if (!name) {
      const provider = await apiGet('/api/llm-provider');
      name = provider.ok ? (await provider.json()).provider : 'openrouter';
      list.dataset.provider = name;
    }
    const res = await apiGet(name === 'ollama' ? '/api/ollama/models' : '/api/openrouter/models');
    if (!res.ok) return;
    const data = await res.json();
    list.innerHTML = (data.models || []).map(m => html`<option value="${m.id}">${m.name || m.id}</option>`).join('');
  } catch (e) {
    /* без списка поле остаётся ручным вводом */
  }
}

// ✏️: поле только для чтения, пока карандаш не нажат. Сохраняется вместе с
// формой — отдельной кнопки «сохранить промпт» нет.
for (const container of [addCommenterFields, editCommenterFields]) {
  container.addEventListener('click', (event) => {
    const button = event.target.closest('[data-unlock]');
    if (!button) return;
    const field = container.querySelector(`[data-cf="${button.dataset.unlock}"]`);
    if (!field) return;
    field.readOnly = false;
    field.focus();
    button.hidden = true;
  });
}

// Ссылки на источники — только при включённой проверке фактов (15.22):
// выключили проверку — тумблер ссылок гаснет и выключается, сервер иначе
// ответил бы 400.
for (const container of [addCommenterFields, editCommenterFields]) {
  container.addEventListener('change', (event) => {
    if (!event.target.matches('[data-cf="factcheck_enabled"]')) return;
    syncWritesNow(container);
    // соцсети (15.26) гаснут вместе с проверкой, но выбор не сбрасывается
    for (const chip of container.querySelectorAll('[data-social]')) chip.disabled = !event.target.checked;
    const links = container.querySelector('[data-cf="factcheck_links"]');
    if (!links) return;
    links.disabled = !event.target.checked;
    if (!event.target.checked) links.checked = false;
  });
}

// Кнопка соцсети (15.26): нажата — поиск в ней разрешён. Состояние — в
// aria-pressed (его читает и экранный диктор), вид — сменой целых классов.
function pressSocial(chip, on) {
  chip.setAttribute('aria-pressed', on ? 'true' : 'false');
  chip.classList.toggle('btn-primary', on);
  chip.classList.toggle('btn-secondary', !on);
}

for (const container of [addCommenterFields, editCommenterFields]) {
  container.addEventListener('click', (event) => {
    const chip = event.target.closest('[data-social]');
    if (!chip || chip.disabled) return;
    pressSocial(chip, chip.getAttribute('aria-pressed') !== 'true');
  });
}

// Пресет стиля (15.25) заполняет оба промпта и ничего не сохраняет: сохраняет
// кнопка окна, а закрытие без неё спросит — это обычная несохранённая правка.
for (const container of [addCommenterFields, editCommenterFields]) {
  container.addEventListener('change', (event) => {
    if (!event.target.matches('[data-style-preset]')) return;
    const preset = presetsOf(container).find(p => p.id === event.target.value);
    if (!preset) return;
    const writer = container.querySelector('[data-cf="writer_prompt"]');
    const factcheck = container.querySelector('[data-cf="factcheck_prompt"]');
    if (writer) writer.value = preset.writer_prompt;
    if (factcheck) factcheck.value = preset.factcheck_prompt;
    syncStyle(container);
  });
  container.addEventListener('input', (event) => {
    if (event.target.matches('[data-cf="writer_prompt"]') || event.target.matches('[data-cf="factcheck_prompt"]')) {
      syncStyle(container);
    }
  });
}

// Поля Комментатора из формы — тем же набором имён, что принимает сервер.
// Числа проверяет сервер; здесь только пустое поле не превращается в NaN.
function collectCommenterFields(container) {
  if (!container.querySelector('[data-cf]')) {
    throw new Error('Настройки Комментатора не загружены — ничего не сохранено. Дождитесь их или откройте окно заново');
  }
  const field = (name) => container.querySelector(`[data-cf="${name}"]`);
  const number = (name, what = 'Заполните суточный лимит и задержку числами') => {
    const value = parseInt(field(name).value, 10);
    if (!Number.isFinite(value)) throw new Error(what);
    return value;
  };
  const mode = container.querySelector('[data-cf="mode"]:checked');
  const fields = {
    mode: mode ? mode.value : 'auto',
    writer_prompt: field('writer_prompt').value,
    daily_limit: number('daily_limit'),
    delay_min_seconds: number('delay_min_seconds'),
    delay_max_seconds: number('delay_max_seconds'),
    factcheck_enabled: field('factcheck_enabled').checked,
    factcheck_links: field('factcheck_enabled').checked && field('factcheck_links').checked,
    factcheck_max_claims: number('factcheck_max_claims', 'Укажите, сколько утверждений проверять, числом'),
    factcheck_prompt: field('factcheck_prompt').value,
  };
  // Ответы на ответы — только у Комментатора: у Собеседника полей нет, а
  // присланные сервер отверг бы (15.34).
  if (field('replies_enabled')) {
    fields.replies_enabled = field('replies_enabled').checked;
    fields.replies_prompt = field('replies_prompt').value;
  }
  // Контекст и паузы — только у Собеседника (15.38).
  if (field('context_messages')) {
    fields.context_messages = number('context_messages', 'Укажите, сколько сообщений контекста, числом');
    fields.chat_cooldown_minutes = number('chat_cooldown_minutes', 'Заполните паузы чата и человека числами');
    fields.person_cooldown_hours = number('person_cooldown_hours', 'Заполните паузы чата и человека числами');
  }
  // Фильтр перед ответом (15.33) — из состояния блока. Прежние
  // precheck_enabled/skip_categories не шлются: присланные без конфига, они
  // вернули бы фильтр к переносу из старых полей.
  const filter = filterStates.get(container);
  if (filter) fields.filter_config = JSON.parse(JSON.stringify(filter.config));
  // Соцсети (15.26) — только если кнопки нарисованы: без них пустой список
  // стёр бы сохранённый выбор.
  const chips = [...container.querySelectorAll('[data-social]')];
  if (chips.length) {
    fields.factcheck_social = chips
      .filter(chip => chip.getAttribute('aria-pressed') === 'true')
      .map(chip => chip.dataset.social);
  }
  // Модель уходит только изменённой и вместе с провайдером, чей список
  // показан (15.14). Неизменённая не шлётся: иначе сохранение формы при
  // другом активном провайдере перепривязало бы её к чужому провайдеру.
  const model = field('writer_model');
  const value = model.value.trim();
  if (value !== (model.dataset.saved || '')) {
    fields.writer_model = value;
    const list = container.querySelector('[data-models]');
    if (list && list.dataset.provider) fields.writer_provider = list.dataset.provider;
  }
  return fields;
}

// --------------------------------------------------------------------------
// «Фильтр перед ответом» (15.33). Состояние — на контейнер формы (создание
// и окно источника); блок перерисовывается целиком после смены режима,
// вкладки, направления и строк, а набор текста только пишет в состояние —
// фокус и курсор не теряются. Сохраняет кнопка окна или создание.
// --------------------------------------------------------------------------

const filterStates = new Map();

function initFilter(container, settings, defaults, kind = 'commenter') {
  filterStates.set(container, {
    config: filterConfigOf(settings, defaults, kind),
    kind,
    context: '',
    defaults,
    view: 'form',
    preview: '',
    sample: '',
    result: null,
    testing: false,
    error: '',
  });
}

function filterScope(container) {
  return container === editCommenterFields ? 'edit' : 'add';
}

function redrawFilter(container, focus) {
  const block = container.querySelector('[data-filter-block]');
  const st = filterStates.get(container);
  if (!block || !st) return;
  block.innerHTML = filterBlockMarkup(st, st.defaults, filterScope(container));
  const target = focus ? block.querySelector(focus) : null;
  if (target) target.focus();
}

function syncThreshold(container, st) {
  const block = container.querySelector('[data-filter-block]');
  if (!block) return;
  const value = block.querySelector('[data-filter-threshold-value]');
  if (value) value.textContent = formatThreshold(st.config.threshold);
  const slider = block.querySelector('[data-filter-field="threshold"]');
  if (slider) slider.setAttribute('aria-valuetext', formatThreshold(st.config.threshold));
  const caption = block.querySelector('[data-filter-caption]');
  if (caption) caption.textContent = thresholdCaption(st.config);
}

// Пустой список не даёт ни выбрать, ни отметить: две строки — минимум
// «Вариантов» и «Шкалы». «Модель» у пустого конфига берёт вопрос и варианты
// из шаблона Комментатора (перенос категорий).
function ensureRows(st) {
  const c = st.config;
  if (c.type === 'choice') {
    while (c.options.length < 2) c.options.push({ label: '', when: '', marked: false });
  }
  if (c.type === 'score') {
    while (c.levels.length < 2) c.levels.push('');
  }
}

function enterModel(st) {
  const c = st.config;
  const catalog = (st.defaults && st.defaults.catalog) || {};
  const template = (catalog.filter_templates || {})[st.kind || 'commenter'];
  // Собеседник (15.38): из «Ключевых слов» в «Модель» — его шаблон «Да/Нет»
  // про ИИ, «Отбирает», порог 7,5; набранные слова остаются предфильтром.
  if (st.kind === 'interlocutor' && template && !c.question) {
    for (const key of ['type', 'question', 'yes', 'no', 'threshold', 'direction']) c[key] = template[key];
    c.options = JSON.parse(JSON.stringify(template.options || []));
    c.levels = [...(template.levels || [])];
  }
  if (template && c.type === 'choice' && !c.options.some(o => o.label)) {
    c.options = JSON.parse(JSON.stringify(template.options || []));
    if (!c.question) c.question = template.question || '';
  }
  ensureRows(st);
}

function chooseFilterTab(container, attr, id) {
  const st = filterStates.get(container);
  if (!st) return;
  if (attr === 'type') {
    st.config.type = id;
    st.result = null;
    ensureRows(st);
    redrawFilter(container, `[data-filter-type="${id}"]`);
    return;
  }
  st.view = id;
  st.error = '';
  redrawFilter(container, `[data-filter-view="${id}"]`);
  if (id === 'json') void loadFilterPreview(container, st);
}

async function filterRequest(path, st, text) {
  const res = await apiFetch(path, {
    method: 'POST',
    // Собеседник (15.35): пример — сообщение с контекстом беседы
    body: st.kind === 'interlocutor'
      ? { filter_config: st.config, text, context: st.context || '', kind: 'interlocutor' }
      : { filter_config: st.config, text },
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(typeof data.detail === 'string' ? data.detail : 'Запрос не удался');
  }
  return data;
}

async function loadFilterPreview(container, st) {
  st.preview = '';
  try {
    const data = await filterRequest('/api/filter/preview', st, st.sample.trim() || null);
    st.preview = JSON.stringify(data.request, null, 2);
  } catch (e) {
    st.error = e.message;
  }
  if (filterStates.get(container) === st && st.view === 'json') {
    redrawFilter(container, '[data-filter-view="json"]');
  }
}

async function copyFilterJson(container) {
  const st = filterStates.get(container);
  if (!st || !st.preview) return;
  try {
    await navigator.clipboard.writeText(st.preview);
    showToast('Запрос скопирован');
  } catch (e) {
    const area = container.querySelector('[data-filter-block]').querySelector('[data-filter-json]');
    if (area) area.select();
    showToast('Не удалось скопировать: текст выделен — скопируйте его сочетанием клавиш', true);
  }
}

async function testFilter(container) {
  const st = filterStates.get(container);
  if (!st || st.testing) return;
  const text = st.sample.trim();
  st.result = null;
  st.error = text ? '' : 'Вставьте текст примера';
  if (!text) {
    redrawFilter(container, '[data-filter-sample]');
    return;
  }
  st.testing = true;
  redrawFilter(container);
  try {
    st.result = (await filterRequest('/api/filter/test', st, text)).result || null;
  } catch (e) {
    st.error = e.message;
  } finally {
    st.testing = false;
  }
  if (filterStates.get(container) === st) redrawFilter(container, '[data-filter-test]');
}

for (const container of [addCommenterFields, editCommenterFields]) {
  container.addEventListener('change', (event) => {
    const st = filterStates.get(container);
    const el = event.target;
    if (!st) return;
    if (el.matches('[data-filter-mode]')) {
      st.config.mode = el.value;
      st.result = null;
      st.error = '';
      if (el.value === 'model') enterModel(st);
      redrawFilter(container, `[data-filter-mode][value="${el.value}"]`);
    } else if (el.matches('[data-filter-direction]')) {
      st.config.direction = el.value;
      st.result = null;
      redrawFilter(container, `[data-filter-direction][value="${el.value}"]`);
    } else if (el.matches('[data-filter-option="marked"]')) {
      const option = st.config.options[Number(el.dataset.index)];
      if (option) option.marked = el.checked;
      syncThreshold(container, st);
    }
  });
  container.addEventListener('input', (event) => {
    const st = filterStates.get(container);
    const el = event.target;
    if (!st) return;
    if (el.matches('[data-filter-field]')) {
      const name = el.dataset.filterField;
      if (name === 'threshold') {
        st.config.threshold = Number(el.value);
        syncThreshold(container, st);
      } else {
        st.config[name] = el.value;
      }
    } else if (el.matches('[data-filter-option]')) {
      const option = st.config.options[Number(el.dataset.index)];
      if (option && el.dataset.filterOption !== 'marked') option[el.dataset.filterOption] = el.value;
      syncThreshold(container, st);
    } else if (el.matches('[data-filter-level]')) {
      st.config.levels[Number(el.dataset.index)] = el.value;
    } else if (el.matches('[data-filter-sample]')) {
      st.sample = el.value;
    } else if (el.matches('[data-filter-context]')) {
      st.context = el.value;
    }
  });
  container.addEventListener('click', (event) => {
    const st = filterStates.get(container);
    if (!st) return undefined;
    const tab = event.target.closest('[data-filter-type]') || event.target.closest('[data-filter-view]');
    if (tab) {
      const attr = tab.dataset.filterType ? 'type' : 'view';
      return chooseFilterTab(container, attr, tab.dataset.filterType || tab.dataset.filterView);
    }
    const add = event.target.closest('[data-filter-add]');
    if (add) {
      const list = add.dataset.filterAdd === 'level' ? st.config.levels : st.config.options;
      if (list.length >= FILTER_MAX_ITEMS) return undefined;
      list.push(add.dataset.filterAdd === 'level' ? '' : { label: '', when: '', marked: false });
      const field = add.dataset.filterAdd === 'level' ? '[data-filter-level]' : '[data-filter-option="label"]';
      redrawFilter(container);
      const rows = container.querySelector('[data-filter-block]').querySelectorAll(field);
      if (rows.length) rows[rows.length - 1].focus();
      return undefined;
    }
    const remove = event.target.closest('[data-filter-remove]');
    if (remove) {
      const list = remove.dataset.filterRemove === 'level' ? st.config.levels : st.config.options;
      list.splice(Number(remove.dataset.index), 1);
      redrawFilter(container, `[data-filter-add="${remove.dataset.filterRemove}"]`);
      return undefined;
    }
    if (event.target.closest('[data-filter-copy]')) return copyFilterJson(container);
    if (event.target.closest('[data-filter-test]')) return testFilter(container);
    return undefined;
  });
  // Вкладки с клавиатуры (WAI-ARIA tabs): стрелки ходят по кругу, Home/End —
  // к краям; выбранная вкладка получает фокус.
  container.addEventListener('keydown', (event) => {
    const tab = event.target.closest('[data-filter-type]') || event.target.closest('[data-filter-view]');
    if (!tab) return;
    const attr = tab.dataset.filterType ? 'type' : 'view';
    const order = attr === 'type' ? FILTER_TYPES : ['form', 'json'];
    const at = order.indexOf(tab.dataset.filterType || tab.dataset.filterView);
    let next = null;
    if (event.key === 'ArrowRight') next = order[(at + 1) % order.length];
    else if (event.key === 'ArrowLeft') next = order[(at - 1 + order.length) % order.length];
    else if (event.key === 'Home') next = order[0];
    else if (event.key === 'End') next = order[order.length - 1];
    if (next === null) return;
    event.preventDefault();
    chooseFilterTab(container, attr, next);
  });
}

closeAddSourceBtn.addEventListener('click', closeAddSourceDrawer);

function closeAddSourceDrawer() {
  addSourceDrawer.classList.remove('open');
  toggleAddSourceBtn.textContent = '+ Создать источник';
  chooseSourceKind(null);
  addCommenterFields.innerHTML = '';
}

export async function loadSources() {
  try {
    const res = await apiGet('/api/sources');
    if (!res.ok) throw new Error('Не удалось загрузить источники');
    const data = await res.json();
    currentSources = data.sources || [];
    renderSources();
    await loadWebhookConfig();
    setFilterChatOptions(
      currentSources.flatMap(s => s.channels.map(c => ({
        chat_id: c.chat_id,
        chat_title: c.chat_title,
      })))
    );
  } catch (e) {
    showToast('Ошибка загрузки источников', true);
  }
}

function channelChips(source) {
  if (!source.channels.length) {
    return html`<span class="clean-pill" title="Источник без каналов не опрашивается">Нет каналов</span>`;
  }
  return source.channels.map(c => {
    // Исход проверки — на самом чипе: человек спрашивает «все ли источники
    // встали», и ответ обязан быть там же, где список, а не в другом экране.
    const badge = checkBadge(c);
    return html`
    <span class="clean-pill ${c.is_active ? '' : 'clean-pill-muted'}" title="Лимит: ${c.limit} постов за опрос">
      <span class="check-dot ${badge.cls}" title="${badge.title}">${badge.mark}</span>
      ${c.chat_title || c.chat_target} <span class="clean-pill-sub">• ${c.limit}</span>
    </span>
  `;
  }).join('');
}

// Исход последнего прогона на карточке (13.32) — и по расписанию тоже:
// замолчавший источник иначе выглядел так же, как работающий.
const OUTCOME_SHORT = {
  no_new: 'новых постов нет',
  filtered_out: 'всё отсеяно стоп-словами',
  dispatched: 'сводка отправлена',
  failed: 'каналы не прочитаны',
  no_channels: 'нет включённых каналов',
  no_account: 'нет Telegram-аккаунта',
  flood_wait: 'Telegram просит подождать',
  error: 'ошибка, см. журнал',
};

// Бейдж типа действия (15.1): таблица одна на карточку и вкладку «Логи» —
// `scenarioBadge` в render.js (15.12).
function kindBadge(s) {
  return scenarioBadge(s.action_kind);
}

function renderSources() {
  sourcesCount.textContent = currentSources.length;
  tabSourcesCount.textContent = currentSources.length;

  if (currentSources.length === 0) {
    sourcesList.innerHTML = html`
      <div class="u-ta-center u-c-mute u-p-3xl u-bg-canvas u-bd-1-solid-hairline u-rad-md">
        Источников пока нет. Нажмите <b>«+ Создать источник»</b> — это задача поиска, в которую потом добавляются каналы.
      </div>
    `;
    return;
  }

  // У Комментатора нет расписания (15.7: работает от новых постов): вместо
  // интервала и отсчёта — режим и пауза, если Telegram её назначил. Кнопки
  // карточки строит sourceActionsMarkup: у Комментатора нет «Запустить» и
  // «Разобрать заново».
  sourcesList.innerHTML = currentSources.map(s => html`
    <div class="monitor-row-card ${s.is_active ? '' : 'inactive'}" id="source-${s.public_id}">
      <div class="channel-main-info">
        ${raw(kindBadge(s))}
        <div class="channel-title" title="${s.title}">${s.title}</div>
        <div class="channel-target">${s.channels.length} канал(ов)</div>
      </div>

      <div class="channel-meta-group">
        <div class="meta-pills-row">${raw(channelChips(s))}</div>
        <div class="meta-timeline-row">
          ${isWriterKind(s.action_kind) ? raw(html`
          <span class="timeline-segment" title="Режим источника">${commenterStatusText(s, new Date())}</span>`) : raw(html`
          <span class="timeline-segment">${raw(formatIntervalHuman(s.interval_minutes))}</span>
          <span class="timeline-divider">•</span>
          <span class="timeline-segment" title="Время последнего прогона">
            Последний: ${s.last_run_at ? new Date(s.last_run_at).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}) : 'ещё не было'}${s.last_outcome ? ' — ' + (OUTCOME_SHORT[s.last_outcome] || s.last_outcome) : ''}
          </span>
          <span class="timeline-divider">•</span>
          <span class="timeline-next-status ${s.is_active ? 'active' : ''}" title="Расчётное время следующего прогона">
            <span class="pulse-dot ${s.is_active ? '' : 'paused'}"></span>
            <span data-next-run="${s.public_id}">${formatNextRun(s)}</span>
          </span>`)}
          ${s.stop_words ? raw(html`<span class="timeline-divider">•</span><span class="timeline-segment">стоп-слова заданы</span>`) : ''}
        </div>
      </div>

      <div class="channel-actions-group u-d-flex u-items-center u-gap-sm" >
        ${raw(sourceActionsMarkup(s))}
      </div>
    </div>
  `).join('');
}

// Пересчёт счётчиков обратного отсчёта: их значение стареет само по себе,
// без единого события. Трогается ТОЛЬКО текст счётчика — не весь список:
// кнопка «Запустить» гаснет на время запроса к серверу, и перерисовка раз в
// 15 секунд вернула бы её в строй посреди запроса, то есть позволила бы
// запустить прогон дважды.
//
// Адресация идёт перебором узлов, а не селектором с подстановкой:
// `public_id` старых источников — это имена каналов, и собирать из них
// селектор значит зависеть от того, что в них не встретится ничего
// особенного.
export function refreshSourceTimers() {
  if (!sourcesList || currentSources.length === 0) return;
  sourcesList.querySelectorAll('[data-next-run]').forEach(cell => {
    const source = currentSources.find(item => item.public_id === cell.dataset.nextRun);
    if (source) cell.textContent = formatNextRun(source);
  });
}

async function saveNewSource(form, titleInput, body) {
  const title = titleInput.value.trim();
  const button = form.querySelector('button[type="submit"]');
  if (!title || button.disabled) return;
  const channelInput = form.elements.namedItem('initialChannel');
  const target = channelInput.value.trim();
  // Отдельный маршрут нужен при независимой выкладке фронтенда и API:
  // старая версия API приняла бы обычный запрос и проигнорировала канал.
  const endpoint = target ? '/api/sources/with-channel' : '/api/sources';
  const initialChannel = target ? { initial_channel: { chat_target: target } } : {};
  button.disabled = true;
  try {
    const res = await apiFetch(endpoint, {
      method: 'POST',
      body: { title, ...body, ...initialChannel },
    });
    const created = await res.json();
    if (!res.ok) {
      throw new Error(typeof created.detail === 'string' && res.status !== 404
        ? created.detail : 'Не удалось создать источник');
    }
    titleInput.value = '';
    channelInput.value = '';
    closeAddSourceDrawer();
    showToast(`Источник «${created.title}» создан`);
    await loadSources();
  } catch (e) {
    showToast(e.message, true);
  } finally {
    button.disabled = false;
  }
}

addSourceForm.addEventListener('submit', (event) => {
  event.preventDefault();
  void saveNewSource(addSourceForm, document.getElementById('sourceTitle'), {
    interval_minutes: parseInt(document.getElementById('sourceInterval').value, 10),
    stop_words: document.getElementById('sourceStopWords').value,
    answer_prompt: document.getElementById('sourceAnswerPrompt').value,
    assembly_mode: document.getElementById('sourceAssemblyMode').value,
    html_markup: document.getElementById('sourceHtmlMarkup').checked,
  });
});

addCommenterForm.addEventListener('submit', (event) => {
  event.preventDefault();
  if (!addCommenterFields.querySelector('[data-cf="mode"]')) return;
  void saveNewSource(addCommenterForm, document.getElementById('commenterTitle'), {
    action_kind: addKind,
    commenter: collectCommenterFields(addCommenterFields),
  });
});

// --------------------------------------------------------------------------
// Модалка источника
// --------------------------------------------------------------------------

function renderChannelRows() {
  editChannelsCount.textContent = editing.channels.length;
  if (!editing.channels.length) {
    editChannelsList.innerHTML = html`
      <div class="u-c-mute u-fs-caption u-p-sm-0">
        Каналов нет. Источник без каналов не опрашивается.
      </div>
    `;
    return;
  }
  const kind = editing.action_kind;
  const row = isCommenter(editing) ? (c) => commenterChannelRowMarkup(c, kind) : channelRowMarkup;
  editChannelsList.innerHTML = editing.channels.map(row).join('');
}

// Источник с настройками ответов: Комментатор или Собеседник (15.38) — одно
// окно, одна строка настроек, один журнал.
function isCommenter(source) {
  return Boolean(source) && isWriterKind(source.action_kind);
}

// Сколько браузерный сеанс не повторяет проверку одного источника (13.7).
// Владелец выбрал «проверять при открытии окна»; порог снимает только
// патологию «открыл-закрыл десять раз подряд» — у источника с девятью
// каналами это девяносто разрешений в Telegram и FloodWait на весь аккаунт,
// то есть встанут ВСЕ источники. Отсчёт местный, по моменту ЗАПУСКА: сверять
// серверный `checked_at` с часами браузера значит зависеть от того, что они
// сходятся.
const CHECK_FRESH_MS = 60000;
const lastCheckStartedAt = new Map();
// Маркер сеанса окна: закрыли окно или открыли другое — прежний опрос
// прекращается и чужих вердиктов не пишет.
let checkSession = 0;

async function checkChannelsOnOpen(publicId) {
  if (!editing || !editing.channels.length) return;
  const session = ++checkSession;
  if (Date.now() - (lastCheckStartedAt.get(publicId) || 0) < CHECK_FRESH_MS) return;
  lastCheckStartedAt.set(publicId, Date.now());
  markVerdictsPending();
  try {
    const res = await apiFetch(`/api/sources/${publicId}/check`, { method: 'POST' });
    if (!res.ok) {
      // Отказ не должен выглядеть как идущая проверка: ⏳ навсегда — это
      // вечное «идёт работа» там, где работы нет. Возвращаются СОХРАНЁННЫЕ
      // вердикты: показать последнее, что мы действительно знаем, честно;
      // дорисовать зелёный — нет.
      applyCheckVerdicts(editing.channels);
      return;
    }
  } catch (e) {
    applyCheckVerdicts(editing.channels);
    return;
  }
  await waitForVerdicts(publicId, session);
}

function markVerdictsPending() {
  for (const dot of editChannelsList.querySelectorAll('.check-dot')) {
    dot.className = 'check-dot check-dot-unknown';
    dot.title = 'Проверяю канал…';
    dot.textContent = '⏳';
  }
}

async function waitForVerdicts(publicId, session, attempt = 0) {
  if (attempt > 40) {
    // Обход не отчитался за отведённое время — то же правило, что выше:
    // лучше последний известный вердикт, чем застывшее «проверяю».
    if (session === checkSession && editing) applyCheckVerdicts(editing.channels);
    return;
  }
  await new Promise(resolve => setTimeout(resolve, 3000));
  if (session !== checkSession || !editing || editing.public_id !== publicId) return;
  try {
    const res = await apiGet(`/api/sources/${publicId}/status`);
    if (!res.ok) return;
    const status = await res.json();
    if (!status.checking) {
      const list = await apiGet('/api/sources');
      if (!list.ok) return;
      const data = await list.json();
      const fresh = (data.sources || []).find(s => s.public_id === publicId);
      if (fresh && session === checkSession && editing) {
        applyCheckVerdicts(fresh.channels || []);
      }
      return;
    }
  } catch (e) {
    /* сеть моргнула — попробуем на следующем круге */
  }
  await waitForVerdicts(publicId, session, attempt + 1);
}

function applyCheckVerdicts(channels) {
  // Вписываются ТОЛЬКО поля вердикта и обновляются ТОЛЬКО значки. Строки НЕ
  // перерисовываются: пока шла проверка, человек правил промпт, и
  // перерисовка стёрла бы набранное. Тот же приём, которым обновляется
  // счётчик до следующего прогона, не трогая карточку.
  const byId = new Map(channels.map(c => [c.channel_id, c]));
  for (const row of editChannelsList.querySelectorAll('[data-channel-row]')) {
    const incoming = byId.get(Number(row.dataset.channelRow));
    if (!incoming) continue;
    const mine = editing.channels.find(c => c.channel_id === incoming.channel_id);
    if (mine) {
      mine.check_status = incoming.check_status;
      mine.check_detail = incoming.check_detail;
      mine.checked_at = incoming.checked_at;
      // канал Комментатора включает и выключает проверка (15.6)
      mine.is_active = incoming.is_active;
    }
    const text = row.querySelector('[data-check-text]');
    if (text) text.textContent = commenterCheckText(incoming, editing && editing.action_kind);
    const dot = row.querySelector('.check-dot');
    if (!dot) continue;
    const badge = checkBadge(incoming);
    dot.className = `check-dot ${badge.cls}`;
    dot.title = badge.title;
    dot.textContent = badge.mark;
  }
}

export function openSourceModal(publicId) {
  const source = currentSources.find(s => s.public_id === publicId);
  if (!source) return;
  editing = JSON.parse(JSON.stringify(source));
  editSourceId.value = source.public_id;
  sourceModalTitle.textContent = `Источник: ${source.title}`;
  editSourceTitle.value = source.title;
  editSourceInterval.value = String(source.interval_minutes || 60);
  editSourceStopWords.value = source.stop_words || '';
  editSourceAnswerPrompt.value = source.answer_prompt || '';
  document.getElementById('editSourceAssemblyMode').value = source.assembly_mode || 'prompt';
  document.getElementById('editSourceHtmlMarkup').checked = Boolean(source.html_markup);
  newChannelTarget.value = '';
  showFieldsOfKind(source);
  renderChannelRows();
  openModalAnimated(sourceModal);
  // Проверка не ждётся: окно открывается сразу и пригодно к работе, вердикты
  // подъезжают в значки по мере обхода.
  void checkChannelsOnOpen(source.public_id);
}

// Поля одного типа видны, другого — скрыты разметкой-признаком: у
// Комментатора нет интервала, сборки итога и промпта оформления, у Сводки —
// режима, журнала и способа публикации.
function showFieldsOfKind(source) {
  const commenter = isCommenter(source);
  for (const el of sourceModal.querySelectorAll('[data-digest-only]')) el.hidden = commenter;
  for (const el of sourceModal.querySelectorAll('[data-commenter-only]')) el.hidden = !commenter;
  editCommenterFields.innerHTML = '';
  filterStates.delete(editCommenterFields);
  commenterSnapshot = null;
  commenterJournalList.innerHTML = '';
  if (commenter) {
    commenterJournalStatus.value = '';
    void prepareCommenterWindow(source.public_id);
  }
}

// Настройки Комментатора в том виде, в каком окно их показало (15.24):
// с ним сверяется закрытие окна. null — поля не загружены, сверять нечего.
let commenterSnapshot = null;

function commenterFormState() {
  return JSON.stringify(collectCommenterFields(editCommenterFields));
}

async function prepareCommenterWindow(publicId) {
  // Пока поля грузятся, окно говорит об этом: пустое место выглядело готовым
  // окном, и «Сохранить» в нём молча пропускало настройки (15.24).
  editCommenterFields.innerHTML = html`<div class="u-c-mute u-fs-caption u-p-sm-0">Загрузка настроек Комментатора…</div>`;
  try {
    const defaults = await loadCommenterDefaults();
    if (!editing || editing.public_id !== publicId) return;
    formKinds.set(editCommenterFields, editing.action_kind);
    editCommenterFields.innerHTML = commenterFieldsMarkup(editing.commenter, defaults, 'edit', editing.action_kind);
    initFilter(editCommenterFields, editing.commenter, defaults, editing.action_kind);
    syncCommenterForm(editCommenterFields);
    commenterSnapshot = commenterFormState();
    void fillModelList(editCommenterFields);
  } catch (e) {
    if (!editing || editing.public_id !== publicId) return;
    editCommenterFields.innerHTML = html`<div class="u-c-accent-red u-fs-caption u-p-sm-0">Настройки Комментатора не загрузились: ${e.message}. Закройте окно и откройте его снова — сохранить их сейчас нельзя.</div>`;
    showToast(e.message, true);
  }
  await loadJournal(publicId);
}

// Правка настроек есть, а сохранения не было. Ошибка сбора (пустое число) —
// тоже правка: такое поле человек трогал сам.
function commenterUnsaved() {
  if (!editing || !isCommenter(editing) || commenterSnapshot === null) return false;
  try {
    return commenterFormState() !== commenterSnapshot;
  } catch (e) {
    return true;
  }
}

// Записанные настройки — в список, из которого окно рисуется при открытии:
// следующий шаг сохранения мог отказать, и без этого окно, открытое снова,
// показало бы старые тумблеры, как будто ничего не записалось.
function rememberCommenter(publicId, commenter) {
  if (!commenter) return;
  const listed = currentSources.find(s => s.public_id === publicId);
  if (listed) listed.commenter = commenter;
  if (editing && editing.public_id === publicId) {
    editing.commenter = commenter;
    commenterSnapshot = commenterFormState();
  }
}

// Фильтр журнала: статус или «Правленые» (15.30) — это не статус, а
// признак правки, у сервера свой параметр.
function journalQuery() {
  const value = commenterJournalStatus.value;
  if (value === 'edited') return '?edited=true';
  return value ? `?status=${encodeURIComponent(value)}` : '';
}

// Журнал Комментатора: последние сто записей, новые сверху, фильтр по статусу.
async function loadJournal(publicId) {
  const status = commenterJournalStatus.value;
  const query = journalQuery();
  commenterJournalList.innerHTML = html`<div class="u-c-mute u-fs-caption u-p-sm-0">Загрузка журнала…</div>`;
  try {
    const res = await apiGet(`/api/sources/${publicId}/comments${query}`);
    if (!res.ok) throw new Error('Журнал не загрузился');
    const data = await res.json();
    if (!editing || editing.public_id !== publicId) return;
    const entries = data.entries || [];
    commenterJournalList.innerHTML = entries.length
      ? entries.map(commentLogRowMarkup).join('')
      : html`<div class="u-c-mute u-fs-caption u-p-sm-0">${status ? 'Записей с этим статусом нет.' : 'Записей пока нет: они появятся с первым новым постом включённого канала.'}</div>`;
  } catch (e) {
    commenterJournalList.innerHTML = html`<div class="u-c-accent-red u-fs-caption u-p-sm-0">${e.message}</div>`;
  }
}

commenterJournalStatus.addEventListener('change', () => {
  if (editing && isCommenter(editing)) void loadJournal(editing.public_id);
});

// Выгрузка журнала в CSV (15.30): файлом, с тем же фильтром, что в окне.
// Запрос — через apiGet (куки и прокси те же), файл — из Blob, как выгрузка
// аккаунта: CSP не пускает инлайновые обработчики.
async function downloadJournalCsv() {
  if (!editing || !isCommenter(editing)) return;
  const publicId = editing.public_id;
  commenterJournalCsv.disabled = true;
  try {
    const res = await apiGet(`/api/sources/${publicId}/comments.csv${journalQuery()}`);
    if (!res.ok) throw new Error('Журнал не выгрузился');
    const url = URL.createObjectURL(await res.blob());
    const link = document.createElement('a');
    link.href = url;
    link.download = `comments-${publicId}-${new Date().toISOString().slice(0, 10)}.csv`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  } catch (e) {
    showToast(e.message, true);
  } finally {
    commenterJournalCsv.disabled = false;
  }
}

commenterJournalCsv.addEventListener('click', () => void downloadJournalCsv());

function closeSourceModal() {
  closeModalAnimated(sourceModal);
  editing = null;
  commenterSnapshot = null;
}

// «✕» и «Отмена» не выбрасывают правку Комментатора молча (15.24): тумблер
// выглядит сохранённым сразу — переключатель на карточке так и работает, —
// и закрытое окно без вопроса теряло включённую проверку фактов.
function cancelSourceModal() {
  if (commenterUnsaved()
    && !confirm('Настройки Комментатора изменены, но не сохранены. Закрыть окно без сохранения?')) {
    return;
  }
  closeSourceModal();
}

document.getElementById('closeSourceModalBtn').addEventListener('click', cancelSourceModal);
document.getElementById('cancelSourceBtn').addEventListener('click', cancelSourceModal);

addChannelBtn.addEventListener('click', async () => {
  if (!editing) return;
  const target = newChannelTarget.value.trim();
  if (!target) {
    showToast('Укажите ссылку на канал', true);
    return;
  }
  addChannelBtn.disabled = true;
  try {
    const commenter = isCommenter(editing);
    const res = await apiFetch(`/api/sources/${editing.public_id}/channels`, {
      method: 'POST',
      // У канала Комментатора нет лимита и промпта извлечения; способ
      // публикации выбирается в строке и сохраняется вместе с окном.
      body: commenter
        ? { chat_target: target }
        : { chat_target: target, limit: 20, extract_prompt: '' },
    });
    const body = await res.json();
    if (!res.ok) throw new Error(body.detail || 'Не удалось добавить канал');
    editing.channels.push(body);
    newChannelTarget.value = '';
    renderChannelRows();
    let added = 'Канал добавлен — задайте лимит и промпт';
    if (commenter) added = 'Канал добавлен — он включится, когда пройдёт проверку';
    if (editing.action_kind === 'interlocutor') added = 'Группа добавлена — она включится, когда пройдёт проверку';
    showToast(added);
    if (commenter) {
      // Проверку сервер уже поставил вместе с каналом — ждём её вердикт.
      void waitForVerdicts(editing.public_id, ++checkSession);
    }
  } catch (e) {
    showToast(e.message, true);
  } finally {
    addChannelBtn.disabled = false;
  }
});

editChannelsList.addEventListener('click', async (event) => {
  const button = event.target.closest('[data-action]');
  if (!button || !editing) return;
  const row = button.closest('[data-channel-row]');
  if (!row) return;
  const action = button.dataset.action;

  if (action === 'edit-channel') {
    // Раскрывается СВОЯ строка: раскрыть все девять одним нажатием — это то,
    // от чего уходим.
    const editArea = row.querySelector('.channel-row-edit');
    if (editArea) editArea.hidden = !editArea.hidden;
    return;
  }

  // Удаление спрашивает. Это единственное разрушающее действие кабинета,
  // которое до 13.7 уходило сразу по нажатию: у «Удалить источник»
  // подтверждение было с самого начала, у канала — нет, а промах необратим.
  if (action === 'remove-channel' || action === 'cancel-remove-channel') {
    const asking = action === 'remove-channel';
    const actions = row.querySelector('.channel-row-actions');
    const confirm = row.querySelector('.channel-row-confirm');
    if (actions) actions.hidden = asking;
    if (confirm) confirm.hidden = !asking;
    return;
  }

  if (action !== 'confirm-remove-channel') return;
  const channelId = Number(button.dataset.channelId);
  try {
    const res = await apiFetch(
      `/api/sources/${editing.public_id}/channels/${channelId}`,
      { method: 'DELETE' }
    );
    if (!res.ok) throw new Error('Не удалось убрать канал');
    editing.channels = editing.channels.filter(c => c.channel_id !== channelId);
    renderChannelRows();
  } catch (e) {
    showToast(e.message, true);
  }
});

editChannelsList.addEventListener('input', (event) => {
  // Свёрнутая строка обязана показывать то, что БУДЕТ сохранено, а не то,
  // что приехало с сервера: иначе набрали промпт — значок красный до
  // перезагрузки, поправили лимит — подпись врёт.
  const row = event.target.closest('[data-channel-row]');
  if (!row) return;
  if (event.target.classList.contains('channel-limit')) {
    const label = row.querySelector('[data-limit-label]');
    if (label) label.textContent = event.target.value || '0';
  }
  if (event.target.classList.contains('channel-prompt')) {
    const flag = row.querySelector('.prompt-flag');
    if (!flag) return;
    const badge = promptBadge(event.target.value);
    flag.className = `prompt-flag ${badge.cls}`;
    flag.title = badge.title;
  }
});

saveSourceBtn.addEventListener('click', async () => {
  if (!editing) return;
  if (!editing.channels.length) {
    // Источник без каналов не опрашивается вовсе — сохранять его молча
    // значит показать «сохранено» и не получить ни одного поста
    showToast('Добавьте хотя бы один канал: без них источник не опрашивается', true);
    return;
  }
  saveSourceBtn.disabled = true;
  try {
    if (isCommenter(editing)) {
      await saveCommenter();
      showToast('Источник сохранён');
      closeSourceModal();
      await loadSources();
      return;
    }
    const patched = await apiFetch(`/api/sources/${editing.public_id}`, {
      method: 'PATCH',
      body: {
        title: editSourceTitle.value.trim(),
        interval_minutes: parseInt(editSourceInterval.value, 10),
        stop_words: editSourceStopWords.value,
        answer_prompt: editSourceAnswerPrompt.value,
        assembly_mode: document.getElementById('editSourceAssemblyMode').value,
        html_markup: document.getElementById('editSourceHtmlMarkup').checked,
      },
    });
    if (!patched.ok) {
      const err = await patched.json();
      throw new Error(err.detail || 'Не удалось сохранить источник');
    }
    // Перечисление идёт по data-channel-row, а не по data-channel-id: тот же
    // data-channel-id носит кнопка удаления ВНУТРИ строки, и выборка по нему
    // отдавала строку + кнопку. На кнопке .channel-limit не находится, чтение
    // .value у null роняло сохранение — и каналы после первого не сохранялись
    // вовсе. Стык держит test_121.
    for (const row of editChannelsList.querySelectorAll('[data-channel-row]')) {
      const channelId = Number(row.dataset.channelRow);
      const limit = parseInt(row.querySelector('.channel-limit').value, 10) || 20;
      const prompt = row.querySelector('.channel-prompt').value;
      // `|| 0` нельзя: ноль — законное значение («без потолка»), и он бы
      // затирался сам собой. NaN от пустого поля превращается в ноль явно.
      const rawCap = parseInt(row.querySelector('.channel-token-limit').value, 10);
      const tokenLimit = Number.isFinite(rawCap) && rawCap >= 0 ? rawCap : 0;
      const res = await apiFetch(
        `/api/sources/${editing.public_id}/channels/${channelId}`,
        { method: 'PATCH', body: { limit, extract_prompt: prompt, token_limit: tokenLimit } }
      );
      if (!res.ok) {
        const err = await res.json();
        throw new Error(err.detail || 'Не удалось сохранить канал');
      }
    }
    showToast('Источник сохранён');
    closeSourceModal();
    await loadSources();
  } catch (e) {
    showToast(e.message, true);
  } finally {
    saveSourceBtn.disabled = false;
  }
});

// Сохранение Комментатора. Настройки — первыми: у них больше всего проверок,
// и отказ не должен прийти, когда название и каналы уже записаны.
async function saveCommenter() {
  const id = editing.public_id;
  const fail = async (res, fallback) => {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || fallback);
  };
  // Без условия «если поля есть» (15.24): поля не загрузились — это отказ с
  // объяснением ДО первого запроса, а не «Источник сохранён» без настроек.
  const settings = await apiFetch(`/api/sources/${id}/commenter`, {
    method: 'PATCH',
    body: collectCommenterFields(editCommenterFields),
  });
  if (!settings.ok) await fail(settings, 'Не удалось сохранить настройки Комментатора');
  const card = await settings.json().catch(() => null);
  rememberCommenter(id, card && card.commenter);
  const patched = await apiFetch(`/api/sources/${id}`, {
    method: 'PATCH',
    // стоп-слова Комментатора — в фильтре (15.33), поле окна — у Сводки
    body: { title: editSourceTitle.value.trim() },
  });
  if (!patched.ok) await fail(patched, 'Не удалось сохранить источник');
  for (const row of editChannelsList.querySelectorAll('[data-channel-row]')) {
    // у группы Собеседника способа публикации нет (15.38) — сохранять нечего
    if (!row.querySelector('[data-publish-way]')) continue;
    const res = await apiFetch(`/api/sources/${id}/channels/${Number(row.dataset.channelRow)}`, {
      method: 'PATCH',
      body: {
        publish_way: row.querySelector('[data-publish-way]').value,
        placeholder_text: row.querySelector('[data-placeholder-text]').value,
      },
    });
    if (!res.ok) await fail(res, 'Не удалось сохранить канал');
  }
}

// --------------------------------------------------------------------------
// Действия карточки
// --------------------------------------------------------------------------

document.addEventListener('change', (event) => {
  const toggle = event.target.closest('[data-action="toggle"][data-source-id]');
  if (!toggle) return;
  toggleSource(toggle.dataset.sourceId, toggle.checked);
});

document.addEventListener('click', (event) => {
  const el = event.target.closest('[data-action][data-source-id]');
  if (!el) return;
  const id = el.dataset.sourceId;
  if (!id || id === 'undefined') {
    showToast('Не удалось определить источник — обновите страницу', true);
    return;
  }
  if (el.dataset.action === 'run') runSource(id, el);
  else if (el.dataset.action === 'reparse') reparseSource(id, el);
  else if (el.dataset.action === 'check') checkSource(id, el);
  else if (el.dataset.action === 'edit') openSourceModal(id);
  else if (el.dataset.action === 'delete') deleteSource(id);
});

async function toggleSource(id, isActive) {
  try {
    const res = await apiFetch(`/api/sources/${id}`, {
      method: 'PATCH',
      body: { is_active: isActive },
    });
    if (res.ok) showToast(isActive ? 'Источник включён' : 'Источник приостановлен');
  } catch (e) {
    showToast('Не удалось изменить состояние', true);
  }
}

async function runSource(id, button) {
  // Кнопка гаснет до ответа сервера: сервер идемпотентен (11.6), но и
  // выглядеть работающей, пока прогон идёт, она не должна.
  if (button) {
    button.disabled = true;
    button.textContent = '⏳ Идёт прогон';
  }
  try {
    const res = await apiFetch(`/api/sources/${id}/run`, { method: 'POST' });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || 'Не удалось запустить прогон');
    // Ответ 202 «queued», а не «готово»: работу делает воркер, и сообщать
    // об успехе здесь значило бы врать о том, чего ещё не случилось (8.х).
    if (data.status === 'queued') {
      showToast('Прогон поставлен в очередь');
    }
    await waitForRun(id, button, data.job_id);
  } catch (e) {
    showToast(e.message, true);
    if (button) {
      button.disabled = false;
      button.textContent = '⚡ Запустить';
    }
  }
}

// Исход прогона словами (13.26). «Поставлен в очередь» ничего не говорит о
// том, чем прогон кончился, а молчание бота при «новых постов нет» выглядело
// поломкой запуска: пять нажатий подряд — и ни одного сообщения.
const RUN_OUTCOMES = {
  no_new: ['Новых постов нет: каждый пост разбирается один раз, а с прошлого прогона новых не появилось', false],
  filtered_out: ['Все новые посты отсеяны стоп-словами — до разбора не дошло ничего', false],
  dispatched: ['Прогон завершён — результат в ленте', false],
  no_channels: ['У источника нет включённых каналов', true],
  failed: ['Ни один канал не прочитан — причина в журнале', true],
  error: ['Прогон не удался — причина в журнале', true],
};

function tellRunOutcome(lastRun, jobId) {
  // Исход чужого или прошлого прогона за свой не выдаётся
  if (!lastRun || (jobId && lastRun.job_id !== jobId)) return;
  const known = RUN_OUTCOMES[lastRun.outcome];
  if (known) showToast(known[0], known[1]);
}

// «Разобрать заново» (13.30): сбросить отметки «прочитано» источника и тут
// же запустить прогон. Серверная часть (`reset-dedup`) была давно, кнопки —
// нет: применить исправленный промпт к прочитанному из кабинета было нельзя.
async function reparseSource(id, button) {
  const sure = confirm(
    'Разобрать заново? Отметки «прочитано» источника сбросятся, и посты из окна '
    + 'каналов (лимит и глубина в часах) разберутся снова: сообщения придут '
    + 'повторно в бот и n8n, токены уйдут повторно. Более старые посты не вернутся.'
  );
  if (!sure) return;
  try {
    const reset = await apiFetch(`/api/sources/${id}/reset-dedup`, { method: 'POST' });
    if (!reset.ok) throw new Error('Не удалось сбросить отметки «прочитано»');
    await runSource(id, button);
  } catch (e) {
    showToast(e.message, true);
  }
}

async function waitForRun(id, button, jobId, attempt = 0) {
  // Состояние спрашивается у сервера, а не угадывается: прогон мог
  // запустить другой сеанс, и оптимистичная отрисовка врала бы.
  if (attempt > 60) {
    if (button) {
      button.disabled = false;
      button.textContent = '⚡ Запустить';
    }
    return;
  }
  await new Promise(resolve => setTimeout(resolve, 3000));
  try {
    const res = await apiGet(`/api/sources/${id}/status`);
    if (!res.ok) return;
    const status = await res.json();
    if (!status.running) {
      if (button) {
        button.disabled = false;
        button.textContent = '⚡ Запустить';
      }
      tellRunOutcome(status.last_run, jobId);
      await loadSources();
      return;
    }
  } catch (e) {
    /* сеть моргнула — попробуем на следующем круге */
  }
  await waitForRun(id, button, jobId, attempt + 1);
}

async function checkSource(id, button) {
  // Кнопка гаснет до ответа сервера: сервер идемпотентен, но каждая проверка
  // — это обход ВСЕХ каналов источника в Telegram, и выглядеть свободной,
  // пока обход идёт, кнопка не должна.
  if (button) {
    button.disabled = true;
    button.textContent = '⏳ Проверяю';
  }
  try {
    const res = await apiFetch(`/api/sources/${id}/check`, { method: 'POST' });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || 'Не удалось запросить проверку');
    // 202 «queued», а не «готово»: работу делает воркер, и сообщать об
    // успехе здесь значило бы врать о том, чего ещё не случилось.
    showToast('Проверка поставлена в очередь — вердикт появится на каналах');
    await waitForCheck(id, button);
  } catch (e) {
    showToast(e.message, true);
    releaseCheckButton(button);
  }
}

function releaseCheckButton(button) {
  if (!button) return;
  button.disabled = false;
  button.textContent = '🩺 Проверить';
}

async function waitForCheck(id, button, attempt = 0) {
  // Состояние спрашивается у сервера, а не угадывается по часам браузера:
  // `checked_at` ставит сервер, и сравнивать его с местным временем значит
  // зависеть от того, что часы сходятся.
  if (attempt > 40) {
    releaseCheckButton(button);
    await loadSources();
    return;
  }
  await new Promise(resolve => setTimeout(resolve, 3000));
  try {
    const res = await apiGet(`/api/sources/${id}/status`);
    if (!res.ok) return;
    const status = await res.json();
    if (!status.checking) {
      releaseCheckButton(button);
      await loadSources();
      return;
    }
  } catch (e) {
    /* сеть моргнула — попробуем на следующем круге */
  }
  await waitForCheck(id, button, attempt + 1);
}

const checkAllSourcesBtn = document.getElementById('checkAllSourcesBtn');
if (checkAllSourcesBtn) {
  checkAllSourcesBtn.addEventListener('click', () => checkAllSources(checkAllSourcesBtn));
}

async function checkAllSources(button) {
  // Вопрос владельца был про ВСЕ источники сразу: с девятью источниками
  // «по кнопке на каждый» — это девять кликов и девять мест, где можно
  // сбиться со счёта.
  if (currentSources.length === 0) {
    showToast('Источников пока нет');
    return;
  }
  if (button) {
    button.disabled = true;
    button.textContent = '⏳ Проверяю';
  }
  let queued = 0;
  for (const source of currentSources) {
    try {
      const res = await apiFetch(`/api/sources/${source.public_id}/check`, { method: 'POST' });
      if (res.ok) queued += 1;
    } catch (e) {
      /* один источник не отменяет остальные */
    }
  }
  showToast(queued
    ? `Проверка поставлена в очередь: источников ${queued}`
    : 'Не удалось поставить проверку в очередь');
  // Вердикты подъезжают по мере обхода, поэтому список перечитывается
  // несколько раз: одно обновление показало бы только первый источник.
  for (let round = 0; round < 20; round += 1) {
    await new Promise(resolve => setTimeout(resolve, 3000));
    await loadSources();
  }
  if (button) {
    button.disabled = false;
    button.textContent = '🩺 Проверить все';
  }
}

async function deleteSource(id) {
  const source = currentSources.find(s => s.public_id === id);
  const name = source ? source.title : 'источник';
  if (!confirm(`Удалить источник «${name}»? Лента и история дедупликации сохранятся.`)) return;
  try {
    const res = await apiFetch(`/api/sources/${id}`, { method: 'DELETE' });
    if (!res.ok) throw new Error('Не удалось удалить источник');
    showToast('Источник удалён');
    await loadSources();
  } catch (e) {
    showToast(e.message, true);
  }
}

// --------------------------------------------------------------------------
// n8n webhook (карточка на вкладке «Интеграция»)
// --------------------------------------------------------------------------

export async function loadWebhookConfig() {
  try {
    const res = await apiGet('/api/webhook');
    if (!res.ok) return;
    const data = await res.json();
    autoWebhookInput.checked = Boolean(data.auto_webhook_enabled);
    fillSecretField(webhookUrlInput, webhookUrlStatus, {
      present: data.has_webhook, masked: data.webhook_url_masked,
      value: data.webhook_url || '', noun: 'Адрес'
    });
  } catch (e) {
    console.error('Error loading webhook config:', e);
  }
}

async function saveWebhook(quiet) {
  const auto = autoWebhookInput.checked;
  try {
    const res = await apiFetch('/api/webhook', {
      method: 'POST',
      body: withSecret({ auto_webhook_enabled: auto }, 'webhook_url', webhookUrlInput)
    });
    if (res.ok) {
      showToast(quiet
        ? `Отправка в n8n Webhook: ${auto ? 'Включена' : 'Отключена'}`
        : 'Настройки Webhook сохранены');
      loadWebhookConfig();
    } else {
      const err = await res.json();
      showToast(err.detail || 'Ошибка сохранения', true);
    }
  } catch (e) {
    showToast('Ошибка сохранения', true);
  }
}

autoWebhookInput.addEventListener('change', () => saveWebhook(true));
saveWebhookBtn.addEventListener('click', () => saveWebhook(false));

if (clearWebhookBtn) {
  clearWebhookBtn.addEventListener('click', async () => {
    if (!confirm('Удалить сохранённый адрес вебхука? Отправка в n8n перестанет работать.')) return;
    try {
      const res = await clearSecret('/api/webhook', 'webhook_url');
      if (res.ok) {
        showToast('Адрес вебхука удалён');
        loadWebhookConfig();
      } else {
        showToast('Не удалось удалить адрес', true);
      }
    } catch (e) {
      showToast('Ошибка: ' + e.message, true);
    }
  });
}

testWebhookBtn.addEventListener('click', async () => {
  showToast('Отправка тестового запроса в n8n...');
  try {
    const res = await apiFetch('/api/webhook/test', { method: 'POST' });
    if (res.ok) {
      showToast('✅ Тестовый вебхук успешно принят n8n!');
    } else {
      const err = await res.json();
      showToast('Ошибка n8n: ' + (err.detail || 'Проверьте статус воркфлоу'), true);
    }
  } catch (e) {
    showToast('Не удалось связаться с n8n', true);
  }
});

// --------------------------------------------------------------------------
// Выбор канала из диалогов аккаунта
// --------------------------------------------------------------------------

let dialogsTargetInput;
for (const button of document.querySelectorAll('[data-dialog-input]')) {
  button.addEventListener('click', async () => {
    dialogsTargetInput = document.getElementById(button.dataset.dialogInput);
    const input = dialogsTargetInput;
    openModalAnimated(dialogsModal);
    dialogsModalBody.innerHTML = html`<div class="u-ta-center u-p-2xl u-c-mute">Загрузка диалогов...</div>`;
    try {
      const res = await apiGet('/api/telegram/dialogs?limit=30');
      const data = await res.json();
      if (dialogsTargetInput !== input) return;
      dialogsModalBody.innerHTML = (data.dialogs || []).map(d => html`
        <div class="autocomplete-item" data-dialog-target="${d.username ? '@' + d.username : String(d.id)}">
          <div><div class="autocomplete-item-name">${d.name}</div>
          <div class="autocomplete-item-id">${d.username ? '@' + d.username : d.id}</div></div>
        </div>
      `).join('');
    } catch (e) {
      if (dialogsTargetInput !== input) return;
      dialogsModalBody.innerHTML = html`<div class="u-c-accent-red u-p-xl">Ошибка загрузки диалогов</div>`;
    }
  });
}

dialogsModalBody.addEventListener('click', (event) => {
  const item = event.target.closest('[data-dialog-target]');
  if (!item || !dialogsTargetInput) return;
  dialogsTargetInput.value = item.dataset.dialogTarget;
  closeModalAnimated(dialogsModal);
});

const closeDialogs = document.getElementById('closeDialogsModal');
if (closeDialogs) closeDialogs.addEventListener('click', () => closeModalAnimated(dialogsModal));
