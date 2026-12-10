// Сегодня: the day's main action, check-in, today's standing orders,
// debts, and quiet. Everything here is the existing /api/* panel
// endpoints except «Начать», which starts the Telegram check-in.
import { html } from '../html.js';
import { useState } from '../../vendor/hooks.module.js';
import { get, post, failText } from './api.js';
import { useLoad } from './load.js';
import { close, haptic } from './tg.js';
import { Loading, Sheet, ddmm, hhmm, isFuture, nowLine, say } from './ui.js';

const QUIET = [
  ['30 м', 30],
  ['2 ч', 120],
  ['8 ч', 480],
  ['1 д', 1440],
];

export function Today() {
  const { data, failed, reload } = useLoad(get, ['/api/state', '/api/checkin', '/api/obligations']);
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);

  if (!data) return failed ? html`<div class="center muted">Не загрузилось. Потяни вниз или открой заново.</div>` : html`<${Loading} />`;
  const [state, checkin, debts] = data;
  const tz = state.timezone;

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
    await reload();
    return true;
  }

  async function startCheckin() {
    setBusy(true);
    const res = await post('/api/miniapp/checkin/start');
    setBusy(false);
    if (!res.ok) {
      say(failText(res));
      return;
    }
    haptic('success');
    close();
  }

  const quietOn = isFuture(state.quiet_until);
  const orders = checkin.form.orders;

  return html`
    <div class="stack">
      <div class="small muted">${nowLine(tz)}</div>
      <div class="chips">
        <span class="chip"><span class=${state.paused ? 'dot' : 'dot on'}></span>${state.paused ? 'на паузе' : 'в роли'}</span>
        ${state.focus.on && html`<span class="chip"><span class="dot on"></span>фокус</span>`}
        ${quietOn && html`<span class="chip"><span class="dot"></span>тишина до <span class="mono">${hhmm(state.quiet_until, tz)}</span></span>`}
        ${state.streak > 0 && html`<span class="chip muted">серия <span class="mono">${state.streak}</span></span>`}
      </div>
    </div>

    <section class="card">
      <div class="small muted">Главное на сегодня</div>
      ${state.due.action
        ? html`<div class="title">${state.due.action}</div>`
        : html`<div class="muted">Не задано</div>`}
      <div class="btns">
        <button class="btn" onClick=${() => setEditing(true)}>${state.due.action ? 'Изменить' : 'Задать'}</button>
      </div>
    </section>

    <section class="card">
      <div class="line">
        <div class="row-text">
          Чек-ин
          ${checkin.done_today
            ? html` <span class="muted">· сделан${checkin.today && checkin.today.rating ? html`, <span class="mono">${checkin.today.rating}/5</span>` : ''}</span>`
            : checkin.in_progress
              ? html` <span class="muted">· идёт в чате</span>`
              : null}
        </div>
        ${!checkin.done_today &&
        html`<button class="btn ghost" disabled=${busy} onClick=${startCheckin}>Начать</button>`}
      </div>
      ${!checkin.done_today && html`<div class="small muted">Вопросы придут в чат, приложение закроется.</div>`}
    </section>

    ${orders.length > 0 &&
    html`<section class="stack">
      <div class="label">Договорённости · сегодня</div>
      <div class="list">
        ${orders.map((o) => html`<div class="row" key=${o.id}><span class="row-text">${o.text}</span></div>`)}
      </div>
    </section>`}

    <section class="stack">
      <div class="label"><span>Долги · <span class="mono">${debts.items.length}</span></span></div>
      <div class="list">
        ${debts.items.length === 0
          ? html`<div class="empty">Долгов нет</div>`
          : debts.items.map(
              (d) => html`<div class="row" key=${d.id}>
                <span class="row-text">${d.text}<span class="row-sub mono">${ddmm(d.opened_at, tz)}</span></span>
                <span class="row-end">
                  <button class="btn" disabled=${busy} onClick=${() => write(`/api/obligations/${d.id}/done`, {}, 'Закрыто')}>Закрыть</button>
                </span>
              </div>`,
            )}
      </div>
    </section>

    <section class="stack">
      <div class="label">
        <span>Тишина${quietOn ? html` · до <span class="mono">${hhmm(state.quiet_until, tz)}</span>` : ''}</span>
        ${quietOn && html`<button class="link" disabled=${busy} onClick=${() => write('/api/state/quiet', { until: null }, 'Тишина снята')}>Снять</button>`}
      </div>
      <div class="seg" role="group" aria-label="Тишина на">
        ${QUIET.map(
          ([label, minutes]) => html`<button key=${label} disabled=${busy}
            onClick=${() => write('/api/state/quiet', { until: new Date(Date.now() + minutes * 60000).toISOString() }, `Тишина на ${label}`)}>${label}</button>`,
        )}
      </div>
    </section>

    ${editing &&
    html`<${DueSheet}
      value=${state.due.action || ''}
      max=${state.limits.due_max_len}
      onClose=${() => setEditing(false)}
      onSave=${async (text) => {
        if (await write('/api/state/due', { text }, 'Сохранено')) setEditing(false);
      }}
    />`}
  `;
}

function DueSheet({ value, max, onClose, onSave }) {
  const [text, setText] = useState(value);
  return html`<${Sheet} label="Главное на сегодня" onClose=${onClose}>
    <div class="title">Главное на сегодня</div>
    <textarea class="area" maxlength=${max} value=${text} onInput=${(e) => setText(e.currentTarget.value)}
      aria-label="Главное на сегодня"></textarea>
    <div class="note mono">${text.length}/${max}</div>
    <button class="btn primary block" disabled=${!text.trim()} onClick=${() => onSave(text.trim())}>Сохранить</button>
  <//>`;
}
