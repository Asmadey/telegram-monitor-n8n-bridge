// integration.js — вкладка «Интеграции»: активный ИИ-провайдер (15.2),
// OpenRouter (каталог моделей, тест LLM), Ollama Cloud, Tavily (15.17), Telegram-бот, JSON-пример вебхука, автоочистка БД
// (задача 5.1, разрез index.html).
//
// selectModelItem и quickFilterModel вызываются из inline-JS разметки —
// обязаны быть на window (ES-модули file-scoped).

import { apiFetch, apiGet } from './api.js';
import { withSecret, clearSecret, fillSecretField, toggleSecretVisibility } from './secrets.js';
import { html, raw, escapeHtml, showToast, openModalAnimated, closeModalAnimated } from './render.js';
import { loadLogs } from './logs.js';

// OpenRouter
const openrouterBaseUrl = document.getElementById('openrouterBaseUrl');
const openrouterModel = document.getElementById('openrouterModel');
const openrouterModelsDropdown = document.getElementById('openrouterModelsDropdown');
const modelDropdownTrigger = document.getElementById('modelDropdownTrigger');
const refreshModelsBtn = document.getElementById('refreshModelsBtn');
const openrouterApiKey = document.getElementById('openrouterApiKey');
const toggleApiKeyVisibility = document.getElementById('toggleApiKeyVisibility');
const clearApiKeyBtn = document.getElementById('clearApiKeyBtn');
const openrouterKeyStatus = document.getElementById('openrouterKeyStatus');
const openrouterEnabled = document.getElementById('openrouterEnabled');
const saveOpenRouterBtn = document.getElementById('saveOpenRouterBtn');
const testOpenRouterBtn = document.getElementById('testOpenRouterBtn');
const openrouterTestResultBox = document.getElementById('openrouterTestResultBox');
const openrouterTestResultText = document.getElementById('openrouterTestResultText');

// Активный провайдер и Ollama Cloud (15.2); вкладки одной карточки (15.2а)
const llmProviderStatus = document.getElementById('llmProviderStatus');
// Всё, что у провайдера своё на карточке: вкладка, её панель, метка
// «● активен», строка «Сделать активным» и подсказка «Сначала сохраните ключ».
// keyFlag — поле ответа /api/llm-provider о наличии сохранённого ключа.
const PROVIDER_UI = {
  openrouter: {
    tab: document.getElementById('providerTabOpenrouter'),
    panel: document.getElementById('providerPanelOpenrouter'),
    mark: document.getElementById('openrouterActiveMark'),
    row: document.getElementById('activateOpenrouterRow'),
    button: document.getElementById('activateOpenrouterBtn'),
    hint: document.getElementById('activateOpenrouterHint'),
    keyFlag: 'has_openrouter_key',
  },
  ollama: {
    tab: document.getElementById('providerTabOllama'),
    panel: document.getElementById('providerPanelOllama'),
    mark: document.getElementById('ollamaActiveMark'),
    row: document.getElementById('activateOllamaRow'),
    button: document.getElementById('activateOllamaBtn'),
    hint: document.getElementById('activateOllamaHint'),
    keyFlag: 'has_ollama_key',
  },
};
const PROVIDER_ORDER = ['openrouter', 'ollama'];
const ollamaModel = document.getElementById('ollamaModel');
const ollamaModelsDropdown = document.getElementById('ollamaModelsDropdown');
const ollamaModelsStatus = document.getElementById('ollamaModelsStatus');
const refreshOllamaModelsBtn = document.getElementById('refreshOllamaModelsBtn');
const ollamaApiKey = document.getElementById('ollamaApiKey');
const toggleOllamaKeyVisibility = document.getElementById('toggleOllamaKeyVisibility');
const clearOllamaKeyBtn = document.getElementById('clearOllamaKeyBtn');
const ollamaKeyStatus = document.getElementById('ollamaKeyStatus');
const saveOllamaBtn = document.getElementById('saveOllamaBtn');
const testOllamaBtn = document.getElementById('testOllamaBtn');
const ollamaTestResultBox = document.getElementById('ollamaTestResultBox');
const ollamaTestResultText = document.getElementById('ollamaTestResultText');
const DEFAULT_OLLAMA_MODEL = 'gpt-oss:120b';
const PROVIDER_NAMES = { openrouter: 'OpenRouter', ollama: 'Ollama Cloud' };

// Tavily — поиск для проверки фактов Комментатора (15.17)
const tavilyApiKey = document.getElementById('tavilyApiKey');
const toggleTavilyKeyVisibility = document.getElementById('toggleTavilyKeyVisibility');
const clearTavilyKeyBtn = document.getElementById('clearTavilyKeyBtn');
const tavilyKeyStatus = document.getElementById('tavilyKeyStatus');
const saveTavilyBtn = document.getElementById('saveTavilyBtn');
const testTavilyBtn = document.getElementById('testTavilyBtn');

// Telegram Bot Forward
const tgBotToken = document.getElementById('tgBotToken');
const toggleTgBotTokenVisibility = document.getElementById('toggleTgBotTokenVisibility');
const clearTgBotTokenBtn = document.getElementById('clearTgBotTokenBtn');
const tgBotTokenStatus = document.getElementById('tgBotTokenStatus');
const tgWebhookStatus = document.getElementById('tgWebhookStatus');
const tgSenderId = document.getElementById('tgSenderId');
const tgForwardEnabled = document.getElementById('tgForwardEnabled');
const saveTgForwardBtn = document.getElementById('saveTgForwardBtn');
const testTgForwardBtn = document.getElementById('testTgForwardBtn');

