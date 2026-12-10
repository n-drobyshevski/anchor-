// Память: facts (with «Я бы запомнил» on top), skills, Echo's notes, and
// «Найти в прошлом». Facts and notes use the web UI's endpoints; the
// card, skills and search are the Mini App's own (/api/miniapp/*).
import { html } from '../html.js';
import { useEffect, useState } from '../../vendor/hooks.module.js';
import { get, post, failText } from './api.js';
import { useLoad } from './load.js';
import { haptic, setBack } from './tg.js';
import { Icon, Loading, Sheet, ddmm, say } from './ui.js';

const SEGMENTS = [
  ['facts', 'Факты'],
  ['skills', 'Приёмы'],
  ['notes', 'Заметки'],
];

async function act(path, body, ok, reload) {
  const res = await post(path, body);
  if (!res.ok) {
    haptic('error');
    say(failText(res));
    return null;
  }
  haptic('success');
  if (ok) say(ok);
  await reload();
  return res.data;
}

export function Memory({ overview }) {
  const [segment, setSegment] = useState('facts');
  const [searching, setSearching] = useState(false);
  const features = overview ? overview.features : {};

  if (searching) return html`<${Search} onClose=${() => setSearching(false)} />`;

  return html`
    ${features.recall &&
    html`<button class="field search" onClick=${() => setSearching(true)}>
      <${Icon} name="search" /><span class="muted">Найти в прошлом</span>
    </button>`}
    <div class="seg" role="tablist">
      ${SEGMENTS.map(
        ([key, label]) => html`<button key=${key} role="tab" aria-pressed=${segment === key} aria-selected=${segment === key}
          onClick=${() => setSegment(key)}>${label}</button>`,
      )}
    </div>
    ${segment === 'facts' && html`<${Facts} confirm=${features.memory_confirm} />`}
    ${segment === 'skills' && (features.skills ? html`<${Skills} />` : html`<div class="note">Приёмы выключены на сервере.</div>`)}
    ${segment === 'notes' && html`<${Notes} />`}
  `;
}

// --- Факты ------------------------------------------------------------------

