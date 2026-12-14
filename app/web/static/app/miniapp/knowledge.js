// Знания: the lens garden (Сад) and research (Исследования), both the Mini
// App's own endpoints (app/web/miniapp_knowledge.py). Paid actions say what
// quota is left; every reply is the chat command's own text, shown as a toast.
// Results of a run still arrive in the Telegram chat.
import { html } from '../html.js';
import { useState } from '../../vendor/hooks.module.js';
import { get, post, failText } from './api.js';
import { useLoad } from './load.js';
import { haptic } from './tg.js';
import { Icon, Loading, ddmm, say } from './ui.js';

async function act(path, body, reload) {
  const res = await post(path, body);
  const message = res.data && res.data.message;
  if (!res.ok) {
    haptic('error');
    say(message || failText(res));
    if (res.status === 409) await reload();
    return false;
  }
  haptic('success');
  if (message) say(message);
  await reload();
  return true;
}

export function Knowledge({ overview }) {
  const features = overview ? overview.features : {};
  const segments = [features.garden && ['garden', 'Сад'], features.research && ['research', 'Исследования']].filter(Boolean);
  const [picked, setSegment] = useState(null);
  if (segments.length === 0) return html`<div class="note">Сад и исследования выключены на сервере.</div>`;
  const segment = segments.some(([key]) => key === picked) ? picked : segments[0][0];

  return html`
    ${segments.length > 1 &&
    html`<div class="seg" role="tablist">
      ${segments.map(
        ([key, label]) => html`<button key=${key} role="tab" aria-pressed=${segment === key} aria-selected=${segment === key}
          onClick=${() => setSegment(key)}>${label}</button>`,
      )}
    </div>`}
    ${segment === 'garden' && html`<${Garden} />`}
    ${segment === 'research' && html`<${Research} />`}
  `;
}

// --- Сад ----------------------------------------------------------------------

const STATUS_MARK = {
  done: 'сделал · проверь или дождись следующего сада',
  dismissed: 'не нужно',
};

function Garden() {
  const { data, failed, reload } = useLoad(get, ['/api/miniapp/garden']);
  const [busy, setBusy] = useState(false);
  if (!data) return failed ? html`<div class="note">Не загрузилось</div>` : html`<${Loading} />`;
  const [garden] = data;

  async function run(path) {
    setBusy(true);
    await act(path, {}, reload);
    setBusy(false);
  }

  const open = garden.gaps.filter((g) => g.status === 'open' || g.status === 'researched');
  const decided = garden.gaps.filter((g) => g.status === 'done' || g.status === 'dismissed');

  return html`
    <section class="stack">
      <div class="label">
        <span>${garden.week ? html`Неделя <span class="mono">${garden.week}</span> · открыто <span class="mono">${garden.open}</span>` : 'Сада ещё не было'}</span>
        <button class="link" disabled=${busy} onClick=${() => run('/api/miniapp/garden/now')}>Сад сейчас</button>
      </div>
      ${open.length === 0
        ? html`<div class="list"><div class="empty">Открытых пробелов нет.</div></div>`
        : html`<div class="list">${open.map((g) => html`<${Gap} key=${g.id} gap=${g} busy=${busy} run=${run} left=${garden.research_left} applyLeft=${garden.apply_left} draftLeft=${garden.draft_left} />`)}</div>`}
      ${garden.last_run_at && html`<div class="note">Последний сад — <span class="mono">${ddmm(garden.last_run_at, garden.timezone)}</span>. Раз в неделю, итог приходит и в чат.</div>`}
    </section>
    ${decided.length > 0 &&
    html`<section class="stack">
      <div class="label">Отмечено на этой неделе</div>
      <div class="list">${decided.map((g) => html`<${Gap} key=${g.id} gap=${g} busy=${busy} run=${run} />`)}</div>
    </section>`}
  `;
}

function GapHead({ gap }) {
  return html`
    <span class="kind">${gap.kind_label}${gap.again ? ' · снова' : ''}</span>
    <span class="gap-titles">${gap.titles.map((t, i) => html`${i > 0 ? ' ↔ ' : ''}«${t}»`)}</span>
    ${gap.title && html`<span class="row-sub">→ ${gap.title}</span>`}
    ${gap.detail && html`<span class="row-sub">${gap.detail}</span>`}
  `;
}

