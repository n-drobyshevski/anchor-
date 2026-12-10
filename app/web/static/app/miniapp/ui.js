// Small shared pieces: icons, formatting, the sheet, the toast.
import { html } from '../html.js';
import { useEffect } from '../../vendor/hooks.module.js';
import { signal } from '../../vendor/signals.module.js';
import { setBack } from './tg.js';

// lucide (ISC, docs/licenses/ISC-lucide.txt), path data only.
const ICONS = {
  sun: [
    ['circle', { cx: '12', cy: '12', r: '4' }],
    ['path', { d: 'M12 2v2M12 20v2m-7.07-17.07 1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41' }],
  ],
  bookmark: [['path', { d: 'M17 3a2 2 0 0 1 2 2v15a1 1 0 0 1-1.496.868l-4.512-2.578a2 2 0 0 0-1.984 0l-4.512 2.578A1 1 0 0 1 5 20V5a2 2 0 0 1 2-2z' }]],
  sliders: [['path', { d: 'M21 4h-7M10 4H3m18 8h-9m-4 0H3m18 8h-5m-4 0H3M14 2v4m-6 4v4m8 4v4' }]],
  check: [['path', { d: 'M20 6 9 17l-5-5' }]],
  x: [['path', { d: 'M18 6 6 18M6 6l12 12' }]],
  search: [
    ['circle', { cx: '11', cy: '11', r: '8' }],
    ['path', { d: 'm21 21-4.34-4.34' }],
  ],
  pin: [['path', { d: 'M12 17v5M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z' }]],
  undo: [['path', { d: 'M9 14 4 9l5-5M4 9h10.5a5.5 5.5 0 0 1 0 11H11' }]],
  chevron: [['path', { d: 'm9 18 6-6-6-6' }]],
  gauge: [['path', { d: 'm12 14 4-4M3.34 19a10 10 0 1 1 17.32 0' }]],
};

export function Icon({ name }) {
  const parts = ICONS[name] || [];
  return html`<svg aria-hidden="true" focusable="false" viewBox="0 0 24 24" fill="none"
    stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
    ${parts.map(([tag, attrs]) => (tag === 'circle' ? html`<circle ...${attrs} />` : html`<path ...${attrs} />`))}
  </svg>`;
}

// --- formatting ---------------------------------------------------------

function parts(date, tz, opts) {
  try {
    const out = {};
    for (const p of new Intl.DateTimeFormat('ru-RU', { timeZone: tz || undefined, ...opts }).formatToParts(date)) {
      out[p.type] = p.value;
    }
    return out;
  } catch {
    return null;
  }
}

export function hhmm(iso, tz) {
  if (!iso) return '';
  const p = parts(new Date(iso), tz, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  return p ? `${p.hour}:${p.minute}` : '';
}

export function ddmm(iso, tz) {
  if (!iso) return '';
  const p = parts(new Date(iso), tz, { day: '2-digit', month: '2-digit' });
  return p ? `${p.day}.${p.month}` : '';
}

export function nowLine(tz) {
  const now = new Date();
  const p = parts(now, tz, { weekday: 'short', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
  if (!p) return '';
  return html`${p.weekday}\u00a0<span class="mono">${p.day}.${p.month} · ${p.hour}:${p.minute}</span>`;
}

export function isFuture(iso) {
  return Boolean(iso) && new Date(iso).getTime() > Date.now();
}

// --- toast --------------------------------------------------------------

export const toast = signal(null);
let toastTimer = null;
export function say(text) {
  toast.value = text;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toast.value = null;
  }, 2600);
}

export function Toast() {
  if (!toast.value) return null;
  return html`<div class="toast" role="status">${toast.value}</div>`;
}

// --- sheet --------------------------------------------------------------

// A bottom sheet; Telegram's own back button closes it.
export function Sheet({ label, onClose, children }) {
  useEffect(() => {
    setBack(onClose);
    return () => setBack(null);
  }, [onClose]);
  return html`
    <div class="scrim" onClick=${onClose}></div>
    <div class="sheet" role="dialog" aria-modal="true" aria-label=${label}>
      <div class="grip"></div>
      ${children}
    </div>
  `;
}

export function Loading() {
  return html`<div class="center muted small">Загрузка…</div>`;
}
