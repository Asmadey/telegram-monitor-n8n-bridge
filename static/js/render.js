// render.js — общие помощники DOM: экранирование, форматирование,
// модалки и тосты (задача 5.1, разрез index.html).
//
// Задача 5.2 — экранирование ПО УМОЛЧАНИЮ: html — единственный способ
// строить разметку с данными. Это tagged-template: каждая подстановка
// ${...} экранируется сама (включая кавычки — безопасно и в текстовом
// узле, и внутри атрибута); raw() — осознанный opt-out для готового
// безопасного HTML (например raw(formatTelegramText(...)) — виден в
// ревью, XSS-сканер 0.4 treats raw( как отсутствие экранирования).
// Прямой innerHTML со строковой интерполяцией запрещён (test_48).
//
// escapeHtml остаётся для точек вне билдера: атрибуты внутри raw()
// и значения, экранируемые до построения разметки.

export function escapeHtml(text) {
  if (!text) return '';
  const div = document.createElement('div');
  div.textContent = text;
  return div.innerHTML;
}

// Чистый (без DOM) escaper для билдера: исполним и в node (test_48),
// и в браузере; порядок важен — & первым, иначе двойное экранирование.
function escapeAll(text) {
  return String(text)
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

const RAW = Symbol('html-raw');

// Метка «значение уже безопасно»: внутри html` вставляется как есть.
export function raw(value) {
  return { [RAW]: true, value: String(value) };
}

// html`<a href="${url}">${title}</a>` — каждая подстановка экранируется
// автоматически; числа и null/undefined не калечатся.
export function html(strings, ...values) {
  let out = strings[0];
  values.forEach((value, i) => {
    if (value !== null && value !== undefined) {
      out += value && typeof value === 'object' && RAW in value
        ? value.value
        : escapeAll(value);
    }
    out += strings[i + 1];
  });
  return out;
}

export function formatTelegramText(text) {
  if (!text) return '';
  // 1. Безопасное экранирование спецсимволов HTML
  let safe = escapeHtml(text);

  // 2. Жирный шрифт: **текст** -> <strong>текст</strong>
  safe = safe.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');

  // 3. Моноширинный инлайн-код: `текст` -> <code>текст</code>
  safe = safe.replace(/`([^`]+)`/g, '<code class="u-bg-canvas-soft u-p-xxs-xs u-rad-xs u-ff-monospace u-fs-eyebrow-sm u-bd-1-solid-hairline">$1</code>');

  return safe;
}

export function formatRelativeTime(dateStr) {
  if (!dateStr) return '';
  const d = new Date(dateStr);
  const now = new Date();
  const diffSec = Math.floor((now - d) / 1000);
  if (diffSec < 45) return 'только что';
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return `${diffMin} мин назад`;
  const diffHours = Math.floor(diffMin / 60);
  if (diffHours < 24) return `${diffHours} ч назад`;
  const diffDays = Math.floor(diffHours / 24);
  if (diffDays === 1) return 'вчера';
  if (diffDays < 7) return `${diffDays} дн назад`;
  return d.toLocaleDateString([], { month: 'short', day: 'numeric' });
}

export function formatIntervalHuman(minutes) {
  if (!minutes) return 'Каждый час';
  if (minutes === 1440) return 'Раз в сутки (24 ч)';
  if (minutes >= 60 && minutes % 60 === 0) {
    const h = minutes / 60;
    return h === 1 ? 'Каждый 1 час' : `Каждые ${h} ч`;
  }
  if (minutes >= 60) {
    const h = Math.floor(minutes / 60);
    const m = minutes % 60;
    return `Каждые ${h}ч ${m}м`;
  }
  return `Каждые ${minutes} мин`;
}

// Расчётное время следующего прогона источника — ТЕКСТОМ, а не разметкой.
// Прежняя версия (до 11.7) возвращала HTML и вставлялась через `raw()`; всё,
// что идёт через `raw()`, обязано быть доверенным навсегда, включая правки,
// которых ещё нет, а экранирование по умолчанию (5.2) держится ровно на том,
// что таких мест мало. Здесь доверять нечему: строку соберёт html``.
//
// `now` — параметр, а не `new Date()` внутри: иначе расчёт нельзя проверить,
// не подменяя часы всему процессу.
export function formatNextRun(source, now = new Date()) {
  if (!source || !source.is_active) return 'На паузе';
  const interval = Number(source.interval_minutes) || 60;
  const last = source.last_run_at ? new Date(source.last_run_at) : null;
  // Источник без прогонов и источник с просроченным прогоном — одно и то же
  // состояние: воркер возьмёт оба ближайшим тиком. Различает их соседний
  // сегмент («Последний: ещё не было»), и повторять это здесь незачем.
  if (last === null || Number.isNaN(last.getTime())) return 'Следующий: сейчас';
  const next = new Date(last.getTime() + interval * 60000);
  const minutes = Math.round((next.getTime() - now.getTime()) / 60000);
  if (minutes <= 0) return 'Следующий: сейчас';
  const time = next.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  if (minutes < 60) return `Следующий: ${time} (через ${minutes} мин)`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  return rest
    ? `Следующий: ${time} (через ${hours} ч ${rest} мин)`
    : `Следующий: ${time} (через ${hours} ч)`;
}

// Значок исхода проверки канала (13.6): цвет, подпись и пояснение.
//
// Три тона, а не два. «Не проверяли» — отдельное состояние: пустое поле,
// нарисованное зелёным, — тот же класс ошибки, что «совпадений нет» против
// «не смогли посмотреть» (фаза 9). Поэтому непроверенный канал выглядит
// серым и говорит об этом словами.
//
// Пояснение берётся С СЕРВЕРА: именно там известно, ЧТО нашлось по адресу и
// почему не читается. Придумывать текст здесь значило бы потерять причину —
// ровно то, из-за чего человека отсылали в журнал.
// Имя класса тут ПОЛНОЕ, а не собранное из кусков (`check-dot-${tone}`).
// Собранное имя не находится ничем — ни поиском по проекту, ни свипом
// осиротевших стилей (13.6 поймал это на себе же: четыре правила выглядели
// мусором ровно потому, что их имена нигде не написаны целиком).
const CHECK_TONES = {
  ok: { cls: 'check-dot-ok', mark: '✓', fallback: 'канал читается' },
  no_posts: { cls: 'check-dot-warn', mark: '!', fallback: 'читается, но текста нет' },
  duplicate: { cls: 'check-dot-warn', mark: '!', fallback: 'дубль внутри источника' },
  not_found: { cls: 'check-dot-bad', mark: '×', fallback: 'адрес не открылся' },
  no_access: { cls: 'check-dot-bad', mark: '×', fallback: 'история не читается' },
  error: { cls: 'check-dot-bad', mark: '×', fallback: 'проверка не удалась' },
  // Комментатор (15.6): канал с такой отметкой выключен, пока человек не
  // исправит причину и не перепроверит. Что именно сделать — в check_detail.
  not_channel: { cls: 'check-dot-bad', mark: '×', fallback: 'по адресу не канал' },
  no_discussion: { cls: 'check-dot-bad', mark: '×', fallback: 'у канала выключены комментарии' },
  not_subscribed: { cls: 'check-dot-bad', mark: '×', fallback: 'аккаунт не подписан на канал' },
  not_in_group: { cls: 'check-dot-bad', mark: '×', fallback: 'нужно вступить в группу обсуждения' },
  cant_write: { cls: 'check-dot-bad', mark: '×', fallback: 'в группе обсуждения запрещено писать' },
  // Собеседник (15.36): по адресу канал, бот или человек — не группа.
  not_group: { cls: 'check-dot-bad', mark: '×', fallback: 'по адресу не группа' },
};

export function checkBadge(channel) {
  const status = (channel || {}).check_status;
  const known = CHECK_TONES[status];
  if (!known) {
    return {
      cls: 'check-dot-unknown',
      mark: '?',
      title: 'Канал ещё не проверяли — нажмите «Проверить»',
    };
  }
  return {
    cls: known.cls,
    mark: known.mark,
    title: (channel || {}).check_detail || known.fallback,
  };
}

// Значок заполненности промпта извлечения (13.7). Пустой промпт — законное
// состояние базы, но не рабочее: канал разбирается ничем. Красный тут значит
// «это надо заполнить», а не «сломалось».
//
// Имена классов, как и у `checkBadge`, написаны ЦЕЛИКОМ: собранное из кусков
// имя (`prompt-dot-${tone}`) не находится ничем — ни поиском по проекту, ни
// свипом осиротевших стилей.
export function promptBadge(prompt) {
  // Подпись словом, а не глиф. Первая версия рисовала карандаш — тот же знак,
  // что и у кнопки правки рядом: в строке оказывалось два карандаша подряд,
  // зелёный и серый, и первый читался как вторая кнопка (найдено владельцем).
  // Показатель состояния не должен выглядеть как действие.
  //
  // Строка из пробелов — пустое поле: модель получит ровно столько же
  // указаний, сколько при пустом, а зелёная подпись сказала бы обратное.
  const filled = String(prompt || '').trim().length > 0;
  return filled
    ? {
        cls: 'prompt-flag-ok',
        label: 'Промпт',
        title: 'Промпт извлечения задан',
      }
    : {
        cls: 'prompt-flag-bad',
        label: 'Промпт',
        title: 'Промпт извлечения пуст — каналу нечем объяснить, что искать',
      };
}

// Строка канала в окне «Параметры источника» (13.7).
//
// Свёрнутая по умолчанию: имя, лимит текстом, два значка, карандаш и корзина.
// Развёрнутая часть — та же, что была всегда, но под `hidden`.
//
// **Поля живут в документе ВСЕГДА, свёрнутость — это `hidden`.** Сохранение
// обходит `[data-channel-row]` и читает `.channel-limit`,
// `.channel-token-limit`, `.channel-prompt` у каждой строки; если у свёрнутой
// строки полей нет, `querySelector` вернёт `null`, `.value` уронит цикл, и
// каналы после первого молча не сохранятся. Так уже было — закрыто `test_121`.
//
// Скрыто разметкой, а не скриптом: до первого исполнения скрипта (или при его
// отказе) человек увидел бы ровно то, от чего уходим, — девять развёрнутых
// полей (урок 13.1).
export function channelRowMarkup(channel) {
  const name = channel.chat_title || channel.chat_target;
  const link = checkBadge(channel);
  const prompt = promptBadge(channel.extract_prompt);
  return html`
    <div class="card channel-row" data-channel-row="${channel.channel_id}">
      <div class="channel-row-head">
        <span class="check-dot ${link.cls}" title="${link.title}">${link.mark}</span>
        <b class="channel-row-name" title="${channel.chat_target}">${name}</b>
        <span class="channel-row-limit">Лимит <b data-limit-label>${channel.limit}</b></span>
        <span class="prompt-flag ${prompt.cls}" title="${prompt.title}">${prompt.label}</span>
        <span class="channel-row-actions">
          <button class="btn btn-secondary btn-icon-sm" type="button" data-action="edit-channel" title="Изменить лимит и промпт">✎</button>
          <button class="btn btn-danger btn-icon-sm" type="button" data-action="remove-channel" data-channel-id="${channel.channel_id}" title="Убрать канал из источника">🗑</button>
        </span>
        <span class="channel-row-confirm" hidden>
          <span class="channel-row-ask">Удалить канал «${name}»?</span>
          <button class="btn btn-danger btn-sm" type="button" data-action="confirm-remove-channel" data-channel-id="${channel.channel_id}">Да</button>
          <button class="btn btn-secondary btn-sm" type="button" data-action="cancel-remove-channel">Нет</button>
        </span>
      </div>
      <div class="channel-row-edit" hidden>
        <textarea class="channel-prompt" rows="3" placeholder="Что извлекать именно из этого канала">${channel.extract_prompt || ''}</textarea>
        <div class="channel-row-fields">
          <label class="channel-row-field">Лимит <input type="number" class="channel-limit" min="1" max="200" value="${channel.limit}"></label>
          <label class="channel-row-field" title="Потолок расхода токенов на этот канал за месяц. 0 — без потолка">Токены <input type="number" class="channel-token-limit" min="0" step="1000" value="${channel.token_limit || 0}"></label>
        </div>
      </div>
    </div>
  `;
}

// Бейдж сценария (15.1, 15.12): «Сводка» / «Комментатор» — одна таблица для
// карточки источника и вкладки «Логи». Классы ЦЕЛИКОМ, как у `checkBadge`:
// склейку `kind-badge-${kind}` свип стилей (test_138) не видит.
export const KIND_BADGE = {
  digest: { label: 'Сводка', cls: 'kind-badge kind-badge-digest' },
  commenter: { label: 'Комментатор', cls: 'kind-badge kind-badge-commenter' },
  interlocutor: { label: 'Собеседник', cls: 'kind-badge kind-badge-interlocutor' },
};

// Типы с настройками ответов (`commenter_settings`): Комментатор и Собеседник.
export function isWriterKind(kind) {
  return kind === 'commenter' || kind === 'interlocutor';
}

export function scenarioBadge(kind) {
  const badge = KIND_BADGE[kind || 'digest'] || { label: kind, cls: 'kind-badge' };
  return html`<span class="${badge.cls}">${badge.label}</span>`;
}

// Детали записи журнала со ссылками (15.12). Ссылки достаёт СЕРВЕР строгим
// шаблоном `https://t.me/...` (`log_links`, app/api/journal.py) и отдаёт полем
// `links`; здесь в ссылку превращаются только эти строки, и лишь со схемой
// https — второй рубеж на случай ошибки сервера. Остальной текст деталей —
// экранированный текст: `javascript:` в нём ссылкой не станет никогда.
const LINK_TITLES = { post: 'Открыть пост', comment: 'Открыть комментарий' };

export function linkifyDetails(details, links) {
  let parts = [String(details || '')];
  // Длинные первыми: ссылка на пост — начало ссылки на комментарий к нему,
  // и в обратном порядке хвост `?comment=…` остался бы текстом.
  const ordered = [...(links || [])].sort(
    (a, b) => String((b || {}).url || '').length - String((a || {}).url || '').length);
  for (const link of ordered) {
    const url = String((link || {}).url || '');
    if (!/^https:\/\/[^\s"'<>]+$/.test(url)) continue;
    parts = parts.flatMap(part => typeof part !== 'string'
      ? [part]
      : part.split(url).flatMap((text, i) => (i ? [{ url, kind: link.kind }, text] : [text])));
  }
  return parts.map(part => (typeof part === 'string'
    ? html`${part}`
    : html`<a href="${part.url}" target="_blank" rel="noopener noreferrer" title="${LINK_TITLES[part.kind] || 'Открыть'}">${part.url}</a>`)).join('');
}

// --------------------------------------------------------------------------
// Комментатор (15.11): поля источника, строка канала, журнал, карточка
// --------------------------------------------------------------------------
//
// Чистые функции без DOM: их исполняет node в test_180. Поиск подстроки по
// исходнику подтверждал бы, что текст где-то написан, а не что человек его
// увидит в нужном состоянии формы (урок 13.7).

const MODE_LABELS = { auto: 'Авто', approve: 'С подтверждением' };
const PROVIDER_NAMES = { openrouter: 'OpenRouter', ollama: 'Ollama Cloud' };
const COMMENT_KIND_LABELS = { comment: 'комментарий', reply: 'ответ', chat: 'ответ в группе' };
const COMMENT_STATUS_LABELS = {
  skipped: 'пропущен',
  awaiting: 'ждёт подтверждения',
  sent: 'отправлен',
  replaced: 'заменён',
  not_replaced: 'не заменён',
  rejected: 'отклонён',
  error: 'ошибка',
  expired: 'устарел',
};
// Классы — целыми именами (test_138): по склейке свип не видит, кто их носит.
const COMMENT_STATUS_TONES = {
  skipped: 'u-c-mute',
  awaiting: 'u-c-accent-orange',
  sent: 'u-c-accent-green-deep',
  replaced: 'u-c-accent-green-deep',
  not_replaced: 'u-c-accent-red',
  rejected: 'u-c-mute',
  error: 'u-c-accent-red',
  expired: 'u-c-mute',
};

// Чей текст ушёл (15.28) — подписи разбора ошибок модели.
const FINAL_SOURCE_LABELS = {
  model: 'черновик модели',
  edited: 'правка моделью',
  owner: 'ваш текст',
};

// «Правленая» строка (15.30): правку принимали или ушёл не черновик модели.
function isEdited(e) {
  return (Number(e.edits_count) || 0) > 0 || e.final_source === 'edited' || e.final_source === 'owner';
}

const TEXTAREA_CLS = 'u-w-full u-bd-1-solid-hairline u-rad-xs u-p-sm-md u-ff-inherit u-fs-body-sm u-lh-1_5 u-rs-vertical';

// Поле с ✏️: показывает текущий текст (или умолчание) только для чтения,
// карандаш снимает `readonly`, сохраняется вместе с формой. Умолчание —
// текстом поля, а не плейсхолдером: серую подсказку человек не прочтёт как
// «вот что действует сейчас».
function pencilField(name, label, value, hint, rows) {
  return html`
    <div class="form-group">
      <div class="u-d-flex u-items-center u-gap-sm u-mb-xs">
        <span class="u-fs-caption u-fw-500 u-c-ink">${label}</span>
        <button class="btn btn-secondary btn-icon-sm" type="button" data-unlock="${name}" title="Изменить текст">✏️</button>
      </div>
      <textarea data-cf="${name}" rows="${rows}" readonly class="${TEXTAREA_CLS}">${value}</textarea>
      <p class="u-fs-caption u-c-body-mid u-mt-xs">${hint}</p>
    </div>
  `;
}

function switchField(name, label, on, off, caption) {
  return html`
    <div class="form-group">
      <div class="u-d-flex u-items-center u-gap-sm">
        <label class="switch u-mb-0">
          <input type="checkbox" data-cf="${name}" ${on ? 'checked' : ''} ${off ? 'disabled' : ''}>
          <span class="slider"></span>
        </label>
        <span class="u-fs-caption u-fw-500 u-c-ink">${label}</span>
      </div>
      ${caption ? raw(html`<p class="u-fs-caption u-c-body-mid u-mt-xs">${caption}</p>`) : ''}
    </div>
  `;
}

// Пресет, с которым совпадают ОБА промпта, или 'custom' — «Свой» (15.25).
// Сравнение без крайних пробелов: сервер хранит промпты обрезанными.
export function presetFor(writer, factcheck, presets) {
  const w = String(writer || '').trim();
  const f = String(factcheck || '').trim();
  const found = (presets || []).find(p => String(p.writer_prompt || '').trim() === w
    && String(p.factcheck_prompt || '').trim() === f);
  return found ? found.id : 'custom';
}

export const CUSTOM_STYLE_HINT = 'Тексты правлены вручную: ни один пресет с ними не совпадает.';

export function styleHint(id, presets) {
  const found = (presets || []).find(p => p.id === id);
  return found ? (found.hint || '') : CUSTOM_STYLE_HINT;
}

// Какой промпт пишет комментарий (15.25): без проверки — промпт автора; с
// проверкой — промпт проверки фактов, но только когда Tavily нашёл источники.
export function writesNowText(factcheckOn) {
  return factcheckOn
    ? 'Сейчас пишет: промпт проверки фактов, если Tavily нашёл источники; иначе — промпт автора'
    : 'Сейчас пишет: промпт автора';
}

// Список «Стиль комментария». Выбор только заполняет оба промпта ниже —
// сохраняет кнопка окна. «Свой» выбрать нельзя: он показывает, что тексты
// правили руками.
function styleField(presets, selected, label = 'Стиль комментария') {
  if (!presets.length) return '';
  const options = presets.map(p => html`<option value="${p.id}" ${p.id === selected ? 'selected' : ''}>${p.name}</option>`).join('');
  return html`
    <div class="form-group">
      <span class="u-fs-caption u-fw-500 u-c-ink">${label}</span>
      <select data-style-preset aria-label="${label}" class="u-mt-xs">
        ${raw(options)}
        <option value="custom" disabled ${selected === 'custom' ? 'selected' : ''}>Свой</option>
      </select>
      <p class="u-fs-caption u-c-body-mid u-mt-xs" data-style-hint>${styleHint(selected, presets)}</p>
      <p class="u-fs-caption u-c-mute u-mt-xs">Выбор заполняет оба промпта ниже; сохраняет кнопка окна.</p>
    </div>
  `;
}

// Соцсети в поиске проверки (15.26): кнопки-переключатели. Нажатая — поиск
// в этой соцсети разрешён; по умолчанию не нажата ни одна. Активны только
// при включённой проверке, как тумблер ссылок. Классы — целыми именами
// (test_138).
function socialField(networks, chosen, off) {
  if (!networks.length) return '';
  const buttons = networks.map((n) => {
    const on = chosen.includes(n.id);
    return html`<button type="button" class="btn btn-sm ${on ? 'btn-primary' : 'btn-secondary'}" data-social="${n.id}" aria-pressed="${on ? 'true' : 'false'}" ${off ? 'disabled' : ''}>${n.name}</button>`;
  }).join('');
  return html`
    <div class="form-group">
      <span class="u-fs-caption u-fw-500 u-c-ink">Соцсети в поиске</span>
      <div class="u-d-flex u-items-center u-gap-xs u-wrap-wrap u-mt-xs" role="group" aria-label="Соцсети в поиске">${raw(buttons)}</div>
      <p class="u-fs-caption u-c-body-mid u-mt-xs">Нажатая кнопка — поиск может брать источники из этой соцсети; по умолчанию соцсети исключены. Ссылки, которые автор сам дал в посте, читаются всегда.</p>
    </div>
  `;
}

// --------------------------------------------------------------------------
// «Фильтр перед ответом» (15.33). Состояние блока держит sources.js; здесь —
// чистые функции: конфиг для формы, подписи и разметка. Классы — целыми
// именами (test_138), всё пользовательское — через html`` (test_02).
// Вкладки — provider-tabs/provider-tab, а не tab-btn: те кнопки ловит
// переключатель разделов в main.js.
// --------------------------------------------------------------------------

const FILTER_FALLBACK = {
  mode: 'none', words: '', type: 'choice', question: '', yes: '', no: '',
  options: [], levels: [], threshold: 7, direction: 'exclude',
};
export const FILTER_MAX_ITEMS = 10;
export const FILTER_TYPES = ['noul', 'choice', 'score'];
const FILTER_TYPE_NAMES = { noul: 'Да/Нет', choice: 'Варианты', score: 'Шкала' };
const FILTER_MODES = [
  { id: 'none', name: 'Без фильтра' },
  { id: 'words', name: 'Стоп-слова' },
  { id: 'model', name: 'Модель d1.2-ultra' },
];
// У Собеседника фильтр обязателен (15.34): слова отбирают, а не отсеивают.
const INTERLOCUTOR_FILTER_MODES = [
  { id: 'keywords', name: 'Ключевые слова' },
  { id: 'model', name: 'Модель d1.2-ultra' },
];
const FILTER_WORDS_HINT = 'Слово ищется как часть текста без учёта регистра. Пишите основу: «ваканси» поймает «вакансия» и «вакансии». Слишком короткая основа ловит лишнее: «курс» сработает на «дискурс».';

// Конфиг для формы — копией: сохранённый, иначе умолчание с сервера, иначе
// «Без фильтра» (старый сервер в окно выкладки конфига не отдаёт).
export function filterConfigOf(settings, defaults, kind = 'commenter') {
  const saved = settings && settings.filter_config;
  const catalog = (defaults && defaults.catalog) || {};
  // Новый Собеседник — его шаблон «Да/Нет» про ИИ (15.34), а не «Без фильтра».
  const fallback = kind === 'interlocutor'
    ? (catalog.filter_templates || {}).interlocutor
    : catalog.filter_default;
  const base = JSON.parse(JSON.stringify(saved || fallback || FILTER_FALLBACK));
  const config = { ...FILTER_FALLBACK, ...base };
  config.options = (config.options || []).map(o => ({
    label: String(o.label || ''), when: String(o.when || ''), marked: Boolean(o.marked),
  }));
  config.levels = (config.levels || []).map(String);
  config.threshold = Number(config.threshold) || 7;
  return config;
}

// 7 → «7», 7.5 → «7,5».
export function formatThreshold(value) {
  return String(Number(value)).replace('.', ',');
}

function percent(p) {
  return `${Math.round(Number(p) * 100)}%`;
}

function quoteList(labels) {
  const quoted = labels.map(l => `«${l}»`);
  if (quoted.length <= 1) return quoted.join('');
  return `${quoted.slice(0, -1).join(', ')} или ${quoted[quoted.length - 1]}`;
}

// Подпись под ползунком: что сделает порог при этом направлении.
export function thresholdCaption(config) {
  const c = config || FILTER_FALLBACK;
  const lead = c.direction === 'include' ? 'Отвечаем' : 'Пропускаем пост';
  const t = Number(c.threshold);
  if (c.type === 'score') return `${lead}, если балл ≥ ${formatThreshold(t)} из 10`;
  if (c.type === 'noul') return `${lead}, если вероятность «да» ≥ ${t * 10}%`;
  const marked = (c.options || []).filter(o => o.marked && o.label).map(o => o.label);
  if (!marked.length) {
    return `Отметьте хотя бы один вариант «${c.direction === 'include' ? 'Отвечать' : 'Пропускать'}»`;
  }
  return `${lead}, если ${quoteList(marked)} ≥ ${t * 10}%`;
}

function filterHint(text) {
  return text ? html`<p class="u-fs-caption u-c-body-mid u-mt-xs">${text}</p>` : '';
}

function filterTabs(items, current, attr, label, scope, controls) {
  const buttons = items.map(([id, name]) => {
    const on = id === current;
    return html`<button type="button" role="tab" class="provider-tab" id="ff-${scope}-${attr}-${id}" data-filter-${raw(attr)}="${id}" aria-selected="${on ? 'true' : 'false'}" aria-controls="${controls}" tabindex="${on ? '0' : '-1'}">${name}</button>`;
  }).join('');
  return html`<div class="provider-tabs" role="tablist" aria-label="${label}">${raw(buttons)}</div>`;
}

function optionRow(option, index, config) {
  const mark = config.direction === 'include' ? 'Отвечать' : 'Пропускать';
  const n = index + 1;
  return html`
    <div class="u-d-flex u-items-center u-gap-sm u-mt-xs u-wrap-wrap" data-filter-row="${index}">
      <input type="text" class="u-flex-1 u-minw-0" data-filter-option="label" data-index="${index}" value="${option.label}" maxlength="100" placeholder="Вариант" aria-label="Вариант ${n}: как показывать">
      <span class="u-c-mute" aria-hidden="true">→</span>
      <input type="text" class="u-flex-1_5 u-minw-0" data-filter-option="when" data-index="${index}" value="${option.when}" maxlength="500" placeholder="Когда выбирать" aria-label="Вариант ${n}: когда выбирать">
      <label class="u-d-flex u-items-center u-gap-xs u-mb-0 u-ws-nowrap u-fs-caption">
        <input type="checkbox" data-filter-option="marked" data-index="${index}" ${option.marked ? 'checked' : ''}>
        ${mark}
      </label>
      <button type="button" class="btn btn-secondary btn-icon-sm" data-filter-remove="option" data-index="${index}" title="Убрать вариант" aria-label="Убрать вариант ${n}">✕</button>
    </div>
  `;
}

function levelRow(level, index, count) {
  const n = index + 1;
  let where = '';
  if (index === 0) where = ' (низший)';
  else if (index === count - 1) where = ' (высший)';
  return html`
    <div class="u-d-flex u-items-center u-gap-sm u-mt-xs" data-filter-row="${index}">
      <span class="u-fs-caption u-c-mute u-fvn-tabular-nums" aria-hidden="true">${n}</span>
      <input type="text" class="u-flex-1 u-minw-0" data-filter-level data-index="${index}" value="${level}" maxlength="500" placeholder="Уровень" aria-label="Уровень ${n}${where}">
      <button type="button" class="btn btn-secondary btn-icon-sm" data-filter-remove="level" data-index="${index}" title="Убрать уровень" aria-label="Убрать уровень ${n}">✕</button>
    </div>
  `;
}

function typeFields(config, hints) {
  if (config.type === 'noul') {
    return html`
      <div class="form-row">
        <div class="form-group">
          <span class="u-fs-caption u-fw-500 u-c-ink">Да, когда…</span>
          <input type="text" class="u-mt-xs" data-filter-field="yes" value="${config.yes}" maxlength="500" placeholder="Необязательно" aria-label="Да, когда">
        </div>
        <div class="form-group">
          <span class="u-fs-caption u-fw-500 u-c-ink">Нет, когда…</span>
          <input type="text" class="u-mt-xs" data-filter-field="no" value="${config.no}" maxlength="500" placeholder="Необязательно" aria-label="Нет, когда">
        </div>
      </div>
      ${raw(filterHint(hints.filter_noul))}
    `;
  }
  if (config.type === 'choice') {
    const rows = config.options.map((o, i) => optionRow(o, i, config)).join('');
    const full = config.options.length >= FILTER_MAX_ITEMS;
    return html`
      <div class="form-group">
        <span class="u-fs-caption u-fw-500 u-c-ink">Варианты: как показывать → когда выбирать</span>
        <div role="group" aria-label="Варианты">${raw(rows)}</div>
        <button type="button" class="btn btn-secondary btn-sm u-mt-xs" data-filter-add="option" ${full ? 'disabled' : ''}>+ Добавить вариант</button>
        ${raw(filterHint(hints.filter_choice))}
      </div>
    `;
  }
  const rows = config.levels.map((l, i) => levelRow(l, i, config.levels.length)).join('');
  const full = config.levels.length >= FILTER_MAX_ITEMS;
  return html`
    <div class="form-group">
      <span class="u-fs-caption u-fw-500 u-c-ink">Уровни — от низшего к высшему</span>
      <div role="group" aria-label="Уровни шкалы">${raw(rows)}</div>
      <button type="button" class="btn btn-secondary btn-sm u-mt-xs" data-filter-add="level" ${full ? 'disabled' : ''}>+ Добавить уровень</button>
      ${raw(filterHint(hints.filter_score))}
    </div>
  `;
}

// Итог «Проверить на примере»: ответ модели, вероятности, порог и что будет.
export function filterResultMarkup(result, config, kind = 'commenter') {
  if (!result) return '';
  const c = config || FILTER_FALLBACK;
  const chat = kind === 'interlocutor';
  if (result.passed === null || result.passed === undefined) {
    return html`
      <p class="u-fs-caption u-fw-500 u-c-accent-red u-m-0">Модель не ответила: ${result.reason || 'нет ответа'}</p>
      <p class="u-fs-caption u-c-body-mid u-mt-xs">${chat
    ? 'Собеседник тогда молчит: ответа не будет, в журнале — пометка.'
    : 'В Комментаторе этот шаг тогда пропускается: комментарий пишется.'}</p>
    `;
  }
  let answer;
  if (result.kind === 'score') {
    const score = formatThreshold(Math.round(Number(result.score) * 10) / 10);
    answer = `Балл: ${score} из 10${result.label ? ` («${result.label}»)` : ''}`;
  } else if (result.kind === 'noul') {
    answer = `Вероятность «да»: ${percent(result.probability)}`;
  } else {
    answer = `Ответ модели: «${result.label}» — ${percent(result.probability)}`;
  }
  const probs = Object.entries(result.probabilities || {})
    .sort((a, b) => b[1] - a[1])
    .map(([label, p]) => html`<li>${label} — ${percent(p)}</li>`).join('');
  const met = result.threshold_met ? 'пройден' : 'не пройден';
  let outcome = result.passed ? 'дальше, комментарий пишется' : 'пропуск, комментария не будет';
  if (chat) outcome = result.passed ? 'отвечаем, ответ пишется' : 'молчим, ответа не будет';
  const tone = result.passed ? 'u-c-accent-green-deep' : 'u-c-accent-orange';
  return html`
    <p class="u-fs-caption u-fw-500 u-c-ink u-m-0">${answer}</p>
    ${probs ? raw(html`<ul class="u-fs-caption u-c-body-mid u-mt-xs u-mb-0">${raw(probs)}</ul>`) : ''}
    <p class="u-fs-caption u-c-body-mid u-mt-xs">Порог ${formatThreshold(c.threshold)} ${met}. ${result.reason || ''}</p>
    <p class="u-fs-caption u-fw-500 ${tone} u-mt-xs" data-filter-outcome>Итог: ${outcome}</p>
  `;
}

function filterJsonMarkup(st) {
  const text = st.preview || (st.error ? '' : 'Загрузка…');
  const what = st.kind === 'interlocutor' ? 'сообщения — пример с контекстом' : 'поста — пример текста';
  return html`
    <p class="u-fs-caption u-c-body-mid u-m-0">Только просмотр: так уйдёт запрос к модели. Вместо ${what}.</p>
    ${st.error ? raw(html`<p class="u-fs-caption u-c-accent-red u-mt-xs" data-filter-error>${st.error}</p>`) : ''}
    <textarea readonly rows="14" class="${TEXTAREA_CLS} u-ff-monospace u-mt-xs" data-filter-json aria-label="Запрос к модели в JSON">${text}</textarea>
    <button type="button" class="btn btn-secondary btn-sm u-mt-xs" data-filter-copy ${st.preview ? '' : 'disabled'}>Копировать</button>
  `;
}

function filterFormMarkup(st, c, d, scope) {
  const hints = d.hints || {};
  const can = d.availability || {};
  const t = Number(c.threshold);
  const testOk = Boolean(can.precheck && can.precheck.ok);
  const include = c.direction === 'include';
  return html`
    <div class="form-group">
      <label for="ff-${scope}-question" class="u-fs-caption u-fw-500 u-c-ink">Вопрос модели</label>
      <textarea id="ff-${scope}-question" rows="2" maxlength="2000" class="${TEXTAREA_CLS} u-mt-xs" data-filter-field="question" placeholder="Например: это реклама товара или услуги?">${c.question}</textarea>
      ${raw(filterHint(hints.filter_question))}
    </div>
    ${raw(typeFields(c, hints))}
    <div class="form-group">
      <span class="u-fs-caption u-fw-500 u-c-ink" id="ff-${scope}-direction">Что делает фильтр</span>
      <div class="u-d-flex u-items-center u-gap-lg u-mt-xs u-wrap-wrap" role="radiogroup" aria-labelledby="ff-${scope}-direction">
        <label class="u-d-flex u-items-center u-gap-xs u-mb-0"><input type="radio" name="ff-${scope}-direction" data-filter-direction value="exclude" ${include ? '' : 'checked'}> Отсеивает</label>
        <label class="u-d-flex u-items-center u-gap-xs u-mb-0"><input type="radio" name="ff-${scope}-direction" data-filter-direction value="include" ${include ? 'checked' : ''}> Отбирает</label>
      </div>
      ${raw(filterHint(hints.filter_direction))}
    </div>
    <div class="form-group">
      <label for="ff-${scope}-threshold" class="u-fs-caption u-fw-500 u-c-ink">Порог: <span data-filter-threshold-value>${formatThreshold(t)}</span></label>
      <input type="range" id="ff-${scope}-threshold" class="u-w-full u-mt-xs" min="1" max="10" step="0.5" value="${t}" data-filter-field="threshold" aria-valuetext="${formatThreshold(t)}">
      <p class="u-fs-caption u-fw-500 u-c-ink u-mt-xs" data-filter-caption>${thresholdCaption(c)}</p>
      <p class="u-fs-caption u-c-mute u-mt-xs">Для «Да/Нет» и «Вариантов» порог — вероятность: 7,5 = 75%. Для «Шкалы» — балл, приведённый к 0–10.</p>
    </div>
    <div class="form-group">
      <span class="u-fs-caption u-fw-500 u-c-ink">Проверить на примере</span>
      ${raw(sampleFields(st, scope))}
      <button type="button" class="btn btn-secondary btn-sm u-mt-xs" data-filter-test ${st.testing || !testOk ? 'disabled' : ''}>${st.testing ? 'Проверяем…' : 'Проверить на примере'}</button>
      ${testOk ? '' : raw(html`<p class="u-fs-caption u-c-accent-orange u-mt-xs">${(can.precheck && can.precheck.hint) || ''}</p>`)}
      ${st.error ? raw(html`<p class="u-fs-caption u-c-accent-red u-mt-xs" data-filter-error>${st.error}</p>`) : ''}
      <div class="u-mt-xs" data-filter-result aria-live="polite">${raw(filterResultMarkup(st.result, c, st.kind))}</div>
    </div>
  `;
}

// Поля примера: у Комментатора — текст поста; у Собеседника (15.38) —
// сообщение и беседа перед ним, по строке на сообщение (можно пусто).
function sampleFields(st, scope) {
  if (st.kind !== 'interlocutor') {
    return html`<textarea id="ff-${scope}-sample" rows="3" class="${TEXTAREA_CLS} u-mt-xs" data-filter-sample aria-label="Текст поста" placeholder="Вставьте текст поста">${st.sample || ''}</textarea>`;
  }
  return html`
    <label for="ff-${scope}-sample" class="u-fs-caption u-c-body-mid u-mt-xs">Сообщение</label>
    <textarea id="ff-${scope}-sample" rows="2" class="${TEXTAREA_CLS} u-mt-xs" data-filter-sample placeholder="Подскажите, как в n8n настроить агента с памятью?">${st.sample || ''}</textarea>
    <label for="ff-${scope}-context" class="u-fs-caption u-c-body-mid u-mt-xs">Контекст (по строке на сообщение, можно пусто)</label>
    <textarea id="ff-${scope}-context" rows="3" class="${TEXTAREA_CLS} u-mt-xs" data-filter-context placeholder="Аня: Кто-нибудь связывал Telegram с CRM?">${st.context || ''}</textarea>
  `;
}

function filterModelMarkup(st, c, d, scope) {
  const panel = `ff-${scope}-panel`;
  const view = st.view === 'json' ? 'json' : 'form';
  const types = FILTER_TYPES.map(id => [id, FILTER_TYPE_NAMES[id]]);
  const views = [['form', 'Форма'], ['json', '{ } JSON']];
  const typeTabs = filterTabs(types, c.type, 'type', 'Тип вопроса', scope, panel);
  const viewTabs = filterTabs(views, view, 'view', 'Вид конструктора', scope, panel);
  return html`
    <div class="form-group">
      <span class="u-fs-caption u-fw-500 u-c-ink">Тип вопроса</span>
      <div class="u-d-flex u-items-center u-gap-sm u-mt-xs u-wrap-wrap u-justify-space-between">
        ${raw(typeTabs)}
        ${raw(viewTabs)}
      </div>
      ${raw(filterHint((d.hints || {}).filter_types))}
    </div>
    <div id="${panel}" role="tabpanel" aria-labelledby="ff-${scope}-type-${c.type}">
      ${raw(view === 'json' ? filterJsonMarkup(st) : filterFormMarkup(st, c, d, scope))}
    </div>
  `;
}

// Блок фильтра целиком. `state` — { config, view, preview, sample, result,
// testing, error }; sources.js перерисовывает им блок после смены режима,
// вкладки, направления и строк.
export function filterBlockMarkup(state, defaults, scope = 'add') {
  const st = state || {};
  const d = defaults || {};
  const chat = st.kind === 'interlocutor';
  const c = st.config || filterConfigOf(null, d, st.kind);
  // У Собеседника свои подсказки слов: они отбирают, а не отсеивают.
  const hints = chat ? ((d.interlocutor || {}).hints || {}) : (d.hints || {});
  const can = d.availability || {};
  const modelOk = Boolean(can.precheck && can.precheck.ok);
  const modes = (chat ? INTERLOCUTOR_FILTER_MODES : FILTER_MODES).map((m) => {
    const off = m.id === 'model' && !modelOk && c.mode !== 'model';
    return html`
      <label class="u-d-flex u-items-center u-gap-xs u-mb-0">
        <input type="radio" name="ff-${scope}-mode" data-filter-mode value="${m.id}" ${c.mode === m.id ? 'checked' : ''} ${off ? 'disabled' : ''}>
        ${m.name}
      </label>`;
  }).join('');
  const model = c.mode === 'model';
  const wordsHint = model
    ? (hints.filter_words_model || `Необязательно. Бесплатный предфильтр: срабатывает первым, до модели. ${FILTER_WORDS_HINT}`)
    : (hints.filter_words || FILTER_WORDS_HINT);
  const name = chat ? 'Ключевые слова' : 'Стоп-слова';
  const words = c.mode === 'none' ? '' : html`
    <div class="form-group">
      <label for="ff-${scope}-words" class="u-fs-caption u-fw-500 u-c-ink">${model ? `${name} (необязательно)` : name}</label>
      <input type="text" id="ff-${scope}-words" class="u-mt-xs" data-filter-field="words" value="${c.words}" maxlength="4000" placeholder="${chat ? 'n8n, нейросет, промпт' : 'ваканси, розыгрыш, казино'}" spellcheck="false">
      <p class="u-fs-caption u-c-body-mid u-mt-xs">Через запятую. ${wordsHint}</p>
    </div>
  `;
  return html`
    <div class="form-group">
      <span class="u-fs-caption u-fw-500 u-c-ink" id="ff-${scope}-title">Фильтр перед ответом</span>
      <div class="u-d-flex u-items-center u-gap-lg u-mt-xs u-wrap-wrap" role="radiogroup" aria-labelledby="ff-${scope}-title">${raw(modes)}</div>
      ${modelOk ? '' : raw(html`<p class="u-fs-caption u-c-accent-orange u-mt-xs">${(can.precheck && can.precheck.hint) || ''}</p>`)}
    </div>
    ${raw(words)}
    ${model ? raw(filterModelMarkup(st, c, d, scope)) : ''}
  `;
}

function numberOr(value, fallback) {
  return Number.isFinite(value) ? value : fallback;
}

// Поля Комментатора — для формы создания (`settings` = null) и для окна
// источника. `scope` различает id списка моделей: форма и окно могут быть в
// документе одновременно. `kind` — 'interlocutor' (15.38): та же строка
// настроек, свои фильтр, контекст, лимиты и пресеты; ответов на ответы нет.
export function commenterFieldsMarkup(settings, defaults, scope = 'add', kind = 'commenter') {
  const s = settings || {};
  const base = defaults || {};
  const chat = kind === 'interlocutor';
  const own = base.interlocutor || {};
  // Умолчания и подсказки Собеседника поверх общих: промпты и пресеты у него
  // свои — он отвечает человеку, а не комментирует пост.
  const d = chat
    ? { ...base, writer_prompt: own.writer_prompt || '', factcheck_prompt: own.factcheck_prompt || '' }
    : base;
  const hints = chat ? { ...(base.hints || {}), ...(own.hints || {}) } : (base.hints || {});
  const can = d.availability || {};
  const approveOk = Boolean(can.approve && can.approve.ok);
  // Без бота по умолчанию — «Авто»: выбранный недоступный режим не сохранить.
  // Сохранённое «С подтверждением» остаётся выбранным и доступным: молча
  // переключить его на «Авто» значит начать публиковать без спроса.
  const mode = s.mode || (approveOk ? 'approve' : 'auto');
  const approveOff = !approveOk && mode !== 'approve';
  // Проверка фактов (15.22): без ключа Tavily тумблер не включить — но
  // сохранённую включённой можно выключить. Ссылки — только при проверке.
  const factcheckOk = Boolean(can.factcheck && can.factcheck.ok);
  const factcheckOn = Boolean(s.factcheck_enabled);
  const r = d.factcheck_max_claims_range || {};
  const range = [numberOr(r.min, 1), numberOr(r.max, 5)];
  const listId = `cf-${scope}-models`;
  // Стиль (15.25): пресет — пара текстов для двух промптов; список показывает
  // тот, с которым совпадают оба поля, иначе «Свой».
  const catalog = d.catalog || {};
  const presets = (chat ? catalog.interlocutor_presets : catalog.presets) || [];
  const writerText = s.writer_prompt || d.writer_prompt || '';
  const factcheckText = s.factcheck_prompt || d.factcheck_prompt || '';
  // Модель источника хранится с провайдером, для которого выбрана (15.14):
  // у другого провайдера работает модель кабинета, и форма об этом говорит.
  const modelFor = s.writer_model ? (s.writer_provider || '') : '';
  const modelMismatch = Boolean(modelFor && d.active_provider && modelFor !== d.active_provider);
  // Фильтр перед ответом (15.33) — в начале формы. Блок дальше
  // перерисовывает sources.js; первое состояние — конфиг источника.
  const filter = filterBlockMarkup({ config: filterConfigOf(s, d, kind), kind }, d, scope);
  const what = chat ? 'ответ' : 'комментарий';
  return html`
    <div data-filter-block>${raw(filter)}</div>
    ${chat ? raw(chatFields(s, own, hints)) : ''}
    <div class="form-group">
      <span class="u-fs-caption u-fw-500 u-c-ink">Режим</span>
      <div class="u-d-flex u-items-center u-gap-lg u-mt-xs u-wrap-wrap">
        <label class="u-d-flex u-items-center u-gap-xs u-mb-0">
          <input type="radio" name="cf-${scope}-mode" data-cf="mode" value="auto" ${mode === 'auto' ? 'checked' : ''}>
          Авто
        </label>
        <label class="u-d-flex u-items-center u-gap-xs u-mb-0">
          <input type="radio" name="cf-${scope}-mode" data-cf="mode" value="approve" ${mode === 'approve' ? 'checked' : ''} ${approveOff ? 'disabled' : ''}>
          С подтверждением
        </label>
      </div>
      <p class="u-fs-caption u-c-body-mid u-mt-xs">Авто — ${what} уходит сам. С подтверждением — бот присылает текст с кнопками, и он уходит только после «Отправить».</p>
      ${approveOk ? '' : raw(html`<p class="u-fs-caption u-c-accent-orange u-mt-xs">${(can.approve && can.approve.hint) || ''}</p>`)}
    </div>
    <div class="form-group">
      <span class="u-fs-caption u-fw-500 u-c-ink">Модель автора</span>${modelFor ? raw(html` <span class="u-fs-caption u-c-body-mid" data-model-provider>· ${PROVIDER_NAMES[modelFor] || modelFor}</span>`) : ''}
      <input type="text" data-cf="writer_model" data-saved="${s.writer_model || ''}" list="${listId}" value="${s.writer_model || ''}" placeholder="Пусто — модель кабинета" spellcheck="false" class="u-mt-xs">
      <datalist id="${listId}" data-models data-provider="${d.active_provider || ''}"></datalist>
      ${modelMismatch ? raw(html`<p class="u-fs-caption u-c-accent-orange u-mt-xs">Активен другой провайдер — будет использована модель кабинета.</p>`) : ''}
      <p class="u-fs-caption u-c-body-mid u-mt-xs">${hints.writer_model || 'Пусто — модель кабинета.'} Список — модели активного провайдера, начните вводить для поиска; ID можно вписать вручную.</p>
    </div>
    <div class="form-row">
      <div class="form-group">
        <span class="u-fs-caption u-fw-500 u-c-ink">Суточный лимит</span>
        <input type="number" data-cf="daily_limit" min="1" step="1" value="${numberOr(s.daily_limit, numberOr(d.daily_limit, 20))}" class="u-mt-xs">
        <p class="u-fs-caption u-c-mute u-mt-xs">${hints.daily_limit || ''}</p>
      </div>
      <div class="form-group">
        <span class="u-fs-caption u-fw-500 u-c-ink">Задержка, секунд</span>
        <div class="u-d-flex u-items-center u-gap-sm u-mt-xs">
          <label class="u-d-flex u-items-center u-gap-xs u-mb-0">от <input type="number" data-cf="delay_min_seconds" min="0" step="1" value="${numberOr(s.delay_min_seconds, numberOr(d.delay_min_seconds, 2))}"></label>
          <label class="u-d-flex u-items-center u-gap-xs u-mb-0">до <input type="number" data-cf="delay_max_seconds" min="0" step="1" value="${numberOr(s.delay_max_seconds, numberOr(d.delay_max_seconds, 8))}"></label>
        </div>
        <p class="u-fs-caption u-c-body-mid u-mt-xs">${hints.delay || ''}</p>
      </div>
    </div>
    ${chat ? '' : raw(html`
    ${raw(switchField('replies_enabled', 'Отвечать на ответы', Boolean(s.replies_enabled), false, ''))}
    ${raw(pencilField('replies_prompt', 'Промпт ответов', s.replies_prompt || d.replies_prompt || '', hints.replies_prompt || '', 4))}`)}
    ${raw(switchField('factcheck_enabled', 'Проверка фактов в интернете', factcheckOn, !factcheckOk && !factcheckOn,
      chat
        ? 'Перед ответом модель выделяет утверждения сообщения, Tavily ищет по ним источники, и ответ пишется с учётом найденного. Вердикты видны в боте и журнале.'
        : 'Перед комментарием модель выделяет утверждения поста, Tavily ищет по ним источники, и комментарий пишется с учётом найденного. Вердикты видны в боте и журнале.'))}
    ${factcheckOk ? '' : raw(html`<p class="u-fs-caption u-c-accent-orange u-m-0-0-md-0" data-factcheck-hint>${(can.factcheck && can.factcheck.hint) || ''}</p>`)}
    ${raw(switchField('factcheck_links', chat ? 'Ссылки на источники в ответе' : 'Ссылки на источники в комментарии', factcheckOn && Boolean(s.factcheck_links), !factcheckOn, hints.factcheck_links || ''))}
    ${raw(socialField((d.catalog && d.catalog.social_networks) || [], s.factcheck_social || [], !factcheckOn))}
    <div class="form-group">
      <span class="u-fs-caption u-fw-500 u-c-ink">Сколько утверждений проверять</span>
      <input type="number" data-cf="factcheck_max_claims" min="${range[0]}" max="${range[1]}" step="1" value="${numberOr(s.factcheck_max_claims, numberOr(d.factcheck_max_claims, 3))}" class="u-mt-xs">
      <p class="u-fs-caption u-c-mute u-mt-xs">От ${range[0]} до ${range[1]}: каждое — поиск Tavily (1 кредит).</p>
    </div>
    ${raw(styleField(presets, presetFor(writerText, factcheckText, presets), chat ? 'Стиль ответа' : 'Стиль комментария'))}
    ${raw(pencilField('writer_prompt', 'Промпт автора', writerText, hints.writer_prompt || '', 6))}
    ${raw(pencilField('factcheck_prompt', 'Промпт проверки фактов', factcheckText, hints.factcheck_prompt || '', 5))}
    <p class="u-fs-caption u-fw-500 u-c-ink u-m-0-0-md-0" data-writes-now>${writesNowText(factcheckOn)}</p>
  `;
}

// Свои поля Собеседника (15.38): контекст и паузы. Умолчания — с сервера
// (`defaults.interlocutor`), как у колонок ревизии 0034.
function chatFields(s, own, hints) {
  const range = own.context_messages_range || {};
  const max = numberOr(range.max, 20);
  return html`
    <div class="form-group">
      <span class="u-fs-caption u-fw-500 u-c-ink">Сколько сообщений контекста</span>
      <input type="number" data-cf="context_messages" min="${numberOr(range.min, 0)}" max="${max}" step="1" value="${numberOr(s.context_messages, numberOr(own.context_messages, 5))}" class="u-mt-xs" aria-label="Сколько сообщений контекста">
      <p class="u-fs-caption u-c-body-mid u-mt-xs">${hints.context_messages || ''} От 0 до ${max}.</p>
    </div>
    <div class="form-row">
      <div class="form-group">
        <span class="u-fs-caption u-fw-500 u-c-ink">В одном чате — не чаще 1 ответа в, минут</span>
        <input type="number" data-cf="chat_cooldown_minutes" min="0" step="1" value="${numberOr(s.chat_cooldown_minutes, numberOr(own.chat_cooldown_minutes, 10))}" class="u-mt-xs" aria-label="Пауза чата, минут">
      </div>
      <div class="form-group">
        <span class="u-fs-caption u-fw-500 u-c-ink">Одному человеку — не чаще 1 ответа в, часов</span>
        <input type="number" data-cf="person_cooldown_hours" min="0" step="1" value="${numberOr(s.person_cooldown_hours, numberOr(own.person_cooldown_hours, 24))}" class="u-mt-xs" aria-label="Пауза человека, часов">
      </div>
    </div>
    <p class="u-fs-caption u-c-body-mid u-m-0-0-md-0">${hints.cooldowns || ''} 0 — без паузы.</p>
  `;
}

// Состояние канала Комментатора словами. Канал включает только проверка
// (15.6), поэтому причина видна текстом строки, а не одной всплывающей
// подсказкой у точки: «почему канал выключен» — первый вопрос человека.
export function commenterCheckText(channel, kind = 'commenter') {
  const c = channel || {};
  const [what, What] = kind === 'interlocutor' ? ['группа', 'Группа'] : ['канал', 'Канал'];
  const on = kind === 'interlocutor' ? 'включена' : 'включён';
  const off = kind === 'interlocutor' ? 'выключена' : 'выключен';
  if (c.is_active) return `Проверка пройдена — ${what} ${on}`;
  if (!c.check_status) return `Ждёт проверки — до неё ${what} ${off}`;
  if (c.check_status === 'ok') return `Проверка пройдена, ${what} ${off}`;
  return `${What} ${off}: ${checkBadge(c).title}`;
}

// Строка канала Комментатора: у него нет лимита, промпта извлечения и
// потолка токенов — есть способ публикации и текст заготовки.
export function commenterChannelRowMarkup(channel, kind = 'commenter') {
  const name = channel.chat_title || channel.chat_target;
  const link = checkBadge(channel);
  const way = channel.publish_way === 'placeholder' ? 'placeholder' : 'ready';
  // У группы Собеседника (15.38) нет способа публикации: ответ — reply в
  // самой группе, заготовки не бывает.
  const chat = kind === 'interlocutor';
  return html`
    <div class="card channel-row" data-channel-row="${channel.channel_id}">
      <div class="channel-row-head">
        <span class="check-dot ${link.cls}" title="${link.title}">${link.mark}</span>
        <b class="channel-row-name" title="${channel.chat_target}">${name}</b>
        <span class="channel-row-actions">
          <button class="btn btn-danger btn-icon-sm" type="button" data-action="remove-channel" data-channel-id="${channel.channel_id}" title="${chat ? 'Убрать группу из источника' : 'Убрать канал из источника'}">🗑</button>
        </span>
        <span class="channel-row-confirm" hidden>
          <span class="channel-row-ask">Удалить ${chat ? 'группу' : 'канал'} «${name}»?</span>
          <button class="btn btn-danger btn-sm" type="button" data-action="confirm-remove-channel" data-channel-id="${channel.channel_id}">Да</button>
          <button class="btn btn-secondary btn-sm" type="button" data-action="cancel-remove-channel">Нет</button>
        </span>
      </div>
      <div class="u-fs-caption u-c-body-mid u-mt-xs" data-check-text>${commenterCheckText(channel, kind)}</div>
      ${chat ? '' : raw(html`
      <div class="channel-row-edit">
        <div class="channel-row-fields">
          <label class="channel-row-field">Способ публикации
            <select data-publish-way>
              <option value="ready" ${way === 'ready' ? 'selected' : ''}>Сразу готовый</option>
              <option value="placeholder" ${way === 'placeholder' ? 'selected' : ''}>Заготовка → правка</option>
            </select>
          </label>
        </div>
        <label class="channel-row-field u-mt-sm">Текст заготовки — обязателен для «Заготовка → правка»</label>
        <textarea data-placeholder-text rows="2" placeholder="Короткая реплика: встаёт первой, пока пишется настоящий комментарий">${channel.placeholder_text || ''}</textarea>
      </div>`)}
    </div>
  `;
}

// Ссылка кликабельна, только если ведёт в Telegram: адрес пишет воркер, но
// журнал читает и n8n, и строка, пришедшая не из t.me, ссылкой не станет.
function telegramUrl(url) {
  return typeof url === 'string' && url.startsWith('https://t.me/') ? url : '';
}

function formatDateTime(value) {
  if (!value) return '';
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleString('ru-RU', {
    day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit',
  });
}

function formatSeconds(ms) {
  return `${(ms / 1000).toFixed(1).replace('.', ',')} с`;
}

// Адрес источника проверки фактов: только http(s). Его кладёт воркер из
// пакета Tavily, но журнал читает и n8n — `javascript:` ссылкой не станет.
function webUrl(url) {
  return typeof url === 'string' && /^https?:\/\//i.test(url) ? url : '';
}

// Блок «Проверка фактов» строки журнала (15.21): ✅/❌/⚠️/❔ по утверждению,
// пояснение и ссылки на источники; сбой — причина. Как в боте владельца.
export function factcheckMarkup(fc) {
  if (!fc || typeof fc !== 'object') return '';
  if (!fc.ok) {
    return raw(html`<div class="u-fs-caption u-c-body u-mt-xs u-ws-pre-wrap u-wb-break-word" data-factcheck="failed"><span class="u-c-mute">Проверка фактов не выполнена:</span> ${fc.reason || ''}</div>`);
  }
  const items = Array.isArray(fc.items) ? fc.items : [];
  if (!items.length) {
    return raw(html`<div class="u-fs-caption u-c-body u-mt-xs u-ws-pre-wrap u-wb-break-word" data-factcheck="empty"><span class="u-c-mute">Проверка фактов:</span> проверяемых утверждений в посте нет</div>`);
  }
  const rows = items.map((item) => {
    const links = (Array.isArray(item.sources) ? item.sources : [])
      .filter((source) => webUrl(source.url))
      .map((source) => html`<a href="${webUrl(source.url)}" target="_blank" rel="noopener noreferrer" title="${source.title || ''}">[${source.n}]</a>`)
      .join(' ');
    const note = item.note ? ` — ${item.note}` : '';
    return html`<div title="${item.word || ''}">${item.icon || '❔'} ${item.claim || ''}${note} ${raw(links)}</div>`;
  }).join('');
  return raw(html`<div class="u-fs-caption u-c-body u-mt-xs u-ws-pre-wrap u-wb-break-word" data-factcheck="ok"><span class="u-c-mute">Проверка фактов:</span>${raw(rows)}</div>`);
}

// Строка журнала Комментатора в окне источника.
export function commentLogRowMarkup(entry) {
  const e = entry || {};
  const status = COMMENT_STATUS_LABELS[e.status] || e.status || '';
  const tone = COMMENT_STATUS_TONES[e.status] || 'u-c-body';
  const postUrl = telegramUrl(e.post_url);
  const commentUrl = telegramUrl(e.comment_url);
  const verdict = e.precheck_verdict
    ? `${e.precheck_verdict}${Number.isFinite(e.precheck_probability) ? ` (${Math.round(e.precheck_probability * 100)}%)` : ''}`
    : '';
  const line = (label, value, extra = '') => (value
    ? raw(html`<div class="u-fs-caption u-c-body u-mt-xs u-ws-pre-wrap u-wb-break-word ${extra}"><span class="u-c-mute">${label}:</span> ${value}</div>`)
    : '');
  // Разбор ошибок модели: черновик модели → итог, сколько правок и чей итог.
  const edited = isEdited(e);
  const edits = Number(e.edits_count) || 0;
  const review = edited
    ? raw(html`${line('Черновик модели', e.original_draft)}${line('Итоговый текст', e.sent_text || e.comment_text)}${line('Правки', `${edits} · итог — ${FINAL_SOURCE_LABELS[e.final_source] || 'ещё не отправлен'}`)}`)
    : line('Текст', e.comment_text);
  // Собеседник (15.38): автор, его сообщение и беседа — то, на что отвечали.
  // Текст есть только у прошедшего фильтр: у отсеянного — автор и причина.
  const chat = e.kind === 'chat';
  const talk = chat
    ? raw(html`${line('Автор', e.author)}${line('Сообщение', e.message_text)}${line('Контекст', e.chat_context)}`)
    : '';
  return html`
    <div class="card channel-row" data-log-row="${e.id}">
      <div class="channel-row-head u-wrap-wrap">
        <b class="u-fs-caption ${tone}">${status}</b>
        <span class="u-fs-caption u-c-body-mid">${COMMENT_KIND_LABELS[e.kind] || e.kind || ''} · ${MODE_LABELS[e.mode] || e.mode || ''}</span>
        <b class="channel-row-name">${e.chat_title || ''}</b>
        <span class="u-fs-caption u-c-mute" title="${chat ? 'Дата и время сообщения' : 'Дата и время поста'}">${formatDateTime(e.post_date || e.created_at)}</span>
      </div>
      ${talk}
      ${line(chat ? 'Суть вопроса' : 'Суть поста', e.post_summary)}
      ${line('Проверка', verdict)}
      ${line('Причина пропуска', e.skip_reason)}
      ${line('Заготовка', e.placeholder_text)}
      ${review}
      ${factcheckMarkup(e.factcheck)}
      ${line('Ошибка', e.error, 'u-c-accent-red')}
      <div class="u-d-flex u-items-center u-gap-md u-mt-xs u-fs-caption u-wrap-wrap">
        ${postUrl ? raw(html`<a href="${postUrl}" target="_blank" rel="noopener noreferrer">${chat ? 'Открыть сообщение' : 'Открыть пост'}</a>`) : ''}
        ${commentUrl ? raw(html`<a href="${commentUrl}" target="_blank" rel="noopener noreferrer">${chat ? 'Ответ' : 'Комментарий'}</a>`) : ''}
        ${Number.isFinite(e.latency_ms) ? raw(html`<span class="u-c-mute" title="От поста до комментария">Задержка ${formatSeconds(e.latency_ms)}</span>`) : ''}
      </div>
    </div>
  `;
}

// Кнопки карточки источника. У Комментатора нет «Запустить» и «Разобрать
// заново»: он работает от новых постов, ручного прогона у него нет (сервер
// отвечает 400), и кнопка, которая всегда отказывает, — ложное обещание.
export function sourceActionsMarkup(s) {
  const digest = (s.action_kind || 'digest') === 'digest';
  return html`
    <label class="switch" title="Включить / приостановить источник">
      <input type="checkbox" ${s.is_active ? 'checked' : ''} data-action="toggle" data-source-id="${s.public_id}">
      <span class="slider"></span>
    </label>
    ${digest ? raw(html`<button class="btn btn-primary btn-sm" data-action="run" data-source-id="${s.public_id}" title="Запустить прогон сейчас">⚡ Запустить</button>`) : ''}
    <button class="btn btn-secondary btn-sm" data-action="check" data-source-id="${s.public_id}" title="Проверить, что каждый канал открывается и подходит источнику">🩺 Проверить</button>
    ${digest ? raw(html`<button class="btn btn-secondary btn-sm" data-action="reparse" data-source-id="${s.public_id}" title="Забыть прочитанное и разобрать посты из окна каналов заново">↺ Разобрать заново</button>`) : ''}
    <button class="btn btn-secondary btn-icon-sm" data-action="edit" data-source-id="${s.public_id}" title="Каналы и настройки">✎</button>
    <button class="btn btn-danger btn-icon-sm" data-action="delete" data-source-id="${s.public_id}" title="Удалить источник">🗑</button>
  `;
}

// Состояние Комментатора на карточке — вместо интервала и обратного отсчёта.
// `now` — параметр, как у formatNextRun: иначе паузу не проверить, не
// подменяя часы всему процессу.
export function commenterStatusText(source, now = new Date()) {
  const c = (source && source.commenter) || {};
  const mode = MODE_LABELS[c.mode] || c.mode || MODE_LABELS.approve;
  if (source && !source.is_active) return `${mode} · выключен`;
  const until = c.paused_until ? new Date(c.paused_until) : null;
  if (until && !Number.isNaN(until.getTime()) && until > now) {
    return `${mode} · на паузе до ${formatDateTime(until)}`;
  }
  const from = source && source.action_kind === 'interlocutor' ? 'сообщений' : 'постов';
  return `${mode} · работает от новых ${from}`;
}

export function openModalAnimated(modalEl) {
  if (!modalEl) return;
  modalEl.classList.add('active');
  const inner = modalEl.querySelector('.modal');
  if (window.gsap && inner) {
    gsap.fromTo(modalEl, { autoAlpha: 0 }, { autoAlpha: 1, duration: 0.2, ease: "power2.out" });
    gsap.fromTo(inner,
      { scale: 0.94, y: 12, autoAlpha: 0 },
      { scale: 1, y: 0, autoAlpha: 1, duration: 0.28, ease: "back.out(1.3)" }
    );
  }
}

export function closeModalAnimated(modalEl) {
  if (!modalEl) return;
  const inner = modalEl.querySelector('.modal');
  if (window.gsap && inner) {
    gsap.to(inner, { scale: 0.96, y: 8, autoAlpha: 0, duration: 0.18, ease: "power2.in" });
    gsap.to(modalEl, {
      autoAlpha: 0,
      duration: 0.2,
      ease: "power2.in",
      onComplete: () => {
        modalEl.classList.remove('active');
        gsap.set([modalEl, inner], { clearProps: "all" });
      }
    });
  } else {
    modalEl.classList.remove('active');
  }
}

let toastTimer = null;

export function showToast(msg, isError = false) {
  const toast = document.getElementById('toast');
  const toastMsg = document.getElementById('toastMsg');
  toastMsg.textContent = msg;
  toast.className = `toast show ${isError ? 'error' : ''}`;

  if (window.gsap) {
    gsap.killTweensOf(toast);
    if (toastTimer) clearTimeout(toastTimer);

    gsap.fromTo(toast,
      { y: 30, autoAlpha: 0, scale: 0.95 },
      { y: 0, autoAlpha: 1, scale: 1, duration: 0.3, ease: "power3.out" }
    );

    toastTimer = setTimeout(() => {
      gsap.to(toast, {
        y: -10,
        autoAlpha: 0,
        scale: 0.97,
        duration: 0.22,
        ease: "power2.in",
        onComplete: () => {
          toast.className = 'toast';
          gsap.set(toast, { clearProps: "all" });
        }
      });
    }, 3200);
  } else {
    setTimeout(() => { toast.className = 'toast'; }, 3500);
  }
}