// L6a: where a link gap's line, or a missing note's draft, stands.
const ASSIST_MARK = {
  link: {
    queued: 'пишу строку связи…',
    ready: 'строка готова',
    writing: 'строка готова',
    written: 'строка дописана в обе заметки',
  },
  note: {
    queued: 'набрасываю заметку…',
    ready: 'набросок готов',
    writing: 'набросок готов',
    written: 'набросок записан в Inbox',
  },
};

function Gap({ gap, busy, run, left, applyLeft, draftLeft }) {
  const base = `/api/miniapp/garden/gaps/${gap.id}`;
  // «Записать» asks «Точно?» here before anything reaches the vault.
  const [confirming, setConfirming] = useState(false);
  const assist = gap.assist;
  const marks = assist ? ASSIST_MARK[assist.kind] || ASSIST_MARK.link : null;
  let state = null;
  if (gap.status === 'done' && assist && assist.status === 'written') state = marks.written;
  else if (gap.status === 'done' || gap.status === 'dismissed') state = STATUS_MARK[gap.status];
  else if (assist && marks[assist.status]) state = marks[assist.status];
  else if (gap.research === 'running') state = 'исследую…';
  else if (gap.research === 'ready' && !gap.can_settle) state = 'исследовано · итог придёт в чат';
  else if (gap.research === 'spent') state = 'исследовано · ничего не записано';
  else if (gap.research === 'adopted') state = 'записано в Inbox';

  return html`<div class="hit">
    <${GapHead} gap=${gap} />
    ${state && html`<span class="small muted">— ${state}</span>`}
    ${gap.can_settle &&
    html`<div class="stack">
      ${gap.cards.map(
        (c) => html`<div class="quote small" key=${c.id}>• ${c.text} <span class="muted">(${c.domain})</span></div>`,
      )}
      ${gap.hidden > 0 && html`<span class="small muted">скрыто: ${gap.hidden}</span>`}
      <div class="btns">
        <button class="btn primary" disabled=${busy} onClick=${() => run(`${base}/adopt`)}>В Inbox</button>
        <button class="btn ghost" disabled=${busy} onClick=${() => run(`${base}/reject`)}>Не нужно</button>
      </div>
    </div>`}
    ${assist && assist.status === 'failed' && gap.status === 'open' &&
    html`<span class="small muted">— ${assist.kind === 'note' ? 'набросок' : 'строка'} не получилась: ${assist.error}</span>`}
    ${assist && assist.kind === 'note' && assist.can_write && assist.text &&
    html`<div class="stack">
      <div class="quote small pre">${assist.text}</div>
      <span class="small muted">Запишу в Inbox как «${gap.title}». Отменить потом: /lens undo</span>
      <div class="btns">
        <button class="btn primary" disabled=${busy} onClick=${() => run(`${base}/write`)}>В Inbox</button>
        <button class="btn ghost" disabled=${busy} onClick=${() => run(`${base}/discard`)}>Не нужно</button>
      </div>
    </div>`}
    ${assist && assist.kind !== 'note' && assist.can_write && assist.text &&
    html`<div class="stack">
      <div class="quote small">[[${gap.titles[1]}]] — ${assist.text} <span class="muted">(в «${gap.titles[0]}»)</span></div>
      <div class="quote small">[[${gap.titles[0]}]] — ${assist.text} <span class="muted">(в «${gap.titles[1]}»)</span></div>
      ${confirming
        ? html`<span class="small">Точно? Допишу в «${gap.titles[0]}» и «${gap.titles[1]}» — в конец текста, а если у заметок разные domain, в «Мостики».</span>
            <div class="btns">
              <button class="btn primary" disabled=${busy} onClick=${() => { setConfirming(false); run(`${base}/write`); }}>Да, записать</button>
              <button class="btn ghost" disabled=${busy} onClick=${() => setConfirming(false)}>Нет</button>
            </div>`
        : html`<div class="btns">
            <button class="btn primary" disabled=${busy} onClick=${() => setConfirming(true)}>Записать</button>
            <button class="btn ghost" disabled=${busy} onClick=${() => run(`${base}/discard`)}>Не нужно</button>
          </div>`}
    </div>`}
    ${gap.can_decide &&
    html`<div class="btns">
      <button class="btn" disabled=${busy} onClick=${() => run(`${base}/done`)}>Сделал</button>
      <button class="btn ghost" disabled=${busy} onClick=${() => run(`${base}/dismiss`)}>Не нужно</button>
      ${gap.can_research &&
      html`<button class="btn ghost" disabled=${busy || left === 0} onClick=${() => run(`${base}/research`)}>Исследовать · ${left}</button>`}
      ${gap.can_check &&
      html`<button class="btn ghost" disabled=${busy} onClick=${() => run(`${base}/check`)}>Проверить</button>`}
      ${gap.can_apply &&
      html`<button class="btn ghost" disabled=${busy || applyLeft === 0} onClick=${() => run(`${base}/apply`)}>Применить · ${applyLeft}</button>`}
      ${gap.can_draft &&
      html`<button class="btn ghost" disabled=${busy || draftLeft === 0} onClick=${() => run(`${base}/draft`)}>Набросать · ${draftLeft}</button>`}
    </div>`}
    ${gap.status === 'done' && gap.can_check &&
    html`<div class="btns">
      <button class="btn ghost" disabled=${busy} onClick=${() => run(`${base}/check`)}>Проверить</button>
    </div>`}
  </div>`;
}

