# Claude Code access: debug without reading the dialogs

Anchor's conversations, memory, journal and scene summaries live only
in the production Postgres. Claude Code may debug the bot but must not
read them. There are two layers:

1. **The database refuses.** Migration `9e4b2c7a1f05` creates the
   `debug` schema: views over operational columns only (ids, times,
   statuses, attempts, error codes, tokens, cost, text *lengths*). The
   `anchor_debug` role can read those views and no `public` table:
   `select content from public.message` is `permission denied`. This is
   the boundary that holds no matter what runs on the client side.
2. **Claude Code is fenced in.** `.claude/settings.json` denies the
   Railway MCP tools that reveal variables or run arbitrary operations
   (`list-variables`, `set-variables`, `railway-agent`,
   `create-tcp-proxy`, ...), `.env`, `railway run/connect/variables`,
   and the Telegram Bot API. `.claude/hooks/guard_private_data.py` runs
   before every Bash, file, WebFetch and Railway call and blocks the
   same things by pattern: reading the production secrets from the
   environment, environment dumps, literal non-local Postgres URLs,
   Railway hosts, `.env`. It is a guardrail, not a sandbox; layer 1 is
   what makes a bypass useless.

Still allowed: Railway `get-logs`, deployments, status, metrics,
traces (logs never carry message text, see `app/log.py`), local tests
and eval against a throwaway local database, and the `debug.*` views.
Two content doors are open on purpose, and only while you open them:
lens notes, through the `anchor_lens` role ("Lens notes" below), and
vault notes inside a code window, through an HTTPS route on the bot
("The code window" below).

**Phase 8: the Obsidian vault is off limits too**, except lens notes
through the `anchor_lens` role (L1, below) and the notes inside a code
window you opened (CW1, below). It holds the same
data as the database, as files. Claude never reads it and never
connects Obsidian tools to it: no Obsidian MCP server, no Local REST
API, no `ob` against the real vault. The vault service's logs, like the
bot's, carry no path, file name or note text, and they are fine to
read. vaultd's tests run on a temp directory and a fake `ob`. The
vault's credentials (`VAULT_API_TOKEN`, `OBSIDIAN_AUTH_TOKEN`,
`OBSIDIAN_E2EE_PASSWORD`) are blocked by the guard hook like the
others.

**The Claude connector is off limits to Claude Code.**
`anchor-claude-connector-plan.md` lets claude.ai read Anchor through a
custom connector, and a claude.ai account's connectors also appear in
Claude Code sessions and routines: as `mcp__Anchor__...` in cloud
sessions and `mcp__claude_ai_Anchor__...` in the CLI. The server cannot
tell a claude.ai chat from a Claude Code session, so this repo refuses
on its side: `.claude/settings.json` denies both server names, and the
guard hook, which now runs on every `mcp__*` tool, blocks any server
whose name starts with "anchor" and any tool named after one of
Anchor's read tools, so a renamed connector is still caught. A
malformed MCP call is blocked, not waved through. This protects
sessions in this repository only; the other layers are short `/claude`
windows and a Telegram notice on every read.

