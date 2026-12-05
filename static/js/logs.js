// logs.js — вкладка «Журнал»: таблица логов, фильтры по статусу и
// сценарию, очистка журнала (задача 5.1, разрез index.html; сценарий — 15.12).

import { apiFetch, apiGet } from './api.js';
import { html, linkifyDetails, raw, scenarioBadge, showToast } from './render.js';

const tabLogsCount = document.getElementById('tabLogsCount');
const logsTableBody = document.getElementById('logsTableBody');
const filterLogStatus = document.getElementById('filterLogStatus');
const filterLogScenario = document.getElementById('filterLogScenario');
const refreshLogsBtn = document.getElementById('refreshLogsBtn');
const loadMoreLogsBtn = document.getElementById('loadMoreLogsBtn');
const clearLogsBtn = document.getElementById('clearLogsBtn');

let currentLogs = [];
// След очистки журнала крестиком не удаляется: сервер ответит 409 (13.29)
const CLEAR_TRACE = 'SYSTEM';
const LOGS_PAGE_SIZE = 150;
let totalLogs = 0;

// Человеческие названия событий Комментатора (15.12). Код события остаётся в
// подсказке ячейки — по нему ищут в журнале процесса. Каждый `COMMENTER_*`
// и `INTERLOCUTOR_*` из app/ обязан быть здесь: test_181 собирает их из кода.
const EVENT_LABELS = {
  COMMENTER_SKIPPED_PRECHECK: 'Пропущен проверкой',
  COMMENTER_SKIPPED_AUTHOR: 'Пропущен автором',
  COMMENTER_SKIPPED: 'Пропущен',
  COMMENTER_SKIPPED_FILTER: 'Пропущен фильтром',
  COMMENTER_PLACEHOLDER_SENT: 'Заготовка опубликована',
  COMMENTER_SENT: 'Комментарий опубликован',
  COMMENTER_REPLACED: 'Заготовка заменена',
  COMMENTER_NOT_REPLACED: 'Заготовка не заменена',
  COMMENTER_AWAITING: 'Ждёт подтверждения',
  COMMENTER_REJECTED: 'Отклонён',
  COMMENTER_EXPIRED: 'Устарел',
  COMMENTER_SEND_ERROR: 'Ошибка отправки',
  COMMENTER_ERROR: 'Ошибка Комментатора',
  COMMENTER_PAUSED: 'Аккаунт на паузе',
  COMMENTER_REPLY_SENT: 'Ответ опубликован',
  COMMENTER_REPLY_SKIPPED: 'Ответ пропущен',
  COMMENTER_REPLY_AWAITING: 'Ответ ждёт подтверждения',
  COMMENTER_REPLY_ERROR: 'Ошибка ответа',
  // Собеседник (15.37): ответы участникам групп
  INTERLOCUTOR_SKIPPED_FILTER: 'Пропущено фильтром',
  INTERLOCUTOR_SKIPPED_MODEL: 'Не подошёл по фильтру',
  INTERLOCUTOR_FILTER_FAILED: 'Фильтр не ответил',
  INTERLOCUTOR_SKIPPED_LIMIT: 'Пропущен по лимиту',
  INTERLOCUTOR_SKIPPED: 'Пропущено',
  INTERLOCUTOR_AWAITING: 'Ответ ждёт подтверждения',
  INTERLOCUTOR_SENT: 'Ответ отправлен',
  INTERLOCUTOR_REJECTED: 'Ответ отклонён',
  INTERLOCUTOR_EXPIRED: 'Ответ устарел',
  INTERLOCUTOR_ERROR: 'Ошибка Собеседника',
  INTERLOCUTOR_PAUSED: 'Аккаунт на паузе',
};

const opsDb = document.getElementById('opsDb');
const opsWorker = document.getElementById('opsWorker');
const opsQueue = document.getElementById('opsQueue');
const opsKey = document.getElementById('opsKey');

