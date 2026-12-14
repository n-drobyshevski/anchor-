# Privacy

Milestone 6e (Phase 6 plan section 9.5). English version of the exact
text `/privacy` shows in the bot (`app/tg/router.py`'s `PRIVACY_TEXT`,
Russian). Kept in sync by hand -- a deploy that changes the backup
retention figures or the clip-text retention window should update both.
tests/test_privacy.py checks that the two have the same number of lines
and that both name Obsidian (8e).

- What is stored, and where: messages, memory, notes, check-ins, the
  journal, standing orders and settings live in a Postgres database on
  Railway, with a full-text index of messages and conversation summaries
  for `/find` (Telegram and its Mini App); the queries themselves are not stored.
  With «Спрашивать перед записью» on, facts for memory wait for your
  answer in the database: until you decide, and 30 days after. The skills
  I suggest (`/skills`) are drafted from the week's conversation summaries
  and notes, never the messages themselves; declined ones are kept 90
  days so they are not suggested again.
- Model calls go through OpenRouter with data collection set to deny;
  the model provider itself keeps data according to its own policies.
  The exception is a role you point at a Claude model on the Anthropic
  route (`anthropic-api/...`, offered only while `ANTHROPIC_API_KEY` is
  set): that role's prompts go straight to Anthropic's API, where
  OpenRouter's deny setting does not apply and Anthropic keeps them under
  the retention of the account the key belongs to (30 days by default,
  not used for training). Switching the role back stops further calls.
  Roles you move to the Claude subscription (`claude-sub/...`: only
  «Исследования», «Глубокие», «Сад» and «Темы», and only while
  `CLAUDE_SUB_ENABLED` is set) send their prompts to Anthropic through
  your own Claude account: research pages and search queries, `/web`
  questions, the weekly review, the reflections. They are kept under
  that consumer account's terms, not the API's: whether they may be
  used to train models follows the account's setting on claude.ai, so
  check it before you switch a role over. `/web` sends your question to
  the search (Exa through OpenRouter, or Anthropic's search on the
  subscription) and to the research model; with `WEB_AUTO_ENABLED` that
  model also gets your latest message, that one alone (no conversation,
  memory or notes), to decide whether to search.
- If the planner is connected: the agenda (including a partner's shared
  events) and, with PLANNER_HEALTH, sleep and heart-rate metrics go into
  the model's prompt; the planner's tokens are stored in the database
  and left out of `/export`. If access is open (`/grok`, `/claude`),
  what is read goes to xAI or Anthropic; closing access stops further
  reads, not what was already read.
- Telegram chats are not end-to-end encrypted -- messages pass through
  Telegram's own servers and this bot's server.
- Database backups are encrypted (age) and kept as 14 daily plus 8
  weekly copies; older ones are deleted.
- Text of pages found through search is kept for 30 days, then erased
  -- the cards and links themselves stay.