// JSON Example Modal
const jsonExampleModal = document.getElementById('jsonExampleModal');
const openJsonExampleModalBtn = document.getElementById('openJsonExampleModalBtn');
const closeJsonExampleModalBtn = document.getElementById('closeJsonExampleModalBtn');
const closeJsonExampleBtn2 = document.getElementById('closeJsonExampleBtn2');
const copyJsonExampleBtn = document.getElementById('copyJsonExampleBtn');
const jsonExampleCode = document.getElementById('jsonExampleCode');

// Auto-Cleanup
const cleanupModal = document.getElementById('cleanupModal');
const openCleanupModalBtn = document.getElementById('openCleanupModalBtn');
const closeCleanupModalBtn = document.getElementById('closeCleanupModalBtn');
const closeCleanupModalBtn2 = document.getElementById('closeCleanupModalBtn2');
const cleanupEnabledInput = document.getElementById('cleanupEnabledInput');
const cleanupDaysSelect = document.getElementById('cleanupDaysSelect');
const cleanupStatusLabel = document.getElementById('cleanupStatusLabel');
const cleanupLastRunDate = document.getElementById('cleanupLastRunDate');
const saveCleanupConfigBtn = document.getElementById('saveCleanupConfigBtn');
const runCleanupNowBtn = document.getElementById('runCleanupNowBtn');

let allOpenRouterModels = [
  { id: "deepseek/deepseek-v4-flash", name: "DeepSeek: DeepSeek V4 Flash" },
  { id: "deepseek/deepseek-chat", name: "DeepSeek: DeepSeek V3 (Chat)" },
  { id: "deepseek/deepseek-r1", name: "DeepSeek: DeepSeek R1 (Reasoning)" },
  { id: "deepseek/deepseek-r1-distill-llama-70b", name: "DeepSeek: R1 Distill Llama 70B" },
  { id: "deepseek/deepseek-r1-distill-qwen-32b", name: "DeepSeek: R1 Distill Qwen 32B" },
  { id: "deepseek/deepseek-coder", name: "DeepSeek: DeepSeek Coder" },
  { id: "google/gemini-2.0-flash-001", name: "Google: Gemini 2.0 Flash" },
  { id: "google/gemini-2.5-pro", name: "Google: Gemini 2.5 Pro" },
  { id: "google/gemini-flash-1.5", name: "Google: Gemini 1.5 Flash" },
  { id: "anthropic/claude-3.5-sonnet", name: "Anthropic: Claude 3.5 Sonnet" },
  { id: "anthropic/claude-3.5-haiku", name: "Anthropic: Claude 3.5 Haiku" },
  { id: "openai/gpt-4o", name: "OpenAI: GPT-4o" },
  { id: "openai/gpt-4o-mini", name: "OpenAI: GPT-4o Mini" },
  { id: "openai/o3-mini", name: "OpenAI: o3-mini" },
  { id: "meta-llama/llama-3.3-70b-instruct", name: "Meta: Llama 3.3 70B Instruct" },
  { id: "meta-llama/llama-3.1-405b-instruct", name: "Meta: Llama 3.1 405B Instruct" },
  { id: "qwen/qwen-2.5-72b-instruct", name: "Qwen: Qwen 2.5 72B Instruct" },
  { id: "mistralai/mistral-large-2411", name: "Mistral: Mistral Large 2411" },
  { id: "x-ai/grok-2-1212", name: "xAI: Grok 2" }
];
let highlightedModelIndex = -1;

toggleApiKeyVisibility.addEventListener('click', () => {
  toggleSecretVisibility(openrouterApiKey, toggleApiKeyVisibility, '/api/openrouter/reveal');
});

function selectModelItem(modelId) {
  openrouterModel.value = modelId;
  hideModelsDropdown();
  showToast(`Выбрана модель: ${modelId}`);
}

// Делегирование вместо onclick: строка списка моделей при script-src 'self'
// иначе не выбирается — обработчик в разметке не исполняется.
document.addEventListener('click', (event) => {
  const item = event.target.closest('.autocomplete-item[data-model-id]');
  if (item) selectModelItem(item.dataset.modelId);
});

window.selectModelItem = selectModelItem;

function hideModelsDropdown() {
  openrouterModelsDropdown.style.display = 'none';
  highlightedModelIndex = -1;
}

function showModelsDropdown() {
  openrouterModelsDropdown.style.display = 'block';
}

function highlightText(text, query) {
  if (!query) return escapeHtml(text);
  const escapedQuery = query.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const regex = new RegExp(`(${escapedQuery})`, 'gi');
  return escapeHtml(text).replace(regex, '<span class="u-bg-highlight-bg u-c-highlight-ink u-fw-700 u-rad-2 u-p-0-xxs">$1</span>');
}