**Railway's `http` log stream is off limits too.** It records each
request's path, and Grok's capability URL is `/mcp/<token>`: the path
*is* the credential (and C2's authorize URL carries OAuth `state`). The
guard blocks `get-logs` whenever `types` includes `http`. The deploy,
build, network-flow and dns streams stay allowed, and so does
`http-requests`, which returns counts per status class, not paths.

## One-time setup

1. Deploy, so the migration runs (`alembic upgrade head` is part of the
   start command). It creates `anchor_debug` as `NOLOGIN`.
2. Enable login with a password of your choice. In the Railway
   Postgres service, open *Data → Query* (or `railway connect Postgres`
   from your own terminal, not from Claude):

   ```sql
   ALTER ROLE anchor_debug LOGIN PASSWORD '<a long random password>';
   ```

3. Build the URL from the Postgres service's **public** TCP proxy
   (host and port from `DATABASE_PUBLIC_URL`), replacing the user and
   password:

   ```
   postgresql://anchor_debug:<password>@<proxy-host>:<port>/railway
   ```

4. Put it in the Claude Code environment as `ANCHOR_DEBUG_DATABASE_URL`:
   the environment's variables/secrets on claude.ai/code, or your shell
   profile for a local CLI. **Never** give Claude the production
   database URL, the bot token or the OpenRouter key, and don't keep a
   production `.env` in a checkout Claude works in.

To revoke: `ALTER ROLE anchor_debug NOLOGIN;`.

## Queries Claude can run

```sh
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select status, count(*) from debug.job group by 1"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select update_id, status, attempts, error from debug.telegram_update where status <> 'done' order by created_at desc limit 20"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select local_date, category, sum(usd_cost) from debug.spend_ledger group by 1, 2 order by 1 desc limit 14"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select * from debug.vault_status"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select role, state, reason, count(*) from debug.vault_file group by 1, 2, 3"
```

The vault views (8a, migration `b8d24f6e0a17`) carry no path, no hash,
no hold payload and no chunk text. They have their own grant, because
`9e4b2c7a1f05`'s `GRANT ... ON ALL TABLES` covered only the views that
existed when it ran.

`debug.welfare_shadow` (migration `a7c3e1f9d2b4`) has a row for each
turn the welfare shadow ran on, while `WELFARE_SHADOW_MODEL` is set. It
puts the classifier's level, confidence and time beside the decision
model's pick, confidence, `p_real` and time. There is no text in it,
only the levels and numbers that `welfare.py` already logs. To compare
the two:

```sh
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select primary_level, shadow_level, count(*) from debug.welfare_shadow where primary_outcome = 'ok' and shadow_outcome = 'ok' group by 1, 2 order by 1, 2"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select shadow_outcome, count(*), percentile_cont(0.5) within group (order by shadow_ms) as p50_ms, percentile_cont(0.5) within group (order by primary_ms) as primary_p50_ms from debug.welfare_shadow group by 1"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select width_bucket(shadow_p_real, 0, 1, 10) as bucket, primary_level, count(*) from debug.welfare_shadow where shadow_outcome = 'ok' and primary_outcome = 'ok' group by 1, 2 order by 1, 2"
```

`debug.llm_model_override` (migration `d8a3f6c1b925`) shows which model
each LLM role was switched to in ⚙️ Настройки › 🧠 Модели (runtime model
choice, docs/decisions.md): `role, model, updated_at`, one row per
overridden role. A role with no row runs on its env model (the garden
and the topic suggester, on the safety model's switch). The model is an
OpenRouter catalog id, which the user did not write and the model did not
say, so it is content-free; the prices stored with it are left out of the
view, since debugging a bad switch does not need them. When a switch
happened is in the `state_change` rows with `field` like `model:<role>`
(`debug.state_change` shows `id, field, source, created_at` and never the
old and new values, here as for every field), and which model answered
each call is in `debug.spend_ledger`, whose `model` column names the model
that really answered. To see what a role is on and when it
changed:

```sh
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select role, model, updated_at from debug.llm_model_override order by role"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select field, source, created_at from debug.state_change where field like 'model:%' order by created_at desc limit 20"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select local_date, category, model, count(*), sum(usd_cost) from debug.spend_ledger group by 1, 2, 3 order by 1 desc limit 30"
```

`debug.subscription_rate_limit` (migration `a9d3f7c2e5b1`) is the Claude
subscription route's limits as the CLI last reported them
(docs/decisions.md S1): one row per window type (`five_hour`,
`seven_day`, ..., and `cooldown`, the 15-minute rest after a bare 429)
with `status`, `utilization` (percent), `resets_at`, `overage_status`
and `observed_at`. Numbers and times only, so the view has every
column. The guard (`busy_until` in app/llm/claude_sub.py) reads the same
rows. A subscription call is ledgered with `cost_source =
'subscription'` and `usd_cost` 0, and those rows are the daily call cap's
count. Work that waits shows as a job with a later `run_after`; work
that gave up shows its code in `debug.study_job.error_code` (`sub_busy`
past the 24-hour cap, or `sub_auth`, `sub_model`, `billing_source` for a
route that refuses; `sub_timeout`, `refusal`, `sub_error`,
`error_max_turns` and the rest of `claude_sub.CALL_CODES` for a call
that failed, `provider_error` / `provider_retry` off the subscription).
A packet search that left nothing to read is `no_results_provider` (the
search returned no page from the packet's sites: reddit.com on the
subscription, typically), `no_results_filtered` (pages, none on the
packet) or `no_results_recent` (all read in the last 30 days); the
Railway log line «research search found nothing» has its `attempts`,
`count` (citations returned) and `domain`. Every code a job can end
with is `JOB_ERROR_CODES` in app/research/jobs.py. Idle kinds held by a
busy subscription are `skipped:sub_busy` in `/digest`.

```sh
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select * from debug.subscription_rate_limit order by rate_limit_type"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select local_date, category, model, count(*), sum(tokens_in), sum(tokens_out) from debug.spend_ledger where cost_source = 'subscription' group by 1, 2, 3 order by 1 desc limit 30"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select id, kind, status, error, run_after, attempts from debug.job where kind in ('research', 'idle_run', 'send_outbound') order by id desc limit 20"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select id, kind, status, error_code, created_at, finished_at from debug.study_job where error_code like 'sub_%' or error_code = 'billing_source' order by id desc limit 20"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select error_code, count(*) from debug.study_job where status = 'failed' group by 1 order by 2 desc"
```

## Lens notes (L1)

`anchor-lens-plan.md` §11. The first exception to "the vault is off
limits" (the second is the code window, below): **lens notes**, the knowledge notes the user marked
`anchor: lens` or keeps under `lens_folders` (docs/vault-setup.md), may
be read by Claude Code, so that a session changing Echo's
self-improvement knows what Echo is told. Nothing else through this
door, and no other class (the code window is a separate door). Since L2 the door also returns, through
`lens.rounds(n)`, which notes each weekly review round picked and how
the round ended. Never the selector's rationale: it is model text
written from the analysis of the user's week, so it is derived from
the conversations and stays with the user (the Telegram card's
«почему эти заметки?»). Neither `lens.rounds(n)` nor
`debug.lens_round` carries it.

Since L5 `lens.rounds(n)` also returns the idle **reflection**'s
rounds (`consumer` = `reflect`): which notes it picked to rephrase
Echo's draft open threads on, and the outcome. A reflect round stores
no rationale at all (it would be written from the week too). Which
notebook entries came out grounded, and on which notes, is not
readable here: `notebook_entry` has no debug view, and the entries'
text is conversation data. Nor are critique's lens ids, which sit in
`idle_run.summary` (no debug view either) and never in a log line.
Daily reflect rounds fill the function's 50-row window faster than
weekly review rounds, so an old review round may drop out of it.

Since L3 it also returns, through `lens.gaps(n)`, the weekly **lens
garden**'s proposals: links, missing notes, tensions and bridges in
the lens. Unlike the rationale, their text is safe to show here: the
model that wrote it saw lens notes only (titles, catalog summaries,
lens links, counts of knowledge neighbours and the deterministic
step's findings; never a whole body -- the start of one stands in for
a missing summary, as in the L2 catalog -- nor knowledge titles,
dialogs or memory), which is what `lens.notes()` and `lens.graph()`
already expose. A test pins that input. Their status is `open`,
`done`, `dismissed` or `closed`: a gap resolved by the next run's
recheck reads as `closed`, like one L4 has researched, so that a
resolved missing note does not tell Claude Code that a note with that
title now exists (it may be a knowledge note Claude Code may not see).
The word alone would still say it, so a closed missing note also comes
back without its proposed title and detail. And like `lens.rounds(n)`,
`lens.gaps(n)` forgets a note that has left the lens: `titles` are the
current titles (that note skipped), and a gap any of whose notes has
left comes back without title and detail, which may name it.

**What the role can do.** Migration `e4c7a2d9b1f3` creates
`anchor_lens` `NOLOGIN`, the same way `anchor_debug` is created, and a
`lens` schema of `SECURITY DEFINER` functions (two in L1; L2's
migration adds `lens.rounds(n)`, L3's `b3e9f5a1c7d2` adds
`lens.gaps(n)`). The role has `EXECUTE` on those and
nothing else: no `public` table, no `debug`
view, not even `lens_note` itself.

| Function | Returns |
|---|---|
| `lens.notes()` | `id, kind (person, concept), title, summary, body, chars, updated_at, domain, domain2`, one row per lens note. `domain` and `domain2` are the note's properties when each is one of philosophy, mind, technics, politics, art, religion, else null (V1, migration `a6c1e9d4b7f2`) |
| `lens.graph()` | `src_title, dst_title, unresolved, type`: links between lens notes, and the targets of lens notes' links that name no note. Never a knowledge-only note, never a link to a note the bot may not see. `type` is `link` for a body link, else the typed property it came from (`author`, `extends`, `opposes`, `answers`); a body link and a property to the same note are two rows (V1, migration `a6c1e9d4b7f2`) |
| `lens.rounds(n)` | `id, consumer, outcome, created_at, titles`: the last `n` (at most 50) rounds in which Echo chose lens notes (L2: the weekly review, `review`; L5: the idle reflection, `reflect`), newest first, with the current titles of the notes it chose (a note no longer in the lens is skipped) |
| `lens.gaps(n)` | `id, week, kind, status, titles, title, detail, reopened, created_at, decided_at`: the last `n` (at most 50) gaps the lens garden proposed (L3), newest first. `kind` is link, missing_note, tension or bridge; `titles` are the current titles of its lens notes (a note no longer in the lens is skipped), `title` a missing note's proposed title; `status` is open, done, dismissed or closed (never `resolved`, and no `resolved_at`). `title` and `detail` are null for a closed missing_note and for a gap one of whose notes has left the lens |

Each call inserts one `lens_read` row (function name, row count, time)
before it returns. That row lives in the caller's transaction, so a
client that rolls back (`begin; ... rollback`, a savepoint) takes the
row back with it. It cannot take back the row's id: each call takes it
first from `lens_read`'s sequence, and a sequence never rolls back. A
rolled-back read therefore leaves a gap in `lens_read.id`, and `/lens`
reports every gap as «Чтений без записи: N» (the daily digest too,
once a recorded read follows it). The count of recorded reads is exact
for a client that commits, which plain `psql -c` does; the gaps are how
a client that does not is still seen. One false gap is possible: a
Postgres crash can make a sequence skip ahead, and the `/lens` line
names that as the other cause.

The notes exist only while notes consent, `VAULT_KNOWLEDGE_ENABLED`
and `LENS_ENABLED` are all on. The sync pass deletes them when any one
is off: `lens.notes()` and `lens.graph()` then return nothing, and
`lens.rounds(n)` still lists past rounds (id, outcome, time) with empty
`titles`, since a round is review history, not a note. The garden's
runs and gaps go with the notes (turning notes consent off deletes them
at once, and a flag off on the next pass), so `lens.gaps(n)` then
returns nothing. `/delete` erases the rounds and the garden too.

### One-time setup

1. Deploy, so the migration runs. It creates `anchor_lens` as
   `NOLOGIN` and grants it what it needs. If the migrating user may not
   create roles, the migration skips the role with a NOTICE (and the
   grants with it). Then create it by hand, as a user that may:

   ```sql
   CREATE ROLE anchor_lens NOLOGIN;
   GRANT CONNECT ON DATABASE railway TO anchor_lens;
   GRANT USAGE ON SCHEMA lens TO anchor_lens;
   GRANT EXECUTE ON FUNCTION lens.notes(), lens.graph(), lens.rounds(int), lens.gaps(int) TO anchor_lens;
   ```
2. Give it a password, and nothing more: the role stays `NOLOGIN`
   until you open it in step 5. In the Railway Postgres service, open *Data →
   Query* (or `railway connect Postgres` from your own terminal, not
   from Claude):

   ```sql
   ALTER ROLE anchor_lens PASSWORD '<a long random password, not the debug one>';
   ```

3. Build the URL exactly like the debug one, from the **public** TCP
   proxy (host and port from `DATABASE_PUBLIC_URL`):

   ```
   postgresql://anchor_lens:<password>@<proxy-host>:<port>/railway
   ```

4. Put it in the Claude Code environment as `ANCHOR_LENS_DATABASE_URL`,
   next to `ANCHOR_DEBUG_DATABASE_URL`. The guard hook allows it the way
   it allows the debug URL; it still blocks `DATABASE_URL`, the admin
   URL and literal Railway URLs.
5. When you want Claude Code to read the lens: `/lens code on` in
   Telegram (or `ALTER ROLE anchor_lens LOGIN;` by hand, if the bot may
   not alter roles). Until then the URL does not log in.

### Your switch: `/lens code on|off`

The password stays set; the switch is `LOGIN`.

- `/lens code on`: `ALTER ROLE anchor_lens LOGIN`.
- `/lens code off`: `ALTER ROLE anchor_lens NOLOGIN`, and
  `pg_terminate_backend` for every session the role already has open.
- `/lens` shows whether the lens is on, how many notes it holds (people
  and concepts), a warning above `LENS_CATALOG_MAX_NOTES`, whether
  Claude Code may log in, how many reads there were today, and any read
  whose record was rolled back (above), and «Последний разбор: <date>,
  <outcome>» for the weekly review's last lens round (L2), «Последняя
  рефлексия с линзой: <date>, <outcome>» once a reflect round exists
  (L5), and «Сад: <date>, открыто N» for the lens garden (L3).

**Upgrading an existing role (L3).** If `anchor_lens` already existed
when `b3e9f5a1c7d2` ran, the migration granted it `lens.gaps(int)`
itself. If the migrating user could not, grant it by hand:
`GRANT EXECUTE ON FUNCTION lens.gaps(int) TO anchor_lens;`.

If the bot's database user may not alter the role (no `CREATEROLE`), or
the role does not exist, the command says so and points here. Any other
database error (a lock timeout, a dropped connection) is reported as
such: nothing changed, try again. Then do
it by hand in *Data → Query*: `ALTER ROLE anchor_lens LOGIN;` or
`ALTER ROLE anchor_lens NOLOGIN;` followed by
`SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = 'anchor_lens';`.

**The daily digest** (the one that reports `search_library` searches)
gains a line when there were reads: «Claude Code прочитал линзу: N
раз», counted over the 24 hours up to the digest's own time (21:00), so
a read later that evening is in the next day's digest rather than in
none. It is sent even with `CLAUDE_ACCESS_ENABLED` off, as long as
`LENS_ENABLED` is on, or the role may log in, or there was a read.

### Queries Claude can run

```sh
psql "$ANCHOR_LENS_DATABASE_URL" -c "select id, kind, title, chars from lens.notes()"
psql "$ANCHOR_LENS_DATABASE_URL" -c "select title, body from lens.notes() where id = 12"
psql "$ANCHOR_LENS_DATABASE_URL" -c "select * from lens.graph()"
psql "$ANCHOR_LENS_DATABASE_URL" -c "select id, consumer, outcome, created_at, titles from lens.rounds(10)"
psql "$ANCHOR_LENS_DATABASE_URL" -c "select id, week, kind, status, titles, title, detail from lens.gaps(20)"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select * from debug.lens_gap order by id desc limit 20"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select * from debug.lens_garden_run order by id desc limit 5"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select * from debug.lens_round order by created_at desc limit 10"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select * from debug.lens_read order by at desc limit 20"
```

Read only what the task needs: every call is a row the user sees
counted. Use plain `-c` (autocommit); a call inside a transaction you
roll back is still reported, as a read without a record. `debug.lens_note`, `debug.note_link`, `debug.lens_version` and
`debug.lens_read` carry ids, hashes, lengths, booleans and counts only:
no title, summary, body or link text. Since V1, `debug.note_link` also
has each link's `type` (`link`, `author`, `extends`, `opposes`,
`answers`). A note's `domain` and `domain2` stay out of
`debug.vault_file`: they are the user's own label for what the note is
about; the sync pass logs only how many changed (`domains=`). `debug.lens_round` (L2) has every
column but the selector's rationale (and, since L5, `idle_run_id`:
there is no `idle_run` view to join it to). L2 also adds `debug.review_proposal`
(new in L2): ids, kind, status, times, `lens_round_id`, `lens_note_ids`
and `text_len`, never the proposal's text or reason. The titles are
read through `lens.rounds(n)`, a logged read like the other two. The
rationale is read by no role Claude Code has: only the user sees it,
in Telegram. L3 adds `debug.lens_gap` (ids, kind, note ids, status with
`resolved` and `researched` shown as `closed`, reopened, creation and
decision times, whether it was sent, and the detail's length; never
its titles, title, detail, recheck payload or signature, since a hash
of a few short titles can be guessed) and `debug.lens_garden_run`
(every column but `findings`); `debug.lens_note` gains `alias_count`,
and later `created_at` (when the row, and so its id, was made).
The gaps' text is read through `lens.gaps(n)`, logged like the rest.

