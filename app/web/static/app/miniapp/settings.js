// Настройки: rhythm, memory confirmation, access windows, models (read
// only), and what stays in the chat. Export, delete and opening a closed
// access window are chat commands on purpose; this screen says so.
import { html } from '../html.js';
import { useState } from '../../vendor/hooks.module.js';
import { get, post, failText } from './api.js';
import { useLoad } from './load.js';
import { haptic } from './tg.js';
import { Loading, ddmm, say } from './ui.js';

export function Settings({ overview, reloadOverview }) {
  const { data, failed, reload } = useLoad(get, ['/api/state']);
  const [busy, setBusy] = useState(false);
  if (!data || !overview) return failed ? html`<div class="note">Не загрузилось</div>` : html`<${Loading} />`;
  const [state] = data;

  async function write(path, body, ok) {
    setBusy(true);
    const res = await post(path, body);
    setBusy(false);
    if (!res.ok) {
      haptic('error');
      say(failText(res));
      return;
    }
    haptic('success');
    if (ok) say(ok);
    await Promise.all([reload(), reloadOverview()]);
  }

  const { intensity, limits } = state;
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
        <div class="row"><span class="row-text">Часовой пояс</span><span class="row-end mono small muted">${state.timezone}</span></div>
        <div class="row"><span class="row-text">Ночью тихо</span><span class="row-end mono small muted">${overview.quiet.start}–${overview.quiet.end}</span></div>
      </div>
    </section>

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

    <section class="stack">
      <div class="label">Модели</div>
      <div class="list">
        ${overview.models.map(
          (m) => html`<div class="row" key=${m.role}>
            <span class="row-text">${m.label}</span>
            <span class="row-end small muted">${m.model ? html`<span class="mono">${m.model}</span>` : 'выкл'}</span>
          </div>`,
        )}
      </div>
      <div class="note">Сменить модель — /menu в чате.</div>
    </section>

    <section class="stack">
      <div class="label">Данные</div>
      <div class="list">
        <div class="row"><span class="row-text">Выгрузить всё</span><span class="row-end small muted">только в чате · /export</span></div>
        <div class="row"><span class="row-text">Удалить всё</span><span class="row-end small muted">только в чате · /delete</span></div>
      </div>
    </section>
  `;
}

function AccessRow({ title, kind, window: w, hint, busy, write }) {
  return html`<div class="row">
    <span class="row-text">${title}
      <span class="row-sub">${w.on ? html`открыт до <span class="mono">${ddmm(w.until)}</span>` : html`выключен · ${hint}`}</span>
    </span>
    <span class="row-end">
      ${w.on && html`<button class="btn" disabled=${busy} onClick=${() => write(`/api/miniapp/access/${kind}/extend`, {}, 'Продлено')}>Продлить</button>`}
    </span>
  </div>`;
}