function renderModelsDropdown(query = '') {
  const q = query.trim().toLowerCase();
  let filtered = allOpenRouterModels;

  if (q) {
    filtered = allOpenRouterModels.filter(m =>
      m.id.toLowerCase().includes(q) || (m.name && m.name.toLowerCase().includes(q))
    );
  }

  if (filtered.length === 0) {
    openrouterModelsDropdown.innerHTML = html`
      <div class="u-p-md u-ta-center u-c-mute u-fs-caption">
        Модели по запросу <b>"${query}"</b> не найдены в каталоге.<br>
        <span class="u-fs-eyebrow-sm u-c-body-mid">Вы можете использовать введенный ID модели.</span>
      </div>
    `;
    showModelsDropdown();
    return;
  }

  const groups = {
    'DeepSeek': [],
    'Google (Gemini)': [],
    'Anthropic (Claude)': [],
    'OpenAI (ChatGPT)': [],
    'Meta (Llama)': [],
    'Qwen': [],
    'Mistral': [],
    'xAI (Grok)': [],
    'Другие модели': []
  };

  filtered.forEach(m => {
    const id = m.id.toLowerCase();
    if (id.startsWith('deepseek/')) groups['DeepSeek'].push(m);
    else if (id.startsWith('google/')) groups['Google (Gemini)'].push(m);
    else if (id.startsWith('anthropic/')) groups['Anthropic (Claude)'].push(m);
    else if (id.startsWith('openai/')) groups['OpenAI (ChatGPT)'].push(m);
    else if (id.startsWith('meta-llama/')) groups['Meta (Llama)'].push(m);
    else if (id.startsWith('qwen/')) groups['Qwen'].push(m);
    else if (id.startsWith('mistralai/')) groups['Mistral'].push(m);
    else if (id.startsWith('x-ai/')) groups['xAI (Grok)'].push(m);
    else groups['Другие модели'].push(m);
  });

  let dropdownHtml = html`<div class="u-p-xs-md u-fs-eyebrow-sm u-c-accent-purple u-bg-surface-accent-soft u-bdb-1-solid-hairline u-fw-600">Найдено моделей: ${filtered.length} ${q ? raw(`по запросу "${escapeHtml(q)}"`) : ''}</div>`;
  for (const [groupName, groupModels] of Object.entries(groups)) {
    if (groupModels.length > 0) {
      dropdownHtml += html`<div class="autocomplete-group-header">🌟 ${groupName} (${groupModels.length})</div>`;
      dropdownHtml += groupModels.map(m => {
        const isCurrent = (m.id === openrouterModel.value.trim());
        // HTML строится в переменных: экранирование выполняется внутри
        // highlightText (через escapeHtml), в разметку уходит готовый безопасный HTML.
        const nameHtml = highlightText(m.name || m.id, q);
        const idHtml = highlightText(m.id, q);
        return html`
          <div class="autocomplete-item ${isCurrent ? 'selected' : ''}" data-model-id="${m.id}">
            <div>
              <div class="autocomplete-item-name">${raw(nameHtml)}</div>
              <div class="autocomplete-item-id">${raw(idHtml)}</div>
            </div>
            ${isCurrent ? raw(`<span class="u-fs-eyebrow-sm u-c-accent-purple u-fw-700">✓</span>`) : ''}
          </div>
        `;
      }).join('');
    }
  }

  openrouterModelsDropdown.innerHTML = dropdownHtml;
  showModelsDropdown();
}

// Input events for real-time live filtering
openrouterModel.addEventListener('input', () => {
  renderModelsDropdown(openrouterModel.value);
});

openrouterModel.addEventListener('focus', () => {
  renderModelsDropdown(openrouterModel.value);
});

modelDropdownTrigger.addEventListener('click', (e) => {
  e.stopPropagation();
  if (openrouterModelsDropdown.style.display === 'block') {
    hideModelsDropdown();
  } else {
    openrouterModel.focus();
    renderModelsDropdown('');
  }
});

window.quickFilterModel = function(tag) {
  openrouterModel.value = tag;
  openrouterModel.focus();
  renderModelsDropdown(tag);
};

// Close dropdown when clicking outside
document.addEventListener('click', (e) => {
  if (!openrouterModel.contains(e.target) &&
      !openrouterModelsDropdown.contains(e.target) &&
      !modelDropdownTrigger.contains(e.target)) {
    hideModelsDropdown();
  }
});

// Keyboard navigation (ArrowDown, ArrowUp, Enter, Escape)
openrouterModel.addEventListener('keydown', (e) => {
  const items = openrouterModelsDropdown.querySelectorAll('.autocomplete-item');
  if (!items || items.length === 0 || openrouterModelsDropdown.style.display !== 'block') return;

  if (e.key === 'ArrowDown') {
    e.preventDefault();
    highlightedModelIndex = (highlightedModelIndex + 1) % items.length;
    updateItemHighlight(items);
  } else if (e.key === 'ArrowUp') {
    e.preventDefault();
    highlightedModelIndex = (highlightedModelIndex - 1 + items.length) % items.length;
    updateItemHighlight(items);
  } else if (e.key === 'Enter') {
    if (highlightedModelIndex >= 0 && highlightedModelIndex < items.length) {
      e.preventDefault();
      const targetId = items[highlightedModelIndex].getAttribute('data-model-id');
      if (targetId) selectModelItem(targetId);
    } else {
      hideModelsDropdown();
    }
  } else if (e.key === 'Escape') {
    hideModelsDropdown();
  }
});

function updateItemHighlight(items) {
  items.forEach((it, idx) => {
    if (idx === highlightedModelIndex) {
      it.classList.add('selected');
      it.scrollIntoView({ block: 'nearest' });
    } else {
      it.classList.remove('selected');
    }
  });
}

async function loadOpenRouterModels() {
  const svgIcon = refreshModelsBtn?.querySelector('svg');
  try {
    if (refreshModelsBtn) refreshModelsBtn.disabled = true;
    if (window.gsap && svgIcon) {
      gsap.to(svgIcon, { rotation: "+=360", duration: 0.6, repeat: -1, ease: "linear" });
    }

    // Была мёртвая ссылка на никогда не определённый populateDatalist():
    // ReferenceError ловился ближайшим catch и молча глотался — вызов убран,
    // поведение не изменилось (функции не существовало).
    const res = await apiGet('/api/openrouter/models');
    const data = await res.json();
    if (data.models && data.models.length > 0) {
      allOpenRouterModels = data.models;
    }

    if (refreshModelsBtn) refreshModelsBtn.disabled = false;
    if (window.gsap && svgIcon) {
      gsap.killTweensOf(svgIcon);
      gsap.to(svgIcon, { rotation: 0, duration: 0.2, ease: "power2.out" });
    }
  } catch (e) {
    console.error('Error fetching OpenRouter models:', e);
    if (refreshModelsBtn) refreshModelsBtn.disabled = false;
    if (window.gsap && svgIcon) {
      gsap.killTweensOf(svgIcon);
      gsap.set(svgIcon, { rotation: 0 });
    }
  }
}

