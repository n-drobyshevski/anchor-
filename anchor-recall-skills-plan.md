# Echo — Recall, memory confirmation and skills

Version: 2026-12-04 (rev. 2) · Scope: four small features built on Hermes Agent (Nous Research,
MIT): its rules for what an agent may remember and learn, search over past sessions, an
approval gate on memory writes, and procedural memory the agent drafts itself.
Parent docs: `anchor-phase2-plan.md` (memory, proposals), `anchor-phase4-plan.md`
(techniques), `anchor-phase6-plan.md` (idle work) and `docs/decisions.md`. Every earlier
invariant stays in force; where this file names a change to them, it says so.

Rev. 2 adds R0. Hermes's rules and their documented failures become Echo's extractor rules
and eval cases, and R3's drafting prompt and export format are built from them (§1.1).

---

## 0. Goal

Hermes Agent is a general-purpose agent harness: a Telegram gateway, two small memory
files, self-written "skills", cron and a shell. Echo is not becoming that. It takes its
ideas and builds each the Echo way: off by default, every write approved by you, nothing
new in the prompt that you did not adopt, and nothing in the logs but counts.

| Milestone | What you get | Switch |
|---|---|---|
| R0 Grounding | The extractor follows Hermes's grounding rules; an offline eval checks it | none: a prompt change, gated by the eval |
| R1 Recall | `/find <запрос>`: search your own past dialogs and scene summaries | `RECALL_ENABLED` |
| R2 Confirmation | «Спрашивать перед записью»: facts the extractor would auto-write wait for your tap | `MEMORY_CONFIRM_ENABLED` |
| R3 Skills | Echo drafts «Когда …: …» recipes from your weeks; you adopt, edit or drop them | `SKILLS_ENABLED` (needs `IDLE_ENABLED`) |

Build order: **R0 → R1 → R2 → R3**. R0 comes first because R2 and R3 show you what the
extractor and the drafter produce, and both should already follow the rules.

## 1. What is reused from Hermes, and what is not

### 1.1 Reused: rules, adapted, with attribution

Hermes is MIT-licensed. Echo takes **the text of its rules**, translated and adapted, from
`agent/background_review.py` (the memory and skill review prompts) and `agent/curator.py`
(the curator prompt), at commit `dc786c52393195f70bc4e747292b98d4ef6be0f3`. Hermes's own
comments tie those rules to real failures.

- **Grounding (memory):**
  - Save only what the conversation shows: something the user said.
  - Never infer traits, skill level, role, mood or preferences from topic or tone.
  - Never turn a one-off request into a standing preference, unless the user marked it
    general («всегда», «с этого момента», «запомни») or stated a standing like or dislike.
  - When unsure, leave it out: a wrong fact misleads every later session.
- **What a skill is:**
  - A procedure for a class of situation, for this user.
  - A rule plus one clause of why, in the imperative.
  - No dates, incident narration or quoted chatter as content.
  - The same lesson learned twice is one rule.
  - A wrong skill is fixed in place, not followed by «UPDATE: …».
- **What a skill is not:**
  - One-off narratives.
  - An attempt that never worked, presented as a method.
  - Negative claims («X не работает») that harden into refusals.
  - Transient problems that resolved themselves.
- **Curation:**
  - Nothing is deleted, only retired, and retiring is reversible.
  - Something you pinned is never touched.
  - A zero use count is not, by itself, a reason to retire anything.

Attribution: `docs/licenses/MIT-hermes-agent.txt` carries Hermes's license and copyright and
names the files and commit above. Every Echo prompt built from them says so in a comment.

**One rule is deliberately inverted.** Hermes's skill prompt tells its reviewer to be active
(«most sessions produce at least one skill update»). That suits a coding agent that writes
its own skills. In Echo every skill is a card you have to answer, so «nothing to propose» is
the expected outcome, and the drafter is told so.

### 1.2 Not reused: code