### Lens research (L4): no new view, no text

L4 adds research on a garden gap (a tap on «исследовать»), its web
cards, and Echo's notes in the vault's inbox (`Echo/Inbox` by default,
«в Inbox»), recorded in `echo_changeset`. **No text of it is readable
by Claude Code**, and none should be. What is readable is ids, codes,
times and counts:

- no `debug` view or column is added: no view for `echo_changeset`
  (like `claude_changeset`, it is a record of what was written into the
  user's vault), and no `packet`, `query`, `lens_gap_id`, `offered_at`,
  `echo_changeset_id` or `research_*` column anywhere;
- the existing `debug.study_job`, `debug.study_card` and
  `debug.study_clip` views (migration 9e4b2c7a1f05) show lens research
  like any other /study research: a lens job is a `kind='study'` row
  with its status, cost and times; its cards are `kind='lens'` rows
  with their risk columns and status (`pending`, `adopted`, `rejected`,
  `expired`, `hidden`); its clips show the domain fetched and the text
  length. Never a card's text, a quote, a query, a URL or a page. No
  view carries the gap a job was for;
- `debug.study_card` also shows each card's cross-check verdict
  (`corroboration`: `supported`, `contradicted`, `unverified`, or NULL
  for never checked) and the id of the clip that settled it
  (`corroboration_clip_id`, migration d4f8a2c6e1b3), never that clip's
  quote (`corroboration_quote` is web text, like `quote`);
- `debug.study_job` also has `manual` (migration c2e7a9f4b1d6): true for
  a job `/interests run` queued, which counts against
  `RESEARCH_MANUAL_PER_DAY` and not against `/study`'s slot. It is a
  flag, so it tells you a topic was researched on request, never which
  topic or what was found; `packet` and `query` stay out of the view;
- `lens.gaps(n)` and `debug.lens_gap` show a researched gap as
  `closed`, like a resolved one. A research that is spent or declined
  sends the gap back to `open`, which a resolved gap never does, so a
  gap going `closed` -> `open` was researched. Job and card times can
  also be matched against gap changes. That much is visible, and
  accepted: it says a gap was researched, never what was found;
- Railway logs name no gap on a research line (a request, a job, a
  result, a press on it, an inbox write): job ids, the
  `echo_changeset` row id, counts and outcome codes only, and never a
  gap id and a job id in one record (app/log.py);
- no `lens` function returns a query, a card or a page;
- the inbox notes are knowledge notes in the vault, which stays off
  limits (CLAUDE.md); promoting one into the lens is the user's own act,
  after which it is read like any lens note, through `lens.notes()`.

The queries, cards and quotes are web text chosen from the user's gaps;
they stay with the user. When debugging research, use Railway logs
(ids, counts and outcome codes only), the `debug.study_*` views and the
tests' synthetic cards.

### Suggested interest topics (`/interests suggest`): two views, no text

`/interests suggest` and the weekly `interest_suggest` idle kind
(migration `a5d1c8e3f702`) keep what the model proposed in
`interest_suggestion` and each run of the call in `interest_suggest_batch`.
**No text of it is readable by Claude Code**, and none should be: a
proposed topic is a guess at what the user cares about, drawn from their
own topics and, while the lens is on, from lens summaries. Two content-free
views:

- `debug.interest_suggest_batch`: `id, origin, status, error_code,
  local_date, usd_cost, created_at, finished_at, sent_at`. `origin` is
  `manual` or `weekly`; `status` is `queued`, `done` or `failed` and
  `error_code` a fixed code (`provider_error`, `parse_fail`, `cap`,
  `preempted`, ...); `sent_at` null on a `done` batch means it is being
  held (quiet hours, a pause) or expired unsent. Not the epoch (the
  token in every button's callback data) and not the Telegram message id.
- `debug.interest_suggestion`: `id, batch_id, position, status,
  created_at, decided_at`. `status` is `open`, `added`, `dismissed` or
  `expired`. No `text`, `packet`, `why` or `topic_id`: a suggestion's words
  and which topic a tap made stay with the user. Which suggestions were
  added or dismissed is visible, and accepted: it is the count of taps,
  never what they were about.

```sh
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select id, origin, status, error_code, local_date, usd_cost, sent_at from debug.interest_suggest_batch order by id desc limit 10"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select batch_id, status, count(*) from debug.interest_suggestion group by 1, 2 order by 1 desc limit 20"
```

The weekly batch is also an `idle_run` of kind `interest_suggest`, which
has no debug view (its summary, a count, shows only in the user's
`/digest`); its call is in `debug.spend_ledger` under category
`interest_suggest`, manual and weekly alike. Railway logs carry
`suggest_batch_id`, counts and codes only (app/log.py), never a topic, a
reason or a lens title. The proposals' text is in the user's Telegram
chat and in `/export`; when debugging, use these views, the logs and the
tests' synthetic batches. A lens summary a proposal was drawn from is a
lens note's text: read through `lens.notes()` like any, a logged read,
and it stays in the session.

### Packet sites: three views, no domains

`RESEARCH_SOURCES_ENABLED` (migration `b7e3d9a2c5f1`) keeps the owner's
added and removed packet sites in `packet_site`, candidate domains in
`packet_candidate` and each «Подобрать сайты» run in `site_suggest`. A
domain hints at what the owner reads, so **no view carries one**, nor a
packet name or a candidate's `why`:

- `debug.packet_site`: `id, action, created_at` (`add` or `remove`).
- `debug.site_suggest`: `id, status, error_code, local_date, usd_cost,
  created_at, finished_at, sent_at`.
- `debug.packet_candidate`: `id, origin, status, seen_count, suggest_id,
  first_seen_at, last_seen_at, decided_at` (`filtered` or `suggested`;
  `open`, `added` or `dismissed`).

```sh
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select id, status, error_code, local_date, usd_cost, sent_at from debug.site_suggest order by id desc limit 10"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select origin, status, count(*) from debug.packet_candidate group by 1, 2"
```

The call is in `debug.spend_ledger` under `site_suggest`. Logs carry
`site_suggest_id`, codes and counts only.

### Lens text stays in the session

The CLAUDE.md rule: lens text never leaves the session. Not in commits,
PR text, code comments, test fixtures, eval cases, logs or artifacts.
Paraphrase the idea from public knowledge ("Ashby's requisite
variety") and cite the note by its `lens.notes()` id. Tests and eval
use synthetic lens notes, as they use synthetic dialogs.

## The code window (CW1)

`anchor-code-window-plan.md`. The second exception to "the vault is off
limits": while you have a **code window** open, Claude Code may list and
read the vault's notes through an HTTPS route on the bot. It is a debug
mode. It is read-only, it is closed by default, and it closes itself.

A window can open `knowledge`, `lens`, `personal` and unclassified
notes, for the whole vault or for the folders you name. Two things stay
closed in every window: a note whose class is `never` (by its own
`anchor: never` or by a `never_folders` rule), and everything under
`Anchor/` (memory, journal, reports, settings: the bot's own folders,
which hold the conversations). vaultd refuses them itself, so a bug on
the bot cannot open them.

This is not the lens door. `/lens code on|off` flips a Postgres role
(`anchor_lens`) that reads lens notes only; `/vault code` opens HTTPS
routes that read any open class. They have separate switches, setup and
counts.

Why HTTPS: a Claude Code cloud session cannot open raw TCP, which is
what a Postgres login needs (docs/decisions.md, "CW1").

### One-time setup

Deploy the vault service first, then the bot: with an older vault
service, `/vault code on` says the service's switch is off and sends no
card.

1. On the vault service, set `VAULT_CODE_ACCESS=1` (`1`, `true`, `yes`
   or `on`; anything else, unset included, is off). Redeploy it
   (docs/vault-setup.md).
2. Generate a token, on your own machine, and keep it:

   ```sh
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

3. Compute its sha256 as lower-case hex and set that on the bot as
   `CODE_ACCESS_TOKEN_SHA256`. The bot never holds the token, only the
   hash, so reading the bot's variables does not yield a working token:

   ```sh
   printf %s '<the token>' | sha256sum
   ```

4. Set `CODE_ACCESS_ENABLED=true` on the bot. It needs webhook mode, an
   `https://` `PUBLIC_URL` and a `VAULT_MODE` other than `off`. The bot
   refuses to start with the flag on and a value that is not 64 hex
   characters, and says which setting is wrong without showing it.
   `CODE_FILES_PER_WINDOW` (default 2000, 1 to 20000) caps the file
   reads of one window.
5. Give Claude Code the URL, `ANCHOR_CODE_URL`, which is
   `https://<bot host>/code/v1`, and the token:
   - in a Claude Code cloud environment, the token is a **network
     secret** for the bot's host, which the proxy injects as the
     `Authorization: Bearer` header, so the session never holds it. The
     bot's host must be on the environment's allowed hosts;
   - in the CLI, the token is the environment variable
     `ANCHOR_CODE_TOKEN`, and each `curl` below adds
     `-H "Authorization: Bearer $ANCHOR_CODE_TOKEN"`.
6. Open a window when you want one (next section). Until then the token
   opens nothing.

To revoke the token, change `CODE_ACCESS_TOKEN_SHA256` and redeploy. To
turn the feature off, set `CODE_ACCESS_ENABLED` off and redeploy: the
routes stop existing and any open window is closed at startup.

### Your switch: `/vault code`

Telegram only. The web chat refuses `/vault code` as a subcommand (plain
`/vault` still works there) and its buttons.

- `/vault code`: whether the feature is on, whether the vault
  service's switch is on, and the open window: until when, which
  folders, how many files read of `CODE_FILES_PER_WINDOW`. With none
  open, when the last one closed and why.
- `/vault code on [1h|6h|24h] [папка; папка]`: the lifetime (default
  `1h`) and the folders, separated by `;` (default: the whole vault).
  At most 8 folders, each a path from the vault's root, with no `..`,
  no folder that starts with a dot, and not `Anchor/` in any case.
  The bot asks the vault service how many notes that opens and sends a
  **confirm card**: the count, the folders or «весь vault (кроме
  Anchor/ и never)», the lifetime, and «Открыть» / «Отмена». A folder
  that matched no note is named on the card, so a typo is seen before
  anything opens. Nothing is open until you press «Открыть», and a card
  older than five minutes is stale.
- `/vault code off`: closes the open window now.

If the vault service is unreachable, its switch is off, `VAULT_MODE` is
`off`, or `Anchor/settings.md` is unusable, the reply says which and
sends no card.

One window is open at a time: opening another closes the first. A window
also ends when its time runs out, on `/vault code off`, and on `/delete`
(which erases its rows with the rest).

### The routes

All three are `POST` with a JSON body, under `/code/v1`. A path never
rides in a URL, so the edge's HTTP log (which records request paths)
cannot hold a note's name.

| Route | Body | Answer |
|---|---|---|
| `/code/v1/status` | `{}` | `{"open": false}`, or `{"open": true, "expires_at", "roots", "files_read", "files_left"}` |
| `/code/v1/tree` | `{}` or `{"root": "<folder>"}` | `{"files": [{"path", "class", "bytes", "mtime"}], "truncated": bool}` for the window's folders, or for `root` alone (it must lie under one of them) |
| `/code/v1/file` | `{"path": "<note path>"}` | `{"path", "class", "sha256", "text"}` |

`class` is `personal`, `knowledge`, `lens` or `none` (unclassified);
`mtime` is UTC, in seconds. A tree lists at most 5000 notes, sorted by
path, and `truncated` says the cap cut it. A body is at most 4096 bytes.
`files_read` counts reads through `file` only.

| Answer | Meaning |
|---|---|
| bare 404 | not a `POST`, no `Authorization` header, a wrong token, or the routes are locked out (below). The same as a route that does not exist |
| 429 `rate_limited` | more than 120 requests in a minute; `Retry-After` says how long |
| 429 `window_cap` | `file` only: the window has served `CODE_FILES_PER_WINDOW` files. It lasts until the window closes |
| 400 `bad_request` | the body is not the expected JSON object, or a root or path is malformed |
| 403 `no_window` | the token is good and no window is open: ask the user to open one |
| 404 `not_found` | outside the window's folders, under `Anchor/`, or any refusal by the vault service (below). One body for all of them, so a refusal says nothing about what exists |
| 409 `settings_unusable` | `Anchor/settings.md` is invalid or named in the wrong case, so a `never_folders` rule may not be applied: nothing is served until it is fixed |
| 503 `vault_code_off` | `tree` only: the vault service's switch is off |
| 502 `vault_unavailable` | the vault service did not answer (or timed out: a very large tree on a slow vault can) |

The vault service answers a file with one 404 for each of these: outside
the folders, missing, a folder, a symlink (on the way or at the end), a
folder that starts with a dot, `Anchor/` (the first segment, any case),
class `never`, not `.md`, not UTF-8, larger than 2 MiB, or an `anchor:`
property it cannot read. The tree omits such notes, and a root it
cannot use gives an empty list, never an error, so a root cannot be
used to probe.

**Both layers confine.** The bot checks the path against the window's
folders by whole path segments (`Notes` does not open `Notes2`) before
it asks the vault service, and sends the folders along, so the vault
service checks again. A tree entry the vault service returns outside
what was asked is dropped.

**Lockout.** Ten wrong tokens in an hour lock all three routes for an
hour, for everyone: they answer the bare 404, even to the right token,
and the bot tells you in Telegram. A request with no `Authorization`
header at all is not counted, so a scanner that sends none cannot lock
you out. The lockout and the 120-a-minute count are in memory and reset
when the bot is redeployed.

### Commands Claude Code runs

```sh
curl -sS -X POST "$ANCHOR_CODE_URL/status" -H 'Content-Type: application/json' -d '{}'
curl -sS -X POST "$ANCHOR_CODE_URL/tree" -H 'Content-Type: application/json' -d '{}'
curl -sS -X POST "$ANCHOR_CODE_URL/tree" -H 'Content-Type: application/json' -d '{"root": "Courses"}'
curl -sS -X POST "$ANCHOR_CODE_URL/file" -H 'Content-Type: application/json' -d '{"path": "Projects/Notes.md"}'
```

The rules (CLAUDE.md): only through `$ANCHOR_CODE_URL`, never a literal
host, and only while you have a window open. A 403 `no_window` means
the door is closed: ask you to open a window, and say which folders the
task needs. Never look for another way in. Ask for the folders the task
needs and no more, list a folder before reading in it, and read only
the notes the task needs, not the whole tree's text. Never call the vault
service, the database or the connector for notes.

### What is counted, and where you see it

Each successful `tree` or `file` call writes one `code_read` row: its
route, how many notes it answered (the tree's entries, or 1) and how many
bytes. `status` and refused calls write none.

- **The notice.** The first read of a window sends one Telegram message:
  «Claude Code начал читать vault: окно до HH:MM». A lockout is
  announced too: «Claude Code: 10 неверных токенов за час. Окно для vault
  заблокировано на час.»
- **`/vault code`** shows the open window's files read so far, of the cap.
- **The daily digest** (the one with the lens line) gains «Claude Code
  читал vault: N файлов, M запросов.» for the 24 hours up to its own time
  (21:00). «N файлов» counts reads through `file` only; «M запросов» counts
  `tree` and `file` calls. A window open, or a read, in those hours is
  enough to queue the digest even with `CLAUDE_ACCESS_ENABLED` and
  `LENS_ENABLED` off, though it sends nothing on a day with nothing to
  report.

Claude Code can read the counts, never the text, through two debug
views: `debug.code_window` (status, `n_roots` in place of the roots,
lifetime, times, why it closed, whether the notice went) and
`debug.code_read` (window, time, route, notes, bytes).

```sh
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select id, status, n_roots, ttl_s, opened_at, expires_at, closed_reason from debug.code_window order by id desc limit 5"
psql "$ANCHOR_DEBUG_DATABASE_URL" -c "select window_id, route, count(*), sum(files), sum(bytes) from debug.code_read group by 1, 2 order by 1 desc limit 20"
```

### What is never stored or logged

The bot relays a note and forgets it. Neither table holds a path, a
title or text; `code_window.roots` holds only the folders you typed into
Telegram, which are already in your message, and the debug view leaves
them out. The bot's and the vault service's logs carry the route, the
status, the window id and counts, never the token, a path, a folder or
text, and no exception text. The vault service keeps no cache. Nothing a
window serves reaches a prompt, a model call or a table: the chat turn,
the review and the connector see what they saw before.

### Limits

- 120 requests a minute, for all three routes together.
- `CODE_FILES_PER_WINDOW` reads through `file` in one window, 2000 by
  default; above it, 429 `window_cap`.
- A tree of 5000 notes (`truncated`), a note of 2 MiB.
- Ten wrong tokens lock the routes for an hour.
- A folder name stored on disk in NFD may not match a folder typed in
  NFC. Both sides compare after NFC, so this should not happen; if a
  folder still matches nothing, the confirm card names it.
- A very large tree on a slow vault can time out and answer 502.

### Window text stays in the session

The same rule as for lens text (CLAUDE.md): what Claude Code reads
through a window never leaves the session. Not in commits, PR text, code
comments, test fixtures, eval cases, logs or artifacts. Paraphrase the
idea from public knowledge ("Ashby's requisite variety") and do not
name the note. Tests and eval use synthetic notes. Closing a window
stops further reads, not what was already read: the confirm card says
so.

## Adding a table

A new table gets no view by default. If it should be debuggable, add a
view in a new migration with an **explicit** column list (never `*`)
and its own `GRANT SELECT ON debug.<view> TO anchor_debug`, and classify its text columns in
`CONTENT_COLUMNS` in `tests/test_debug_views.py`.
