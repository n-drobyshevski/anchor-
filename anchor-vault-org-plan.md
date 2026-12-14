# Echo, catching up with the vault's new organisation (plan)

Version 2026-12-11 (rev. 1) · Scope covers making Echo aware of how the knowledge vault is now organised, meaning domains, typed links, the link grammar and the raw Videos layer.
Parent docs are `anchor-lens-plan.md` (L2 to L4), `anchor-claude-write-plan.md` (W2, rev. 3) and `anchor-phase8e-plan.md` §3 and §7. For this feature **this file wins**. Every earlier invariant stays in force and nothing here loosens one (caps, the knowledge boundary, CAS, undo, content checks, the `anchor_lens` role).

Milestones are **V1 to V4** (§9). Each is shippable on its own, in that order.

Claude Code must not read the vault to learn the rules (CLAUDE.md). Everything it needs about the organisation is in §1 of this file.

---

## 0. Goal

The user reorganised the vault by hand. Echo still sees the old shape, so today

- typed links written as properties (`author`, `extends`, `opposes`, `answers`) are invisible to `note_link`, `lens.graph()` and the garden, which then reports false orphans and «люди без понятий»;
- the `domain` property exists on about 200 notes but never reaches the bot;
- the garden proposes links and new notes against rules the vault now follows;
- Claude's write tools accept notes that break those rules and, when they refuse one for a rule, say only «Запись отклонена.»;
- changing one property means rewriting the whole note, which the caps make impractical in bulk;
- raw video transcripts compete with the notes made from them in `search_library`.

After this plan Echo reads the organisation, follows it when it proposes or writes, and tells Claude which rule a refused write broke.

---

## 1. The organisation (the rules this plan encodes)

### 1.1 Folders

| Folder | Class today | Role |
|---|---|---|
| `Library/Resources` | knowledge | hubs (`moc`), courses and their parts (`notes`, `course`), `resource`, `catalog`, the Vault Policy note |
| `Library/Concepts` | lens (inside knowledge) | one note per concept |
| `Library/People` | lens, person | one note per person |
| `Videos` | knowledge | raw layer, transcripts the user saved. Source material, not library notes |
| `Echo/Inbox` | Echo's own | Echo's research and drafts until the user files them |

### 1.2 Domains

Every note under `Library/` except hubs, catalogs and the Vault Policy note carries

```yaml
domain: philosophy        # exactly one, required
domain2: mind             # optional, one value, a string and never a list
```

The six values are `philosophy`, `mind`, `technics`, `politics`, `art`, `religion`. `domain2` is a plain string on purpose, because Obsidian search matches a list value at any position.

### 1.3 Note types (tags)

`moc` hub, `resource`, `notes` plus `course` for a course part, `concept`, `person`, `bridge` (a note whose job is joining two clusters), `catalog`.

### 1.4 Link grammar

- A note links to 3 to 6 notes in its own cluster, each link inside a sentence that says why.
- At most 2 links leave the cluster or domain. They sit in a section headed `## Мостики`.
- Concepts never link upward to a hub or a course part. Parts link down to concepts.
- A person is linked on first mention only.
- Typed relations are properties holding wikilinks, single or a list.

```yaml
author: "[[Peter Wolfendale]]"
extends: "[[Free Energy Principle]]"
opposes: ["[[Enactivism]]"]
answers: "[[Dark Room Problem]]"
```

- No «Связи» footer that lists links without context.

### 1.5 When a note may exist

- A concept note only if the concept is central to a source or turns up in a second source.
- A person note only if the person authors a concept in the vault or is a side in a debate.

---

## 2. Out of scope (do not build)

- Anything about colours, Extended Graph or `.obsidian/` config.
- Rewriting or retagging existing notes. The user already did that.
- A new note class or a change to how classes are decided.
- Loosening any cap, any refusal, or the rule that refusal texts carry no path and no content.
- Reading the vault from Claude Code beyond what CLAUDE.md already allows.
- Enforcing the 3 to 6 or the «Мостики» counts on writes. They are guidance for prompts only (§6.1). Only `domain` is enforced (§6.2).

---

## 3. V1, typed edges and domains in the graph (vaultd)

### 3.1 Typed edges from properties

`vaultd/vaultd/graph.py` reads links from the body only and leaves frontmatter out on purpose, because the lens body never holds it. Keep that rule for the body, and add a second, narrow source.

- Read exactly four property keys, `author`, `extends`, `opposes` and `answers`, through `frontmatter.load` after the class check has passed. The value is a string or a list of strings, and each string is parsed by `links.py` (the one wikilink parser). Anything else is ignored silently.
- Resolve targets with the same resolver as body links. The three shapes stay the same (visible note, unresolved text, `outside: true` with nothing else).
- Each edge carries `type` (`link` for a body link, else the property key).
- Dedup on `(src, dst, type)`. A body link and an `author` property to the same note are two edges.
- Same exclusions as today (attachments, self-links, heading-only links).
- `rename_note` already scans the whole file, so it rewrites these properties too. Add a test that proves it.