refreshModelsBtn.addEventListener('click', async () => {
  showToast('Загрузка актуального каталога моделей с OpenRouter...');
  await loadOpenRouterModels();
  renderModelsDropdown(openrouterModel.value);
  showToast('✅ Каталог моделей обновлен!');
});

export async function loadOpenRouterConfig() {
  try {
    const res = await apiGet('/api/openrouter');
    const data = await res.json();
    openrouterBaseUrl.value = data.base_url || 'https://openrouter.ai/api/v1';
    const currentModel = data.model || 'deepseek/deepseek-v4-flash';
    openrouterModel.value = currentModel;
    openrouterEnabled.checked = Boolean(data.is_enabled);
    // Сырой ключ с сервера не приходит никогда (К3): поле пустое, а что
    // именно лежит в базе, говорит строка состояния — обе ветки внутри.
    fillSecretField(openrouterApiKey, openrouterKeyStatus, {
      present: data.has_key, masked: data.api_key_masked, noun: 'Ключ'
    });
    await loadOpenRouterModels();
  } catch (e) {
    console.error('Error loading OpenRouter config:', e);
  }
}

openrouterEnabled.addEventListener('change', async () => {
  try {
    const res = await apiFetch('/api/openrouter', {
      method: 'POST',
      body: withSecret({
        base_url: openrouterBaseUrl.value.trim() || 'https://openrouter.ai/api/v1',
        model: openrouterModel.value.trim() || 'deepseek/deepseek-v4-flash',
        is_enabled: openrouterEnabled.checked
      }, 'api_key', openrouterApiKey)
    });
    if (res.ok) {
      showToast(`AI Обработка: ${openrouterEnabled.checked ? 'Включена' : 'Отключена'}`);
    }
  } catch (e) {
    showToast('Ошибка сохранения', true);
  }
});

saveOpenRouterBtn.addEventListener('click', async () => {
  saveOpenRouterBtn.disabled = true;
  saveOpenRouterBtn.textContent = 'Сохранение...';
  try {
    const res = await apiFetch('/api/openrouter', {
      method: 'POST',
      body: withSecret({
        base_url: openrouterBaseUrl.value.trim() || 'https://openrouter.ai/api/v1',
        model: openrouterModel.value.trim() || 'deepseek/deepseek-v4-flash',
        is_enabled: openrouterEnabled.checked
      }, 'api_key', openrouterApiKey)
    });
    saveOpenRouterBtn.disabled = false;
    saveOpenRouterBtn.textContent = 'Сохранить настройки OpenRouter';

    if (res.ok) {
      showToast('Настройки OpenRouter сохранены');
      loadOpenRouterConfig();
      // ключ мог появиться — кнопка «Сделать активным» оживает
      loadLlmProvider();
    } else {
      const err = await res.json();
      showToast(err.detail || 'Ошибка сохранения', true);
    }
  } catch (e) {
    saveOpenRouterBtn.disabled = false;
    saveOpenRouterBtn.textContent = 'Сохранить настройки OpenRouter';
    showToast('Ошибка: ' + e.message, true);
  }
});

// Очистка — отдельное действие, а не побочный эффект сохранения с пустым
// полем. Пустая строка уходит на сервер только отсюда.
if (clearApiKeyBtn) {
  clearApiKeyBtn.addEventListener('click', async () => {
    if (!confirm('Удалить сохранённый ключ OpenRouter? Анализ постов перестанет работать.')) return;
    try {
      const res = await clearSecret('/api/openrouter', 'api_key');
      if (res.ok) {
        showToast('Ключ OpenRouter удалён');
        loadOpenRouterConfig();
        loadLlmProvider();
      } else {
        showToast('Не удалось удалить ключ', true);
      }
    } catch (e) {
      showToast('Ошибка: ' + e.message, true);
    }
  });
}

testOpenRouterBtn.addEventListener('click', async () => {
  testOpenRouterBtn.disabled = true;
  testOpenRouterBtn.textContent = 'Тестирование LLM...';
  openrouterTestResultBox.hidden = true;

  try {
    const res = await apiFetch('/api/openrouter/test', {
      method: 'POST',
      body: {
        sample_text: "Требуется Senior AI/Python разработчик для создания Telegram-источников и Webhook-интеграций. Зарплата: $5000/мес."
      }
    });
    const data = await res.json();
    testOpenRouterBtn.disabled = false;
    testOpenRouterBtn.textContent = 'Тест OpenRouter';

    if (res.ok && data.status === 'ok') {
      showToast(`Тест успешен (${data.result.model})!`);
      openrouterTestResultText.textContent = data.result.response;
      openrouterTestResultBox.hidden = false;
    } else {
      showToast(data.detail || 'Ошибка тестирования OpenRouter', true);
    }
  } catch (e) {
    testOpenRouterBtn.disabled = false;
    testOpenRouterBtn.textContent = 'Тест OpenRouter';
    showToast('Ошибка сети: ' + e.message, true);
  }
});

// ==================== АКТИВНЫЙ ПРОВАЙДЕР (15.2, 15.2а) ====================
// Один на весь кабинет: через него пишется весь текст, включая «Сводку» и
// «Комментатор». Провайдеры — вкладки одной карточки: вкладка только
// показывает настройки, активного меняет кнопка «Сделать активным».

