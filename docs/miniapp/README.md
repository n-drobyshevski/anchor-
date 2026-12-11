# Echo Mini App

A Telegram Mini App for Echo: a few screens over the chat, not a second chat.
Step 1 was the mockups (this folder). Step 2 built it: `GET /app`, behind
`MINIAPP_ENABLED` (off by default; needs `WEB_UI_ENABLED`). See
[What was built](#what-was-built) below.

**Mockups:** private canvas, <https://claude.ai/artifact/EF5ssp5XjCivLr21C6iqJ6>
(the owner can share it). The artboard sources are in `canvas/`; they render
only inside that canvas (they load its runtime, `support.js`).

Seven screens, each in the light and the dark theme (Telegram's
`colorScheme` picks one):

| Artboard | Screen |
|---|---|
| `Main` | Сегодня, the day in progress |
| `Checkin` | Сегодня → the evening check-in, Telegram's MainButton «Сохранить чек-ин» |
| `Facts` | Память → Факты, with the «Я бы запомнил» card on top |
| `Skills` | Память → Приёмы: a draft waiting, adopted, retired |
| `Notes` | Память → Заметки Echo, with an empty state |
| `Settings` | Настройки |
| `Sheet` | A fact's actions as a bottom sheet, «Забыть» confirmed in place |

## Design rules

The palette is **wired** (docs/brand/README.md), token for token from
`app/web/static/app.css`: neutral greys, one phosphor-green accent, flat
surfaces with hairline edges, radii 6 / 10 / 999. On top of that:

- Telegram's chrome is the frame. The header (Закрыть / BackButton, ⋯) and
  the MainButton are Telegram's own; the page background matches
  `bg_color`, so there is no seam.
- The accent marks only the primary action, the active tab and "on" states.
  Red is only for destructive actions, always with a word. A selected
  answer is a darker border, not a colour.
- Mono for times, dates, counts, ids and model ids; Manrope for
  everything else. 15 px body, 13 px secondary. The build uses the web
  UI's vendored Geist Mono, which has no Cyrillic, so mono is kept to
  digits and Latin (the mockups used JetBrains Mono).
- Compact: rows of 44 px, cards padded 12 px. The "day in progress"
  screen fits without scrolling on a 390×844 phone.
- No gradients, glass, illustrations, emoji icons, hero cards or
  greetings. Icons are 1.5 px line SVGs, and only in the tab bar and on
  icon-only buttons, which carry an `aria-label`.
- The theme follows Telegram, so there is no theme setting.

## What each screen uses

| Screen | Existing API | New |
|---|---|---|
| Сегодня | `GET /api/state`, `POST /api/state/due\|focus\|quiet`, `GET/POST /api/checkin`, `GET /api/obligations` + `/{id}/done`, `GET /api/orders` | — |
| Факты | `GET /api/memories`, `/{id}/pin\|unpin\|edit\|forget` | memory-confirm: list candidates, accept / reject one, all, none (`app/core/memory_confirm.py`) |
| Приёмы | — | skills: drafts, adopt / edit / decline, forget, restore (`app/core/skills.py`) |
| Заметки | `GET/POST /api/notebook`, `/{id}/close` | — |
| Знания | — | garden: gaps and their research (`app/core/garden_panel.py`); research: topics, /study, /read, cards (`app/web/miniapp_knowledge.py`) |
| Лимиты | `GET /api/usage`, `GET /api/usage/openrouter` | — (`/api/usage` gained `search`, `anthropic` and `subscription`) |
| Настройки | `POST /api/state/intensity\|timezone\|pause`, `GET /api/settings`, `POST /api/settings/planner` | memory-confirm switch; access windows, «Продлить» and «Закрыть» (`app/core/access_windows.py`); models |
| Поиск | — | recall (`app/core/recall.py`), see question 2 |

## What was built

Files: `app/web/miniapp.py` (sign-in, the page), `app/web/miniapp_api.py`
(Mini-App-only endpoints), `app/web/static/miniapp.html`, `miniapp.css`
and `app/miniapp/*.js` (Preact + htm, no build step, the web UI's
vendored modules). Tests: `tests/test_miniapp.py`.

The four questions from step 1, as decided:

1. **Sign-in.** `POST /api/miniapp/session {init_data}` checks Telegram's
   signature (aiogram's `check_webapp_signature`), `auth_date` no older than
   `MINIAPP_AUTH_MAX_AGE_S` (default an hour) and `user.id ==
   ALLOWED_CHAT_ID`, then issues a web session with `via = 'miniapp'` that
   lives 12 hours. The page signs in again each time it opens; expired
   Mini App sessions are pruned then. The browser keeps passphrase + code;
   initData is accepted only here. Sign-in is rate-limited (20 / 15 min).
2. **Telegram-only actions.** Allowed for a Mini App session, refused with
   403 `miniapp_only` for a browser session: the «Я бы запомнил» card,
   `/skills`, `/find`, «Продлить» on an open access window, and starting a
   check-in, closing an open access window early. Each answers 404 `off` while its flag
   (`MEMORY_CONFIRM_ENABLED`, `SKILLS_ENABLED`, `RECALL_ENABLED`) is off.
   Export, delete, `/weblogout`, linking accounts and *opening* a closed
   access window stay chat-only.
3. **Embedding.** The session goes back as `Authorization: Bearer`, not a
   cookie (Telegram Web's iframe is a third-party context). A bearer
   request skips the `Sec-Fetch-Site`/`Origin` check, which exists only
   because a browser attaches cookies by itself; it is judged by the header
   alone, never by a cookie it may also carry. Only `/app` may be framed,
   and only by `https://web.telegram.org`; every other page keeps
   `frame-ancestors 'none'` and `X-Frame-Options: DENY`.
4. **Entry point.** With the flag on, startup sets the chat's menu button
   to a `MenuButtonWebApp` «Echo» at `PUBLIC_URL/app`; with it off, back to
   the command list. `/menu` («☰ Меню») stays as it is.

Endpoints under `/api/miniapp/`: `overview`; `candidates`,
`candidates/{id}/accept|reject`, `candidates/all/accept|reject`, `confirm
{on}`; `skills`, `skills/drafts/{id}/adopt {text?}|decline`,
`skills/{memory_id}/forget`, `skills/retired/{id}/restore`; `recall?q=`;
`access/{notes|library}/extend|close`; `checkin/start`; `models`,
`models/{role} {model}`, `models/{role}/reset`. Everything else on the
screens is the web UI's existing `/api/*`.

**Models.** Настройки › Модели lists every role; a tap opens a sheet with
the role's picks from `MODEL_CHOICES` and, while `ANTHROPIC_API_KEY` is
set, Claude Opus 5.5, Sonnet 5.5 and Haiku 5.5 on the Anthropic route
(prices per 1M tokens, input / output), and, while `CLAUDE_SUB_ENABLED`
connects the subscription route, the same three on the subscription for
«Сад», «Темы», «Исследования» and «Глубокие», marked «· подписка» with
no price (docs/decisions.md S1). A pick goes through the same
`validate_choice` and `ModelResolver.set` as the chat menu's (audited as
`web`), so a refusal comes back with the menu's own text; ↩️ «По
умолчанию» resets. A custom id (✏️ «Своя модель») stays in the chat.
`models.png`: the sheet in Chromium (synthetic data).

**Лимиты** (fourth tab) is read-only and reuses the browser UI's
`GET /api/usage` and `GET /api/usage/openrouter` (asked separately, so a
slow OpenRouter never holds the screen). It shows the OpenRouter balance
(or what is left of the key's limit), the key's limit and its spend today
and this month; Echo's spend today against `DAILY_USD_CAP` and
`IDLE_USD_CAP`, and over 14 days; web search: queries today and over 14
days (`study_job.searches_used`, capped per run by
`RESEARCH_MAX_SEARCHES`) and what research cost; the daily quotas; and
Claude's write caps. For the Anthropic route it shows only what its models
cost by Echo's own ledger: Anthropic has no balance endpoint for an
ordinary API key, so the balance stays in the Console. While
`CLAUDE_SUB_ENABLED` is on, a «Подписка Claude» card (`subscription` in
`/api/usage`) shows each window the CLI last reported (percent used,
«сброс в …», «данные на …»: readings change only when a call runs),
until when work waits, today's calls against
`CLAUDE_SUB_MAX_CALLS_PER_DAY`, and what they would have cost on the
API, which is not charged. The browser's Лимиты has the same card.

**Settings coverage.** Настройки now has everything the chat's ⚙️
Настройки has that makes sense on a phone: intensity, the pause («Echo в
роли», the same queued `/out` / `/in` the browser UI sends, so Echo's
reply lands in the chat), the timezone (the phone's own one offered first,
then any IANA name), the morning / evening and night times (deploy
settings, shown), the planner's sync switch, and closing an access window
early (`/vault notes off`, `/claude library off`; reopening stays in the
chat). Quiet presets stay on Сегодня; the Telegram reply keyboard
(`hide_kb`) has no meaning here. Still chat-only, and listed at the bottom
of the screen: `/privacy`, linking Claude / the lens / Grok (`/menu`),
`/weblogout`, `/export`, `/delete`. `limits.png`: both screens in Chromium
(synthetic data, a stubbed OpenRouter answer).

**Знания** (between Память and Лимиты, shown while the garden or research
is on) has two segments. **Сад**: the latest garden's open gaps (and any
older one still open or researched), with the garden message's own taps:
«Сделал», «Не нужно», «Исследовать» (paid: spends /study's daily quota,
the button shows what is left), and on a finished research «В Inbox» /
«Не нужно»; under a link gap, «Применить · N» (L6a, `LENS_APPLY_ENABLED`:
the garden's model writes one line; the gap then shows «пишу строку
связи…», then the line as it will read in both notes with «Записать»,
which asks «Точно? Допишу в «A» и «B».» on the screen before «Да,
записать» writes it, and «Не нужно»); under a missing note, «Набросать ·
N» (`LENS_DRAFT_ENABLED`: the model drafts a short knowledge note from the
lens notes that mention it; the gap shows «набрасываю заметку…», then the
draft with «В Inbox» and «Не нужно»); «Проверить» under an open gap and
under one marked done (the gap's recheck now, in code: nothing is sent
anywhere); «Сад сейчас» is `/lens garden now`. Deciding a line or a draft
here also removes the buttons of its Telegram card. Only a gap whose Telegram
message went out can be decided, and after each tap that message is
re-rendered, so its buttons never contradict the screen. The web layer
reaches the lens only through `app/core/garden_panel.py`
(`tests/test_vault_notes_isolation.py` allowlists it). **Исследования**:
today's quotas, topics (▶ search one, ✖ retire, add one, «Искать
следующую», «Предложить темы»), /study by packet, /read a page, the
pending cards (В приёмы / ✖), and the latest runs. Each paid action is
the chat command's own function and answers with the chat's own reply;
the results still arrive in Telegram. Deciding a batch of suggested
topics (`is:`) stays in the chat: each batch is bound to its message.
Endpoints: `GET /api/miniapp/garden`, `POST /api/miniapp/garden/now`,
`POST /api/miniapp/garden/gaps/{id}/{done|dismiss|research|adopt|reject|apply|write|discard}`,
`GET /api/miniapp/research`, `POST /api/miniapp/research/{topics|run|suggest|study|read}`,
`POST /api/miniapp/research/topics/{id}/retire`,
`POST /api/miniapp/research/cards/{id}/{adopt|reject}`; all Mini App
sessions only. `knowledge.png`: Сад after a tap (light) and Исследования
(dark) in Chromium, synthetic data.

The Telegram bridge is written by hand in `app/miniapp/tg.js` (Telegram's
`telegram-web-app.js` would be a third-party script under `script-src
'self'`): launch parameters from the URL hash, events through
`TelegramWebviewProxy`, `external.notify` or `postMessage` to
`web.telegram.org`. Used: ready, expand, header / background colour, the
back button (sheets, search), haptics, close.

**Where the build differs from the mockups:**

- **Check-in.** «Начать» starts the normal Telegram `/checkin` (first
  question in the chat) and closes the app. The in-app form (the `Checkin`
  artboard) is not built: a web check-in's replies go to the web sink, not
  to Telegram, so the conversation would vanish.
- **Главное.** There is «Изменить», not «Сделано»: Echo has no "done" for
  the day's action, only a new one.
- **No MainButton**, and no SSE: an EventSource cannot carry the bearer
  token, so screens refetch after each write and when the app is shown
  again.

`screens.png`: the build in Chromium, light and dark (synthetic data).

**Not checked yet:** a real Telegram client. Every flow above was run in
Chromium against a local server with synthetic data and a test token
(light and dark, all writes), not inside Telegram's iOS, Android, Desktop
or Web clients.