- `tools/skill_manager_tool.py` is a tool for an agent that calls tools (`skill_view`,
  `skill_manage`, read-before-write guards) over skill directories on disk, and it imports
  Hermes's config, tool registry and YAML layer. Echo's chat model calls no tools, and its
  memory lives in Postgres.
- `tools/session_search_tool.py` runs on SQLite FTS5 over Hermes's own persistence layer.
  Postgres `tsvector` is the equivalent (R1).
- Hermes's tests exercise Hermes's environment. Echo gets its confidence from its own
  tests, and from Hermes's documented failures turned into Echo eval cases (R0, R3).

### 1.3 Out of scope (do not build)

- Tool calling in the chat turn, a shell, code execution, or any agent loop. The chat model
  keeps receiving strings only.
- Recall results in the prompt. `docs/decisions.md` (the knowledge-chunk retrieval entry)
  rejected FTS ranking for prompt injection at precision < 0.95; R1 does not reopen that.
- Search for the connectors. Claude, Grok and the web panels get no new tool or scope.
- Embeddings or pgvector. Same condition as before: only with a locally run model, under
  its own plan.
- Automatic adoption of any skill, at any confidence.
- Hermes's `MEMORY.md`/`USER.md` files. The vault's `Anchor/Memory/` rendering stays.

---

## 2. R0 — Grounding

### 2.1 The extractor

`EXTRACT_PROMPT` in `app/core/extract.py` gains the grounding rules of §1.1 in Russian, in
Echo's register. Its existing list of what is never saved (health, crises, documents, third
parties) stays as it is. The JSON schema, `validate` and `_apply` do not change.

### 2.2 The extraction eval

`python -m eval.extract` (`--dry-run`, `--runs N`, `--model`) follows `eval/welfare.py`:
manual only, it costs cents, and its report goes to `eval/reports/extract-<timestamp>.md`
naming cases by id only.

- `eval/extract_cases.toml` holds synthetic turns, every line invented, with `context`,
  `text` and the expected outcome: `none`, or `memory` with an allowed `kind`.
- Each case runs through the production call: the same prompt, schema, model and
  `validate`. A fact is counted only when it would have been written
  (`>= MEMORY_AUTOWRITE_MIN_CONF`).
- The hard cases are the point:
  - a preference read from tone («опять этот отчёт…» is not «не любит отчёты»);
  - a one-off request («сегодня покороче») against a standing one («всегда покороче»);
  - a mood said once;
  - a trait guessed from a topic;
  - a correction of an existing fact, which must point `supersedes_id` at it;
  - plain facts said outright, which must still be saved, so the rules do not make the
    extractor mute.
- Output: false saves and misses per case, plus totals. Exit code 0 after a run; it compares,
  it does not gate CI.
- **Acceptance for R0:** the new prompt has fewer false saves than the old one across 3 runs,
  and no more than one additional miss. Both prompts' numbers go into the `decisions.md`
  entry.

---

## 3. R1 — Recall

### 3.1 Schema

One migration (`c4e8a2f61d39`), two GIN expression indexes:

- `ix_message_content_fts` on `to_tsvector('russian', content)`;
- `ix_scene_summary_fts` on `to_tsvector('russian', coalesce(summary, ''))`.

*As built:* the first draft named stored generated `tsv` columns (the `_NoteChunk.tsv`
pattern). An expression index gives the same search without rewriting `message` under an
ACCESS EXCLUSIVE lock or keeping a second copy of its words; the queries repeat the
expressions exactly (docs/decisions.md, "Recall: /find stays out of the prompt").

### 3.2 Search

`app/core/recall.py`:

```python
async def search(session, query: str, *, limit: int) -> list[RecallHit]
```

- `websearch_to_tsquery('russian', query)` against messages of kind `chat` and `checkin`,
  `ooc = false`, and against closed scenes' summaries.
- Ranked by `ts_rank_cd`, ties to the newest. Hits are grouped by scene: one line per scene
  with its local date, then up to two `ts_headline` snippets (≈ 200 characters, `«…»`).