### 3.2 Domain in node metadata

`frontmatter.note_meta` returns `domain` and `domain2` besides `aliases`, `tags` and `summary`. Each value is accepted only if it is one of the six (§1.2) after strip and lowercase, otherwise it is `None`. A list in `domain2` reads as `None`, never as its first item.

### 3.3 Bot side

- Migration on `note_link` adds `type text not null default 'link'` with a check on the five values, and makes the dedup key include it. First verify what unique constraint exists today (§11).
- `vault_file`, or wherever node meta for knowledge and lens notes is stored, gains `domain` and `domain2`, nullable.
- The sync pass stores both from the graph response.
- `lens.graph()` returns `type` for each edge and `lens.notes()` returns `domain` and `domain2`. This needs a new migration replacing the two functions. Both are still lens-only and logged in `lens_read` as today.

---

## 4. V2, the garden follows the rules

Files are `app/core/lens_graph.py` and `app/core/idle/lens_garden.py`.

- **Typed edges count.** Orphans, dead ends, «люди без понятий» and «понятия без людей» count every edge type. An `author` edge from a concept to a person is what «has a person» means.
- **Domain in the input.** Each note in the garden JSON carries `domain` and `domain2`. Each cluster carries its dominant domain.
- **Prompt rules** to add to `GARDEN_PROMPT`.
  - `missing_note` needs at least 2 source notes (§1.5). Set `note_ids` to 2 to 5 in the prompt, and drop a proposal with fewer than 2 in code, logged as a count.
  - `link` never goes from a concept to a hub or a course part. Hubs are not lens notes, so this is mostly a guard, so state it anyway.
  - A `link` between notes of different domains is proposed only if neither note already has 2 cross-domain links, and its `detail` says it belongs in «Мостики».
  - `bridge` prefers cluster pairs whose dominant domains differ.
- **Tension** keeps working as now. An existing `opposes` edge between A and B means a `tension` on A and B is already written down, so do not propose it.

---

## 5. V3a, a property patch for Claude (`set_properties`)

A new write tool so one property change is not a whole-body rewrite.

