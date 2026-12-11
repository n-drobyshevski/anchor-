// Настройки › Модели: each role's model, and a sheet to switch it to one
// of the curated picks (MODEL_CHOICES, plus the Claude models served
// straight by Anthropic's API while ANTHROPIC_API_KEY connects them, and
// the ones on the owner's Claude subscription while CLAUDE_SUB_ENABLED
// connects that route, for the roles allowed on it).
// The server checks every pick exactly as the chat menu does; a custom
// id stays a chat prompt (/menu › Настройки › Модели › Своя модель).
import { html } from '../html.js';
import { useState } from '../../vendor/hooks.module.js';
import { get, post, failText } from './api.js';
import { useLoad } from './load.js';
import { haptic } from './tg.js';
import { Icon, Loading, Sheet, say } from './ui.js';

// Where a model is served from, as a suffix: nothing for OpenRouter.
const ROUTE_BADGES = { anthropic: ' · Anthropic API', 'claude-sub': ' · подписка' };

function badge(route) {
  return ROUTE_BADGES[route] || '';
}

// A subscription model's label ends «(подписка)» for the chat menu,
// which has no badges; here the badge says it once.
function label(choice) {
  return choice.route === 'claude-sub' ? choice.label.replace(/ \(подписка\)$/, '') : choice.label;
}

function nameOf(role, id) {
  const pick = role.choices.find((c) => c.id === id);
  return pick ? label(pick) : id;
}

function Price({ p }) {
  if (p.price_in == null || p.price_out == null) return null;
  return html`<span class="mono">$${p.price_in} / $${p.price_out}</span>`;
}

export function Models() {
  const { data, failed, reload } = useLoad(get, ['/api/miniapp/models']);
  const [open, setOpen] = useState(null);
  if (!data) return failed ? html`<div class="note">Модели не загрузились</div>` : html`<${Loading} />`;
  const [models] = data;
  const role = open && models.roles.find((r) => r.role === open);

  return html`
    <section class="stack">
      <div class="label">Модели</div>
      <div class="list">
        ${models.roles.map(
          (r) => html`<button class="row" key=${r.role} disabled=${!models.editable} onClick=${() => setOpen(r.role)}>
            <span class="row-text">${r.label}
              <span class="row-sub">${r.model ? nameOf(r, r.model) : 'выкл'}${badge(r.route)}${r.overridden ? '' : ' · по умолчанию'}</span>
            </span>
            <span class="row-end muted"><${Icon} name="chevron" /></span>
          </button>`,
        )}
      </div>
      <div class="note">Цена — за 1M токенов, вход / выход.${models.anthropic ? '' : ' Claude напрямую через Anthropic API появится, когда задан ANTHROPIC_API_KEY.'}${models.claude_sub ? ' Модели с пометкой «подписка» идут по подписке Claude: без оплаты за токены, только для работы, которая может подождать.' : ''}</div>
    </section>
    ${role && html`<${ModelSheet} role=${role} onClose=${() => setOpen(null)} reload=${reload} />`}
  `;
}

function ModelSheet({ role, onClose, reload }) {
  const [busy, setBusy] = useState(false);

  async function send(path, body) {
    setBusy(true);
    const res = await post(path, body);
    setBusy(false);
    if (!res.ok) {
      haptic('error');
      say(res.status === 409 && res.data && res.data.message ? res.data.message : failText(res));
      return;
    }
    haptic('success');
    say(res.data && res.data.changed === false ? 'Уже так' : 'Готово');
    await reload();
    onClose();
  }

  const pick = (id) => send(`/api/miniapp/models/${role.role}`, { model: id });

  return html`<${Sheet} label=${role.label} onClose=${onClose}>
    <div class="title">${role.label}</div>
    <div class="list">
      ${role.choices.map(
        (c) => html`<button class="row" key=${c.id} disabled=${busy} aria-pressed=${c.id === role.model} onClick=${() => pick(c.id)}>
          <span class="row-text">${label(c)}
            <span class="row-sub">${c.route === 'claude-sub' ? 'подписка, без оплаты за токены' : html`<${Price} p=${c} />${badge(c.route)}`}</span>
          </span>
          <span class="row-end accent-text">${c.id === role.model && html`<${Icon} name="check" />`}</span>
        </button>`,
      )}
      ${role.can_off &&
      html`<button class="row" disabled=${busy} aria-pressed=${!role.model} onClick=${() => pick('')}>
        <span class="row-text">Выключить</span>
        <span class="row-end accent-text">${!role.model && html`<${Icon} name="check" />`}</span>
      </button>`}
      ${role.choices.length === 0 && !role.can_off && html`<div class="empty">Для этой роли в списке ничего нет.</div>`}
    </div>
    ${role.overridden &&
    html`<button class="btn block" disabled=${busy} onClick=${() => send(`/api/miniapp/models/${role.role}/reset`, {})}>
      По умолчанию · ${role.default ? nameOf(role, role.default) : 'выкл'}</button>`}
    <div class="note">Сейчас: <span class="mono">${role.model || 'выкл'}</span>. Своя модель — /menu в чате.</div>
  <//>`;
}