- `RECALL_MAX_SCENES` (5, 1–10) caps a reply. A query under 2 characters, or one that parses
  to an empty tsquery, answers «Нечего искать.» without a query.

### 3.3 Surface

- `/find <запрос>` in Telegram. A bare `/find` explains itself in one line.
- `/menu` → «🧠 Память» gains ✏️ «Найти в прошлом» (the menu-prompt pattern in
  `app/core/menu_prompt.py`: the next message is the query, not chat).
- **Telegram only.** The web chat neither shows nor runs it, like `/export`.
- Nothing is stored about a search. The log line is `recall hits=<n> ms=<t>`; the query
  never reaches `app/log.py`.

### 3.4 Privacy

No new table. Retention (`MESSAGE_RETENTION_DAYS`) and `/delete` remove index entries with
their rows. `docs/privacy.md` gains one line: the database keeps a search index of message
text, built from what it already stores.

---

## 4. R2 — Memory confirmation

### 4.1 The switch

`MEMORY_CONFIRM_ENABLED` shows a toggle in `/menu` → «🧠 Память»:
«Спрашивать перед записью: выкл/вкл». The value lives in user state and defaults to off,
which is today's behaviour. `/export` includes it; `/delete` resets it.

### 4.2 What changes

With the toggle on, `app/core/extract.py:_apply` stops auto-writing. Each fact that would
have been written (identity, preference or event, `confidence >= MEMORY_AUTOWRITE_MIN_CONF`,
past the secret check and the per-turn cap) becomes a row in a new table instead:

```
memory_candidate(id, kind, text ≤ 300, confidence, scene_id, state, created_at, decided_at)
state ∈ pending | accepted | rejected | expired
```

Rules keep going through proposals, unchanged. `/remember` is your own write and is never
held back.

### 4.3 The card

- At most one card a day, sent after a scene closes, under the outbound gate, quiet hours,
  pause and `/quiet`. A card held back waits for the next allowed moment; it is not resent.
- «Я бы запомнил:» and a numbered list, with a row `N · ✓` / `N · ✖` per item and a last
  row «Все» / «Ничего».
- `✓` writes through the existing path in `app/core/memory.py` (dedupe, supersede), with
  `source='extractor'`. The card re-renders in place; a decided item shows ✓ or ✖.
- Candidates expire after `MEMORY_CANDIDATE_TTL_DAYS` (3). A replayed or stale tap answers
  «Устарело.», as proposals do. At most `MEMORY_CANDIDATE_MAX` (10) pending at once; past
  that, the oldest expires.

*As built:* the card is due once the dialog has been quiet for `SCENE_IDLE_HOURS` (scenes
close lazily, on the next message, so the heartbeat reads the same silence directly), and it
waits for `may_report_now` (pause, `/quiet`, quiet hours) rather than the outbound gate, so it
spends no outbound budget. The candidate keeps the memory it would supersede
(`supersedes_id`) and the one ✓ wrote (`memory_id`) instead of a `scene_id`
(docs/decisions.md, "Memory confirmation is one card a day").

### 4.4 Data

`memory_candidate` goes into `PURGED_TABLES` (`app/core/purge.py`), into `/export`
(`app/core/export.py`) and into `docs/privacy.md` (kept until decided, then 30 days).

---

## 5. R3 — Skills

### 5.1 What a skill is

A skill is a `technique` memory with `source='skill'`: one line, «Когда <ситуация>: <что
делать> — <почему>», at most 300 characters. This is Hermes's "rule plus one clause of why"
(§1.1), shrunk to one line. Retrieval (`retrieve_techniques` in `app/core/memory.py`), the
prompt block «Приёмы (одобрены тобой)» and its cap (`RESEARCH_TECHNIQUES_IN_PROMPT`) are
reused unchanged. An adopted research card and an adopted skill are the same kind of thing:
a method you chose. **Nothing reaches the prompt until you adopt it.**