let currentProvider = 'openrouter';
// Вкладку активного провайдера открываем один раз, при первой загрузке:
// повторные загрузки (после сохранения ключа) не уводят с вкладки, где
// человек сейчас работает.
let providerTabOpened = false;

// Шаблон WAI-ARIA «Tabs»: выбранная вкладка — aria-selected="true" и
// единственная в порядке Tab (roving tabindex), остальные — tabindex -1.
function selectProviderTab(provider, focus = false) {
  for (const name of PROVIDER_ORDER) {
    const ui = PROVIDER_UI[name];
    const selected = name === provider;
    ui.tab.setAttribute('aria-selected', selected ? 'true' : 'false');
    ui.tab.tabIndex = selected ? 0 : -1;
    ui.panel.hidden = !selected;
  }
  if (focus) PROVIDER_UI[provider].tab.focus();
}

for (const name of PROVIDER_ORDER) {
  const ui = PROVIDER_UI[name];
  ui.tab.addEventListener('click', () => selectProviderTab(name));
  ui.tab.addEventListener('keydown', (e) => {
    const at = PROVIDER_ORDER.indexOf(name);
    let next = null;
    if (e.key === 'ArrowRight') next = PROVIDER_ORDER[(at + 1) % PROVIDER_ORDER.length];
    else if (e.key === 'ArrowLeft') next = PROVIDER_ORDER[(at - 1 + PROVIDER_ORDER.length) % PROVIDER_ORDER.length];
    else if (e.key === 'Home') next = PROVIDER_ORDER[0];
    else if (e.key === 'End') next = PROVIDER_ORDER[PROVIDER_ORDER.length - 1];
    if (next === null) return;
    e.preventDefault();
    selectProviderTab(next, true);
  });
  ui.button.addEventListener('click', () => makeProviderActive(name));
}

function showProvider(data) {
  currentProvider = data.provider || 'openrouter';
  for (const name of PROVIDER_ORDER) {
    const ui = PROVIDER_UI[name];
    const active = name === currentProvider;
    const hasKey = Boolean(data[ui.keyFlag]);
    ui.mark.hidden = !active;
    ui.row.hidden = active;
    // Без сохранённого ключа сервер отказал бы — кнопка неактивна сразу.
    ui.button.disabled = !hasKey;
    ui.hint.hidden = hasKey;
  }
  const ready = Boolean(data[PROVIDER_UI[currentProvider].keyFlag]);
  llmProviderStatus.textContent = ready
    ? `Текст пишет ${PROVIDER_NAMES[currentProvider]}.`
    : `У ${PROVIDER_NAMES[currentProvider]} нет ключа — разбор не запустится.`;
  llmProviderStatus.style.color = ready ? 'var(--accent-green-deep)' : 'var(--accent-red)';
  if (!providerTabOpened) {
    providerTabOpened = true;
    selectProviderTab(currentProvider);
  }
}

export async function loadLlmProvider() {
  try {
    const res = await apiGet('/api/llm-provider');
    if (res.ok) showProvider(await res.json());
  } catch (e) {
    console.error('Error loading LLM provider:', e);
  }
}

async function makeProviderActive(chosen) {
  const button = PROVIDER_UI[chosen].button;
  button.disabled = true;
  try {
    const res = await apiFetch('/api/llm-provider', { method: 'POST', body: { provider: chosen } });
    const data = await res.json();
    if (res.ok) {
      showProvider(data);
      showToast(`Активный провайдер: ${PROVIDER_NAMES[chosen]}`);
    } else {
      // отказ (нет ключа) — метки остаются у прежнего; состояние кнопки
      // берём заново с сервера, а не угадываем
      showToast(data.detail || 'Не удалось сменить провайдера', true);
      await loadLlmProvider();
    }
  } catch (e) {
    button.disabled = false;
    showToast('Ошибка сети: ' + e.message, true);
  }
}

// ==================== OLLAMA CLOUD (15.2) ====================
// Список моделей — из /api/tags облака ключом тенанта. Не загрузился —
// поле остаётся обычным вводом: ID модели можно вписать руками.

let ollamaModels = [];

function hideOllamaDropdown() {
  ollamaModelsDropdown.style.display = 'none';
}

function renderOllamaDropdown(query = '') {
  const q = query.trim().toLowerCase();
  const filtered = q ? ollamaModels.filter(m => m.id.toLowerCase().includes(q)) : ollamaModels;
  if (ollamaModels.length === 0) {
    hideOllamaDropdown();
    return;
  }
  if (filtered.length === 0) {
    ollamaModelsDropdown.innerHTML = html`
      <div class="u-p-md u-ta-center u-c-mute u-fs-caption">
        Модели по запросу <b>"${query}"</b> в списке нет.<br>
        <span class="u-fs-eyebrow-sm u-c-body-mid">Можно сохранить введённый ID модели.</span>
      </div>
    `;
  } else {
    ollamaModelsDropdown.innerHTML = filtered.map(m => {
      const isCurrent = m.id === ollamaModel.value.trim();
      return html`
        <div class="autocomplete-item ${isCurrent ? 'selected' : ''}" data-ollama-model="${m.id}">
          <div class="autocomplete-item-name">${raw(highlightText(m.id, q))}</div>
          ${isCurrent ? raw(`<span class="u-fs-eyebrow-sm u-c-accent-purple u-fw-700">✓</span>`) : ''}
        </div>
      `;
    }).join('');
  }
  ollamaModelsDropdown.style.display = 'block';
}

