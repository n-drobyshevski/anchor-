# Setting up the vault service (milestone 8a)

You do these steps once, by hand. Claude Code never does them: it may
not read the vault or hold its credentials (CLAUDE.md). At the end,
`/vault` in Telegram tells you the sync is running. Until 8b nothing
appears in your vault: 8a only proves the pipe works.

## What you need

- An Obsidian Sync subscription. Standard gives 1 synced vault, 1 GB,
  and one month of version history; Plus gives twelve months. The only
  thing that depends on which one you have is a line in `/delete`'s
  confirmation, which arrives in 8b.
- Desktop Obsidian, to create the vault.
- Node.js 22 or later on your own machine, for one login command.

## 1. Create the remote vault, end-to-end encrypted

In desktop Obsidian, create a new vault. Then open **Settings → Sync →
Remote vault → Create new vault**, pick **End-to-end encryption**, and
choose a password. Keep that password: it is `OBSIDIAN_E2EE_PASSWORD`
below.

Use a vault you **own**. vaultd refuses to start on a vault that is
shared with your account, because a collaborator on a shared vault
could write Anchor's facts.

## 2. Get the auth token

On your own machine:

```bash
npx obsidian-headless@0.0.14 login
npx obsidian-headless@0.0.14 sync-list-remote
```

