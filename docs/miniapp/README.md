# Echo Mini App

A Telegram Mini App for Echo: three screens over the chat, not a second chat.
Step 1 (this folder): mockups. Nothing is built yet.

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
- Mono (JetBrains Mono, which covers Cyrillic) for times, dates, counts,
  ids and model ids; Manrope for everything else. 15 px body, 13 px
  secondary.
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
| Настройки | `POST /api/state/intensity\|timezone`, `GET /api/settings` | memory-confirm switch; access windows and «Продлить» (`app/core/access_windows.py`); model list (read-only) |
| Поиск | — | recall (`app/core/recall.py`), see question 2 |

## Open questions for step 2

1. **Sign-in.** Validate `initData` (HMAC-SHA256, key = HMAC of the bot
   token with "WebAppData"), require `user.id == ALLOWED_CHAT_ID` and a fresh
   `auth_date`, then issue the existing web session. Does the Mini App
   replace passphrase + code only inside Telegram, with the browser login
   kept as it is?
2. **Telegram-only actions.** `app/web/ingress.py` refuses `/find`, `/skills`
   and the `sk:` cards from the web, because a stolen browser session must
   not get them. Inside the Mini App the user is signed in by Telegram itself.
   Should these be allowed when the session came from `initData` and refused
   when it came from the passphrase? Export and delete stay in the chat
   either way.
3. **Embedding.** `frame-ancestors 'none'` and `X-Frame-Options: DENY`
   (`app/web/security.py`) block Telegram Web and Desktop, which load Mini
   Apps in an iframe. The session cookie (`SameSite=Strict`) and the CSRF
   check (`Sec-Fetch-Site`) also need testing in Telegram's webviews.
4. **Entry point.** A menu button (`setChatMenuButton`, `MenuButtonWebApp`)
   next to the input field, in addition to «☰ Меню», or instead of it?