- vaultd route `PATCH /v1/knowledge/note/properties` with `path`, `base_hash` and `set` (key to value, or `null` to remove the key).
- Allowed keys are `domain`, `domain2`, `tags`, `aliases`, `summary`, `author`, `extends`, `opposes` and `answers`. Never `anchor`, never `anchor_edited_by` or `anchor_edited_at` (those stay vaultd's). Any other key is refused.
- Values are a string or a list of strings, each at most 300 characters, at most 20 items.
- vaultd rewrites only the frontmatter block. The body bytes after it stay identical, and the test checks this byte for byte. Key order is kept, new keys go after `tags:` if present, else at the end.
- Same CAS, provenance, pre-image and undo as `update_note`. It counts as one file in the changeset, and its bytes are the size of the new frontmatter block, not the whole note.
- The same content checks run on the new values (injection and secrets).
- The MCP tool `set_properties` mirrors the route. Its description says to use it instead of `update_note` when only properties change.

---

## 6. V3b, the write path knows the rules

### 6.1 Instructions and tool descriptions

In `app/web/mcp_claude.py` append to `INSTRUCTIONS`, and in `app/web/mcp_core.py` extend the `create_note` and `update_note` descriptions, with a short version of §1. Keep it under 900 characters in total.

- Notes under `Library/` need `domain` (one of the six) and may have `domain2` as a single string.
- Typed relations go in `author`, `extends`, `opposes` and `answers` as wikilinks.
- 3 to 6 contextual links in the cluster, at most 2 cross-domain links under `## Мостики`, no upward links from concepts, no «Связи» footer.
- A concept note needs a second source or a central role, and a person note needs a concept they author or a debate.
- `Videos` is raw material. Read it, never write there.

### 6.2 One enforced rule, with a readable refusal

In `app/core/note_checks.py` add a check for `create_note`, `update_note` and `set_properties` on a path under `Library/`.

- Refuse when the resulting note has no `domain`, a `domain` outside the six, or a `domain` or `domain2` that is a list.
- Exempt notes tagged `moc` or `catalog`, and the note titled `Vault Policy`.
- Refuse any create or update whose path is under `Videos/`.

These are **rule refusals**, which differ from safety refusals. Their codes are not secret and carry no path and no content, so the tool result may name the rule. Add `RULE_REFUSAL_TEXTS` in `mcp_core.py`, for example

| Code | Text |
|---|---|
| `no_domain` | «Запись отклонена: нужен domain, одно из philosophy, mind, technics, politics, art, religion.» |
| `domain_list` | «Запись отклонена: domain и domain2 пишутся строкой, не списком.» |
| `raw_folder` | «Запись отклонена: Videos только для чтения.» |

Injection, secret, cap, CAS and boundary refusals keep `WRITE_REFUSED_TEXT` exactly as now. A test pins which codes may show their own text.

---

## 7. V4a, Echo's own notes

`app/core/echo_note.py`, both `render` and `render_draft`.

- Add `domain`, the most common `domain` among the lens notes the research is about (ties go to the first in `titles` order, and if none has one, leave the key out). Add `domain2` only if a second domain is clearly present (at least 2 of the notes).
- Add `tags: [resource]`.
- Keep the «Линза: [[...]]» line. `Echo/Inbox` is outside the user's graph filter, so it does no harm there.
- `research_target` and `draft_target` in `app/vault/lens.py` now return the domains alongside the titles, and still return nothing else about knowledge notes.

---

## 8. V4b, raw transcripts leave `search_library`

- New optional list in `Anchor/settings.md`, `search_exclude`, parsed in `vaultd/vaultd/classes.py` like the other folder lists. A folder there must be inside `knowledge_folders`, otherwise the file is invalid, the same rule lens folders follow.
- The manifest marks files under it as `searchable: false`. The bot stores the flag on `vault_file`.
- Those files are still chunked and indexed (so nothing about consent or deletion changes) but `search_library` and `search_library_rows` skip them in the same SQL statement, before `LIMIT`, the way the lexeme floor works today.
- `get_note` by path still works for them.
- The user then adds `search_exclude: [Videos]` to `Anchor/settings.md`. Do not edit the vault.

---

## 9. Milestones

| | Contents | Done when |
|---|---|---|
| **V1** | §3, typed edges, domain meta, migrations, `lens.graph()` and `lens.notes()` | sync stores typed edges and domains, existing tests green |
| **V2** | §4, garden | garden input has domains, the new rules hold in tests |
| **V3** | §5 and §6, `set_properties`, instructions, domain check, rule refusals | Claude can fix a domain with one small write, and a missing domain gets a readable refusal |
| **V4** | §7 and §8, Echo notes, `search_exclude` | Inbox notes carry domain and tags, Videos chunks never reach `search_library` |

---

## 10. Tests (required)

- vaultd graph. Each of the four keys as a string and as a list, unresolved, outside (nothing identifying), attachment ignored, a key outside the four ignored, dedup on `(src, dst, type)`, a body link and a property to the same note give two edges.
- vaultd rename rewrites links inside the four properties.
- `note_meta`. All six domains, uppercase and spaces normalised, an unknown value gives `None`, a list in `domain2` gives `None`.
- Migration up and down for `note_link.type` and the domain columns. `lens.graph()` and `lens.notes()` still log in `lens_read`.
- Lens graph. A concept whose only edge is `author` is not an orphan and its person is not «без понятий».
- Garden. A `missing_note` with 1 source is dropped in code, domains present in the input, an existing `opposes` pair gets no `tension`.
- `set_properties`. Body bytes unchanged, key order kept, forbidden keys refused, CAS mismatch, undo restores the exact pre-image, bytes counted as frontmatter size, injection in a value refused with the generic text.
- Rule refusals. Each code shows its own text. Every other refusal still shows exactly `WRITE_REFUSED_TEXT`, and no refusal text holds a path.
- `echo_note`. Domain by majority, tie by order, omitted when none, `tags: [resource]`.
- `search_exclude`. Invalid when outside knowledge, excluded chunks never returned even when they rank first, the lexeme floor still applies, `get_note` still reads them.

---

## 11. Verify before coding, and report

1. The current unique constraint or dedup on `note_link`, and how the sync pass replaces a file's links.
2. Where node meta (`aliases`, `tags`, `summary`) is stored on the bot side today.
3. How `lens.graph()` and `lens.notes()` are defined now (migration `e4c7a2d9b1f3` and later), so the replacements keep every column and the logging.
4. Whether `frontmatter.load` keeps key order and the exact body bytes, which §5 depends on.
5. That the garden schema and code path can drop a single proposal without failing the run.

Report findings in one short note before V1, and stop if any of them contradicts this plan.

---

## 12. Decisions (settled)

- `domain2` stays a string, never a list.
- Only the domain rule and the Videos read-only rule are enforced on writes. The link counts are prompt guidance.
- Rule refusals may name the rule. Safety refusals stay generic.
- Videos is excluded from search, not demoted, and stays readable by path.