The first command logs you in. The second lists your vaults under
`Vaults:` (yours) and `Shared vaults:` (others'). Note the **id** of
the vault from step 1, the long string before its name. Use it as
`OBSIDIAN_VAULT`: an id cannot become ambiguous the way a name can.

Then copy the token that `login` stored:

- Linux: `~/.config/obsidian-headless/auth_token`
- macOS and Windows: `~/.obsidian-headless/auth_token`

**That token grants full access to your Obsidian account.** It goes
into the vault service's Railway variables and nowhere else: not the
bot's service, not a chat, not this repo.

## 3. Create the `vault` service on Railway

In the Anchor project, create a service from this GitHub repo and name
it **`vault`**. The name matters: the bot reaches it at
`vault.railway.internal`, which is `VAULT_URL`'s default.

**Settings.** These live in the dashboard. Railway has deprecated
`railway.json` (Config as Code), and new services cannot use it, so
there is no file in the repo for them (docs/decisions.md):

| Setting | Value |
|---|---|
| Source → Root Directory | `/vaultd` |
| Source → Config file path | leave **empty**: the bot's root `railway.json` must not apply here |
| Build → Builder | Dockerfile (picked up from `vaultd/Dockerfile`) |
| Build → Watch Paths | `/vaultd/**` |
| Deploy → Healthcheck Path | `/healthz` |
| Deploy → Restart Policy | Always |
| Deploy → Replicas | 1 (a service with a volume cannot have more) |
| Networking → Public domain | **none. Do not generate one.** |
| Networking → TCP proxy | **none** |

vaultd refuses to start if the service has a public domain or a TCP
proxy (`RAILWAY_PUBLIC_DOMAIN` or `RAILWAY_TCP_PROXY_DOMAIN` set). Its
API is meant for the private network only.

**Volume.** Attach a volume to this service at `/data`. It holds the
whole vault, attachments included (obsidian-headless cannot leave them
out), plus ob's sync state. Size it for your vault; the Standard plan
caps a vault at 1 GB.

**Variables:**

| Variable | Value |
|---|---|
| `VAULT_API_TOKEN` | at least 32 random characters, e.g. `python3 -c 'import secrets; print(secrets.token_urlsafe(48))'` |
| `OBSIDIAN_AUTH_TOKEN` | the token from step 2 |
| `OBSIDIAN_VAULT` | the vault id from step 2 |
| `OBSIDIAN_E2EE_PASSWORD` | the password from step 1 |
| `OB_DEVICE_NAME` | `anchor-railway` (shows in Sync's version history) |
| `VAULT_PATH` | `/data/vault` |
| `XDG_CONFIG_HOME` | `/data/config` |
| `PORT` | `8080` |

## 4. Point the bot at it

On the bot's service:

| Variable | Value |
|---|---|
| `VAULT_API_TOKEN` | the same value, e.g. `${{vault.VAULT_API_TOKEN}}` |
| `VAULT_MODE` | `status` |
| `VAULT_URL` | leave unset (defaults to `http://vault.railway.internal:8080`) |

The bot checks `VAULT_URL` at boot and refuses anything except `http://`
to a `*.railway.internal` host, with no path and no credentials. It
never prints the value.

## 5. Check that it works

The vault service's deploy logs should show, in order: `ob
sync-setup done` (first boot only), `boot done`, `ob sync started`.
They never show a file name, a path or the vault's name. `ob`'s own
output is discarded.

In Telegram:

- `/vault` → `Хранилище: синхронизация ок (работает с 14:02, перезапусков 0).`
- `/state` → a line `Хранилище: ок`.

Other answers, and what they mean:

| `/vault` says | Meaning |
|---|---|
| `Хранилище выключено.` | `VAULT_MODE` is `off` on the bot. |
| `Хранилище: нет связи с сервисом хранилища.` | The bot cannot reach the vault service. Check that the service is named `vault`, is running, and has `PORT=8080`. |
| `Хранилище: сервис отказал в доступе — …` | `VAULT_API_TOKEN` differs between the two services. |
| `Хранилище: синхронизация остановлена (перезапусков N, код выхода C).` | vaultd is up, but `ob sync` keeps exiting. It is restarted with backoff from 5 s to 5 min. |

## If the vault service refuses to start

It exits with a message that names a variable, never its value:

| Message starts with | Fix |
|---|---|
| `RAILWAY_PUBLIC_DOMAIN is set` / `RAILWAY_TCP_PROXY_DOMAIN is set` | Remove the domain or TCP proxy from the service. |
| `VAULT_API_TOKEN must be at least 32 characters` | Use a longer token, on both services. |
| `Missing required environment variables: …` | Set the `OBSIDIAN_*` variables it names. |
| `ob sync-list-remote failed` | `OBSIDIAN_AUTH_TOKEN` is wrong or expired. Repeat step 2. |
| `OBSIDIAN_VAULT names a vault shared with this account` | Use a vault you own. If a shared vault has the same name as yours, use your vault's id. |
| `OBSIDIAN_VAULT matches no vault owned by this account` | Check the id with `sync-list-remote`. |
| `VAULT_PATH is already linked to a different remote vault` | `OBSIDIAN_VAULT` changed after the first boot. If that is intended, delete `/data/config/obsidian-headless/sync/` on the volume and redeploy. |
| `ob sync-setup failed (exit 2)` | `OBSIDIAN_E2EE_PASSWORD` is wrong. |

If the logs reach `ob sync started` but the deploy fails with
`Healthcheck failed!`, the image predates the fix that makes vaultd
listen on IPv4 as well as IPv6 (docs/decisions.md). Redeploy from the
latest `main`.

## 6. Mirror: your facts in Obsidian (8b)

Set `VAULT_MODE=mirror` on the bot. Within a minute, facts start to
appear in `Anchor/Memory/` and days in `Anchor/Journal/`, 50 files a
minute until everything is there. `/vault` then says `· фактов N`.

Copy `docs/vault/Memory.base` into the vault to get a table of your
facts grouped by kind. Copy `docs/vault/Факт.md` into your templates
folder for the Templates core plugin. In mirror, a file made from it
does nothing yet (8c).

In mirror, **edits you make in the vault are not applied**. Anchor
records that a file changed, and the next change to that fact in
Anchor overwrites your edit. Your own extra properties survive that
rewrite. A journal day you edit by hand is never written again.

## 7. Your notes: personal and knowledge (8e)

Anchor sees a note outside `Anchor/` only if you have given it a class,
and only after you say `/vault notes on`. Nothing is indexed or used in
a conversation yet: that is 8d. 8e lets you classify your notes and
check the classification.

| Class | Meaning | Where it may go |
|---|---|---|
| *(none)* | The default. Invisible to Anchor. | nowhere |
| `never` | Invisible, even inside a folder a rule would include. | nowhere |
| `personal` | About you: your life, health, relationships, plans, feelings. | only the conversation with you |
| `knowledge` | Generic, true whoever reads it: a note on CCRU, on GCP IAM. | the conversation, as reference material |
| `lens` | Knowledge you chose as Echo's frame: people and concepts (L1, section 8). | wherever knowledge goes, except Claude's write tools; with `LENS_ENABLED`, Claude Code through its own role |

Two things set a class:

- **a property on the note:** `anchor: personal`, `anchor: knowledge`
  or `anchor: never`, exactly, at the top level of its properties;
- **a folder rule** in `Anchor/settings.md`. Copy
  `docs/vault/settings.md` into the vault as `Anchor/settings.md` and
  edit the lists (section 8 adds the two lens ones, section 10 the
  `echo_inbox` folder, and `search_exclude` is below). A rule covers its
  folder and everything below it.

When the two disagree, **the stricter class wins**: `never` beats
`personal`, which beats `knowledge`. A note marked `knowledge` inside a
personal folder is personal, and `/vault` counts it as a conflict. A
note that mixes both kinds is personal: split it if you want the
generic part used as knowledge. Put a private aside inside a knowledge
note in an Obsidian comment (`%% … %%`); 8d strips comments before
indexing.

Notes you marked `anchor: read` in 8a now count as personal. `/vault`
counts them under «проверить» until you change them to `personal` or
`knowledge`. Any other value (`anchor: Knowledge`, a typo) hides the
note and is counted as «неизвестная метка». So is a note whose
properties cannot be read, such as two `anchor:` lines left by a Sync
merge.

**Raw material out of search (`search_exclude`, vault-org V4).** A
folder of source material, such as saved video transcripts, would
compete in Claude's `search_library` with the notes you made from it.
List it under `search_exclude` (for example `search_exclude: [Videos]`,
with `Videos` also under `knowledge_folders`): its notes stay knowledge,
indexed and readable by path (`get_note`), and only `search_library`
leaves them out. Each entry must be inside (or equal to) a
`knowledge_folders` entry, or the settings file is invalid. Add only
the `search_exclude` line and leave `knowledge_folders` as it is:
widening it (say, `Library` instead of the folders beside your lens
folders) would cover a lens folder, which also makes the file invalid.
Update the vault service before you add the key: an older one does not
know it and treats the file as broken. A broken file hides every note,
and the next sync then drops them from the index until it is fixed.

**A broken `Anchor/settings.md` hides every note** until it is fixed:
invalid YAML, an unknown or misspelled key, a list that is not a list,
a path with a leading `/` or a `..`, or a missing `anchor: settings`.
Dropping only the broken rules would also drop `never_folders`. A
missing file is fine: it just means there are no folder rules.

Then, in Telegram:

- `/vault notes on`: Anchor may read classified notes, for 14 days
  (`NOTES_WINDOW_DAYS`). The reply says what that means and until when.
  The day before it lapses, one message offers «Продлить»; if you let it
  lapse, it is `/vault notes off` (below), lens and garden included.
  `/vault notes on` again extends it from now.
- `/vault`: one more line, for example
  `Заметки: личные 12 · знания 40 · проверить: конфликт 2, anchor: read 3 · не прочитано: неизвестная метка 1`.
  It holds counts only: Anchor never learns the names of notes it
  cannot see.
- `/vault notes off`: forget everything read from notes. `/delete` does
  the same and turns notes off.

## 8. The lens: notes Echo reasons with (L1)

`anchor-lens-plan.md`. The **lens** is a set of knowledge notes you
pick as the frame for Echo's self-improvement: people and concepts
(Ashby, Beer, requisite variety…). In L1 it is stored and Claude Code
can read it (docs/claude-access.md → Lens notes); from L2 the weekly
review picks lens notes and grounds its proposals in them while
`LENS_ENABLED` is on (README, "Milestone L2").

**Membership is always yours.** Two things make a note lens:

- the property `anchor: lens` on the note;
- a folder rule in `Anchor/settings.md`: `lens_folders: [Lens]`.

`lens` is the **least strict** class: `never` > `personal` >
`knowledge` > `lens`. So:

- `anchor: knowledge` on a note inside a lens folder keeps that one
  note out of the lens;
- `anchor: lens` inside a personal or never folder is not lens;
- a lens folder **inside** a knowledge, personal or never folder
  makes the whole settings file invalid, and `/vault` says so: the
  stricter rule would otherwise turn every note in it into its own
  class and leave the lens silently empty. Use `Lens`, not
  `Library/Lens` when `Library` is a knowledge folder.

**People and concepts, by folder.** `lens_person_folders: [Lens/People]`
lists folders whose notes are about a person; every other lens note is
a concept. Each entry must be inside (or equal to) a `lens_folders`
entry, or the settings file is invalid and, as with any error there,
every note is hidden until you fix it.

For everything that already reads knowledge, a lens note **is**
knowledge: it is indexed with the knowledge notes, and Claude's
`search_library` finds it. The difference is writing: **Claude's write
tools refuse lens notes**, as source or as destination, so a claude.ai
chat cannot change what Echo reasons with. Only you change the lens.
`list_tree` marks lens notes as lens.

**The bot stores the lens whole only when `LENS_ENABLED` is set**, on
top of `/vault notes on` and `VAULT_KNOWLEDGE_ENABLED`. Then every sync
pass keeps each lens note (title, person or concept, the frontmatter
`summary`, its `aliases` (L3), the text) and the links between knowledge and lens notes.
A link to a note the bot may not see is counted, never named. Turn any
of the three off and the next pass deletes the stored lens.

In Telegram:

- `/lens`: on or off, how many notes (people, concepts), a warning if
  there are more than `LENS_CATALOG_MAX_NOTES` (300), whether Claude
  Code may read it, and how many reads today.
- `/lens code on`, `/lens code off`: open or close Claude Code's access
  (docs/claude-access.md → Lens notes has the one-time setup).

## 9. The lens garden: a weekly report (L3)

Once a week the bot can look for gaps in the lens (missing links,
missing notes, tensions, bridges between groups of notes), send them
to you in one Telegram message with a button row per gap, and write
them to the vault as a report:

```
Anchor/Reports/Lens garden 2026-W40-k3f7qa.md
```

`Anchor/Reports/` is the third folder the bot may write, after
`Memory/` and `Journal/`: only `.md` files directly inside it, never a
subfolder, never `Anchor/Reports.md`.

**Deploy the vault service first.** Redeploy `vault` from this
repository before turning the garden on: an older vault service
refuses writes to `Anchor/Reports/`. The bot copes (it counts the
refusal as `reports_refused=` in its pass log and tries again each
minute, and the rest of the pass is unaffected), but no report appears
until the service is new. Then set `LENS_GARDEN_ENABLED=true` on the
bot, on top of `LENS_ENABLED`, with `VAULT_MODE` `mirror` or `sync`.
`GARDEN_MAX_TOKENS` (2000) caps the model's answer.

The report lists this week's gaps by kind with their status, what is
still open from earlier weeks, and the lens's structure: hubs, named
groups, notes with no links, dead ends, and notes that are linked to
but do not exist. It links only to lens notes; the model's text in it
is escaped, so it can hold no link, tag or embed of its own.

**Edits in the report are not read.** Mark gaps with the Telegram
buttons; the report follows on the next pass. Edit the file and the
bot never touches it again, like a journal day. Delete it and, in
`sync`, it is not written again (in `mirror` it simply stays gone
until the next week's report). Only the latest week's report is kept
up to date; older ones stay as they were.

Turning notes consent, `VAULT_KNOWLEDGE_ENABLED` or `LENS_ENABLED` off
deletes the garden's gaps and stops the writing; reports already in
the vault stay until you delete them, or `/delete` removes them with
the bot's other files in `Anchor/Memory/` and `Anchor/Journal/`. A report from before a `/delete`, re-uploaded by
a device that was offline, has the old epoch in its name and is
deleted, never adopted.

## 10. Lens research: Echo's inbox (L4)

Under a gap in the garden message you can tap «исследовать». The bot
searches a small list of sites (`PACKET_LENS`), sends what it found as
its own message, and «в Inbox» writes it into the vault as **one new
knowledge note** in Echo's inbox. Nothing is written unless you tap.

**Deploy the vault service first**, before you set `echo_inbox` or turn
research on. The inbox is a new settings key, and an older vault
service treats an `Anchor/settings.md` with a key it does not know as
invalid, and then reads no note at all; it also has no route to write
the note.
Then turn on `RESEARCH_ENABLED`, `LENS_ENABLED`, `LENS_GARDEN_ENABLED`
and `IDLE_ENABLED` on the bot.

**Where the notes go: `echo_inbox`.** By default the inbox is
`Echo/Inbox`, created on the first adoption. Set your own in
`Anchor/settings.md`:

```yaml
echo_inbox: Research/Echo
```

- The inbox is knowledge: its notes are indexed like your other
  knowledge notes, and `search_library` and Claude's write tools reach
  them. Check first whether you already have an `Echo/Inbox` folder:
  its notes without a mark become knowledge too.
- It must not sit inside a lens, personal or `never` folder, nor under
  `Anchor/`: the vault service rejects such a settings file. If the
  default `Echo/Inbox` would conflict with one of your rules, there is
  simply no inbox (the bot then says «Не получилось записать в Inbox.»)
  and your settings stay valid; name another folder.
- With no `Anchor/settings.md` at all there is no inbox.

**What the vault service allows Echo**: a new `.md` file directly in
the inbox, never a subfolder, never another folder, never an edit, a
rename or a delete. The name is the proposed note's title (or «A — B»
for a tension or a bridge); a taken name gets ` 2` up to ` 9`. The note
must say `anchor: knowledge` and carry only `source_urls` and `gap`
besides, plus `domain` and `domain2` (from the lens notes it is about:
the most common domain, and a second one only when at least two of
them hold it) and `tags: [resource]`; the service stamps it
`anchor_edited_by: echo`. Echo has its
own limits (one file per write, 20 writes a day, 4 undos an hour), which
Claude's limits never touch, and Claude cannot undo Echo's writes nor
the other way round.

**Undo:** `/lens undo` in Telegram removes Echo's newest note within 14
days, unless you have edited it since (then it stays, and you delete it
yourself if you want).

**Promotion is yours, and takes two steps.** To make a note part of the
lens, move it into a lens folder **and** change `anchor: knowledge` to
`anchor: lens`. The mark alone does nothing (the inbox's knowledge rule
wins over it), and so does the move alone (the note's own
`anchor: knowledge` keeps it out). Read it first: that is the point of
the inbox.

`/delete` leaves the inbox notes where they are (they are ordinary
knowledge notes, yours) and forgets which ones Echo wrote, so
`/lens undo` can no longer take them back.

### «Применить»: a link sentence in two lens notes (L6a, link grammar since vault-org V2)

Under a garden `link` gap, «применить» has the garden's model write one
line on why the two notes connect, sends it as its own card, and «Да,
записать» writes it into both notes as one sentence with the link
inside, `[[Other]] — line`, following the vault's link grammar
(docs/decisions.md, «Применить» follows the link grammar):

- the two notes have different `domain`s: an item `- [[Other]] — line`
  under `## Мостики` (the heading is added at the end of the note when
  it has none). If either note that would get it already holds two
  links there, nothing is written and Echo says «В «Мостиках» уже две
  ссылки»: make room and tap «применить» again;
- the same `domain`, or either note without one: a paragraph of its own
  at the end of the note's text (before its «Мостики» section).

`## Связи` is never written, and footer pruning (section 11) never
removes the line: it stays out of the footer `Anchor/graph.md` names,
and if that file does not parse, or would make the line removable (say
`footer_heading: '## Мостики'` with `separator: ' — '`), nothing is
written and Echo says the write was refused. Nothing is written before that tap; the line is written
only if neither note changed since Echo read it.

**Deploy the vault service first** and set its switch:

| Variable | Value |
|---|---|
| `VAULT_LENS_LINKS` | `1`, `true`, `yes` or `on` turns it on; anything else, unset included, is off |

On, the vault service answers `POST /v1/echo/links` (the same
`VAULT_API_TOKEN`) and `/v1/status` reports `"lens_links": true`. Off,
the route does not exist and the bot answers «В хранилище это выключено
(VAULT_LENS_LINKS).». Then set
`LENS_APPLY_ENABLED=true` on the bot (on top of `LENS_GARDEN_ENABLED`);
`LENS_APPLY_PER_DAY` (5, 1–10) caps the lines a day.

«Набросать» under a `missing_note` gap needs nothing new on the vault
service: its draft goes into the inbox through `PUT /v1/echo/inbox`,
like a research's «в Inbox» (section 10, above), and shares that route's 20
Echo notes a day. Set `LENS_DRAFT_ENABLED=true` on the bot;
`LENS_DRAFT_PER_DAY` (3, 1–5) caps the drafts a day. «Проверить» needs
no setting at all: it reads only the bot's own copy of the lens.

**What the vault service allows Echo** here: exactly two existing lens
notes per write, one link sentence each, compare-and-swap on the versions
the bot read, `anchor_edited_by: echo` stamped, both notes or neither.
A knowledge, personal or `never` note, anything under `Anchor/`, a
symlink or a note whose name cannot be a link is refused. A note that
already links the other is left alone. Its own limit: 10 such writes a
day, apart from the inbox's 20.

**Undo:** `/lens undo` takes the newest Echo write back, an inbox note
or a link line; a note you edited since keeps its line, and the reply
says so.

## 11. Footer link pruning: `/graph`

Once a week (Sunday 11:00 local, `GRAPH_PRUNE_WEEKDAY` to move it)
Echo sends a **dry run**: a Markdown report of which links in the
`## Связи` footers of your knowledge and lens notes could go, with the
note each pair still meets through. Nothing changes until you press
«применить» or type `/graph apply <hash>`; `/graph` runs a dry run on
demand, `/graph undo` takes the newest apply back (14 days, one step
for every file). A week with nothing to report sends nothing.

A connection A-B is proposed only when neither note links the other
from its body, they still share a neighbour after the removal (checked
again after every removal, highest-degree pairs first), and nothing
protects it. Body links are never touched, and neither is anything
but the footer items: the item and one ` · ` go, a `**Label:**` line
left empty goes, and the frontmatter gains only Echo's
`anchor_edited_by: echo` stamp.

What protects a pair, in `Anchor/graph.md` (create it in Obsidian; an
unknown key stops the dry run with a message rather than guessing):

```yaml
---
protected_pairs:
  - [CCRU, Cybernetics]
protected:              # a note name, a note path, or a folder
  - Library/Resources/Music
  - Angelism
  - True Detective
  - Nigredo
  - Nigredo Terms Explained
footer_heading: "## Связи"   # default
separator: " · "             # default
small_component_max: 3       # the report lists components up to this size
---
```

and, per note, `graph-keep: [Target, ...]` in its own frontmatter,
which the pruning honours and never writes.

## 12. Task boards: kept in step with the planner

Echo can keep your Kanban Starlane boards and the planner in step, both
ways: a card you add becomes a planner task with the board's tag, an open
task with the tag becomes a card, and a renamed card, a ticked box or a
moved date travels to the other side (the planner wins when both sides
changed the same thing). It runs in the background, after each planner
sync, at most every 15 minutes.

1. **Name the boards** in `Anchor/settings.md`, as bare file names at the
   vault's root (at most four):

   ```yaml
   task_boards:
     - Work tasks.md
     - General tasks.md
   ```

   Deploy the vault service first: an older one treats a settings file
   with `task_boards` as invalid and then reads no note at all. A name
   that is not a Kanban Starlane board (no `kanban-starlane:` in its
   frontmatter) is reported and left alone.
2. **Map each board to a planner tag.** By default `Work tasks.md` is the
   tag `work` and `General tasks.md` is `general`. For other names set
   `BOARD_SYNC_TAGS` on the bot, as JSON:
   `{"Work tasks.md": "work", "Дом.md": "дом"}`. A board with no entry is
   ignored.
3. **Check the first pairing with `/boards preview`** in Telegram, with
   the flag still off. It reads both sides and says what a pass would do
   (cards to add, change, remove; tasks to create, change, untag; pairs
   by title; conflicts; skipped titles) and writes nothing. Cards and
   tasks with exactly the same title are paired, not duplicated. If the
   numbers look wrong — a tag that matches nothing would add every task
   as a card — fix the mapping first.
4. **Turn it on**: `BOARD_SYNC_ENABLED=true` on the bot (it also needs
   `PLANNER_ENABLED`, the planner linked, and a `VAULT_MODE` other than
   `off`). `/boards` shows each board's pairs and its last pass;
   `/boards now` runs one pass at once.

**Subtasks and dependencies.** The vault service reads two kinds of
line under a card, and can write them:

```markdown
- [ ] Plan the trip @{2026-11-14} ^card01
    - [x] Pick dates ^sub001
    - [ ] Book the train @{2026-11-17} ^sub002
        - [ ] Compare fares ^sub003
- [ ] Water the plants ^card02
    after: [[#^card01|Plan the trip]], [[General tasks#^gen001|Buy soil]]
```

- A **subtask** is a checkbox line indented under the card by one to
  three steps of a tab or four spaces, at most one step deeper than the
  subtask above it (a line that jumps two steps is left as text). It can
  have its own `@{date}` and `^id`, like a card. Lines indented under a
  subtask belong to it.
- An **`after:` line**, indented one step, lists the cards this one
  waits for, separated by commas: `[[#^id|Label]]` for a card on the
  same board, `[[Board name#^id|Label]]` for one on another board named
  in `task_boards`, or just the card's title:
  `after: Wiz MCP integration, [[#^k3f9a2|Spec]]`. A title must be the
  card's exact title (case does not matter); Echo looks for it on this
  board first, then on the other boards, among cards it has already
  paired with the planner, and on its next write rewrites the line as
  links. A title it finds on no card, or on more than one, leaves the
  line as you wrote it (the links on it still count) until you fix it.
  A title with a comma in it needs a link. To get a card's id: type
  `[[#^` in source mode and Obsidian offers the blocks of the note to
  pick from; copy the `^id` Echo already appended to a card it synced;
  or set the dependency in the planner's "Waits for" field and let Echo
  write the link.
- New lines are written with tabs if the board's cards already use
  tabs, otherwise four spaces. A new subtask goes at the end of its
  parent's subtasks, the `after:` line right under the card's first
  line. Every other line under a card stays exactly as you wrote it,
  where you wrote it.

**Lanes by role.** A card's lane is its task's state in the planner,
whatever the lanes are called: a lane marked `**Complete**` is *done*
(you may have several, such as "Done" and "Cancelled"; a card Echo
completes goes to the first), the first lane that is not complete is
*planned*, and every other lane is *in progress*. Move a card to "Doing" and its task is in progress; set a task
in progress in the planner and its card moves to the first lane after the
first one (the next lane that is not complete). A card already in a lane
of the right role stays there, so you can keep a "Review" lane next to
"Doing". A ticked box still means done wherever the card is. A board with
only a first lane and a done lane cannot show *in progress*: such a task's
card stays in the first lane (counted once as skipped), and nothing else
changes. On a board with a done lane, a card the bot moves out of it is
unticked, and one moved into it ticked. If one pass would change the
state of most of a board's cards at once (the first pass, say, if the
planner's columns do not match the board), it holds them back and
`/boards` says so; `/boards now` carries them. This needs the current vault
service; with an older one, or an older planner, only done and open are
kept in step.

**A planner collection per board, columns by name.** Each board's tasks
live in a planner collection of its own: by default `Work tasks.md` in
«Work tasks» and `General tasks.md` in «General tasks» (set
`BOARD_SYNC_COLLECTIONS` on the bot, as JSON, for other names:
`{"Дом.md": "Дом"}`; a board with no entry keeps its tasks in no
collection, as before). If the collection does not exist, the first pass
makes it from the board's lanes: one column per lane that is not
complete, in the board's order, then the board's first complete lane as
the done column (a second complete lane, "Cancelled" say, is not made:
its cards count as done). `/boards preview` says «коллекция: создать 1»
first and makes nothing. Tasks the sync already paired that are in no
collection are moved into it (`/boards`: «задач перенесено в коллекцию
N»); a task you put in another collection yourself stays there.

From then on lanes and columns are matched **by name** (case does not
matter): move a card from "Doing" to "Waiting" and its task moves to the
"Waiting" column; move the task to "Doing" in the planner and the card
follows. A lane with no column of that name (or a column with no lane)
falls back to the role rules above. Renaming a lane or a column on one
side only is safe: the two then match by role until you rename the other
to match.

What it does not touch: the other lines under a card, a card's place
inside its lane, the archive and task descriptions. A card you delete or
archive takes the board's tag off its task (the task stays in the
planner); a task you untag or delete loses its card. Completed planner
tasks that were never on the board are not added.

