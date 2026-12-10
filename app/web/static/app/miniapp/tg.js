// The Telegram Mini App bridge, by hand: Telegram's own telegram-web-app.js
// is a third-party script this page's CSP (`script-src 'self'`) would have
// to allow, and it needs far more than the few events used here.
//
// How a Mini App talks to its client:
// - launch parameters arrive in location.hash (tgWebAppData = the signed
//   initData, tgWebAppThemeParams = the theme, tgWebAppPlatform);
// - page -> client: TelegramWebviewProxy.postEvent on iOS/Android,
//   window.external.notify on Windows Desktop, postMessage to the parent
//   frame on Telegram Web (web.telegram.org frames this page);
// - client -> page: window.Telegram.WebView.receiveEvent on native, a
//   `message` event from the parent frame on the web.

const WEB_ORIGIN = 'https://web.telegram.org';

const handlers = new Map();

function dispatch(type, data) {
  const set = handlers.get(type);
  if (!set) return;
  for (const fn of set) {
    try {
      fn(data);
    } catch {
      // one broken handler must not stop the others
    }
  }
}

export function on(type, fn) {
  if (!handlers.has(type)) handlers.set(type, new Set());
  handlers.get(type).add(fn);
  return () => handlers.get(type).delete(fn);
}

window.Telegram = window.Telegram || {};
window.Telegram.WebView = window.Telegram.WebView || {};
window.Telegram.WebView.receiveEvent = dispatch;
window.addEventListener('message', (event) => {
  if (event.origin !== WEB_ORIGIN) return;
  let msg;
  try {
    msg = typeof event.data === 'string' ? JSON.parse(event.data) : event.data;
  } catch {
    return;
  }
  if (msg && typeof msg.eventType === 'string') dispatch(msg.eventType, msg.eventData);
});

export function postEvent(type, data) {
  const proxy = window.TelegramWebviewProxy;
  if (proxy && typeof proxy.postEvent === 'function') {
    proxy.postEvent(type, data === undefined ? '' : JSON.stringify(data));
    return;
  }
  const message = JSON.stringify({ eventType: type, eventData: data === undefined ? '' : data });
  if (window.external && 'notify' in window.external) {
    try {
      window.external.notify(message);
      return;
    } catch {
      // not the Windows client after all
    }
  }
  if (window.parent !== window) window.parent.postMessage(message, WEB_ORIGIN);
}

function launchParams() {
  const hash = window.location.hash.slice(1);
  const params = new URLSearchParams(hash);
  // Telegram drops the hash on some reloads; keep the first one we saw.
  try {
    if (params.get('tgWebAppData')) {
      window.sessionStorage.setItem('echo.tg', hash);
      return params;
    }
    const saved = window.sessionStorage.getItem('echo.tg');
    if (saved) return new URLSearchParams(saved);
  } catch {
    // storage blocked: the hash is all there is
  }
  return params;
}

const params = launchParams();

export const initData = params.get('tgWebAppData') || '';
export const insideTelegram = initData !== '';

function parseTheme(raw) {
  try {
    const theme = JSON.parse(raw || '{}');
    return theme && typeof theme === 'object' ? theme : {};
  } catch {
    return {};
  }
}

function isDark(hex) {
  const m = /^#?([0-9a-f]{6})$/i.exec(hex || '');
  if (!m) return null;
  const n = parseInt(m[1], 16);
  const r = (n >> 16) & 255;
  const g = (n >> 8) & 255;
  const b = n & 255;
  // Telegram's own SDK: perceived brightness under 120 is a dark theme.
  return Math.sqrt(0.299 * r * r + 0.587 * g * g + 0.114 * b * b) < 120;
}

// Wired palette, light or dark by Telegram's theme; Telegram's header and
// background are painted our --bg so there is no seam at the top.
function applyTheme(theme) {
  const dark = isDark(theme.bg_color);
  const root = document.documentElement;
  if (dark === null) root.removeAttribute('data-theme');
  else root.setAttribute('data-theme', dark ? 'dark' : 'light');
  const bg = getComputedStyle(root).getPropertyValue('--bg').trim();
  if (bg) {
    postEvent('web_app_set_header_color', { color: bg });
    postEvent('web_app_set_background_color', { color: bg });
    postEvent('web_app_set_bottom_bar_color', { color: bg });
  }
}

export function start() {
  applyTheme(parseTheme(params.get('tgWebAppThemeParams')));
  on('theme_changed', (data) => applyTheme((data && data.theme_params) || {}));
  postEvent('web_app_ready');
  postEvent('web_app_expand');
}

// The native back button, shown while `fn` is set (a sheet, the search).
let backHandler = null;
on('back_button_pressed', () => {
  if (backHandler) backHandler();
});
export function setBack(fn) {
  backHandler = fn || null;
  postEvent('web_app_setup_back_button', { is_visible: Boolean(fn) });
}

export function close() {
  postEvent('web_app_close', { return_back: true });
}

export function haptic(kind) {
  if (kind === 'success' || kind === 'error' || kind === 'warning') {
    postEvent('web_app_trigger_haptic_feedback', { type: 'notification', notification_type: kind });
  } else {
    postEvent('web_app_trigger_haptic_feedback', { type: 'selection_change' });
  }
}
