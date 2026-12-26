# Claude access: opening your data to claude.ai, on purpose

Anchor can give Claude (claude.ai on the web, desktop or phone) read-only access to your data. It happens only when you ask for it, only to what you pick, and only for a limited time. It uses claude.ai's custom connector (Settings → Connectors → Add custom connector), which speaks MCP and signs in with OAuth. The specification is `anchor-claude-connector-plan.md`; the shapes it relies on were measured in a dry run (`docs/claude-connector-dry-run.md`).

There are two things, and you control both:

| | What it is | How long | Who approves it |
|---|---|---|---|
| **Connection** | claude.ai's one OAuth login to Anchor | 30 days at most, however often it refreshes | you, by typing `/claude connect <code>` in Telegram |
| **Window** | what the connection may read right now | 1 h or 24 h | you, with `/claude` |

**A connection with no open window reads nothing.** Claude can list the tools, but every call answers «Доступ закрыт. Открой его в Telegram: /claude».

## Turning it on

1. Set `CLAUDE_ACCESS_ENABLED=true` in the Railway service variables and redeploy.
   - It needs webhook mode and an `https://` `PUBLIC_URL`. The bot refuses to start otherwise.
   - Optional: `CLAUDE_WINDOW_MAX_HOURS` (default and maximum 24) and `CLAUDE_MAX_CALLS_PER_MINUTE` (default 30).
2. With the flag off, `/mcp/claude`, `/oauth/*` and the `/.well-known/...` routes do not exist, and `/claude` refuses.
3. **Turning the flag off revokes every connection at the next start.** Turning it back on never revives an old token.

## Connecting (about once a month)

1. In claude.ai, go to Settings → Connectors → **Add custom connector**.
   - Name: `Anchor`. The name decides how the tools appear in Claude Code (`mcp__<name>__…`), and `.claude/settings.json` denies `Anchor` (and `anc`, the name used first) by name. The guard hook still catches any other name by the tools' own names, but a known name gets both layers.
   - URL: exactly `https://<PUBLIC_URL>/mcp/claude`, with no port and no trailing slash.
   - Leave the OAuth Client ID and Secret fields empty.
2. Press **Connect**. A page from your Anchor opens and shows:
   > Открой Telegram и отправь боту: **/claude connect K7QX4M**
3. Type that command into Telegram (the code is on the page, never in Telegram). The bot answers «Подтверждено…». A few seconds later the page sends you back to claude.ai, and the connector shows as connected.
4. **If you did not start this yourself, close the page and type nothing.** Nobody but you can approve a request.
   - A wrong code answers «Код не найден или устарел.»
   - Five wrong codes in an hour lock `/claude connect` for an hour.
5. Connecting again replaces the old connection. Its tokens and windows close.

## Reading: `/claude`

1. **Send `/claude`.** It shows the connection, e.g. «Подключение #3 от 25.09, до 25.10», and a picker with everything off:
   - **Память**: active memories.
   - **Журнал**: journal entries and check-ins.
   - **Диалоги**: your messages and the bot's, plus scene summaries, going back 7 / 30 / 90 days. Never out-of-character (`/out`) messages, welfare exchanges or bot plumbing.
   - **Состояние**: focus, main action, streak, intensity, and the last 7 days of spend.

   Pick a lifetime (1 h / 24 h) and press **Открыть**. A new window closes the previous one.