// Делегирование вместо onclick (CSP): свой атрибут, чтобы выбор в списке
// Ollama не попадал в поле модели OpenRouter.
document.addEventListener('click', (event) => {
  const item = event.target.closest('.autocomplete-item[data-ollama-model]');
  if (item) {
    ollamaModel.value = item.dataset.ollamaModel;
    hideOllamaDropdown();
    showToast(`Выбрана модель: ${item.dataset.ollamaModel}`);
    return;
  }
  if (!ollamaModel.contains(event.target) && !ollamaModelsDropdown.contains(event.target)) {
    hideOllamaDropdown();
  }
});

ollamaModel.addEventListener('input', () => renderOllamaDropdown(ollamaModel.value));
ollamaModel.addEventListener('focus', () => renderOllamaDropdown(ollamaModel.value));
ollamaModel.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') hideOllamaDropdown();
});

async function loadOllamaModels() {
  refreshOllamaModelsBtn.disabled = true;
  try {
    const res = await apiGet('/api/ollama/models');
    const data = await res.json();
    if (res.ok) {
      ollamaModels = data.models || [];
      ollamaModelsStatus.textContent = `Моделей в облаке: ${data.total || 0}.`;
    } else {
      ollamaModels = [];
      ollamaModelsStatus.textContent = `${data.detail || 'Список моделей не загрузился'} — ID модели можно ввести вручную.`;
    }
  } catch (e) {
    ollamaModels = [];
    ollamaModelsStatus.textContent = 'Список моделей не загрузился — ID модели можно ввести вручную.';
  } finally {
    refreshOllamaModelsBtn.disabled = false;
  }
}

refreshOllamaModelsBtn.addEventListener('click', async () => {
  await loadOllamaModels();
  renderOllamaDropdown('');
});

toggleOllamaKeyVisibility.addEventListener('click', () => {
  toggleSecretVisibility(ollamaApiKey, toggleOllamaKeyVisibility, '/api/ollama/reveal');
});

export async function loadOllamaConfig() {
  try {
    const res = await apiGet('/api/ollama');
    const data = await res.json();
    ollamaModel.value = data.model || DEFAULT_OLLAMA_MODEL;
    fillSecretField(ollamaApiKey, ollamaKeyStatus, {
      present: data.has_key, masked: data.api_key_masked, noun: 'Ключ'
    });
    if (data.has_key) {
      await loadOllamaModels();
    } else {
      ollamaModels = [];
      ollamaModelsStatus.textContent = 'Сохраните ключ — список моделей подгрузится из облака.';
    }
  } catch (e) {
    console.error('Error loading Ollama config:', e);
  }
}

saveOllamaBtn.addEventListener('click', async () => {
  saveOllamaBtn.disabled = true;
  try {
    const res = await apiFetch('/api/ollama', {
      method: 'POST',
      body: withSecret({ model: ollamaModel.value.trim() }, 'api_key', ollamaApiKey)
    });
    if (res.ok) {
      showToast('Настройки Ollama Cloud сохранены');
      await loadOllamaConfig();
      await loadLlmProvider();
    } else {
      const err = await res.json();
      showToast(err.detail || 'Ошибка сохранения', true);
    }
  } catch (e) {
    showToast('Ошибка: ' + e.message, true);
  } finally {
    saveOllamaBtn.disabled = false;
  }
});

clearOllamaKeyBtn.addEventListener('click', async () => {
  const warning = currentProvider === 'ollama'
    ? 'Удалить сохранённый ключ Ollama Cloud? Ollama — активный провайдер, разбор постов перестанет работать.'
    : 'Удалить сохранённый ключ Ollama Cloud?';
  if (!confirm(warning)) return;
  try {
    const res = await clearSecret('/api/ollama', 'api_key');
    if (res.ok) {
      showToast('Ключ Ollama Cloud удалён');
      await loadOllamaConfig();
      await loadLlmProvider();
    } else {
      showToast('Не удалось удалить ключ', true);
    }
  } catch (e) {
    showToast('Ошибка: ' + e.message, true);
  }
});

testOllamaBtn.addEventListener('click', async () => {
  testOllamaBtn.disabled = true;
  ollamaTestResultBox.hidden = true;
  try {
    const res = await apiFetch('/api/ollama/test', { method: 'POST' });
    const data = await res.json();
    if (res.ok && data.status === 'ok') {
      showToast(`Тест успешен (${data.result.model})!`);
      ollamaTestResultText.textContent = data.result.response;
      ollamaTestResultBox.hidden = false;
    } else {
      showToast(data.detail || 'Ошибка тестирования Ollama Cloud', true);
    }
  } catch (e) {
    showToast('Ошибка сети: ' + e.message, true);
  } finally {
    testOllamaBtn.disabled = false;
  }
});

// ==================== TAVILY (15.17) ====================
// Ключ живёт по правилам ключей ИИ: поле заполняется маской, на сервер
// уходит только через withSecret, очистка — отдельной кнопкой.

toggleTavilyKeyVisibility.addEventListener('click', () => {
  toggleSecretVisibility(tavilyApiKey, toggleTavilyKeyVisibility, '/api/tavily/reveal');
});

export async function loadTavilyConfig() {
  try {
    const res = await apiGet('/api/tavily');
    const data = await res.json();
    fillSecretField(tavilyApiKey, tavilyKeyStatus, {
      present: data.has_key, masked: data.api_key_masked, noun: 'Ключ'
    });
  } catch (e) {
    console.error('Error loading Tavily config:', e);
  }
}