function Facts({ confirm }) {
  const { data, failed, reload } = useLoad(get, [
    '/api/memories?limit=50',
    confirm ? '/api/miniapp/candidates' : null,
  ]);
  const [open, setOpen] = useState(null);
  if (!data) return failed ? html`<div class="note">Не загрузилось</div>` : html`<${Loading} />`;
  const [memories, pending] = data;
  const candidates = pending ? pending.candidates : [];

  return html`
    ${candidates.length > 0 &&
    html`<section class="stack">
      <div class="label">
        <span>Я бы запомнил · <span class="mono">${candidates.length}</span></span>
        <span class="btns">
          <button class="link" onClick=${() => act('/api/miniapp/candidates/all/accept', {}, 'Запомнил всё', reload)}>Все</button>
          <button class="link" onClick=${() => act('/api/miniapp/candidates/all/reject', {}, 'Ничего не запомнил', reload)}>Ничего</button>
        </span>
      </div>
      <div class="list">
        ${candidates.map(
          (c) => html`<div class="row" key=${c.id}>
            <span class="row-text">${c.text}${c.updates ? html`<span class="row-sub">обновит <span class="mono">#${c.updates}</span></span>` : ''}</span>
            <span class="row-end">
              <button class="icon-btn ok" aria-label="Запомнить" onClick=${() => act(`/api/miniapp/candidates/${c.id}/accept`, {}, null, reload)}><${Icon} name="check" /></button>
              <button class="icon-btn" aria-label="Не запоминать" onClick=${() => act(`/api/miniapp/candidates/${c.id}/reject`, {}, null, reload)}><${Icon} name="x" /></button>
            </span>
          </div>`,
        )}
      </div>
    </section>`}

    <section class="stack">
      <div class="label"><span>Помню · <span class="mono">${memories.total ?? memories.items.length}</span></span></div>
      <div class="list">
        ${memories.items.length === 0
          ? html`<div class="empty">Пока ничего. Скажи в чате «запомни, что…»</div>`
          : memories.items.map(
              (m) => html`<button class="row" key=${m.id} onClick=${() => setOpen(m)}>
                <span class="row-text"><span class="kind">${m.kind_label}</span><br />${m.text}</span>
                <span class="row-end muted">${m.pinned && html`<span class="icon-btn" aria-label="закреплено"><${Icon} name="pin" /></span>`}</span>
              </button>`,
            )}
      </div>
    </section>

    ${open && html`<${FactSheet} fact=${open} onClose=${() => setOpen(null)} reload=${reload} />`}
  `;
}

function FactSheet({ fact, onClose, reload }) {
  const [mode, setMode] = useState('menu');
  const [text, setText] = useState(fact.text);
  const done = async (path, body, ok) => {
    if (await act(path, body, ok, reload)) onClose();
  };

  return html`<${Sheet} label="Факт" onClose=${onClose}>
    <div><span class="kind">${fact.kind_label} · <span class="mono">#${fact.id}</span></span></div>
    ${mode === 'edit'
      ? html`
          <textarea class="area" value=${text} onInput=${(e) => setText(e.currentTarget.value)} aria-label="Текст факта"></textarea>
          <button class="btn primary block" disabled=${!text.trim()} onClick=${() => done(`/api/memories/${fact.id}/edit`, { text: text.trim() }, 'Сохранено')}>Сохранить</button>`
      : html`<div class="title">${fact.text}</div>`}
    ${mode === 'menu' &&
    html`<div class="list">
      <button class="row" onClick=${() => done(`/api/memories/${fact.id}/${fact.pinned ? 'unpin' : 'pin'}`, {}, fact.pinned ? 'Откреплено' : 'Закреплено')}>
        <span class="row-text">${fact.pinned ? 'Открепить' : 'Закрепить'}</span></button>
      <button class="row" onClick=${() => setMode('edit')}><span class="row-text">Править</span></button>
      <button class="row" onClick=${() => setMode('forget')}><span class="row-text danger-text">Забыть</span></button>
    </div>`}
    ${mode === 'forget' &&
    html`<div class="stack">
      <div class="note">Забыть насовсем${fact.has_predecessor ? ', вместе с прошлыми версиями' : ''}? Это не отменить.</div>
      <div class="btns">
        <button class="btn danger" onClick=${() => done(`/api/memories/${fact.id}/forget`, {}, 'Забыто')}>Забыть</button>
        <button class="btn" onClick=${() => setMode('menu')}>Отмена</button>
      </div>
    </div>`}
  <//>`;
}

// --- Приёмы -----------------------------------------------------------------

function Skills() {
  const { data, failed, reload } = useLoad(get, ['/api/miniapp/skills']);
  const [editing, setEditing] = useState(null);
  const [forgetting, setForgetting] = useState(null);
  if (!data) return failed ? html`<div class="note">Не загрузилось</div>` : html`<${Loading} />`;
  const [skills] = data;

  return html`
    ${skills.drafts.map(
      (d) => html`<section class="card" key=${d.id}>
        <div class="small muted">Похоже, тебе помогает${d.updates ? ' (уточнение)' : ''}</div>
        <div>${d.text}</div>
        <div class="btns">
          <button class="btn primary" onClick=${() => act(`/api/miniapp/skills/drafts/${d.id}/adopt`, {}, 'Запомнил приём', reload)}>Запомнить</button>
          <button class="btn" onClick=${() => setEditing(d)}>Править</button>
          <button class="btn" onClick=${() => act(`/api/miniapp/skills/drafts/${d.id}/decline`, {}, 'Больше не предложу', reload)}>Нет</button>
        </div>
      </section>`,
    )}

    <section class="stack">
      <div class="label"><span>Приёмы · <span class="mono">${skills.active.length}/${skills.max}</span></span></div>
      <div class="list">
        ${skills.active.length === 0
          ? html`<div class="empty">Пока нет. Раз в неделю Echo может предложить приём из того, что сработало.</div>`
          : skills.active.map(
              (s) => html`<div class="row" key=${s.id}>
                <span class="row-text">${s.text}</span>
                <span class="row-end">
                  ${forgetting === s.id
                    ? html`<button class="btn danger" onClick=${() => act(`/api/miniapp/skills/${s.id}/forget`, {}, 'Забыто', reload)}>Забыть</button>`
                    : html`<button class="icon-btn" aria-label="Забыть приём" onClick=${() => setForgetting(s.id)}><${Icon} name="x" /></button>`}
                </span>
              </div>`,
            )}
      </div>
    </section>

    ${skills.retired.length > 0 &&
    html`<section class="stack">
      <div class="label">Вытеснены</div>
      <div class="list">
        ${skills.retired.map(
          (r) => html`<div class="row" key=${r.id}>
            <span class="row-text muted">${r.text}</span>
            <span class="row-end">
              <button class="icon-btn" aria-label="Вернуть" onClick=${() => act(`/api/miniapp/skills/retired/${r.id}/restore`, {}, 'Вернул', reload)}><${Icon} name="undo" /></button>
            </span>
          </div>`,
        )}
      </div>
    </section>`}

    ${editing &&
    html`<${SkillSheet}
      draft=${editing}
      onClose=${() => setEditing(null)}
      onSave=${async (text) => {
        if (await act(`/api/miniapp/skills/drafts/${editing.id}/adopt`, { text }, 'Запомнил приём', reload)) setEditing(null);
      }}
    />`}
  `;
}

function SkillSheet({ draft, onClose, onSave }) {
  const [text, setText] = useState(draft.text);
  return html`<${Sheet} label="Править приём" onClose=${onClose}>
    <div class="title">Своими словами</div>
    <textarea class="area" value=${text} onInput=${(e) => setText(e.currentTarget.value)} aria-label="Приём"></textarea>
    <div class="note">Когда… → что делать → почему помогает.</div>
    <button class="btn primary block" disabled=${!text.trim()} onClick=${() => onSave(text.trim())}>Запомнить</button>
  <//>`;
}

// --- Заметки Echo -----------------------------------------------------------

const NOTE_GROUPS = [
  ['intentions', 'Намерения'],
  ['observations', 'Наблюдения'],
  ['threads', 'Нити'],
];

function Notes() {
  const { data, failed, reload } = useLoad(get, ['/api/notebook']);
  if (!data) return failed ? html`<div class="note">Не загрузилось</div>` : html`<${Loading} />`;
  const [book] = data;
  const total = NOTE_GROUPS.reduce((n, [key]) => n + book[key].length, 0);
  if (total === 0) return html`<div class="note">Блокнот пуст. Echo записывает сюда, что заметил за неделю.</div>`;
  return NOTE_GROUPS.filter(([key]) => book[key].length > 0).map(
    ([key, label]) => html`<section class="stack" key=${key}>
      <div class="label">${label} · <span class="mono">${book[key].length}</span></div>
      <div class="list">
        ${book[key].map(
          (n) => html`<div class="row" key=${n.id}>
            <span class="row-text">${n.text}</span>
            <span class="row-end"><button class="btn" onClick=${() => act(`/api/notebook/${n.id}/close`, {}, 'Закрыто', reload)}>Закрыть</button></span>
          </div>`,
        )}
      </div>
    </section>`,
  );
}

// --- Найти в прошлом --------------------------------------------------------

function Search({ onClose }) {
  const [query, setQuery] = useState('');
  const [result, setResult] = useState(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    setBack(onClose);
    return () => setBack(null);
  }, []);

  async function run(event) {
    event.preventDefault();
    const q = query.trim();
    if (q.length < 2) return;
    setBusy(true);
    const res = await get(`/api/miniapp/recall?q=${encodeURIComponent(q)}`);
    setBusy(false);
    if (!res.ok) {
      say(failText(res));
      return;
    }
    setResult(res.data);
  }

  return html`
    <form class="search" onSubmit=${run} role="search">
      <input class="field" type="search" enterkeyhint="search" autofocus maxlength="200"
        placeholder="Что искать в разговорах" aria-label="Что искать в разговорах"
        value=${query} onInput=${(e) => setQuery(e.currentTarget.value)} />
      <button class="btn primary" disabled=${busy || query.trim().length < 2}>Найти</button>
    </form>
    ${result && !result.searchable && html`<div class="note">Слишком коротко или одни служебные слова.</div>`}
    ${result && result.searchable && result.scenes.length === 0 && html`<div class="note">Ничего не нашёл.</div>`}
    ${result && result.scenes.length > 0 &&
    html`<div class="list">
      ${result.scenes.map(
        (s, i) => html`<div class="hit" key=${i}>
          <span class="mono small muted">${ddmm(s.started_at)}</span>
          ${s.snippets.map(
            (p, j) => html`<div class="quote" key=${j}>
              <span class="kind">${p.role === 'user' ? 'ты' : p.role === 'summary' ? 'итог' : 'echo'}</span> ${p.text}
            </div>`,
          )}
        </div>`,
      )}
    </div>`}
  `;
}
