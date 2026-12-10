// Настройки: rhythm (intensity, pause, timezone, check-in times),
// memory confirmation, links (planner sync), access windows (extend or
// close; opening stays a chat command), models (models.js), and what
// stays in the chat on purpose -- this screen names those commands.
// Quiet presets live on Сегодня.
import { html } from '../html.js';
import { useEffect, useState } from '../../vendor/hooks.module.js';
import { get, post, failText } from './api.js';
import { useLoad } from './load.js';
import { haptic } from './tg.js';
import { Models } from './models.js';
import { Icon, Loading, Sheet, ddmm, say } from './ui.js';

export function Settings({ overview, reloadOverview }) {
  const { data, failed, reload } = useLoad(get, ['/api/state', '/api/settings']);
  const [busy, setBusy] = useState(false);
  const [tzOpen, setTzOpen] = useState(false);
  // A pause is a queued /out or /in turn: the switch shows the asked-for
  // state until the worker has run it and a reload confirms it.
  const [pausing, setPausing] = useState(null);
  useEffect(() => {
    if (pausing === null) return undefined;
    const timers = [1500, 4000, 9000].map((ms) => setTimeout(reload, ms));
    const done = setTimeout(() => setPausing(null), 10000);
    return () => [...timers, done].forEach(clearTimeout);
  }, [pausing]);
  if (!data || !overview) return failed ? html`<div class="note">Не загрузилось</div>` : html`<${Loading} />`;
  const [state, integrations] = data;

  async function write(path, body, ok) {
    setBusy(true);
    const res = await post(path, body);
    setBusy(false);
    if (!res.ok) {
      haptic('error');
      say(failText(res));
      return false;
    }
    haptic('success');
    if (ok) say(ok);
    await Promise.all([reload(), reloadOverview()]);
    return true;
  }

  async function pause(on) {
    setBusy(true);
    const res = await post('/api/state/pause', { on });
    setBusy(false);
    if (!res.ok) {
      haptic('error');
      say(failText(res));
      return;
    }
    haptic('success');
    setPausing(on);
    say(on ? 'Echo на паузе' : 'Echo снова в роли');
  }

  const { intensity, limits } = state;
  const paused = pausing !== null && pausing !== state.paused ? pausing : state.paused;
  const planner = integrations.planner;
  const confirm = overview.confirm;
  const access = overview.access;

  return html`
    <section class="stack">
      <div class="label">Ритм</div>
      <div class="list">
        <div class="row">
          <span class="row-text">Интенсивность</span>
          <span class="row-end stepper" role="group" aria-label="Интенсивность">
            <button aria-label="Меньше" disabled=${busy || intensity <= limits.intensity_min}
              onClick=${() => write('/api/state/intensity', { value: intensity - 1 })}>−</button>
            <span class="mono" aria-live="polite">${intensity}</span>
            <button aria-label="Больше" disabled=${busy || intensity >= limits.intensity_max}
              onClick=${() => write('/api/state/intensity', { value: intensity + 1 })}>+</button>
          </span>
        </div>
        <div class="row">
          <span class="row-text">Echo в роли<span class="row-sub">${paused ? 'на паузе: сам не пишет и не проверяет' : 'пишет первым и ведёт чек-ины'}</span></span>
          <span class="row-end">
            <button class="switch" role="switch" aria-checked=${!paused} aria-label="Echo в роли" disabled=${busy}
              onClick=${() => pause(!paused)}></button>
          </span>
        </div>
        <button class="row" disabled=${busy} onClick=${() => setTzOpen(true)}>
          <span class="row-text">Часовой пояс</span>
          <span class="row-end mono small muted">${state.timezone}<${Icon} name="chevron" /></span>
        </button>
        <div class="row"><span class="row-text">Утро / вечер</span><span class="row-end mono small muted">${overview.checkins.morning} / ${overview.checkins.evening}</span></div>
        <div class="row"><span class="row-text">Ночью тихо</span><span class="row-end mono small muted">${overview.quiet.start}–${overview.quiet.end}</span></div>
      </div>
      <div class="note">Время чек-инов и ночной тишины задаётся в настройках деплоя. Тишина на час-другой — на «Сегодня».</div>
    </section>
    ${tzOpen && html`<${TzSheet} current=${state.timezone} onClose=${() => setTzOpen(false)}
      onSave=${async (tz) => { if (await write('/api/state/timezone', { tz }, 'Пояс сохранён')) setTzOpen(false); }} />`}

    ${confirm &&
    html`<section class="stack">
      <div class="label">Память</div>
      <div class="list">
        <div class="row">
          <span class="row-text">Спрашивать перед записью<span class="row-sub">Новые факты ждут твоего ✓ в «Памяти»</span></span>
          <span class="row-end">
            <button class="switch" role="switch" aria-checked=${confirm.on} aria-label="Спрашивать перед записью" disabled=${busy}
              onClick=${() => write('/api/miniapp/confirm', { on: !confirm.on })}></button>
          </span>
        </div>
      </div>
    </section>`}

    ${planner &&
    html`<section class="stack">
      <div class="label">Связи</div>
      <div class="list">
        ${planner.linked
          ? html`<div class="row">
              <span class="row-text">Синхронизация с планером${planner.status !== 'active' ? html`<span class="row-sub">нужно переподключить · /planner_link</span>` : ''}</span>
              <span class="row-end">
                <button class="switch" role="switch" aria-checked=${planner.enabled} aria-label="Синхронизация с планером" disabled=${busy}
                  onClick=${() => write('/api/settings/planner', { on: !planner.enabled })}></button>
              </span>
            </div>`
          : html`<div class="row"><span class="row-text">Планер</span><span class="row-end small muted">не подключён · /planner_link</span></div>`}
      </div>
    </section>`}

    ${(access.notes || access.library) &&
    html`<section class="stack">
      <div class="label">Доступы</div>
      <div class="list">
        ${access.notes && html`<${AccessRow} title="Заметки Obsidian" kind="notes" window=${access.notes} hint="/vault notes on" busy=${busy} write=${write} />`}
        ${access.library &&
        html`<${AccessRow} title="Библиотека для Claude" kind="library" window=${access.library}
          hint=${access.library.connected ? '/claude library on' : 'Claude не подключён'} busy=${busy} write=${write} />`}
      </div>
    </section>`}

    <${Models} />

    <section class="stack">
      <div class="label">Только в чате</div>
      <div class="list">
        ${CHAT_ONLY.map(
          ([label, command]) => html`<div class="row" key=${command}><span class="row-text">${label}</span><span class="row-end mono small muted">${command}</span></div>`,
        )}
      </div>
      <div class="note">Это нельзя сделать отсюда нарочно: подключения и удаление идут только через сам чат.</div>
    </section>
  `;
}

