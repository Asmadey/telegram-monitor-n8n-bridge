// main.js — входная точка фронтенда: переключение вкладок (вкладка в URL),
// стартовая инициализация, фоновые интервалы (задача 5.1, разрез index.html).
//
// Единственный модуль, знающий все вкладки: переключение тянет loaders
// из модулей вкладок, сами модули друг про друга не знают (кроме
// ребра sources → messages и integration → logs).

import { apiGet } from './api.js';
import { checkHealth, showAccount } from './auth.js';
import { loadFeed } from './feed.js';
import { loadSources, refreshSourceTimers } from './sources.js';
import { loadSavedMessages } from './messages.js';
import { loadOpenRouterConfig, loadOllamaConfig, loadTavilyConfig, loadLlmProvider, loadTgForwardConfig, loadCleanupConfig } from './integration.js';
import { loadLogs, loadOpsStatus } from './logs.js';
import { loadUsage } from './usage.js';
import './account.js';

const VALID_TABS = ['feed', 'messages', 'sources', 'integration', 'logs'];

function switchTab(tabId, updateUrl = true) {
  if (!VALID_TABS.includes(tabId)) {
    tabId = 'feed';
  }

  document.querySelectorAll('.tab-btn').forEach(btn => btn.classList.remove('active'));
  document.querySelectorAll('.tab-pane').forEach(pane => pane.classList.remove('active'));

  const selectedBtn = document.querySelector(`.tab-btn[data-tab="${tabId}"]`);
  if (selectedBtn) selectedBtn.classList.add('active');

  const targetPane = document.getElementById(`tab-${tabId}`);
  if (targetPane) {
    targetPane.classList.add('active');
    if (window.gsap) {
      gsap.fromTo(targetPane,
        { autoAlpha: 0, y: 8 },
        { autoAlpha: 1, y: 0, duration: 0.22, ease: "power2.out" }
      );
    }
  }

  if (updateUrl) {
    const targetPath = tabId === 'feed' ? '/' : `/${tabId}`;
    if (window.location.pathname !== targetPath) {
      history.pushState({ tab: tabId }, '', targetPath);
    }
  }

  if (tabId === 'feed') {
    loadFeed();
  } else if (tabId === 'messages') {
    loadSavedMessages();
  } else if (tabId === 'logs') {
    loadLogs();
    loadOpsStatus();
  } else if (tabId === 'sources') {
    loadSources();
  } else if (tabId === 'integration') {
    loadSources();
    loadOpenRouterConfig();
    loadOllamaConfig();
    loadTavilyConfig();
    loadLlmProvider();
    loadTgForwardConfig();
    loadUsage();
  }
}

// Обработчики вешаются здесь, а не атрибутом onclick в разметке: при
// script-src 'self' инлайновый обработчик — тот же инлайновый скрипт,
// браузер молча отказывается его исполнять, и кнопка перестаёт нажиматься
// без единого сообщения (найдено на живом деплое 7 сентября).
document.querySelectorAll('.tab-btn').forEach(btn => {
  btn.addEventListener('click', () => switchTab(btn.dataset.tab));
});

// Глобальная ссылка оставлена для переходов между вкладками из других
// модулей (канал → его сообщения).
window.switchTab = switchTab;

// Слушатель кнопок браузера «Назад» и «Вперед»
window.addEventListener('popstate', () => {
  initTabFromUrl();
});

function initTabFromUrl() {
  const cleanPath = window.location.pathname.replace(/^\/+|\/+$/g, '').toLowerCase();
  if (cleanPath === 'messages') {
    switchTab('messages', false);
  } else if (cleanPath === 'sources') {
    switchTab('sources', false);
  } else if (cleanPath === 'integration') {
    switchTab('integration', false);
  } else if (cleanPath === 'logs') {
    switchTab('logs', false);
  } else {
    switchTab('feed', false);
  }
}

// Оболочка не поднимается, пока не известно, кто пришёл. Аноним уходит на
// страницу входа, а не получает пустое приложение с восемью 401 в консоли:
// API закрыт по умолчанию с задачи 2.3, интерфейс — с этой.
async function start() {
  let me;
  try {
    const res = await apiGet('/auth/me');
    if (!res.ok) return; // 401 уже увёл на /login (api.js)
    me = await res.json();
  } catch (e) {
    // Сеть недоступна: приложение без API бесполезно, но и врать про
    // «войдите» нельзя — показываем оболочку, модули покажут свои отказы.
    me = null;
  }
  if (me && me.email) {
    showAccount(me.email);
  }
  // Оболочку показываем только теперь: до этого мига неизвестно, есть ли
  // кому её показывать.
  const shell = document.getElementById('appShell');
  if (shell) shell.hidden = false;

  checkHealth();
  loadSources();
  loadFeed();
  loadLogs();
  loadOpsStatus();
  loadCleanupConfig();
  loadSavedMessages();
  loadOpenRouterConfig();
  loadOllamaConfig();
  loadTavilyConfig();
  loadLlmProvider();
  loadTgForwardConfig();
  initTabFromUrl();

  // Фоновое авто-обновление ленты (каждые 8 секунд)
  setInterval(() => {
    loadFeed(true);
  }, 8000);

  // Периодический пересчёт таймеров обратного отсчёта (каждые 15 секунд).
  // С 11.7 и до 2026-09-14 тело здесь было ПУСТЫМ: вызов унесло переездом
  // `channels.js` → `sources.js`, а таймер и комментарий остались, и обещание
  // исполнялось четырежды в минуту, ничего не делая.
  setInterval(() => {
    refreshSourceTimers();
  }, 15000);
}

start();