# Echo — Recall, memory confirmation and skills

Version: 2026-12-04 · Scope: three small features borrowed, as ideas, from Hermes Agent
(Nous Research): search over past sessions, an approval gate on memory writes, and
procedural memory the agent drafts itself.
Parent docs: `anchor-phase2-plan.md` (memory, proposals), `anchor-phase4-plan.md`
(techniques), `anchor-phase6-plan.md` (idle work) and `docs/decisions.md`. Every earlier
invariant stays in force; where this file names a change to them, it says so.

---

## 0. Goal

Hermes Agent is a general-purpose agent harness: a Telegram gateway, two small memory
files, self-written "skills", cron and a shell. Echo is not becoming that. It takes three
ideas and builds each the Echo way: off by default, every write approved by you, nothing
new in the prompt that you did not adopt, and nothing in the logs but counts.

| Milestone | What you get | Switch |
|---|---|---|
| R1 Recall | `/find <запрос>`: search your own past dialogs and scene summaries | `RECALL_ENABLED` |
| R2 Confirmation | «Спрашивать перед записью»: facts the extractor would auto-write wait for your tap | `MEMORY_CONFIRM_ENABLED` |
| R3 Skills | Echo drafts «Когда …: …» recipes from your weeks; you adopt, edit or drop them | `SKILLS_ENABLED` (needs `IDLE_ENABLED`) |

Build order: **R1 → R2 → R3**. They are independent; the order is smallest first.

## 1. Out of scope (do not build)

- Tool calling in the chat turn, a shell, code execution, or any agent loop. The chat model
  keeps receiving strings only.
- Recall results in the prompt. `docs/decisions.md` (the knowledge-chunk retrieval entry)
  rejected FTS ranking for prompt injection at precision < 0.95; R1 does not reopen that.
- Search for the connectors. Claude, Grok and the web panels get no new tool or scope.
- Embeddings or pgvector. Same condition as before: only with a locally run model, under
  its own plan.
- Automatic adoption of any skill, at any confidence.
- Memory files in Hermes's format (`MEMORY.md`/`USER.md`). The vault's `Anchor/Memory/`
  rendering stays as it is.

---

## 2. R1 — Recall

### 2.1 Schema

One migration:

- `message.tsv`: `tsvector GENERATED ALWAYS AS (to_tsvector('russian', content)) STORED`,
  with a GIN index `ix_message_tsv`.
- `scene.tsv`: the same over `coalesce(summary, '')`, with `ix_scene_tsv`.

This is the pattern of `_NoteChunk.tsv` (`app/db/models.py`) and its query in
`app/vault/_chunks.py`. Adding a stored generated column rewrites `message` once; at a
single user's volume that is seconds.

### 2.2 Search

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

### 2.3 Surface

- `/find <запрос>` in Telegram. A bare `/find` explains itself in one line.
- `/menu` → «🧠 Память» gains ✏️ «Найти в прошлом» (the menu-prompt pattern in
  `app/core/menu_prompt.py`: the next message is the query, not chat).
- **Telegram only.** The web chat neither shows nor runs it, like `/export`.
- Nothing is stored about a search. The log line is `recall hits=<n> ms=<t>`; the query
  never reaches `app/log.py`.

### 2.4 Privacy

No new table. Retention (`MESSAGE_RETENTION_DAYS`) and `/delete` remove index entries with
their rows. `docs/privacy.md` gains one line: the database keeps a search index of message
text, built from what it already stores.

---

## 3. R2 — Memory confirmation

### 3.1 The switch

`MEMORY_CONFIRM_ENABLED` shows a toggle in `/menu` → «🧠 Память»:
«Спрашивать перед записью: выкл/вкл». The value lives in user state and defaults to off,
which is today's behaviour. `/export` includes it; `/delete` resets it.

### 3.2 What changes

With the toggle on, `app/core/extract.py:_apply` stops auto-writing. Each fact that would
have been written (identity, preference or event, `confidence >= MEMORY_AUTOWRITE_MIN_CONF`,
past the secret check and the per-turn cap) becomes a row in a new table instead:

```
memory_candidate(id, kind, text ≤ 300, confidence, scene_id, state, created_at, decided_at)
state ∈ pending | accepted | rejected | expired
```

Rules keep going through proposals, unchanged. `/remember` is your own write and is never
held back.

### 3.3 The card

- At most one card a day, sent after a scene closes, under the outbound gate, quiet hours,
  pause and `/quiet`. A card held back waits for the next allowed moment; it is not resent.
- «Я бы запомнил:» and a numbered list, with a row `N · ✓` / `N · ✖` per item and a last
  row «Все» / «Ничего».
- `✓` writes through the existing path in `app/core/memory.py` (dedupe, supersede), with
  `source='extractor'`. The card re-renders in place; a decided item shows ✓ or ✖.