// --- Исследования --------------------------------------------------------------

const PACKET_LABELS = { forums: 'форумы', guides: 'гайды', ref: 'справка' };
const JOB_STATUS = {
  queued: 'в очереди',
  running: 'идёт',
  done: 'готово',
  failed: 'не вышло',
  cancelled: 'отменено',
};

function left(q) {
  return Math.max(0, q.limit - q.used);
}

function Research() {
  const { data, failed, reload } = useLoad(get, ['/api/miniapp/research']);
  const [busy, setBusy] = useState(false);
  const [packet, setPacket] = useState(null);
  const [studyPacket, setStudyPacket] = useState(null);
  const [topic, setTopic] = useState('');
  const [query, setQuery] = useState('');
  const [url, setUrl] = useState('');
  if (!data) return failed ? html`<div class="note">Не загрузилось</div>` : html`<${Loading} />`;
  const [r] = data;
  const pick = (p) => (p && r.packets.includes(p) ? p : r.packets[0]);
  const pk = pick(packet);
  const spk = pick(studyPacket);
  const manualLeft = left(r.quotas.manual);
  const studyLeft = left(r.quotas.study);
  const readLeft = left(r.quotas.read);

  async function run(path, body, after) {
    setBusy(true);
    const ok = await act(path, body || {}, reload);
    setBusy(false);
    if (ok && after) after();
  }

  return html`
    <div class="note">Сегодня: поиск по темам <span class="mono">${r.quotas.manual.used}/${r.quotas.manual.limit}</span> ·
      по запросу <span class="mono">${r.quotas.study.used}/${r.quotas.study.limit}</span> ·
      чтение <span class="mono">${r.quotas.read.used}/${r.quotas.read.limit}</span></div>

    <section class="stack">
      <div class="label">
        <span>Темы · <span class="mono">${r.topics.length}/${r.topics_max}</span></span>
        <button class="link" disabled=${busy} onClick=${() => run('/api/miniapp/research/suggest')}>Предложить темы</button>
      </div>
      <div class="list">
        ${r.topics.length === 0 && html`<div class="empty">Тем нет. Добавь первую ниже или попроси предложить.</div>`}
        ${r.topics.map(
          (t) => html`<div class="row" key=${t.id}>
            <span class="row-text">${t.text}
              <span class="row-sub">${PACKET_LABELS[t.packet] || t.packet}${t.last_run_at ? html` · искал <span class="mono">${ddmm(t.last_run_at, r.timezone)}</span>` : ''}</span>
            </span>
            <span class="row-end">
              <button class="icon-btn ok" aria-label="Искать эту тему" disabled=${busy || manualLeft === 0}
                onClick=${() => run('/api/miniapp/research/run', { topic_id: t.id })}><${Icon} name="play" /></button>
              <button class="icon-btn" aria-label="Убрать тему" disabled=${busy}
                onClick=${() => run(`/api/miniapp/research/topics/${t.id}/retire`)}><${Icon} name="x" /></button>
            </span>
          </div>`,
        )}
      </div>
      ${r.topics.length > 0 &&
      html`<button class="btn primary block" disabled=${busy || manualLeft === 0} onClick=${() => run('/api/miniapp/research/run', {})}>
        Искать следующую · осталось ${manualLeft}</button>`}
    </section>

    ${r.packets.length > 0 &&
    r.topics.length < r.topics_max &&
    html`<section class="stack">
      <div class="label">Новая тема</div>
      <${Packets} packets=${r.packets} value=${pk} onChange=${setPacket} />
      <div class="line">
        <input class="field" value=${topic} maxlength="100" placeholder="Новая тема" aria-label="Новая тема"
          onInput=${(e) => setTopic(e.currentTarget.value)} />
        <button class="btn" disabled=${busy || !topic.trim()}
          onClick=${() => run('/api/miniapp/research/topics', { packet: pk, text: topic }, () => setTopic(''))}>Добавить</button>
      </div>
    </section>`}

    ${r.packets.length > 0 &&
    html`<section class="stack">
      <div class="label">Найти по запросу</div>
      <${Packets} packets=${r.packets} value=${spk} onChange=${setStudyPacket} />
      <div class="line">
        <input class="field" value=${query} maxlength="200" placeholder="Что найти" aria-label="Что найти"
          onInput=${(e) => setQuery(e.currentTarget.value)} />
        <button class="btn" disabled=${busy || !query.trim() || studyLeft === 0}
          onClick=${() => run('/api/miniapp/research/study', { packet: spk, topic: query }, () => setQuery(''))}>Найти · ${studyLeft}</button>
      </div>
    </section>`}

    <section class="stack">
      <div class="label">Прочитать страницу</div>
      <div class="line">
        <input class="field mono" type="url" value=${url} placeholder="https://…" aria-label="Адрес страницы"
          inputmode="url" autocomplete="off" spellcheck="false" onInput=${(e) => setUrl(e.currentTarget.value)} />
        <button class="btn" disabled=${busy || !url.trim() || readLeft === 0}
          onClick=${() => run('/api/miniapp/research/read', { url }, () => setUrl(''))}>Читать · ${readLeft}</button>
      </div>
    </section>

    ${r.sites && html`<${Sites} reloadResearch=${reload} />`}

    ${r.cards.length > 0 &&
    html`<section class="stack">
      <div class="label"><span>Карточки · <span class="mono">${r.cards_total}</span></span></div>
      <div class="list">
        ${r.cards.map(
          (c) => html`<div class="hit" key=${c.id}>
            <span class="quote">${c.text}</span>
            ${c.quote && html`<span class="row-sub">«${c.quote}»</span>`}
            <span class="line">
              <span class="kind">${c.domain}</span>
              <span class="row-end btns">
                <button class="btn" disabled=${busy} onClick=${() => run(`/api/miniapp/research/cards/${c.id}/adopt`)}>В приёмы</button>
                <button class="icon-btn" aria-label="Убрать" disabled=${busy} onClick=${() => run(`/api/miniapp/research/cards/${c.id}/reject`)}><${Icon} name="x" /></button>
              </span>
            </span>
          </div>`,
        )}
      </div>
      ${r.cards_total > r.cards.length && html`<div class="note">Остальные — /notes в чате.</div>`}
    </section>`}

    ${r.jobs.length > 0 &&
    html`<section class="stack">
      <div class="label">Последние запуски</div>
      <div class="list">
        ${r.jobs.map(
          (j) => html`<div class="row" key=${j.id}>
            <span class="row-text">${j.kind === 'read' ? 'Чтение страницы' : j.query || 'Поиск'}
              <span class="row-sub"><span class="mono">${ddmm(j.created_at, r.timezone)}</span> · ${JOB_STATUS[j.status] || j.status}${j.cards ? ` · карточек ${j.cards}` : ''}</span>
            </span>
          </div>`,
        )}
      </div>
      <div class="note">Итог каждого запуска приходит в чат.</div>
    </section>`}
  `;
}

