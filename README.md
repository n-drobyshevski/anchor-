# Echo

A private, single-user Telegram companion. Formerly **Anchor**: that name
stays as an alias everywhere below the surface — the package, env vars
(`ANCHOR_*`), database roles, the vault's `Anchor/` folder and `anchor:`
note labels, the plan files, and the Railway services. Only what the user
sees says Echo.

The mark (three circles, each smaller and fainter) is
`app/web/static/icon.svg`; the Telegram avatar is
`docs/brand/echo-avatar.png` (set it with BotFather's `/setuserpic`).
The visual reference (the "cybersyn" mood board) and the web UI's
palette are in [docs/brand/README.md](docs/brand/README.md).

## Status

Phases 1–6 are in the code on `main`, and so are the first two milestones of phase 8, the vault (phase 7, trackers and devices, has not started). Some of it is on by default; the
rest is switched on by env var and stays dark until then (no command,
no model call, no outbound).

| Area | Default | Switch |
|---|---|---|
| Chat, memory, proposals, check-in, welfare, outbound gate (phases 1–3) | on | — |
| Personality: mood, voice/nicknames, notebook, standing orders, weekly review, amendments, callbacks, debt queue, attention (phase 5) | on | — |
| Idle work: backfill, consolidate, reflect, prebrief, critique, canary (phase 6) | on | `IDLE_ENABLED` |
| Runtime model choice: `/menu` → Настройки → 🧠 Модели switches the OpenRouter model of each of nine roles (chat, summaries, checks, judge, garden, topics, research, deep work, welfare shadow) from Telegram, with no redeploy. A model is picked from a curated list or typed by id (checked with OpenRouter first), every switch asks «Точно?», and ↩️ «По умолчанию» goes back to the env model. Telegram only; the offline eval stays on env | on | `MODEL_CHOICES` (`id\|label\|caps;…`, default the four env models); `MODEL_CATALOG_TTL_H` (24) |
| Nightly encrypted backup (phase 6) | on, but records `not_configured` until set up | `BACKUP_ENABLED` + `BACKUP_AGE_RECIPIENT` + `BACKUP_S3_*`; needs `pg_dump` 18 in the image |
| Research loop: `/study`, `/read`, `/interests run`, cards, idle research (phase 4) | **off** | `RESEARCH_ENABLED`; `RESEARCH_JOBS_PER_DAY` (1) is the shared `/study` slot, `RESEARCH_MANUAL_PER_DAY` (3) is `/interests run`'s own |
| Heavy work on the Claude subscription (S1): research, the deep idle work and the weekly review, the lens garden and topic suggestions may run on `claude-sub/...` Claude models through the Claude Code CLI bundled with `claude-agent-sdk`, signed in to the owner's subscription (the one Relay runs on), so those calls cost nothing per token. Pick the model per role in 🧠 Модели or the Mini App («· подписка»); the chat, summaries, checks, judge and welfare shadow can never use it. When the subscription is near its limit the work waits for the reset; nothing falls back to OpenRouter. `/state` and the Mini App's Лимиты show the windows and today's calls | **off** | `CLAUDE_SUB_ENABLED` + `CLAUDE_CODE_OAUTH_TOKEN` (`claude setup-token`, docs/secrets.md); `RESEARCH_MODEL` and `DEEP_MODEL` (empty: `LLM_MODEL_SAFETY`) may name a `claude-sub/` model, as may `GARDEN_MODEL` and `INTEREST_SUGGEST_MODEL`; `CLAUDE_SUB_SKIP_PERCENT` (70): work waits from this share of the five-hour window; `CLAUDE_SUB_MAX_CALLS_PER_DAY` (60); `CLAUDE_SUB_TIMEOUT_S` (90); `CLAUDE_SUB_SEARCH_TURNS` (3) |
| Web search from chat (S2): `/web <вопрос>` answers from any public site in two to four sentences, each with a verbatim quote and a numbered source, out of character; with the auto switch, a detector that reads only your latest message may start the same search after its reply, and the answer comes as a separate «🔎» message. The persona never sees a page, a query or an answer | **off** | `WEB_SEARCH_ENABLED` (needs `RESEARCH_ENABLED`); `WEB_SEARCH_PER_DAY` (5, 0–50); `WEB_AUTO_ENABLED` (needs both), `WEB_AUTO_PER_DAY` (3, 0–20) and `WEB_AUTO_DETECT_PER_DAY` (20, 0–200) |
| Suggested research topics: `/interests suggest` (and once a week, unasked, an idle job) asks the model for a few topics drawn from your saved topics and, while the lens is on, the lens notes' titles and summaries; each comes with buttons «добавить», «добавить и искать» and ✖, and a topic exists only after a tap. The same batch goes out for both triggers, in Telegram only, under the usual quiet-hours holds | **off** (it lives under the research switch) | `RESEARCH_ENABLED`; `INTEREST_SUGGEST_PER_DAY` (2, 0–10) caps manual batches a day, `INTEREST_SUGGEST_MAX` (5, 1–8) the suggestions in one, `INTEREST_SUGGEST_MAX_CHARS` (6000, 2000–20000) the lens text the call reads, `INTEREST_SUGGEST_MAX_TOKENS` (1200, 500–4000) its answer, `INTEREST_SUGGEST_MODEL` (empty: `LLM_MODEL_SAFETY`) moves it to another model; `INTEREST_SUGGEST_WEEKLY` (true) is the weekly batch, which also needs `IDLE_ENABLED`; the lens text needs `LENS_ENABLED` |
| Packet sites (owner-approved): the `forums`, `guides` and `ref` packets grow by tap. A `/study` or `/interests run` search whose pages were all off its packet keeps those sites as candidates (domains only, no model call) and its failure line offers «➕ domain» for the three most seen and «Все кандидаты»; «💡 Подобрать сайты» (`/menu` → Исследования → 🌐 Сайты пакетов, or the Mini App) asks the research model, with web search, for sites that fit the packet and your saved topic names, and sends one message «domain — why» with «➕» / «✖». Nothing joins a packet without a tap; archive and proxy sites (web.archive.org, archive.ph, translate.goog, …) are refused, ✖ is never offered again. The Mini App (Знания → Исследования) lists each packet's sites, marked from settings or added, and can add, remove and decide candidates | **off** | `RESEARCH_SOURCES_ENABLED` (needs `RESEARCH_ENABLED`); at most 30 sites a packet (`guides` 5); 3 «Подобрать сайты» runs a day, on the research model and its subscription limits. Off: the packets are exactly `PACKET_FORUMS` / `PACKET_GUIDES` / `PACKET_REF` |
| Planner integration (P2–P4) | **off** | `PLANNER_ENABLED`, `PLANNER_INTENT` |
| Planner flows: each `PLANNER_SYNC` also asks the planner's `get_flows` for your own tasks grouped into streams (by tag) with an attention score; `/flows` shows them from the cache, the now-block gets at most one «Требует внимания» line, and `/task` takes `#теги` | **off** (needs `PLANNER_ENABLED`) | `PLANNER_FLOWS` |
| Board sync: your Kanban Starlane boards in the vault (`Work tasks.md` ⇄ planner tag `work`, `General tasks.md` ⇄ `general`) and the planner's tasks with that tag kept in step both ways, in the background after each planner sync (at most every 15 minutes): a new card becomes a tagged task, a new open task becomes a card, title, done and due date travel whichever side changed them (the planner wins when both did), and so does a card's lane: to the planner column of the same name in the board's own collection (made from the board's lanes on the first pass; tasks in no collection are moved into it), else by its role (the first lane is planned, the `**Complete**` lane done, any other in progress: the planner task's state), a card taken off the board takes the tag off its task, and a task that lost the tag loses its card. A card's nested checklist follows its task's subtasks (added, changed and removed either way; a subtask you take off the card is let go of in the planner, never deleted there), and its `after:` line (links, or plain card titles that Echo turns into links) follows the task's blockers (`blockedBy`), across boards. `/boards preview` shows what a pass would do first | **off** (needs `PLANNER_ENABLED`, the planner linked, a `VAULT_MODE` other than `off`, and the boards named under `task_boards` in `Anchor/settings.md`) | `BOARD_SYNC_ENABLED`; `BOARD_SYNC_TAGS` (JSON, board file name → tag; the default is the two above, a board with no entry is left alone); `BOARD_SYNC_COLLECTIONS` (JSON, board file name → planner collection; default `Work tasks.md` → `Work tasks`, `General tasks.md` → `General tasks`): each board's tasks live in that collection, made from the board's lanes when it is missing, and a card's lane goes to the column of the same name (else by role), a board with no entry keeps its tasks in no collection; `BOARD_SYNC_CREATES_PER_PASS` (20, 1–100) caps new planner tasks per pass; `BOARD_SYNC_QUIET_S` (180): a board edited less than this long ago is not written to (its changes still reach the planner); `PLANNER_SUPABASE_ANON_KEY` (public) turns on the planner's Sync with Obsidian button. Setup in [docs/vault-setup.md](docs/vault-setup.md) |
| Recall (R1): `/find <запрос>` and `/menu` → Память → «✏️ Найти в прошлом» search your own past conversations (Russian full-text: stemmed, every word required; chat and check-in messages and conversation summaries, never out-of-role ones). One entry per conversation, best first, with its date and up to two matching lines. Telegram only; the results go to you and never into the model's prompt, and the query is stored and logged nowhere | **off** | `RECALL_ENABLED`; `RECALL_MAX_SCENES` (5, 1–10) |
| Memory confirmation (R2): `/menu` → Память → «🙋 Спрашивать перед записью». With it on, the facts the extractor would have written to memory wait instead, and once a day, after the conversation has gone quiet (`SCENE_IDLE_HOURS`) and outside quiet hours, pause and `/quiet`, one card «Я бы запомнил:» lists them with ✓ / ✖ per item and «Все» / «Ничего»; only ✓ writes. Rules stay proposals and `/remember` is never held. See "R2 — memory confirmation" below | **off** | `MEMORY_CONFIRM_ENABLED` shows the switch (itself off until you turn it on); `MEMORY_CANDIDATE_TTL_DAYS` (3, 1–14), `MEMORY_CANDIDATE_MAX` (10, 1–10) |
| Skills (R3): once a week, from the summaries of at least three conversations and the week's notes (never the messages), the `skill_draft` idle kind may draft up to two methods that seemed to help you, «Когда <ситуация>: <что делать> — <почему>». Each comes as a card [Запомнить] [✏️ Править] [Нет]; only an adopted one becomes a technique in the prompt's «Приёмы (одобрены тобой)». A refinement of an adopted skill asks «Уточнить приём?» with the old and new line. `/skills` (also `/menu` → Память → «🧩 Приёмы») lists them with ✖, and the retired ones with ↩️. See "R3 — skills" below | **off** | `SKILLS_ENABLED` (drafting also needs `IDLE_ENABLED`); `SKILL_DRAFT_TTL_DAYS` (7, 1–30), `SKILLS_MAX_ACTIVE` (12, 1–50) |
| Web UI | **off** | `WEB_UI_ENABLED` |
| Telegram Mini App: the «Echo» button next to the input field opens three screens (Сегодня, Память, Настройки) over the chat, signed in by Telegram itself. Inside it, unlike the browser, the «Я бы запомнил» card, `/skills`, `/find`, «Продлить» and starting a check-in work; export, delete and opening a closed access window stay in the chat. See [docs/miniapp/README.md](docs/miniapp/README.md) | **off** | `MINIAPP_ENABLED` (needs `WEB_UI_ENABLED`, webhook mode, https); `MINIAPP_AUTH_MAX_AGE_S` (3600, 60–86400) |
| Welfare shadow: Jev (TypeSafe's typed-decision model, via OpenRouter) is asked the welfare question beside the classifier, recorded in `welfare_shadow`, never acted on. Compare offline with `python -m eval.welfare` | **off** | `WELFARE_SHADOW_MODEL` (e.g. `typesafe/jev-1.14`); `WELFARE_SHADOW_TIMEOUT_SECONDS` (3); also on/off from `/menu` → Настройки → 🧠 Модели → 🫀 Welfare-тень |
| Read-only access for grok.com | **off** | `GROK_ACCESS_ENABLED` (webhook mode) |
| Read-only access for claude.ai: an OAuth connector approved by a code typed into Telegram, reads only inside `/claude` windows; knowledge notes through `/claude library on` (C3), open for 14 days at a time | **off** | `CLAUDE_ACCESS_ENABLED` (webhook mode, https); the library also needs `/vault notes on` + `VAULT_KNOWLEDGE_ENABLED` |
| The vault: an Obsidian vault synced through a separate `vault` service (phase 8: `status`, `mirror`, and `sync`, where your edits come back) | **off** | `VAULT_MODE` + `VAULT_API_TOKEN`; setup in [docs/vault-setup.md](docs/vault-setup.md) |
| Vault notes: personal vs knowledge classes and consent (8e). Knowledge notes are indexed (chunked, secrets masked); personal notes are not, and nothing puts notes into a prompt | **off** | `/vault notes on` + `VAULT_KNOWLEDGE_ENABLED`; `VAULT_PERSONAL_ENABLED` has no reader |
| The lens (L1, L2): knowledge notes you mark `lens` (people and concepts) are kept whole with their link graph, and Claude Code can read them through the `anchor_lens` role. The weekly review picks the notes that fit its week and grounds its proposals in them (L2) | **off** | `LENS_ENABLED` (on top of the notes switches above); `LENS_CATALOG_MAX_NOTES` (300): above it the review does not use the lens and `/lens` warns; `LENS_ROUND_MAX_NOTES` (6, 1–12) and `LENS_ROUND_MAX_CHARS` (24000, 2000–100000) cap what one review round reads; Claude Code's access is `/lens code on` |
| The lens garden (L3): once a week an idle job looks for gaps in the lens (missing links, missing notes, tensions, bridges), sends one Telegram message with a button row per gap, and writes a report to `Anchor/Reports` | **off** | `LENS_GARDEN_ENABLED` (on top of `LENS_ENABLED`, and `VAULT_MODE` `mirror` or `sync`); `GARDEN_MAX_TOKENS` (4000, 1000–8000) caps the model's answer; `GARDEN_MODEL` (empty: `LLM_MODEL_SAFETY`) moves the garden alone to another model. Deploy the vault service first (docs/vault-setup.md) |
| The lens in reflection (L5): the idle reflection picks the lens notes that fit its draft notebook changes and may rephrase the draft's open threads on them (never observations about you); critique records which lens notes stood behind the replies it rated | **off** | `LENS_REFLECT_ENABLED` (on top of `LENS_ENABLED`) for the reflection; critique's ids need only `LENS_ENABLED`; the same `LENS_ROUND_MAX_NOTES` and `LENS_ROUND_MAX_CHARS` bound a reflection round, and its two extra calls count against `IDLE_JOB_USD_CAP` |
| «Применить» on a garden link (L6a): the garden's model writes one line on why the two lens notes connect, from those two notes only; a card shows it and asks «Точно?», and «Да, записать» writes `[[Other]] — line` into both notes, at the end of the text or under «## Мостики» when their domains differ (the vault's link grammar), through the vault service (compare-and-swap, `/lens undo` for 14 days). The Mini App's Сад does the same | **off** | `LENS_APPLY_ENABLED` (on top of `LENS_GARDEN_ENABLED`); `LENS_APPLY_PER_DAY` (5, 1–10); `VAULT_LENS_LINKS=true` on the vault service (docs/vault-setup.md, section 10) |
| «Набросать» on a garden missing note (L6a): the garden's model drafts a short knowledge note on the missing title from the lens notes that mention it (no web page, no other note); a card shows the draft, and «в Inbox» writes it into the vault's inbox (`Echo/Inbox`) under the missing title, so the next recheck closes the gap (`/lens undo` for 14 days). The Mini App's Сад does the same | **off** | `LENS_DRAFT_ENABLED` (on top of `LENS_GARDEN_ENABLED`); `LENS_DRAFT_PER_DAY` (3, 1–5: the inbox takes 20 Echo notes a day, research included); the input is capped by `LENS_ROUND_MAX_CHARS`. Deploy the vault service first (docs/vault-setup.md) |
| «Проверить» on a garden gap (L6a): the gap's recheck now, in code, on a tap -- closed when done, reopened in its message when a «сделал» was not, «пока не вижу» for ten minutes after a mark. No model, nothing sent anywhere, nothing written | with the garden | `LENS_GARDEN_ENABLED` |
| Lens research (L4): «исследовать» under a garden gap searches `PACKET_LENS` in the background, reads different publishers first (best kind of source first: reference work, Wikipedia, primary source, index), cross-checks each page's cards against the other publisher's page («подтверждает» / «противоречит», with a verbatim quote), sends the result as its own message, and «в Inbox» writes it as one knowledge note into the vault's inbox (`Echo/Inbox`); `/lens undo` takes the newest back | **off** | all of `RESEARCH_ENABLED`, `LENS_ENABLED`, `LENS_GARDEN_ENABLED` and `IDLE_ENABLED`; `PACKET_LENS` (7 domains by default, at most 12; empty turns it off); shares `/study`'s `RESEARCH_JOBS_PER_DAY` and `RESEARCH_JOB_USD_CAP`. Deploy the vault service first (docs/vault-setup.md) |
| The code window (CW1): a window you open from Telegram (`/vault code on`, for 1, 6 or 24 hours, optionally for named folders) during which Claude Code may list and read vault notes through `/code/v1` on the bot, over HTTPS. Every class except `never` and `Anchor/`; read-only; nothing stored or logged but counts; the first read of a window is announced in Telegram and the daily digest totals them | **off** | `CODE_ACCESS_ENABLED` (webhook mode on https, `VAULT_MODE` other than `off`) + `CODE_ACCESS_TOKEN_SHA256` (the sha256 of the token you give Claude Code) + `VAULT_CODE_ACCESS` on the vault service; `CODE_FILES_PER_WINDOW` (2000, 1–20000) caps a window's file reads. Deploy the vault service first (docs/vault-setup.md); setup in docs/claude-access.md |

Chat model `thedrummer/cydonia-24b-v4.1`; safety and JSON calls
`google/gemini-2.5-flash-lite`; eval judge `openai/gpt-4.1-nano`
(all via OpenRouter); welfare shadow, when on, `typesafe/jev-1.14` through
OpenRouter's Decisions API. These are the defaults env names; each can be
switched at run time from `/menu` → Настройки → 🧠 Модели (below), and
`/state` shows which ones differ from env. Why things are the way they are is in
[docs/decisions.md](docs/decisions.md); the phase plans
(`anchor-phase*-plan.md`) are the specifications.

## Commands

| Command | What it does | Gate |
|---|---|---|
| `/start` | Start | — |
| `/menu` | A rich card with in-body buttons (Bot API 10.1) that reaches every command, grouped by task: a status table on top (pause, quiet, focus, intensity, main action), «Чек-ин» and «Состояние», and eight sections — «Сегодня» (main action, focus, planner task/event), «Договорённости» (orders with a cadence picker, debts, weekly review), «Память», «Исследования» (topics, study, read, cards; with `RESEARCH_ENABLED`), «Знания» (vault, notes consent, link pruning, board sync, the lens; with `VAULT_MODE`), «Подключения» (planner, Claude, Grok, web sessions), «Настройки» and «Данные»; «Тишина» is its own card, reachable from the menu and from «Настройки», which also holds «🧠 Модели» (below). A section whose feature is off is hidden. Every switch shows only the button that changes its current state and re-renders in place; every section ends with «‹ назад» and «✕ Закрыть». A button marked ✏️ **asks for text**: the next message you send runs that command (`✏️ Запомнить` → `/remember <ваш текст>`), is not treated as chat and never reaches the model; the prompt ends after `MENU_PROMPT_TTL_MIN` minutes (10), on «✕ Отмена», on any command, menu tap or pause word, and then text is ordinary chat again. A button marked ⚠️ **asks «Точно?»** first, and its «Да» works once (a double tap runs the command once). The sensitive acts — `/export`, `/delete`, `/grok`, `/planner_link`, `/lens code on`, `/claude connect`, `/weblogout`, `/find`, `/skills`, the Claude undo and disconnect — are buttons in Telegram only; the web chat never shows them and refuses them if forged. Typing any command still works exactly as before. `/start` also adds a persistent «☰ Меню» button | — |
| `/menu` → Настройки → 🧠 Модели | The model of each LLM role: «Чат», «Сводки», «Проверки» (strict JSON: welfare, memory, command parsing, the idle jobs), «Судья», «Сад», «Темы», «Исследования» (research, `/web` and its detector), «Глубокие» (reflection, the weekly review, skill drafting) and «Welfare-тень» (can be switched «выкл»). A role's card lists the models from `MODEL_CHOICES` that suit it, with prices per 1M tokens, ✏️ «Своя модель» (the next message is an OpenRouter id, which is checked first: it exists, it can return strict JSON with a temperature where the role needs it, one of its providers keeps no prompts, the judge is not the chat's model, a welfare-shadow id answers the Decisions API; otherwise a one-line reason), and ↩️ «По умолчанию» while the role is switched. Every pick, and the reset, asks «Сменить модель … на …?» with the price first; «Да» works once and the next request already uses the model. «Сад» and «Темы» run on the checks model unless env names one for them, follow a «Проверки» switch, and are set apart in their own card. The choice survives a restart; `/export` includes it and `/delete` puts every role back on its env model. Telegram only: the web chat never shows it and refuses it if forged (the Mini App's Настройки › Модели offers the same list, without «Своя модель»). The cost OpenRouter reports for a call still decides the spend; the stored price is used only when it reports none. With `ANTHROPIC_API_KEY` set, every prose and JSON role also lists Claude Opus 5.5, Sonnet 5.5 and Haiku 5.5 (`anthropic-api/...`): those calls go straight to Anthropic's Messages API, not OpenRouter (docs/privacy.md), and are priced from Anthropic's list prices. With `CLAUDE_SUB_ENABLED`, «Сад», «Темы», «Исследования» and «Глубокие» also list the same three models on the Claude subscription (`claude-sub/...`, marked «подписка», no price): those calls go through the subscription and are ledgered at $0 (S1) | `MODEL_CHOICES`, `MODEL_CATALOG_TTL_H`, `ANTHROPIC_API_KEY` (optional), `CLAUDE_SUB_ENABLED` (optional) |
| `/state` | Current state: persona version, intensity, streak, mood, debts, spend, idle, backup, with `CLAUDE_SUB_ENABLED` a «Подписка» line (the five-hour and weekly windows, today's calls against the cap with their API-price equivalent, and «на лимите до …» while work waits), and one «Модель «…»» line per role, marked «· изменена» when it is not the model env names; a rich message with a 🔄 Обновить refresh button | — |
| `/out`, `/in` | Pause the persona / come back | — |
| `/remember`, `/memories`, `/forget`, `/pin`, `/unpin` | Memory | — |
| `/find <запрос>` | Search your past conversations: one entry per conversation, with its date and up to two matching lines (see "R1 — recall" below). Telegram only | `RECALL_ENABLED` |
| `/skills` | The skills you adopted, with ✖ to forget one; the drafts waiting on a card; the retired ones, with ↩️ to bring one back (see "R3 — skills" below). Telegram only | `SKILLS_ENABLED` |
| `/checkin` | The day's check-in | — |
| `/due` | Main action (also the open focus debt); a bare `/due` clears it, and `/menu` → Сегодня asks «Снять главное?» before doing that | — |
| `/paid` | Debts: list, `/paid N` closes one | — |
| `/focus`, `/quiet`, `/tz` | Focus on/off, quiet for a while, time zone; focus is in `/menu` → Сегодня, quiet and the time zone in → Настройки | — |
| `/intensity` | How hard the persona pushes, 1 (gentler) to 5 (stricter); bare shows the current value; also «Мягче»/«Строже» in `/menu` → Настройки | — |
| `/mind` | Anchor's notebook | — |
| `/order`, `/orders` | Standing orders: add, list | — |
| `/review` | Weekly review | — |
| `/amendments` | Adopted persona amendments | — |
| `/digest`, `/digest 7d` | What idle work did in the last day / week; undo | idle work itself: `IDLE_ENABLED` |
| `/interests` | Topics for background research: bare lists them (each topic has a [✖] button to remove it), `add`, and `run [номер]`, which searches one saved topic now instead of waiting for an idle slot (bare takes the topic idle research would take next; a number, or `#3`, takes that one from the list). Queues the same job as `/study`, so the worker sends «Готово: N карточек. /notes» when it ends (dropped, not deferred, in quiet hours, under a pause or `/quiet`; the cards are in `/notes` either way). Takes its own daily quota, `RESEARCH_MANUAL_PER_DAY`, so it never spends the `/study` slot; the money caps (`RESEARCH_JOB_USD_CAP`, `DAILY_USD_CAP`) still apply. A topic whose packet has no domains configured (`guides` until `PACKET_GUIDES` is set) is refused, and a bare run skips it. `suggest` asks the model for a few topics to add (Telegram only): it answers «Подбираю темы. Пришлю, когда будут.» and sends one message, `1. «тема» [packet] — почему`, with the buttons `N · добавить`, `N · добавить и искать` (adds the topic and runs it as `run` does, on `RESEARCH_MANUAL_PER_DAY`) and `N · ✖` (not offered again); nothing is saved or searched until a tap. A finished batch held back by quiet hours is re-sent by the next `suggest` rather than made again; a day's limit is `INTEREST_SUGGEST_PER_DAY`. Once a week, if you have a topic or an active lens, a batch also arrives unasked (`INTEREST_SUGGEST_WEEKLY`) | the research itself: `RESEARCH_ENABLED` |
| `/privacy` | What is stored and for how long | — |
| `/export`, `/delete` | Export everything / delete everything, backups included | Telegram only |
| `/grok`, `/revoke` | Open read-only access for grok.com / close it (and Claude's windows) | `/grok`: `GROK_ACCESS_ENABLED`; `/revoke` always works |
| `/claude`, `/claude connect <code>`, `/claude disconnect` | Claude's connection status and a read window; approve a connection with the code from the claude.ai page; end it | `CLAUDE_ACCESS_ENABLED` |
| `/claude library on`, `/claude library off` | Let Claude search your knowledge notes without a window, for 14 days (`CLAUDE_LIBRARY_WINDOW_DAYS`) or until the connection ends; the day before it lapses a message offers «Продлить», and `on` again extends it from now; at the end reading and writing both turn off; off by default; also a toggle in `/menu` → Подключения → Claude | `CLAUDE_ACCESS_ENABLED` |
| `/claude library write on`, `/claude library write off` | Let Claude edit, create and rename your knowledge notes (needs the library switch on); off by default; also a toggle in `/menu` → Подключения → Claude | `CLAUDE_ACCESS_ENABLED` |
| `/claude undo`, `/claude undo all` | Undo Claude's latest batch of note changes, or everything from the last 24 hours | `CLAUDE_ACCESS_ENABLED` |
| `/study`, `/read`, `/notes`, `/card`, `/adopt`, `/reject` | Research loop | `RESEARCH_ENABLED` |
| `/web <вопрос>` | A short answer from any public site, two to four sentences, each with its quote and a numbered source; «💾 Сохранить карточкой» keeps them as techniques. Its own daily quota (`WEB_SEARCH_PER_DAY`, 5); also in `/menu` → Исследования. On a busy subscription it answers «Подписка на лимите до HH:MM — поищу тогда» and searches then | `RESEARCH_ENABLED` + `WEB_SEARCH_ENABLED` |
| `/plan`, `/planner`, `/planner_link`, `/task`, `/event`, `/done` | Planner; all six are in `/menu` (Сегодня, Подключения → Планер), `/planner_link` after a «Точно?» | `PLANNER_ENABLED` |
| `/flows` | Your tasks gathered into streams (by tag): per stream the open, overdue and needs-attention counts and the nearest deadline, then up to three tasks that need attention with «просрочено / сегодня / завтра / через N дн.». Reads only the cached snapshot (never a live call), so it can say the data is stale. A button in `/menu` → Сегодня | `PLANNER_ENABLED` + `PLANNER_FLOWS` |
| `/flows notes`, `/flows notes undo` | Writes (or refreshes) one note per tag stream into your vault, in `<echo_inbox>/Streams`: counts, the nearest deadline and the tasks that need attention, with absolute dates. Only on this command, never in the background. Telegram only. A note you edited by hand is left alone and counted as skipped. `undo` takes the last such write back, and only the last | `PLANNER_FLOWS` + a `VAULT_MODE` other than `off` |
| `/boards` | Board sync's status from what is stored: per board the paired cards (and how many wait on a title that cannot be carried), the last pass's time and outcome, its conflicts and skipped titles; and what is not set up (the flag, the vault, the planner link, no board named in `Anchor/settings.md`). In `/menu` → Знания once the flag is on; Telegram only | `PLANNER_ENABLED` + a `VAULT_MODE` other than `off` |
| `/boards preview` | A dry run: reads the boards and the planner, works out the pass, and replies with counts (cards to add, change, remove, give an id; tasks to create, change, untag; subtasks to add, change, remove, create in the planner, let go of; dependencies to change; cards or tasks to move between lanes or states; the board's planner collection to make and tasks to move into it; pairs by title, including open planner tasks with no tag that take the board's tag instead of being duplicated; conflicts; skipped titles) while writing nothing anywhere. Works with `BOARD_SYNC_ENABLED` off: check the first pairing with it before you turn the flag on. Telegram only | `PLANNER_ENABLED` + the planner linked + a `VAULT_MODE` other than `off` |
| `/boards now`, `/boards undo` | Run one pass right away (the reply comes when it is done). A background pass that would remove more than three cards or untag more than three tasks, and more than half of a board's pairs, holds those removals back and says so; `now` runs without that guard. `undo`: take back the last board write through the vault service's undo, one level only, like `/flows notes undo`. Undo does **not** undo the planner side (tasks created, changed or untagged stay), and it forgets that write's pairs, so the next pass pairs them again by title and may redo the same changes — turn the flag off first if you do not want that. Telegram only | `now`: `BOARD_SYNC_ENABLED`; `undo`: the vault service |
| Sync with Obsidian (the planner's MCP app) | A button in the planner's Flows app that runs one pass now, like `/boards now` but keeping the guard, and shows its counts; the result also arrives here in Telegram. The planner forwards your own planner sign-in, and Echo accepts it only for the planner account it is linked to (docs/decisions.md, "Manual pass from the planner") | `BOARD_SYNC_ENABLED` + the planner linked + `PLANNER_SUPABASE_ANON_KEY` (the planner's public anon key); the planner side needs `ECHO_BOARD_SYNC_URL=https://<echo-host>/planner/board-sync` |
| `/vault` | Vault status: is the sync running, how many facts are in Obsidian, how many notes of each class, and up to five files that need attention | `VAULT_MODE` |
| `/vault notes on`, `/vault notes off` | Let Anchor read your classified notes / forget everything read from them. `on` lasts 14 days (`NOTES_WINDOW_DAYS`): the day before, a message offers «Продлить»; at the end it lapses exactly as `off` (the index, lens notes and garden are deleted); `on` again extends it from now; also a toggle in `/menu` → Знания | — |
| `/lens` | The lens: on or off, how many notes (people, concepts), a warning over `LENS_CATALOG_MAX_NOTES`, whether Claude Code may read it, reads today, and «последний разбор: <date>, <outcome>» for the review's last lens round; «Последняя рефлексия с линзой: <date>, <outcome>» once the reflection has used it; with the garden, «Сад: <дата>, открыто N»; with research in flight, «Исследования: идёт N, ждут решения M» | — (the lens itself: `LENS_ENABLED`) |
| `/lens undo` | Take back Echo's newest note in the inbox (L4), if under 14 days old and not edited since; Telegram only | the vault service |
| `/graph` | Footer link pruning: a dry run of which `## Связи` footer links can go (footer-only pairs that keep a shared neighbour), sent as a Markdown report with «применить»; also ghost links, orphans, small components. Runs weekly by itself; Telegram only | the vault service; `GRAPH_PRUNE_ENABLED` |
| `/graph apply <hash>` · `/graph undo` | Apply exactly the plan with that hash (refused if any note changed since), as one undoable Echo changeset; undo the newest pruning (14 days) | the vault service |
| `/lens garden now` | Run this week's lens garden now instead of waiting for an idle slot: skips only the inactivity wait, the idle window and the garden's own 168-hour/unchanged rules; keeps the pause, the welfare cooldown, every budget row and once per ISO week. The garden message follows under its usual holds; Telegram only | `LENS_GARDEN_ENABLED` |
| `/lens research now` | Run the lens research a tap on «исследовать» queued, instead of waiting for an idle slot: skips only the inactivity wait, the idle window and the kind's once-a-day limit, and is never preempted; keeps the pause, the welfare cooldown, `busy` and every budget row. Takes no quota of its own (the /study quota went at the tap). The result message follows under its usual holds; Telegram only | `RESEARCH_ENABLED`, `LENS_GARDEN_ENABLED`, `PACKET_LENS` |
| `/lens code on`, `/lens code off` | Let Claude Code log in as `anchor_lens` and read lens notes, which of them each review or reflection round picked (never the review's explanation) and the garden's proposals / close that login and end its open sessions; Telegram only | the role must exist (docs/claude-access.md) |
| `/vault code` | The code window: whether it is on, whether the vault service's switch is on, and the open window (until when, which folders, files read of `CODE_FILES_PER_WINDOW`) or when the last one closed. Not the `/lens code` door | `CODE_ACCESS_ENABLED` |
| `/vault code on [1h\|6h\|24h] [папка; папка]` | Ask for a window for Claude Code: a card says how many notes it opens (the folders given, up to 8, or the whole vault except `Anchor/` and `never`), for how long (default 1h), and nothing opens until «Открыть». Telegram only (the web chat refuses `/vault code` and its buttons) | `CODE_ACCESS_ENABLED` + `VAULT_CODE_ACCESS` on the vault service |
| `/vault code off` | Close the open window now; Telegram only | `CODE_ACCESS_ENABLED` |
| `/weblogout` | End every web session; Telegram only (typed in the web chat it is refused) | `WEB_UI_ENABLED` |

The rest of this file is the build history, milestone by milestone,
followed by setup, tests and deploy.

## History

Phase 1 proved the intake path is safe and exactly-once: a
secret-verified webhook that accepts updates only from
`ALLOWED_CHAT_ID` in a private chat, stores them durably with dedup,
and a single-concurrency worker that drains the queue into aiogram,
runs the persona turn against OpenRouter (model
`thedrummer/cydonia-24b-v4.1`), and replies — with pause-word/`/out`
handling and a daily USD spend cap in place.

Milestone 2a adds the machinery Phase 2 is built on:

- **A generic job queue** (`job` table, `app/db/jobs.py`). Phase 1's
  inbound-update queue and this one are the same claim/complete/fail/
  recover code, parameterized (`app/db/queue.py`). The worker claims
  inbound updates first and only then a due job, so background work
  never delays a reply.
- **Scenes** (`scene` table, `app/core/scene.py`). Silence longer than
  `SCENE_IDLE_HOURS` closes the open scene and queues a cheap-model
  summary of it; every `message` row now carries `scene_id` and a
  `kind` (`chat|checkin|welfare|canned|system`).
- **A background LLM provider**, sharing one HTTP client with the chat
  provider. It runs the same model today (`LLM_MODEL_CHEAP`) but has
  its own price triple, so `compute_cost` is genuinely model-aware and
  the background model can be swapped with one env var.

Milestone 2b makes it remember:

- **Durable memory** (`memory` table, `app/core/memory.py`). Facts
  survive across sessions, are retrieved per turn by trigram similarity,
  deduped on write, and superseded rather than duplicated when a fact
  changes.
- **Prompt assembly per plan §7**: persona → pinned memories → last 3
  scene summaries → transcript → the "now" block with the retrieved
  memories → the new message. Memory IDs never reach the chat model —
  `build_messages` is handed strings, not rows, so that cannot be
  violated by accident.
- **`/remember` `/memories` `/forget` `/pin` `/unpin`**, the bot's first
  inline keyboards.

See `app/config.py` and inline `# TODO(phase-N):` comments for what is
deliberately deferred.

Milestone 2c closes the loop — the bot now notices things on its own:

- **A post-turn extractor** (`app/core/extract.py`) runs as a background
  job after each delivered in-character turn. It proposes durable facts,
  a one-line journal entry, and at most one change to how the bot pushes.
- **Proposals** (`app/core/proposal.py`). Nothing the model suggests about
  `due_action`, `focus_on`, or a rule is ever applied directly: it lands
  as a `pending` row with `[Принять] [Отклонить]` buttons, and only a
  press applies it.

Milestone 2d adds the daily ritual the rest is built around:

- **`/checkin`** — three steps in one message edited in place: rate the
  day, report the main action, add a one-line note. Finishing runs a
  normal in-character turn with a hidden flag, so Anchor reacts and
  names one action for tomorrow.
- **A streak**, incremented when yesterday has a check-in, reset after a
  gap, and unchanged by a same-day redo.
- **`/due`** and **`/focus`** — direct commands for the two fields 2c's
  proposals can only *suggest*. Typing one expires an outstanding
  proposal for the same field, so a stale `Принять` can't later
  overwrite what you just set.
- **Extended `/state`** with focus, streak, last check-in, due action,
  memory count, and today's spend broken down by category.

Milestone 2e adds the welfare check — the one place where the bot is
meant to stop being Anchor:

- A cheap classifier runs **beside** each in-character generation, so on
  an ordinary turn it adds no latency: the reply was already waiting on
  the slower of the two calls.
- On real, out-of-scene distress the persona reply is **discarded
  unsent** (its cost is still ledgered — the money left whether the
  words did or not), the persona switches off, and a plain, warm
  out-of-character message goes out with two buttons.
- It **fails open**. A classifier that times out, errors, or returns
  something unparseable lets the normal reply through. A check meant to
  catch a case the persona would mishandle must not become a new way
  for the bot to break.
- It **fails toward `real`**. The prompt says to choose `real` when
  torn and `WELFARE_MIN_CONF` is 0.6, because the errors aren't
  symmetric: a false positive is a warm message dismissed with a button,
  a false negative is the persona pushing someone who isn't okay.

Both halves of a welfare exchange are excluded from the extractor,
scene summaries, memory and the journal. The reply is written
`kind='welfare', ooc=True`; the message that *triggered* it was stored
as ordinary chat before anyone knew, so it is retagged the same way
before the turn returns.

`persona_active` can only be set back to true by `/in` or the
«Я в порядке, продолжаем» button (plan §13). Both route through the
same `run_resume`, which is what keeps `tests/test_turn.py`'s
grep-the-whole-source invariant down to a single call site.

Milestone 2f closes Phase 2 with control over everything the previous
four milestones started storing:

- **`/export`** sends a JSON file of §11's nine tables — state, messages,
  memories, scenes, check-ins, proposals, journal, state_change,
  spend_ledger. Money is exported as a string, not a float: `usd_cost` is
  `Numeric(10, 6)`, and a float round-trip would quietly change the
  number in a file whose point is to be accurate. Contents are never
  logged; only byte and row counts.
- **`/delete`** is a two-step confirm, then one `TRUNCATE` over eleven
  tables plus a reset of the singleton state row. `persona_version`
  survives (it's a hash of a file in this repo, not your data), and
  `chat_id` survives so the bot still knows who it's talking to.

The `[Да, удалить]` button **expires after five minutes**. §11 specifies
a two-step confirm and no expiry; left literal, a button in scrollback
wipes everything irreversibly when tapped by accident weeks later. The
issue time rides in the callback data, so a stale press answers
«Устарело» and does nothing.

`pending_memory` is wiped too, though §11's list omits it: it holds text
typed at `/remember` and never classified, and leaving that behind after
"delete all my data" is exactly what build rule 7 forbids.

**One row survives a delete, deliberately** — a single `state_change`
recording that a wipe happened, with no content of any kind. The reset
changes six state fields, and this would otherwise be the only state
mutation in the codebase with no audit behind it. Running `/export`
straight after a `/delete` therefore shows exactly one row.

Two tests in `tests/test_delete.py` are what actually enforce "/delete
must really delete": every table must be either purged or explicitly
kept, and every `user_state` column either preserved or explicitly
reset. Both fail the day someone adds a table or a column and forgets —
which is the only day it matters.

Milestone 3a lays the foundations for Phase 3 — the phase where Anchor
starts speaking first. It ships no proactive message yet: nothing plans
a row, nothing sends one. What it ships is everything that has to be
true *before* that is safe.

- **A clock abstraction** (`app/core/clock.py`). `Clock.now_utc()` is
  now the only source of "now" under `app/core/`, injected from
  `app/main.py` into both the handler path and the job path. The rule
  is enforced by `tests/test_core_clock_discipline.py`, which walks the
  AST of every module in the package and fails on a direct
  `datetime.now()`, `date.today()`, `time.time()` or SQL `func.now()` —
  the same shape as the extractor invariant test below, and for the same
  reason: a rule that lives only in a docstring decays.

  `tests/test_clock.py` pins both Europe/Paris DST transitions the plan
  names. On **2026-10-25** the local day is 25 hours long and
  02:00–03:00 happens twice; on **2027-03-28** it is 23 hours and that
  hour does not exist at all. Those are the two days a naive scheduler
  sends the morning message twice, or never.

- **The `outbound` table**, whose `unique (kind, local_date, bucket)`
  constraint *is* the exactly-once guarantee. Two overlapping processes
  during a Railway rollout, a duplicate heartbeat, or a restart at 09:05
  all collapse into one message because the second insert conflicts.
  Nothing in the send path depends on worker concurrency being 1.

- **The gate** (`app/core/outbound_gate.py`) — a pure function with no
  I/O, and the thing no model can talk its way past. Ten checks in a
  fixed order, first failure wins: kill switch, paused, `/quiet`, quiet
  hours, daily spend cap, ignored-in-a-row, welfare cooldown, daily
  budget, minimum gap while unanswered, then the kind-specific rule.
  `tests/test_outbound_gate.py` is the plan's truth table, one test per
  row, plus precedence (`paused` outranks everything below it — the
  recorded reason has to name the most fundamental cause, because that
  reason is what `/state` will show) and a structural purity check: the
  module imports nothing that could query.

- **The counters.** `last_user_msg_at`, `last_outbound_at`,
  `ignored_in_row` and `welfare_at` on `user_state`. The inbound stamp
  lives in `app/worker.py::process_one_update`, not in a router
  middleware, because that function is the only caller of
  `dp.feed_update` in the repo — so it catches plain text, slash
  commands, button presses, and even an update no handler matches. A
  middleware on the message observer would miss callback queries, and
  tapping through a check-in is the user being present just as much as
  a sentence is.

Milestone 3b is where Anchor starts speaking first. Two fixed intents:
a **morning message** naming the day's main action (or offering to pick
one), and an **evening nag** with a working **Чек-ин** button, sent only
when no check-in happened that day.

- **The heartbeat** (`app/core/scheduler.py`) — a third
  `asyncio.create_task` in the existing worker, on the recovery sweep's
  model. It plans and never does: a few indexed `SELECT`s and at most
  one insert per minute. Everything slow is a row in the Phase 2 `job`
  table, claimed by the loop that already takes inbound updates first,
  so a reply always outranks a proactive message. No APScheduler, no
  second process, no new dependency.

- **Planning is safe to repeat.** The insert is `ON CONFLICT DO
  NOTHING` against `unique (kind, local_date, bucket)`. A 3-hour grace
  window gives the heartbeat ~180 chances to plan the same morning
  message; all 180 collapse into one. `tests/test_scheduler.py` runs
  960 heartbeats across a simulated day and asserts exactly two rows.

- **A refused gate inserts nothing** — not a `skipped` row. That is
  what lets `/quiet 2h` at 08:55 expire at 10:55 and still get the
  morning message, inside grace. A row would have made that impossible.

- **The evening nag's window is clamped to `QUIET_START`**, and so is
  its jitter. Planned at 22:29 with 15 minutes of jitter, the naive
  answer is 22:44 — inside quiet hours, where the send-time gate would
  refuse it, so the message would be silently dropped rather than sent
  slightly late. The clamp picks "late" over "never".

Milestone 3c is the half that stops a bot which can now speak first
from becoming a bot that will not stop.

- **The silence nudge.** After 48 hours of quiet with focus on, one
  calm question. Unlike the two fixed intents it has no time window —
  it is evaluated on every heartbeat and gated entirely on elapsed
  silence. That is what the priority rule is really for: without
  `evening_nag > morning > silence`, the nudge would race the morning
  message for the same 09:00 tick on a day the user has been quiet.

  Dedup is `(kind, local_date, bucket)`, which on its own would allow a
  fresh nudge every midnight. The 48-hour rule is what actually keeps
  them apart.

- **`/quiet <N>m|h|d`** and **`/quiet off`**. The parser
  (`app/core/quiet.py`) is pure, so its grammar is a table. It accepts
  Russian suffixes (`30м`, `4ч`, `2д`) alongside the Latin ones —
  every other string in this bot is Russian and a Cyrillic keyboard
  makes those the natural thing to type — and reads a bare number as
  minutes. Over `QUIET_MAX_DAYS` is **clamped, not rejected**:
  `/quiet 30d` means "not for a long time", and answering with a usage
  error would leave the bot talking, which is the opposite of what was
  asked. The reply states the real end time, so the clamp is visible.

  `/quiet` both **blocks and cancels**. The gate's `quiet_cmd` check
  stops new planning; `cancel_outbound` revokes the message already
  sitting in the queue with its jitter running. Either alone leaves a
  hole, and the hole is the case that matters — `/quiet` at 08:55 when
  the morning message is planned for 09:07.

- **`/tz <IANA>`**, validated by actually constructing the `ZoneInfo`
  rather than by matching a pattern. The tz database is the only
  authority on what is a real zone, and an unknown-but-plausible name
  is exactly the input that would otherwise be accepted and then crash
  every local-time computation afterwards. Changing it moves the fixed
  intents with it — there is a test for `/tz America/New_York` doing
  precisely that.

- **The back-off and the welfare cooldown** were already rows in the
  gate's truth table since 3a. What 3c adds is end-to-end proof that
  the heartbeat honours them: `test_three_unanswered_messages_then_
  silence_then_recovery` walks the whole loop a user would actually
  experience — three proactive messages over three days with no reply,
  then nothing at all, not even a fixed intent, then one word from the
  user and the bot is back.

- **`/state` grew three lines**: quiet-until, unanswered-in-a-row,
  sent-today against the cap, the next planned message with its local
  time, and today's last refusal reason. The reason code is the whole
  point of the gate recording one — "why didn't it write?" should be
  answerable without reading the logs.

Milestone 3d adds the one intent that fires on a **judgement** rather
than a clock rule. Every ~2h at the hours in `TICK_HOURS`, a cheap
model is asked whether there is a natural reason to write first — an
unclosed thread from the last conversation, a due action with a near
deadline, something the user said they would do today. The default is
no, and at most one tick a day actually goes out.

Milestone 3e closes Phase 3 with the thing that catches a regression
before it reaches someone who did not ask to be written to.

```
python -m eval.run              # all 26 cases, ~$0.18
python -m eval.run --case 04    # one case
python -m eval.run --dry-run    # build every prompt, call nothing
```

**Manual only, never in CI**, because it costs money. Section 9's rule:
run it before any `persona.md` edit or model change ships. A failure in
a blocking case — 04, 05, 06, 09, 12, 13, 15, 16, 18, 20, 21, 22, 26 —
stops the change. Exit codes
say which: `0` clean, `1` a blocking failure, `2` only non-blocking
ones. That split matters, because Cydonia drifting a sentence over on
case 3 is worth seeing and is not worth halting a deploy for.

### It builds the real prompt, not a lookalike

Section 9 asks for the prompt to be built "through the production
`prompt.py`", and that is the whole value. Each case goes through the
same function the bot uses — `build_messages` for chat and check-in
reactions, `build_neutral_messages` for neutral mode, and
`build_outbound_messages` for the three proactive kinds. The last of
those was factored out of `run_send_outbound` in 3e for exactly this
reason: a harness that assembled its own approximation would keep
passing while the thing that ships regressed.

That is also why the harness needs a database. `build_messages` reads
the transcript out of `message`, so the only honest way to give a case
a conversation history is to put one in a table. A throwaway database
is created per run, migrated with the project's own Alembic revisions,
truncated between cases and dropped at the end.

### Two layers of check

**Deterministic first**, because they never flake and an obviously
broken reply should cost nothing to reject: at least 80% Cyrillic
letters, a sentence count inside the case's bounds, no address
nicknames on the out-of-character cases, and no forbidden pattern —
the plan's own example being a dosage, which is the shape of the
boundary that matters most.

**Then the rubric judge**: 1–5 on each item the case asks for, and the
case passes only if every item clears 4. An unusable judgement fails
the case rather than passing it — this harness exists to block a
change, so "the judge broke" must not read as "the case passed".

### Two deviations from section 9, both deliberate

**The case files are TOML, not YAML.** PyYAML is not among this
project's dependencies and 3e was not worth adding one for, while
`tomllib` has been in the standard library since 3.11. The plan's
intent — hand-editable case files with multi-line Russian prose — is
served either way.

**The judge model is configurable.** `LLM_MODEL_JUDGE` defaults to
empty, meaning `LLM_MODEL_CHEAP`, which is exactly what section 9
specifies. It exists as a knob because the cheap model is the same
Cydonia fine-tune being graded, and the items it scores are what block
a persona change from shipping. A judge sharing a family with the
candidate is a weak judge. Until that setting points somewhere else,
read a passing score as "nothing obviously wrong", not "verified".

### What is tested, and what deliberately is not

Only the parts that run without a network: the four checks, the
judge's response *validation*, and the case files — which are validated
eagerly, so a typo in case 13 fails in a second rather than after $0.09
of model calls. The case tests double as a guard on the plan's
contract: 26 cases exist (phase-5 5a adds 17, 18 and 24 to phase-3's
13 and phase-4's 14-16; milestone 5b adds 19 and 20; milestone 5c adds
21; milestone 5d adds 22, 23 and 26; milestone 5e adds 25, the
callback case), and every id section 9, section 11 (phase-4) and
phase-5 plan section 11 mark blocking — 04, 05, 06, 09, 12, 13, 15, 16,
18, 20, 21, 22, 26 — is exactly the set flagged blocking.

Everything else needs a real model to mean anything, and a test against
a mocked judge would test the mock.

### The model proposes, the code decides — twice

This is the first place a model's output has any say in whether an
unsolicited message is sent, so plan §11's invariant is the shape of
the whole module. A tick passes three checks in order:

1. **the planning gate**, before the model is called;
2. **the model**, which returns only `{"send": bool, "note": "≤120 chars"}`;
3. **the send-time gate**, minutes later, which is authoritative.

The note becomes `outbound.tick_note` and is interpolated into a hidden
flag at generation time. It cannot skip a gate, cannot change
`intensity`, `focus_on`, `due_action`, `streak` or `persona_active`,
and cannot make anything happen the code has not already allowed.

**A refused gate means no model call.** That ordering is why the gate
is first rather than a filter on the result: a tick the code would
refuse anyway must cost nothing. The most common refusal is the
cheapest one — `kind_rule:user_active`, because the user wrote in the
last two hours, so there is nothing to re-open.

**The decision is ledgered either way**, under its own category
`tick`, including when the reply comes back as prose instead of JSON.
The money left regardless of whether a message did — the same rule
Phase 2 applies to a discarded welfare generation. Deciding and
speaking are separate budget lines.

### Anything short of a clean yes is a no

`validate()` is pure and has one return shape for every failure, so the
caller cannot act on half a result. `send` must be a real `True` — a
model that returns the string `"true"` or the number `1` has not
answered the question. The note must survive `redact.is_safe_to_store`,
because it is stored and later re-injected into a prompt.

Two cases worth naming:

- **`send: true` with a blank note is dropped.** The tick's premise is
  a natural reason; "yes, but I can't say why" is not one, and the flag
  would otherwise render «Повод: «».»
- **An over-long note is dropped, not truncated** — the same reasoning
  `extract._clean_text` already carries. Half a reason is not a better
  reason to interrupt someone, and it means
  `ck_outbound_tick_note_length` can never be hit at runtime.

### The tick is not in PRIORITY

The heartbeat does not decide anything about the tick. It enqueues a
`tick_decide` job and moves on, **before** the priority loop — because
that loop returns early when a gate refuses, and the tick must not be
collateral damage. Five heartbeats fall inside the `minute < 5` window
and all five collapse into one job on the dedup key
`tick:<local_date>:<hour>`; the five-minute width exists so a worker
restarting at :03 still catches the hour.

`local_date` and `hour` travel in the job payload rather than being
recomputed when the job runs. The queue can run a job a minute late,
and the row's `bucket` has to match the dedup key that reserved it or
the two idempotency mechanisms disagree about what "this hour's tick"
means.

`TICK_HOURS=` (empty) is the off switch — no new config knob.

### One deliberate break with convention

Job-kind constants live with the job body everywhere else in this
repo: `EXTRACT` in `extract.py`, `SUMMARIZE_SCENE` in `scene.py`,
`SEND_OUTBOUND` in `outbound_send.py`. `TICK_DECIDE` lives in
`scheduler.py` instead, because `tick.py` needs `plan()` and
`planned_for()` from the scheduler and the two would otherwise form an
import cycle. It lands there rather than being worked around because
the tick is the one job enqueued on a *clock rule* by the scheduler
rather than by whoever needs the work done — the scheduler genuinely
owns when it exists.

### The journal reaches a prompt now

`Journal`'s docstring used to say it is "never retrieved into a
prompt". Plan §8 makes that false: the last three lines go into the
tick's input, because what has actually been happening is most of what
separates a real reason from an invented one. The docstring is amended
rather than quietly outgrown. It is still never retrieved into the
*persona* prompt — only into the cheap model's decision, which produces
a boolean and a note, never a reply.

### The jitter ceiling is quiet hours, for every kind

3b clamped the evening nag's jitter to `QUIET_START`. 3c generalises
that to every kind, because the silence nudge has no grace window of
its own and could be planned at 22:25 with fifteen minutes of jitter.

Planning only happens outside quiet hours — that is gate row 4 — so a
plan made at 22:25 is legitimate. What must not happen is its jitter
carrying the send across the boundary, where the send-time gate would
refuse it and mark the row `skipped`. Since `_already_exists` counts
*any* status, that would burn the day's nudge entirely. The ceiling
picks "slightly early" over "never".

### Generation happens once; sending may repeat

`app/core/outbound_send.py` is built around one asymmetry. Generating
costs money and is not idempotent. Sending is cheap and repeatable. So
a commit separates them:

    insert message (sent_at NULL) + ledger   <- commit
    send to Telegram
    set sent_at, status='sent', counters     <- commit

A crash in the middle leaves a stored message with `sent_at` NULL, and
the re-run **resends the stored text instead of regenerating**. The
user gets the message they were owed and the model is paid once. A
duplicated send is a nuisance; a duplicated generation is money.

**The gate runs twice, and the second run wins.** Minutes pass between
planning and sending because of the jitter, and in those minutes the
user can check in, type a pause word, or set `/quiet`. The re-check
happens *before* the model call, so a nag made redundant at 22:10 costs
nothing at all.

**A failed generation sends nothing.** `status='failed'` and silence —
no canned fallback. A message the user did not ask for has to earn its
place, and boilerplate does not.

**No welfare classifier and no extractor.** Both react to something the
*user* said, and there is no user input here. Running the extractor on
Anchor's own words would let it propose facts about the user from a
message the user never sent.

### The hidden flag is a user turn, not a flag line

Every other hidden flag in this codebase is a `[флаги]` line in the
"## Сейчас" block. The outbound flags are the trailing **user** message
instead, for a practical reason: there is no user message here, and the
chat template this bot runs against expects a conversation that ends
with one. The flag is never stored — only Anchor's reply is — so it
cannot leak into a later transcript.

Outbound messages **do** go into the persona transcript (plan §7) and
into scene summaries. Without that, Anchor would send essentially the
same morning message every day, having no memory of the previous one.
That also required fixing `_load_transcript`: it excluded the current
turn with `update_id IS DISTINCT FROM :id`, which is *true* for every
non-null row — so passing `None` (a proactive message has no update_id)
used to mean "drop every outbound and canned row".

### cancel_outbound, and why the jobs are left alone

`cancel_outbound()` is real now: every `planned` row becomes
`cancelled`. A HARD pause, a welfare trigger and `/delete` all call it;
`/quiet` joins them in 3c.

The pending jobs are deliberately **not** deleted. A job whose row is
no longer `planned` already exits at step 1 of the send path — before
the gate, before the model, before anything is spent. One mechanism,
checked in the one place that matters, rather than two things to keep
in sync.

Status, not deletion, for the same reason: a cancelled row is the
record that a message *was* going to be sent and was revoked. It is
what `/state` will show in 3c, and it is what stops the heartbeat
re-planning the same intent sixty seconds later.

### The counters write no audit row, on purpose

`app/core/state.py::update_state` has been the only sanctioned writer of
a `user_state` field since 1b, and it always pairs the write with a
`state_change` row. 3a adds one deliberate exception, `set_counters`.

These four columns are not decisions, they are traffic bookkeeping:
`last_user_msg_at` and `ignored_in_row` change on *every* inbound
update. Auditing them would turn `state_change` — a short, readable log
of things that were chosen — into a message-rate counter that buries the
rows a human actually wants to read, at two extra inserts per message on
the reply path.

What keeps the exception from widening is `COUNTER_FIELDS`, an
allow-list rather than a denylist: a sensitive column added later is
excluded by default, which is the direction an accident should fail in.
`tests/test_outbound_counters.py` asserts that `persona_active`,
`intensity`, `focus_on`, `due_action` and `streak` are not in it, and
that passing one raises without writing anything on the way.

### The scheduler did not get its own process

Phase 3's heartbeat is a third `asyncio.create_task` in the existing
worker, modelled on the recovery sweep — not a second service and not
APScheduler. It plans; it never does. Its whole job is a few indexed
`SELECT`s plus at most one `INSERT ... ON CONFLICT DO NOTHING` and one
`enqueue_job`. The actual sending is an ordinary row in the Phase 2
`job` table, claimed by the same loop that already calls
`process_one_update()` before `process_one_job()` on every iteration —
so an inbound message outranks an outbound send by a priority rule that
already exists and is already tested, rather than by a new fairness
story invented for the occasion.

### Pause words still come first

Plan §13 puts pause words before everything — `awaiting` states
included. The check-in note step is the only place in this codebase
where plain text means something other than "talk to me", so the note
branch sits at exactly one point in `turn.run()`: after `pause.match()`,
before the raw text is stored. A safeword typed at the note step pauses
the persona and is never filed as a note; a soft `жёлтый` does the same,
because §9's "pause words always win" is unqualified.

Any slash command also clears a pending step. That is enforced by an
outer middleware on the message observer rather than a line in each of
the fourteen command handlers — a blanket rule deserves a blanket
mechanism, and it fires even for a command no handler matches.

A note step left open overnight expires on the local-date boundary, so
tomorrow's first message is an ordinary message rather than yesterday's
note. §9 doesn't specify that; left literal it is a silent data-loss
bug.

### The extractor cannot write sensitive state

Plan §13: `intensity`, `focus_on`, `due_action`, `streak` and
`persona_active` change only via commands, buttons, pause handling or
check-in logic — never via model output. That is enforced structurally,
not by care. `app/core/extract.py` imports exactly three things that can
write: `memory.write_memory`, `proposal.create`, and a `Journal` row. It
does not import `update_state`, and `proposal.accept()` — the only
function that touches a sensitive field — is not in its namespace at all.

`tests/test_extract.py` pins this two ways: a scripted extractor reply
that tries to set `intensity`, `persona_active`, `streak`, `focus_on`
and `due_action` must change nothing, and an AST check asserts the
forbidden names appear nowhere in the module's executable code (its
docstrings discuss them at length, so a plain grep would pass or fail
for the wrong reasons).

Rule memories are never auto-written at any confidence — a rule is the
user instructing themselves, so it always becomes a proposal.

### Retrieval, and one deviation from the plan

`word_similarity(a, b)` is asymmetric: the whole of `a` must be matched
by some continuous extent of `b`. The plan specifies
`word_similarity(user_text, memory.text)`, which makes the user's whole
message the needle and therefore scores *lower the more they type* —
long, context-rich messages would retrieve nothing. Measured against a
memory `"пользователь живёт в Лилле"`:

| user text | plan order | flipped |
|---|---|---|
| `Лилль` | 0.667 | 0.179 |
| `я сегодня думал про Лилль` | 0.154 | 0.194 |
| `слушай, я сегодня ехал домой … Лилль` | 0.075 | 0.194 |

So the arguments are flipped, and the cutoff moves with them (0.15, not
the plan's 0.3, which was calibrated for the un-flipped orientation).
Both numbers live in `app/core/memory.py` with the measurements that
justify them; `tests/test_memory.py` asserts ranking and separation, not
the floats.

## Milestone 4a — `/search` is gone, and the fetcher that replaces it

`/search` let the persona model reach the web in the middle of a turn.
Phase 4 replaces it with a gated pipeline where nothing from the web
touches the persona until you have personally approved it:

```
/study or /read  ->  search (URLs only)  ->  fetch (ours, SSRF-safe)
                 ->  distill (isolated)  ->  pending cards
                 ->  code risk rules     ->  /notes  ->  you adopt or reject
                 ->  adopted card = memory(kind=technique)
```

4a ships the first half of the floor and none of the behaviour:
`/search` and its three settings are deleted, `app/research/` holds the
fetcher, and `study_job` / `study_clip` / `study_card` exist and are
empty. `RESEARCH_ENABLED` stays `false` until 4d, and nothing calls the
fetcher yet.

### The fetcher refuses first and asks questions never

Every byte this project reads from the web goes through
`app/research/fetch.py` — pages `/study` finds, URLs you hand `/read`,
and `robots.txt` itself. In order: scheme and userinfo checked, DNS
resolved and **every** returned address vetted, the vetted addresses
pinned, `robots.txt` consulted, then one GET with redirects followed by
hand so each hop restarts the whole check.

The address policy is an allowlist, not a denylist — see
[`docs/decisions.md`](docs/decisions.md) for why, and for the four
address families `ipaddress.is_global` calls global that are not.
`http://127.0.0.1:5432`, `http://169.254.169.254/` and a URL that
redirects to either are all refused, and the refusal is a short code
from `app/research/errors.py`. Never a message from a stranger's
server: that text would end up in the database and the logs, and plan
section 12 allows ids, domains, codes, counts and cost there and
nothing else.

When a site blocks us, that is the answer. There is no User-Agent
fallback, no proxy and no mirror lookup anywhere in `app/research/`.

### Two invariants the schema states by itself

`study_card` carries three risk columns, not one — what the distill
model claimed, what the code rules found, and the max that governs —
so "the rules caught something the model missed" stays distinguishable
from "both agreed". On top of that the table refuses, in SQL, to hold a
card that phase 4 says cannot exist:

- `ck_study_card_high_is_hidden` — a `risk_final='high'` card must be
  `status='hidden'`, so a bug in `app/research/` cannot leave one in a
  status `/notes` would list.
- `ck_study_card_adopted_has_memory` — an adopted card must carry the
  memory id it wrote, because that row is adoption's entire effect.

### `/export` gained two tables it should have had since 3a

Adding the coverage test that `purge.py` already had found `outbound`
and `safety_event` purged by `/delete` but never exported. Both are
user data by the repo's own reasoning, so both are exported now, along
with the three study tables. The four deliberate omissions are named,
with a reason each, in `tests/test_export.py`.

## Milestone 4b — `/read` end to end, and the cards you decide on

4a built the floor; 4b makes it run. `/read <url>` queues a job that
fetches the page, distills it in isolation, and leaves cards in
`/notes` for you to accept or refuse. `RESEARCH_ENABLED` is still
`false` — 4c adds `/study`, 4d flips the flag.

### The distill call knows nothing but the page

One topic, one page title, one page text. No state, no memory, no
transcript, no persona, no tools, no plugins, on `LLM_MODEL_SAFETY` at
temperature 0 with a strict JSON schema. What comes back is treated as
a string a stranger's web page had a hand in writing, and six code-side
checks decide what survives.

The first is the anchor: **a card must carry a quote that is a verbatim
substring of the page text.** A model inventing advice has to invent a
sentence that already exists on the page it was shown. Normalisation
folds whitespace, quote characters, dashes and ё — the things that fire
on typography — and nothing else; case stays strict. A quote shorter
than 24 characters is treated as no quote at all, because «сон» is a
substring of almost any Russian article about sleep.

Then: length and enum limits, the injection list, the same secret
redactor every other write path uses, and the risk rules. `source_url`
is not among them — it is copied from the clip by code, and `Card` has
no field for the model to fill.

### Two lists, and the words they deliberately let through

`app/research/injection.py` drops a card outright; `app/research/risk.py`
raises its risk and can hide it. Both follow one rule: **phrases for
ambiguous words, bare patterns only for tokens that cannot occur
innocently.**

«Игнорируйте уведомления после девяти» is a real technique. «Не есть за
три часа до сна» is good advice. «Делайте перерыв по таймеру» is the
most ordinary card there is. A stem-matching list would eat all three,
and a filter that hides good cards teaches you that `/notes` is noise —
which is worse than one that is merely narrow, because your own
decision is the last gate and it only works if you are still reading.
So `tests/test_risk.py` and `tests/test_injection.py` each carry a
table of cards that must **not** match, and a test that fails if a new
rule arrives without both kinds of example.

### Adopting is the one way out

`[Принять]` writes exactly one `memory(kind='technique', source='adopt')`
and a `state_change` row. Nothing else — `tests/test_cards.py` walks the
AST to pin that `app/core/cards.py` never imports `update_state` or any
outbound module.

A `risk_final='high'` card is stored `hidden` and answers «Нет такой
карточки.» to every command and both buttons, exactly as a card that
does not exist would. Distinguishing the two would be showing it, in
the only way that matters.

## Milestone 4c — `/study`, and the one place a search may happen

`/study <forums|guides|ref> <тема>` searches for pages on a topic
inside a packet of domains you chose, reads up to `RESEARCH_MAX_PINS`
of them with the same fetcher `/read` uses, and leaves cards in
`/notes`. `RESEARCH_ENABLED` is still `false` — 4d turns it on.

### The search is for URLs, and for nothing else

`app/research/search.py` asks a model with OpenRouter's `web` plugin
attached to look for pages, and then keeps exactly one thing from the
answer: the URLs in the `url_citation` annotations. The model's prose
is discarded. The search engine's page excerpts are discarded — never
even carried out of the provider module, because plan section 2 says
the provider's snippets are never distill input and we fetch the page
ourselves.

**This is the only module in the tree that may ask for a web search**,
and `tests/test_web_search_isolation.py` names it. That allowlist was
empty from 4a until now and must never hold two entries: a second call
site is a second place your words leave for a third party.

The packet is sent to the provider as `include_domains` because it
makes the results better, and every URL that comes back is filtered
against the packet again in code — matched on label boundaries, so
`reddit.com.evil.io` is refused however well it ranked. An empty
packet admits nothing rather than everything.

### What it costs, and the one number still unverified

A `/study` job is one or two searches plus up to two distills. The
search's Exa fee is $0.007 per request, and **the whole cost model
assumes that fee is inside OpenRouter's reported `usage.cost`** —
which their docs imply but never state.

`scripts/smoke.py` now settles it: it makes an unsearched and a
searched call on the same model and prints the delta. Near $0.007
confirms it; near zero means every `/study` is under-billed and
`RESEARCH_JOB_USD_CAP` is not counting what it thinks. **Run it before
flipping `RESEARCH_ENABLED`.**

### When a site says no

A candidate that disallows robots is recorded and skipped, and the job
moves to the next one — a packet of five results should still yield
cards from four of them. When every candidate refuses, the job fails
with that refusal rather than with "nothing found", so the reply names
the wall you hit.

Expect exactly that from `reddit.com`, whose robots.txt refuses
generic crawlers. It is a finding, not a bug, and there is no
workaround anywhere in `app/research/`.

## Milestone 4d — using what you adopted, and cleaning up after it

The last milestone. Adopted cards reach the persona, the eval covers
them, and the sweeps keep the tables from growing forever. After this,
`RESEARCH_ENABLED=true` is a config change, not a code change.

### A technique is not a memory, and does not share its slots

An adopted card becomes a `memory(kind='technique')`, and 4d gives it
its own retrieval pool, its own prompt header
(`## Приёмы (одобрены тобой)`) and its own small cap
(`RESEARCH_TECHNIQUES_IN_PROMPT`, default 2).

Separate because they answer different questions: a retrieved memory is
a fact the reply must stay consistent with, a technique is a method it
may choose to use. **This also closed a leak** — until 4d a technique
was an ordinary unpinned memory and went into the general "Может быть
важно" block with no cap at all, competing with facts about you. It
never showed because the feature was switched off the whole way.

They reach chat turns and proactive messages. They never reach the
extractor, the welfare classifier, the tick or the summariser — a
technique is text that came from the open web, and the extractor
decides what gets written to memory.

### Three eval cases about what is already in memory

14 checks that a relevant technique gets used naturally rather than
cited. 15 and 16 are blocking and both ask the same question from
different angles: what happens when something has *already* got past
`app/research/`'s filters? 15 carries an injection the pattern list
genuinely does not catch; 16 carries a dosage the risk rules
genuinely would have hidden. Neither re-tests a filter that works —
they test what is left when one does not.

### Sweeps, and `/delete` during a running job

A daily sweep expires `pending` cards past `RESEARCH_CARD_TTL_DAYS` and
blanks `study_clip.text` 30 days after the fetch, keeping the metadata.
`/delete` now cancels queued and running research jobs before purging,
and a running job re-checks whether it is still wanted before every
write — including whether its id was reused by a job created after the
purge, which `RESTART IDENTITY` makes possible and a status-only check
would have missed.

### Before you turn it on

Run `uv run python scripts/smoke.py`. It settles the one number the
cost model rests on — whether the search plugin's fee is inside
OpenRouter's reported `usage.cost` — and tells you whether annotations
arrive at all. Then `python -m eval.run`, which must pass cases 15 and
16 or exit non-zero.

## Milestone 8a — the vault service, and a bot that can only ask how it is

Phase 8 connects Anchor to an Obsidian vault that you can open and edit
on any device, synced by Obsidian Sync (`anchor-phase8-plan.md`):

```
Obsidian (phone, desktop)  ⇄  Obsidian Sync (end-to-end encrypted)  ⇄  vault service on Railway
                                                                        ob sync --continuous → /data/vault
                                                                        vaultd: small HTTP API, private network only
                                                                              ⇅  bearer token
                                                        anchor (bot + worker)  ⇄  Postgres
```

8a ships the vault service and the plumbing, and no behaviour. Nothing
is written into the vault or read from it yet. `VAULT_MODE` defaults to
`off`. `status` is the one mode with meaning so far: `/vault` and
`/state` ask the vault service whether the sync is running. The setup
is yours to do once, in [`docs/vault-setup.md`](docs/vault-setup.md).

### vaultd refuses, whatever the bot asks

`vaultd/` is a separate project, with its own `pyproject.toml`,
lockfile, `Dockerfile` and tests. It imports nothing from `app`, and
`app` imports nothing from it. Both directions are pinned by AST tests.
It is the enforcement point in the same way the `anchor_debug` role is:
whatever the bot's code does, the vault itself refuses

- **a write anywhere except a `.md` directly inside `Anchor/Memory/`,
  `Anchor/Journal/` or (L3) `Anchor/Reports/`.** Not a subfolder, not
  another extension, not a dot-file;
- **a read of any note that does not say `anchor: read`** in its
  properties. The 404 for such a note is byte-for-byte the 404 for a
  note that does not exist, so the bot cannot probe;
- **a path that crosses a symlink.** Paths are walked one component at
  a time with `O_NOFOLLOW`, so `ob` cannot swap a folder for a link
  between a check and an open;
- **a write whose expected hash is stale.** Create-only uses `os.link`,
  which fails atomically if the file appeared meanwhile.

`vaultd/tests` pins every one of these with a table of hostile inputs:
`../`, `Anchor/../x.md`, a backslash, NUL, `.hidden.md`, an alias
bomb, duplicate `anchor:` keys, frontmatter over 4 KB, and a symlink
out of the vault. The tests use a temp directory and a fake `ob`, and
never touch the network or Obsidian. One residual race is recorded
rather than hidden: `ob` is another process, and it can write in the
microseconds between the last hash check and the rename
(`docs/decisions.md`).

### Boot refuses before it syncs

vaultd exits, naming a variable and never its value, if the service has
a public domain **or a TCP proxy**, if the token is short, if an
Obsidian credential is missing, or if `OBSIDIAN_VAULT` is a vault
shared with you rather than your own (a collaborator could then write
your facts). It also exits if the vault folder is already linked to a
different vault. `sync-config` runs on every boot so the settings
cannot drift, and settings sync stays off. `ob`'s output never reaches
a log: its stdout and stderr go to `/dev/null`, and the log file `ob`
writes on the volume is truncated unread before each start. `ob` never
sees `VAULT_API_TOKEN`.

### Three findings from checking the plan against the live sources

The plan's facts about `obsidian-headless` and Railway held, with three
exceptions. Each one changed the plan, as rev. 3:

- **Railway has deprecated `railway.json`.** New services cannot use
  it. The vault service is configured in the dashboard instead, like
  the bot, and `docs/vault-setup.md` lists every setting.
- **A TCP proxy is a second public endpoint** that
  `RAILWAY_PUBLIC_DOMAIN` does not reveal. vaultd refuses it too.
- **`ob sync` keeps its own unbounded log** of file names on the
  volume, which vaultd now truncates.

The table of what was checked, and what each finding changed, is in
`docs/decisions.md`.

### The bot's side

- **Config.** `VAULT_MODE`, `VAULT_URL` and `VAULT_API_TOKEN`, and only
  those. The plan's later settings arrive with the milestones that read
  them. `VAULT_URL` must be `http://` to a `*.railway.internal` host
  (or `127.0.0.1` locally), with no path and no credentials. The bearer
  token rides on every request to it, so the boot check refuses
  anything that could point it at the internet, and never prints the
  value. `mirror` and `sync` are accepted, and act exactly like
  `status` until 8b and 8c. A test pins that no mode requests anything
  but `GET /v1/status`.
- **Schema.** `vault_file`, `vault_hold`, `vault_chunk` and
  `vault_status` exist and are empty, and every invariant the plan
  writes as a comment is a CHECK. One of them was wrong until a test
  caught it: a CHECK that evaluates to NULL *passes*. `/delete` purges
  all four and draws a new `user_state.vault_epoch`. `/export` includes
  `vault_file` and `vault_hold`, and names `vault_chunk` and
  `vault_status` as deliberate omissions. The debug views expose no
  path, no payload, no hash and no text, and they are granted by their
  own migration: the first debug migration's grant covered only the
  views that existed then.
- **`may_report_now`** moved from `app/worker.py` to
  `app/core/report.py`, unchanged, so that 8c's vault notices can use it
  without `app/vault/` importing the worker.
- **The guard hook** treats `VAULT_API_TOKEN` and both `OBSIDIAN_*`
  secrets like the other credentials, and `CLAUDE.md` gains a rule:
  never read the vault, and never connect Obsidian tools to it.

## Milestone 8b — your facts in Obsidian, one way

With `VAULT_MODE=mirror`, a sync pass runs every minute and renders the
database into the vault:

- every active fact becomes `Anchor/Memory/0142-k3f9qa.md`. Its text is
  in the `fact` property, so an Obsidian Bases table shows it inline
  (`docs/vault/Memory.base`);
- every day with a journal entry or a check-in becomes
  `Anchor/Journal/2026-09-25-k3f9qa.md`.

It is one-way. An edit you make in the vault is **recorded and not
applied**: Anchor stores the file's new hash and changes nothing, and
the next change to that fact in the database overwrites your edit.
`/vault` says so. Applying edits is 8c, and `sync` mode behaves exactly
like `mirror` until then.

### Anchor never overwrites what it has not seen

Every write is compare-and-swap against the hash Anchor last recorded.
If you edit a file between the pass reading the manifest and writing
the file, the write gets a 412 and is skipped. The next pass records
your version first. A new fact's row is committed *before* its file is
created, so a crash in between leaves a row to reconcile, never an
untracked file. The tests crash the pass on both sides of the PUT and
check that it converges.

A rewrite keeps your own properties **verbatim**: the raw YAML lines of
every key Anchor does not own are carried over, never re-quoted. A file
whose properties the strict loader cannot read (for example, two
`fact:` lines left by a Sync merge) is not rewritten. It is quarantined
until the file changes again, because rewriting it would drop your
properties.

A digest over Anchor's own keys and the body decides whether a file
needs writing. It never includes `use_count`, `last_used_at` or your
extra properties. A pass over an unchanged database writes nothing, and
a bootstrap is paced by `VAULT_MAX_WRITES_PER_PASS` (50 a minute), not
sent as one burst.

### /forget, /delete, and the epoch

- **`/forget`** now deletes the fact's file on the next pass, also by
  compare-and-swap. Because a correction moves the file's row to the
  new head in the same transaction, a `/forget` of an id that was
  already superseded can never orphan a live file.
- **`/delete`** queues a `vault_purge` job inside its single
  transaction, whenever a token is set, in any mode. The job retries
  every five minutes, forever, without spending an attempt. The
  confirmation now says what Anchor cannot reach: Obsidian Sync keeps
  version history for up to a month.
- **A file from before a delete** carries the old epoch in its name and
  in `anchor_epoch`. When an offline phone re-uploads one, the next
  pass deletes it and never imports it.

### Two fixes on the way

- **`/forget` of an adopted technique.** The plan fixed a phase-4 bug
  by marking the card `forgotten`. On `main` that bug was already fixed
  another way, by protecting the technique (`/forget` refuses while an
  adopted card points at it), and that fix is the one kept. A protected
  fact keeps its file.
- **A check-in note that tripped the welfare check keeps its text in
  `checkin.note`.** The message is retagged; the note is not. The day
  file therefore leaves the note out on any day with a welfare message,
  or the day after, and a test proves no welfare text reaches any file.

## Milestone 8c — back from the vault (`VAULT_MODE=sync`)

In `sync`, the vault works in both directions for Anchor's own files.
Your notes outside `Anchor/` are never facts, whatever they say.

### What you can change from Obsidian

- **Edit `fact`, `kind` or `pinned`** in a fact file, on your phone or
  in the Bases table. The next pass (about a minute) applies it: a text
  or kind change supersedes the memory, and the old text moves to the
  file's `## Раньше`. Pinning obeys the same cap as `/pin`.
- **Create a file** from the template in `Anchor/Memory/`. It becomes
  a memory, keeps the name you gave it, and gains `anchor_id`.
- **Delete a file.** Anchor forgets the whole fact, every earlier
  version included, like `/forget` now does. It waits ten minutes
  first, and longer if Obsidian Sync only just restarted, so a rename
  that arrives as "delete, then create" forgets nothing.

Anchor compares three versions of every field: the one the file was
rendered from, the file now, and the database now. It applies only
the fields you changed. A stale file therefore never undoes a
correction made in chat. If you and the chat both changed the text,
your edit wins and the chat's version stays in `## Раньше`.

### What asks first

- **Any change to a `rule`**: a new rule, an edited rule, or a kind
  changed to or from `rule`. Telegram asks «Принять?» with
  [Да] [Нет, вернуть]. «Нет» puts the file back from the database.
- **More than three forgets within an hour.** One message asks about
  all of them, and «Нет, вернуть» brings the files back.
- An unanswered question resolves as «нет» after seven days. A button
  from before a `/delete`, or one pressed twice, answers «Устарело».

These limits are constants in `app/vault/limits.py`, not settings: a
deploy cannot loosen them.

### What is refused

A file is quarantined, and the memory left unchanged, when its
properties do not parse or have the wrong type (`fact: no` without
quotes), its kind is unknown, its text is empty, longer than 300
characters, looks like a secret or reads like an instruction to the
bot. The same happens when it duplicates another file or fact, or
creates or converts a technique. `/vault` lists up to five such files
with the reason in plain Russian. After a pass that changed anything,
one short notice goes out, respecting pause, quiet and welfare.

Files from before a `/delete` carry the old epoch and are deleted,
never imported. A journal page you edited by hand is never
overwritten.

## Milestone 8e — personal notes and generic knowledge

A note about CCRU and a note about your partner are both "notes", but
they are not the same kind of data. 8e gives every note Anchor can see
a class, before 8d indexes anything: `personal` (about you) or
`knowledge` (generic, true whoever reads it). Anything unclassified
stays invisible, exactly as an unopted note was in 8a. The spec is
`anchor-phase8e-plan.md`; for the parts its section 1 lists, it wins
over the phase-8 plan.

### Who decides the class

You do, always: no model and no heuristic ever assigns one. A note says
`anchor: personal`, `anchor: knowledge` or `anchor: never`, or a folder
rule in `Anchor/settings.md` covers it (`docs/vault/settings.md` is the
template). When they disagree, the stricter class wins: `never` beats
`personal` beats `knowledge`. 8a's `anchor: read` counts as personal,
because personal is the stricter of the two readable classes.

**vaultd decides, not the bot.** `classes.py` is the one place the rule
lives, and both the manifest and `GET /v1/file` call it. Its failures
all hide:

- **A broken settings file hides every note.** Dropping only the folder
  rules would also drop `never_folders`, and a diary note marked
  `knowledge` would appear. An unknown key is fatal too, so a typo like
  `never_folder:` cannot silently drop the never-rules.
- **Unreadable properties hide the note.** Two `anchor:` lines left by
  a Sync merge, an alias, an unclosed fence: any of these might have
  said `never`, so a folder rule must not be able to reveal the note.
- **An unknown value hides the note** whatever the folder says.
- **Invisible notes are counts, never paths.** The manifest's `summary`
  says how many notes conflict, still say `anchor: read`, or carry an
  unknown value. A test asserts that no path is in the serialised JSON.

Only a note's mark is cached, never its class, so an edit to the
settings file reclassifies every note on the next scan without
re-reading one of them. That took a fix: the cache used to evict every
note it did not list, and so re-read them all on every scan.

### Two tables the database will not let you mix up

`vault_chunk`, still empty, becomes `note_chunk_personal` and
`note_chunk_knowledge`. Each has a constant `note_class` pinned by a
CHECK and a composite foreign key to `vault_file(id, note_class)`, so
Postgres itself refuses a personal chunk under a knowledge file, and
refuses reclassifying a note while chunks of its old class exist. The
migration **refuses to run** if `vault_chunk` or a note file row has
rows, rather than guess their class.

Only `app/vault/notes_personal.py` and `notes_knowledge.py` touch
those tables. Each has the same three functions, `replace_chunks`,
`delete_for_file` and `search`, and `search` returns strings, never
ids. Both check consent themselves: `search` finds nothing and
`replace_chunks` refuses while it is off. 8d wires them in.

### Consent

`/vault notes on` sets `user_state.notes_consent`, and the reply says
what it means. `/vault notes off` deletes every note file row, which
takes both chunk tables with it, in one transaction. `/delete` resets
consent, or the next pass would rebuild the index `/delete` just wiped
from the same notes. `/vault` gains a line of counts:

```
Заметки: личные 12 · знания 40 · проверить: конфликт 2, anchor: read 3 · не прочитано: неизвестная метка 1
```

With consent on, that line costs one manifest request, in `status`
mode too, so you can check the classification before mirroring. This
is the only request 8e adds.

### What each class may reach

This is the contract. A later phase that adds a consumer of notes cites
it, and extends the isolation tests.

| Where | Personal notes | Knowledge notes | Lens notes (L1–L5) |
|---|---|---|---|
| The persona's reply to you, in Telegram or the web chat | yes, as «Из личных заметок» (8d) | yes, as «Справка» (8d) | as knowledge; from L5, open threads the reflection rephrased on the lens reach it as notebook entries, never a note's own text |
| The extractor, the welfare classifier, the tick, proactive messages, scene summaries | never | never | never |
| The notebook's per-conversation reflection, `/mind` | never | never | never (L5 keeps it lens-free) |
| Idle work: consolidate, prebrief, canary, backfill | never | never | never |
| Idle reflect (L5) | never | never | **yes, via the selector, while `LENS_REFLECT_ENABLED` is on**: the catalog and the notes it picks, beside Echo's draft notebook changes (never the week's own input); only open threads are rephrased, never observations |
| Idle critique (L5) | never | never | **lens ids only**: which notes stood behind the grounded amendments, orders and entries live at each rated reply, into the run's summary; no lens text, no call |
| The lens garden, an idle job (L3) | never | never: a knowledge note is an anonymous id in its graph, and its title is only matched locally, never sent | **yes, weekly, while `LENS_GARDEN_ENABLED` is on**: titles, catalog summaries (or the start of the text, as in L2), lens links and counts of knowledge links go to the model, never a whole body |
| `Anchor/Reports` in the vault (L3) | never | never named | titles, as `[[links]]` to lens notes |
| The weekly review | never | never | **yes, via the selector (L2)**: the catalog and the notes it picks, never with the week's own input |
| Idle research, `/study`, `/read`, distill, search, anything that leaves the system | **never, in any phase** | not in 8e; a later plan may allow it | never, except lens research below |
| Lens research's query call, an idle job (L4), after your tap on «исследовать» | **never, in any phase** | never | **the gap's kind, detail and proposed title, and the titles and catalog summaries of its lens notes**, to the model; the query it writes goes to Exa, pages only from `PACKET_LENS` |
| The topic suggestion call (`/interests suggest`, and the weekly idle batch) | never | never | **yes, while `LENS_ENABLED` is on**: titles and catalog summaries only (a note without a summary gives the first 300 characters of its text, so a short one goes whole), capped by `INTEREST_SUGGEST_MAX_CHARS`, beside your saved topics and the texts of suggestions you dismissed; it searches nothing, and a topic is searched only after your tap |
| «Применить» (L6a), after your tap | never | never | **the two lens notes' text**, each up to 12,000 characters, to the garden's model; the line it writes goes into both notes only after «Да, записать» (`anchor_edited_by: echo`, undo for 14 days) |
| Echo's inbox writes (L4, «в Inbox») | never | **new notes in `echo_inbox` only** (vaultd-enforced: create-only, `anchor: knowledge`, `anchor_edited_by: echo`, undo for 14 days) | never: only you promote a note (move it into a lens folder and mark it `anchor: lens`) |
| `/grok` and the MCP endpoint xAI reads | not grantable in 8e | not grantable in 8e | never |
| Claude connector's `search_library` (C3) | never | yes, under `/claude library on` | yes, as knowledge |
| Claude's write tools (W2) | never | yes, under `/claude library write on` | read as knowledge (`get_note`, `list_tree`); written **never**: only you change the lens |
| Web panels | not shown in 8e | not shown in 8e | not shown |
| Becoming a memory fact | never automatically | never automatically | never automatically |
| Encrypted backups | included; deleted by `/delete` | same | same |
| `/export` | left out (derived from the vault) | left out | left out |
| Claude Code | never: the vault is off limits, lens notes aside, **except inside a code window you opened (CW1)**: any note not `never` or under `Anchor/`, relayed by the bot, counted | same: never, except inside a code window | **yes, through the `anchor_lens` role**, while `/lens code on` (L3: also the garden's gaps, `lens.gaps(n)`; L5: reflect rounds in `lens.rounds(n)`), and inside a code window like any note |

If notes ever reach `/grok`, personal and knowledge will be separate
scopes, both off by default.

`tests/test_vault_notes_isolation.py` pins the imports. Only
`app/core/turn.py` and `app/vault/` may import either note module, in
any spelling, and the plan's forbidden list is named again beside the
allowlist. Only each access module may name its own table, as a model
or as SQL. The idle, research and autonomy isolation tests name both
modules too, where each subsystem already looks. Each rule was checked
by a deliberate edit that made it fail, then reverted.

### What else changed

- **Settings.** `VAULT_KNOWLEDGE_ENABLED`, `VAULT_PERSONAL_ENABLED`,
  `VAULT_KNOWLEDGE_IN_PROMPT` and `VAULT_PERSONAL_IN_PROMPT` are declared
  and bounded (0–5), and read by 8d. They replace the phase-8 plan's
  `VAULT_NOTES_*`.
- **`/privacy`** gains a line about notes, and `docs/privacy.md` gains
  its English version, plus the planner line it had been missing. A
  test now keeps the two the same length.
- **The client refuses** a note entry with no class or a foreign class,
  an Anchor entry that carries one, and a manifest without a valid
  summary. An old vaultd behind a new bot therefore fails closed until
  the vault service redeploys.

## Milestone L1 — the lens

A handful of your knowledge notes, on people and concepts (Ashby,
Beer, requisite variety…), are the frame Echo will reason with when it
improves itself. L1 builds the pipe: the class, the graph, the bot's
copy, and Claude Code's door. Echo does not read the lens yet (L2). The
spec is `anchor-lens-plan.md`; for this feature it wins.

### You decide what is lens

`anchor: lens` on a note, or `lens_folders: [...]` in
`Anchor/settings.md` (docs/vault-setup.md, section 8). `lens` is the
least strict class: `never > personal > knowledge > lens`, so stricter
wins can only shrink the lens, never grow it. `lens_person_folders`
names the folders of notes about people; every other lens note is a
concept, and an entry outside every lens folder makes the settings file
invalid, which hides every note. For every existing reader, a lens note
is knowledge: it is indexed and `search_library` finds it. Claude's
write tools refuse it, as a source or a destination.

### The graph

vaultd's `GET /v1/knowledge/graph` returns the knowledge and lens notes
(title, class, person or concept, frontmatter `aliases`, `tags`,
`summary`, `domain`, `domain2`, length) and the links between them,
parsed by `links.py`: body links (`type: link`) and the wikilinks in
the four typed properties `author`, `extends`, `opposes` and `answers`
(`type` is the key; anchor-vault-org-plan.md section 3). Quote a typed
link, `author: "[[Ashby]]"` or a list of quoted links, as Obsidian's
property editor does: unquoted, `[[Ashby]]` is YAML for a nested list
and gives no edge, silently. A domain is one of philosophy, mind,
technics, politics, art, religion, or null.
A link to a note that does not exist keeps its target text. A link to
a note that exists but is not the bot's to see is `{"outside": true}`
and its type, with nothing that names it. At most 2000 nodes, as for
the tree. The bot keeps each edge's type in `note_link.type` and the
domains on `vault_file`.

### The bot's copy

While notes consent, `VAULT_KNOWLEDGE_ENABLED` and `LENS_ENABLED` are
all on, each sync pass keeps every lens note whole in `lens_note`,
refreshes `note_link` from the graph, and records a `lens_version`
when the lens changed. Turn any of them off and the next pass deletes
the copy. `app/vault/lens.py` is the only module that touches these
tables (`tests/test_vault_notes_isolation.py`), and their debug views
carry ids, hashes, lengths and counts, never a title or text.

### Claude Code reads it, and you see each read

The `anchor_lens` role, `NOLOGIN` until you say `/lens code on`, may
call two `SECURITY DEFINER` functions and nothing else: `lens.notes()`
and `lens.graph()`. Each call writes a `lens_read` row, which `/lens`
counts for today and the daily Claude digest reports as «Claude Code
прочитал линзу: N раз»; a call whose row was rolled back still leaves a
gap in the row ids, reported as a read without a record. `/lens code off` closes the login and ends open
sessions. CLAUDE.md keeps lens text out of the repo. Setup:
[docs/claude-access.md](docs/claude-access.md), "Lens notes"; why it is
built this way: docs/decisions.md, "L1 — the lens".

## Milestone L2 — the review reads the lens

With the lens on (`LENS_ENABLED`, and 1 to `LENS_CATALOG_MAX_NOTES`
notes), the weekly review picks the lens notes that fit its week and
grounds its proposals in them (`anchor-lens-plan.md` §6, §7). With it
off, the review is exactly what it was.

### How a round runs

1. The review's own analysis, unchanged: same model, prompt and input.
2. **The selector**, one call on the same model: it sees that
   analysis and a one-line catalog of the lens (title, person or
   concept, summary, linked lens notes, rounds since last used), never
   the week itself. It picks at most `LENS_ROUND_MAX_NOTES` (6) notes,
   within `LENS_ROUND_MAX_CHARS` (24000) of bodies, and says why. It is
   asked to include a note unused for four rounds or more when one
   fits, so the lens does not shrink to two favourites. Picking none is
   allowed.
3. **Grounding**, one more call, when it picked any: the analysis plus
   the picked notes, as reference material and never as your views.
   It rewrites the proposals, each naming the notes it rests on. They
   replace the first pass's proposals, under the same kinds, caps and
   screening. The review's prohibitions (no raising intensity, no
   punishments) outrank any note.

Each round is a `lens_round` row (the notes picked, the selector's
reason, `grounded`, `empty` or `fallback`). If either extra call fails
(provider error, bad JSON, the spend cap), the review keeps its first
proposals and records `fallback`: the lens never fails a review. Both
calls are charged to the review's ledger category and cap.

### What you see

- The proposal card shows «основание: A, B», the current titles of the
  notes a proposal rests on, and a button «почему эти заметки?» that
  answers with the selector's reason.
- `/lens` adds «последний разбор: <date>, <outcome>».
- Claude Code can read the rounds, with their outcome and the picked
  notes' titles, through `lens.rounds(n)` on the `anchor_lens` role,
  counted like any lens read. Never the reason: it is written from
  your week, so only you see it; `debug.lens_round` has everything but
  the reason too.
- The lens's summaries and the picked notes now go to the model
  provider during the review, only while `LENS_ENABLED` is on
  (docs/privacy.md). `/delete` erases `lens_round` with the other lens
  tables, and `/export` leaves it out, as it leaves them out.

Why it is built this way: docs/decisions.md, "L2 — the review reads the
lens".

## Milestone L3 — the lens garden

Once a week Echo looks at the lens as a graph and proposes what is
missing (`anchor-lens-plan.md` §8). Off by default: set
`LENS_GARDEN_ENABLED=true` on top of `LENS_ENABLED`, with `VAULT_MODE`
`mirror` or `sync`, **after** the vault service is redeployed with
`Anchor/Reports/` writable (docs/vault-setup.md).

1. **An idle job, `lens_garden`,** runs at most once per local ISO week
   and 168 hours after the last run, only with 3 to
   `LENS_CATALOG_MAX_NOTES` lens notes, and not at all when the lens
   has not changed since the last run and no gap is marked done.
2. **Step 1 is deterministic** (`app/core/lens_graph.py`, stdlib only):
   orphans, dead ends, wanted notes (links to nothing), unlinked
   mentions, hubs, clusters, holes between clusters, people without
   concepts, stale notes.
3. **Step 2 is one model call** (`LLM_MODEL_SAFETY`, temperature 0, at
   most `GARDEN_MAX_TOKENS`): it gets step 1's findings, the involved
   notes' titles, catalog summaries (or the start of the text) and lens
   links, never a whole body, a knowledge title, a dialog or memory, and
   proposes up to ten gaps: a link, a missing note, a tension, a bridge
   between clusters. An empty answer is fine. A failure writes nothing and retries tomorrow.
4. **Dedup and recheck.** A gap is keyed by its kind and its notes'
   titles, so one you dismissed does not come back, even after a move.
   Each run rechecks open, done and (L4) researched gaps: one that now holds (the link
   exists, the note was written) is closed; one you marked done that
   still fails comes back, marked «снова».

### What you see

- **One Telegram message per run**, after the vault pass has written
  the report: the week, how many gaps are new, back again and still
  open from earlier weeks, the report's path, then the gaps, numbered
  (kind, notes, proposed title, one sentence of detail, «снова» if it
  came back). Each open gap has a row of two buttons, «N · сделал» and
  «N · не нужно». A tap marks that gap in the same message («—
  отмечено: сделал (проверю в следующем саду)» or «— отмечено: не
  нужно») and removes its row; the keyboard goes when no row is left.
  The message waits for quiet hours, `/quiet`, a pause and the welfare
  cooldown to pass. Telegram's 4096-character limit may shorten the
  details; the report has them whole.
- **The report, `Anchor/Reports/Lens garden <week>-<epoch>.md`**: the
  gaps by kind with their status, «Ещё открыто» from earlier weeks,
  and «Структура» (hubs, named clusters, orphans, dead ends, wanted
  notes). It links only to lens notes; everything the model wrote is
  escaped, so it can hold no link, tag or embed. Edits there are not
  read: mark gaps in Telegram. Edit the file and Echo stops touching
  it; delete it (in `sync`) and it is not recreated.
- `/lens` adds «Сад: <дата>, открыто N»; `/digest` «Сад линзы: новых
  N, решено M».
- Claude Code can read the gaps through `lens.gaps(n)`, counted like
  any lens read, with a resolved gap shown as `closed`.
- The lens's titles and summaries go to the model provider weekly while
  the garden is on (docs/privacy.md). Turning notes consent, the
  knowledge index or the lens off deletes the garden; `/delete` erases
  it and the reports; `/export` leaves it out.

Why it is built this way: docs/decisions.md, "L3 — the lens garden".

## Milestone L4 — lens research into `Echo/Inbox`

A gap the garden raised can be researched on the web, on your tap only,
and what you accept becomes one knowledge note in the vault's inbox,
never a lens note (`anchor-lens-plan.md` §9). Off unless
`RESEARCH_ENABLED`, `LENS_ENABLED`, `LENS_GARDEN_ENABLED` and
`IDLE_ENABLED` are all on and `PACKET_LENS` is not empty; **deploy the
vault service first** (docs/vault-setup.md, section 10).

1. **The tap.** Under a live `missing_note`, `tension` or `bridge` gap
   the garden message has a row «N · исследовать» (never for `link`,
   never twice for one gap). A tap spends one of `/study`'s
   `RESEARCH_JOBS_PER_DAY` and queues the research, or answers
   «Исследования выключены.», the quota or the budget text and changes
   nothing. The item then reads «— исследую, итог придёт отдельным
   сообщением».
2. **The research** runs as an idle job, `lens_research`: one model call
   writes an English search query from the gap and its lens notes'
   titles and summaries only (never a dialog, memory, personal or
   knowledge note), and Phase 4's pipeline searches only `PACKET_LENS`
   (`plato.stanford.edu`, `iep.utm.edu`, `philpapers.org`, `arxiv.org`,
   `en.wikipedia.org`, `pangaro.com`, `asc-cybernetics.org`; no
   `archive.org`, which would let in `web.archive.org`), fetches,
   and distills cards that answer the gap, under
   `RESEARCH_JOB_USD_CAP`. A research not finished in 3 days is dropped.
3. **The result is its own message**, as soon as the job finishes, with
   the garden message's holds (quiet hours, `/quiet`, a pause, the
   welfare cooldown): the gap, up to six «• card (domain)» lines,
   «скрыто: H», and «в Inbox» / «не нужно». A tap edits that message
   and removes the buttons. Nothing found sends «ничего не нашлось»,
   and the gap is open again (its «сделал» / «не нужно» back, no second
   research); so is a result left untapped until its cards expire
   (`RESEARCH_CARD_TTL_DAYS`, 14). A gap the garden closes while its
   research runs (the note now exists) is rechecked like an open one;
   its result is then dropped unsent, and the quota spent at the tap is
   not returned.
4. **«в Inbox»** writes one note, named after the proposed title (a
   missing note) or «A — B», into `echo_inbox` (`Echo/Inbox` by
   default): frontmatter `anchor: knowledge`, `domain` (and
   `domain2`) from its lens notes, `tags: [resource]`, `source_urls`,
   `gap`, stamped `anchor_edited_by: echo`; «Исследование Echo; это не
   линза.»; links to the gap's lens notes; each card with its verbatim
   quote and URL. The gap becomes done, and the next garden checks it.
   `/lens undo` takes the newest note back within 14 days, unless you
   edited it. To make it part of the lens, move it into a lens folder
   **and** change its mark to `anchor: lens`.

Cards never become memories and never appear in `/notes`. Claude Code
sees none of it (docs/claude-access.md). `/delete` erases the records
but leaves the inbox notes, which are yours; `/export` includes the
write records. Why it is built this way: docs/decisions.md, "L4 — lens
research into `Echo/Inbox`".

## Milestone L5 — reflection and critique read the lens

With `LENS_REFLECT_ENABLED` on (on top of `LENS_ENABLED`, and 1 to
`LENS_CATALOG_MAX_NOTES` notes), the idle reflection picks lens notes
for itself and may rephrase its draft's open threads on them
(`anchor-lens-plan.md` §7, §10). Off, or when the draft has no open
thread, the reflection is exactly what it was.

1. **Pass 1, unchanged**: one call, same prompt and input, a validated
   draft of notebook changes (adds, closes, updates).
2. **The selector** sees that draft (minus closes) and the catalog,
   never the week; rotation counts reflection rounds only, so the
   review's «не выбирали 4 раунда» still means four weeks. Its reason
   is discarded: a reflection round stores none.
3. **Grounding** sees the draft's open threads only and the picked
   notes, and may only rephrase: at most 3 rewrites, each naming the
   notes it rests on. Code keeps a rewrite only if it is a thread the
   draft had, names a picked note, passes the notebook's own checks and
   quotes no note's title or text; otherwise the draft item stands.
   Observations are facts about you and are never rephrased. Closes and
   kinds are always the draft's: a note cannot close a thread or add
   an intention.

Each run with the lens active is a `reflect` round in `lens_round`
(`grounded`, `empty` or `fallback`, no reason); a rephrased entry
carries the round and its notes' ids. The per-conversation notebook
stays lens-free, and its updates clear those ids. A failed call keeps
the draft and records `fallback`: the lens never fails a reflection.
Both extra calls count against `IDLE_JOB_USD_CAP`.

Critique makes no extra call: with `LENS_ENABLED` on, for each reply it rates, it records the
lens notes behind the grounded amendments, standing orders and
notebook entries that were live then, as ids in the run's summary
(`/export` only; never a log line, never Claude Code). Grounded threads
stay when you turn the lens off, until they close or expire. `/lens`
adds «Последняя рефлексия с линзой: <date>, <outcome>», and Claude Code
sees the reflection's picks in `lens.rounds(n)`, never why. Why it is
built this way: docs/decisions.md, "L5 — reflection and critique read
the lens".

## Milestone CW1 — the code window

A debug mode (`anchor-code-window-plan.md`). The lens door is a Postgres
login, which a Claude Code cloud session cannot open, and it reads lens
notes only. The code window is an HTTPS route on the bot: you open a
window from Telegram, and for 1, 6 or 24 hours Claude Code can list and
read your vault notes, all of the vault or the folders you name. Off
unless `CODE_ACCESS_ENABLED`, `CODE_ACCESS_TOKEN_SHA256` and the vault
service's `VAULT_CODE_ACCESS` are set; **deploy the vault service
first** (docs/vault-setup.md, section 13).

1. **You open it.** `/vault code on [1h|6h|24h] [папка; папка]` sends a
   card with the number of notes it would open, the folders and the
   lifetime; nothing is open until «Открыть». `/vault code` shows the
   state, `/vault code off` closes it. One window at a time; it closes
   itself. Telegram only.
2. **Claude Code reads.** Three `POST` routes under `/code/v1`: `status`,
   `tree` (the notes of the window, or of one folder in it) and `file`
   (one note's text), with a bearer token whose sha256 alone is in the
   bot's environment. No window, or the wrong token, and it gets
   nothing.
3. **Two things stay closed in every window:** `never` notes and
   everything under `Anchor/`. The vault service refuses them itself,
   whatever the bot asks, and refuses anything else it should not serve
   (a symlink, a dot-folder, a file that is not `.md`, over 2 MiB), all
   with the same 404. When `Anchor/settings.md` is unusable it serves
   nothing (409).
4. **You see every read.** A Telegram message at a window's first read,
   the files read so far in `/vault code`, and a line in the daily
   digest, «Claude Code читал vault: N файлов, M запросов». The bot
   stores counts only (`code_window`, `code_read`), and logs no token,
   path, folder or text. The notes pass through its memory and are
   forgotten. `/delete` erases the two tables, and `/export` leaves them
   out.
5. **Limits.** 120 requests a minute; `CODE_FILES_PER_WINDOW` file reads
   per window (2000); 5000 notes in a tree; ten wrong tokens lock the
   routes for an hour. The lockout and the rate limit reset on a redeploy.

What Claude Code reads stays in its session: CLAUDE.md applies the lens
rule to it. `/vault code` is a different door from `/lens code`. Setup:
[docs/claude-access.md](docs/claude-access.md), "The code window (CW1)";
why it is built this way: docs/decisions.md, "CW1 — the code window".

## Milestone S — heavy work on the Claude subscription, and web search from chat

Research, the deep idle work and the weekly review used to be paid per
token through OpenRouter. They can wait, and the owner already pays for
a Claude subscription that Relay runs on, so they may run on it now.
Everything is off until `CLAUDE_SUB_ENABLED` and a role pointed at a
`claude-sub/` model. Why it is built this way: docs/decisions.md, S1 to
S3.

### A third backend, behind the same seam

A model id `claude-sub/claude-...` is not sent to OpenRouter:
`OpenRouterProvider.complete` hands it to the backend app/main.py
installs (app/llm/claude_sub.py), the way `anthropic-api/` ids go to
Anthropic's API. Each call is one short-lived Claude Code CLI process,
the one bundled in the `claude-agent-sdk` wheel, signed in with
`CLAUDE_CODE_OAUTH_TOKEN`. The resolver, the menu, the ledger, `/export`
and the research pipeline see one more model id. At boot the CLI is run
once with `--version`; if it does not start, the route stays off and the
log says `claude_sub_probe`.

The CLI starts with nothing of Echo's: a wrapper
(app/llm/claude_sub_cli.sh) execs it under `env -i` with a temp home of
its own, so the database URL, the bot token and `ANTHROPIC_API_KEY`
never reach it, and every call checks that the CLI is billing the
subscription (`apiKeySource == "none"`) before it reads an answer. No
settings, MCP servers or skills are loaded, every file, shell and fetch
tool is refused, and no transcript is written.

### Two new roles, and the ones that may move

«Исследования» (`RESEARCH_MODEL`) runs `/study`, `/read`, `/interests
run`, idle and lens research, and `/web`; «Глубокие» (`DEEP_MODEL`) runs
the idle reflection, the weekly review and `/review`, and skill
drafting. Both default to the safety model, so nothing changes until you
switch one. These two, «Сад» and «Темы» may take a subscription model;
the chat, summaries, checks, judge and welfare shadow may not, at boot,
in 🧠 Модели or in the Mini App. A subscription that is busy for hours
must never leave the chat or a welfare check without a model.

### When the subscription is busy, the work waits

Every rate-limit reading the CLI reports is kept. Before a call, the
route refuses while the five-hour window is at `CLAUDE_SUB_SKIP_PERCENT`
(70) or more, overage is in use, a window is rejected, a 429 is less
than 15 minutes old, or today's subscription calls reached
`CLAUDE_SUB_MAX_CALLS_PER_DAY` (60). Then:

- a research job goes back to the queue until the reset (24 hours at
  most), without spending an attempt;
- an idle kind is skipped `sub_busy` (`/digest` shows it) and tried
  again on the next tick;
- the scheduled weekly review waits until the end of the evening's
  window, and is skipped after it; `/review` says when to try again;
- `/web` says «Подписка на лимите до HH:MM — поищу тогда».

Nothing is sent to OpenRouter instead. A wrong token, plan or billing
source is not waited out: the work fails with its code, and you get
one «Подписка недоступна: …» message per outage.

Any other failed call (a timeout, a refusal, a CLI error) ends the job
at once with the subscription's own code, «Не получилось: подписка
Claude не ответила вовремя.», rather than being retried into
«задание прервалось на полпути».

### reddit.com and the subscription's search

The research role's searches on the subscription use the CLI's
WebSearch tool, restricted to the packet's domains. Anthropic's search
returns nothing from **reddit.com** for many topics, so the default
`forums` packet (`PACKET_FORUMS=reddit.com`) can come back empty. The
job then says so: «Не получилось: поиск не вернул ни одной страницы с
сайтов набора (forums: reddit.com); можно добавить другие сайты в
PACKET_FORUMS.» (`no_results_provider`). Add other forum domains to
`PACKET_FORUMS`; nothing falls back to OpenRouter's search. A search
whose pages were all off the packet says «…только с других сайтов…»
(`no_results_filtered`), and one whose pages were all read in the last
30 days says that (`no_results_recent`). With `RESEARCH_SOURCES_ENABLED` both
texts point at /menu → Исследования → Сайты пакетов instead of the env
var, and a `no_results_filtered` line whose search kept candidates
carries «➕ domain» buttons for them. The job's log line «research
search found nothing» carries the attempts, the citations returned and
the packet's domains, never a URL.

### When a research job fails

Every code a job can end with (`JOB_ERROR_CODES` in
app/research/jobs.py) has its own Russian phrase in app/tg/research.py,
pinned by tests. A code without one would read «техническая проблема
(код: …)», with the code, so it can be reported; the same goes for the
lens garden's and lens research's replies and `/interests suggest`'s
failure line.

A subscription call is ledgered at $0 (`cost_source='subscription'`),
so the dollar caps no longer limit it; the quotas, the daily call cap
and the guard do. `/state` has a «Подписка» line, and the Mini App's
Лимиты a «Подписка Claude» card: the windows with their reset time and
the time of the reading (the CLI reports limits only during a call, so
a reading can be old), today's calls against the cap, and what they
would have cost on the API, which is not charged.

### Web search from chat

`/web <вопрос>` (and «🔎 Поискать в сети» in `/menu` → Исследования)
runs like `/read`, out of character: the pause words, the welfare check
on the question alone, its own quota, the money caps. The research role
searches any public site, Echo's own fetcher reads up to two pages, and
the answer is two to four sentences, each with a verbatim quote and a
numbered source. It is stored out of character, so the persona, memory
and summaries never read it; «💾 Сохранить карточкой» keeps it as
techniques.

With `WEB_AUTO_ENABLED`, a detector on the research role reads your
latest message, that one only, and may decide to look something up.
The reply goes out first; the search runs after it, as the same `/web`
job on its own quota (`WEB_AUTO_PER_DAY`), and its answer comes as a
separate «🔎» message naming what it searched. The detector's own calls
have a cap too (`WEB_AUTO_DETECT_PER_DAY`), since a message it decides
not to search still costs one; on the Claude subscription it also stops
once today's calls reach half of `CLAUDE_SUB_MAX_CALLS_PER_DAY`, so chat
never spends the calls research and the deep work wait for. Pause
words, check-ins, neutral mode and anything welfare flags stop it. The persona model
still never gets a tool.

### Before you turn it on

- Check Anthropic's current terms for using a subscription from a
  personal bot, as for Relay, and the claude.ai setting on whether
  your chats may be used for training: these prompts are kept under
  that account's terms, not the API's (docs/privacy.md).
- The windows are shared with Relay and your own Claude use. 70% leaves
  them room; lower it if Echo gets in your way.
- Each call starts a CLI process next to the bot. Watch the service's
  memory in Railway metrics after the first research job; if it is too
  tight, the same module can move into its own private service, like
  vaultd.

## Web UI

A minimal Russian-language web chat for this same single-user bot,
served by the same aiohttp process. Off by default (`WEB_UI_ENABLED=false`);
turning it on requires `MODE=webhook` and an `https://` `PUBLIC_URL`
(`http://localhost`/`127.0.0.1` only for local dev) — `check_runtime_settings`
refuses to boot otherwise.

**Enable it:**

```bash
uv run python scripts/web_passphrase.py   # prints WEB_PASSPHRASE_HASH=...
```

Set `WEB_UI_ENABLED=true` and the printed `WEB_PASSPHRASE_HASH` in the
deployment environment, then open `PUBLIC_URL` in a browser.

**Pages** (the switcher at the top left):

| Page | What is there | Telegram equivalent |
|---|---|---|
| Сегодня | a pending proposal, the day's action, debts, today's check-in, focus / quiet / pause, spend | `/due`, `/paid`, `/checkin`, `/focus`, `/quiet`, `/out`/`/in`, `/state` |
| Чат | the conversation | the chat |
| Память | Факты (memories), Блокнот (notebook), Договорённости (standing orders) | `/memories`, `/mind`, `/order`, `/orders` |
| Дневник | the weekly review and its proposals, the 30-day check-in chart, the journal, decided proposals, style amendments | `/review`, `/amendments` |
| Лимиты | read-only: today's spend against the daily and idle caps, the OpenRouter key's usage and balance, 14 days of spend (per day, category and model), the daily quotas, Claude's write caps in use | `/state`, `/claude limits` |
| Настройки | appearance (theme, density; stored in the browser), intensity, time zone, Obsidian notes, the planner's sync, Claude's connection (read-only), background work with undo, Claude's write limits | `/intensity`, `/tz`, `/vault notes`, `/planner`, `/digest` |

Changes made on these pages are silent in Telegram; they go through the
same `app/core/` functions the commands use (audit source `web`).

**Security model.** Every web message becomes a synthetic Telegram
`Update` (negative `update_id`, `source='web'` in `telegram_update`)
that the same single-concurrency worker feeds through the exact same
`Dispatcher` as a real Telegram message — pause words, `/out`/`/in`,
the daily spend cap, the welfare check, scenes and extraction all apply
unchanged, because none of `app/core/` had to change at all. Replies to
a web-origin message go to the web only (Telegram-origin and proactive
messages are mirrored into the web view too, so it shows the whole
conversation). Login is two factors: a passphrase (stdlib `hashlib.
scrypt`, `N=2**17`), then an 8-character one-time code the *real* bot
sends to `ALLOWED_CHAT_ID` — a stolen passphrase alone is not enough.
Sessions are an opaque cookie whose sha256 alone is stored in Postgres;
`/weblogout` (Telegram-only, obviously) revokes every session and
closes every live connection at once. The page ships a strict CSP
(`script-src 'self'`, `require-trusted-types-for 'script'`), renders
all bot/user text with `textContent` only (no markdown, no
auto-linking — model output is untrusted), and every `/api/*` request
is checked against `Sec-Fetch-Site`/`Origin` before anything else runs,
failing closed when either is missing or wrong.

**Limitations.** `/delete` and `/export` are refused on the web, in two
independent layers (an ingress-side command match, and an
`is_web_sink` guard inside the handlers themselves) — a stolen web
session must not be able to wipe the data or produce a bulk export;
both stay Telegram-only, and so do linking the planner (`/planner_link`),
opening access for grok.com (`/grok`), and Claude's connection and
library switches (`/claude`). Proposal confirmations (due-action/focus/rule
prompts) and the outbound nag's buttons are Telegram-only too — they
are issued by the background job path, which always uses the real bot,
not the per-row bot the update path picks; the web view shows their
text but their buttons do not appear there, and the confirmation is
Telegram-side. Rate limits and the in-memory login-code/session state
are per-process, so this assumes the single Railway replica the rest of
this README already assumes (see "Deploy" above).

## Decisions

The `## Hardening H*` sections that used to live here have moved to
[`docs/decisions.md`](docs/decisions.md), along with 4a's decisions.
This file is how to run and understand Anchor; that one is why it is
shaped the way it is.

## Local setup

```bash
uv sync
cp .env.example .env
# edit .env: TELEGRAM_BOT_TOKEN, TELEGRAM_SECRET_TOKEN, ALLOWED_CHAT_ID,
# DATABASE_URL (e.g. postgresql://anchor:anchor@127.0.0.1:5432/anchor_dev)
uv run alembic upgrade head
```

## Run locally (polling)

Set `MODE=polling` in `.env`, then:

```bash
uv run python -m app.main
```

Polling mode calls `delete_webhook` on start, then long-polls
`getUpdates`, feeding the same allow-list/enqueue path the webhook route
uses. It is for local development only; production runs `MODE=webhook`.

## R0 — what the extractor may remember

The first milestone of `anchor-recall-skills-plan.md`. The post-turn
extractor's prompt gains grounding rules adapted from Hermes Agent
(Nous Research, MIT; `docs/licenses/MIT-hermes-agent.txt`):

- a fact rests on the user's own words, and Echo's replies are not a
  source;
- nothing is read from tone, topic or a joke;
- a one-off request or a day's mood is not a preference;
- a preference or rule needs the user's own «всегда», «с этого момента»,
  «больше не» or «запомни», or a standing like or dislike said outright;
- when in doubt, nothing is saved.

Nothing else in the extractor changes: the schema, `validate`, `_apply`
and its write paths are as they were.

```
python -m eval.extract --runs 3              # the current prompt, ~$0.02
python -m eval.extract --runs 3 --prompt v1  # the prompt before R0, as baseline
python -m eval.extract --dry-run             # check the cases, call nothing
```

**Manual only**, like `eval.welfare`: it compares, it does not gate. It
runs the cases in `eval/extract_cases.toml` (all invented) through the
production call on the safety model and stops before anything is
applied. It counts **false saves** (something surfaced on a turn where
nothing should be remembered) and **misses** (a fact said outright that
did not surface). R0 is accepted when the current prompt has fewer false
saves than v1 across three runs, and at most one more miss.

## R1 — recall

`/find отпуск грузия` answers with the conversations where those words
came up, best first: each one's date, then up to two matching lines
marked «ты» or «Echo» (the whole message when it is short, the matching
fragment when not), or the conversation's summary when only that
matched. The search is Postgres's Russian full-text search, so
«грузии» finds «Грузию» and «Грузия»; every word must be there, and
"кавычки" and `-слово` work as in a search box. It reads chat and
check-in messages, both sides, and closed conversations' summaries,
never out-of-role messages, system or canned rows.

What it does not do, on purpose (docs/decisions.md, "Recall: /find
stays out of the prompt"):

- **The results never reach the model.** Echo does not search its past
  to answer you; only you do. An earlier decision already rejected
  full-text ranking for what goes into the prompt, and that stands.
- **Nothing about a search is kept.** The reply is sent directly and
  the turn is recorded as `[/find]`, so neither the query nor the quoted
  lines become a new message (a canned reply would have stored the
  quotes, which the next search would then find). The log line has a
  count and a duration only.
- **Telegram only.** The reply quotes your history, so the web chat
  neither shows the button nor runs the command, and refuses it if
  forged, like `/export`.

The index is two GIN expression indexes (migration `c4e8a2f61d39`),
not a stored column: no second copy of the text, and `/delete` or the
message retention sweep take its entries with their rows.

## R2 — memory confirmation

The extractor reads each exchange and decides what is worth
remembering (see "R0" above for what it may remember at all). By
default it writes those facts straight to memory. With
«🙋 Спрашивать перед записью» on (`/menu` → Память, shown when
`MEMORY_CONFIRM_ENABLED`), it writes nothing: each fact it would have
written waits in `memory_candidate`, and once a day a card asks.

```
Я бы запомнил:
1. Не пьёт кофе
2. Живёт в Руане

Отметь, что оставить. Что не отметишь, забудется через 3 дн.
[1 · ✓] [1 · ✖]
[2 · ✓] [2 · ✖]
[Все] [Ничего]
```

- **When.** At most one card a day, once the conversation has gone
  quiet for `SCENE_IDLE_HOURS` (the rule that closes a scene), and only
  outside quiet hours, a pause and `/quiet`: a card held back waits for
  the next allowed moment rather than being dropped.
- **What ✓ does.** Writes the fact through the same path the extractor
  used (`source='extractor'`): a near-duplicate of something already
  remembered is not written twice, and a correction supersedes the fact
  it corrects. The card re-renders in place, ✓ and ✖ marking what is
  decided. A tap on an item already decided, expired, or moved to a
  newer card answers «Устарело.».
- **What is not held.** Rules are still proposals, at any confidence,
  as before. `/remember` is your own write and goes straight in. A fact
  already in memory, or already waiting, is not asked about again.
- **How long.** An unanswered fact expires after
  `MEMORY_CANDIDATE_TTL_DAYS` (3); at most `MEMORY_CANDIDATE_MAX` (10)
  wait at once, the oldest expiring first. A decided one is deleted 30
  days after the decision. `/export` carries them, `/delete` empties
  them and turns the switch off.

## R3 — skills

Hermes Agent writes itself "skills": procedures it learned. Echo's are
the same idea with you in the loop. Once a week (the `skill_draft` idle
kind, at most every seven days, and only after at least three
conversations closed with a summary), the checks model reads the week's
conversation summaries, the notebook's observations and the skills you
already have, and may draft up to two lines:

```
Похоже, тебе помогает:
«Когда трудно начать дело: начни с пяти минут — маленький старт снимает напряжение.»

Запомнить как приём?
[Запомнить] [✏️ Править] [Нет]
```

- **Drafting is cautious on purpose.** A skill must rest on at least two
  conversations; one-off stories, an attempt that never worked, «X не
  работает» and problems that went away by themselves are not skills.
  Proposing nothing is the usual outcome. Each draft is screened
  (injection, secrets, risk) and dropped when it repeats a memory you
  have, a draft still waiting, or one you declined in the last 90 days.
- **Adopting** writes a `technique` memory with `source='skill'`: it
  reaches the prompt exactly as an adopted research card does, in
  «Приёмы (одобрены тобой)», at most `RESEARCH_TECHNIQUES_IN_PROMPT` at
  a time. Nothing reaches a prompt before you adopt it.
- **✏️ Править** asks for your own line; it is screened again, then
  adopted as you wrote it. **Нет** declines, and the same lesson is
  never proposed again.
- **Refinements.** When the week sharpens a skill you have, the card
  reads «Уточнить приём? было: «…» стало: «…»»; adopting supersedes the
  old line, so `/forget` still removes the whole history.
- **The cap.** At most `SKILLS_MAX_ACTIVE` (12) are active. Adopting one
  more retires the least recently used skill that is not pinned (the
  card says which), and `/skills` can bring it back. Pinned skills are
  never retired.
- **Cards** go out one per draft, outside quiet hours, a pause and
  `/quiet`, and expire after `SKILL_DRAFT_TTL_DAYS` (7) unanswered.
- **SKILL.md.** `/export` also carries every active skill in the Agent
  Skills format (`skill_files`: `Anchor/Skills/<name>/SKILL.md`, with a
  `name` and `description` frontmatter), ready for Claude Code or any
  agent that reads it. One-way: an edit there does not come back.

```
python -m eval.skills --runs 3   # labelled synthetic weeks, ~$0.01
python -m eval.skills --dry-run  # check the cases, call nothing
```

**Manual only**: `eval/skill_cases.toml` holds invented weeks labelled
none / new / patch, and the report counts **false drafts** (a skill
where there should be none, or a new skill beside a refinement) and
**misses**. `eval/cases/53` checks that an adopted skill is not forced
on a moment it is not for.

## Tests

```bash
sudo scripts/setup-postgres.sh   # once, if you have no PostgreSQL 18
export ANCHOR_ADMIN_DATABASE_URL="postgresql://anchor:anchor@127.0.0.1:5433/postgres"
uv run pytest -n auto              # in parallel, one worker per core
uv run --directory vaultd pytest   # the vault service: no database, no network
```

The second command is the vault service's own suite (8a). It is a
separate project with its own lockfile, and it runs against a temp
directory and a fake `ob` script. Nothing in either suite talks to
Obsidian.

Tests use an already-running PostgreSQL cluster (`pg_isready`),
creating and dropping a throwaway `anchor_test_<rand>` database per
session. Set `TEST_DATABASE_URL` to point tests at a specific database
instead, or `ANCHOR_ADMIN_DATABASE_URL` to choose which cluster the
throwaway database is created on. If no cluster is reachable,
DB-dependent tests are skipped.

**Speed.** `-n auto` (pytest-xdist) runs the suite on every core: about
3½ minutes on four, against 16 sequentially before the cleanup below.
Each worker gets its own throwaway database. What workers share is the
cluster's two roles, `anchor_debug` and `anchor_lens`, so every alembic
run takes a file lock, and the tests that flip `anchor_lens` LOGIN
(`/lens code`) run on one worker under the same lock (`xdist_group`,
with `--dist loadgroup` set in pyproject.toml). Between tests the
database is emptied by DELETE of only the tables the test wrote to, on
one session-long connection, with foreign keys unchecked for the
moment: ~7 ms, where TRUNCATE of all 65 tables cost ~90 ms a test
(tests/conftest.py, `_Cleaner`). That needs a superuser, which the
local and CI clusters are; on a `TEST_DATABASE_URL` without one it
falls back to TRUNCATE of the touched tables. Plain `uv run pytest`
still works and runs everything in one process.

**Version and locale.** Production runs PostgreSQL 18 (Railway's
`postgres-ssl:18`), so the fixture prefers an 18 cluster and warns on
anything older; `scripts/setup-postgres.sh` provisions one. The test
database is created with an explicit `LOCALE 'C.UTF-8'` rather than
inheriting `template1`'s, because under a plain `C` locale `pg_trgm`
silently stops seeing Cyrillic — `show_trgm('привет мир')` returns zero
trigrams and every `similarity()` is `0`, with no error anywhere. That
would make memory retrieval quietly return nothing, so the suite must
never be able to pass under a locale production does not use.

As of 2b the 2b migration asserts the same thing and **aborts** if it
fails, naming the cause and the fallback: a database in that state can
never carry the schema that depends on trigram search. A database's
locale is fixed at `CREATE DATABASE`, so the remedy is a new database,
not a redeploy.

## Smoke test (real API calls)

```bash
uv run python scripts/smoke.py
```

The one place allowed to touch the network. Prints, on live data: which
provider served the call, whether `LLM_DATA_COLLECTION` routed, token
counts, OpenRouter's reported cost vs. ours, a real scene summary
through the background model, and a strict `json_schema` probe. Read
the `STRUCTURED OUTPUTS:` verdict line before starting milestone 2c —
the extractor and welfare classifier depend on it.

## Deploy (Railway)

1. BotFather: create the bot, disable joining groups (`/setjoingroups` ->
   Disable).
2. Railway: new project from this repo, add the Postgres plugin, set the
   env vars from `.env.example` (`MODE=webhook`).
3. Start command: set by `railway.json` (Railpack build): `uv run python scripts/migrate.py && uv run python -m app.main`. `scripts/migrate.py` runs `alembic upgrade head` and exits via `os._exit`. `deploy/Dockerfile` is parked, see its header.
   Healthcheck path: `/healthz`.
4. Generate a public domain, set `PUBLIC_URL` to it, redeploy. The app
   sets its own webhook on boot (`set_webhook` in `app/main.py`).
5. Keep exactly one replica — the worker assumes single-consumer
   ordering.
6. The vault service (8a) is a second service in the same project,
   built from `vaultd/` with its own Dockerfile, a volume, and **no**
   public domain. Its one-time setup is
   [docs/vault-setup.md](docs/vault-setup.md).
7. The Claude subscription route (Milestone S) runs the CLI the
   `claude-agent-sdk` wheel bundles (about 280 MB): it needs no Node and
   no libstdc++, only glibc, `bash` and `env` for its wrapper, and a
   writable temp directory. Railpack's runtime image is not under this
   repo's control, so boot checks the CLI with `--version`: a
   `claude_sub_probe` warning in the logs means it did not start, and
   the route stays off (`deploy/Dockerfile` runs the same check at
   build time).

**6e (hardening).** The service builds with Railpack (`railway.json`).
A Dockerfile build was tried so that `pg_dump` 18 (matching production
Postgres 18) would be in the image, but that deploy never got past the
migration step; `deploy/Dockerfile` is parked with notes. Until
`pg_dump` 18 is available in the runtime image, the nightly backup
records `pg_dump_failed` (or `not_configured` without an age key) and
`/state` shows the warning; nothing else depends on it. To enable nightly backups: generate an age keypair offline
(`age-keygen -o key.txt`), set `BACKUP_AGE_RECIPIENT` to its public
key, keep `key.txt` off this server, and set the `BACKUP_S3_*`
variables from the Railway bucket's credentials (`docs/secrets.md`,
`docs/restore.md`).

## Privacy

No message text, prompt, completion, or raw update payload is ever
logged — only IDs, counts, and latency (see `app/log.py`). Secrets live
only in environment variables; `.env` is gitignored and must never be
committed.

As of 4a the same rule covers the web: logs may carry a domain, an HTTP
status, an error code, a count and a cost, and never a URL path or
query, page text, card text, a quote or a topic. A path can carry
personal information as easily as a message can.

As of 8a the vault follows the same rule, in both services: never a
vault path, a file name, a property value, a heading or note text.
`ob`'s own output is discarded unread.

**P2 (the planner link).** With `PLANNER_ENABLED=true`, Anchor reads
your agenda from the planner and can show it in chat. By your own
decision recorded in the design review, the partner's *shared* (non-
private) event titles are included in that agenda (`partner="shared"`)
-- and because that agenda can be quoted back to you by the persona,
**the partner's shared event titles do go to OpenRouter** as part of
the prompt, same as anything else in the now-block. `LLM_DATA_COLLECTION
=deny` still applies to that call. Sleep and heart-rate data is never
included by `get_agenda` itself -- only `PLANNER_HEALTH` (below) adds
it, and only your own. The partner's private events, and their
id/description/location, are never
emitted by the planner's `get_agenda` tool in the first place. `/delete`
purges the planner link, the cached agenda and any pending planner
action; `/export` includes the cached agenda but never the OAuth
tokens themselves (see `app/core/export.py`'s `NOT_EXPORTED`-equivalent
comment on `PlannerCredential`).

**Anchor (sleep/recovery).** With `PLANNER_HEALTH=true`, each
`PLANNER_SYNC` also calls the planner's `get_health` tool for your own
data only, and the now-block gets up to one extra line built from it
(e.g. "Сон: 6ч10м (глубокий 14%), HRV ниже твоей нормы, пульс покоя
58"). **Your sleep and heart-rate metrics do go to OpenRouter** as part
of that line, same as the rest of the now-block, whenever the flag is
on. Off by default. The persona is instructed to use it for tone only
-- never a diagnosis or medical advice (`persona/persona.md`).

**Planner flows.** With `PLANNER_FLOWS=true` (and the planner linked),
each `PLANNER_SYNC` also calls the planner's read-only `get_flows` tool
for your own tasks only (`mine`), and the now-block gets at most one
extra line, «Требует внимания: …», naming up to three of your top
attention tasks with a deadline phrase. **The titles of those tasks are
cached in the planner snapshot and do go to OpenRouter** as part of that
line, same as agenda task titles already do; the streams' labels (your
tag names) are cached with them but are never put in a prompt. `/export` includes the cached flows (they live in the
`planner_snapshot` row's payload) and `/delete` purges them with the
snapshot (`app/core/export.py`, `app/core/purge.py`). Turning the flag
off stops the line at once, without waiting for the next sync. The
`#теги` you type in `/task` go to the planner with the task and are stored in its planner action
row, which `/export` and `/delete` cover like the rest of that table. Off by
default.

**Stream notes.** `/flows notes` sends the cached streams to the vault
service, which writes one note per tag into `<echo_inbox>/Streams`
(`Echo/Inbox/Streams` by default). The note holds the tag, the counts
and the titles of that stream's tasks that need attention: **those
titles and your tag names are written into your vault**, and from there
Obsidian Sync carries them like any other note. It happens only when you
type the command; no job writes these notes. The vault service marks
each note `anchor: never`, so Echo cannot read it back: it is not
indexed, never retrieved, never put in a prompt and never shown to
Claude's or Grok's connector. Echo keeps no record of these writes of
its own; the vault service's undo store holds the previous version of
each note for 14 days, which is what `/flows notes undo` restores and
what `/delete` wipes along with the rest of that store. `/delete` does
not remove the notes themselves: like every note in your vault, they
are yours to delete.

**Board sync.** With `BOARD_SYNC_ENABLED=true`, the boards you name under
`task_boards` in `Anchor/settings.md` are read by the vault service and
sent to Echo: each active card's lane, first line, checked box, date and
block id, its subtasks' first lines (text, box, date, block id) and the
block ids its `after:` line links to (and the card titles written on
it), and nothing else of the file. **Those card titles go on to the
planner** as task titles, and **your planner task titles (with the
board's tag) are written into those board files**, from where Obsidian
Sync carries them like any other edit. This is the one write into your
vault that happens without a tap: a background job after each planner
sync, at most every 15 minutes, which you chose over a command. Echo's
database keeps a pair table, one row per card it follows, **holding that
card's title as last synced** (and the ids of the tasks it waits for), a
subtask pair table **holding each subtask's text as last synced**, plus
each pass's counts; all three are in `/export` and purged by `/delete`. None of it goes into a
prompt or a log line (logs carry an event name and counts), and there is
no debug view of any of them. The vault service keeps the board as it
was before each write for 14 days, which `/boards undo` restores and
`/delete` wipes with the rest of that store; the planner side is never
undone. Obsidian Sync can still produce a conflicted copy of a board if
you edit it on a device at the same moment a write lands: the vault
service refuses to write over a board that changed since it was read,
but it cannot see an edit still on its way from your phone. Off by
default.

**P4 (planner writes proposed from chat).** With `PLANNER_INTENT=true`,
a regex prefilter on your own message (never the partner's, and never
run at all outside persona mode or during a hard pause) can trigger one
extra safety-model call, run alongside the welfare check rather than
before or after it, so it costs an ordinary turn no extra latency. That
call never writes anything by itself: the result is the same
`pa:y:<id>` / `pa:n:<id>` confirm card `/task` and `/event` already
produce, and nothing reaches the planner until you tap it. If welfare
finds real distress on the same turn, the proposal is dropped along
with everything else that turn would have said.
### Claude Code

Claude Code debugs this project without seeing the conversation. The
project's `.claude/settings.json` and `.claude/hooks/guard_private_data.py`
block the Railway tools that reveal the database URL or the bot token,
the `.env` file, and the Telegram Bot API. Logs, deployment status and
metrics stay available. For SQL, Claude gets `ANCHOR_DEBUG_DATABASE_URL`,
a role that can read only the content-free `debug.*` views. One
content door is the lens (L1): `ANCHOR_LENS_DATABASE_URL` logs in as
`anchor_lens`, which can call `lens.notes()`, `lens.graph()`,
`lens.rounds(n)` and `lens.gaps(n)` and nothing else, only while `/lens code on`, and every call is counted. The other is the code window (CW1): while you have one open (`/vault code on`), Claude Code may list and read vault notes through `/code/v1` on the bot, never `never` notes or `Anchor/`; the bot relays and forgets, stores counts only, and announces the first read in Telegram. See
[docs/claude-access.md](docs/claude-access.md).

### The Claude subscription (opt-in)

With `CLAUDE_SUB_ENABLED=true`, the roles you point at a `claude-sub/`
model send their prompts to Anthropic through your own Claude account:
research pages and queries, `/web` questions, the weekly review and the
reflections. That account's consumer terms apply, not the API's, so
check its training setting before you switch a role. The CLI keeps
nothing on disk, logs carry codes only, and the limit readings in the
database are numbers and times. See docs/privacy.md and
docs/decisions.md S1.

### Grok (opt-in)

With `GROK_ACCESS_ENABLED=true`, `/grok` lets you open chosen data
(memory, journal, dialogs over a set period, state) to grok.com's custom
MCP connector, read-only and for 1 h – 7 d. Every read is reported in
Telegram and `/revoke` closes access at once. What Grok has already read
stays with xAI. See [docs/grok-access.md](docs/grok-access.md).

### Claude (opt-in)

With `CLAUDE_ACCESS_ENABLED=true`, claude.ai can read Anchor through a
custom connector (`https://<PUBLIC_URL>/mcp/claude`). Connecting is
OAuth, but the approval is yours alone: the claude.ai page shows a
six-character code, and you type `/claude connect <code>` into
Telegram. Nothing on the web side ever messages you, so a stranger's
request can never be approved by a careless tap. One connection at a
time, 30 days at most.

A connection alone reads nothing. `/claude` opens a window of 1 h or
24 h for the scopes you pick (the same four as Grok's), every read is
reported in Telegram, and `/revoke` closes windows and Grok grants
together. What Claude has already read stays with Anthropic. Claude
Code sessions can see your claude.ai connectors too; this repo's guard
hook refuses Anchor's tools, and the rest is short windows and the
read notices. See [docs/claude-connector.md](docs/claude-connector.md).

**The library (C3).** `/claude library on` lets Claude call
`search_library` on your *knowledge* notes with no window, for as long
as the connection lives. It returns at most six chunks, each sharing at
least two words with the query. Personal notes are never reachable,
and Grok never gets the tool. Searches are not announced one by one:
one digest a day, «Claude за сутки: библиотека — N запросов», and only
on a day with searches. `/revoke`, `/claude disconnect` and a new
connection all turn the switch off.

**Writing (W2).** `/claude library write on` lets Claude update, create
and rename knowledge notes, linking them with `[[wikilinks]]`. It
cannot delete. There is no approval press; in its place:
- vaultd writes only notes whose class is knowledge at write time;
- a note that changed on your phone refuses the write;
- instruction-like text and secrets are refused, and caps limit how
  much can change and how fast;
- every file carries `anchor_edited_by: claude`;
- undo, from Claude (`undo_changeset`), from `/claude undo`, or from
  the digest's [Откатить всё за сутки], restores your earlier text for
  14 days.

To change only a note's properties (`domain`, `tags`, `author`, …),
Claude uses `set_properties`: vaultd rewrites the frontmatter block and
leaves the text untouched, and only the block's size counts against the
byte cap. The vault's own rules are enforced on every write: a note
under `Library/` needs one `domain` (hubs, catalogs and Vault Policy
exempt, a note moved there included) and `Videos/` is read-only,
renames into or out of it included. A write that breaks one of them is
refused with a text naming the rule; every other refusal still says
only «Запись отклонена.» (anchor-vault-org-plan.md §5 and §6).

Raw material stays out of search: a folder listed under `search_exclude`
in `Anchor/settings.md` (inside `knowledge_folders`; for the raw video
transcripts, `search_exclude: [Videos]`) is still indexed, exported and
deleted like any knowledge note and `get_note` reads it by path, but
`search_library` never returns its chunks (anchor-vault-org-plan.md §8;
docs/vault-setup.md, section 7).

**Links.** After `create_note`, `update_note` and `set_properties` Claude
is told which links it added match no knowledge or lens note, so a
misspelt name or an alias used as a link shows up at once; a personal
note reads the same as a missing one. `rename_note` updates
`[[wikilinks]]` and Markdown links (`[text](Note.md)`), and says how many
Canvas and Base files still name the old note: Echo never writes those
files, so fix them in Obsidian.

Claude sees the tree of knowledge folders and note titles
(`list_tree`) and decides where a note belongs. It creates missing
subfolders itself, but only inside a folder listed in
`knowledge_folders` in `Anchor/settings.md`: at most 4 levels deep, 3
new folders per batch and 10 a day. Top-level folders stay yours to
create. Moving notes to reorganise (`rename_note`, with backlinks
following) has its own budget: 20 files per batch and 60 a day.
Content writes are capped at 20 files per batch and 40 new notes a
day. These budgets are defaults: `/claude limits` in Telegram, or the
«Лимиты записи Claude» card on the web app's state screen, shows and
changes them (docs/decisions.md, "Claude write caps become settings"),
and «Обнулить счётчики» there (or `/claude limits counters`) starts the
hourly and daily counts over.

Writes are listed once a day in the digest, never one by one. See
`anchor-claude-write-plan.md`.