- Candidates expire after `MEMORY_CANDIDATE_TTL_DAYS` (3). A replayed or stale tap answers
  «Устарело.», as proposals do. At most `MEMORY_CANDIDATE_MAX` (10) pending at once; past
  that, the oldest expires.

### 3.4 Data

`memory_candidate` goes into `PURGED_TABLES` (`app/core/purge.py`), into `/export`
(`app/core/export.py`) and into `docs/privacy.md` (kept until decided, then 30 days).

---

## 4. R3 — Skills

### 4.1 What a skill is

A skill is a `technique` memory with `source='skill'`: one line, «Когда <ситуация>: <что
помогает>», at most 300 characters. Retrieval (`retrieve_techniques` in
`app/core/memory.py`), the prompt block «Приёмы (одобрены тобой)» and its cap
(`RESEARCH_TECHNIQUES_IN_PROMPT`) are reused unchanged. An adopted research card and an
adopted skill are the same kind of thing: a method you chose. **Nothing reaches the prompt
until you adopt it.**

### 4.2 Drafting: the `skill_draft` idle kind

- At most once a week (`KIND_DAILY_MAX` 1 plus a 7-day rule in `KIND_RULES`), and only when
  at least 3 scenes closed with a summary since the last run.
- Input: the closed scenes' summaries and the notebook's active `observation` entries from
  the last 7 days, plus the active techniques' text, so it can avoid repeats. **No raw
  messages.**
- One call to the checks model, with a strict JSON schema: at most 2 candidates, each
  `{situation, method, evidence_scene_ids}`. `validate` re-checks every field: lengths, that
  the ids are in the input, and that the joined text is ≤ 300 characters.
- Every candidate passes `app/core/screen.py` and `redact.find_secret`. Against active
  techniques, `similarity > 0.6` is a duplicate and is dropped; `0.4 < similarity ≤ 0.6` to
  a `source='skill'` row makes it a **patch** of that row (§4.4).
- It follows the full idle-kind checklist: `KINDS`, a migration widening
  `ck_idle_run_kind`, `PRIORITY`, `KIND_DAILY_MAX`, `KIND_RULES`, a `run_idle` branch whose
  `summary` holds counts only, a `/digest` line, and `tests/test_idle_isolation.py`.
  `IDLE_JOB_USD_CAP` applies. It writes no memory, so there is nothing to undo; its drafts
  are its only output.

### 4.3 Table and card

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

### 4.4 Patches: skills that improve

This is the Hermes "skill patch", made reversible. A patch card reads «Уточнить приём:
было «…» → стало «…»?». Adopting it writes the new row and supersedes the old one through
the existing chain, so `/forget` removes the whole history and the old text stays readable
until then.

### 4.5 Seeing and removing

- `/skills` lists active skills with a ✖ per row (the existing forget path), plus the
  pending drafts. It is also reachable from `/menu` → «🧠 Память».
- `SKILLS_MAX_ACTIVE` (12). At the cap, a new draft is still proposed, but its card says
  which skill (the least used) would be retired on adopt.

### 4.6 Data

`skill_draft` goes into `PURGED_TABLES`, `/export` and `docs/privacy.md`. In the vault,
techniques already render to `Anchor/Memory/`, and `source='skill'` rows follow with no
change.

### 4.7 Eval

One new non-blocking case in `eval/cases/`: with an adopted skill in the prompt, the reply
uses it when the situation fits and does not force it when it doesn't.

---

## 5. Cross-cutting

- `docs/decisions.md` gains three entries: why recall stays out of the prompt and the
  connectors; why confirmation is a batched daily card and not a card per fact; why skills
  are `technique` rows and not a new kind.
- README: rows in the Status table and the Commands table (`/find`, `/skills`).
- Config: every new number is clamped in `app/config.py`, as the existing ones are.

## 6. Tests

`uv run pytest` against the local Postgres (`scripts/setup-postgres.sh`):

- `tests/test_recall.py`: Russian stemming finds inflected forms; `ooc`, `system` and
  `outbound` rows are excluded; scene summaries are found; a deleted message is not found;
  the query is absent from captured logs; `/find` is refused from the web chat; the switch
  off means no command.
- `tests/test_memory_confirm.py`: toggle on means `_apply` writes no `memory` row; ✓, ✖,
  «Все» and «Ничего»; expiry; the pending cap; replay answers «Устарело.»; the card respects
  quiet hours; `/remember` is unaffected.
- `tests/test_skill_draft.py` with `FakeLLMProvider`: schema validation; screen and secret
  rejections; duplicate drop; a patch supersedes; adopt writes `technique`/`skill`; edit
  re-screens; a declined text is not re-proposed; caps; expiry; the gate's 7-day rule.
- These must still pass with the new tables and kind: `tests/test_delete.py`,
  `tests/test_export.py`, `tests/test_idle_isolation.py`, `tests/test_extract.py`.
- `python -m eval.run --case <new>` once, by hand (it costs money). The blocking cases stay
  green.