// Сайты пакетов (RESEARCH_SOURCES_ENABLED): what each packet may search, the
// owner's own additions and removals, and the candidates found off the list
// or by «Подобрать сайты». Nothing joins a packet without a tap here or in
// the chat.
const ORIGIN_MARK = { env: 'из настроек', add: 'добавлен' };
const CANDIDATE_MARK = { filtered: 'встречался в поиске', suggested: 'подобран' };

function Sites({ reloadResearch }) {
  const { data, failed, reload } = useLoad(get, ['/api/miniapp/research/sites']);
  const [busy, setBusy] = useState(false);
  const [picked, setPicked] = useState(null);
  const [domain, setDomain] = useState('');
  if (!data) return failed ? html`<div class="note">Сайты не загрузились</div>` : html`<${Loading} />`;
  const [s] = data;
  const names = s.packets.map((p) => p.name);
  const name = names.includes(picked) ? picked : names[0];
  const p = s.packets.find((x) => x.name === name);
  const suggestLeft = left(s.suggest);
  const both = async () => {
    await reload();
    await reloadResearch();
  };

  async function run(path, body, after) {
    setBusy(true);
    const ok = await act(path, body || {}, both);
    setBusy(false);
    if (ok && after) after();
  }

  return html`
    <section class="stack">
      <div class="label">
        <span>Сайты пакетов · <span class="mono">${p.domains.length}/${p.cap}</span></span>
        <button class="link" disabled=${busy || suggestLeft === 0}
          onClick=${() => run(`/api/miniapp/research/sites/${name}/suggest`)}>Подобрать сайты · ${suggestLeft}</button>
      </div>
      <${Packets} packets=${names} value=${name} onChange=${setPicked} />
      <div class="list">
        ${p.domains.length === 0 && html`<div class="empty">В пакете нет сайтов. Добавь ниже или подбери.</div>`}
        ${p.domains.map(
          (d) => html`<div class="row" key=${d.domain}>
            <span class="row-text"><span class="mono">${d.domain}</span>
              <span class="row-sub">${ORIGIN_MARK[d.origin] || d.origin}</span>
            </span>
            <span class="row-end">
              <button class="icon-btn" aria-label="Убрать сайт" disabled=${busy}
                onClick=${() => run(`/api/miniapp/research/sites/${name}/remove`, { domain: d.domain })}><${Icon} name="x" /></button>
            </span>
          </div>`,
        )}
      </div>
      ${p.domains.length < p.cap &&
      html`<div class="line">
        <input class="field mono" value=${domain} maxlength="253" placeholder="example.com" aria-label="Новый сайт"
          inputmode="url" autocomplete="off" spellcheck="false" onInput=${(e) => setDomain(e.currentTarget.value)} />
        <button class="btn" disabled=${busy || !domain.trim()}
          onClick=${() => run(`/api/miniapp/research/sites/${name}/add`, { domain }, () => setDomain(''))}>Добавить</button>
      </div>`}
      ${p.removed.length > 0 && html`<div class="note">Убраны: <span class="mono">${p.removed.join(', ')}</span></div>`}
    </section>

    ${p.candidates.length > 0 &&
    html`<section class="stack">
      <div class="label"><span>Кандидаты · <span class="mono">${p.candidates.length}</span></span></div>
      <div class="list">
        ${p.candidates.map(
          (c) => html`<div class="row" key=${c.id}>
            <span class="row-text"><span class="mono">${c.domain}</span>
              <span class="row-sub">${c.why || CANDIDATE_MARK[c.origin] || c.origin}${c.seen > 1 ? ` · ×${c.seen}` : ''}</span>
            </span>
            <span class="row-end btns">
              <button class="btn" disabled=${busy || p.domains.length >= p.cap}
                onClick=${() => run(`/api/miniapp/research/candidates/${c.id}/add`, { epoch: c.epoch })}>Добавить</button>
              <button class="icon-btn" aria-label="Не предлагать" disabled=${busy}
                onClick=${() => run(`/api/miniapp/research/candidates/${c.id}/dismiss`, { epoch: c.epoch })}><${Icon} name="x" /></button>
            </span>
          </div>`,
        )}
      </div>
    </section>`}
  `;
}

function Packets({ packets, value, onChange }) {
  if (packets.length < 2) return null;
  return html`<div class="seg" role="group" aria-label="Где искать">
    ${packets.map(
      (p) => html`<button key=${p} aria-pressed=${value === p} onClick=${() => onChange(p)}>${PACKET_LABELS[p] || p}</button>`,
    )}
  </div>`;
}