function age(seconds) {
  if (seconds === null || seconds === undefined) return '';
  if (seconds < 90) return `${seconds} с назад`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} мин назад`;
  return `${Math.round(seconds / 3600)} ч назад`;
}

export async function loadOpsStatus() {
  if (!opsDb) return;
  try {
    const res = await apiGet('/api/ops/health');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const s = await res.json();

    opsDb.textContent = s.database.ok ? 'доступна' : 'НЕДОСТУПНА';
    opsDb.style.color = s.database.ok ? '' : 'var(--accent-red)';

    if (!s.worker.seen) {
      opsWorker.textContent = 'не запускался';
    } else {
      opsWorker.textContent = (s.worker.alive ? 'жив' : 'МОЛЧИТ') + ', ' + age(s.worker.seconds_since_beat);
    }
    // Молчащий воркер — самый вероятный отказ: лента пуста, задача висит,
    // ошибок нет нигде. Поэтому он выделен, а не спрятан в общий текст.
    opsWorker.style.color = s.worker.alive ? '' : 'var(--accent-red)';

    const oldest = s.jobs.oldest_pending_seconds;
    opsQueue.textContent = s.jobs.pending === 0
      ? 'пусто'
      : `${s.jobs.pending} в ожидании, старшей ${age(oldest)}`;
    opsQueue.style.color = s.jobs.pending > 0 && oldest > 600 ? 'var(--accent-red)' : '';

    // Отпечатки, а не ключи: по восьми знакам хеша ключ не восстановить,
    // но видно, одним ли ключом работают web и воркер. Разные ключи —
    // самый дорогой по времени отказ этой сборки (7 сентября).
    const enc = s.encryption || {};
    if (enc.match === true) {
      opsKey.textContent = `совпадает (${enc.web})`;
      opsKey.style.color = '';
    } else if (enc.match === false) {
      opsKey.textContent = `РАЗНЫЙ: web ${enc.web}, воркер ${enc.worker}`;
      opsKey.style.color = 'var(--accent-red)';
    } else {
      opsKey.textContent = `web ${enc.web || '—'}, воркер не отмечался`;
      opsKey.style.color = '';
    }
  } catch (e) {
    opsDb.textContent = opsWorker.textContent = opsQueue.textContent = 'нет связи';
    if (opsKey) opsKey.textContent = '—';
  }
}

export async function loadLogs(append = false) {
  const status = filterLogStatus ? filterLogStatus.value : 'ALL';
  // «Все» — без параметра: сервер знает только digest/commenter (иное — 422)
  const kind = filterLogScenario ? filterLogScenario.value : 'ALL';
  const scenario = kind === 'ALL' ? '' : `&scenario=${encodeURIComponent(kind)}`;
  try {
    // Курсор, а не сдвиг (13.29): удаление крестиком во время дозагрузки
    // сдвигало страницы, и одна запись не показывалась никогда.
    const last = append ? currentLogs[currentLogs.length - 1] : null;
    const cursor = last ? `&before_id=${last.id}` : '';
    const res = await apiGet(`/api/logs?limit=${LOGS_PAGE_SIZE}${cursor}&status=${encodeURIComponent(status)}${scenario}`);
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    const page = data.logs || [];
    currentLogs = append ? currentLogs.concat(page) : page;
    totalLogs = data.total || 0;
    loadMoreLogsBtn.hidden = currentLogs.length >= totalLogs;
    if (tabLogsCount) tabLogsCount.textContent = totalLogs;
    renderLogs();
  } catch (e) {
    console.error('Logs fetch error:', e);
    showToast('Ошибка загрузки логов', true);
  }
}

function renderLogs() {
  if (currentLogs.length === 0) {
    logsTableBody.innerHTML = html`
      <tr>
        <td colspan="7" class="u-ta-center u-p-3xl u-c-mute">
          Записи в журнале логов отсутствуют.
        </td>
      </tr>
    `;
    return;
  }

  logsTableBody.innerHTML = currentLogs.map(log => html`
    <tr>
      <td class="u-c-body-mid u-fs-caption u-fvn-tabular-nums u-ws-nowrap">
        ${new Date(log.timestamp).toLocaleString([], {month:'short', day:'numeric', hour:'2-digit', minute:'2-digit', second:'2-digit'})}
      </td>
      <td>${raw(scenarioBadge(log.scenario))}</td>
      <td>
        <span class="meta-tag u-fs-eyebrow-sm" title="${log.event_type}">${EVENT_LABELS[log.event_type] || log.event_type}</span>
      </td>
      <td>
        <div class="u-fw-500 u-c-ink">${log.chat_title || '—'}</div>
      </td>
      <td>
        <span class="status-tag ${log.status}">${log.status}</span>
      </td>
      <td class="log-details u-fs-caption u-c-body u-wb-break-word">
        ${raw(linkifyDetails(log.details, log.links))}
      </td>
      <td class="u-ta-center">
        ${log.event_type === CLEAR_TRACE ? '' : raw(html`<button class="btn btn-secondary btn-icon-sm" type="button" data-action="delete-log" data-log-id="${log.id}" title="Удалить запись">✕</button>`)}
      </td>
    </tr>
  `).join('');
}

// Крестик в строке (13.28): одна запись, без подтверждения — журнал не
// данные клиента, а след работы, и строку убирают, чтобы её не было. Отметки
// «прочитано» сервер при этом не трогает. Обработчик один на таблицу: строки
// перерисовываются, а встроенные обработчики запрещает CSP (9.8).
logsTableBody.addEventListener('click', async (event) => {
  const button = event.target.closest('[data-action="delete-log"]');
  if (!button) return;
  const id = Number(button.dataset.logId);
  button.disabled = true;
  try {
    const res = await apiFetch(`/api/logs/${id}`, { method: 'DELETE' });
    // 404 — записи уже нет (удалили из другой вкладки): убрать её и здесь
    if (!res.ok && res.status !== 404) throw new Error('HTTP ' + res.status);
    currentLogs = currentLogs.filter(log => log.id !== id);
    totalLogs = Math.max(0, totalLogs - 1);
    if (tabLogsCount) tabLogsCount.textContent = totalLogs;
    // Убирается одна строка, а не перерисовывается вся таблица (13.29)
    button.closest('tr').remove();
    if (!currentLogs.length) {
      // Удалена последняя загруженная строка: если на сервере записи ещё
      // есть, догрузить их, а не показать «записей нет»
      if (totalLogs > 0) await loadLogs();
      else renderLogs();
    }
  } catch (e) {
    button.disabled = false;
    showToast('Не удалось удалить запись', true);
  }
});

filterLogStatus.addEventListener('change', () => loadLogs());
filterLogScenario.addEventListener('change', () => loadLogs());
refreshLogsBtn.addEventListener('click', () => loadLogs());
loadMoreLogsBtn.addEventListener('click', () => loadLogs(true));
clearLogsBtn.addEventListener('click', async () => {
  if (!confirm('Очистить весь журнал логов?')) return;
  try {
    const res = await apiFetch('/api/logs', { method: 'DELETE' });
    if (res.ok) {
      showToast('Журнал логов очищен');
      loadLogs();
    }
  } catch (e) {
    showToast('Ошибка очистки логов', true);
  }
});