2. **Ask Claude.** On the first read, and then at most every 10 minutes, the bot tells you what was read, e.g. «Claude (подключение #3) прочитал: журнал (14)».
3. **Close access:**
   - `/revoke` closes every window, and every Grok grant too;
   - `/claude disconnect` ends the connection itself;
   - `/delete` wipes everything, connections included.

## The library: `/claude library on`

Your **knowledge** notes (8e) can be searched by Claude without a
window:

1. Turn on notes (`/vault notes on`) and `VAULT_KNOWLEDGE_ENABLED`, so
   knowledge notes are indexed.
2. Send `/claude library on`. `/claude` then shows «Библиотека:
   включена … До dd.mm.»: the library is open for 14 days
   (`CLAUDE_LIBRARY_WINDOW_DAYS`). The day before, one message offers
   «Продлить»; at the end reading and writing both turn off, and Claude
   gets the closed answer below from that minute on.
3. Ask Claude about a topic from your notes. Its `search_library` tool
   returns at most **6** chunks, each sharing **at least 2** words with
   the query. There is no relevance threshold: full-text rank does not
   separate relevance (docs/decisions.md), so Claude judges what it
   gets. A switch that is off answers «Библиотека закрыта. Включи в
   Telegram: /claude library on».
4. Searches are counted, not announced one by one. One message a day,
   only on a day with searches: «Claude за сутки: библиотека — N
   запросов».

**Personal notes are never searchable**, whatever you switch on (8e
§10). Grok never gets the library. `/revoke`, `/claude disconnect` and a
new connection all turn the switch off. `/delete` wipes it with the
connection.

## Writing: `/claude library write on`

With the library on, `/claude library write on` lets Claude change your
**knowledge** notes. It is off by default. Turning the library off
turns writing off too, and so do `/revoke`, `/claude disconnect` and a
new connection.

- **What Claude can do:**
  - `list_tree` lists knowledge folders and note titles (no text), so
    Claude can see the vault's structure before writing; each note
    carries its class, `knowledge` or `lens` (L1);
  - `update_note` rewrites a note;
  - `set_properties` sets or removes a few properties (`domain`,
    `domain2`, `tags`, `aliases`, `summary`, `author`, `extends`,
    `opposes`, `answers`) without touching the text; never `anchor` or
    the `anchor_edited_*` stamp. Only the frontmatter block changes, and
    only its size counts against the byte cap (vault-org plan §5);
  - `create_note` adds a note in a knowledge folder -- `folder` may be
    a nested path, and a subfolder that does not yet exist is created
    automatically, inside a knowledge folder only, at most 4 levels
    deep;
  - `rename_note` moves a note and rewrites its `[[links]]` and
    Markdown links (`[text](Note.md)`) in other knowledge notes; moves
    have their own budget, separate from creating or editing notes. It
    also says how many Canvas and Base files still name the old note:
    those are never written, so fix them in Obsidian;
  - `get_note` reads one note;
  - `list_changes` shows recent batches.

  After a create, an edit or a property change, Claude is told which
  links it added match no knowledge or lens note. A link to a personal
  note is listed the same way as a link to nothing.

  It cannot delete. While writing is on, `search_library` results also
  carry each note's path and hash, so Claude can name what it edits.
- **What stops it:**
  - vaultd accepts only notes that are knowledge at write time, never
    `Anchor/`, and never a change of a note's class;
  - **lens notes may be edited, never moved** (`anchor-lens-plan.md`
    §3): `update_note` edits a lens note in place and a rename rewrites
    links inside one, but `rename_note` refuses a lens note, and a
    create or a move whose destination would make the note lens. No
    write adds or drops the lens mark, so which notes are lens stays
    yours. `search_library` still finds lens notes, as knowledge;
  - a new folder is only ever built from an existing folder already
    covered by your `knowledge_folders` settings, and never at the top
    level;
  - a note you changed since Claude read it is refused, never merged;
  - text that reads like an instruction to a model, or holds a secret,
    is refused;
  - caps limit files, folders, moves, batches, bytes and new notes per
    hour and per day. You set them:
    - `/claude limits` lists them with their defaults and bounds, under
      a ➖/➕ keyboard that moves each cap one step (the menu's vault
      section opens it too: «Claude: лимиты записи»);
    - `/claude limits KEY N` sets an exact value (`bytes_per_day` in
      KB, or `2m`);
    - `/claude limits KEY reset` or `/claude limits reset` restores
      the defaults;
    - `/claude limits counters` (or «🔄 Обнулить счётчики») starts
      the hourly and daily counts over, keeping the caps;
    - the web app's state screen has the same controls («Лимиты записи
      Claude»).

    vaultd keeps its own copy. The bot updates it on every change and
    checks it on every vault sync pass, so the two cannot stay apart.

  - the vault's own rules (vault-org plan §6.2): a note under
    `Library/` needs one `domain` of philosophy, mind, technics,
    politics, art, religion, never a list in `domain` or `domain2`
    (notes tagged `moc` or `catalog`, and Vault Policy, are exempt), and
    nothing is written under `Videos/`. `rename_note` keeps both:
    nothing moves into or out of `Videos/`, and a note moved under
    `Library/` must already have its domain.

  Every refusal says only «Запись отклонена.», except a broken vault
  rule, which names the rule and nothing else: «Запись отклонена: нужен
  domain, …», «…: domain и domain2 пишутся строкой, не списком.» or
  «…: Videos только для чтения.».
