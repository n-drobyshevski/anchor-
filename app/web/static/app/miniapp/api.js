// Requests from the Mini App. The session token lives in memory only
// (never storage): it comes from POST /api/miniapp/session, which takes
// Telegram's initData, and goes back as `Authorization: Bearer`. On a
// 401 the page signs in again once with the same initData; when that is
// too old as well (an hour, MINIAPP_AUTH_MAX_AGE_S) the user reopens.
import { initData } from './tg.js';

let token = null;
let signingIn = null;

async function call(path, options) {
  let res;
  try {
    res = await fetch(path, { credentials: 'omit', cache: 'no-store', ...options });
  } catch {
    return { status: 0, ok: false, data: null };
  }
  let data = null;
  try {
    data = await res.json();
  } catch {
    // 204 and friends have no body
  }
  return { status: res.status, ok: res.ok, data };
}

export async function signIn() {
  if (!initData) return false;
  if (!signingIn) {
    signingIn = call('/api/miniapp/session', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ init_data: initData }),
    }).then((res) => {
      signingIn = null;
      token = res.ok && res.data && res.data.token ? res.data.token : null;
      return token !== null;
    });
  }
  return signingIn;
}

async function authed(path, options, retried) {
  const headers = { ...(options.headers || {}), Authorization: `Bearer ${token || '-'}` };
  const res = await call(path, { ...options, headers });
  if (res.status === 401 && !retried && (await signIn())) return authed(path, options, true);
  return res;
}

export function get(path) {
  return authed(path, {}, false);
}

export function post(path, body) {
  return authed(
    path,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
    },
    false,
  );
}

// What a failed write says to the user. Short, and never the server's
// own text: these are codes.
export function failText(res) {
  if (res.status === 0) return 'Нет связи';
  if (res.status === 429) return 'Слишком часто, подожди немного';
  if (res.status === 401) return 'Сессия истекла, открой заново';
  const code = res.data && res.data.error;
  if (code === 'stale') return 'Уже решено в чате';
  if (code === 'full') return 'Все приёмы закреплены, места нет';
  if (code === 'closed') return 'Доступ уже закрыт, открой его в чате';
  if (code === 'refused') return 'Так не получится, перепиши короче';
  if (code === 'invalid' && res.data.detail === 'too_long') return 'Слишком длинно';
  if (code === 'invalid' && res.data.detail === 'empty') return 'Пусто';
  if (code === 'invalid' && res.data.detail === 'unknown_timezone') return 'Нет такого пояса';
  if (code === 'not_linked') return 'Сначала подключи в чате';
  return 'Не получилось';
}