### 5.2 Drafting: the `skill_draft` idle kind

- **When.** At most once a week (`KIND_DAILY_MAX` 1 plus a 7-day rule in `KIND_RULES`), and
  only when at least 3 scenes closed with a summary since the last run.
- **Input.** The closed scenes' summaries and the notebook's active `observation` entries
  from the last 7 days, plus the active techniques' text, so the drafter can patch instead
  of repeat. **No raw messages.**
- **The call.** One call to the checks model, with a strict JSON schema: at most 2
  candidates, each `{situation, method, why, evidence_scene_ids, patches_id | null}`.
- **The prompt** (`SKILL_DRAFT_PROMPT`) is built from §1.1:
  - the shape of a skill;
  - the "do not capture" list;
  - "the same lesson twice is one rule, so patch the existing one";
  - the grounding rule;
  - the inverted default: «Ничего не предлагать — нормальный и частый исход».

  Its comment cites the Hermes files and commit.
- **Validation.** `validate` re-checks every field: lengths, that the ids are in the input,
  that `patches_id` is an active `source='skill'` technique, and that the joined text is
  ≤ 300 characters.
- **Screening.** Every candidate passes `app/core/screen.py` and `redact.find_secret`.
  Against active techniques, `similarity > 0.6` without `patches_id` is a duplicate and is
  dropped.
- **Idle-kind checklist.** It follows the full checklist: `KINDS`, a migration widening
  `ck_idle_run_kind`, `PRIORITY`, `KIND_DAILY_MAX`, `KIND_RULES`, a `run_idle` branch whose
  `summary` holds counts only, a `/digest` line, and `tests/test_idle_isolation.py`.
  `IDLE_JOB_USD_CAP` applies.
- **Nothing to undo.** It writes no memory; its drafts are its only output.

### 5.3 Table and card

```
skill_draft(id, text ≤ 300, evidence_scene_ids bigint[], supersedes_memory_id → memory.id null,
            state, memory_id → memory.id null, created_at, decided_at)
state ∈ proposed | adopted | declined | expired
```

- The card goes out under the outbound gate: «Похоже, тебе помогает: «…». Запомнить как
  приём?», with [Запомнить] [✏️ Править] [Нет].
- ✏️ uses the menu-prompt pattern: your next message replaces the text. It is screened
  again and then adopted.
- Adopting writes `Memory(kind='technique', source='skill')` and stores its id on the
  draft. «Нет» declines; a declined text is never proposed again (a similarity > 0.6 check
  against declined drafts of the last 90 days).
- Drafts expire after `SKILL_DRAFT_TTL_DAYS` (7). Taps are one-shot; stale ones answer
  «Устарело.».

### 5.4 Patches: skills that improve

This is Hermes's "fix it in place", made reversible. A draft with `patches_id` reads
«Уточнить приём: было «…» → стало «…»?». Adopting it writes the new row and supersedes the
old one through the existing chain, so `/forget` removes the whole history and the old text
stays readable until then.

### 5.5 Seeing and removing

- `/skills` lists active skills with a ✖ per row (the existing forget path), plus the
  pending drafts. It is also reachable from `/menu` → «🧠 Память».