saveTavilyBtn.addEventListener('click', async () => {
  saveTavilyBtn.disabled = true;
  try {
    const res = await apiFetch('/api/tavily', {
      method: 'POST',
      body: withSecret({}, 'api_key', tavilyApiKey)
    });
    if (res.ok) {
      showToast('Ключ Tavily сохранён');
      await loadTavilyConfig();
    } else {
      const err = await res.json();
      showToast(err.detail || 'Ошибка сохранения', true);
    }
  } catch (e) {
    showToast('Ошибка: ' + e.message, true);
  } finally {
    saveTavilyBtn.disabled = false;
  }
});

clearTavilyKeyBtn.addEventListener('click', async () => {
  if (!confirm('Удалить сохранённый ключ Tavily? Проверка фактов у Комментаторов перестанет работать.')) return;
  try {
    const res = await clearSecret('/api/tavily', 'api_key');
    if (res.ok) {
      showToast('Ключ Tavily удалён');
      await loadTavilyConfig();
    } else {
      showToast('Не удалось удалить ключ', true);
    }
  } catch (e) {
    showToast('Ошибка: ' + e.message, true);
  }
});

testTavilyBtn.addEventListener('click', async () => {
  testTavilyBtn.disabled = true;
  try {
    const res = await apiFetch('/api/tavily/test', { method: 'POST' });
    const data = await res.json();
    if (res.ok && data.status === 'ok') {
      showToast('Ключ Tavily работает: поиск ответил');
    } else {
      showToast(data.detail || 'Ошибка проверки Tavily', true);
    }
  } catch (e) {
    showToast('Ошибка сети: ' + e.message, true);
  } finally {
    testTavilyBtn.disabled = false;
  }
});

// ==================== TELEGRAM BOT FORWARD ====================

toggleTgBotTokenVisibility.addEventListener('click', () => {
  toggleSecretVisibility(tgBotToken, toggleTgBotTokenVisibility, '/api/telegram-forward/reveal');
});

// Статус входящего webhook бота (15.9): по нему приходят нажатия кнопок
// подтверждения. Не поставлен — причина словами (нет публичного адреса,
// Telegram отказал), а не молчание: иначе кнопки «просто не работают».
function showWebhookStatus(webhook, hasToken) {
  if (!tgWebhookStatus) return;
  const ok = Boolean(webhook && webhook.active);
  const reason = (webhook && (webhook.error || webhook.reason)) || '';
  tgWebhookStatus.textContent = !hasToken
    ? ''
    : ok
      ? 'Webhook бота поставлен: кнопки подтверждения комментариев работают.'
      : `Webhook бота не поставлен: ${reason}`;
  tgWebhookStatus.classList.toggle('u-c-accent-green-deep', hasToken && ok);
  tgWebhookStatus.classList.toggle('u-c-accent-orange', hasToken && !ok);
}

export async function loadTgForwardConfig() {
  try {
    const res = await apiGet('/api/telegram-forward');
    const data = await res.json();
    tgSenderId.value = data.sender_id || '';
    tgForwardEnabled.checked = Boolean(data.is_enabled);
    fillSecretField(tgBotToken, tgBotTokenStatus, {
      present: data.has_token, masked: data.bot_token_masked, noun: 'Токен'
    });
    showWebhookStatus(data.webhook, Boolean(data.has_token));
  } catch (e) {
    console.error('Error loading Telegram forward config:', e);
  }
}

tgForwardEnabled.addEventListener('change', async () => {
  try {
    const res = await apiFetch('/api/telegram-forward', {
      method: 'POST',
      body: withSecret({
        sender_id: tgSenderId.value.trim(),
        is_enabled: tgForwardEnabled.checked
      }, 'bot_token', tgBotToken)
    });
    if (res.ok) {
      showToast(`Отправка в Telegram: ${tgForwardEnabled.checked ? 'Включена' : 'Отключена'}`);
    }
  } catch (e) {
    showToast('Ошибка сохранения', true);
  }
});

saveTgForwardBtn.addEventListener('click', async () => {
  saveTgForwardBtn.disabled = true;
  saveTgForwardBtn.textContent = 'Сохранение...';
  try {
    const res = await apiFetch('/api/telegram-forward', {
      method: 'POST',
      body: withSecret({
        sender_id: tgSenderId.value.trim(),
        is_enabled: tgForwardEnabled.checked
      }, 'bot_token', tgBotToken)
    });
    saveTgForwardBtn.disabled = false;
    saveTgForwardBtn.textContent = 'Сохранить настройки бота';

    if (res.ok) {
      const data = await res.json();
      showToast('Настройки Telegram-бота сохранены');
      await loadTgForwardConfig();
      // отказ Telegram при постановке есть только в ответе сохранения
      showWebhookStatus(data.webhook, Boolean(data.has_token));
    } else {
      const err = await res.json();
      showToast(err.detail || 'Ошибка сохранения', true);
    }
  } catch (e) {
    saveTgForwardBtn.disabled = false;
    saveTgForwardBtn.textContent = 'Сохранить настройки бота';
    showToast('Ошибка: ' + e.message, true);
  }
});

if (clearTgBotTokenBtn) {
  clearTgBotTokenBtn.addEventListener('click', async () => {
    if (!confirm('Удалить сохранённый токен бота? Отправка в Telegram перестанет работать.')) return;
    try {
      const res = await clearSecret('/api/telegram-forward', 'bot_token');
      if (res.ok) {
        showToast('Токен бота удалён');
        loadTgForwardConfig();
      } else {
        showToast('Не удалось удалить токен', true);
      }
    } catch (e) {
      showToast('Ошибка: ' + e.message, true);
    }
  });
}