- **What you see:** each file Claude touched carries
  `anchor_edited_by: claude` and `anchor_edited_at`. One daily message
  lists the changed notes, «Claude за сутки изменил N заметок: …», with
  a note if any new folders were created, and [Откатить всё за сутки].
- **Undo:** Claude's `undo_changeset`, `/claude undo` (the latest
  batch) or `/claude undo all` (the last 24 h) put your earlier text
  back for 14 days. A file you edited since is left alone and counted.

## What leaves, and what doesn't

- **Anything Claude reads goes to Anthropic** and stays in that claude.ai conversation, under your claude.ai privacy settings (including whether chats may be used to improve models). **Closing a window stops further reads. It cannot recall what was already read.**
- **Text Claude reads can carry instructions.** If other connectors that can *write* (Drive, a planner, email) are enabled in the same chat, read Anchor in a chat without them.
- **Claude can only read, unless you turn writing on.** Without `/claude library write on` none of the tools write, and none reach the queue, raw Telegram updates, pending memories, research data or personal vault notes. Knowledge notes are reachable only through `search_library`, and only while `/claude library on`.
- **Stored, and never exported:** only hashes of codes and tokens, plus ids and timestamps.
  - Pending requests live only in memory, for up to 10 minutes.
  - Logs carry ids, routes and outcomes. Never a token, code, `state`, confirmation code, cookie or client id.
  - aiohttp's access log is off.

## Claude Code can reach it too

**Claude Code can see your claude.ai connectors.** They show up in its cloud sessions and routines, as `mcp__<connector name>__…` (or `mcp__claude_ai_<connector name>__…` in the command-line tool). This was confirmed on the first connection: a connector named `anc` appeared in a Claude Code session as `mcp__anc__get_memory` and its three siblings. While a window is open, any Claude on your account could read through it, including a Claude Code session. Anchor's server cannot tell a claude.ai chat from a Claude Code session. claude.ai offers no switch to keep one connector out of Claude Code (checked in the dry run).

What keeps this small:
- **Windows are short and single.** 1 h or 24 h, one at a time. Most of the time the connector yields nothing.
- **Every read shows up in Telegram.** A read notice when you were not chatting with Claude is your cue to `/revoke`.
- **This repository refuses the tools.** `.claude/settings.json` and the guard hook block any Anchor connector tool, under any name. That protects Claude Code sessions *in this repository* only.

## For developers

- **Authorization server:** `app/web/oauth.py` (HTTP) and `app/web/oauth_store.py`, the only writer of `oauth_*`.
  - The pinned constants live there: `CLIENT_ID` (claude.ai's CIMD URL), `REDIRECT_URI`, the lifetimes and the caps.
  - CIMD only: no registration endpoint, and client metadata is never fetched.
- **Endpoint:** `app/web/mcp_claude.py`. It checks the bearer token and the window, then hands off to `app/web/mcp_core.py`, the server shared with Grok.
- **Windows:** `access_grant` rows with `client='claude'` and a `connection_id` (`app/core/grants.py`).
- **Telegram:** `app/tg/claude.py`, with callback data `cl:<action>:<mask>:<period>:<ttl>:<epoch>`. `/revoke` is `app/tg/access.py`.
- **Tables:** `oauth_connection`, `oauth_request`, `oauth_token`, created by migration `e6c1a9d3b527`.
  - Retention: `oauth_store.sweep`, run by the daily retention job.
  - Debug views: `debug.oauth_connection` and `debug.oauth_request` (ids, statuses and times only).
- **Tests:** `tests/test_claude_oauth.py`, `tests/test_claude_access.py`, `tests/test_claude_privacy.py`, `tests/test_claude_guard.py`.
