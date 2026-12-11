// Лимиты: balance, the Claude subscription's windows, today's spend
// against the caps, web search, the daily quotas and Claude's write
// caps. Read from the browser UI's own GET /api/usage and
// GET /api/usage/openrouter (app/web/panels/usage.py); the one write is
// lifting Claude's write caps for a few hours (app/web/miniapp_api.py).
// OpenRouter is asked separately, so a slow OpenRouter never holds the
// rest of the screen back.
import { html } from '../html.js';
import { useState } from '../../vendor/hooks.module.js';
import { get, post, failText } from './api.js';
import { useLoad } from './load.js';
import { haptic } from './tg.js';
import { Loading, ddmm, hhmm, say } from './ui.js';

export function usd(value) {
  if (value === null || value === undefined) return '—';
  if (value > 0 && value < 0.01) return '<$0.01';
  return `$${value.toFixed(2)}`;
}

function bytes(n) {
  if (n >= 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} МБ`;
  if (n >= 1024) return `${Math.round(n / 1024)} КБ`;
  return `${n} Б`;
}

// A used-against-limit row: the numbers, and a bar under them. The bar is
// a native <progress>, so no inline width is needed (strict CSP).
function Gauge({ label, sub, used, limit, fmt = String }) {
  const over = limit > 0 && used >= limit;
  return html`<div class="row gauge">
    <span class="row-text">${label}${sub && html`<span class="row-sub">${sub}</span>`}
      <progress class=${over ? 'over' : ''} max=${limit > 0 ? limit : 1} value=${Math.min(used, limit > 0 ? limit : 0)}></progress>
    </span>
    <span class="row-end mono small${over ? ' danger-text' : ''}">${fmt(used)} / ${fmt(limit)}</span>
  </div>`;
}

function Value({ label, sub, value, muted }) {
  return html`<div class="row">
    <span class="row-text">${label}${sub && html`<span class="row-sub">${sub}</span>`}</span>
    <span class=${`row-end mono${muted ? ' small muted' : ''}`}>${value}</span>
  </div>`;
}

function Balance({ usage, router }) {
  const or = router && router.available ? router : null;
  let main = 'недоступно';
  let sub = 'OpenRouter не ответил, попробуй позже';
  if (or) {
    if (or.balance !== null) {
      main = usd(or.balance);
      sub = 'остаток на счёте';
    } else if (or.limit_remaining !== null) {
      main = usd(or.limit_remaining);
      sub = 'осталось по лимиту ключа';
    } else {
      main = 'без лимита';
      sub = 'баланс счёта ключу не виден';
    }
  }
  const anthropic = usage.anthropic;
  return html`<section class="stack">
    <div class="label"><span>Баланс</span>${or && html`<span class="mono">${hhmm(or.fetched_at)}</span>`}</div>
    <div class="list">
      <${Value} label="OpenRouter" sub=${router ? sub : 'загрузка…'} value=${router ? main : '…'} />
      ${or && or.limit !== null && html`<${Gauge} label="Лимит ключа" used=${or.usage || 0} limit=${or.limit} fmt=${usd} />`}
      ${or &&
      html`<${Value} label="Ключ потратил" sub="сегодня · за месяц"
        value=${`${usd(or.usage_daily)} · ${usd(or.usage_monthly)}`} muted />`}
      ${anthropic &&
      (anthropic.connected || anthropic.window_usd > 0) &&
      html`<${Value} label="Anthropic API"
        sub=${anthropic.connected ? `за ${usage.window_days} дн. · баланс — в Console` : 'ключ не задан'}
        value=${usd(anthropic.window_usd)} />`}
    </div>
  </section>`;
}

// A time in the owner's zone: HH:MM today, DD.MM HH:MM on another day.
function when(iso, tz) {
  if (!iso) return '';
  const day = ddmm(iso, tz);
  return day === ddmm(new Date().toISOString(), tz) ? hhmm(iso, tz) : `${day} ${hhmm(iso, tz)}`;
}

const pct = (v) => `${v}%`;
const STATUS = { allowed: 'в норме', allowed_warning: 'близко к лимиту', rejected: 'на лимите' };

function Window({ w, tz }) {
  const sub = [w.resets_at && `сброс в ${when(w.resets_at, tz)}`, w.observed_at && `данные на ${when(w.observed_at, tz)}`]
    .filter(Boolean)
    .join(' · ');
  if (w.utilization === null) {
    return html`<${Value} label=${w.label} sub=${sub} value=${STATUS[w.status] || w.status} muted />`;
  }
  return html`<${Gauge} label=${w.label} sub=${sub} used=${w.utilization} limit=${100} fmt=${pct} />`;
}

// The Claude subscription route (CLAUDE_SUB_ENABLED): the windows as the
// CLI last reported them, today's calls against the cap, and what they
// would have cost on the API. Nothing here is charged per call.
function Subscription({ sub, tz }) {
  return html`<section class="stack">
    <div class="label">Подписка Claude</div>
    <div class="list">
      ${!sub.connected && html`<${Value} label="Не подключена" sub="CLI не запустился, смотри логи" value="—" muted />`}
      ${sub.busy_until && html`<${Value} label="Работа ждёт" sub="подписка на лимите" value=${`до ${when(sub.busy_until, tz)}`} />`}
      ${sub.windows.map((w) => html`<${Window} key=${w.type} w=${w} tz=${tz} />`)}
      <${Gauge} label="Вызовов сегодня" sub="дневной потолок" used=${sub.calls_today} limit=${sub.max_calls} />
      <${Value} label="По ценам API" sub="сегодня, не списывается" value=${`≈${usd(sub.api_usd_today)}`} muted />
    </div>
    <div class="note">${sub.windows.length ? 'Окна обновляются, только когда идёт вызов.' : 'Окна появятся после первого вызова.'} Окна общие с Relay и твоим Claude. От ${sub.skip_percent}% пятичасового окна работа ждёт сброса.</div>
  </section>`;
}

// Lift Claude's write caps for a few hours (a big rewrite of many
// notes), or put them back early. The caps come back by themselves.
function ClaudeLift({ lift, tz, reload }) {
  const [busy, setBusy] = useState(false);
  async function send(path, body, ok) {
    setBusy(true);
    const res = await post(path, body);
    setBusy(false);
    if (!res.ok) {
      haptic('error');
      say(failText(res));
      return;
    }
    haptic('success');
    say(res.data && res.data.vault_pending ? `${ok}; хранилище подхватит позже` : ok);
    await reload();
  }
  if (lift.until) {
    return html`<div class="row">
      <span class="row-text">Лимиты сняты<span class="row-sub">до <span class="mono">${when(lift.until, tz)}</span>, потом вернутся сами</span></span>
      <span class="row-end">
        <button class="btn" disabled=${busy} onClick=${() => send('/api/miniapp/claude-limits/restore', {}, 'Лимиты вернулись')}>Вернуть</button>
      </span>
    </div>`;
  }
  const hours = [lift.default_hours, 6, lift.max_hours].filter((h, i, all) => h <= lift.max_hours && all.indexOf(h) === i);
  return html`<div class="row">
    <span class="row-text">Снять лимиты<span class="row-sub">на время, для большой правки</span></span>
    <span class="row-end">
      ${hours.map(
        (h) => html`<button key=${h} class="btn ghost" disabled=${busy}
          onClick=${() => send('/api/miniapp/claude-limits/lift', { hours: h }, `Лимиты сняты на ${h} ч`)}>${h} ч</button>`,
      )}
    </span>
  </div>`;
}

export function Limits() {
  const main = useLoad(get, ['/api/usage']);
  const router = useLoad(get, ['/api/usage/openrouter']);
  const reload = main.reload;
  if (!main.data) return main.failed ? html`<div class="note">Не загрузилось</div>` : html`<${Loading} />`;
  const [usage] = main.data;
  const routerData = router.data ? router.data[0] : router.failed ? { available: false } : null;
  const { spend, search, quotas, claude } = usage;
  const lift = usage.claude_lift;
  const windowUsd = spend.history.reduce((sum, day) => sum + day.usd, 0);

  return html`
    <${Balance} usage=${usage} router=${routerData} />

    ${usage.subscription && html`<${Subscription} sub=${usage.subscription} tz=${usage.timezone} />`}

    <section class="stack">
      <div class="label">Расходы Echo</div>
      <div class="list">
        <${Gauge} label="Сегодня" sub="дневной потолок" used=${spend.today_usd} limit=${spend.cap_usd} fmt=${usd} />
        ${spend.idle_cap_usd !== null &&
        html`<${Gauge} label="Фоновая работа" used=${spend.idle_today_usd} limit=${spend.idle_cap_usd} fmt=${usd} />`}
        <${Value} label=${`За ${usage.window_days} дней`} value=${usd(windowUsd)} />
      </div>
    </section>

    ${search &&
    html`<section class="stack">
      <div class="label">Веб-поиск</div>
      <div class="list">
        <${Value} label="Запросов сегодня" value=${search.today} />
        <${Value} label=${`За ${usage.window_days} дней`} sub=${`не больше ${search.per_run_max} за одно исследование`} value=${search.window} />
        <${Value} label="Исследования стоили" sub=${`за ${usage.window_days} дней, с поиском`} value=${usd(search.window_usd)} />
      </div>
    </section>`}

    ${quotas.length > 0 &&
    html`<section class="stack">
      <div class="label">Квоты на сегодня</div>
      <div class="list">
        ${quotas.map((q) => html`<${Gauge} key=${q.key} label=${q.label} sub=${q.window === '24h' ? 'за 24 часа' : null} used=${q.used} limit=${q.limit} />`)}
      </div>
    </section>`}

    ${claude &&
    claude.length > 0 &&
    html`<section class="stack">
      <div class="label">Записи Claude</div>
      <div class="list">
        ${lift && html`<${ClaudeLift} lift=${lift} tz=${usage.timezone} reload=${reload} />`}
        ${claude.map(
          (c) => html`<${Gauge} key=${c.key} label=${c.label} sub=${c.window === 'hour' ? 'за час' : 'за день'}
            used=${c.used} limit=${c.limit} fmt=${c.unit === 'bytes' ? bytes : String} />`,
        )}
      </div>
      <div class="note">${lift && lift.until ? 'Пока лимиты сняты, потолки на максимуме, счётчики обнулены.' : 'Менять потолки — /claude limits в чате.'}</div>
    </section>`}
  `;
}
