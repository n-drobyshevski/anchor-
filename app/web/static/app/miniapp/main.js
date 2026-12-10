// The Telegram Mini App's entry point (docs/miniapp/README.md): sign in
// with Telegram's initData, then five tabs. Opened outside Telegram it
// only says so: there is no other way to sign in here.
import { html, render } from '../html.js';
import { useEffect, useState } from '../../vendor/hooks.module.js';
import { get, signIn } from './api.js';
import { useLoad } from './load.js';
import { Memory } from './memory.js';
import { Settings } from './settings.js';
import { Knowledge } from './knowledge.js';
import { Limits } from './limits.js';
import { insideTelegram, start } from './tg.js';
import { Today } from './today.js';
import { Icon, Toast } from './ui.js';

const TABS = [
  ['today', 'Сегодня', 'sun'],
  ['memory', 'Память', 'bookmark'],
  ['knowledge', 'Знания', 'sprout'],
  ['limits', 'Лимиты', 'gauge'],
  ['settings', 'Настройки', 'sliders'],
];

function Tabs({ tab, setTab }) {
  return html`<nav class="tabs" aria-label="Разделы">
    ${TABS.map(
      ([key, label, icon]) => html`<button key=${key} class="tab" aria-current=${tab === key ? 'page' : undefined}
        onClick=${() => setTab(key)}><${Icon} name=${icon} />${label}</button>`,
    )}
  </nav>`;
}

function Signed() {
  const [tab, setTab] = useState('today');
  const overview = useLoad(get, ['/api/miniapp/overview']);
  const ov = overview.data ? overview.data[0] : null;
  return html`<div class="app">
    <main class="main" key=${tab}>
      ${tab === 'today' && html`<${Today} />`}
      ${tab === 'memory' && html`<${Memory} overview=${ov} />`}
      ${tab === 'knowledge' && html`<${Knowledge} overview=${ov} />`}
      ${tab === 'limits' && html`<${Limits} />`}
      ${tab === 'settings' && html`<${Settings} overview=${ov} reloadOverview=${overview.reload} />`}
    </main>
    <${Tabs} tab=${tab} setTab=${setTab} />
    <${Toast} />
  </div>`;
}

function App() {
  const [status, setStatus] = useState(insideTelegram ? 'signing' : 'outside');
  useEffect(() => {
    if (!insideTelegram) return;
    signIn().then((ok) => setStatus(ok ? 'in' : 'denied'));
  }, []);

  if (status === 'in') return html`<${Signed} />`;
  const text = {
    signing: 'Вход…',
    outside: 'Это приложение открывается из чата с Echo в Telegram.',
    denied: 'Не получилось войти. Закрой и открой приложение заново.',
  }[status];
  return html`<div class="app"><div class="center muted">${text}</div></div>`;
}

start();
render(html`<${App} />`, document.getElementById('root'));