const CHAT_ONLY = [
  ['Приватность: что где хранится', '/privacy'],
  ['Подключить Claude, линза, Grok', '/menu'],
  ['Закрыть веб-сессии', '/weblogout'],
  ['Выгрузить всё', '/export'],
  ['Удалить всё', '/delete'],
];

const CLOSE_NOTE = {
  notes: 'Закрыть? Прочитанное из заметок сотрётся, открыть снова можно в чате.',
  library: 'Закрыть? Claude потеряет доступ к библиотеке, открыть снова можно в чате.',
};

function AccessRow({ title, kind, window: w, hint, busy, write }) {
  const [asking, setAsking] = useState(false);
  if (asking) {
    return html`<div class="row">
      <span class="row-text small">${CLOSE_NOTE[kind]}</span>
      <span class="row-end confirm-row">
        <button class="btn ghost" disabled=${busy} onClick=${() => setAsking(false)}>Нет</button>
        <button class="btn danger" disabled=${busy}
          onClick=${async () => { await write(`/api/miniapp/access/${kind}/close`, {}, 'Закрыто'); setAsking(false); }}>Закрыть</button>
      </span>
    </div>`;
  }
  return html`<div class="row">
    <span class="row-text">${title}
      <span class="row-sub">${w.on ? html`открыт до <span class="mono">${ddmm(w.until)}</span>` : html`выключен · ${hint}`}</span>
    </span>
    <span class="row-end">
      ${w.on && html`<button class="btn ghost" disabled=${busy} onClick=${() => setAsking(true)}>Закрыть</button>`}
      ${w.on && html`<button class="btn" disabled=${busy} onClick=${() => write(`/api/miniapp/access/${kind}/extend`, {}, 'Продлено')}>Продлить</button>`}
    </span>
  </div>`;
}

// Timezones: the phone's own first, then a field that suggests every IANA
// name the browser knows. The server checks the name (422 otherwise).
function TzSheet({ current, onClose, onSave }) {
  const device = (() => {
    try {
      return Intl.DateTimeFormat().resolvedOptions().timeZone || '';
    } catch {
      return '';
    }
  })();
  const all = typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : [];
  const [value, setValue] = useState(current);
  const [busy, setBusy] = useState(false);
  async function save(tz) {
    setBusy(true);
    await onSave(tz.trim());
    setBusy(false);
  }
  return html`<${Sheet} label="Часовой пояс" onClose=${onClose}>
    <div class="title">Часовой пояс</div>
    ${device &&
    device !== current &&
    html`<button class="btn primary block" disabled=${busy} onClick=${() => save(device)}>Как на телефоне · ${device}</button>`}
    <input class="field mono" list="tz-names" value=${value} aria-label="Часовой пояс" autocomplete="off" spellcheck="false"
      onInput=${(e) => setValue(e.currentTarget.value)} placeholder="Europe/Paris" />
    <datalist id="tz-names">${all.map((tz) => html`<option key=${tz} value=${tz} />`)}</datalist>
    <button class="btn block" disabled=${busy || !value.trim() || value.trim() === current} onClick=${() => save(value)}>Сохранить</button>
    <div class="note">Сейчас: <span class="mono">${current}</span>. От пояса зависят утро, вечер и «сегодня».</div>
  <//>`;
}