testTgForwardBtn.addEventListener('click', async () => {
  testTgForwardBtn.disabled = true;
  testTgForwardBtn.textContent = '⏳ Отправка...';

  try {
    const res = await apiFetch('/api/telegram-forward/test', { method: 'POST' });
    const data = await res.json();
    testTgForwardBtn.disabled = false;
    testTgForwardBtn.textContent = '⚡ Отправить тестовое сообщение';

    if (res.ok && data.status === 'ok') {
      showToast('✅ Тестовое сообщение успешно доставлено в Telegram!');
    } else {
      showToast(data.detail || 'Ошибка отправки тестового сообщения', true);
    }
  } catch (e) {
    testTgForwardBtn.disabled = false;
    testTgForwardBtn.textContent = '⚡ Отправить тестовое сообщение';
    showToast('Ошибка: ' + e.message, true);
  }
});

// ==================== JSON EXAMPLE MODAL ====================

if (openJsonExampleModalBtn) {
  openJsonExampleModalBtn.addEventListener('click', () => {
    openModalAnimated(jsonExampleModal);
  });
}
if (closeJsonExampleModalBtn) {
  closeJsonExampleModalBtn.addEventListener('click', () => {
    closeModalAnimated(jsonExampleModal);
  });
}
if (closeJsonExampleBtn2) {
  closeJsonExampleBtn2.addEventListener('click', () => {
    closeModalAnimated(jsonExampleModal);
  });
}
if (copyJsonExampleBtn && jsonExampleCode) {
  copyJsonExampleBtn.addEventListener('click', () => {
    navigator.clipboard.writeText(jsonExampleCode.innerText);
    showToast('JSON скопирован в буфер обмена!');
  });
}

// ==================== AUTO-CLEANUP ====================

export async function loadCleanupConfig() {
  try {
    const res = await apiGet('/api/cleanup');
    if (!res.ok) return;
    const data = await res.json();
    if (cleanupEnabledInput) cleanupEnabledInput.checked = Boolean(data.enabled);
    if (cleanupDaysSelect) cleanupDaysSelect.value = String(data.days || 30);

    if (cleanupStatusLabel) {
      if (data.enabled) {
        cleanupStatusLabel.textContent = `Вкл (${data.days} дн.)`;
        cleanupStatusLabel.style.color = 'var(--accent-green-deep)';
      } else {
        cleanupStatusLabel.textContent = 'Выкл';
        cleanupStatusLabel.style.color = 'var(--body-mid)';
      }
    }

    if (cleanupLastRunDate) {
      if (data.last_run) {
        cleanupLastRunDate.textContent = new Date(data.last_run).toLocaleString([], {
          month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'
        });
      } else {
        cleanupLastRunDate.textContent = 'еще не выполнялась';
      }
    }
  } catch (e) {
    console.error('Error loading cleanup config:', e);
  }
}

if (openCleanupModalBtn) {
  openCleanupModalBtn.addEventListener('click', () => {
    loadCleanupConfig();
    openModalAnimated(cleanupModal);
  });
}

if (closeCleanupModalBtn) closeCleanupModalBtn.addEventListener('click', () => closeModalAnimated(cleanupModal));
if (closeCleanupModalBtn2) closeCleanupModalBtn2.addEventListener('click', () => closeModalAnimated(cleanupModal));

if (cleanupEnabledInput) {
  cleanupEnabledInput.addEventListener('change', async () => {
    const enabled = cleanupEnabledInput.checked;
    const days = parseInt(cleanupDaysSelect.value) || 30;
    try {
      const res = await apiFetch('/api/cleanup', {
        method: 'POST',
        body: { enabled: enabled, days: days }
      });
      if (res.ok) {
        showToast(`Автоочистка базы: ${enabled ? `Включена (${days} дн.)` : 'Выключена'}`);
        loadCleanupConfig();
      }
    } catch (e) {
      showToast('Ошибка сохранения настроек очистки', true);
    }
  });
}

if (saveCleanupConfigBtn) {
  saveCleanupConfigBtn.addEventListener('click', async () => {
    const enabled = cleanupEnabledInput.checked;
    const days = parseInt(cleanupDaysSelect.value) || 30;
    saveCleanupConfigBtn.disabled = true;
    saveCleanupConfigBtn.textContent = 'Сохранение...';
    try {
      const res = await apiFetch('/api/cleanup', {
        method: 'POST',
        body: { enabled: enabled, days: days }
      });
      saveCleanupConfigBtn.disabled = false;
      saveCleanupConfigBtn.textContent = 'Сохранить';
      if (res.ok) {
        showToast('Настройки автоочистки базы сохранены!');
        closeModalAnimated(cleanupModal);
        loadCleanupConfig();
      } else {
        showToast('Ошибка сохранения настроек', true);
      }
    } catch (e) {
      saveCleanupConfigBtn.disabled = false;
      saveCleanupConfigBtn.textContent = 'Сохранить';
      showToast('Ошибка: ' + e.message, true);
    }
  });
}

if (runCleanupNowBtn) {
  runCleanupNowBtn.addEventListener('click', async () => {
    runCleanupNowBtn.disabled = true;
    runCleanupNowBtn.textContent = 'Очистка...';
    try {
      const res = await apiFetch('/api/cleanup/run-now', { method: 'POST' });
      const data = await res.json();
      runCleanupNowBtn.disabled = false;
      runCleanupNowBtn.textContent = '⚡ Очистить сейчас';
      if (res.ok) {
        showToast(`✅ Удалено ${data.deleted_logs || 0} логов и ${data.deleted_messages || 0} записей сообщений`);
        loadLogs();
        loadCleanupConfig();
      } else {
        showToast('Ошибка выполнения очистки', true);
      }
    } catch (e) {
      runCleanupNowBtn.disabled = false;
      runCleanupNowBtn.textContent = '⚡ Очистить сейчас';
      showToast('Ошибка сети: ' + e.message, true);
    }
  });
}