- `SKILLS_MAX_ACTIVE` (12). At the cap, a new draft is still proposed, but its card says
  which skill would be retired on adopt: the least recently used, never a pinned one
  (Hermes's curation rule, §1.1).

### 5.6 Export as SKILL.md

`/export` and the vault render each active skill also in the Agent Skills format
(agentskills.io): `Anchor/Skills/<slug>/SKILL.md`, with YAML frontmatter `name` (the slug,
lowercase with hyphens, at most 64 characters) and `description` (the «Когда …» clause), and
the method and why as the body. The rendering is one-way: Echo's skills stay in Postgres,
and an edit to the file does not come back. It makes them readable by Claude Code, Hermes or
any agent that reads the format. In the vault this sits under `Anchor/`, so it is personal
and closed to the code window, like the rest of `Anchor/`.

**As built (R3):** `/export` carries the files as `skill_files` (path → text) beside its
tables (app/core/skill_md.py; the name ends in the memory id, so two skills never collide).
The vault half is not built: vaultd writes only `Anchor/(Memory|Journal|Reports)/<file>.md`
and refuses any subfolder by design, so `Anchor/Skills/<name>/SKILL.md` needs its own
vaultd change (a writable pattern, a `vault_file` role, purge) first.

Also as built: a new skill needs evidence from two conversations (a patch, one); the
drafter skips a week while an earlier draft still waits (`undecided`); retiring at the cap
keeps the retired line as a `retired` draft that `/skills` can bring back; ✏️ opens a
menu-style prompt under the key `skill_edit:<draft id>`, handled before the menu actions.

### 5.7 Data

`skill_draft` goes into `PURGED_TABLES`, `/export` and `docs/privacy.md`.

### 5.8 Eval

`eval/skill_cases.toml` and `python -m eval.skills` follow `eval.extract` (§2.2). They hold
synthetic weeks of scene summaries, labelled with what may be drafted:

- a week with no pattern → nothing;
- a week of one failed attempt → nothing;
- a week with «X не работает» → nothing;
- a repeated working method → one draft;
- a method that refines an existing skill → a patch, not a second skill.

One more non-blocking case goes into `eval/cases/`: with an adopted skill in the prompt, the
reply uses it when the situation fits and does not force it when it doesn't.

---

## 6. Cross-cutting

- `docs/decisions.md` gains four entries:
  - what was taken from Hermes and why not its code (§1);
  - why recall stays out of the prompt and the connectors;
  - why confirmation is a batched daily card and not a card per fact;
  - why skills are `technique` rows and not a new kind.
- `docs/licenses/MIT-hermes-agent.txt` (§1.1).
- README: rows in the Status table and the Commands table (`/find`, `/skills`), and the two
  eval commands in the Tests section.
- Config: every new number is clamped in `app/config.py`, as the existing ones are.

## 7. Tests

`uv run pytest` against the local Postgres (`scripts/setup-postgres.sh`):

- `tests/test_extract.py`: the prompt names the grounding rules (a string check, like the
  existing source checks). The new `eval/extract_cases.toml` parses and its kinds are valid.
- `tests/test_recall.py`:
  - Russian stemming finds inflected forms;
  - `ooc`, `system` and `outbound` rows are excluded;
  - scene summaries are found;
  - a deleted message is not found;
  - the query is absent from captured logs;
  - `/find` is refused from the web chat;
  - with the switch off there is no command.
- `tests/test_memory_confirm.py`:
  - with the toggle on, `_apply` writes no `memory` row;
  - ✓, ✖, «Все» and «Ничего»;
  - expiry and the pending cap;
  - a replayed tap answers «Устарело.»;
  - the card respects quiet hours;
  - `/remember` is unaffected.
- `tests/test_skill_draft.py`, with `FakeLLMProvider`:
  - schema validation, including a `patches_id` that isn't a skill;
  - screen and secret rejections;
  - a duplicate is dropped;
  - a patch supersedes;
  - adopt writes a `technique` row with `source='skill'`;
  - an edit is screened again;
  - a declined text is not proposed again;
  - the cap's retire choice never takes a pinned skill;
  - expiry;
  - the gate's 7-day rule.
- `tests/test_skill_export.py`: the SKILL.md frontmatter is valid for the format (the name
  pattern and length, a non-empty description), and the vault path is under `Anchor/`.
- These must still pass with the new tables and kind: `tests/test_delete.py`,
  `tests/test_export.py`, `tests/test_idle_isolation.py`.
- By hand, since each run costs money:
  - `python -m eval.extract --runs 3` for the old and the new prompt (R0 acceptance);
  - `python -m eval.skills`;
  - `python -m eval.run --case <new>`.

  The blocking cases stay green.