**Undo:** `/boards undo` puts the boards back as they were before the
last write (14 days). It does not undo the planner side, and the next
pass pairs the cards again by title, so turn the flag off first if you
want the board to stay that way.

**Obsidian Sync:** the vault service refuses to write over a board that
changed since it was read, and tries again on the next pass. An edit
still on its way from another device can still meet a write and leave a
conflicted copy of the board; open both and keep the one you want.

## 13. The code window: Claude Code reads notes on request (CW1)

Off by default. The vault service has one switch for it:

| Variable | Value |
|---|---|
| `VAULT_CODE_ACCESS` | `1`, `true`, `yes` or `on` turns it on; anything else, unset included, is off |

On, the vault service answers two more routes, `POST /v1/code/tree` and
`POST /v1/code/file`, to the bot only (the same `VAULT_API_TOKEN`; the
service still has no public domain), and `/v1/status` reports
`"code_access": true`. Off, they do not exist. Their limits (what they
may serve, the 5000-note tree, the 2 MiB note) are constants in the
code, not variables, so no deploy can widen them. `never` notes and
everything under `Anchor/` are refused here whatever the bot asks.

**Deploy the vault service before the bot.** With an older vault
service, `/vault code on` says the service's switch is off and sends no
card. The bot's own switches, the token and how you open a window are in
docs/claude-access.md → The code window (CW1).

## Turning it off

Set `VAULT_MODE=off` on the bot. The bot then makes no request to the
vault service at all. The vault service can keep running or be
stopped; nothing depends on it.