- Obsidian notes are read only when you have marked them: personal ones
  only for the conversation with you, never for search or research;
  knowledge ones as reference material. Reading notes at all (`/vault notes on`)
  lasts 14 days unless you extend it, and when it lapses everything read from
  them is deleted, as with `/vault notes off`. With `/claude library on`, also for
  14 days at a time, Claude can search them (what it finds goes to Anthropic), and with
  `/claude library write on` change them (undo: `/claude undo`). Lens
  notes can be read by Claude Code while `/lens code on`
  (what it reads goes to Anthropic), together with
  which of them the weekly review or the notebook reflection picked, but not why: the
  review's explanation is written from your week and only you see it, and the reflection
  keeps none. While the lens is on, the weekly
  review sends the model the lens catalog (titles, summaries or the
  start of the text, links) and the notes it picks, whole, as reference
  material. While the lens is on in the notebook reflection, the model
  gets the lens catalog, Echo's draft changes to its working notes and
  the notes it picks, whole; only open threads are rephrased through
  the lens, never observations about you, and such threads stay in the
  notes the persona reads until they are closed or expire, even if the
  lens is turned off. The per-conversation reflection and the rating of
  replies send the model no lens text; which lens notes the rated
  replies rested on shows only in `/export`. While the lens garden is on, once a week the model gets the
  lens notes' titles, summaries or the start of the text, the links
  between them, and how many links each has to knowledge notes (never
  their titles); with `/lens code on` Claude Code can read its proposals
  too. If you tap «исследовать» under a garden gap, the model gets that
  gap and the titles and summaries of its notes, the search query goes
  to Exa (through OpenRouter; on the subscription, to Anthropic's
  search), and pages come only from the sites in
  `PACKET_LENS`; what you accept («в Inbox») becomes a knowledge note in
  `Echo/Inbox`, which you can undo for 14 days (`/lens undo`). If you
  tap «применить» under a garden link, the garden's model (OpenRouter,
  or Anthropic when «Сад» runs on the subscription) gets the text of
  those two lens notes, each whole up to 12,000 characters, and writes
  one line on why they connect; nothing else is sent (no memory,
  journal, message, personal or knowledge note, no web page). The line
  is kept in the bot's database until it is written, declined or
  expires after 7 days, and is in `/export`. Only after «Да, записать»
  does Echo write it into both notes, at the end of each note's text or
  under «## Мостики», which you can undo for 14 days (`/lens undo`). If you tap «набросать» under a
  missing note, the same model gets the text of the lens notes that
  mention it (at most `LENS_ROUND_MAX_CHARS` in all, 24,000 characters
  by default) and drafts a short knowledge note on it; nothing else is
  sent, and the draft cites no page. It is kept in the same way and is
  in `/export`; only «в Inbox» writes it to `Echo/Inbox`, undoable the
  same way. «Проверить» sends nothing anywhere: it rechecks the gap in
  the bot, against the lens as the last vault pass read it. While you
  have a code window open (`/vault code on`, for 1, 6 or 24 hours,
  optionally for named folders), Claude Code can read any of your notes
  in it except `never` notes and everything under `Anchor/`: their
  paths and text pass through the bot's memory on the way to Claude Code
  and are neither stored nor logged, and nothing reaches a model
  provider through the bot; what Claude Code reads goes to Anthropic,
  and the bot only counts the reads (the first of a window is announced
  in Telegram, and the daily digest gives the totals). In `sync`
  mode, editing or
  deleting a fact file in Anchor's folder changes Anchor's memory.
  Suggested research topics (`/interests suggest`, and once a week on
  their own): the model gets the topics you saved (and the ones you
  retired), the texts of suggestions you dismissed, and, only while the
  lens is on, the lens notes' titles and summaries or the first 300
  characters of the text (a short note without a summary goes whole),
  capped overall by `INTEREST_SUGGEST_MAX_CHARS`. It gets no
  messages, memory, journal, notebook, summaries, check-ins, personal or
  knowledge notes or study cards. That call goes to OpenRouter only (or,
  with «Темы» on the subscription, to Anthropic) and searches nothing: nothing is sent to a search provider until you tap
  «добавить» or «добавить и искать» under a suggestion, which saves it as
  a topic you can remove (`/interests`); a topic is searched only when
  you run it or idle research reaches it. The suggestions, and what you
  did with each, are in `/export` and go with `/delete`; Claude Code
  can see only that they exist (ids, status, times), never their text.
- Server logs hold only codes, counts and cost -- never text.
- `/export` downloads all of your own data as one file.
- `/delete` deletes all data and all backups, irreversibly.

## What this does not cover

This is the user-facing summary, not a legal document. For the actual
mechanics:

- what tables `/export` and `/delete` cover, and why a few (queue
  plumbing, an operational liveness marker) are deliberately excluded:
  `app/core/export.py`, `app/core/purge.py`, `tests/test_export.py`'s
  `NOT_EXPORTED`.
- what is logged, and the rule that no message text, prompt, completion
  or raw update payload is ever logged: `app/log.py`.
- how backups are encrypted and pruned: `app/ops/backup.py`, this
  directory's `restore.md`.
- retention sweeps (update payloads, terminal job rows, and messages
  once their scene has a summary): `app/core/retention.py`.
