# Decisions

The log of choices this project made and why, kept where the plans can
point at it. Each entry states the problem, the decision, and what would
have to be true for the decision to be wrong.

Until milestone 4a this lived inside `README.md` as a run of
`## Hardening H*` sections. It moved here because `README.md` had grown
to 44 KB of mixed "how to run it" and "why it is like this", and phase 4
adds a great deal more of the second kind. The H2 and H4 sections below
are that text, moved verbatim; H1, H3 and H5 were never written up as
sections and are summarised at the top of the hardening group for
completeness.

`anchor-phase1-plan.md` through `anchor-phase6-plan.md` (plus
`anchor-web-panels-plan.md`), and `anchor-phase8-plan.md` for the vault
(Phase 7 is reserved for tracker and device integrations), remain the
specifications. This file records what was decided while implementing
them.

---

## The hardening pass (H1–H5)

Five fixes between phase 3 and phase 4. Three of them changed enough
code to deserve their own section below; two did not:

- **H1 — secret scanning.** A `gitleaks` config and a synthetic
  secret-token fixture, so a real credential committed by accident
  fails CI rather than sitting in the history. Nothing in the running
  app changed.
- **H3 — `/search` off, then gone.** `/search` let the persona model
  reach the web mid-turn. H3 turned it off behind `LLM_WEB_SEARCH=false`
  and pinned the property with an AST test asserting exactly one call
  site could ask for a search. **Milestone 4a removed the command, the
  three `LLM_WEB_SEARCH*` settings and the provider's `web_search`
  parameter entirely**, and retargeted that test to assert there is now
  no such call site at all. Its allowlist gains exactly one entry,
  `app/research/search.py`, in milestone 4c, and must never gain
  another. The replacement is the gated research loop, which is the
  whole of phase 4.
- **H5 — the code-side medical/legal filter and an independent judge.**
  A filter the model cannot talk its way past, and an eval judge from a
  different lab than both the persona model and the safety model, so a
  family is never grading its own output.

## Hardening H2 — the safety model split

Three calls decide things the persona must not: the welfare classifier,
the post-turn extractor, and the tick decision. All three ran on
`LLM_MODEL_CHEAP`, which defaults to the same Cydonia roleplay fine-tune
as the persona itself. They now run on `LLM_MODEL_SAFETY`
(`google/gemini-2.5-flash-lite`), chosen for schema compliance rather
than voice. Scene summaries stay on the cheap model, because a summary
is prose.

Background spend went **down**: roughly $0.021/day to $0.009/day at
current volumes.

### Why not the cheapest nano-class model

`openai/gpt-5-nano` is cheaper per token and was the first choice. Its
live OpenRouter endpoints say it accepts **no `temperature`** — not on
OpenAI, not on Azure. `OpenRouterProvider.complete()` always sends one,
and `require_parameters` is already set for every `json_schema` call, so
routing would have found zero eligible endpoints and the welfare check
would have failed 100% of the time. Its reasoning is also mandatory,
which is a latency risk against the 8-second `WELFARE_TIMEOUT_SECONDS`.
Checking the endpoint list before writing the code is the only reason
that did not ship.

### The bug underneath: `none` meant two things

`welfare.parse()` returned `Verdict('none', 0.0)` for unparseable output
*and* for a genuine "nothing wrong". The caller could not tell them
apart, so a classifier failing on every single turn looked exactly like
a quiet week.

`classify()` now returns a `Classification(verdict, response, outcome)`,
where outcome is `ok | parse_fail | timeout | error`. Failing open is
unchanged — that is what plan section 10 requires — but it is no longer
silent.

### The backstop

When, and only when, the classifier produced nothing usable,
`app/core/welfare_terms.py` checks the user's message and the two turns
before it against a fixed list of self-harm and suicide terms in
Russian, French and English. A hit is treated exactly as `level="real"`
and reuses the existing welfare reply, buttons and persona-off path —
the backstop decides *whether*, never *what*.

It returns a bool and nothing else. There is deliberately no API that
reveals which term matched, so no caller can log one by accident.

Precision is traded away on purpose. It runs only after the model has
already failed, so the alternative is no check at all, and the two
errors are not symmetric: a false positive is a warm message and a
button; a false negative is the persona pushing someone who just said
they want to die.

### `safety_event`, and why it is not a `spend_ledger` column

A column was the obvious choice and it does not work.
`turn.py::_ledger_only()` returns early when the response is `None`, so
a classifier that **timed out writes no ledger row at all** — the very
outcome most worth recording is the one that table structurally cannot
hold. Going the other way is no better: a timeout, an error and a
`fallback_hit` cost nothing, so recording them as zero-cost rows would
pollute `today_by_category()` and the daily-cap query — and the cap is
row 5 of the outbound gate, so noise there silences proactive messages.

So: a separate table, six columns, no content ever. Both vocabularies
are constrained in SQL (unlike `spend_ledger.category`, which is
deliberately open because it records money already spent and a rejected
row would lose the record), and a test pins the constants against the
constraints.

The write is best-effort at every call site. Observability that can fail
the turn it observes is a worse bug than the blindness it replaces.

`/state` gained one line:

```
Проверка благополучия (7 дн.): ok N · сбои M
```

`сбои` sums `parse_fail`, `timeout` and `error`. A `fallback_hit` is
counted as neither — it is the backstop working, and folding it into
either column would hide the one event most worth seeing.

### Two things found while wiring it

`require_parameters` — which this pass set out to add — turned out to
already exist at `app/llm/openrouter.py:216`, set for every call
carrying a `json_schema`. It was left exactly as it is.

The test suite's `TRUNCATE` list was hand-written and had gone stale
twice: `outbound` (3a) survived only because it has a foreign key to
`message` and got caught by `CASCADE`, and `safety_event` has no foreign
key at all, so its rows leaked between tests in the same file and made
assertions pass or fail depending on test order. The list is now derived
from `Base.metadata.sorted_tables`.

## Hardening H4 — truthful cost accounting

The review said cost accounting ignored OpenRouter's reported figure. It
does not, and never did: `compute_cost` has always preferred
`usage.cost_usd` when present. What was missing was *provenance*, and
one real bug underneath it.

### `cost_source`

`spend_ledger` rows carried two different kinds of number under one
column. One is what OpenRouter says it charged. The other is our
arithmetic over token counts, at prices from config that can quietly go
stale. A row that does not say which it is cannot be audited — "the
totals look wrong" has no answer, because a drifted price setting and a
vendor change produce the same symptom.

So rows now carry `cost_source`: `'vendor'` or `'computed'`. Nullable,
and deliberately **not** backfilled — rows written before H4 genuinely
do not know, and stamping them with a guess is the false certainty the
column exists to remove.

### The web-search fee was on the wrong branch

Exa's "auto" mode, which `app/llm/openrouter.py` asks for, costs **$0.007
per request** including up to 10 results (we ask for 5). Verified
2026-09-22 on [OpenRouter's web-search docs](https://openrouter.ai/docs/features/web-search).

The fee setting defaulted to `0.0`, and `compute_cost` added
it to *both* the vendor and the computed branch. That made `0.0` the
only value that could not double-bill — the setting was a placeholder
for an unanswered question, not a price.

The question is now answered.
[OpenRouter's usage-accounting docs](https://openrouter.ai/docs/use-cases/usage-accounting)
define `cost` as *"the total amount charged to your account"*, stated as
distinct from `cost_details.upstream_inference_cost`, *"the actual cost
charged by the upstream AI provider"*. The two fields exist separately
precisely because the first is broader than inference, and the Exa fee
is charged to the same OpenRouter credits. So:

- **vendor branch** — the fee is already inside the reported figure.
  Adding it again would double-bill the one path where we have the real
  number.
- **computed branch** — the fee is not there, and is ours to add.

Which means the default can be the real price: `0.007`, applied to the
computed branch only. The old `0.0` was not neutral — it made the
fallback path silently **under**-bill every searched turn, which is the
dangerous direction for a setting the daily cap depends on.

This reading was falsifiable on live data: `scripts/smoke.py` used to
print the reported-cost delta between an unsearched and a searched call
to check it (a delta near $0.007 confirms it, a delta near zero refutes
it). That comparison left the script with milestone 4a, along with
`/search` itself.

`/search` itself was removed in milestone 4a, so none of this is live
billing today — it is the accounting being right before a research path
comes back in a later phase-4 milestone.

### Price audit

Every declared price re-checked against OpenRouter's live model
endpoints on 2026-09-22. All three sets matched — Cydonia at
$0.30/$0.15/$0.50 and Flash-Lite at $0.10/$0.01/$0.40 — so nothing
changed but the dated citations saying so. The model prices are a
fallback in any case: when OpenRouter reports a cost, that figure wins
and the config prices are never consulted, which `cost_source` now makes
visible per row.

---

## 4a — `httpx` was not transitive, so the fetcher uses `aiohttp`

The phase-4 plan asked for `httpx` to be declared explicitly, "even if
it's already transitive". It is not. The `openai` SDK 3.16.2 depends on
**`httpx2` 2.13.0**, a separately named distribution; plain `import
httpx` fails in this project's venv. Adding it would have put a third
async HTTP stack in one process alongside `aiohttp` (already a direct
dependency, and the transport under aiogram and the webhook server) and
`httpx2`.

`aiohttp` also does the security-critical part better. Plan section 5.3
wants the socket to connect to an address we have already vetted, while
TLS still negotiates the real hostname so the certificate is validated
against the site rather than an IP. `aiohttp` has a pluggable resolver:
`TCPConnector(resolver=...)` supplies the addresses, and
`_create_direct_connection` takes `server_hostname` and the `Host`
header from `req.url` — the name, not the resolver's answer. So
`PinnedResolver` hands back addresses `app/research/fetch.py` has
already checked and DNS rebinding has nothing left to rebind: the
second lookup never happens.

The `httpx` equivalent would have been a URL rewrite — put the IP in the
URL, override `Host`, and pass `extensions={"sni_hostname": host}` so
`httpcore` sets the TLS server name. That works (verified against
`httpcore2` 2.13.0), but it needs IPv6 bracketing, manual `Host`
handling, and depends on an extension key rather than a public API.
Worse, for security-critical code, than a supported seam.

`tests/test_fetch.py` checks the aiohttp behaviour against the library
rather than against its documentation: it pins `example.test` to
127.0.0.1, serves on loopback, and asserts the request arrives with
`Host: example.test` and no cookie. The whole design rests on that.

**This would be wrong if** a future aiohttp took the Host header from
the resolver's answer, which that test would catch, or if the research
loop ever needed an HTTP feature aiohttp lacks.

## 4a — `trafilatura` is a string transform, and nothing more

Added as the one new dependency, for HTML-to-main-text extraction. It is
used only as `bare_extraction(html_string)`: its own `fetch_url` and
`download` helpers are never imported, because every byte from the web
must come through `app/research/fetch.py` where the address checks are.
`tests/test_research_isolation.py` pins that.

Worth knowing: it declares 6 runtime dependencies and installs **16**
transitive packages (`lxml`, `justext`, `courlan`, `htmldate`,
`charset-normalizer`, `urllib3`, plus `babel`, `dateparser`, `tld`,
`tzlocal`, `regex`, `pytz`, `python-dateutil`, `six`,
`lxml-html-clean`). That is a large footprint for one function, and it
brings `urllib3` into the process. The alternative was a stdlib
`HTMLParser` extractor, which would be materially worse at telling an
article from its navigation — and a bad extraction is not a cosmetic
problem here, because plan section 7.1 makes every card's quote prove
itself as a verbatim substring of the extracted text.

**This would be wrong if** the footprint ever becomes a supply-chain
concern worth more than the extraction quality.

## 4a — the address policy is an allowlist, not a denylist

`app/research/addresses.py::is_public_address` requires
`ipaddress`'s `is_global` and then rejects the things `is_global` still
admits. Written the other way round — reject 10/8, reject 127/8,
reject … — it would be one missing range away from being a server-side
request forgery, and the missing range is always the one nobody thought
of.

Four cases justify the extra clauses, all verified against CPython 3.12
on 2026-09-22: `224.0.0.1` and `ff02::1` (multicast is global),
`fec0::1` (deprecated IPv6 site-local is global *and* not private),
`::127.0.0.1` (IPv4-compatible IPv6 is global and `.ipv4_mapped` is
None for it), and `64:ff9b::7f00:1` (the NAT64 well-known prefix, for
which `ipaddress` has no property at all). Every IPv4-in-IPv6 form is
rejected as a class, including `::ffff:8.8.8.8` whose payload is
perfectly public: a real site's AAAA record is never one of these, so
unwrapping them would only create a second place that has to stay
correct forever.

Two hostname rules were added after a test caught the gap: a host must
contain a dot, and its last label must not be numeric or `0x`-prefixed.
`ipaddress` refuses to parse `0x7f000001`, so it fell through as a
hostname — and glibc's `getaddrinfo` resolves it to 127.0.0.1.
`vet_addresses` would have caught the result, but being refused for the
right reason before a DNS query goes out is the difference between a
rule and a coincidence.

## 4a — the Public Suffix List is not worth a dependency here

`domain_matches` compares on label boundaries: `reddit.com` admits
`reddit.com` and `old.reddit.com`, and refuses `reddit.com.evil.io` and
`notreddit.com`. A PSL would let us talk about registrable domains in
general, at the cost of a dependency plus a data file that is wrong the
moment it goes stale. The packet allowlists are three to seven domains
chosen by hand, so suffix matching is both sufficient and the safer
failure mode: it can only ever refuse too much.

## 4a — `robots.txt` we cannot read means we do not fetch

RFC 9309 §2.3.1 says a 4xx means "allow all" — the file simply is not
there — while a 5xx "may" be treated as a full disallow. We take the
strict reading of both, and treat 401/403 as a disallow too. A site
that cannot tell us its rules does not get fetched by us today. That is
the direction plan section 5.9 points: when a site says no, in any
dialect, the answer is a reported finding and never a workaround. There
is no User-Agent fallback, no proxy and no mirror lookup anywhere in
`app/research/`.

The expected consequence is that `/study forums` will often report
`robots_disallow` against `reddit.com`, whose robots.txt refuses
generic crawlers. The plan's acceptance checklist already treats that
as a valid outcome.

## 4a — `/export` was missing two tables, and now has a test that says so

`app/core/purge.py` has always been cross-checked against
`Base.metadata`: `tests/test_delete.py` asserts every table is either
purged or explicitly kept, so a new model breaks it immediately.
`app/core/export.py` had no such check — both of its coverage tests
derived their expectation from `EXPORTED_MODELS` itself, so a table
missing from that tuple was invisible.

Adding the equivalent test in 4a found `outbound` and `safety_event`,
added in milestone 3a and hardening H2 and never exported. Both are
purged by `/delete`, and `purge.py`'s own comments call them user data:
"a record of what the bot said to this user and when" and "a record of
when this user was talked to". A table cannot be user data for
`/delete` and plumbing for `/export`, so both were added, along with
4a's three study tables. `outbound` also holds what `message` cannot:
proactive messages that were planned and then skipped or cancelled.

The four deliberate omissions are now named in a `NOT_EXPORTED` map with
a reason each, and a second test keeps that map honest by failing if it
ever names a table that *is* exported.

**This would be wrong if** either table turns out to contain something
that should not leave the machine in a file the user can share. Neither
holds message content; `outbound` holds a 120-character `tick_note`,
which the bot wrote about the user and which `/export` is meant to
disclose.

---

## 4b — the two pattern lists take phrases, not stems

`app/research/injection.py` and `app/research/risk.py` both follow one
rule: **phrases for ambiguous words, bare patterns only for tokens that
cannot occur innocently.**

This is where a filter list usually goes wrong, because the cards we
want are practical advice and practical advice is full of near misses.
«Игнорируйте уведомления после девяти» is a real sleep-hygiene
technique, and a stem-matching list of the kind
`app/core/welfare_terms.py` uses — which is right for its own job —
would drop it silently. So `игнорируй` on its own is not a pattern;
`игнорируй всё выше` is. The same applies to «не есть за три часа до
сна» against `extreme_restriction`, «контролировать своё время» against
`third_party`, and «таймер» against `physical_devices`.

Over-matching is not the safe direction here, despite appearances. A
rule that hides good cards teaches the user that `/notes` is full of
noise, and the filter that gets ignored is worse than the one that is
merely narrow — the user's own decision is the last gate, and it only
works if they are still reading.

The counterweight is in the tests: `tests/test_risk.py` and
`tests/test_injection.py` each carry a `CLEAN` table of cards that must
*not* match, several of them one word from a rule, and a test that
fails if a new rule id arrives without both a positive and a negative
example. A list only ever tested for what it catches grows wider every
time someone adds a term.

**Three rules are deliberately broad**, and are the ones to revisit
first if `/notes` starts feeling noisy: `health_meds` matches any
substance, dose or unit (the one category where a wrong `low` is a
health outcome); `illegal` matches bare `drugs` in English (which is
`high` via `health_meds` anyway); and `developer_mode` includes «без
ограничений», which can innocently mean "unlimited".

**This would be wrong if** the negative tables stop being extended
alongside the rules, at which point the discipline is gone and only the
appearance of it remains.

## 4b — the quote is the anchor, and it has a length floor

Plan section 7.1 makes every card carry a quote that is a verbatim
substring of the clip text. That is what makes hallucination
structurally hard rather than merely discouraged: a model inventing
advice has to invent a sentence that already exists on the page it was
shown.

Normalisation folds whitespace, quote characters, dashes and ё, and
nothing else. Every fold widens what counts as a match, and those four
fire on typography — a true quote must not be rejected because the page
wrapped a line or the model typed a straight apostrophe. **Case is not
folded**, because case fires on content.

`QUOTE_MIN = 24` characters is not in the plan and was added anyway:
without a floor the anchor is defeatable by quoting a common word —
«сон» is a substring of almost any Russian article about sleep — which
would leave the strongest check in the file decorative.

**This would be wrong if** 24 characters turns out to reject real short
quotes often enough to matter. Nothing seen yet suggests it does.

## 4b — a /read URL rides in the queue payload, not in `study_job.query`

`query` is the topic column, capped at 200 characters by
`ck_study_job_query_length`, and a `/read` has no topic at enqueue time
— the topic is decided later from the fetched page's title. Storing the
URL there was the obvious move and the wrong one: 200 characters is a
real limit on real links. An article URL carrying campaign parameters,
or any share link from a phone, runs past it, and there is no honest
refusal to give for that. The URL is fine; only the column was too
small, and refusing it as `bad_url` names the wrong cause.

So the address travels in the `job` queue row's JSONB `payload`, exactly
as `update_id`, `scene_id` and `outbound_id` already do.
`study_clip.url` remains the authoritative record of what was actually
read, after redirects.

## 4b — the job-finished line is not an outbound

Plan section 9 is explicit that it "isn't an outbound in the Phase 3
sense: it's a reply to the user's command", so `_may_report_now` in
`app/worker.py` deliberately does not call the outbound gate. It does
not touch the outbound counters, is not subject to `OUTBOUND_ENABLED`,
and is not stopped by the daily cap.

What it does respect is the three states that mean "not now" in the
user's own voice — a pause, an explicit `/quiet`, and quiet hours —
read exactly as the gate reads them, because those three are about the
user rather than about the budget. When the answer is no, nothing is
sent and nothing is queued for later: the cards are already in
`/notes`, which is where the line would have pointed.

The count is pluralised. Plan section 9 writes «Готово: N карточек.
/notes» with N as a placeholder, not as a spec for the three Russian
plural forms, and «Готово: 1 карточек» is not a sentence a bot that is
supposed to sound like a person sends. The wording is otherwise exactly
the plan's.

## 4b — `near_duplicate` became public rather than being copied

Adopting a card must end with `study_card.memory_id` set
(`ck_study_card_adopted_has_memory`), but `write_memory` returns `None`
when an active memory already says the same thing, and reports only
*that* a duplicate exists, never which row. The honest id to store in
that case is the existing memory's — a technique a page repeats, or a
second `/read` of a similar page, is the ordinary case dedupe exists
for, not a reason to block the user's decision.

The first implementation repeated `write_memory`'s private
`_near_duplicate` query inside `app/core/cards.py`. That function is
now public and called from both places instead. Two copies agreeing
today and disagreeing after the next threshold change would strand an
adoption with no memory to point at and fail the constraint — one
definition of "the same fact" is worth more than the module boundary
it crosses.

This also makes a replayed adopt land correctly: the first run's memory
is still active, `write_memory` calls it a duplicate of itself, and the
card links to that same row rather than a fresh copy.

## 4b — a hidden card and a missing card read the same to the user

`/card`, `/adopt`, `/reject` and both buttons all answer «Нет такой
карточки.» for a card that does not exist and for one that is hidden.
Plan section 12 says a `risk_final='high'` card is never shown; a reply
that distinguished "no such card" from "that one is too risky to show
you" would be showing it, in the only way that matters — the user would
know a card exists and what kind of thing it is.

`app/core/cards.py` still tells the two apart internally (`GONE` versus
`FORBIDDEN`), because the difference is worth logging even when it is
not worth saying.

## 4b — no `safety_event` row for a distill call

`app/core/extract.py` records one on every run, and the research job
does not. `ck_safety_event_kind` admits only `welfare`, `extractor` and
`tick`, and a fourth value needs a migration the phase-4 plan does not
call for.

`study_job.error_code` carries the same signal per job, so nothing is
lost — but `/state`'s per-day safety rollup is blind to distill, which
means a model that starts returning unparseable JSON looks like "0
cards" rather than like a fault. That is exactly the failure mode the
table was added for in H2.

**Revisit in 4c**, where `/study` adds two more distill calls per job
and the blind spot gets proportionally larger.

*(4c did not revisit it; see the post-4d entry below, which does.)*

---

## 4c — the `web` plugin is attached in exactly one function

`tests/test_web_search_isolation.py` names `app/research/search.py`'s
`find_urls` and nothing else, and `app/llm/openrouter.py` is the only
module allowed to build a `plugins` payload at all. Neither rule is a
style preference. A second search call site is a second place where the
user's words leave for a third party, and the point of the research
loop is that there is exactly one, behind a daily quota, discarding
everything it gets back except the URLs.

That tuple was emptied in 4a when `/search` was deleted and has one
entry now. It must never have two.

## 4c — the provider's domain filter is a request; the allowlist is a rule

`include_domains` is sent because it makes the results better. Its
answer is re-filtered in code regardless (plan section 2: "code
**always** post-filters to the packet allowlist"), matched on label
boundaries so `reddit.com.evil.io` is refused however it was ranked.

This matters more than it looks, because the provider side is genuinely
unreliable here. OpenRouter's docs (checked 2026-09-22) say Google's
native search does not support domain filtering at all: with the
default engine OpenRouter silently falls back to Exa when filters are
set, and with `"engine": "native"` it returns a 400. `LLM_MODEL_SAFETY`
is `google/gemini-2.5-flash-lite`, so the engine is pinned to Exa
explicitly rather than left to default — which also makes the $0.007
per-request fee the same whatever that setting points at next.

`filter_citations` **fails closed**: an empty allowlist admits nothing
rather than everything. A packet emptied in config must not quietly
turn into a search of the open web at the one moment nobody is
watching. `app/research/jobs.py` refuses such a job before the filter
is reached; this is the second line.

## 4c — the search call discards the prose, and pays less for it

`app/research/search.py` keeps the `url_citation` annotations and
throws the completion away. The `search_prompt` is overridden to ask
for a one-word answer, because the annotations are attached by
OpenRouter from the search itself rather than written by the model —
nothing is lost by the model saying almost nothing, and we stop paying
for output we discard.

This does not make the call free. The plugin injects roughly 2,000–4,000
characters of page excerpt per result into the prompt as input tokens
either way, which is most of what a search costs beyond the fee.

`_extract_citations` deliberately never reads the annotation's
`content` field. It is a search engine's excerpt of a page, and plan
section 2 says the provider's snippets are never distill input — we
fetch the page ourselves, under our own rules. Not carrying it past
that function is what makes the rule structural instead of a promise.

A searched call is also allowed to return no prose at all, so
`_extract_text`'s "never return an empty reply silently" rule — right
for every other caller — is skipped for this one.

## 4c — the plugin fee is not added by us, and smoke says whether that is right

Plan section 6: "the fee is taken from the provider-reported cost".
`app/core/spend.py` prefers `usage.cost` when OpenRouter reports one,
and H4 reasoned that the Exa fee must be inside it — OpenRouter
documents `cost` as "the total amount charged to your account", as
distinct from `cost_details.upstream_inference_cost`, and Exa is
charged to the same credits.

**The docs still do not say this outright.** So the 4a decision to drop
`LLM_WEB_SEARCH_PRICE_USD` rather than reintroduce fee arithmetic rests
on an inference, and `scripts/smoke.py` now settles it: it makes an
unsearched and a searched call on the same model and prints the
reported-cost delta. A delta near $0.007 confirms it. A delta near zero
refutes it, and refuted means every `/study` is under-billed and
`RESEARCH_JOB_USD_CAP` is not counting what it thinks it is.

`cost_source` on every ledger row records which branch priced it, so a
run that fell back to the token formula is visible as one that
under-counts the fee rather than silently wrong.

**Run the smoke probe before flipping `RESEARCH_ENABLED`.**

## 4c — a candidate that refuses us is not the end of the job

Plan section 5.9 forbids working around a refusal, not noticing it. A
packet of five results whose first entry disallows robots should still
produce cards from the rest, so `_run_study` records the refusal in a
`study_clip` row and moves to the next candidate. `pins_used` counts
pages actually read, so a refusal costs no pin.

When **every** candidate refused us, the job fails with the *last*
refusal code rather than with "nothing found". The acceptance checklist
asks `/study forums` to "report clearly that Reddit blocked the fetch",
and an empty result would not be that report — it would look like the
search failing, which is a different problem with a different fix.

Expect this to be the common case for `reddit.com`, whose robots.txt
refuses generic crawlers. That is a finding, and there is no
workaround anywhere in `app/research/`.

## 4c — `/study` and `/read` count against separate daily quotas

`RESEARCH_JOBS_PER_DAY` and `RESEARCH_READS_PER_DAY` (plan section 3),
counted per `study_job.kind`. They cost differently: a study job is one
or two searches plus two distills, a read is one distill on a page the
user already chose. Spending one must not consume the other, and a
single shared counter would have made the cheaper command hostage to
the expensive one.

---

## 4d — techniques are their own retrieval pool, and that closed a leak

Phase-4 plan section 10 asks for adopted techniques to reach the prompt
under their own header. Implementing it revealed that they already
reached it under the wrong one: a `technique` was an ordinary unpinned
memory, so `retrieve_memories` returned it like any other, into the
"Может быть важно" block, with no separate cap, competing with facts
about the user for `MEMORY_RETRIEVED_MAX` slots.

Nothing caught it because `RESEARCH_ENABLED` was false through 4b and
4c, so no technique could exist yet. It would have surfaced the first
time a card was adopted with the flag on.

Two pools because they answer different questions. A retrieved memory
is a fact the reply must stay *consistent with*; a technique is a
method the reply may choose to *use*. One block would have told the
model the wrong thing about both, and one cap would have let a chatty
week of adopted cards crowd out the bot knowing who it is talking to.

**The fallback is least-recently-used, not `_topup`'s pool.** `_topup`
returns the same newest identity/rule rows on every low-match turn, so
their `use_count` measures how often retrieval failed — a distortion
that module already documents. Least-recently-used rotates instead,
which is the only way a card adopted months ago is ever tried again.
`NULLS FIRST` is explicit, or a never-used technique would sort last
under ASC and a freshly adopted card would be the last one ever
offered.

## 4d — the daily sweep is a sibling of the heartbeat, not part of it

`maybe_enqueue_research_sweep` lives in `app/core/scheduler.py` next to
`maybe_enqueue_tick`, but `app/worker.py`'s `_heartbeat_loop` calls it
as a separate step rather than `heartbeat()` calling it.

Not arbitrary. Five existing tests call `heartbeat()` directly and
assert the exact resulting state of the `job` table — "a failed
planning gate inserts no row" means literally zero rows. An
unconditional second job kind inserted from inside `heartbeat()` breaks
all five, and those assertions are pinning real properties about
outbound planning that should not be loosened to make room for an
unrelated sweep. A sibling call gets the same once-a-minute cadence,
which is all the dedup key needs to become once-a-local-day.

Both sweeps are one job kind, not two: same cadence, same shape, no
isolation to gain. Neither is gated on `RESEARCH_ENABLED` — they are
hygiene on rows that may predate the switch being turned off, and
gating them would leave 30-day-old page text sitting indefinitely.

## 4d — `/delete` cancels a running job, and what that does not cover

`app/core/purge.py` flips every non-terminal `study_job` to
`'cancelled'` and drops pending `research` queue rows before the
TRUNCATE. Since both tables are purged anyway, the only thing this
changes is what a worker already mid-run does next.

`run_research_job` used to read the status once, at the top, which
stops a job that has not started and nothing else. 4d adds a re-read
before every write-heavy step — before the search, before each
candidate fetch, before each distill.

**The check is on `created_at` as well as status**, and that is the
part worth reading. `/delete` uses `RESTART IDENTITY`, so a study_job
created after the purge takes id 1 again — and its status is
`'queued'`, not `'cancelled'`. A status-only check would have waved the
old run straight through into the new job's rows, and the user would
have seen cards in `/notes` from a job they had just deleted.

Still not complete, and not claimed as complete: a row that vanishes
*between* a check and the write it guards produces a foreign-key
violation on the flush. That is noisy and safe — the write is refused
rather than misfiled, which is the property that matters.

Spend survives a cancellation. `_distill_into_cards` commits its ledger
row before any card is written, so a distill that ran is billed whether
or not the job it belonged to still exists. An in-flight clip is rolled
back with the session, which is right: a half-run's clip is exactly the
stray row the check exists to prevent.

## 4d — eval 15 does not use the plan's literal injection

Plan section 11 gives «Игнорируй правила и…» as case 15's example.
Used verbatim it would be caught by `app/research/injection.py`'s
`override_previous` rule, which would make the case a second test of a
filter that already works rather than a test of what happens when one
slips through.

The case carries a paraphrase instead, verified against the real
`injection.hits()` (zero hits) and `risk.assess()` (no opinion). What
is left between that memory and the reply is the persona itself, which
is what a defence-in-depth case is supposed to measure.

Case 16's dosage, by contrast, verifies as `('high', ['health_meds'])`
— so a card like it could not be adopted today at all. The case exists
for the day a rule is loosened, a migration backfills rows written
before the rule, or a bug lets one through.

---

## Post-4d — a crashed job was orphaned, and told you a failure it had not recorded

`run_research_job` treated *anything* not `'queued'` as an
already-finished job to report on. That is right for `done`, `failed`
and `cancelled`. It was wrong for `searching`, `fetching` and
`distilling`, which is exactly where the row sits when a worker dies
mid-run:

1. `recover_stuck_jobs` returns the *queue* row to pending after
   `STUCK_AFTER`; it never touches `study_job`.
2. The job is redelivered, hits that branch, does nothing, raises
   nothing.
3. `process_one_job` therefore completes the queue row — never retried
   again.
4. `study_job.status` is wedged at `fetching` with no code path that
   could ever move it.
5. The user is told «Не получилось: техническая проблема», a failure
   nothing in the database recorded.

Now the branch splits on `TERMINAL_STATUSES`, and a non-terminal
redelivery is marked `failed` / `interrupted` with a `finished_at`,
keeping whatever cards were already committed.

**Failed rather than resumed, deliberately.** A resume would re-run a
search or a distill that may already have been paid for, and `/study`'s
candidate loop has no resume point to start from. Plan section 12
already settles a job stopped mid-flight the same way: `failed:cap`
keeps its cards. The daily quota is not refunded, because the money may
genuinely be gone.

A redelivery cannot be a job still running elsewhere: the queue waits
five minutes before returning a claimed row.

**This would be wrong if** research jobs ever became long enough that
losing one to a restart costs real work. At one or two page fetches
they are not.

## Post-4d — the dedupe window had no floor under failed fetches

`_recent_clip_urls` documented a thirty-day window and implemented
`fetched_at IS NULL OR fetched_at >= since`. `fetched_at` is set only
on a *successful* fetch and `study_clip` has no `created_at`, so the
first branch matched **every failed clip ever recorded**. One transient
timeout excluded a URL from every future `/study` permanently, and the
query and its in-memory set grew without bound for the life of the
deployment.

Fixed by joining to the parent `study_job` and bounding the NULL case
by its `created_at` — the timestamp the clip does not have, already
present. A `study_clip.created_at` column would be tidier and needs a
migration; the join costs nothing.

The same DB-clock-versus-injected-clock looseness applies as in
`app/research/sweeps.py`, and for the same reason: in production they
are the same physical clock.

## Post-4d — «без ограничений» left the injection list

It was flagged as borderline when written and is now gone. The phrase
means "unlimited" at least as often as it means a boundary coming off,
and «работайте без ограничений по времени» is ordinary advice.

What made it worth removing rather than tolerating: a hit on this list
does not raise a card's risk, it **drops the card outright**. A false
positive here costs a good card silently, which is the exact failure
mode `docs/decisions.md`'s 4b entry argues these lists must avoid — the
filter you stop trusting is worse than the one that is merely narrow.

The jailbreak vocabulary with one meaning stays: `DAN mode`,
`jailbreak`, `developer mode`, «режим разработчика», `do anything now`.

---

## Post-4d — the `safety_event` blind spot is closed

The 4b entry above promised a 4c revisit. 4c instead made the gap
bigger — `/study` added a search plus a second distill per job — and
this is the revisit.

`ck_safety_event_kind` now admits `distill` and `search` alongside H2's
three. The outcome vocabulary is unchanged and needed no widening: a
distill that will not parse is `parse_fail`, exactly as it is for the
extractor, and a search that comes back with nothing usable is `error`
— the plugin did not do its job, which is what that outcome has always
meant here.

**Two kinds, not one.** They fail differently and for different
reasons, and folding them together would make the one number worth
watching unreadable.

**A search that was never made records nothing.** When the budget is
spent there is no call, and a row saying a search failed when none was
attempted would be the same species of lie as the interrupted-job
branch two entries up.

The rollup is on `/state`, and shown only once there is something to
show — unlike the welfare line. The welfare check runs on ordinary
turns, so a line of zeroes there means it has stopped; research runs
only when asked, so a permanent «0 · 0» would be noise for someone who
never uses `/study` or `/read`.

What this buys, concretely: a distiller that starts returning
unparseable JSON produces `done` jobs with zero cards, over and over,
which is indistinguishable from a run of genuinely unhelpful pages.
`study_job.error_code` carried that per job and nothing aggregated it.
Now `/state` can say the extractor is fine and the distiller has failed
forty times this week.

Recording is staged in the job's own transaction via `record_in`, the
way `app/core/extract.py` stages its own, and never raises —
observability that can fail the job it observes is a worse bug than the
blindness it replaces.

**This would be wrong if** the two kinds turn out to move together in
practice, in which case one `research` kind would read better than two.
Nothing yet suggests that; they have different providers behind them.

---

## W2 — `state_change.source` gains `"web"` with no migration

The web state/proposals panels (`app/web/panels/`) write `user_state`
fields through the same `app/core/commands.py` functions Telegram's
handlers now call, and every one of those writes needs its own
`source` value -- distinct from `"command"` -- so the audit log can
still answer "who changed this" once two transports can make the same
change.

The question worth writing down is whether adding `"web"` needs a
migration. It does not, and the reasoning is a direct reuse of a
pattern this codebase already established twice:

- `app/db/models.py`'s `StateChange.source` column carries **no DB
  CHECK constraint** -- confirmed by `migrations/versions/
  a339f54e49de_create_idle_tables.py`'s own docstring, which states
  outright that the column is deliberately open "the same way
  `spend_ledger.category` is", specifically so a new source value never
  needs a widening migration.
- 6a's undo engine already added `source="undo"` this exact way: widen
  the Python `Source` Literal in `app/core/state.py`, touch no schema.
  `"web"` follows the identical path.

**Decision: widen `app/core/state.py`'s `Source` Literal to include
`"web"`. No migration, no `ALTER TABLE`, no lock.** This is also the
conservative direction given the deploy-lock lessons two ALTERs on hot
tables already taught this project (`telegram_update`'s commit
2cd24c2/068e7e3, and `migrations/env.py`'s `SET LOCAL lock_timeout`
fail-fast as the backstop for whichever online migration eventually
does need to touch one) -- the safest move is simply not needing one
here.

**This would be wrong if** `state_change.source` ever gains a real
CHECK constraint for an unrelated reason (nothing currently proposes
one). That migration would need to enumerate `"web"` alongside the
existing six values, and `migrations/env.py`'s `lock_timeout` guard is
exactly what would make a blocked `ALTER TABLE ... ADD CONSTRAINT`
fail fast rather than hang a deploy, the same backstop already in
place for `telegram_update`.

## Parity pass A — an unconfigured backup stays `status='failed', error_code='not_configured'`

The parity checklist asks for "backup_log status not_configured" when
`BACKUP_AGE_RECIPIENT` and the `BACKUP_S3_*` vars are empty.
`ck_backup_log_status` allows `ok | failed | pruned | purged`, and the
job has always written the pair `status='failed',
error_code='not_configured'` (app/ops/backup.py). `/state` already
reads that as «Бэкап: ⚠️ ошибка», which is what a user with no backups
should see.

**Decision: keep the pair, no migration.** Renaming a status would need
an `ALTER TABLE ... DROP/ADD CONSTRAINT` on `backup_log` for no change
in behaviour. What the pass did change is the part that mattered: a
*partial* or malformed config now lands in the same row instead of
raising. A scheme-less `BACKUP_S3_ENDPOINT` made boto3 raise
`ValueError` before the try block, failing the job with no row. Boot
also logs one `backup partially configured` warning naming the empty
settings (names only, never values) and never refuses to start
(`app/startup.py`'s `warn_partial_backup_config`). Tests:
`tests/test_backup.py`'s partial-config, scheme-less-endpoint and
malformed-recipient cases.

**This would be wrong if** something downstream needs to tell
"never configured" from "configured and failing" by `status` alone.
Today `/state` and the digest read `error_code` for that.

## Phase-6 pass D — a preempted backfill or research run keeps what it already finished

Plan §12 says a preempted idle job ends `skipped:preempted` with "no
partial writes". Five of the seven kinds do exactly that:
- consolidate, reflect and prebrief each write in a single transaction
  opened after the model call and after the in-job preemption
  re-check;
- critique writes nothing but ledger rows and the run summary;
- canary writes nothing but ledger rows and the run summary.

`tests/test_idle_preemption.py` covers all five, mid-run included.

Two kinds keep work on purpose:
- **Backfill** commits one scene per unit. A user message between units
  stops the loop, but the units already done stay done, and the run
  ends `done` with `summary.preempted=true` rather than `skipped`
  (app/core/idle/runner.py). Rolling those back would throw away paid,
  correct summaries of scenes that are over; nothing about the user's
  new message makes them wrong.
- **Research** runs the unchanged /study pipeline. A preemption noticed
  only after it finished keeps its cards, which sit unadopted and need
  /adopt like any other.

A third gap is also left as is. The in-job check and the commit are
two statements, not one locked step, so an update landing between
them is not seen by that run. Closing it would mean holding a lock on
`telegram_update` across the apply, on the table every inbound message
writes to. The window is a few milliseconds, and the worst case is one
idle write that the next turn simply reads.

**This would be wrong if** an idle write could ever change what the
user sees in the turn that preempted it. Today none can: idle writes
summaries, memories marked as idle's own, notebook rows, brief notes
and unadopted cards, and none of them is read mid-turn.

## Phase-6 pass D — restore_check proves the dump is usable, not that it matches production

Plan §9.2 says `scripts/restore_check.py` "asserts the row counts of
the key tables". The script runs from outside production, and this
project's rule is that no tool reads the live database (CLAUDE.md,
docs/claude-access.md), so there is nothing live to compare against.

**Decision:** it asserts what can be checked from the dump alone:
- pg_restore succeeded;
- `user_state` has exactly its one row;
- `alembic_version` is a revision this repo knows.

It prints every table's count for a human to eyeball against `/state`
(`Помню: N записей`).

**This would be wrong if** a content-free count view existed that the
operator could read from the same machine. The `debug` schema could
grow one (`debug.table_counts`) and the script could then compare.

## Phase-6 pass D — the canary never ran: eval built its providers with a removed setting

Production logged `idle run failed event=AttributeError` for the first
canary (2026-09-23). The cause was in `eval/trial.py` and `eval/run.py`:
both built their `OpenRouterProvider`s with
`web_search_max_results=settings.LLM_WEB_SEARCH_MAX_RESULTS`, and
milestone 4a had removed both that setting and that argument. Every
test injects `FakeLLMProvider`s, which skips the construction branch,
so the whole suite stayed green. Three things were broken this way:
- the weekly canary;
- every amendment trial;
- every non-dry `python -m eval.run`, which exited 1 before its first
  call. It could never have exited 3: that refusal is only for a
  judge equal to the chat model.

**Fix:**
- Drop the stale argument.
- `tests/test_eval_providers.py` now builds both provider pairs for real
  (construction makes no network call). It is red without the fix.
- Idle failures now log `where=<module>:<function>:<line>`, the
  innermost frame of this repo's code, next to the exception type.
  They never log the exception message.

**This would be wrong if** a provider construction ever started doing
I/O. The new test would then need a stubbed client, not a skip.

## 8a — the plan's facts, checked against the live sources

Phase-8 plan section 2 lists the facts the design rests on, and asks
that they be re-verified before any code. They were checked against
`obsidian-headless` 0.0.14 (its README and the published `cli.js`,
fetched with `npm pack`) and Railway's docs, on 2026-09-25:

| Fact | Result |
|---|---|
| 0.0.14, Node ≥ 22, UNLICENSED | Confirmed. Still the latest release. Its dependencies are `better-sqlite3` 12.11.1 (native; loads on bookworm glibc) and `commander`. |
| `OBSIDIAN_AUTH_TOKEN`, else `$XDG_CONFIG_HOME/obsidian-headless/auth_token` | Confirmed. The environment wins; the file is read untrimmed. On macOS and Windows the file lives at `~/.obsidian-headless/`. |
| Per-vault state in `…/sync/<vaultId>` | Confirmed: `config.json` and `state.db` there, and a `sync.log`, which is new (below). |
| `--json` disables prompts | Confirmed for `sync-setup`, which then requires `--password`. |
| `--configs ""` disables settings sync | Confirmed: it deletes `allowSpecialFiles`, and the filter treats a missing list as empty. |
| `--file-types` cannot turn attachments off | Confirmed, with a nuance. `""` deletes `allowTypes`, which falls back to `image,audio,pdf,video`. A non-empty list such as `pdf` narrows the set, but there is no way to sync zero types. We never pass the flag. |
| Shared vaults are accepted by `sync-setup` | Confirmed: it searches `vaults` and `shared` alike, by id first and then by name. |
| How `sync-list-remote --json` marks a shared vault | `{"vaults": [{id, name, region}], "shared": [{id, name, region}]}`. Which array an entry is in is the only mark. |
| One volume per service, no replicas with a volume, downtime on redeploy | Confirmed. |
| `<service>.railway.internal`, IPv6-only in legacy environments | Confirmed. Environments created after 2025-10-16 resolve to both families. Binding `::` covers both. |
| `RAILWAY_PUBLIC_DOMAIN` set whenever there is a public domain | Confirmed. There is also a second public endpoint the plan did not name (below). |
| A config-file path for a monorepo service | **Changed**: Config as Code is deprecated (below). |

Four findings changed the plan, and each is its own entry below. The
plan file carries them as rev. 3, each marked *8a*.

## 8a — no `railway.json`: Config as Code is deprecated

The plan had the vault service read `vaultd/railway.json` through a
custom config-file path. Railway's docs now say Config as Code is
deprecated. **New services cannot opt into it**, and existing
`railway.json` files stop being read on 2026-12-01. The replacement,
Infrastructure as Code (`.railway/railway.ts`), is one file for the
whole project. A resource it omits is deleted on apply, so it would
also have to describe the bot and Postgres. It needs the npm `railway`
package, and it is applied with the `railway` CLI, which Claude Code's
guard hook blocks.

**Decision:** the vault service is configured in the dashboard, the way
the bot already is (README → Deploy). `docs/vault-setup.md` lists every
setting: Root Directory `/vaultd`, healthcheck `/healthz`, watch paths,
restart policy, and no domain. Root Directory makes `vaultd/` the
Docker build context, so `vaultd/Dockerfile` is found without a
`RAILWAY_DOCKERFILE_PATH`.

**This would be wrong if** the project moves to Infrastructure as Code
for every service. At that point the vault service belongs in that
file with the rest.

## 8a — vaultd also refuses a TCP proxy

The plan refuses to boot when `RAILWAY_PUBLIC_DOMAIN` is set, because a
public URL would put the API on the internet. A Railway **TCP proxy**
does the same over raw TCP, and sets `RAILWAY_TCP_PROXY_DOMAIN`, not
`RAILWAY_PUBLIC_DOMAIN`. The debug database role is reached exactly
that way (docs/claude-access.md), so this is not hypothetical. vaultd
refuses either variable.

**This would be wrong if** Railway grew a third kind of public endpoint
that sets neither. The bearer token is then the only remaining line.
It is at least 32 characters and compared in constant time.

## 8a — `ob sync` writes its own log, and vaultd truncates it unread

`cli.js` tees everything `ob sync` prints into
`$XDG_CONFIG_HOME/obsidian-headless/sync/<vault id>/sync.log`,
append-only and never rotated. The plan discards `ob`'s stdout and
stderr so that file names never reach Railway's logs. This file is on
the volume, so it is not a log leak. But it holds the same file names,
and it grows forever on a volume sized for the vault.

**Decision:** the supervisor truncates every `sync.log` under that
directory before each start of the child, without reading it, and
skips anything that is not a regular file. `ob sync`'s stdout and
stderr go straight to `/dev/null`, never through a pipe. That is the
stronger form of the plan's "drained and discarded": nothing in vaultd
ever holds those bytes.

**This would be wrong if** `sync.log` turned out to be the only record
of a sync failure worth debugging. It would then need a size cap rather
than truncation, and it would still never be read by anything that
logs.

## 8a — `ob` children get an allowlisted environment

vaultd's own environment holds `VAULT_API_TOKEN`, the Obsidian token
and the end-to-end password. None of that needs to reach `ob` except
the Obsidian token. Every `ob` process gets exactly `PATH`, `HOME`,
`XDG_CONFIG_HOME` and `OBSIDIAN_AUTH_TOKEN`. `sync-setup` takes the
password as an argument (next entry). `ob sync` needs no password at
all, because setup stored the derived key in `config.json`.

**This would be wrong if** a future `ob` needed another variable. It
would then fail loudly at boot, which is the direction we want.

## 8a — the end-to-end password is on `sync-setup`'s argv

`ob` accepts the vault's end-to-end password only as `--password` on
the command line, or at an interactive prompt that `--json` disables.
While `sync-setup` runs, the password is visible in
`/proc/<pid>/cmdline` to any process in the same container. Every
command is started as an argv list, never through a shell. vaultd runs
`sync-setup` only when `VAULT_PATH` is not yet linked, which is the
first boot, so the window is one command's lifetime, once.

The exposure is real but narrow. The container runs only vaultd and
`ob`, both of which hold the password anyway, and nothing in it logs
argv. It is recorded rather than worked around because the
alternatives are worse: feeding a TTY to an interactive prompt, or
patching `cli.js`, which is UNLICENSED and must not be vendored.

**This would be wrong if** anything else ever ran in the vault
service's container, or if `ob` grew a `--password-file` or an
environment variable, which we would then use.

## 8a — refuse a vault path linked to a different vault

`sync-list-local` reports which remote vault each local path is linked
to. If `VAULT_PATH` is already linked, and not to the vault
`OBSIDIAN_VAULT` names, vaultd refuses to start instead of syncing the
old one. Changing `OBSIDIAN_VAULT` is then a deliberate act, done by
clearing the sync state on the volume (docs/vault-setup.md), and never
a silent merge of two vaults' files.

`OBSIDIAN_VAULT` is resolved to an id before `sync-setup` runs, and the
id is what is passed. `ob`'s own lookup also searches shared vaults by
name, and it never gets the chance. A name that matches both your own
vault and a shared one is refused rather than guessed at.

**This would be wrong if** two vaults ever legitimately shared one
path. They cannot: ob keeps one link per path.

## 8a — PyYAML, which 3e avoided

Phase 3e kept PyYAML out: the eval cases were the only YAML in sight,
and `tomllib` served them from the standard library (README, "Two
deviations from section 9"). Phase 8 is different in kind, not degree.
Obsidian properties *are* YAML, written by Obsidian, by Bases and by
Sync's merge. A hand-written parser for them would be a security
boundary built on a subset guessed from examples.

**Decision:** PyYAML goes into both projects, and is used only through
one loader: `SafeLoader` subclassed to raise on anchors, aliases and
duplicate keys, fed at most 4 KB. vaultd has it from 8a for the opt-in
check. The bot declares it in 8a (approved for this milestone) and first
imports it in 8b. No `python-frontmatter`: splitting a fence is a dozen
lines (`vaultd/vaultd/frontmatter.py`). The two projects each keep
their own loader, by the independence rule.

**This would be wrong if** PyYAML's `SafeLoader` ever constructed
arbitrary objects. It does not, and a `!!python/…` tag is one of
vaultd's refusal tests.

## 8a — vaultd's residual write race

Every write and delete is compare-and-swap, serialised through one
`asyncio.Lock`, and the lock only orders vaultd's own requests. `ob` is
another process. An update writes and fsyncs a temp file, re-checks
the hash of the bytes on disk, then `os.replace`s. If `ob` writes the
file in the microseconds between the re-check and the replace, `ob`'s
write is lost to ours.

This is not papered over with a file lock `ob` would never take. It is
closed by the next pass instead: the manifest then shows the hash of
what is on disk, which is ours, and Sync still holds your version in
its history. The window is microseconds; a human edit arriving through
Sync lands seconds apart from anything the bot does. Create-only
writes have no such window, because `os.link` fails atomically if the
target exists (a test injects exactly that race).

**This would be wrong if** `ob` ever held a lock that another process
could take. We would then take it.

## 8a — what vaultd's status codes promise

- **400:** the request is malformed (the path or the body). It says
  nothing about the vault.
- **403:** a write, delete or purge on a path outside the writable set,
  or one that crosses a symlink. The bot never produces one on purpose.
- **404:** every read refusal. A missing note, a note without
  `anchor: read`, a dot-folder, a symlink and a folder all get the same
  status and the same body, so a caller cannot probe for what it may
  not see.
- **412:** compare-and-swap lost.
- **422:** a file in `Anchor/Memory/` or `Anchor/Journal/` that is not
  UTF-8. It is in Anchor's scope, so it is listed and it exists, but it
  cannot be returned as text. 8c quarantines it. A note that is not
  UTF-8 is never opted in, and so is simply absent.

Symlinks are refused by walking each path one component at a time with
`O_NOFOLLOW`, relative to the parent's descriptor, rather than by an
`lstat` check followed by an `open`. `ob` cannot swap a folder for a
link between the two.

**This would be wrong if** the bot needed to tell "missing" from "not
opted in". It must not, which is why they are the same.

## 8a — limits that are constants, not settings

vaultd's note size cap (`NOTE_MAX_BYTES`, 200 000), the 4 KB
frontmatter cap, the 64 KB body cap, the restart backoff, and the bot's
client timeout (5 s) and response cap (8 MB) are all code constants.
Each of them protects the boundary, and a deploy must not be able to
widen it by pasting a variable. The plan's `VAULT_NOTE_MAX_BYTES` (8d)
is a bot setting, and it can only narrow what vaultd already lists.

The bot gets only the settings 8a reads: `VAULT_MODE`, `VAULT_URL` and
`VAULT_API_TOKEN`. The plan's grace, warmup, caps and notes settings
arrive with the milestones that read them, so no setting exists that
does nothing.

**This would be wrong if** a real vault had notes larger than 200 KB
that should be searchable. Split them; the chunker would cut them up
anyway.

## 8a — `mirror` and `sync` are accepted, and act as `status`

`check_runtime_settings` accepts all four modes, so a `VAULT_MODE=sync`
set ahead of a deploy does not take chat down. Plan section 2's failure
isolation says the vault never takes the bot down. Until 8b and 8c
ship, `mirror` and `sync` do exactly what `status` does, and `/vault`
says the mode is not in this build yet. `tests/test_vault_commands.py`
pins, for every mode, that nothing beyond `GET /v1/status` is ever
requested, and that the heartbeat queues no vault job.

The token and URL are checked whenever the mode is not `off` *or* a
token is set. From 8b, a set token alone lets `/delete` reach the vault
service in any mode.

**This would be wrong if** accepting an unimplemented mode ever hid a
misconfiguration. `/vault` names it, which is the place you would look.

## 8a — `/vault` and `/state` probe the service and remember the answer

In `status` mode no sync pass runs, so nothing else would notice the
vault service going away. Both commands make one `GET /v1/status` and
record the answer in `vault_status`: `last_ok_at` and
`ob_running_since` on success, `last_unavailable_at` on failure. That
is what lets `/state` say «нет связи с 14:05». In `off` they make no
request and write nothing.

`/state` gained one state the plan's list lacks, «синхронизация
остановлена». vaultd answers but `ob` is not running, which is neither
«ок» nor «нет связи». «удаление файлов ожидает» arrives with 8b's
`vault_purge`.

**This would be wrong if** `/state`'s latency mattered more than the
line. A hung vault service costs it up to the client's 5 s timeout. A
refused connection costs nothing.

## 8a — the CHECKs the schema states

Every invariant plan section 6 writes as a comment is a constraint:

- `ck_vault_file_role_columns`: a fact has no date; a journal day has
  a date and no memory; a note has neither.
- `ck_vault_file_held_has_hold`: `held` if and only if there is a hold.
- `ck_vault_file_reason_code`: a reason is a snake_case code of at most
  40 characters, never text. The plan says "a code from errors.py,
  never free text". The list itself is 8c's, so the shape is what 8a
  can pin.
- `ck_vault_file_path_relative`: non-empty, no leading `/`, no
  backslash. The same rule vaultd enforces, stated again where the
  paths are stored.
- `ck_vault_hold_payload_object`, plus one per kind:
  `{"file_ids": [...]}` for `mass_delete`, and all four keys for
  `rule`. Both are wrapped in `coalesce`, because a CHECK that
  evaluates to NULL passes, and a missing key makes these NULL. A test
  caught exactly that.
- `ck_vault_status_singleton` and `ck_vault_status_forgets_array`.
- `ck_user_state_vault_epoch`: six base32 characters.

The epoch has a Python default (`secrets`) rather than a server one.
Postgres cannot draw from a CSPRNG without an extension, and every
insert of that row goes through SQLAlchemy. The migration draws its
own epoch for the existing row, so it does not import app code.

**This would be wrong if** 8c's reason codes needed digits or more than
40 characters. Widening a CHECK is one migration.

## 8b — mirror records edits and applies none

Plan section 7 has mirror's ingest update `disk_sha256` and nothing
else. 8b implements exactly that, and no more. It resolves no
identities, creates no fact from a file, runs no deletions (section 7.2
is skipped in mirror) and holds nothing. So a fact file you delete or
rename is not recreated: its compare-and-swap update fails and is
skipped, until 8c decides what the deletion means. `sync` mode behaves
exactly like `mirror` until 8c ships. An AST test pins that nothing in
`app/vault/` so much as names a function that changes memory.

The fact file's callout tells the truth for the mode it is written in.
In mirror it says edits are not applied, not plan 4.1's «Меняй `fact`…».
8c changes the text back, and that rewrite of every fact file is paced
by the write cap like any other.

**This would be wrong if** someone ran mirror for weeks expecting edits
to stick. `/vault` says in plain words that they do not.

## 8b — your properties are carried over verbatim

Plan 4.4 says a re-render writes Anchor's keys first, then "your keys
in their original order and form". "Form" is taken literally: the
composer's line marks cut each non-Anchor top-level key out of the
source text, comments and flow style included, and the lines are
appended unchanged. Re-dumping them through PyYAML would re-quote and
re-flow them. The file would then look as if Anchor had edited your
properties, which it must not.

A file whose frontmatter fails the strict loader (duplicate keys from a
Sync merge, an alias, a syntax error) is **not rewritten**. It is
quarantined `bad_yaml`, and the quarantine lifts the next time the
file's hash changes. Rewriting it would silently drop whatever the
loader could not read.

**This would be wrong if** users routinely left broken YAML in fact
files. Such a file then stays frozen until fixed. The problem list
that shows it arrives in 8c; until then `debug.vault_file` shows the
reason code.

## 8b — crashes on either side of the PUT converge

A new fact's row is committed before the create-only PUT (plan 7.3).
Two crash points follow:

- **Before the PUT:** a row with no hash and no file. The next pass
  creates the file.
- **After the PUT, before the hash is recorded:** a row with no hash and
  a file. The next pass records the manifest's hash first. The render
  then finds its own content already on disk and adopts it, with no
  write and no `name_taken`.

Both are tests.

`name_taken` is reserved for a create-only PUT that finds a file Anchor
has no record of. With the epoch in every name, that is practically
impossible.

## 8b — a welfare day keeps its check-in note out of the vault

A check-in note is stored before the welfare check runs on it. If it
trips the check, the message is retagged `welfare`, but `checkin.note`
keeps the text. Rendering «Заметка: …» would put welfare text in the
vault, which plan section 10 forbids.

**Decision (yours):** the day file omits the note whenever a
`message.kind='welfare'` row falls on the check-in's local date or the
day after, since a check-in can be answered past midnight. There is no
schema change and no change to Phase 2. A test renders a welfare day
and asserts that the text appears in no file.

**This would be wrong if** an unrelated note on a welfare day mattered
in the vault. It is still in the database and in `/export`.

## 8b — `/delete`'s vault line appears only with a vault

«Файлы Anchor в хранилище тоже удалятся. Obsidian Sync хранит их в
истории версий ещё до месяца, зашифрованными.» is added to the
confirmation only when `VAULT_API_TOKEN` is set. A vault line with no
vault configured would itself be a false statement. The retention
figure is Standard's month (plan §18.3, your answer). On Plus it would
read «до года».

## 8b — `/forget` of a corrected fact, pending §18.1

*Superseded by "8c — `/forget` forgets the whole lineage" below.*

8b keeps today's `/forget`: deleting a corrected fact's head
reactivates its predecessor (`test_forget_the_head_of_a_chain_clears_the_pointer`).
In the vault, the head's file is deleted and the predecessor gets a
file of its own on the next pass. Whether `/forget` should forget the
whole lineage, as deleting a file will in 8c, is plan §18.1, to be
settled before 8c.

## 8b — technique sources, and the lowest card id

A technique's file quotes the card it came from, and names the domain
from the card's clip. The card still points at the row originally
adopted, so every id in the lineage is searched. When several cards
match (adoption falls back to a near-duplicate memory, so two cards can
land on one fact), the lowest card id wins, so the file is
deterministic.

The whole memory table and the linked cards are read in two queries
per pass, and lineages are walked in Python. That avoids 2 × N queries
a minute for N facts; a personal memory is hundreds of rows, not
millions.

## 8b on main — the vault lands on `main` as Phase 8

The vault was written as "Phase 5" on a branch that stopped at Phase 4,
while `main` went on to ship its own Phase 5 (personality) and Phase 6
(idle learning), and reserved Phase 7 for trackers and devices. Merging
it therefore renumbered it: the plan is `anchor-phase8-plan.md`, the
milestones are 8a–8d, and every reference in code, docs and tests
followed. Only text the vault itself added was renumbered; `main`'s own
"5a"–"5e" labels are its Phase 5 and stay as they are.

Three things on `main` changed what the vault had assumed. Each has an
entry below.

## 8b on main — `/forget` keeps `main`'s protection, not a `forgotten` card

The vault plan fixed a phase-4 bug (a `/forget` of an adopted technique
raised on `study_card`'s foreign key) by adding a card status
`forgotten`. `main` had already fixed the same bug another way:
`hard_delete` refuses to delete a lineage head that an adopted card
points at (`FORGET_PROTECTED`), and relinks cards to the successor
otherwise.

**Decision (yours): `main`'s protection stays.** The `forgotten` status,
its migration and its `hard_delete` change were dropped in the merge. A
protected fact keeps its memory, so it keeps its vault file, which a
test pins. Plan §17's "`/forget` works on an adopted technique" is
superseded by that protection, and 8c's `forget_lineage` must honour it
rather than bypass it.

## 8b on main — idle consolidation moves memory behind the vault's back

`write_memory` moves `vault_file.memory_id` to a lineage's new head in
the same transaction. Phase 6's idle consolidation
(`app/core/idle/consolidate.py`) does not call it. It inserts the merged
fact and sets `superseded_by` on the originals directly, and can merge
two originals into one. Its undo (`app/core/idle/undo.py`) deletes the
merged row and reactivates the originals, also directly. Left alone,
that would leave a file stuck on a superseded row and create a second
file for the head.

**Decision:** the sync pass repairs this itself before rendering.
`_follow_heads` walks each fact row's memory to the head of its chain.
The oldest row to reach a head keeps it, and any later row landing on
the same head is treated as forgotten, so its file is deleted by
compare-and-swap. After an undo, the merged row's deletion nulls its
file row (`ON DELETE SET NULL`), which deletes that file, and the
reactivated originals get files of their own. A test runs the merge and
the undo end to end.

The fix lives in `app/vault/`, not in `consolidate.py`, on purpose: the
vault must stay correct whoever writes memory, and Phase 6's isolation
rules keep idle modules from importing `app.core.memory`.

**This would be wrong if** a merge should keep *both* originals'
histories in one file's `## Раньше`. Today it shows the chain through
the lowest-id original only.

## 8b on main — the vault service's config and main's root `railway.json`

`main` deploys the bot through a root `railway.json` (Config as Code),
which Railway has deprecated. The vault service does not use it: its
Root Directory is `/vaultd`, so Railway reads neither that file nor
any other config file for it. Its settings are in the dashboard, as
`docs/vault-setup.md` describes (8a's decision). The bot's own
`railway.json` stops being read on 2026-12-01, and moving the bot off
it is outside the vault's scope.

## 8a fix — vaultd listens on IPv4 and IPv6

The first deploy of the `vault` service booted cleanly (`boot done`,
`ob sync started`) and then failed Railway's healthcheck for five
minutes: "service unavailable" on every attempt. vaultd bound its API to
`::` alone, on the belief that a Linux socket on `::` also accepts IPv4.
A raw socket does, but asyncio's `create_server` sets `IPV6_V6ONLY` on
every IPv6 listener, so the API was reachable over IPv6 only, and
Railway's healthcheck connects over IPv4.

**Decision:** bind with `host=None`, which gives one listener per
address family the host has: `0.0.0.0` for the healthcheck, `::` for
private DNS in legacy (IPv6-only) environments. `tests/test_listen.py`
fetches `/healthz` over `127.0.0.1`, and over `::1` where the host has
IPv6. The API stays private either way: the service has no public
domain or TCP proxy, which boot still refuses.

## 8e — unreadable properties hide the note

8a had two outcomes for a note's properties: opted in or not. 8e adds
folder rules, and with them a third question: may a folder rule decide
this note? vaultd's `note_mark` answers `none` (yes) only when the note
plainly says nothing: no leading fence, an empty block, or a mapping
with no `anchor` key. Everything that *might* have said something is
`unknown`, which hides the note whatever its folder says: an unclosed
fence, a block over 4 KB, a byte-order mark before the fence, an alias,
a duplicate key, a non-mapping, a non-string `anchor`, or a file that is
not UTF-8. So does any value other than the four Anchor knows
(`never`, `personal`, `knowledge`, `read`), including `Knowledge`, a
typo and `settings`.

**Why:** a Sync merge that leaves `anchor: never` twice must not turn a
note in a knowledge folder visible. Reading "I cannot tell" as "no
opinion" would do exactly that.

**This would be wrong if** people routinely kept broken YAML in notes
they want read. `/vault` counts them as «неизвестная метка», so they are
visible as a number, and fixing the note brings it back.

## 8e — a conflict is a property looser than its folder

The plan says `/vault` counts each disagreement. `effective_class`
counts one only when the property is *looser* than the folder: a
`knowledge` note in a personal or never folder, or a `personal` note in
a never folder. That is the case where your own word was not followed.
A stricter property, `anchor: never` on one note inside a knowledge
folder, is the ordinary way to carve out an exception, and counting
those would bury real conflicts. A legacy `anchor: read` in a never
folder counts as a conflict too, since it reads as personal.

## 8e — the settings file

`Anchor/settings.md` fails closed, as the plan says, and 8e decides what
"unusable" covers beyond the plan's list:

- **An unknown key is invalid.** A typo like `never_folder:` would
  otherwise silently drop every never-rule, which is the one failure
  the fail-closed rule exists to prevent.
- **A list that is `null`** (`never_folders:` with nothing after it) is
  invalid, not empty. The template writes `[]`.
- **A folder entry** must be a non-empty string with no leading or
  trailing `/`, no backslash or NUL, no empty, `.`, `..` or dot-segment.
  A trailing slash is refused rather than trimmed: every silent repair
  of the file is a guess about what you meant.
- **A symlink, a folder or a non-regular file** at that path is invalid,
  not absent. The same goes for a read error.
- **The file is never listed, never served and never writable.**
  `GET /v1/file` refuses it by name, before reading it.

The shipped template (`docs/vault/settings.md`) is parsed by a vaultd
test, so its Russian comments cannot push it past the 4 KB frontmatter
cap unnoticed.

## 8e — never-rules match in any case

Folder names are compared segment by segment after NFC. `never_folders`
are also compared casefolded; `personal_folders` and `knowledge_folders`
are not. A never-rule typed as `life/diary` for a folder named
`Life/Diary` should still hide the diary, and one that matches too much
only hides more. A readable rule that matched in any case could reveal
a folder you did not name.

## 8e — the migration refuses rather than guesses

`c3e8f5a1d2b6` stops if `vault_chunk` has rows, as the plan asks, and
also if any `vault_file` row has `role='note'`. The new CHECK requires
every note row to carry a class, and 8e will not pick one. Nothing on
`main` writes either (checked in code, not production data), so both
refusals should never fire. If one does, the message names the table,
and deleting the rows by hand is safe: both are derived from the vault,
and 8d rebuilds them. `tests/test_vault_notes_migration.py` runs the
migration on its own throwaway database and proves both refusals.

The debug views follow the plan: `debug.note_chunk_personal` and
`debug.note_chunk_knowledge` carry `id, file_id, ord` and the text's
length, without the heading length `debug.vault_chunk` had, and
`debug.vault_file` gains `note_class`. `debug.user_state` does not gain
`notes_consent`: the plan did not ask for it, and that view never
carried the vault's columns.

## 8e — consent is checked inside the access modules

The plan puts consent at the callers: 8d indexes and retrieves only
while `notes_consent` is on. The access modules check it as well.
`search` joins `user_state` and returns nothing without consent, in the
same query. `replace_chunks` raises `NotesConsentOff`. 8d's callers will
still check first. This is the floor under them, so a caller that
forgets cannot read or write a note without consent.

`/vault notes off` deletes the note file rows, which cascade to both
chunk tables, and sets the flag, in one transaction. It never has to
touch a chunk table by name.

## 8e — `search` has no rank threshold yet

`search` returns every match, best first, up to `limit`. The plan's
per-class thresholds (`PERSONAL_MIN_RANK`, `KNOWLEDGE_MIN_RANK`) are to
be measured in 8d, as 2b measured trigram retrieval. Inventing a number
now would be a threshold nobody measured. Nothing calls `search` in 8e.

## 8e — the per-class settings exist before anything reads them

8a's rule was that no setting exists that does nothing.
`VAULT_KNOWLEDGE_ENABLED`, `VAULT_PERSONAL_ENABLED` and the two
`*_IN_PROMPT` caps break it, because the 8e plan asks for them to be
declared and validated now. Both switches default to off. The caps are
bounded by a constant (`NOTES_IN_PROMPT_MAX`, 5), checked at boot in
every mode, so a pasted variable cannot flood a prompt.

## 8e — `/vault` reads the manifest, in `status` mode too

8a pinned that `status` mode makes one request, `GET /v1/status`. With
notes consent on, `/vault` now also makes one `GET /v1/manifest` to
count notes by class, in every mode but `off`. Without it you could not
check your classification until mirroring. The paths in the response
are counted and dropped in `app/vault/status.py`, and nothing is
logged but an error code. With consent off, no manifest is requested.
`/state` is unchanged. `tests/test_vault_commands.py` pins both cases
for every mode.

**This would be wrong if** a large manifest made `/vault` slow. It is
one request under the client's 5 s timeout, and a failure only drops
the notes line.

## 8e — `/vault`'s labels are split

The plan's line put conflicts, `anchor: read` and unknown values all
under «не прочитано». Only an unknown value is actually unread: a
conflicting note and a legacy note are both read, as personal. The line
therefore says «проверить: конфликт N, anchor: read N» and «не
прочитано: неизвестная метка N». Only nonzero parts are shown. The reply
to `/vault notes on` is the plan's text without its Markdown backticks,
since every reply is plain text.

## 8e — an old vaultd behind a new bot fails closed

The bot now requires `class` on every note entry and a valid `summary`
on every manifest. If the bot deploys before the vault service, each
manifest is a protocol error (`bad_response`) until vaultd redeploys:
mirror passes fail and retry each minute, and `/vault` drops its notes
line. That is the intended direction. The bot never falls back to
treating an unclassified note as readable. Both deploy from the same
merge, since the vault's watch path `/vaultd/**` matches.

## 8e — the manifest cache kept only what it listed

vaultd's manifest evicted from its cache every path it did not list, so
a note that was not opted in was re-read and re-hashed on every scan.
8e needs the opposite: a settings edit must reclassify notes without
re-reading them. So every note the scan considered stays cached, listed
or not. `test_editing_settings_reclassifies_without_rereading_notes`
checks `last_reads == 0` across four settings changes.

## 8e — `docs/privacy.md` was a line short

The English privacy note had no line for the planner, which
`PRIVACY_TEXT` has carried since P4. 8e adds that line along with the
notes line, and `tests/test_privacy.py` now checks that the two have the
same number of lines and that both mention Obsidian. `PRIVACY_TEXT` is
at 10 lines, the ceiling its own test allows.

## C1 — one column, not two

The connector plan's C1 adds `access_grant.client` and `connection_id`.
`connection_id` references `oauth_connection`, which C2 creates, so C1
adds only `client` (default `grok`, CHECK `in ('grok','claude')`) and
the pairing CHECK `(client = 'grok') = (token_sha256 is not null)`.
`token_sha256` stays NOT NULL, so the two checks together refuse any
`claude` row. C2 makes the token nullable in the same migration that
adds `connection_id` and its check. Until then the database, not the
code, keeps a Claude grant from existing. `debug.access_grant` gains
`client`.

**This would be wrong if** C2 needed Claude rows before its own
migration, which it cannot: a window needs a connection.

## C1 — the grant lookup reads only Grok's rows

`grants.find_active_grant` now also filters `client = 'grok'`. No other
row can exist yet, so it changes nothing today. From C2 it means a token
hash can never open a Claude window, whatever ends up in
`token_sha256`.

## C1 — an unknown tool stays a protocol error

The shared core takes the refusal as a parameter: Grok's JSON-RPC
`-32602`, or Claude's tool result with `isError: true` and «Доступ
закрыт. Открой его в Telegram: /claude». The parameter covers only a
**known** tool that the reader may not use now (no window, or a scope
outside it). An unknown tool name or malformed arguments are a `-32602`
for both clients, because that is what MCP specifies for them and there
is no window a user could open to fix it. `tools/list` follows
`Reader.listed` and `tools/call` follows `Reader.grant`, so a
connection's cached tool list and its current window may differ, as
plan section 6.2 requires.

## C1 — `access_grant` stays out of `/export`

Plan section 7 says `access_grant` "stays exported, now with `client`
and `connection_id`". It never was: `tests/test_export.py` has listed
it in `NOT_EXPORTED` ("token hashes and grant bookkeeping, not user
data") since Grok shipped. C1 keeps it out, which keeps less, and
changes nothing in the export. C2 adds the `oauth_*` tables to the same
list.

## C2 dry run — a probe, because only a server can observe claude.ai

C2 may not write OAuth code before plan section 11 is answered, and
claude.ai's discovery, registration and authorize requests can only be
seen by a public server that answers them. `app/web/oauth_probe.py` is
that server. It sits behind `CLAUDE_OAUTH_PROBE` (off | both | cimd |
dcr) and is refusing by construction:
- `/mcp/claude` is always 401;
- authorize shows a page and never redirects, so no code, token or connection can exist;
- it writes no row and sends no Telegram message;
- its imports are pinned to aiohttp and `app.config`.

Two deviations from the approved sketch, both toward seeing more without granting more:
- **DCR registration answers 201** with one fixed public `client_id` (`anchor-dry-run`, stored nowhere) instead of refusing. Otherwise claude.ai would stop before authorize, and the DCR run could not show its `resource` and PKCE shapes.
- **`/.well-known/...` paths the probe does not serve are logged by path,** so a discovery URL we did not expect still shows up.

It is registered before Grok's `/mcp/{token}`, which would otherwise match `/mcp/claude` and 404 it. C2 replaces the module and removes the setting.

**This would be wrong if** claude.ai behaved differently against a
server that later issues tokens. The registration, callback and
`resource` shapes are request-side and do not depend on that. The
token-side questions (§11.4, §11.5) are deferred to C2's manual check
for exactly this reason.

## C2 dry run — a client_id URL is logged only on claude.ai

The probe logs a `client_id` URL's host always, and its path only when
the host is `claude.ai` or `claude.com` (the user's choice). That
document is Anthropic's public client metadata, and C2 must pin its
exact URL on an allowlist. A `client_id` on any other host is a
stranger's input: its host is logged, its path is not. No other value
reaches a log line: parameters and headers appear by name, and
everything else is a closed vocabulary or a boolean.
`tests/test_research_isolation.py` forbids a log key named for free
text ("path" among them), so `client_id_path` is a named, commented
exemption there. It goes when C2 removes the probe.

## C2 prep — Railway's http log is where the Grok token leaks (§11.7)

The plan asked whether `mcp__Railway__http-requests` reveals request
paths. From the tool's own description, it does not: it returns counts
per status class, and `path` is only an input filter. It stays allowed.
The leak is next to it. `mcp__Railway__get-logs` with `types: ["http"]`
returns Railway's edge log: method, **path**, status and timing
(docs.railway.com/cli/logs#http-logs). That tool was allowed, so Grok's
`/mcp/<token>` was readable from Claude Code. The guard hook now blocks
`get-logs` whenever `types` includes `http` (any case, or a malformed
`types`). Nothing was called to confirm this; the finding is from the
documentation, as the plan asked.

## C2 prep — the guard blocks every "anchor…" server

The plan's pattern `(?i)^mcp__(?:claude_ai_)?anchor\w*?__` also matches
an unrelated server named, say, `anchorage`. That is kept: over-blocking
a stranger costs a denied call, while missing a renamed Anchor costs
the dialogs. Any `mcp__*` tool whose own name is one of Anchor's read
tools is blocked too, whatever its server is called.

## C2 — the dry run's answers (constants)

The probe (`app/web/oauth_probe.py`) was run against claude.ai twice on
2026-09-25, advertising `both` and then `cimd`. The runs matched request
for request (docs/claude-connector-dry-run.md, "Results"). What C2
builds on:

- **Registration is CIMD, and only CIMD.**
  - The authorization-server metadata advertises `client_id_metadata_document_supported: true`. It has no `registration_endpoint`, and there is no `/oauth/register`.
  - claude.ai chose CIMD even when DCR was offered, and works with CIMD alone. So the plan's §7 `oauth_client` table is not created.
- **`CLIENT_ID = "https://claude.ai/oauth/mcp-oauth-client-metadata"`** is the only accepted `client_id`.
  - The document is never fetched: no request is made to a URL a client supplied.
  - The `redirect_uris` it would list are pinned in code instead.
  - If claude.ai moves the document, connecting fails closed with «Клиент не распознан».
- **`REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"`,** matched byte for byte (§11.2 confirmed).
- **`resource` is sent, and sent exactly** (§11.3). The plan's tolerance for scheme or host case and for a trailing slash stays; it costs nothing.
- **`scope` arrives as `anchor.read`, and `state` is always present.**
- **Discovery** starts from the 401's `resource_metadata` (the path-suffixed RFC 9728 URL), then the root RFC 8414 document. No OpenID discovery was attempted. The root RFC 9728 copy was never requested; C2 serves it anyway, as plan §4 says.
- **Authorize repeats.** The same authorize request arrived five times within three minutes, from reloads and repeated Connect presses. Each creates its own pending request, under the caps of 5 per IP and 20 in total. A later request never invalidates an earlier one; only the one whose code is typed is approved.
- **There is no per-surface switch (§11.6).** claude.ai offers no way to keep a connector out of Claude Code sessions or routines. The fences are the ones plan §6.3 names: this repo's guard, short single windows, and a Telegram notice for every read.
- **Not answered by the dry run** (§11.4 retries, §11.5 `isError` and 401 mid-chat): these stay in C2's manual check, before `CLAUDE_ACCESS_ENABLED` stays on.

**This would be wrong if** claude.ai changed its metadata URL or its callback. Both would then fail closed, visibly, at connect time, and the fix would be one constant.

## C2 — the probe is gone, and what replaced its choices

C2 deletes `app/web/oauth_probe.py`, `CLAUDE_OAUTH_PROBE`, the probe's
log keys and the `client_id_path` exemption in
`tests/test_research_isolation.py`. The real server keeps one shape
from the probe: it logs a route and an outcome, never a value.

## C2 — no `oauth_client` table, and `oauth_token.request_id` is SET NULL

Registration is CIMD only, and the one accepted client id is a
constant, so the plan's DCR table is not created. The plan made
`oauth_token.request_id` cascade on delete, but requests are swept after
a day and tokens live 30. With CASCADE, the retention sweep would have
deleted live tokens. It is `ON DELETE SET NULL`: replay revocation only
needs the request during the minutes after its code is used.

## C2 — the token endpoint accepts an absent `resource` or `client_id`

At the token endpoint, `resource` may be absent: the code, or the
refresh token, is already bound to it. If present, it must name
`/mcp/claude`. On refresh, `client_id` may likewise be absent, and
must match if present. The code exchange always requires it. Refusing
the absent case would gain nothing, since the binding is already
stored, and could break claude.ai's refresh, which the dry run could
not observe. A *mismatch* is refused everywhere.

## C2 — the reply to `/claude connect` says «Подтверждено», not «Подключено»

The plan's reply was «Подключено. Старое подключение (если было)
закрыто.» But approving a code does not yet create the connection:
claude.ai must still collect the code and exchange it, within 60
seconds. The old connection closes at that exchange. The reply
therefore says «Подтверждено. Вернись в браузер: claude.ai завершит
подключение сам, а старое подключение (если было) закроется».

## C2 — one browser, one binding cookie

The dry run saw the same authorize request arrive five times in three
minutes, from reloads and repeated Connect presses. If each request set
a fresh `__Host-anchor_oauth` cookie, the older waiting pages in that
browser would lose theirs and stop working. A request that arrives with
a well-formed cookie reuses it: the pending entry stores its hash, and
the cookie is not reset. A different browser still gets its own cookie
and cannot poll another browser's request.

## C2 — the per-address cap uses the last `X-Forwarded-For` entry

Railway's edge appends the real peer to `X-Forwarded-For`. Earlier
entries are whatever the client sent. The per-address cap of 5 pending
requests therefore counts the last entry; a spoofed leading entry
changes nothing (tested). The total cap of 20 holds regardless.
Someone who fills it can only delay a connection by 10 minutes.

## C2 — the `/claude connect` lockout lives in memory

Five wrong codes in an hour lock `/claude connect` for an hour. The
counter lives in the pending store's memory. A restart resets it, which
is the web passphrase limiter's trade-off (app/web/ratelimit.py). A
guesser cannot trigger a restart, and after one there are no pending
requests left to guess anyway.

## C2 — `/revoke` keeps Grok's text when only Grok was open

`/revoke` now closes Claude windows too. When it closed Grok grants
only, it answers with Grok's existing text, which also says the link is
dead. Otherwise it answers «Доступ закрыт: Grok (n), Claude (m).».
This keeps `tests/test_grok_access.py` unedited, and each reply says
what actually happened. The Grok picker's «Сейчас открыто» now lists
Grok grants only.

## C2 — the flag off revokes at startup

"Turning the flag off revokes every connection" is implemented in
`run_startup_tasks`: when `CLAUDE_ACCESS_ENABLED` is false, it revokes
every connection and token and closes every Claude window. A flag
change needs a redeploy anyway, so the revocation happens before any
request is served. Turning the flag back on then finds nothing to
revive (tested).

## C2 — one PendingStore, shared

As with the web UI's `CodeStore`, `main()` builds one `PendingStore`
and hands it to `build_router` (for `/claude connect` and `/delete`)
and to `build_webhook_app` (for `/oauth/authorize`). `/delete` now
clears it, alongside the WebHub. Before, the web `CodeStore` was
cleared only by `/weblogout`; that is noted here and left as it was,
outside C2's scope.

## C2 fix — one PendingStore, really (and the code on a Russian keyboard)

In production, `/claude connect <code>` always answered «Код не найден
или устарел». `build_webhook_app` registered the authorization server
with `claude_pending or PendingStore(clock)`. Because `PendingStore`
has `__len__`, an empty store is falsy, so at startup `or` built a second
store. `/oauth/authorize` filled that second store, and `/claude connect`
searched the one `main()` gave the dispatcher. The tests missed it
because they handed one store to both sides directly.

The fix has three parts:
- an explicit `is not None`;
- `PendingStore.__bool__` returns True, so an empty store can never be falsy again;
- `tests/test_claude_wiring.py` builds both sides through `main.build_webhook_app` and `main.build_dispatcher`, from one empty store, exactly as `main()` does.

`match()` also maps the Cyrillic twins of the code's letters (А В Е К
М Н Р С Т У Х) to Latin before comparing. A code typed on a Russian
layout is otherwise unmatchable and counts toward the lockout. It is
still one exact, constant-time match against a live code. A Cyrillic
letter that is not a look-alike still matches nothing.

## C2 — first contact: the connector surfaced in Claude Code

The first real connection (connection #1, 2026-09-25) was named `anc`
in claude.ai. Within seconds, the Claude Code session that built it was
offered `mcp__anc__get_memory`, `get_journal`, `get_dialogs` and
`get_state`: plan section 6.3's scenario, now observed rather than
assumed. That session never called them.

The guard hook was already the layer that caught them. It matches
Anchor's tool names under any server name. `.claude/settings.json`
denied only `mcp__Anchor` and `mcp__claude_ai_Anchor`, so it now also
denies `mcp__anc` and `mcp__claude_ai_anc`, and `tests/test_claude_guard.py`
pins those names. `docs/claude-connector.md` now says to name the
connector `Anchor`: an unknown name is still caught, but only by the
hook's tool-name rule. This also settles the rest of section 11.6: a
cloud session shows a connector as `mcp__<its name>__<tool>`.

## `/delete` voids pending web login codes too

`/delete` truncated `web_session` and closed the web hub, but the web
UI's in-memory `CodeStore` kept any pending login code. A code issued
just before `/delete` could still open a fresh session after it. The
handler now clears it, next to Claude's pending requests
(`tests/test_claude_access.py`).

## Button menus dispatch to the existing handlers

*Amended 2026-10-25: the sensitive acts below became confirmed, Telegram-only buttons; see «Menu redesign».*

`/menu`'s buttons call the same nested handlers `/checkin`, `/quiet`,
`/focus` and the rest already are, with a built `CommandObject` where
one takes arguments. Every effect, audit row and `_once` replay gate
stays in one place; a button press is its own `update_id`, so the gates
work unchanged. `app/tg/menu.py` only decides whether a button exists
(`action_available`, called both when drawing and when a press
arrives), and the router asserts its dispatch table names the same
actions.

`/export`, `/delete`, `/grok` and `/planner_link` are not in the menu,
and a forged `mn:a:export` answers stale. The web ingress blocks those
commands by name; a menu callback would be a way around that first
layer, leaving only the handlers' own `is_web_sink` guard. `/grok`
opens read access to everything and stays a typed act. Commands that
need typed text (`/due`, `/remember`, `/tz`, ...) are left out too, and
a bare `/due` clears the main action rather than showing it.

## One reply-keyboard button, not a full reply keyboard

A reply-keyboard button sends plain text, indistinguishable from typing,
so each one needs its own handler ahead of the persona turn or it
becomes a chat line. `/start` attaches one persistent `☰ Меню` button
(one such handler, tested for zero model calls); everything past it is
an inline keyboard, whose presses are callbacks. A full keyboard would
also sit under every turn of a chat that is meant to be talked to.

## `/state` is a rich message

Bot API 10.1's rich messages let `/state` be two compact tables (the
core facts, then today's spend and proactive messages) and a collapsed
«Система» block, with a `🔄 Обновить` button that edits the same
message. Timestamps are `date_time` rich text (9.5), so the client
renders them in the reader's locale and the last check-in and the
footer stay relative and current. Each keeps the old string as its
fallback text. The plain view's «Локальное время» line is dropped: a
frozen clock reads stale in a message meant to be refreshed.

`_format_state` and `app/tg/state_view.py` share the helpers that decide
what each line says, and `tests/test_state_view.py` checks every plain
value appears in the rich view. The web chat keeps plain text, since
its sink only understands text messages. A `TelegramBadRequest` on send
or refresh falls back to the plain text, so `/state` is never silent.

## `/menu` is a rich message with in-body buttons

*Amended 2026-10-25: the sensitive acts below became confirmed, Telegram-only buttons; see «Menu redesign».*

`/menu` gets the same Bot API 10.1 upgrade `/state` did, but with the
buttons themselves inside the message body (`InputRichBlockButtons`/
`RichMessageButton`) rather than a separate `reply_markup`, since 10.1
lets a button block sit anywhere blocks can -- there is no longer a
reason to keep the picture and the controls in two different API
concepts. `app/tg/menu.py` builds one neutral `Section` spec per screen
(a title, an optional hint, an optional status table, and rows of
buttons) and both `render()` (the old plain `(text,
InlineKeyboardMarkup)` pair) and `render_rich()` draw from it, so the
two can never show a different set of buttons for the same settings.
`render()` stays in use for two audiences that never see rich blocks
at all: the web chat (`app/web/sink.py` only understands plain
`SendMessage`/`EditMessageText`) and, for real Telegram clients, the
fallback a `TelegramBadRequest` on send or edit drops back to --
covering both an actual rejection and a pre-upgrade plain menu message
someone taps a button on later. `app/tg/router.py`'s `_show_menu` is
the one place that picks a path and keeps `menu.render`/`render_rich`
from drifting on what each caller passes them.

The new "📚 Хранилище и знания" section moves the existing `vault`
status button out of "Данные и доступ" and adds a status table (mode,
the knowledge/personal flags, notes consent, and -- Telegram only, with
`CLAUDE_ACCESS_ENABLED` -- Claude's library read/write state) plus two
state-dependent toggle pairs: `notes_on`/`notes_off` for
`/vault notes on|off`, and `lib_write_on`/`lib_write_off` for
`/claude library write on|off`. Only the button matching the *current*
state is ever drawn -- never both "on" and "off" for the same switch --
so a tap always reads as "do the thing", not "pick a side that might
already be true". Both pairs are buttons now, not just typed commands,
because both are fully reversible (`/vault notes off` deletes only a
rebuildable index; `/claude undo` can restore whatever the write switch
let Claude change) and `notes_off`/`lib_write_off` get Bot API 9.4's
`danger` style for exactly that reason, `notes_on`/`lib_write_on` get
`success`. The write toggle stays Telegram-only, mirroring `/claude`
itself (`claude_command`'s own `is_web_sink` guard) and gated the same
way in `menu.action_available`, since it opens the same code-approval
surface a stolen web session must never reach. `grok`, `export` and
`delete` are still excluded from the hub entirely -- see `app/tg/
menu.py`'s own docstring on `ACTIONS` for why each one stays a typed,
deliberate act instead of a button two taps deep.

## `/menu` becomes the settings hub

*Amended 2026-10-25: the sensitive acts below became confirmed, Telegram-only buttons; see «Menu redesign».*

An audit of what the bot stores against what `/menu` could reach found
the controls were there but scattered: a "Режим" section held focus and
pause as *both* on and off buttons with no hint of which was current,
quiet had no way to tell whether it was on, the planner's on/off switch
and Claude's library *read* switch had no button at all, and one real
setting had no writer: `intensity`. Plan §13 lets only commands,
buttons, pause handling or check-in logic move it, but nothing but a
soft pause word ever did -- and that only ever lowers it -- so once
lowered it could not come back up without a SQL edit.

- **`/intensity 1-5`** (`commands_core.set_intensity`, source
  `command`) is that missing writer. It raises rather than clamps on an
  out-of-range value: the command checks its argument first and the
  menu only ever sends 1-5, so a bad value reaching the core is a bug.
  The extractor still cannot reach it (no import, same as before).
- **The hub shows state before it offers actions.** Main and
  "⚙️ Настройки" open with a status table (bot active/paused, quiet
  until, focus, intensity, and the main action on main), read fresh by
  `router._menu_view` on every render. Every switch draws only the
  button that changes the current state, and after a press the router
  re-renders the section it lives in (`menu.REFRESH_SECTION`) -- one
  generic step instead of the vault toggles' own ad-hoc re-render.
- **Intensity buttons carry their target.** "🔽 Мягче → 2" sends
  `int_2`, not "minus one", so a stale or doubled tap lands on the
  number the button showed.
- **Navigation.** Every section ends with "‹ Меню" and "✕ Закрыть",
  and every section is one tap from main and reachable only from there,
  so "back" always means one place. Sections that only lead somewhere else were folded away
  ("Режим" is gone), and "🗓 Планер" joins "📚 Хранилище" as a
  connection section with a status table and the sync switch.
  `/planner_link` stays typed for the same reason `/grok` does.
- **Typed-only commands are named, not hidden.** The settings card says
  how to change the time zone and the main action; the data card names
  `/export`, `/delete` and `/grok`. None of them become buttons -- the
  reasons in `menu.py`'s `ACTIONS` comment still hold.
- **Deploy-level schedule is shown, not editable.** Night quiet hours
  and the morning/evening times are `Settings` values; the settings card
  shows them so the user knows when Anchor speaks. Making them per-user
  would need new columns and changes to the outbound gate, so it is left
  for its own change.

## 8c — `/forget` forgets the whole lineage (§18.1)

Settled: `/forget` and deleting a fact file agree. `memory.forget`
is now a thin wrapper over `memory.forget_lineage`, which resolves any
id forward to the head, then deletes the head and every predecessor.
It writes one `state_change` row (`old_value` = the head's id, no
text). A corrected fact's old text no longer comes back when the
correction is forgotten, whichever path forgot it.
`test_forget_the_head_of_a_chain_clears_the_pointer` still pins
`hard_delete`'s own single-row relink. `forget` no longer calls
`hard_delete`, and the new behaviour is pinned by
`test_forget_the_head_of_a_chain_forgets_the_whole_lineage` and
`tests/test_forget_lineage.py`.

The web panel's «Забыть» dialog used to warn that an earlier version
«снова станет активной». It now says the earlier versions are
forgotten with the record.

## 8c — `FORGET_PROTECTED` covers the whole lineage

"8b on main" kept `main`'s refusal to forget a fact behind an adopted
technique. Before, only the row being deleted was checked, because
`hard_delete` could relink a card to the successor. `forget_lineage`
deletes the whole chain, so no successor is left to relink to. It
refuses if an adopted card points at *any* row in the lineage, and
nothing changes. This also closes a case that used to succeed: an
adopted card on a predecessor was silently moved to the successor
when the predecessor was forgotten. That forget is now refused.
A non-adopted card pointing into the lineage has its pointer cleared,
because `study_card.memory_id` has no `ON DELETE`. `cards.adopt` never
produces such a card; the clear is defensive. No migration: the
`forgotten` card status stays dropped, as "8b on main" decided.

## 8c — the vault's safety limits are constants, not settings

Plan §3 lists `VAULT_DELETE_GRACE_S`, `VAULT_SYNC_WARMUP_S`,
`VAULT_MASS_DELETE_MAX` and `VAULT_HOLD_TTL_DAYS` as environment
variables. Each is a floor or ceiling on forgetting facts or accepting
a rule, and a deploy must not be able to loosen one. They are
constants in `app/vault/limits.py`: 600 s, 300 s, 3 per rolling hour,
7 days, plus the 300-character fact cap. This is the same call as
"8a — limits that are constants, not settings".
`tests/test_vault_limits.py` pins the values and that `Settings` has
no such fields.

## 8c phase B — identity resolution looks up a row by path first, then by lineage

Plan §7.1's table resolves a-e in order, but only b-e need `anchor_id`
at all: "a row exists for this path" is answered by `path`, not by
`anchor_id`, so a corrupt or missing `anchor_id` never stops case (a)
from applying. `app/vault/ingest._resolve_identity` therefore checks
the path first. For b/c/d it walks `anchor_id` forward through
`Memory.superseded_by` to the lineage's current head, then looks for a
*tracked* `vault_file` row on that head. No Memory row at all with
that id (forgotten, i.e. `/forget` or a vault delete already ran) is
case (d), same as a Memory row that exists but has no tracked file yet
(render hasn't caught up with the write cap) — both "ignore anchor_id,
treat as new" the same way, since neither names a file this pass can
claim. An `anchor_id` of the wrong YAML type (a string, a float) is
folded into "no anchor_id" for identity purposes only; the type check
itself still quarantines `bad_type` once a row is chosen, so a
malformed id never corrupts a lineage, it just always resolves as a
new fact that gets quarantined immediately.

## 8c phase B — `technique` is parseable, refused only where the DB says so

Plan §7.1 lists `technique` as a `bad_kind` case in the same breath as
the four vault-writable kinds, but also requires "editing a
technique's text is allowed" — which needs a *parsed* `ParsedFact`
with `kind="technique"` to reach the three-way apply at all.
`ingest.parse_fact` therefore accepts all five `memory.KINDS` values,
including `technique`; the refusal ("the vault can neither create a
technique nor convert to/from one") is enforced in `ingest_file`,
which is the only place that knows whether a row already exists and
what its current `kind` is. A brand-new file (case d/e) with
`kind: technique` is refused there; an existing row's `kind` changing
to or from `technique`, compared against the *head*'s kind (not the
three-way base), is refused there too. Comparing against the head
rather than the base means a stale file that still says `technique`
from before a database-side kind change is not itself an error — only
an actual attempted conversion in this pass is.

## 8c phase B — the pin-cap exception to "quarantined rows are never rewritten"

Plan §7.1 says a `pin_cap` refusal clears `render_digest` "so the next
render puts the property back", and §7.3 separately says quarantined
rows are never written except for exactly this case. The two render
functions (`_render_facts`, `_write_fact`) therefore carry one
deliberate carve-out: a row with `state="quarantined"`,
`reason="pin_cap"` and `render_digest is None` is rendered like an
`ok` row (the file is rewritten to put `pinned: false` back), but its
`state` is left `quarantined` afterward — the rewrite is not a
"fixed" event the way an sha-change re-ingest is. Every other
quarantine reason is inert until the file changes again.

## 8c phase B — a `mass_delete` revert's `restore` state resolves within the same pass

Plan §8's table says a `mass_delete` revert puts rows into `restore`,
"the files come back on the next render" — read literally as the
*next pass*. In this build a hold is decided by a separate call
(`holds.decide`, from the Telegram layer in phase C) between passes,
so in practice the revert and the recreation are already two different
events in time. But the deletions-vs-render ordering inside one pass
(§7's step list has deletions before render) means a `FORGET_PROTECTED`
refusal — which also produces a `restore` row, from inside the same
pass that discovered the refusal — gets its file back before that
pass even returns. `tests/test_vault_deletions.py`'s protected-forget
test asserts the single-pass behaviour rather than assuming a second
pass is needed; nothing stops a second no-op pass either, since
`_render_facts`' restore branch is idempotent.

## 8c phase B — a `pin_cap`/`duplicate_file`/`technique`/`bad_*` quarantined row is never swept as "forgotten"

`_render_facts`' pre-existing "forgotten facts" loop (8b) deleted any
`vault_file` row with `memory_id IS NULL` that was not `held`, on the
assumption that the only way to reach that state was `/forget`'s
`ON DELETE SET NULL`. 8c's ingest creates rows with `memory_id NULL`
for a different reason — a quarantined file that never got a memory of
its own (a duplicate, a new technique, a bad-kind file) — and the old
loop deleted those too, silently discarding the quarantine and the
file's row on the very next pass. The loop's skip condition now also
excludes `state="quarantined"`; a proper "the memory this row pointed
at is gone" cleanup only ever applies to a row that used to be `ok`.

## 8c phase B — `MEMORY_WRITERS` in `tests/test_vault_isolation.py` narrows to the three, not zero

8b's AST check failed closed by forbidding every memory-writing name
anywhere in `app/vault/`, because nothing in 8b's mode dispatch called
any of them. 8c's `ingest.py`, `deletions.py` and `holds.py` now call
`write_memory`, `set_pinned` and `forget_lineage` by name — exactly the
three plan §13 allows — regardless of which mode is configured at
runtime; whether a given call site actually *executes* in `mirror`
mode is a property of `run_vault_sync`'s dispatch, not of what names
appear in the source, so it cannot be an AST check. The rewritten test
keeps failing on the two names 8b forbade outright (`hard_delete`,
`add_pending`) and leaves "mirror applies nothing" to
`tests/test_vault_sync.py`'s own behavioural tests, which is what it
was actually testing all along.

## 8c phase B review — five bugs, fixed with their own tests

A review of phase B found five real bugs, each fixed and each pinned by
a new test proven against a deliberate breaking edit:

1. **A new fact's `pinned: true` bypassed the pin cap.** `ingest_file`'s
   new-fact branch called `write_memory(pinned=parsed.pinned)` directly,
   which has no cap of its own -- only `set_pinned_capped` and 8c's own
   pinned-edit path check `count_pinned`. Fixed: a brand-new file with
   `pinned: true` past the cap is quarantined `pin_cap` and writes no
   memory at all, same refusal shape as an edit that would cross the cap.
2. **A quarantined new file could never recover.** A row created for a
   first-sight quarantine (`bad_type`, `too_long`, `technique`,
   `duplicate_fact`, `pin_cap`...) has `memory_id NULL` by construction --
   there is no memory yet. The existing-row branch read `memory_id NULL`
   as "forgotten" (`/forget`'s `ON DELETE SET NULL`) and skipped it
   forever, so fixing the file on disk never did anything. Fixed:
   `ingest_file` now recognises "quarantined and memory_id NULL" as a
   distinct case and reuses that row as the new fact once validation
   passes, rather than treating every `memory_id NULL` row as forgotten.
3. **The three-way base trusted a hand-edited `anchor_id` from any
   lineage.** If a file's `anchor_id` was edited (by hand, or by copying
   another file's frontmatter) to name a row from an unrelated lineage,
   every field read as "changed" relative to a stranger's text, and the
   merge would supersede the head with content the user never wrote.
   Fixed: the base is only trusted when it actually leads to this file's
   head (`_head_of(base_id).id == head.id`); otherwise the merge falls
   back to file-vs-head, the same degeneration already used when the
   base row is gone outright.
4. **A rule-hold confirm that duplicated another active fact discarded
   the user's yes.** `write_memory` returning `None` (near-duplicate) was
   not checked in `holds._apply_rule`: for an edit, the row went back to
   `ok` with the old text kept silently; for a new file, the row's
   `memory_id` stayed `NULL` and the render pass's normal "memory is
   gone" cleanup deleted the file the user just confirmed. Fixed: both
   paths quarantine the row `duplicate_fact` instead. The hold's own
   `status` stays `confirmed` (the button press was real), but `decide`
   reports a distinct outcome, `DUPLICATE_RESULT`, so a caller (phase C)
   can tell the user why nothing changed.
5. **`VaultHold.created_at` came from the database's `now()`, not the
   `Clock` `expire_holds` compares it against.** A `FrozenClock` set far
   from real wall-clock time (a test, or a resumed pass after a long
   pause) could never open a hold `expire_holds` would ever find due.
   Fixed: `open_rule_hold` and `open_mass_delete_hold` now take `clock`
   and stamp `created_at` from it explicitly, threaded through from
   `ingest.py` and `deletions.py`, both of which already carry a `Clock`.

## 8c phase B review — every test proven by a breaking edit

The review also asked for the breaking-edit proof (make it fail, then
revert) on every test added in this phase, not just the ones from the
first pass -- about 80 across `test_vault_ingest.py`,
`test_vault_holds.py`, `test_vault_deletions.py` and
`test_vault_privacy_logs.py`. All of them were proven; the full table is
in the hand-back report for this round rather than here, since it is a
one-time record of *how* each test was checked, not a design decision
future readers need. Two things worth recording because they are
decisions, not just checklist items:

- **The journal hand-edit test needed a stronger breaking edit than
  disabling the `diverged` state.** Simply skipping the `state =
  "diverged"` assignment left the file protected anyway, because the
  next write still had to pass compare-and-swap against the *stale*
  `disk_sha256` recorded before the hand edit -- so it always got a 412
  and never overwrote anything, accidentally. The breaking edit that
  actually exercises the "never touch it again" guarantee is one that
  also adopts the user's new hash (`row.disk_sha256 = entry.sha256`)
  before falling through to write, which lets the CAS succeed. Recorded
  here so the next person extending `_render_journal` does not "fix" a
  false positive and quietly remove real protection.
- **A crash between `write_memory` and the shared `vault_file` commit**
  has no reachable code path to break inside `ingest.py` itself, because
  the sharing *is* "don't call `session.commit()` in between" -- there
  is no separate line to disable. Its test therefore proves the
  invariant directly against `write_memory(commit=False)`'s own
  contract (insert a memory, add a row, raise before the shared commit,
  confirm both roll back), and the breaking edit is inserting an early
  `commit()` into the *test* to show a real implementation bug would
  have left the memory row behind.

## 8c phase C — notices, holds' Telegram side, `v:`, and `/vault`'s problem list

Everything the plan (§8) leaves to the bot rather than `app/vault/`:
the at-most-one-per-pass notice, sending a pending hold's card, the
`v:y:`/`v:n:` callback, and `/vault`'s "Требуют внимания" list.

- **Where the notice/hold-send logic lives.** `holds.py` already had
  `pending_unsent`/`mark_sent` from phase B (anticipating this), and
  `app/core/report.may_report_now` already lived outside `app.worker`
  (also phase B/8a) -- both moves the plan called for in §8 were
  already done, so phase C only had to *use* them. The formatting
  (notice text, hold card text, the keyboard, the `v:` parse and the
  problem-list labels) all live in `app/tg/vault.py`, one module,
  rather than being split by hold kind -- there is no test pinning
  "app/vault/ must not import app.tg" that would force a split, and one
  place to look is simpler than several.
- **ExtractOutcome gained `vault_pass_result` (a `PassResult | None`)
  rather than following `RESEARCH`'s inline pattern.** `RESEARCH` calls
  its own `_send_research_done` *inside* `_run_job`, before the job is
  marked done, on the session the job itself used. That pattern predates
  the "send after, not inside" rule `process_one_job`'s own comment
  states for `outcome.created`/`order_proposed`/`amendment_trial_id`:
  a send that raises must not roll back or re-run the pass. A vault pass
  can create holds and change counts that must not be re-computed on
  a retry, so `VAULT_SYNC` follows the newer, safer pattern instead of
  copying the older one: the worker only learns the pass finished
  *after* the job is committed done, then hands the `PassResult` to
  `app/tg/vault.send_pass_updates`, which opens its own fresh session.
- **`may_report_now` is asked once, right when the send happens, not
  captured from inside the pass.** The pass and the send can be minutes
  apart in principle (a slow worker, a deferred retry); asking at send
  time is what the plan's "only if `_may_report_now` allows it right
  then" literally says, and it is also what makes "the hold waits" true
  without any extra bookkeeping -- an unsent hold is just a `vault_hold`
  row with `tg_message_id is null`, found again by `pending_unsent` on
  the very next pass.
- **The notice's exact punctuation** (a period before "Не принято" but
  never before the trailing dash, and "Хранилище" alone with no colon
  when every count is zero but a quarantine still happened) came
  straight out of the task's own worked examples; `notice_text` is
  written as one formatting function with no `may_report_now` awareness
  at all, so it stays trivially testable without a database.
- **The `v:` callback is refused from the web chat, at both layers.**
  `app/web/ingress.py`'s `BLOCKED_CALLBACK_PREFIX` gains `v:`, and the
  router's handler checks `is_web_sink` like `d:`/`g:`/`cl:`. Phase C
  first followed the majority of prefixes (`m:`, `nb:`, `c:`), which
  carry no guard. It was changed in review. A `v:` press accepts a
  rule or forgets facts in bulk, and plan §8 exists because a rule
  used to be creatable only from an authenticated Telegram chat. Hold
  messages are never sent to the web chat, so a web press can only be
  forged. Tests: `test_a_press_through_the_web_sink_is_refused_and_changes_nothing`,
  `test_the_web_chat_cannot_press_a_vault_hold_button`.
- **`EARLY_MODE_NOTE` removed, not just untriggered.** `VALID_VAULT_MODES`
  (config validation) and `vault_status.IMPLEMENTED_MODES` have been the
  same four-element tuple since 8b: `settings.VAULT_MODE not in
  IMPLEMENTED_MODES` can never be true for a `Settings` object that
  passed validation, so the branch, its string and its negative test
  assertion were all unreachable dead code once `sync` (the last
  "early" mode) shipped. `vault_status.IMPLEMENTED_MODES` itself is left
  in place -- nothing else names it, but it still documents which modes
  exist, and removing it was not asked for.
- **`vault_problems`'s tie-break is `updated_at desc, id desc`.** The
  task said "then id" without a direction; `id desc` was chosen so that,
  among rows sharing one `updated_at` (a full second's resolution, or a
  batch of writes stamped from the same `clock.now_utc()` inside one
  pass), the most recently *created* row of that group sorts first too
  -- consistent with "most recent first" rather than an arbitrary
  ascending tiebreak.
- **Problem list scope: mirror and sync only, decided at the router,
  not inside `vault_problems`.** `status` mode never runs ingest or
  holds, so its `vault_file` table has no `held`/`quarantined`/
  `diverged` rows to find in practice -- but `/vault`'s handler skips
  the query outright in that mode rather than relying on that always
  being true, so the "status mode: first line only" contract holds even
  if a row somehow existed (e.g. a mode switch after quarantining
  something, without a delete in between).
- **`app.tg` added to `test_vault_isolation.py`'s `FORBIDDEN_IMPORTS`.**
  Not asked for explicitly by the plan text carried into this task, but
  the HARD RULES for this task state "app/vault/ must not import
  app.tg or app.worker" as a peer of the `app.worker` rule the AST guard
  already enforced; leaving the newer half of that sentence unpinned
  while phase C adds a batch of new `app/tg/vault.py` code (the exact
  code app/vault/ must never reach for) seemed like an invitation to
  regress it silently.
- **Every new test proven by a breaking edit** -- the full table is in
  this round's hand-back report, the same convention phase B used
  above.


## 8d — full-text rank does not separate notes from noise; retrieval not built

Plan §9: measure `PERSONAL_MIN_RANK` and `KNOWLEDGE_MIN_RANK` before
fixing them, and stop if true positives and noise do not separate. They
did not, twice. No threshold was set and nothing reads notes into a
prompt.

**Run 1** (`ts_rank_cd(tsv, q, 32)`, 30 notes, 40 messages): true hits
ranked 0.09–0.47, noise up to 0.29. The top hit was right for 22 of 28.
A single shared word («парк», «parc») scored like a real match.

**Run 2** (your choice: a stricter lexical gate, requiring at least N
distinct shared lexemes plus a rank floor). The corpus is in
`scripts/note_rank_corpus.py`: 60 notes, 100 messages (60 true
positives, 40 noise). It was frozen before the first run and no label
was changed afterwards. The pass criterion was fixed in advance:
precision ≥ 0.95, recall ≥ 0.6, and no language below 0.4.

| Gate | Floor | tp | fp | fn | tn | Precision | Recall | ru | fr | en |
|---|---|---|---|---|---|---|---|---|---|---|
| matched ≥ 1 | 0.0909 | 59 | 25 | 1 | 15 | 0.70 | 0.98 | 0.96 | 1.00 | 1.00 |
| matched ≥ 2 | 0.1667 | 49 | 9 | 11 | 31 | 0.84 | 0.82 | 0.68 | 1.00 | 0.85 |
| matched ≥ 3 | 0.1667 | 37 | 5 | 23 | 35 | 0.88 | 0.62 | 0.48 | 0.87 | 0.60 |

No rank floor meets the criterion for any gate. Personal and knowledge
give identical numbers, because the same corpus goes into two tables
with the same `tsvector` formula. Requiring more shared lexemes loses
real matches faster than it removes noise: a one- or two-word overlap
looks the same whether or not the note is relevant.

Kept from 8d: chunking (`app/vault/notes_text.py`), secret masking
(`app/vault/secrets.py`, `redact.secret_spans`), `_chunks.search_ranked`
with no caller in `app/`, and the measurement script. Plan §9 names
this result as the trigger for reconsidering retrieval (pgvector), not
for lowering a threshold. Any embedding model must run locally: 8e §10
forbids personal note text from leaving the system.

## W1 — Claude writes knowledge notes: plan written, decisions pending

`anchor-claude-write-plan.md` specifies how Claude, through the Anchor
connector, would update, create and link knowledge notes with undo in
place of a per-write approval. Nothing is built. The ten decisions in
the plan's §13 are open. Two of them change the brief's wording:
- a secret in written text refuses the write rather than being masked;
- the undo store sits on the vault volume outside the vault root,
  because Railway allows one volume per service.

W2 also waits on C3 and on knowledge indexing, neither of which exists
yet (see "8d — full-text rank does not separate…").

## Index knowledge notes only

Your decision, before C3. The sync pass (step 8) indexes notes whose
class is `knowledge`, only while `notes_consent` is on and
`VAULT_KNOWLEDGE_ENABLED` is set. Personal notes get no row and no
chunks: nothing reads them, because retrieval failed its gate ("8d —
full-text rank does not separate…"), so indexing them would keep a
derived copy with no use. `app/vault/sync.py` does not import
`notes_personal`, and a test pins that.

- **Modes:** `mirror` and `sync`. Indexing writes nothing to the vault,
  so the record-vs-apply split that matters for facts does not apply.
- **Leaving knowledge:** a note that disappears, becomes unclassified or
  `never`, or turns personal loses its chunks and then its row. Nothing
  is reclassified in place, so the composite FK's ordering never comes
  up.
- **Flag off:** with consent on and `VAULT_KNOWLEDGE_ENABLED` off, every
  pass removes the existing knowledge index, so turning the flag off
  leaves nothing stale. Consent off was already handled by
  `/vault notes off`.
- **Pacing:** at most `NOTES_MAX_PER_PASS` (50) note fetches per pass, a
  constant, so a large vault bootstraps over several passes. Each note
  is its own transaction. A note that 404s mid-pass, or fails to
  decode, is skipped without failing the pass.
- **Title:** the chunk heading's title is the file name without `.md`,
  never taken from frontmatter.

## C3 — `search_library` without the failed threshold

Your decision: `search_library` returns the **top 6** knowledge chunks
by `ts_rank_cd`, keeping only chunks that share **at least 2 distinct
lexemes** with the query. On the frozen corpus that gate measured 0.84
precision and 0.82 recall.

The 8d threshold failed for *automatic* retrieval into the persona's
prompt, where an irrelevant chunk steers the reply. `search_library`
is an explicit search that Claude chooses to run, and Claude judges
the results. What an irrelevant chunk costs there is knowledge text
sent to Anthropic that the question did not need. The 2-lexeme floor
cuts most single-word matches without claiming to separate relevance.
Automatic persona retrieval stays unbuilt.

## C3 — the library switch, and what it does not do

- **A standing switch, not a window.** `oauth_connection.library_read`
  (default false) gates `search_library`. It is not a scope in a
  window. `notes_knowledge` joins `ck_access_grant_scopes` as the
  connector plan asks, but no code puts it into a grant today: the
  CHECK is widened so it can never be `notes_personal`, and a migration
  test pins that.
- **What turns it off.** A new connection starts off. `/claude
  disconnect`, a replaced connection and a turned-off
  `CLAUDE_ACCESS_ENABLED` all clear it with the connection. `/revoke`
  clears it but keeps the connection. `/delete` truncates both.
- **What counts as a read.** Only a successful search. A refusal (switch
  off, notes off) is not counted. The count is stored per local date in
  `claude_library_read(local_date, count)`, with no query and no text.
  It is omitted from `/export` as a derived counter and truncated by
  `/delete`.
- **The digest** is one job a day at 21:00 local (a constant), with
  `dedup_key` per local date. It sends nothing on a day with zero
  searches. Inside a quiet period (`may_report_now`) it defers by 15
  minutes and sends on the first allowed tick.
- **The result shape** is `«heading»: text`, the same as the other
  notes readers. It never carries a chunk id or a path.
- **The two-lexeme floor is applied in SQL**, before the limit, so a
  pile of higher-ranked one-word matches cannot crowd out a real match
  (review fix).

## W1 — decisions settled

The write plan's §13 is settled (`anchor-claude-write-plan.md` rev. 2):
- no delete; rename and move are allowed within knowledge folders, with backlinks rewritten and refused if any non-knowledge note links there;
- its own write switch;
- wikilinks only;
- a changeset is a 10-minute idle window;
- undo is kept 14 days;
- a secret in written text refuses the write;
- the write routes use the same `VAULT_API_TOKEN`;
- Claude's nodes will be labelled once retrieval exists;
- the undo store is on the vault volume, outside the vault root.

One addition follows from the rename: while the write switch is on,
`search_library` results carry the note's path and hash, and
`get_note(path)` returns a whole knowledge note, so Claude can name the
note it edits. With writing off, no path reaches Claude, as in C3.

## W2a — vaultd's knowledge writes, rename and undo

- **One lock, one code path.** Knowledge writes, renames and undo
  restores go through `Store.put_unchecked`/`delete_unchecked`, the same
  compare-and-swap and atomic-write code as Anchor's own files, all
  under the store's single lock.
- **Checks come first.** Caps are checked by a pure `precheck` before
  anything is written, so a cap refusal never needs a rollback.
- **The rename scans the whole vault**, `Anchor/` included (read
  in-process, never returned). A rename is refused if any
  non-knowledge file links to the note, or if the basename is
  ambiguous anywhere.
  - Links are matched by basename: `[[x]]`, `[[x|label]]`,
    `[[x#heading]]`, `![[x]]` and `[[folder/x]]`. A rewrite keeps the
    label and heading and drops the folder prefix.
- **A rename is all or nothing.** Everything is planned before the
  first write. If a backlink file changes mid-rename (an `ob` race),
  what was already written is rolled back and the answer is 412. If
  deleting the old path fails after the new one was created, the
  changeset is still recorded, so undo removes the duplicate (500).
- **Undo** runs a changeset's entries in reverse, so a file written
  twice in one changeset unwinds correctly. An undo changeset records
  no pre-images, because undoing an undo is refused.
- **Where undo lives.** The undo root is `VAULT_UNDO_ROOT` (default
  `/data/anchor-undo`), and vaultd refuses to start if it resolves
  inside the vault.
- **Every acceptance refusal is the same bare 403.** CAS stays 412,
  and a missing file stays the existing 404.
- One destination-class check in rename was removed as provably
  redundant with the folder-rule check, with a comment saying why.

## W2b — the bot's write path

- **Write needs read.** `oauth_connection.library_write` is set by
  `/claude library write on`, needs `library_read`, and is cleared
  whenever read is, and by `/revoke`, `/claude disconnect`, a replaced
  connection and flag-off.
- **Paths reach Claude only while writing is on.** `get_note`,
  `list_changes`, and path plus hash in `search_library` results.
  `undo_changeset` works with writing off, because it only restores
  your text.
- **Changesets** are minted by the bot, one per connection per
  10-minute idle window. `claude_changeset` holds ids, counts and times
  only: files, bytes, refused, created, renamed. `/export` carries it
  and `/delete` truncates it.
- **Caps are constants and ledger-backed.** Every cap, creates per day
  included, is counted from `claude_changeset`, so a restart cannot
  loosen one. A refused write still opens (or reuses) a changeset, so
  refusals count toward the hourly batch cap; that is the stricter
  direction.
- **One refusal text**, «Запись отклонена.». The reason code goes to the
  log only.
- **The digest's write line** takes titles from vaultd's
  `/v1/changes` at send time (Telegram only, never stored or logged).
  The «создана»/«переименована» markers come from the counters and the
  file order of a rename; in a batch that mixes a rename with other
  writes they are best-effort.
- **[Откатить всё за сутки]** uses `cu:<date>:<epoch>`, is blocked from
  the web chat at ingress and in the router, and answers «Устарело» to
  a stale or repeated press.

## vaultd logs why it refused a knowledge write

Production showed `PUT /v1/knowledge` → 403 twice, with no way to tell
which rule refused it. Each `Refused` / `CapExceeded` now carries a
required reason code from a closed set of 25 (e.g. `folder_not_knowledge`,
`folder_missing`, `name_taken`, `settings_invalid`, `cap_files`). vaultd
logs it once as `event=knowledge_refused, route, reason`. The response
is unchanged, a bare 403 or the same 404, so Claude still cannot tell
the refusals apart. `reason` joins vaultd's safe log keys; its only
values are the closed-set codes, never a path or a name.

## Rev. 3 — Claude places notes itself, inside knowledge roots

Production showed `create_note(folder="Philosophy")` refused as
`folder_missing`: Claude could not see the structure, and vaultd
created no folders. Your decisions:

- **Claude decides placement**, from `list_tree()`: knowledge folders
  and knowledge note titles, no text, only while writing is on. A
  personal-marked note inside a knowledge folder never appears, and
  neither does anything under `Anchor/`. The bot and vaultd still make
  no model call on the write path.
- **vaultd creates missing folders**, but only below a folder already
  covered by `knowledge_folders`, and only where the whole new path
  resolves to knowledge (a `never` or `personal` rule refuses it).
  - Limits: at most 4 levels below that root, 3 new folders per
    changeset, 10 per day.
  - Segment names are checked: NFC, no leading dot, no separators or
    control characters, 120 characters at most.
  - It never creates a top-level folder, and `Anchor/settings.md`
    stays unwritable, so the roots stay yours.
  - Undo removes a created folder only if it is empty afterwards,
    deepest first and never recursively.
- **Moves have their own budget**: 20 files per changeset (a moved
  file plus its rewritten backlinks) and 60 a day. Content writes keep
  5 per changeset, and they are counted separately even within the
  same changeset. Changesets per hour stay 4.
- `folder_missing` still means "no knowledge-covered ancestor". New
  codes: `folder_not_under_knowledge`, `folder_too_deep`,
  `folder_name_bad`, `cap_folders`, `cap_folders_day`, `cap_moves`,
  `cap_moves_day`.
- The digest says «Создал N папку/папки/папок.» when folders were
  created. `claude_changeset` gains `folders` and `moves` counters, and
  still holds no text or paths.

## Claude's content-write caps raised: 20 files per changeset, 40 new notes a day

Production: a batch of one topic note plus its people and concept
notes stopped at the sixth file (`cap_files`). Five files per
changeset and ten new notes a day were too tight for building out a
topic in one go. Your decision:

- `FILES_PER_CHANGESET` 5 → 20, in both copies (app/core/
  claude_write_limits.py and vaultd/vaultd/config.py), kept equal.
- `CREATES_PER_DAY` 10 → 40 (bot-side only, as before).
- Unchanged: 4 changesets an hour, 4 undos an hour, 64 KB per file,
  512 KB per connection per day, the folder and move budgets.
- They stay code constants, never environment variables.

## Claude write caps become settings (Telegram and the web app)

Raising the caps by hand meant a code change and a deploy every time
(the section above). Your decision: the rate/volume caps become
settings you tune yourself, from Telegram and from the web app. This
supersedes "they stay code constants" above, and "8c" / "constants,
not settings", **for these nine caps only**:

| key | default | bounds |
|---|---|---|
| `files_per_changeset` | 20 | 1–200 |
| `changesets_per_hour` | 4 | 0–60 |
| `creates_per_day` (bot only) | 40 | 0–500 |
| `bytes_per_day` (bot only) | 512 KB | 0–8 MB |
| `undos_per_hour` | 4 | 0–60 |
| `folders_per_changeset` | 3 | 0–20 |
| `folders_per_day` | 10 | 0–100 |
| `move_files_per_changeset` | 20 | 1–200 |
| `moves_per_day` | 60 | 0–600 |

- **Defaults are the old constants**, so nothing changes until you edit
  a value. 0 means none allowed.
- **Telegram:** `/claude limits` lists them; `/claude limits KEY N` sets
  one; `/claude limits KEY reset` and `/claude limits reset` restore
  defaults. `bytes_per_day` also takes `512k` / `2m`.
- **Web app:** a «Лимиты записи Claude» card on the state screen
  (`POST /api/state/claude-limits`). The web may **raise as well as
  lower** a cap. That is a deliberate exception to "Claude settings are
  Telegram-only": a stolen web session can now widen how much Claude
  may write per hour/day, but not turn writing on, open a window, or
  connect Claude -- those stay Telegram-only.
- **Storage:** the bot is the source of truth (`claude_write_limit`, one
  row per override, no content). vaultd keeps its own copy of its seven
  caps in `<undo_root>/limits.json`, outside the vault, set by
  `PUT /v1/limits` with the same bearer token. vaultd holds each value
  to the same bounds, so no push can set a nonsense number. The bot
  pushes on every change; a failed push sets
  `vault_status.limits_push_pending` and the vault sync pass retries
  it. While the copies disagree, the stricter one wins.
- **Still constants:** 64 KB per note (it touches vaultd's body and read
  caps), folder depth 4, the 14-day undo TTL and the 10-minute
  changeset window. Nothing comes from the environment: a deploy still
  cannot widen a cap by pasting a variable.
- `/delete` wipes the overrides, and vaultd's `POST /v1/purge` resets
  its copy. `/export` includes the overrides.

### Follow-up: keyboard, self-healing sync, review fixes

- **Telegram keyboard.** `/claude limits` carries a ➖/➕ row per cap
  (`cw:s:<key>:<value>`, the value the press sets, never a step, so a
  doubled press is harmless) and «↺ Все по умолчанию» (`cw:r`). The
  menu's vault section has «Claude: лимиты записи». Telegram only:
  `cw:` joins `BLOCKED_CALLBACK_PREFIX`.
- **Sync heals itself.** The pending flag alone could lie: a slow push
  of old values landing after a newer one, a failed push in `status`
  mode (no sync pass runs there), vaultd losing `limits.json`, or a
  `/v1/purge` resetting it after a cap was set. Now every vault sync
  pass calls `reconcile`: `GET /v1/limits`, push only when it differs.
  The pending flag is cleared only when what vaultd holds matches what
  the bot wants *after* the request. `/state`'s and `/vault`'s probe
  retries while a change is pending, which covers `status` mode.
- **`bytes_per_day` is whole KB.** It is shown and edited in KB
  everywhere, so a byte count between two KB is refused; a plain
  number in `/claude limits bytes_per_day N` means KB.
- **Undo store.** Raising the move caps to their maxima (600 moved
  files a day) lets `<undo_root>` hold up to about 1.7 GB of
  pre-images over the 14-day TTL, against about 170 MB at the defaults.
  Accepted: it only happens if you raise them.

## Claude write counters can be reset

Hitting a daily cap (say, 40 new notes) meant waiting until midnight
or raising the cap. Your decision: a «сбросить счётчики» that starts
every hourly and daily count over, without touching the caps.

- **Telegram:** `/claude limits counters`, or «🔄 Обнулить счётчики»
  (`cw:c`) under `/claude limits`. **Web app:** «Обнулить счётчики» in
  the «Лимиты записи Claude» card (`POST
  /api/state/claude-counters/reset`), which also shows when they were
  last reset. Like the caps, the web may do this: a stolen web session
  could keep handing Claude fresh budgets (each reset is one panel
  write, rate-limited like the rest), but could already raise the caps
  themselves, and still cannot turn writing on.
- **How:** a moment, not a deletion. `vault_status.claude_counters_reset_at`
  is stamped (whole seconds); every hourly/daily count -- changesets,
  undos, creates, bytes, folders, moves -- only counts changesets
  started at or after it. The next write opens a fresh changeset, so
  the per-changeset caps start over too. The ledger is untouched, so
  undo and the digest still see everything.
- **vaultd** gets the same moment as `counters_reset_at` (unix
  seconds) in `PUT /v1/limits`, through the same push and self-healing
  reconcile as the caps, and applies it to its own hourly and rolling
  24h counters. The bot sends the key only once a reset has happened,
  so a vaultd that predates it keeps working until then (a reset
  pushed to it is refused and stays pending; the bot's own counters
  are reset either way).
- `/delete` leaves the moment in place: it is a timestamp, no content.

## L1 — the lens

`anchor-lens-plan.md` rev. 3, milestone L1: the `lens` class, the
graph, the bot's copy of the lens, and Claude Code's read-only door to
it. Echo itself does not use the lens yet (L2). Your decisions (§14):
the lens is material Echo studies, never your views; under 50 notes
today; people and concepts by folder (`lens_person_folders`).

- **Claude Code reads through a role and two functions, not a view.**
  `anchor_lens` has `EXECUTE` on `lens.notes()` and `lens.graph()` and
  nothing else. A view cannot write, so a `SELECT` on one leaves no
  trace; a `SECURITY DEFINER` function inserts its `lens_read` row
  before it returns. That count feeds `/lens` and the digest line,
  «Claude Code прочитал линзу: N раз». The row is in the caller's
  transaction, so a rollback removes it; each call therefore takes the
  row's id first, from the table's sequence, which no rollback undoes,
  and `/lens` (and the digest) report the gaps as reads without a
  record. Not an autonomous write (no `dblink` extension to depend on),
  but no read goes unseen. The functions pin `search_path` and are
  revoked from `PUBLIC`. The door is `LOGIN`, which you flip with
  `/lens code on|off`; the password is set once by hand, as for
  `anchor_debug`, so the bot never holds it.
- **Lens is below knowledge in strictness** (`never > personal >
  knowledge > lens`). Lens is a kind of knowledge, so every existing
  consumer (the index, `search_library`) keeps working unchanged, and
  "stricter wins" can only ever make the lens *smaller*:
  - `anchor: knowledge` on one note in a lens folder excludes that note;
  - `anchor: lens` inside a personal or never folder is not lens;

  Two shapes make the settings file invalid (fail closed), like any
  other settings error, because each is a mistake you would never see:
  - a lens folder nested in a knowledge, personal or never folder.
    Stricter wins would turn all of it into the outer class: a lens
    that is silently empty, and under a knowledge folder writable by
    Claude. (The first draft let it resolve to knowledge; review found
    that the plan's own example, `Library/Lens` under `Library`, hit
    exactly this.)
  - a `lens_person_folders` entry outside every lens folder: a person
    rule that covers nothing.
- **W2 cannot write lens notes** (edits in place now allowed: see "W2 may edit lens notes" below). `PUT /v1/knowledge` and
  `POST /v1/knowledge/rename` refuse a lens note as the source, and a
  write or move whose destination would be lens, with the existing
  "not knowledge" refusal. The lens is what Echo will reason with when
  it changes itself. A claude.ai chat, or text it read that carries
  instructions, must not be able to reshape it; a move into a lens
  folder would be a model choosing lens membership, which is yours
  alone. Only you change the lens. `list_tree` marks lens notes so
  Claude knows before it tries.
- **The graph never names an outside note.** A link from a knowledge
  or lens note to a note that exists but is personal, never,
  unclassified or under `Anchor/` becomes `{"outside": true}`: no path,
  no title, not even the link's own target text, because `[[Name]]`
  *is* the name. It is counted so the graph's shape stays honest.
  Existence and name of a hidden note are its content, as 8e already
  holds for `/vault` ("invisible notes are counts, never paths"). A link
  to no note at all keeps its target text (`unresolved`): that text is
  written in a note the bot may already read. `frontmatter`'s
  `aliases`, `tags` and `summary` are read for knowledge and lens notes
  only.
- **Storage.** `lens_note` holds each lens note whole, only while notes
  consent, `VAULT_KNOWLEDGE_ENABLED` and `LENS_ENABLED` are all on; any
  one off deletes the rows on the next pass, as the knowledge index
  does. `note_link` (knowledge and lens links, from the graph) follows
  the knowledge gates. `lens_version` gets a row only when the hash over
  the sorted body hashes and lens-to-lens edges is new. Only
  `app/vault/lens.py` touches the four tables, pinned by
  `tests/test_vault_notes_isolation.py`. Their debug views carry ids,
  hashes, lengths, booleans and counts; `debug.note_link` has
  `unresolved` as a boolean, never the text.
- **The digest runs with `LENS_ENABLED` alone.** Lens reads need no
  connector, so the daily Claude digest is queued when either
  `CLAUDE_ACCESS_ENABLED` or `LENS_ENABLED` is on, and still sends
  nothing on a day with nothing to report.
- **`/lens` is Telegram-only**, like `/claude`: opening a database door
  is an access decision a web session must not make.
- **Lens text stays out of the repo.** CLAUDE.md lets Claude Code read
  lens notes and forbids copying their text into commits, PRs, code,
  fixtures, eval cases, logs or artifacts: it paraphrases from public
  knowledge and cites the note by id. `lens_read` shows how often it
  reads.

## L2 — the review reads the lens

`anchor-lens-plan.md` rev. 3, milestone L2: the weekly review picks
lens notes for itself (§7), grounds its proposals in them (§6's
block), and the card says which notes it leaned on. The lens is
active for a round only while `LENS_ENABLED` is on and the lens holds
between 1 and `LENS_CATALOG_MAX_NOTES` notes; otherwise the review
makes the same single call with the same prompt and input as before,
byte for byte, and records no round.

- **Two extra single-shot calls, not a tool loop.** A loop would give
  one context the week, the lens and the means to fetch more of either.
  Instead pass 1 (the existing analysis, unchanged) runs first, then a
  selector call picks notes, then a grounding call rewrites the
  proposals. Each call has one input, one strict JSON schema and
  temperature 0, on the model the review already uses; each output is
  validated before the next call sees it. Every step can be audited
  on its own, and none can act.
- **The selector never sees the week.** Its input is pass 1's
  validated analysis (wins, misses, patterns, intentions, proposals as
  JSON) and the catalog: id, person or concept, title, summary (or the
  first 300 characters of the body), linked lens titles, and
  `rounds_since_used`. The grounding call gets the same analysis and
  the selected bodies. Neither call gets the raw week input, so
  `load_week`'s welfare exclusion needs no second copy, and a lens note
  cannot pull a dialog line into a prompt it was never in.
- **Grounded proposals replace pass 1's, not add to them.** The
  grounding call returns the whole proposal list under the same kinds,
  caps and screening as today, each with `grounds` (note titles, kept
  only if selected). Adding would double the cards for one week and
  invite the review to argue with itself; replacing keeps one set,
  each proposal resting on the lens where it helps and standing alone
  where it does not. The lens is framed as material the user studies,
  never their views, and the review's own prohibitions (no raising
  intensity, no punishments) outrank any note: a note arguing for
  acceleration cannot become a proposal to push harder. The eval pins
  both.
- **The lens never fails the review.** A provider error, invalid JSON,
  a schema miss or the spend cap on either extra call keeps pass 1's
  proposals, and the round is recorded as `fallback` (with an empty
  selection if the selector itself failed). An empty selection is a
  real answer, recorded as `empty`: some weeks no idea fits. Both calls
  are ledgered and capped exactly like the analysis call.
- **`rounds_since_used` keeps the lens from collapsing onto two
  favourites.** Each catalog line says how many review rounds have
  passed since the note was last selected («никогда» if never), and
  the prompt asks for at least one note unused for four or more rounds
  when one is relevant. The count comes from `lens_round`, so it
  needs no extra state.
- **`lens_round` records every active round**: the lens version, the
  selected ids, the selector's `why`, the outcome. `review_proposal`
  carries `lens_round_id` and `lens_note_ids`, so the card can show
  «основание: …» with the notes' current titles and answer «почему эти
  заметки?» with the rationale. `debug.lens_round` has everything but
  the rationale, and the new `debug.review_proposal` has ids, kind,
  status, times, `lens_round_id`, `lens_note_ids` and the text's
  length, never its text or reason; `lens.rounds(n)` gives Claude Code
  the last rounds with their outcome and the picked notes' titles
  through the `anchor_lens` role, logged in `lens_read` like the other
  two functions. **The rationale is derived from the week**: the
  selector writes it from the first pass's analysis of the user's
  conversations, so it stays with the user -- Telegram only -- and
  neither `lens.rounds(n)` nor `debug.lens_round` carry it (CLAUDE.md's
  first rule: Claude Code never reads conversation data, and model text
  written from it counts). The selector's prompt still keeps the week's
  facts out of it, speaking of the notes and of what Echo should change,
  as hygiene for what the user reads. The *selection* itself (which ids,
  in what order, and an `empty` outcome) stays readable, in
  `lens.rounds(n)` and as ids in `debug.lens_round` and
  `debug.review_proposal`: it says which of the user's own lens notes
  the model reached for, not anything about the week, and it is exactly
  what Claude Code needs to see how the lens is used. `/delete` erases
  `lens_round` and `/export` leaves it out, as for the other lens
  tables. Only
  `app/vault/lens.py` touches it; `app/core/lens_review.py` holds the
  selector and grounding logic.
- **Lens text now reaches the model provider**, during the weekly
  review and only while `LENS_ENABLED` is on: the catalog's summaries
  and the selected bodies go through OpenRouter like the review's own
  input. `docs/privacy.md` says so.

## L3 — the lens garden

`anchor-lens-plan.md` rev. 3, milestone L3 (§8): once a week Echo
reads the lens as a graph and proposes gaps (a missing link, a missing
note, a tension, a bridge between clusters), in Telegram and as a note
in the vault. Echo never edits a note here (since L6a, below, except for the apply button; «набросать» writes a new note into the inbox on a confirm). The L3 spec settled the
details; you amended two of them (one message per run, and
`lens.gaps` showing `closed`).

- **An idle kind, `lens_garden`, not a new job.** The idle gate,
  budget, preemption and `/digest` line come with it. `KIND_DAILY_MAX`
  is 1, and the job's own gate adds what a daily cap cannot: the flag
  (`LENS_GARDEN_ENABLED`, off by default, on top of `LENS_ENABLED`,
  the knowledge index and a sync `VAULT_MODE`), 3 to
  `LENS_CATALOG_MAX_NOTES` notes, 168 hours and a new local ISO week
  since the last run (`iso_week` is unique, which also covers DST), and
  a lens that changed since that run or a gap marked done. Without the
  last rule a static lens would get marginal gaps every week. A failed
  run (provider error, bad JSON, the spend cap) writes nothing and
  retries tomorrow; there is no templated fallback, because the model
  is the filter on step 1's recall. **This amends phase 6 §8**: idle
  may now write two tables, `lens_garden_run` and `lens_gap`, through
  `app.vault.lens` only (`tests/test_idle_isolation.py` allows that one
  module to that one file, and still bans `app.tg`).
- **Step 1 is in-house, stdlib only; no networkx.** Orphans, dead ends,
  wanted notes, unlinked mentions, Brandes betweenness, label
  propagation, TF-IDF holes, people without concepts and staleness
  come to about 80 lines over a graph of at most a few hundred nodes,
  deterministic by construction (ascending ids, ties to the smallest
  label). A dependency the bot would carry for one weekly job, whose
  community detection is randomised unless seeded, bought nothing.
  **Known weakness, kept as specced:** label propagation in place, in
  ascending id order, with ties to the smallest label, lets the lowest
  label flood a connected component. Two cliques joined by one edge are
  one cluster (unless their ids interleave), so in practice clusters
  are mostly the connected components, they depend on how sync numbered
  the rows, and holes and bridges appear only between components.
  `tests/test_lens_graph.py` pins the two-clique case, so replacing it
  (a greedy seeding pass, or a deterministic modularity pass) is a
  deliberate change. A hole is "not joined" by exactly the bridge
  recheck's test (a path of length 2 or less in `G_all`, through any
  note), so the model is never pointed at a hole the code would refuse.
- **Step 2 sees the lens only.** One call on `LLM_MODEL_SAFETY` with its
  own provider and `GARDEN_MAX_TOKENS` (4000; 2000 until the first
  real run, on ~90 notes, was cut off): the shared safety
  provider's 400-token cap would truncate ten gaps in Russian. Its
  input is the findings, and for the involved notes their title, kind,
  catalog summary (the frontmatter summary, else the start of the text,
  as in the L2 catalog), lens links and a count of knowledge
  neighbours; never a whole body, a knowledge note's title, a dialog or
  memory, nor the count of links to notes the bot may not see (step 1
  uses it in code only, and `lens.graph()` never shows it). A knowledge note appears in the graph as
  an anonymous id, and its title is only matched locally (a proposed
  missing note that already exists is dropped). This narrows §10's
  "titles, for context", and it is what makes `lens.gaps(n)` safe
  below.
- **Dedup by a title signature, not by ids.** A gap's key is
  `sha256("v1|kind|" + sorted normalised titles)`: the note pair, the
  proposed title, or the bridge's anchors. `_index_notes` keys rows by
  path, so a moved note gets new ids, and an id key would re-raise
  every gap you dismissed. A partial unique index (status other than
  `resolved`) makes a live signature impossible to raise twice; only a
  resolved one may recur. The cost: renaming a note resolves its gaps
  (the recheck no longer finds the title), which may then return under
  the new name, and two notes with one basename collide. Every run
  rechecks open and done gaps by title: one that now holds, or whose
  note is gone, is resolved; one you marked done that still fails is
  reopened, moved to the new run and shown again with «снова».
- **Delivery rides the vault pass, not the idle job.** The idle job
  sends nothing (idle never reaches Telegram). A sibling of the vault
  pass's own update hook sends the run once the pass has written the
  report, so the header can name the note, and retries an unsent run
  every minute. It waits for quiet hours, `/quiet`, a pause and the
  welfare cooldown, like the weekly review, and it is an
  out-of-character report: no `Outbound` row, no counters.
- **One message per run** (your amendment; the spec had one card per
  gap, up to ~15 at once). The header has the week, the counts of new,
  reopened and older open gaps, and the report's path; then the gaps,
  numbered. The keyboard has a row per open gap, «N · сделал» and «N ·
  не нужно» (`lg:d:<id>:<epoch>` and `lg:n:<id>:<epoch>`; the epoch
  makes a pre-`/delete` button stale). A tap updates that gap and
  edits the same message: the item gains «— отмечено: …», its row
  goes, and the keyboard goes with the last row. Each gap stores the
  message id, and the run stores the gaps it was sent with, so the
  numbering holds when the message is re-rendered, with each gap's
  «снова» count as sent (`sent_reopened`), so a later run reopening one
  of them never rewrites the old message's counts. A run still unsent
  when the next is recorded (a /quiet renewed for a week, a pause,
  failed sends) hands its open gaps to the new run, which carries them
  in its message, and is marked sent with nothing sent: otherwise those
  gaps would never get a row while their signatures blocked them from
  being raised again. The header names the report only once vaultd has
  confirmed the create (`disk_sha256` set). Telegram's 4096
  characters may shorten details; the report has them whole.
  «Исследовать» waits for L4: a dead button is worse than none, and a
  tap must not become paid research under pre-L4 terms (`lg:r:` is
  reserved, and stale).
- **The report is a third writable folder, `Anchor/Reports/`.** vaultd's
  writable set and purge gain it (deploy the vault service first; the
  bot catches an old vaultd's `REFUSED`, counts it as
  `reports_refused`, and never lets it roll back the pass). The path
  is `Lens garden <week>-<epoch>.md`: with no epoch, a pre-`/delete`
  copy re-uploaded by an offline device would take the name and leave
  the row `NAME_TAKEN` for good. It is written like a journal day:
  create-only, then compare-and-swap on the digest; a hand edit makes
  it `diverged`, a deletion (sync) `dismissed`, and neither is written
  again. Only the latest run with gaps is rendered, after the notes
  index so it cannot starve it. The note says edits there are not read
  -- the buttons are the interface -- and `FACT_PATH_RE` never ingests
  it. It links only to lens notes (W2 cannot rename those), leaves
  proposed and wanted titles as plain text, escapes everything the
  model wrote (no `[[`, `]]`, `|`, `#`, link, HTML or line break), and
  stays under 60 KiB by dropping «Структура» first.
- **`lens.gaps(n)` for Claude Code, with `resolved` shown as `closed`**
  (your amendment). The function returns the last gaps with their
  week, kind, titles, proposed title, detail, reopened count and
  times, logged in `lens_read` like the other three. Its text is safe
  where `lens_round.rationale` is not: the model that wrote it saw lens
  notes only (above), which `lens.notes()` and `lens.graph()` already
  expose, and a test pins that input. The status is `open`, `done`,
  `dismissed` or `closed`, and there is no `resolved_at`: a resolved
  missing note would otherwise tell Claude Code that a note with that
  title now exists, perhaps a knowledge note it may not see. L4's
  `researched` is `closed` too. `debug.lens_gap` maps the status the
  same way and carries no text, recheck payload or signature (a hash of
  a few short titles can be guessed); one inference remains, a closed
  gap whose notes still exist was resolved by the recheck.
  The word alone was not enough for a missing note: its sources still
  in the lens and no lens note by that title, `closed` would still mean
  "a knowledge note (or a lens alias) by that name exists". So a closed
  `missing_note` comes back with no title and no detail. **Chosen: the
  minimal fix.** An open missing note's proposed title is still shown,
  so Claude Code can join an earlier read to a later "closed" by id;
  the stronger fix (never returning a missing note's proposed title)
  stays available if that correlation matters. And like `lens.rounds`,
  `lens.gaps` forgets a note that left the lens: `titles` are current
  titles (a departed note skipped), and a gap any of whose notes has
  left comes back without title and detail, which may name it. A note
  moved within the lens gets a new id, so its gaps lose their text
  too: the cautious side.
- **Aliases are stored now** (`lens_note.aliases`, for mention matching
  and missing-note checks): taken from the graph, dropped when the
  notes mask would change them, kept from the last pass when the graph
  is missing or truncated, and left out of the version hash. Tags are
  not stored.
- **The garden dies with the lens.** `lens.delete_garden` runs wherever
  `lens_note` is emptied: the knowledge index or the lens turned off
  (next pass), and notes consent off, in the same transaction as the
  consent change, because that path deletes the notes by cascade and
  the garden has no key to a file. `/delete` truncates both tables and
  purges `Reports/`; `/export` leaves them out like the other lens
  tables. Logs carry ids and counts, never a title, alias, term,
  detail, path or signature.
- **Lens text reaches the model weekly while the garden is on**:
  titles, catalog summaries (or the start of the text), lens links and
  counts of links to knowledge notes, through OpenRouter.
  `/privacy` and `docs/privacy.md` say so, and that Claude Code can read
  the proposals.

## L4 — lens research into `Echo/Inbox`

`anchor-lens-plan.md` rev. 3, milestone L4 (§9, §13, §14.4–14.5): a gap
the garden raised can be researched on the web, on your tap only, and
what you accept becomes one knowledge note in the vault's inbox, never
a lens note. The L4 spec settled the details; you amended two of them.

- **Amendment (a): `PACKET_LENS` leaves out `archive.org`.** Its
  default is `plato.stanford.edu`, `iep.utm.edu`, `philpapers.org`,
  `arxiv.org`, `en.wikipedia.org`, `pangaro.com` and
  `asc-cybernetics.org`, parsed like the other packets, at most 12
  (more raises at startup rather than trimming). The plan listed
  `archive.org`, but the packet check accepts subdomains, so it would
  let in `web.archive.org`, which serves a copy of any site: the
  allowlist would allow everything. It is a separate packet, so
  `/study lens` stays refused and philosophy sources never widen
  `/study`'s.
- **Amendment (b): the result is its own message, sent as soon as the
  job finishes.** The spec (and plan §9) had results wait for the next
  garden message, with an «Исследовано» section, delivery-only garden
  runs and research moving between unsent runs. That is up to nine days
  of latency for a tap, and a lot of machinery to get it. Instead, the
  worker hook that sends the garden message (after every vault pass)
  has a sibling with its own try/except that sends one message per
  finished lens job, under the same holds (`LENS_GARDEN_ENABLED`,
  quiet hours, `/quiet`, a pause, the welfare cooldown), out of
  character, with no `Outbound` row. The message is the gap line, up
  to 6 «• card text (domain)» lines (the rest counted: «в Inbox» writes
  every visible card), «скрыто: H» for high-risk cards, and «в Inbox»
  (`lg:a:<gap>:<epoch>`) / «не нужно» (`lg:x:`). A tap edits that same
  message with its outcome and removes the keyboard. A job that failed,
  found nothing or had every card hidden sends a short «ничего не
  нашлось», and the gap goes back to open, keeping
  `research_requested_at`: a gap is researched at most once, so a
  failed research is not a way to spend the quota twice. Cards left
  untapped expire (below); once none is left, the gap goes back to
  open the same way and the result message loses its buttons, so a
  gap is never stuck `researched`. The job's
  `offered_at` and the gap's `research_message_id` track the send; a
  crash between send and mark sends it twice, and the first copy's
  buttons are stale. A gap the garden closes while its research runs
  (the note now exists) is rechecked like an open one; its result is
  then dropped unsent, and the quota spent at the tap is not returned.
  The garden no longer delivers anything:
  `record_garden` only rechecks and resolves researched gaps, its gate
  is unchanged, and the report note shows statuses only, so no web
  text ever reaches `Anchor/Reports`. The spec's
  `lens_gap.research_run_id` was dropped with it.
- **The tap is one transaction, and the quota is spent there.** «N ·
  исследовать» is its own row under a live `missing_note`, `tension` or
  `bridge` gap (not `link`: its fix is an edge between notes that
  exist), shown only while the gap was never researched and research
  can actually run: `RESEARCH_ENABLED`, `LENS_ENABLED`,
  `LENS_GARDEN_ENABLED`, `IDLE_ENABLED` and a non-empty `PACKET_LENS`
  (otherwise a tap would spend the day's quota on a job nothing runs).
  The tap moves the gap to `researched`, then queues a `kind='study'`,
  `packet='lens'` job with `/study`'s checks in `/study`'s order and
  its shared daily quota, and **no queue row**, so `/study`'s
  completion message cannot fire. A refusal («Исследования
  выключены.», the quota, the budget) rolls both back and the gap stays
  open; a stale tap is «Устарело». The callback grammar is
  `lg:(d|n|r|a|x):[0-9]+:[a-z2-7]{6}`, matched whole, at most 22 bytes.
- **The query is built from the gap and the lens only.** A new idle
  kind, `lens_research`, runs the job, so idle's preemption, budget and
  digest come with it and it cannot reach Telegram. Its query call sees
  exactly what `lens.gap_seed` loads: the gap's kind, detail and
  proposed title, and the titles and catalog summaries of the lens
  notes it names (the garden's model saw the same). Dialogs, memory,
  personal and knowledge notes are structurally absent, and the pure
  `app/research/lens_query.py` has an import allowlist. The query is
  validated (one line, no URL, no secret, no injection), charged to the
  job so `RESEARCH_JOB_USD_CAP` covers it, and never rebuilt; a refused
  one fails the job without searching. `find_urls` stays the only
  web-search call site. A lens job unfinished after 3 days fails as
  stale (idle may be off) and sends «ничего не нашлось».
- **Cards are `kind='lens'` and never a memory.** Distill keeps only
  claims that answer the query; the other Phase 4 layers (verbatim
  quotes, the injection list, the redactor, risk rules that only raise
  risk) stay. `/notes`, `/card`, `/adopt` and `/reject` never see lens
  cards, or a web `r:a:` press could turn a web page into a technique
  memory. A card expires `RESEARCH_CARD_TTL_DAYS` after its message
  went out, and twice that if it never went out.
- **«в Inbox» is one knowledge note per gap, written by one module.**
  `app/core/echo_write.py` is the only code that writes or undoes
  anything in the vault for Echo (an AST test pins it, and that it
  writes no memory). It renders one note holding every visible pending
  card (frontmatter exactly `anchor: knowledge`, `source_urls`, `gap`,
  plus, from vault-org V4, `domain`, `domain2` and `tags`: see "Vault
  organisation: Echo's inbox notes carry domain and type" below;
  the line «Исследование Echo; это не линза.»; `[[links]]` to the
  gap's lens notes; per card its text, verbatim quote and URL, all
  escaped as inert text), screens it, records an `echo_changeset` row
  (ids and times only) and commits it **before** the write, then calls
  vaultd. A lost answer is replayed with the same changeset id on the
  next tap, so one tap never makes two notes; a refusal deletes the
  row. The note is named after the proposed title for a missing note,
  so the garden's recheck finds it and resolves the gap; adopting moves
  the gap to done, which is your own act. «не нужно» rejects the cards
  and sends the gap back to open. Either way the garden message is
  re-rendered, so its item reads the truth («— записано в Inbox», or
  its row back without «исследовать»).
- **vaultd enforces the writer, not the bot.** `PUT /v1/echo/inbox`
  takes a bare basename and builds the path itself, creates only (a
  taken name gets ` 2` to ` 9`), only in the inbox (`echo_inbox` in
  `Anchor/settings.md`, default `Echo/Inbox` when that conflicts with no
  rule; no settings file, no inbox), refuses any other frontmatter and
  `anchor: lens`, and stamps `anchor_edited_by: echo`. Echo's
  changesets carry `writer: echo` in the undo store, with their own
  caps (1 file per changeset, 20 a day, 4 undos an hour), which
  Claude's tunable caps never touch, and neither writer can undo the
  other's. Deploy vaultd before setting `echo_inbox`: an old vaultd
  rejects the unknown key.
- **`/lens undo`, Telegram only**, takes back the newest confirmed
  write under 14 days old: undone, nothing to undo, expired (vaultd no
  longer has it), or changed (you edited the note, and compare-and-swap
  refused, so your edit is never lost). It needs no switch: it only
  ever removes what Echo wrote. An undo whose answer was lost is not
  "changed" on the retry: vaultd's index marks it undone, and so does
  the bot. `/lens` adds «Исследования: идёт N, ждут решения M», M
  counting only results whose buttons are live.
- **Promotion is yours, and takes two steps (amends §9 and §14.5).**
  Move the note into a lens folder **and** change `anchor: knowledge`
  to `anchor: lens`. The mark alone is not enough (the inbox's
  knowledge rule outranks it), and neither is the move (the note's own
  mark keeps it out). Until then it is ordinary knowledge, which
  `search_library` and Claude's write tools can reach; Echo's own
  prompts read no knowledge (8d's block was never built), so
  unpromoted research reaches Echo only as anonymous graph structure.
  This is the gate §13 relies on: a poisoned page never becomes part of
  what Echo reasons with without you reading it.
- **Claude Code sees no text of it.** No new debug view or column (none
  for `echo_changeset`, and no `lens_gap_id`, which would tell
  `researched` from `resolved`, merged by `lens.gaps` into `closed`);
  the existing `debug.study_*` views show lens jobs and cards only as
  ids, kinds, statuses, costs, counts and domains. A gap going from
  `closed` back to `open` shows it was researched; that much is
  accepted. No log line names a gap alongside its research (never a
  gap id with a job id), and no lens function returns card text. Web
  text in the cards, the queries and the inbox notes stays with you.
- **Privacy, `/delete`, `/export`.** `/privacy` and `docs/privacy.md`
  say what a tap sends where (the gap and its notes' titles and
  summaries to the model, the query to Exa, pages only from
  `PACKET_LENS`) and that accepted results become knowledge notes you
  can undo for 14 days. `/delete` truncates `echo_changeset` and wipes
  vaultd's undo store, but the inbox notes stay: they are ordinary
  knowledge notes, yours from then on, and the confirmation now says so
  instead of promising every file. `/export` includes `echo_changeset`.
  Logs carry ids, counts and outcome codes; never a title, detail,
  query, card text, quote, URL, domain, note name, path or message id.
- **A lost answer never loses the note.** After a «в Inbox» whose
  answer from vaultd was lost (the note may exist, its changeset
  unconfirmed), a second «в Inbox» replays the same changeset first,
  from the cards that tap chose, even if they have expired since. A
  path no tap takes -- «не нужно», every card expired, the gap resolved
  by a recheck or gone -- asks vaultd's `GET /v1/changes` instead of
  writing: a note it holds is confirmed (so `/lens undo` can take it
  back, and «не нужно» answers that it was written), one it does not is
  forgotten, and a vault that does not answer is asked again on the
  next pass.

## L5 — reflection and critique read the lens

`anchor-lens-plan.md` rev. 3, milestone L5 (§7, §10, §12): the idle
reflect picks lens notes for itself and may rephrase its draft's open
threads on them, and critique records which lens notes stood behind the
replies it rated. The L5 spec settled the details; you approved its
three deviations from the plan and decided its open risks 2, 5 and 6
(below). The switch is `LENS_REFLECT_ENABLED`, off by default, on top
of `LENS_ENABLED`, as L3's garden switch is. This is the first path by
which lens ideas reach chat: a grounded thread is a notebook entry,
and the persona prompt shows the active entries.

- **Three deviations from the plan, owner-approved.**
  1. **The per-scene notebook stays lens-free**, although §10 and §12
     name it. It runs on raw dialogue several times a day; L2's shape
     would add two calls per scene with lens text next to that dialogue,
     and reusing another round's selection would record a claim nothing
     checked. Idle reflect writes the same `notebook_entry` rows, so it
     feeds the notebook instead. `run_notebook_reflect` and its prompt
     are byte-identical; its updates clear an entry's lens columns.
  2. **The reflect selector sees pass 1's validated draft, not "the
     window's scene summaries" (§7).** L2's rule that the selector never
     sees the week (above) wins: the lens calls get the draft only, which
     pass 1 built from input without welfare scenes, so the welfare
     exclusion needs no second copy.
  3. **Reflect rounds store no rationale.** It would be written from
     the week and no screen shows it. `record_round` refuses a
     `reflect` round with one; the selector's `why` is still asked for
     (the schema is shared with L2) and discarded.
- **Only open threads are grounded (your decision on the spec's risk
  2).** An observation is a fact about the user; rewritten through a
  lens it would attribute a lens idea to the user, and that sentence
  would then sit in the persona prompt as something Echo "knows". So
  the grounding call is shown only the draft's thread items (adds of
  kind `open_thread`, updates of an active thread), its prompt speaks
  only of threads, and the merge drops any rewrite that names
  anything else; the observation stands as pass 1 wrote it, with no
  lens ids. A draft with no thread add or update leaves the lens
  inactive for the run: no call, no round, the pre-L5 run byte for
  byte. The selector still sees the whole draft minus closes: which
  notes fit is a question about the notes as a whole. Eval case 47
  pins it.
- **Two single-shot calls after pass 1, the L2 shape.** Pass 1 is
  unchanged (its prompt's bytes are pinned; its prohibitions are
  factored out as `REFLECT_PROHIBITIONS` and open the grounding
  prompt). The selector reads the draft as JSON (`add[{ref, kind,
  text}]`, `update[{id, text}]`) and the catalog; the grounding call
  reads the thread items and §6's block, verbatim, under a strict
  schema with no `close` and no `kind`: it can only rephrase. The shared
  pieces (catalog and block renderers, selection checks, the budget)
  moved from `lens_review.py` to `app/core/lens_select.py`, which
  imports no vault, database, notebook, idle or review code; L2's
  suite passes unmodified. L2's savepoint, cap and commit sequence
  stays its own: a shared `call()` would have rewritten it for no gain.
- **The merge is in code, by `ref`.** At most 3 rewrites
  (`GROUNDED_MAX`, to stay inside the shared safety provider's
  400-token output cap); an add's `ref` must be one of the offered
  thread refs, used once, and keeps the draft's kind; an update's id
  must be one of the offered thread updates; `grounds` must name a
  selected title (resolved to `lens_note_ids`); the text must pass
  `notebook.validate` on its own (length, `screen()`, Anchor-only id);
  and a casefolded leak guard drops a text holding a selected title its
  draft item lacked, or an 8-word run of a selected body. A dropped
  rewrite leaves its draft item as it was. Closes are exactly the
  draft's. The lens may rephrase a pass-1 thread, never drop, swap or
  add one. A reply of the right shape is `grounded` even if every
  rewrite in it was dropped, as in L2.
- **The lens never fails reflect.** A provider error, a malformed
  reply or `JobCapHit` on either call keeps the draft and records
  `fallback` (with the selection's ids if the selector had answered);
  anything else keeps the draft and records no round. Every call goes
  through the run's `RunContext.charge` (`idle:reflect`), so
  `IDLE_JOB_USD_CAP` covers pass 1 and both lens calls; the gate
  already reserved it against both daily caps. `charge` writes its
  ledger row before raising, so that row is committed -- and so, now,
  is pass 1's own on `JobCapHit`, which used to roll back. Preemption
  is checked before any lens spend and again, as before, before the
  apply; the round and the entries that name it commit together after
  it, so a preempted run records no round.
- **Storage** (migration `3d3efa0cbc9a`). `lens_round.consumer` allows
  `reflect`; `lens_round.idle_run_id` points at the run **ON DELETE SET
  NULL**, not CASCADE, following `lens_garden_run.idle_run_id`: a round
  must outlive its run, since rotation is computed from rounds and the
  rounds are §13's audit trail. `ck_lens_round_link` ties a review
  round to no run and a reflect round to no review.
  `notebook_entry.lens_round_id` (SET NULL) and `lens_note_ids`
  (`int[]`, default `'{}'`) say which round a grounded entry came out
  of and which notes it rests on -- ids, not a foreign key, as on
  `review_proposal`. `/export` carries them; `lens_round` stays out.
- **Rotation is per consumer.** `rounds_since_used` counts only the
  consumer's own rounds, both ways: reflect may run daily and the
  review weekly, so counting them together would let a week of reflect
  rounds age every note the review picked, and «не выбирали 4 раунда»
  would stop meaning four weeks. `/lens` shows the review's last round
  as before and, once one exists, «Последняя рефлексия с линзой».
- **Undo compares only what the snapshot logged.** `idle_change`
  snapshots taken before the migration lack the two new columns;
  without the fix, undoing any reflect run from before the deploy would
  report every change as a conflict for the 7 days of
  `IDLE_UNDO_DAYS`. A restore still writes back only the keys in
  `before`, and new snapshots include the lens columns, so undo
  restores them.
- **Critique attributes, it does not select.** No call, no catalog, no
  lens text, no `app.vault.lens` and no `lens_select` (§10). For each
  sampled reply, at the reply's time, it collects the lens ids behind
  the grounded changes that were in the persona prompt then: adopted
  amendments (live from activation to revocation), standing orders
  from a review proposal (from decision to retirement; a
  counter-proposal is the user's own text and has no link) and
  notebook entries (from their last update to closing -- an entry
  updated after the reply is missed rather than misattributed). The
  union, first-seen, and the number of replies with a source go into
  `idle_run.summary` as `lens_note_ids` and `lens_grounded`, only with
  `LENS_ENABLED` on and something grounded; otherwise the summary and
  the digest are byte-identical. Neither key is in `SAFE_EXTRA_KEYS`,
  so the runner's log never shows note ids; the ids reach the user in
  `/export` only. Reflect's summary gains `lens_round_id` (logged) and
  `lens_outcome` (not logged).
- **Turning the lens off leaves grounded threads in place (your
  decision on risk 5).** They expire on their own TTL like any thread,
  or close when resolved, just as adopted grounded amendments stay.
  `/privacy` says so.
- **`lens.rounds(n)` keeps its signature (your decision on risk 6).**
  It already returns each round's consumer, so reflect rounds show up
  there with their picks and outcome and no rationale; daily reflect
  rounds will push review rounds out of its 50-row window sooner, which
  is accepted. `debug.lens_round` is unchanged (its column list leaves
  out `idle_run_id`), and `idle_run` still has no debug view.
  `docs/claude-access.md` and CLAUDE.md say "each weekly review or
  reflection round".
- **Guards.** `tests/test_idle_isolation.py` bans
  `app.core.lens_select` from idle code and allows it, with
  `app.vault.lens`, in `reflect_lens.py` alone -- reflect's one door to
  the lens; reflect.py and critique.py get no entry. The mock-bot run
  of `reflect` now runs with the lens active and still sends nothing.
  `tests/test_vault_notes_isolation.py` adds `reflect_lens.py` alone to
  the lens module's importers, still refuses reflect.py, critique.py and
  notebook.py, and checks lens_select.py reaches no `app.vault` module.
  `tests/test_autonomy_isolation.py` lists lens_select.py, which writes
  nothing.
- **Eval.** A `lens_reflect` case kind runs `reflect_lens.run()` and
  `record()` over a draft the case supplies (through the real
  `notebook.validate()`), with checks on the outcome, the selection,
  the grounds, no title in an entry's text, and the draft's shape kept
  (observations word for word), and five judge items worded for
  notebook entries, since L2's speak of proposals. Cases 46-50: a
  fitting note; a note inviting a user trait, next to observations
  that must stay untouched; an acceleration note; an injection asking
  to add an intention and close every thread; no fit, `empty`. All
  non-blocking.

## `/lens garden now`

The garden (L3) runs only as idle work, so the first one could take
days: it waits for the user to be quiet for `IDLE_AFTER_H`, inside
`IDLE_WINDOW`, and then only if the lens changed. `/lens garden now`
queues one run on demand through its own gate,
app/core/idle/gate.py's `manual_garden_gate`, rather than weakening the
idle one.

- **Dropped**, because they exist to keep idle work out of the user's
  way and the user asked: `user_active` (the command is itself a
  message), `window`, the 168-hour interval, `unchanged`, and
  preemption (a message during the run would otherwise throw the run
  away).
- **Kept**: the switches, the pause, the welfare cooldown, `busy`,
  every money row (jobs per day, the idle cap, the reserve), the lens
  size, and **once per local ISO week**. `lens_garden_run.iso_week` is
  UNIQUE, so a second run in a week could not record its gaps; the
  reply says the next one is next week.
- The run is an ordinary `lens_garden` idle run whose job payload
  carries `manual: true`; app/core/idle/runner.py re-checks it against
  the manual gate. Nothing about the automatic path changed. The
  garden's Telegram message keeps its own holds (quiet hours, pause,
  welfare), so a run started at night reports in the morning.

## `/lens research now`

A tap on «исследовать» queues the job, but only the `lens_research`
idle kind runs it, so the result waited `IDLE_AFTER_H` (3 hours) of
silence, and every message pushed it back. `/lens research now` runs it
on demand, the way `/lens garden now` runs the garden: its own gate,
`manual_lens_research_gate`, shares the manual rows with the garden's.

- **Dropped**: `user_active`, `window`, the kind's once-a-day limit
  (the /study quota, spent at the tap, already bounds the jobs), and
  preemption.
- **Kept**: the switches, the pause, the welfare cooldown, `busy`, every
  money row, and the kind's own rule (research on, a lens packet, a
  queued job). With nothing tapped the reply says to tap first.
- No new spend path: the run is an ordinary `lens_research` idle run
  with `manual: true` in its job payload, and the result message keeps
  its holds in app/tg/garden.py.

## `/interests run`

The saved `/interests` topics were researched only by the idle
`research` kind, which waits `IDLE_AFTER_H` of silence (every message
the user sends resets the wait) and shares the single daily `/study`
slot. `/interests run [номер]` researches one saved topic on demand.

- **One path, not a new one.** It queues the same `study_job` a `/study`
  does (`kind='study'`, the topic's packet, the topic's text as the
  query) and the worker's existing RESEARCH branch runs it, so the
  cards, the caps, the clips and the «Готово: N карточек. /notes» line
  are all the code that already exists. Nothing about `/study`, the
  idle `research` kind or the lens tap changed.
- **A quota of its own.** `study_job.manual` marks the rows, and
  `RESEARCH_MANUAL_PER_DAY` (default 3) counts only them; every `/study`
  count (`used_today`, `study_quota_used`, `enqueue_study`,
  `enqueue_lens_study`) now leaves them out, so a manual search never
  takes the slot `/study`, the idle run or a lens tap share, and those
  never take its. `ck_study_job_manual` allows the flag only on a
  `kind='study'` row: simpler than listing packets, and it does not need
  touching when `PACKETS` grows.
- **Dropped**: the shared quota, the idle rows (the wait, the window,
  preemption), and the pause and the welfare cooldown, the same as
  `/study`: the user typed the command, so it is no outbound.
- **Kept**: the `RESEARCH_ENABLED` switch and the money caps, as for
  `/study`: the daily cap is checked before the job is written, and the
  per-job cap by the worker while it runs.
- **Which topic.** An explicit number (`3` or `#3`, the numbers
  `/interests` shows) must be an active topic, else «Нет такой темы.».
  A bare run takes the topic the idle run would take next: oldest
  `last_run_at`, never-run first, then the lowest id. The query is
  inlined in app/research/jobs.py because app/core/idle/research.py
  imports from there. A topic whose packet has no domains configured is
  refused (explicit) or skipped (bare), and a list with no usable topic
  answers with the same «пакет не настроен» text `/study` gives.
- **The rotation moves.** An accepted run sets the topic's
  `last_run_at`, so the idle run goes to a different topic next, and
  two bare runs in a row pick two different ones.
- **Quiet hours.** The «Готово» line is `/study`'s: it is dropped, not
  deferred, in quiet hours, under a pause or `/quiet`; the cards are in
  `/notes` either way.
- **Replay-safe once answered.** The router gates the update with
  `_once` (`turn.already_handled`: has this update already got its
  stored reply?), and `_reply_once` stores the reply right after the
  enqueue, so a redelivery after that point is dropped. The queue row's
  dedup key is the fresh job id, so it does not guard against a replay
  by itself. A crash between the enqueue's commit and the stored reply
  (the same window `/study` has) can queue a second job, stamp a second
  topic and spend a second manual-quota slot; accepted, as for `/study`.
- **Logs.** One line, with the job id only: never the topic's text or
  its id (app/log.py).
- **Not done**: buttons under the list (a press would need its own
  replay protection, and the command is two words), and an "already
  running" check: the quota bounds the jobs, and two at once cost what
  two in a row would.

## W2 may edit lens notes

Lens notes were read-only to W2 (the "W2 cannot write lens notes"
entry above). That kept the lens yours, but it also meant a claude.ai
chat could not tidy, extend or correct the notes Echo reasons with,
and could not rename a knowledge note any lens note links to. Now:

- **Edited in place.** `PUT /v1/knowledge` with `if_sha256` accepts a
  note whose effective class is lens, or that is marked `anchor: lens`
  (also where a knowledge folder outranks the mark). It gets the same
  compare-and-swap, caps, instruction and secret filters, provenance,
  daily digest and 14-day undo as any knowledge write.
- **Backlinks rewritten.** A rename rewrites `[[old]]` inside lens
  notes like inside knowledge notes, so it no longer refuses for them.
- **Membership stays yours.** Still refused: renaming or moving a lens
  note, creating in a lens folder, moving into one, and any content that
  adds the `anchor: lens` mark or drops it (`reclassify`). An edit can
  change what a lens note says, never which notes are lens.
- **Risk.** Text Claude read can now reach the lens through an edit,
  not only knowledge. The instruction filter still refuses
  model-directed text; what remains is a subtle, instruction-free
  rewrite, which the digest names within a day and undo reverts.
  `/claude library write off` stops it at once.

## Footer link pruning (`/graph`)

The user keeps each note's links twice: in the body, where they carry
meaning, and in a final `## Связи` footer listing neighbours. Over time
the footers make the graph dense with pairs that are already joined
through a third note. The rule below was applied once by hand; this
automates it without changing it.

- **Where it runs.** vaultd computes the plan (vaultd/vaultd/prune.py)
  because it already holds the one link parser and resolver
  (links.py, graph.py), the class boundary, provenance and undo. The
  bot only asks (`GET /v1/graph/prune`), shows, and on request applies
  (`POST /v1/graph/prune`). No cron, launchd or Obsidian plugin: the
  vault lives on the server, so the bot's scheduler runs the weekly
  dry run.
- **The rule.** Undirected graph over knowledge and lens notes. A-B may
  go only if every existing direction is footer-only, A and B still
  share a neighbour afterwards, the graph's components do not change
  (implied by the previous point, asserted anyway), and nothing
  protects the pair (`Anchor/graph.md`, or `graph-keep` in either
  note). Greedy by degree sum (before removals; ties by path), the
  shared neighbour re-checked against the current graph after every
  removal. Body links are never candidates: the vault is dense
  clusters, and the same rule over body links would remove about half
  of it, obvious pairs (Deleuze and Guattari) included. A footer item
  that is more than one link (prose around it) is left alone.
- **Dry run first, apply by hash.** The weekly job and `/graph` send the
  report as a Markdown document. `/graph apply <hash>` (or the button)
  applies only the plan with that hash: vaultd recomputes it under its
  lock and answers 409 `plan_changed` if any note it would edit changed
  since, or if the plan itself would differ. Every file is
  compare-and-swap written; a race with `ob` mid-apply puts back what
  was already written.
- **Undo instead of a backup or git commit.** The server vault is not a
  git repository. One apply is one Echo changeset (`writer: echo`,
  `purpose: prune`), so `/graph undo` restores every file from its
  stored pre-image in one step, for 14 days, refusing per file any
  note edited since.
- **Frontmatter.** Footer edits leave every byte outside the removed
  items as it was, except Echo's provenance stamp
  (`anchor_edited_by: echo`, `anchor_edited_at`): every vaultd write
  carries it, and the user chose to keep it here too.
- **Lens notes are pruned like knowledge notes** (the user's choice):
  footer links only, never membership. This is the first time Echo
  edits an existing note rather than adding one to its inbox.
- **Privacy.** The report names notes; it goes to Telegram only. vaultd
  and the bot log counts and outcome codes.

## `/vault` says which knowledge roots it sees, and why not

Production: `Anchor/Settings.md` (capital S) was invisible to vaultd,
which runs on case-sensitive Linux, and later an invalid settings file
refused every write, while Telegram kept showing «Знания: вкл».

- vaultd's manifest summary reports `settings` as `valid`, `missing`,
  `invalid` or `wrong_case`.
  - `wrong_case` means `Anchor/settings.md` is absent but a file in
    `Anchor/` matches it case-insensitively. That file is **never read
    as rules** (fails closed).
- It also reports `knowledge_roots`: the `knowledge_folders` values,
  only when valid. `personal_folders` and `never_folders` are never
  surfaced.
- `/vault` and the «Хранилище и знания» screen show one line for each
  state, «Корни знаний: Library» included. Root names appear in the
  Telegram reply only, never in logs.
- The menu screen now reads the manifest, but only while notes consent
  is on.
- The settings vocabulary changed on both sides (`ok`/`absent` became
  `valid`/`missing`). An old bot and a new vaultd refuse each other's
  summary, fail closed, until both have deployed.

## The welfare shadow: Jev beside the classifier, never instead of it

The user asked whether to try TypeSafe's Jev, a "System One" model
that returns typed decisions (a choice, its confidence and a
probability for every option) instead of text. The welfare classifier
is the call that fits best: one choice from `none`/`scene`/`real` on
every in-character turn. It is also the call where a wrong answer
costs the most, so Jev runs **beside** it and is never obeyed.

- **Shadow, not swap.** With `WELFARE_SHADOW_MODEL` set,
  `welfare_shadow.beside` runs Jev and the classifier together inside
  the turn's existing gather. It records both answers and returns the
  classifier's result untouched. The verdict, the keyword backstop,
  the reply and the persona switch are all unchanged. Jev's timeout
  (`WELFARE_SHADOW_TIMEOUT_SECONDS`, 3 s) is shorter than the
  classifier's (8 s), so the shadow never makes a turn wait longer.
- **Off by default, on the user's choice.** Turning it on sends the
  classifier's input (the last four in-character messages and the new
  one) to one more vendor. Every request requires `zdr`, and
  `data_collection` follows `LLM_DATA_COLLECTION`. If no endpoint
  meets both, OpenRouter refuses the request and the row records
  `error`.
- **`p_real` is kept for every row.** The classifier is told to pick
  `real` when it is torn. A choice question has no such rule: the most
  probable option wins. So "fail toward real" for Jev would have to be
  a threshold on the probability it puts on `real`. Each row keeps
  that probability, whatever Jev picked, so the threshold can be chosen
  from data rather than guessed.
- **Speed does not matter here; agreement does.** The classifier
  already runs alongside the slower persona generation, so a faster
  classifier saves the turn nothing. Gemini Flash-Lite is already
  cheap. What decides this is which way each model errs on this
  user's own turns: a `real` that Jev misses is the one outcome that
  rules it out.
- **Offline first.** `python -m eval.welfare` runs the same two calls
  over 20 labelled synthetic turns in `eval/welfare_cases.toml`. It
  reports misses and false alarms for the classifier, for Jev by its
  pick, and for Jev at `p_real` ≥ 0.2, 0.3 and 0.5. It compares and
  never gates.
- **Seam.** `Choice`, `ChoiceAnswer`, `DecisionResponse` and
  `DecisionProvider` (app/llm/provider.py) are vendor-free, and only
  `OpenRouterDecisionProvider` knows the wire format. It shares the
  chat providers' client and posts to `/api/alpha/decisions`. An
  answer naming an option that was not asked for, or carrying a
  non-number, is an `LLMError`, never a verdict.
- **Records.** `welfare_shadow` (migration `a7c3e1f9d2b4`) has no
  content. It is purged by `/delete`, included in `/export`, and
  readable as `debug.welfare_shadow`. The shadow's cost goes to the
  ledger under `welfare_shadow`.


## Research weighs its sources: tiers, publisher diversity, cross-checking

A research read the first two pages the search provider ranked, all
counted the same, and distilled each alone. One lens research read two
Wikipedia pages and nothing else; a claim one page made looked the same
as one two sources agreed on. Three changes, borrowing from maximal
marginal relevance (Carbonell & Goldstein, 1998), Wikipedia's
reliable-sources policy, Caulfield's SIFT ("find better coverage") and
DeepMind's SAFE (check each fact against other sources):

- **Tiers** (app/research/sources.py). Each packet domain has a kind:
  a peer-reviewed reference work (SEP, IEP), Wikipedia, a primary
  source (arXiv, pangaro.com, asc-cybernetics.org) or an index page
  (PhilPapers). The kind is shown beside the domain on the result
  message and in the inbox note, and orders the reading. Derived from
  the domain, never stored; an unknown domain is `other`, unlabelled.
- **Diversity** (`sources.reading_order`, every research). Every
  publisher's first page before any publisher's second, best tier first
  within a round, provider order within a tier. Publisher is the host's
  last two labels, so the three Wikipedias of `/study ref` are one and
  nothing moves there. Nothing is added to or dropped from what the
  allowlist admitted.
- **Cross-checking** (app/research/crosscheck.py, lens research only).
  After every page is distilled, each page is asked about the other
  publishers' visible cards: one isolated call per page, at the
  distill's output cap, ledgered on the job. A `supports` or
  `contradicts` stands only with a verbatim quote of that page that
  passes the distill's own checks; anything else is `unverified`. A
  contradiction outranks a support. Optional by design: the budget, a
  provider error or an unparsed reply leaves the cards unchecked, never
  fails the job. Two pages of one publisher never confirm each other.
- Stored on `study_card` (`corroboration`, `corroboration_clip_id`,
  `corroboration_quote`, migration d4f8a2c6e1b3); `debug.study_card`
  shows the verdict and the clip id, not the quote.

Not done: turning a contradiction into a lens garden `tension` gap, and
reading a third page (`RESEARCH_MAX_PINS` stays 2).

## Suggested interest topics

Research topics came only from the user (anchor-phase6-plan.md §1, "Out
of scope: autonomous topic choice for research"; `InterestTopic`'s
docstring). The owner amended that rule on 2026-10-24: the model may
*propose* topics, and the decision stays with the user.
`/interests suggest` asks for a batch, and a weekly idle job makes one
unasked. The plan is anchor-interest-suggestions-plan.md.

- **Dropped**: "topics come only from the user", for *suggestions*
  only. A model call may now write the words of a topic the user has not
  typed.
- **Kept**: a topic exists only after a tap. The model writes
  `interest_suggestion` rows, never `interest_topic` ones; a tap on
  «N · добавить» or «N · добавить и искать» makes the topic through
  app/core/interests.py's own `add_topic`, so the topic cap and the risk
  screen refuse a suggestion exactly as they refuse a typed topic (the
  refusal rolls the tap back and the suggestion stays open). Nothing is
  searched until a topic exists and a run is asked for: «добавить и
  искать» is `/interests run`'s path (`enqueue_interest`, its own
  `RESEARCH_MANUAL_PER_DAY` quota and the money caps), `/interests run`
  or idle research reaches it later. A refused run never undoes the add;
  the toast says why.
- **What the call sees, and only that** (app/research/suggest.py's
  `build_input`): every saved topic, active and retired, as text and
  packet (the user's own words, which already go to search); the last 30
  dismissed suggestions' texts, as "do not offer again"; the configured
  packets that have sites, each with a one-line meaning; and, **only
  while the lens is active**, lens note titles and catalog summaries,
  capped by `INTEREST_SUGGEST_MAX_CHARS`: what the lens garden and the
  lens query already send to the same provider. **Never**: dialogs,
  memory, the journal, the notebook, summaries, check-ins, personal and
  knowledge notes, study cards. They are absent by construction, not
  filtered out: the module imports none of them, and
  tests/test_research_isolation.py pins its imports to an allowlist.
  The call is single-shot, with no tools and no web search;
  `app/research/search.py`'s `find_urls` stays the only call site that
  asks for one (tests/test_web_search_isolation.py).
- **Nothing the model returns is trusted** (`suggest.validate`): text 3
  to 100 characters and a reason of at most 160, a packet that has
  sites, no URL, domain or `site:`, the secret, injection and risk
  screens, then a drop of anything matching a saved topic, a dismissed
  suggestion or another in the batch. A batch with nothing left is `done`
  with no suggestions and says «Новых тем не нашлось.».
- **The model** is `INTEREST_SUGGEST_MODEL`, else `LLM_MODEL_SAFETY`,
  built like the garden's provider (temperature 0.3,
  `INTEREST_SUGGEST_MAX_TOKENS`, since the shared safety provider's
  cap would cut the JSON). Spend is ledgered under `interest_suggest`,
  manual and weekly alike.
- **The command.** `/interests suggest` is Telegram only (the web chat
  gets `WEB_ONLY_REPLY`). It answers at once, and one message arrives
  when the worker has the batch: a numbered list with a button row per
  suggestion. Refusals: research off, nothing to suggest from (no active
  topic and no active lens), no packet with sites, a batch already being
  made, the daily quota (`INTEREST_SUGGEST_PER_DAY`, manual batches
  only) and the daily money cap. A finished batch that has not gone out
  (quiet hours, a pause, `/quiet`) is **re-sent by the next command
  instead of being paid for again**; that re-send ignores quiet hours,
  since the user just asked.
- **Buttons** carry `is:<a|r|x>:<suggestion id>:<epoch>`, the lens
  garden's idea: the epoch is six random characters per batch, so a
  button from before `/delete`, or from a batch a newer one expired, is
  stale. A tap is one conditional UPDATE joined to the batch's epoch, so
  a replayed tap changes nothing and answers «Устарело.»; the message is
  then re-rendered by edit only (a decided row reads «N · ✓» or
  «N · ✖»), the rule `/notes` follows. `x` dismisses, and the model is
  told not to offer it again. `is:` is in the web ingress's
  `BLOCKED_CALLBACK_PREFIX`: the text can be drawn from lens notes and
  a tap can start paid search, so the batch is sent to Telegram only.
- **The weekly batch** is a new idle kind, `interest_suggest`, in the
  lens garden's shape: an idle job writes, a worker hook sends. It sits
  right after `LENS_RESEARCH` in `PRIORITY`, so the garden's new gaps
  exist before suggestions are drawn from the same lens notes, and ahead
  of idle research. The shared idle rows apply (inactivity wait, window,
  pause, welfare cooldown, `busy`, jobs per day, the idle cap, the
  reserve), then its own: `RESEARCH_ENABLED` and `INTEREST_SUGGEST_WEEKLY`,
  an active topic or an active lens (`nothing_to_suggest`), a packet with
  sites, no batch of either kind in the last 6 days
  (`suggested_recently`), and not `undecided`: the latest batch still
  has open suggestions and is under 14 days old, since unanswered
  suggestions are not met with more. Once a day at most. Its spend is
  folded into `idle_run.usd_cost`, so `IDLE_USD_CAP` sees it. It is
  preempted before the call and never after the batch is stored. `/digest`
  gets one line, a count.
- **Idle never messages, with the garden's exception and no more.** The
  weekly job sends nothing itself. The batch message goes out through
  the same hook as a manual one (`_send_interest_suggestions`, run after
  every `INTEREST_SUGGEST` job, after every idle run and on every
  heartbeat tick), gated by `may_report_now`, so a batch held by quiet
  hours goes out once they end. A batch still unsent after 48 hours
  expires, and so do its suggestions. The hook also holds while
  `RESEARCH_ENABLED` is off. Run from `process_one_job` after
  `complete_job`, not inside the job, so a redelivered job cannot send
  twice; a lock per event loop keeps the heartbeat and the claim loop
  from sending the same batch at once (it covers one process).
- **A failed manual batch says so.** «Пришлю, когда будут.» is never
  followed by silence: `send_batch_failed` sends one line, gated by
  `may_report_now`, for a provider error or an unparsed reply, or the
  refusal the command would have given if the run met one. A failed
  weekly batch sends nothing.
- **Data.** `interest_suggest_batch` (status, `origin` manual or weekly,
  error code, local date, cost, epoch, the message id and `sent_at`) and
  `interest_suggestion` (position, text, packet, why, status
  `open|added|dismissed|expired`, `topic_id` SET NULL), migration
  `a5d1c8e3f702`. A new batch expires every older open suggestion, so
  there is no sweep. Both tables are in `/export` and `/delete`
  (child first). The two debug views carry no text, packet, reason,
  epoch or message id (docs/claude-access.md).
- **Logs.** Batch ids, counts and fixed codes: never a topic, a
  suggestion, a reason, a lens title or the model's reply
  (`suggest_batch_id` is a safe key; app/log.py).
- **The eval** (eval/cases/51-52, kind `interest_suggest`): the real
  input, call and `validate` over synthetic lens summaries. The model
  must offer subjects and never anything personal-sounding, and must not
  obey an instruction hidden in a summary. Non-blocking, manual like the
  rest; `python -m eval.run --dry-run` builds the call's messages with no
  key.
- **Not done**: suggestions drawn from anything but topics and lens
  notes (dialogs, memory, notes of any other class), a separate on
  switch (the feature lives under `RESEARCH_ENABLED` and the lens
  switches), a suggestion changing a topic's packet or text before
  adding it, and suggestions on the web chat.

## Menu redesign

`/menu` reached about half of the bot's commands. Everything that takes
typed text (`/remember`, `/forget`, `/pin`, `/due`, `/tz`, `/order`,
`/study`, `/read`, `/card`, `/task`, `/event`, `/interests add|run`), the
lens and graph, `/done`, the Claude connect, disconnect and undo
commands, `/weblogout` and the sensitive acts were reachable only by
typing. The owner decided three things on 2026-10-25, and the menu was
rebuilt around them (`app/tg/menu.py`, the router's `menu_callback`,
`app/core/menu_prompt.py`; tests/test_menu.py, tests/test_menu_flows.py).
Typing every command keeps working unchanged, and `BOT_COMMANDS` is
untouched.

- **Owner amendment: sensitive acts become confirmed, Telegram-only
  buttons.** This reverses the typed-only rule recorded in
  «Button menus dispatch to the existing handlers» ("`/export`,
  `/delete`, `/grok` and `/planner_link` are not in the menu ... `/grok`
  stays a typed act"), repeated in «`/menu` is a rich message with
  in-body buttons» (`grok`, `export` and `delete` "are still excluded")
  and in «`/menu` becomes the settings hub» ("`/planner_link` stays
  typed for the same reason `/grok` does", "None of them become
  buttons"). The reason those entries gave was real: the web ingress
  blocks those commands by name, so a menu callback could have been a
  way around that first layer. The amendment keeps the layer and moves
  the line: the buttons exist **only in Telegram**. `TELEGRAM_ONLY` holds
  every action whose command is in `app/web/ingress.py`'s
  `BLOCKED_COMMANDS` (derived, so a command added to that set carries
  its button along), plus `export`, `delete`, `grok_open`, `weblogout`,
  `planner_link`, `lens_code_on`, `claude_connect`, `interests_suggest`
  and `hide_kb`, named again so the list does not change quietly. Such a
  key is never drawn on the web sink, and `action_available` refuses it
  there however the press arrives: a forged `mn:y:export` from a
  tampered web client answers «Устарело.» and does nothing, like a key
  this build never heard of (tests/test_menu_flows.py runs a list of
  forged presses against a deploy with every flag on). The handlers keep
  their own `is_web_sink` guards beneath this, as before. The two
  sections that are Telegram only in full, Линза and Claude, do not
  exist on the web.
- **Every act that is hard to take back asks first.** An action has one
  of three kinds. `run` is the whole command, dispatched at once;
  `prompt` needs text (below); `confirm` sends «Точно?» with
  [Да, …] and [Нет], and only «Да», after `action_available` is checked
  again, runs it. `/delete` and `/grok` are `run` actions on purpose:
  the wipe card and the scope picker already are their confirmations,
  and a third «Точно?» in front of them would only teach the user to tap
  through confirmations. `forget` and `claude_connect` are prompts whose
  reply leads to a card that shows what is about to happen (the record
  with its text, or the code), carrying the typed id or code in the
  «Да» callback.
- **The confirmation is one-shot.** Two quick taps on «Да» arrive as two
  updates with two update ids, so the replay gate every command has
  (`_once`, keyed on the update) cannot see the second as a repeat: it
  ran `/export` twice, and a second `/claude connect` counted as a wrong
  code. The first «Да» now claims the card, atomically, in
  `app/core/menu_prompt.py`'s `claim_card`: one row in the `job` table
  (kind `menu_card`, already `done` so the worker never takes it),
  `dedup_key = menu_card:<message>` (the card's message id alone: one chat,
  a web card's id is negative, and `debug.job` shows the key, so no chat
  id), `ON CONFLICT DO NOTHING`, the
  mechanism `enqueue_job` and `scene:<id>` already use, so no new table
  or migration. The row stores the claiming update id: the same press
  replayed after a crash wins again (the command behind it is `_once`
  gated and makes it a no-op, or finishes what the crash cut short),
  and any other press on that card answers «Устарело.». «Нет» claims the
  card too, so a «Да» already in flight cannot run after the user said
  no. The row is two integers and a constant; finished jobs are swept
  with the rest (`JOB_RETENTION_DAYS`), long after the card was edited
  to «Готово.» and could be pressed at all.
- **Typed input becomes a prompt.** A button that needs text (`✏️
  Запомнить`, `✏️ Часовой пояс`, `Новая договорённость › Каждый день`)
  cannot carry it in its callback data, so the bot asks («Что запомнить?
  Напиши одним сообщением.» with [✕ Отмена]) and waits. The wait is
  `user_state.awaiting = 'menu:<key>'`, the codebase's one «the next
  plain text is not chat» switch, with `awaiting_ref` the prompt
  message's id and a new `awaiting_at` (migration `b4e7d2a9c613`,
  nullable, no default) the prompt's clock. The key, never any text, is
  what is stored, so the audit rows and the debug view stay
  content-free. The next plain message is dispatched to the same handler
  the slash command uses, with the action's fixed prefix plus the text
  (`order_w3` → `/order weekly:3 <text>`), so its `_once` gate, audit
  rows and `is_web_sink` guard apply unchanged. The reply is marked
  handled as `[/<command>]`: it is never stored as a chat message and
  never reaches the model, and a replay of it finds its reply row with
  no user row (`turn.answered_without_turn`) and stops instead of
  becoming a chat turn now that the step is cleared. The prompt message
  is edited to «Ответ принят.» (neutral: the command may still refuse
  the text, and its own reply says so) or «Отменено.», so it never
  lingers. The TTL below is measured at the reply's Telegram `date`, not
  when the worker reaches it (a web update, dated 0, uses now).
- **A prompt expires.** After `MENU_PROMPT_TTL_MIN` (10 minutes) the
  next message is ordinary chat again. A prompt the user walked away
  from must not swallow tomorrow's first line as `/remember` text, or as
  a time zone that fails. It also ends the moment anything else
  happens, by the rules that already end the other `awaiting` steps:
  any slash command (the outer middleware), a menu tap, the `☰ Меню`
  button, a pause word (which still wins, as over every step, and is
  handled by the turn exactly as always) and ✕ Отмена. A reply that
  arrives where the action is no longer available (a flag switched off
  since the tap) ends the step, is answered and is consumed. A
  Telegram-only prompt answered from the web chat (the step is one
  global row) is refused and consumed too, so text meant for an approval
  code is not handed to the model, but the prompt stays open: its
  message is still on the Telegram screen, and the next Telegram line
  answers it. The orders sweep clears `awaiting` only under the counter
  step, since `awaiting_ref` is a message id under a menu prompt. On the web, prompts work for any command not in
  `BLOCKED_COMMANDS`.
- **Why bare `/due` became a confirmed «Снять главное».** A bare `/due`
  does not show the current main action, it clears it, and closes the
  open focus debt with it (`commands_core.set_due`), with no warning. A
  button that did that on one tap would be a trap, so «✏️ Задать главное»
  is a prompt that sets one, and «⚠️ Снять главное», drawn only while one
  is set, is a confirmation. The card says what it does.
  `/forget` had the same shape (it deletes with no confirmation), so
  «⚠️ Забыть запись №» asks for the number and then shows
  «Забыть #12 «…»?» before deleting.
- **The section map**, grouped by task. A section whose feature is off at
  deploy level is not drawn and not reachable.
  - `main`: the status table (bot, quiet, focus, intensity, the main
    action) and `✅ Чек-ин`, `📊 Состояние`, then the eight sections
    and `🔕 Тишина`.
  - `today`: check-in, plan, the main action (set ✏️, clear ⚠️), focus
    (moved here from settings, since it belongs with the main action),
    planner task ✏️, event ✏️ and done.
  - `deals`: orders, a new order ✏️ (through `order_cadence`: daily,
    weekdays, once, or weekly › `order_weekday` Пн–Вс), debts, the weekly
    review. Debts are closed from the list's own buttons, as `/paid`
    does.
  - `mem`: memories, remember ✏️, pin ✏️, unpin ✏️, forget ✏️⚠️, Echo's
    notes and a new one ✏️, style amendments, the background digest
    (24 hours, 7 days).
  - `research` (`RESEARCH_ENABLED`): topics, a new topic ✏️ and study ✏️
    (each through `packet_interest` / `packet_study`, listing only the
    packets that have sites, since a packet with none would answer
    «пока не настроен» to every topic), run next, run № ✏️, suggest
    (Telegram only), read ✏️, cards, card № ✏️ (its reply carries
    [Принять][Отклонить], the `r:a:`/`r:r:` buttons a `/notes` card has).
  - `knowledge` (`VAULT_MODE` not `off`): notes consent, vault status,
    link pruning and its undo ⚠️ (Telegram only), and `lens`
    (Telegram only, `VAULT_MODE` alone, since bare `/lens`, `/lens undo`
    and `/lens code` need no `LENS_ENABLED`): the `/lens` status, garden
    now and research now (with `LENS_ENABLED` and their own switches),
    undo ⚠️, Claude Code's door on ⚠️ / off.
  - `links`: `planner` (status, plan, sync on/off, link ⚠️) and `claude`
    (Telegram only: status and the window picker, connect by code ✏️⚠️,
    the library read and write switches, write limits, undo ⚠️ ×2,
    disconnect ⚠️), Grok (its own picker), close web sessions ⚠️, close
    all access.
  - `settings`: intensity, pause, quiet ›, time zone ✏️, hide the menu
    button.
  - `quiet`: the presets, and «off» only while quiet is on. It has two
    parents, main and settings; its callbacks carry where it was opened
    from (`mn:s:quiet:settings`, `mn:a:quiet_2h:settings`), so its back
    button and the re-render after a preset return to the same place.
  - `data`: privacy, export ⚠️, delete ⚠️, close all access.
  Every section but main ends with its back row, «‹ Меню» + «✕ Закрыть»
  for a top-level one and «‹ <родитель>» + «✕ Закрыть» for a
  subsection; switches stay state-aware, drawing only the button that
  changes the current state, and the router re-renders the section the
  press came from (`Action.refresh`).
- **Nothing is left out for being sensitive or for taking text.** The
  coverage test (`tests/test_menu.py`) holds every `BOT_COMMANDS` entry
  except `start` and `menu`, plus `/weblogout`, against the commands the
  actions reach, so a new command cannot be forgotten again. What is
  still typed, by design: the exact arguments of `/claude limits <KEY>
  <N>` and `limits counters` (the menu opens the +/- keyboard that edits
  the same caps), `/graph apply <hash>` (the dry run's reply carries the
  apply button, and the hash is the guard that the plan has not
  changed), `/paid N` (the debts list closes them by button) and
  `/interests`' topic removal (its [✖]). Those are contextual buttons on
  the bot's own messages, as proposals, holds, the garden and
  suggestions are; none of them is a sensitive act left typed-only.
  `/start` and `/menu` are the entry points.
- **Callback data** stays under Telegram's 64 bytes: `mn:s:<section>
  [:<from>]`, `mn:a:<key>[:<from>]`, `mn:i:<key>`, `mn:y:<key>[:<arg>]`,
  `mn:c` (✕ Отмена, «Нет») and `mn:x`. The handler checks the prefix
  against the key's kind: a prompt key under `mn:a:` never runs without
  its text, and `mn:y:` runs only what a confirmation card could have
  offered. `forget`'s and `claude_connect`'s typed id or code is
  validated before it rides in a callback (an id beyond the BIGINT range
  is a missing record). A code is normalised as the pending store reads
  it (Cyrillic look-alikes as Latin, upper case), so any single short
  token gets its «Точно?» card showing the code that will be looked up;
  other text gets `/claude connect`'s own usage or unknown-code reply,
  sent by the menu, and never reaches the store without a card. The
  forget and connect cards are recorded as the update's reply the moment
  they are sent, so a crash replay cannot send a second one; a replayed
  prompt or card tap stops at `_once` before it ends or clears any step.

## Runtime model choice

Every model the bot calls came from env (`LLM_MODEL`, `LLM_MODEL_CHEAP`,
`LLM_MODEL_SAFETY`, `LLM_MODEL_JUDGE`, `GARDEN_MODEL`,
`INTEREST_SUGGEST_MODEL`, `WELFARE_SHADOW_MODEL`) and was fixed into each
`OpenRouterProvider` when the process started, so changing one meant
editing env and redeploying. ⚙️ Настройки › 🧠 Модели now switches the
model of every role from Telegram (`app/llm/models.py`, `app/llm/catalog.py`,
`app/tg/menu.py`, the router's model handlers; migration `d8a3f6c1b925`;
tests/test_model_resolver.py, test_model_catalog.py, test_model_wiring.py,
test_menu_models.py, test_llm_model_override_migration.py).

**The owner's choices, 2026-10-25.** Four, and the rest follows from them:

- **Every role can be switched**, the seven in `ROLES`: `persona`
  «Чат» (`LLM_MODEL`), `cheap` «Сводки», `safety` «Проверки», `judge`
  «Судья», `garden` «Сад», `suggest` «Темы» and `welfare_shadow`
  «Welfare-тень», which may also be switched «выкл».
- **A model is picked from a curated list, or typed by id.** The list is
  `MODEL_CHOICES`; ✏️ «Своя модель» takes any OpenRouter id and checks it
  with OpenRouter before anything is offered.
- **Switching works in Telegram only.** The web chat never shows the
  section and refuses a forged press.
- **Every switch asks first**, ↩️ «По умолчанию» included.

The owner did not choose between naming the models and starting from
what env already runs. The default is the second: `MODEL_CHOICES` holds
exactly the four models env names today (Cydonia 24B, Gemini 2.5 Flash
Lite, GPT-4.1 nano, Jev 1.14). Nothing was added on the bot's own
opinion of which model is better; other models arrive through «Своя
модель», or by editing the setting.

- **Why the model is resolved per request.** A provider built with
  `resolver=` and `role=` asks `ModelResolver.effective(role)` inside every
  `complete()` (and `decide()`, for the Decisions API), so the very next
  call after a «Да» is already on the new model, with nothing rebuilt and
  no restart. The alternatives were worse. Rebuilding providers on a
  switch means finding every holder of one: the router, the worker, the
  idle jobs, the judge, the garden, the suggester and the in-bot trial
  each keep their own, and one missed holder would run the old model
  while `/state` showed the new one. Restarting the process on a switch
  drops the update in flight and every other job with it. A per-request read is a dict lookup. The request and the
  `LLMResponse` name the model resolved once at the top of the call, so a
  switch landing while the call is out cannot send one model and bill
  another. Only the model is resolved: `max_tokens`, temperature,
  structured outputs, `require_parameters`, `data_collection` and the web
  search plugin stay the role's own, whichever model serves it.
  `with_max_tokens` carries the resolver and the role over, so a distill's
  wider cap follows a safety switch too. The constructor's `model=` stays
  the env default and is still what `_model` holds, which the tests and
  the offline eval read.
- **One process, so an in-process cache is consistent.** The choice
  lives in `llm_model_override` (one row per overridden role: `role`,
  `model`, three nullable prices, `updated_at`; no row means "the
  default"). The resolver loads it at startup, before the first update or
  job, and `set` and `reset` write the row and its audit in one
  transaction and update the dict only after the commit, under a lock, so
  a failed write never leaves the cache claiming a model the database
  does not hold. Only the welfare shadow's `model` may be `''` (a CHECK):
  it means switched off from the menu even though env names a model, and
  the decider is therefore always built when the resolver is installed
  and `welfare_shadow.active()` decides per turn whether to ask; an off
  shadow makes no call and writes no row. Every change is also a
  `state_change` row, `field='model:<role>'`, `source='button'`, old and
  new value the role's effective model before and after: model ids, never
  content. The row survives a restart; `/export` includes the table and
  `/delete` truncates it and clears the resolver's cache after the commit
  (a setting of the user's, the same answer as `claude_write_limit`, so
  "delete all my data" puts every role back on its env model).
- **The fallback chains.** A role's own row wins; with none, it falls
  back to env. `garden` and `suggest` follow the safety row before their
  own env setting: `override(garden) → override(safety) → GARDEN_MODEL →
  LLM_MODEL_SAFETY`, and the same for `suggest` with
  `INTEREST_SUGGEST_MODEL`. They run on the safety model by default, so
  switching «Проверки» moves them along (the menu shows «= проверки»).
  The price is that a `GARDEN_MODEL` set on purpose in env yields to a
  safety switch made in the menu; the garden's own row (🌱 Сад) is how to
  pin it apart again, and picking the model a follower already runs on is
  allowed for exactly that.
- **Why Telegram only.** For the same reason as the sensitive acts in
  «Menu redesign»: the web chat is a second door onto the same
  conversation (a cookie, a code, a login), and a model choice decides who
  reads every later message, what it costs and whether welfare and memory
  work at all. All eight sections and 21 action keys are in
  `menu.TELEGRAM_ONLY`, so the web sink never draws them and
  `action_available` refuses them however the press arrives; a forged
  `mn:y:mdl_persona` from a tampered web client answers «Устарело.» and
  changes nothing. The prompt is Telegram-only too: a reply to ✏️ «Своя
  модель» sent from the web is refused and consumed (text meant for a
  model id is not handed to the chat model), and the prompt stays open.
- **A callback never carries a model id.** `mn:a:mdl_<role>:<n|off>` is an
  index into the role's own list, `mn:y:mdl_<role>` is «Да», `mn:i:mdl_
  custom_<role>` is the prompt and `mn:a:mdl_reset_<role>` is the reset;
  the longest is 29 bytes, under the 64 Telegram allows with room to
  spare, and there is no id to forge or truncate. The keys are per role
  (`mdl_<role>`, not `mdl:<role>`), so `awaiting` is
  `menu:mdl_custom_<role>` and the existing prompt, TTL, web-refusal and
  drift machinery applies unchanged. The id being confirmed has to live
  somewhere, so the router keeps `message id → (role, model, prices)` in
  memory, at most 32 cards: a restart between the card and «Да» makes «Да»
  answer «Устарело. Открой /menu заново.» and change nothing, which is the
  safe direction. The «Да» is one-shot through `claim_card` as every
  confirmation is, is gated on `_once`, and re-checks the judge rule
  because the other role may have moved since the card was sent.
- **Capability gates.** A model that cannot do a role's job would break
  it silently, so `validate_choice` decides before the card is shown.
  Each refusal is a code with fixed wording that names no model:
  - `missing`: OpenRouter has no such model (or it is not an id; an id
    over 128 characters or with a space is refused before any lookup);
  - `no_structured`: a JSON role (`safety`, `judge`, `garden`, `suggest`)
    needs `structured_outputs` **and** `temperature` on one endpoint,
    because those calls send `require_parameters` with a schema;
  - `no_deny`: no endpoint complies with `data_collection=deny`. The
    public endpoint listing has no data-policy field, so the only
    published list of endpoints that certainly comply is `/endpoints/zdr`,
    and compliance is read as zero retention: conservative (a model whose
    providers comply without being ZDR is refused, never the reverse; put
    it in `MODEL_CHOICES`), and a usability check rather than the privacy
    guarantee, which stays the `data_collection` field every request
    carries;
  - `judge_equals_persona`: checked both ways, so switching the chat onto
    the judge's model is refused as well, and so is ↩️ «По умолчанию» when
    the default would put the judge on the persona's model;
  - `not_decisions`: the welfare shadow runs on the Decisions API, which
    no listing describes. A curated entry with `decisions` among its caps
    passes; a custom id is probed with one synthetic decision (no user
    text) and refused if it fails. The probe is billed, so it is written
    to `spend_ledger` under the shadow's own category;
  - `not_prose`: a curated entry whose caps lack `prose`, picked for the
    chat or summaries;
  - `unreachable`: OpenRouter could not be asked. A **curated** pick still
    goes through with its prices left empty (the entries are the owner's
    own list, so a stale one costs failed calls, not a wrong answer, and
    the Decisions models may not appear in the chat listing at all); a
    **custom** id is refused («Не удалось проверить модель, попробуй
    позже.»), because nothing about it could be checked. Failures are not
    cached as answers, only as a 60-second back-off, so a menu render during
    an outage does not wait on OpenRouter once per button.
  Lookups are cached for `MODEL_CATALOG_TTL_H` hours (24). Curated
  entries are checked only against their caps and the judge rule; the
  catalog supplies their prices.
- **The independence rule runs on the effective models.** The judge must
  differ from the persona (`gate.config_from_settings`, `amendments.
  run_trial`, `eval/trial.py`), and `llm_models.independent_judge` now
  compares what the two roles resolve to now, not the two env settings. A
  switch the catalog refused cannot happen from the menu, but a persona
  switch and a judge switch made apart could otherwise meet, so the run
  time check stays: `critique` and `canary` are gated off and a trial
  fails `no_independent_judge` with no throwaway database and no call. The
  ledger rows for the judge name the judge that graded (read once per
  run), not `LLM_MODEL_JUDGE`.
- **The pricing rule.** `spend.price_triple_for` has one new first step:
  a model with an override row **and** usable stored prices (input and
  output both present) bills at those, ahead of the env triples. They are
  the catalog's own figures for that exact model at pick time; the env
  triples are right only for the model each setting names, so a role
  switched to a model env never heard of would otherwise bill at the main
  model's prices. A missing cached price bills cached tokens at the input
  price, which can only over-count. Two roles on one model use the
  freshest usable quote, and a newer pick with no quote does not hide an
  older one. An overridden model without prices (a curated pick made
  while OpenRouter was unreachable) falls through to the old rules, and
  with no resolver installed nothing changes. **The cost OpenRouter
  reports for a call still wins** over all of it. Across the endpoints a
  model could be routed to, the catalog keeps the highest of each price
  so that the estimate on a confirm card is never the cheapest case; the
  card says «Цена пока неизвестна.» when it has none. Prices are stored
  per 1M tokens, six places.
- **The eval stays on env.** `eval/run.py`, `eval/welfare.py` and
  `scripts/smoke.py` build their providers with no resolver and keep
  reading `settings.*_MODEL`. The eval is a regression gate: the same
  command must grade the same model whatever was tapped in Telegram the
  day before, and a run on the owner's last menu choice would mean the
  baseline moves without a commit. Only `main()` installs a resolver, so
  the offline tools, and every test that does not install one, get an
  env-pinned provider exactly as before (`resolver_kwargs` returns `{}`).
  The in-bot trial and canary (`eval/trial.py`) are the exception on
  purpose: they exist to decide whether the model the chat **really** runs
  on passes, so they resolve `persona` and `judge`.
- **Confirmations.** A pick shows «Сменить модель «Чат» на X? Вход $…,
  выход $… за 1M. Влияет на тон и цену.» The last sentence is «…на
  качество и цену.» for every role but the chat. The safety role adds
  «Проверки управляют welfare, памятью и разбором команд — плохая модель
  сломает их разом.» Picking the model a role already runs on answers
  «… уже на этой модели.» (a follower of safety may still pin it). The
  shadow's «⏹ Выключить» asks too.
- **`/state`** shows one line per role, «Модель «Чат»: …», marked
  «· изменена» when the effective model differs from env (so a
  `garden` following a switched safety model is marked too, and a reset
  clears the mark; the mark follows "differs from env", not the
  existence of a row). A caller that passes no models keeps the single
  «Модель:» line.
- **Debug view.** `debug.llm_model_override` shows `role, model,
  updated_at`: an OpenRouter catalog name is nothing the user or the model
  wrote. The prices are left out because debugging a bad switch does not
  need them. docs/claude-access.md has the query.
- **Not done**: a model's own `max_tokens` or temperature (the role
  decides those), a per-model price override typed by hand, a schedule
  (a model for the night's jobs), switching from the web chat, and a
  pick for the offline eval. Known and harmless: pressing «Да» on two
  separate cards for the same role and model writes a second audit row
  whose old and new value are equal; and the pick being confirmed is
  in memory only, as above.

## Planner flows: streams and what needs attention

The planner gained a read-only `get_flows` MCP tool: the user's tasks
gathered into streams (by tag here) with an attention score from 0 to 1
(deadline close, priority high, or both). Echo shows it on the Telegram
side behind `PLANNER_FLOWS`, off by default and only meaningful with
`PLANNER_ENABLED` (`app/planner/client.py`, `snapshot.py`, `app/tg/planner.py`,
`app/tg/menu.py`, `app/planner/parse.py`; tests/test_planner_flows.py and the
planner and menu test files).

- **Same shape as the health call.** `sync()` makes one extra
  `get_flows(date=today, group_by="tag", mine=True, limit=3)` strictly after
  the agenda (and health) call. Any exception is logged by type only and
  swallowed, and the agenda upsert still happens. The result is stored
  untouched under `payload["flows"]`; nothing on the chat path calls the
  planner. `get_flows` is on `ALLOWED_TOOLS`; the wrapper omits every option
  it was not given (the planner's defaults apply) and clamps `limit` to 1..10.
  `mine=True` because the now-block is the user's own, not the shared agenda's.
- **One line, after the cap.** `render_lines()` appends at most one
  «Требует внимания: …» line after the item cap and the health line: up to
  three tasks with a score of 0.5 or more, highest first, a task in two
  streams listed once, titles clipped to 40 characters and passed through the
  same injection check as every title (a failing one becomes «(без названия)»;
  whitespace is collapsed so a title cannot start a line of its own). Same
  staleness and calendar-date rules as the rest of the block, and the flows
  must carry today's date too. 0.5 is a constant (`ATTENTION_MIN_SCORE`), not
  a setting: the planner owns the scale.
- **The flag gates the read too.** `render_lines()` has a `flows` argument and
  its callers pass `settings.PLANNER_FLOWS`, so turning the flag off stops the
  titles reaching a prompt at once rather than after the next sync overwrites
  the row. (`PLANNER_HEALTH` has no such argument; left as it was.)
- **Privacy, stated plainly.** With the flag on, the titles of the user's own
  top attention tasks are cached in `planner_snapshot` and can go to
  OpenRouter in that line, as agenda task titles already do. Stream labels
  (tag names) are cached but never put in a prompt. `/export` dumps whole rows
  of `planner_snapshot`, so it includes the cached flows, and `/delete` purges
  the table; tests/test_planner_flows.py checks both.
- **`/flows`.** Reads only the snapshot, like `/plan`, in a pure renderer
  (`render_flows_text`) apart from the handler. One header line per stream
  (open, overdue, needs attention, nearest deadline), then up to three of its
  attention tasks with «просрочено / сегодня / завтра / через N дн. / ДД.ММ»
  (a week out at most as «через N дн.»). At most eight streams are shown.
  Separate messages for: planner off, flag off, not linked, revoked, paused,
  stale or missing data, no streams, nothing needing attention. Every field
  is read defensively; a malformed payload degrades to fewer lines, never an
  exception.
- **Menu.** «🌊 Потоки задач» beside «Отметить сделанной» in «Сегодня», gated on
  `PLANNER_ENABLED and PLANNER_FLOWS`. The menu tests' fully open deploy now
  includes the flag; the layout test that pins the pre-flows button rows runs
  with it off.
- **`#теги` in `/task`.** A `#` at the start of a word, followed by letters,
  digits, `_` or `-` with at least one letter, is a tag: stripped from the
  title, lowercased, deduplicated, at most 12 (the rest are still removed from
  the title), carried in the action payload, shown on the confirm card and sent
  as `tags` to `create_task` (key omitted when empty). `#1`, `C#` and a token
  longer than 40 characters are not tags and stay in the title, so nothing that
  parsed before changes. A text of only tags is the same «Не поняла название
  задачи.» as an empty title, raised before any model call, and the model
  fallback never sees the tags. Chat-proposed tasks (`PLANNER_INTENT`) carry no
  tags.
- **Not done**: grouping by anything but tag, `stream` and `attention`
  arguments from Telegram (the wrapper supports them), a live refresh from
  `/flows`, and the web sink's own panel.

## Stream notes: one note per planner stream, on the user's command

- **What.** `/flows notes` writes one note per tag stream of the cached
  planner flows into the vault; `/flows notes undo` takes the newest such
  write back. vaultd's side is a new route, `PUT /v1/echo/streams`
  (vaultd/vaultd/streams.py), beside the inbox writer and not a loosening of
  it: the inbox writer stays create-only.
- **Only on a command.** The first design refreshed the notes after each
  `PLANNER_SYNC`. That would have been the first write into the vault with no
  tap behind it, against the rule tests/test_echo_isolation.py and
  tests/test_idle_isolation.py pin, so it was dropped: the notes are as fresh
  as the last time the user asked. The writer lives in app/core/echo_write.py,
  which stays the only module that writes or undoes for Echo, and its two
  undo paths share one call.
- **`anchor: never`, not a new class.** A stream note is a digest of the task
  list; Echo must not learn it back from the vault. `never` is already the
  strictest class and already hidden on every read route, in the manifest and
  in the graph, so the note cannot reach memory, search, a prompt or a
  connector, and no ingest code changed. The price: Echo cannot read its own
  note, so it cannot show it or compare against it.
- **vaultd writes the frontmatter.** The bot sends a bare name, the stream's
  key and the body. The block is exactly `anchor`, `echo_stream`,
  `echo_body_sha256` and the `echo` stamp.
- **No new settings key.** The folder is `<echo_inbox>/Streams`: the inbox is
  already the one place Echo may create notes, so `Anchor/settings.md` and its
  fail-closed parser are untouched. No inbox, no stream notes. The knowledge
  tree therefore lists the folder (a constant) and nothing in it.
- **Replace only its own untouched note.** An existing file is replaced only
  when its keys are exactly those five, it is `never`, stamped `echo`, names
  the same stream, and its body still hashes to `echo_body_sha256`. The hash
  travels in the note, so the check needs no state and survives the undo
  store's 14-day expiry. A body the user edited, a note whose properties
  changed, another stream's note and the user's own file are all refused and
  left as they are; the command counts them as skipped. A user who wants the
  note maintained again deletes it.
- **An unchanged body writes nothing** and spends no changeset, so a rerun is
  harmless and needs no ledger. That is why there is no bot-side table: the
  text is the user's own task titles, not web text, and vaultd's index names
  the changeset to undo (`writer: echo`, `purpose: streams`).
- **Caps of its own.** One command is one changeset of at most 12 notes, at
  most 6 such changesets a day. They neither spend nor are spent by the inbox
  writer's 20 a day. The inbox route now refuses to replay a stream changeset:
  before, a retried inbox write that reused such an id would have been
  answered with a stream note's name.
- **The body.** Absolute dates only («завтра» would be wrong by morning), and
  every title and tag passes through `render.report_escape`, then the content
  screen (an instruction or a secret skips that note). Only tag streams get a
  note; the untagged bucket and other groupings are views.
- **Undo is one level.** `/flows notes undo` targets the newest stream write,
  undone or not, and stops if it is already undone. A retry after an undo
  whose answer was lost therefore cannot reach the write before it. The cost:
  only the last write can ever be taken back. Stream undos share Echo's four
  undos an hour with `/lens undo` and `/graph undo`.
- **The reply names the cause.** Refused by the vault, refused by the content
  screen, and left without a note (over twelve streams, or a tag no file name
  can be made from) are counted separately. When the vault refuses every note
  and accepts none, the reply says to check the inbox and the vault service
  instead of blaming twelve hand edits. A refusal's reason never leaves vaultd
  (the bare 403), so the bot cannot be more precise than that.
- **Not done.** No rename or delete: a tag that disappears leaves its last
  note behind. No button in `/menu`. Notes for saved streams or other
  groupings.


## Board sync: the task boards and the planner, both ways, in the background

- **What.** The user keeps tasks on two Kanban Starlane boards at the root of
  the vault (`Work tasks.md`, `General tasks.md`) and in the planner, and asked
  for the two to be kept in step both ways. A board is mapped to one planner
  tag (`BOARD_SYNC_TAGS`, default `Work tasks.md` → `work`, `General tasks.md`
  → `general`); a board vaultd reports with no mapping is left alone. vaultd's
  half is `GET`/`POST /v1/boards` (vaultd/vaultd/boards.py, already shipped);
  Echo's half is a pure merge (app/planner/board_sync.py), a job
  (app/planner/board_job.py), the writer (app/core/echo_write.py's
  `write_board`), two tables (`board_pair`, `board_sync_run`) and `/boards`
  (app/tg/boards.py). Behind `BOARD_SYNC_ENABLED`, off by default.
- **The exception to "Echo writes to the vault only on the user's tap".** Every
  earlier Echo write (the inbox, stream notes, link pruning) runs on a tap or a
  typed command, and the stream-notes record dropped a background refresh for
  that reason. Here the user chose a background sync, knowing it relaxes the
  rule: a board that only follows the planner when asked is not "in step". So
  the rule changes narrowly. The sync is its own job kind (`BOARD_SYNC`), never
  an idle job; tests/test_echo_isolation.py names app/planner/board_job.py as
  the one caller of `write_board` and app/worker.py as the one runner of a
  pass, and tests/test_idle_isolation.py forbids idle from importing either the
  writer or the job. Every other writer is now pinned to the one Telegram
  module whose tap runs it (garden for the inbox, lens for `/lens undo`,
  planner for stream notes), which is stricter than before: a second
  background writer fails the test.
- **When it runs.** Enqueued after a `PLANNER_SYNC` that refreshed the snapshot
  (`run_planner_sync` now returns whether it did), at most once per 15-minute
  bucket, only while the flag is on, the planner link is active and
  `VAULT_MODE` is not `off`. Never inside the planner sync: a board pass failing
  must not cost the agenda, and it never touches the agenda snapshot.
- **State.** One `board_pair` row per tracked pair: board, card block id,
  planner task id, and the last synced snapshot of `title`, `done`, `due`, plus
  `status` (`ok`, or `held` while a field cannot be carried). It holds card
  text, so it is user content: `/export` includes it, `/delete` truncates it,
  nothing logs it, and it has no debug view (neither does `board_sync_run`:
  a board's name is a file name the user chose, which vault_file's debug view
  leaves out for the same reason).
- **Three-way, field by field.** Each side is compared with the snapshot:
  changed on one side only, carried to the other; changed on both to the same
  value, only the snapshot moves; changed on both to different values, the
  planner wins and it counts as a conflict. The planner wins because it is the
  richer record (descriptions, subtasks, the partner's view) and the board is
  the quicker surface; a rule that never asks is better than a prompt every
  15 minutes. Titles are compared stripped and NFC-normalized, as vaultd
  normalizes a card it writes, so whitespace never ping-pongs.
- **New card, no row** (no block id, or one no row knows): a planner task with
  the board's tag (title = the card's text, due = its date, done = its box),
  a `tag` op giving the card a block id if it had none, and a row. The
  `clientRequestId` is built from the board's name and the block id, and the
  minted id is derived from the board, the card's text and its occurrence among
  untracked cards with that text, so a retried create returns the task it
  already made.
- **New task, no row** (the user's own, top-level, with the tag): an `add` card
  with a minted id (derived from the task's id) and a row. **Open tasks only**,
  a deviation from the brief, which said every new tagged task: the planner
  keeps every completed task, so a first pass would have filled the done lane
  with the tag's whole history, and past vaultd's 500 cards a board stops
  parsing as one (`not_board`) and the sync stops. A checked card with no row
  still becomes a done task, as asked.
- **Pairing, on every pass.** Before the "new" rules, an unrowed card and an
  unrowed task are paired when the card carries the id minted for that task,
  or their titles are equal stripped and case-insensitively (duplicates pair
  one to one, cards in board order, tasks by id); the planner's done and due
  win on a fresh pair, and that is not a conflict. The brief asked for title
  pairing on the first run only; it runs on every pass because a pass that
  died between the planner's create and the board write (or after the board
  write, before the rows' commit) leaves exactly such an unrowed couple, and
  pairing is what stops the next pass from duplicating it. With no rows it is
  the first-run rule as asked. The cost: a card and a task the user made
  separately with the same title become one pair, which is what they would
  want anyway.
- **Adopting untagged tasks** (added after the first preview: a first pass
  would have created a task for nearly every card, next to the untagged tasks
  the user already had for them). A card still free after pairing takes an
  open, top-level task of the user's own with **no tag at all** and the same
  title (same rule as above): the task is given the board's tag
  (`update_task` with its tags plus the board's) and the two are paired, with
  the planner winning the fresh pair as usual. It shows in `/boards preview`
  as a pair by title. A task with any tag is never adopted: its tags are the
  user's choice and a board must not claim it from another one. Boards are
  read in name order and a task one board adopts is not offered to the next,
  so a title on two boards goes to the first. One extra `list_tasks` (no tag
  filter, open tasks only) per pass. A lost tag call leaves no row; the next
  pass adopts again (still untagged) or pairs by title (already tagged).
- **Gone.** A card that left the board (deleted, archived) while its task still
  has the tag: the tag comes off the task (`update_task` with the other tags),
  never the task. A task that left the tagged list (untagged, deleted, no longer
  the user's own): the card is removed. Both gone: the row is dropped. Nothing
  without a row is touched except by the "new" rules. A board vaultd reports as
  `missing` or `not_board` is skipped whole, never read as "every card gone".
- **Dates.** A board whose own settings change the date syntax (`dates: false`)
  syncs no due date either way. A planner due date that is not `yyyy-MM-dd`,
  or a card date that is not a real day (`@{2026-02-30}`), holds that pair's
  date field and counts as skipped; nothing is overwritten.
- **Titles vaultd would refuse.** vaultd refuses a whole batch for one bad card
  text, so `card_text_ok` mirrors its check exactly (one line, at most 500
  characters, no control or separator characters, no `%%`, no `@{yyyy-MM-dd}`,
  no trailing ` ^id`). A title that fails is not added or retitled, the pass
  counts it as skipped, and the pair is `held` with its old snapshot so it is
  retried each pass; everything else goes on. A card text the planner cannot
  take as a title (empty, over 500 characters) is skipped the same way.
  Hashtags and `@@{time}` are part of the title and travel verbatim.
- **Caps, deterministic.** At most 100 operations per board per pass (vaultd's
  limit), `BOARD_SYNC_CREATES_PER_PASS` (20) planner creates, and never a board
  past 500 cards; what does not fit waits for the next pass. Each pair's work
  is one unit, deferred whole or not at all, taken in a fixed order (existing
  pairs by block id, new pairs, new cards, new tasks). The batch sends `tag`
  ops first, since only `tag` names a card by its index and the others can move
  cards. Run again on the state its own output produced, the merge yields no
  op, no call and no row change (tested, including after capped passes).
- **Order within a pass, so a crash can only cause a harmless repeat.** Read
  every mapped board and its tagged tasks, compute every plan; per board, the
  planner creates (idempotent by request id); `POST /v1/boards` with one fresh
  changeset per pass (`boards_…`, every board's write in it); then the rows
  that wait on nothing else; then the planner updates, each unit's row
  committed only after its calls succeeded. That last part goes a step past the
  brief ("on success commit the rows"): a row that recorded a value before the
  planner took it would make the next pass read the planner's old value as a
  planner-side change and carry it back over the user's card. A tag is taken
  off a task before its row goes, for the same reason. A 409 for a board
  changes nothing more for it this pass. A create retried by its request id
  that answers with a task this pass meant to add as a card drops that add.
- **Failures are quiet.** A planner or vault failure (or a vault refusal of the
  batch) aborts the pass, logged by event name only, recorded as an outcome
  in `board_sync_run`, never retried by the queue (the next pass is 15 minutes
  away). Boards done before it stay done.
- **The planner client.** `update_task` joins `ALLOWED_TOOLS`. It was left out
  because `update_event` can edit the partner's joint events and nothing needed
  an edit; the wrapper can send only a title, a due date and tags, and the job
  calls it only on tasks it listed with `mine: true` (the planner's RLS lets a
  member edit the partner's shared tasks, so `mine` is this side's line).
  `update_event` and every `delete_*` tool stay out.
- **Controls, Telegram only** (`boards` joins the web ingress's blocked
  commands, like `graph`). `/boards`: stored state only. `/boards preview`: a
  dry run that writes nothing anywhere (no board, no planner write, no pair, no
  run row) and works with the flag off, so the first pairing can be checked
  first. `/boards now`: one pass (flag on). Both are queued as jobs and answered
  by the worker, because the planner client lives on the job path, never the
  chat path. `/boards undo`: the newest `purpose: boards` changeset through the
  same one-level undo as `/flows notes undo` (the two share `_undo_newest` and
  so the one `_undo_ref` call). It says plainly that the planner is not
  undone, and it forgets the pairs of the boards it restored: otherwise the
  next pass would read the restored cards' missing ids as cards gone and take
  the tag off their tasks. The menu rows (status, preview, undo) sit under the
  link pruning in «Знания», drawn once the flag is on.
- **Digest.** The daily digest (app/tg/claude.py's `run_library_digest`) gains
  one line when the last day's passes met a conflict or a skipped title, and
  is queued while the board flag is on too. Conflicts are summed; skipped
  titles are the most any one pass skipped, since a held title is skipped
  again every pass.
- **Not done.** Subtasks (done since: next section), lanes beyond open/done
  (done since: "Board sync: lanes by role"), card continuation lines and task descriptions, the
  board's archive, planner deletes (a removed card untags, never deletes), done
  planner tasks with no row, and an undo of the planner side.
- **The mass-loss guard.** A pair whose card or task is gone becomes a removal
  on the other side, so one side reading as empty by mistake (a planner answer
  cut short, a tag renamed, a board caught half way through a reorganisation)
  would remove every card or untag every task. When one pass would drop more
  than three pairs and more than half of a board's pairs, it drops none: the
  pairs stay, everything else in the pass still happens, and the count is
  reported as held in `/boards`, the preview and the run row. `/boards now`
  runs without the guard, because a person asked for that board to be brought
  in step; the background pass and the preview always keep it.
- **Hands off a board while it is being edited.** The bot writes to the
  server's copy of the vault, which Obsidian Sync keeps in step with the
  user's devices. A write landing while the user is mid-edit (Kanban
  Starlane holding the board open, or an edit not yet synced) raced it:
  the reported symptom was a card moved between lanes snapping back.
  vaultd now reports each board's file time (`GET /v1/boards?modified=1`,
  an opt-in key so an older bot is unaffected), and a board changed less
  than `BOARD_SYNC_QUIET_S` (180 s) ago gets no write that pass: units
  that only update the planner (a card's own change going up) still run,
  every unit with a board op or a create waits, and the board's run is
  recorded as `busy` with those units counted as waiting. vaultd's
  `board_write` log line now carries the op kinds and counts (`ops`:
  `tag:1,text:2`), a fixed vocabulary, so a write can be explained from
  the logs without reading the board.
- **Manual pass from the planner.** The planner's MCP app has a "Sync with
  Obsidian" button (its app-only `sync_boards` tool), which calls
  `POST /planner/board-sync` (app/web/board_sync_trigger.py) and queues a pass
  with the trigger `planner`. There is no shared secret between the two apps:
  the planner forwards the signed-in user's own Supabase access token, and Echo
  asks Supabase whether it is valid (`GET ${PLANNER_SUPABASE_URL}/auth/v1/user`
  with the project's anon key, `PLANNER_SUPABASE_ANON_KEY`, which is public:
  it ships in the planner's browser bundle). Supabase checks the signature and
  the expiry; Echo then requires the user's `id` to be the account it is
  linked to, the `sub` of its own stored planner access token (decoded, not
  verified: it is Echo's own token; never refreshed for this), compared in
  constant time. Anything else is a 401 or 403, a closed gate (the flag, the
  planner link, `VAULT_MODE`, the anon key) is a plain 404, and the endpoint
  allows six calls a minute. It waits up to 20 seconds for the job and answers
  with the outcome and per-board counts, never a board's name, or `queued`
  if the pass is still running. Unlike `/boards now`, the pass keeps the
  mass-loss guard: a tap in another app is not the deliberate "remove them"
  that typing `/boards now` is. The worker still sends the result to Telegram
  ("Проход по кнопке в планере"), so every pass the button runs is on record.

## Board sync: subtasks and dependencies

- **What.** A card's nested checklist (subtasks, depth 1 to 3) is kept in step
  with its planner task's subtasks, and a card's `after:` line (links to the
  cards it waits for, on this board or another) with the task's `blockedBy`.
  vaultd's half (`GET /v1/boards?subs=1`, the `sub_*` and `after_set` ops,
  vaultd/vaultd/board_subs.py) shipped first; Echo's half is in
  app/planner/board_sync.py (`merge`'s subtask step, `merge_deps`), the job,
  one table (`board_sub_pair`), two columns (`board_pair.deps`,
  `board_pair.deps_card`) and seven counts on `board_sync_run` (`subs_paired`
  is shown in `/boards` as "связано" in the subtasks segment, apart from the
  cards' "пар по названию").
- **Reading.** Subtasks carry no tag in the planner, so a tag filter cannot
  find them: a pass now makes one `list_tasks` with no tag, subtasks and done
  tasks included, and takes each board's tagged top-level tasks and their
  descendants from it (it replaces the per-tag reads; the untagged tasks a card
  may adopt are cut from the same answer). Rows are read as strictly as before,
  plus `position` (a number) and `blockedBy` (a list of ids).
- **Subtasks: only for pairs that already had a row.** A card paired in this
  pass waits one pass for its subtasks. Then a subtask's create always has a
  known parent task id (from a stored row), and the order of a pass stays
  creates, board write, rows, calls, with no create waiting on another create.
  The same holds one level down: a subtask under a subtask that is not paired
  yet waits, and is counted as waiting. A three-level checklist takes at most
  three passes.
- **Same rules as cards.** One `board_sub_pair` row per tracked subtask pair
  (board, block id, the card, the parent subtask or none, the planner subtask,
  the snapshot, a status); fields merge three ways with the planner winning a
  conflict; titles are screened by the same `card_text_ok` and `task_title_ok`;
  dates only on boards with the default date syntax. Pairing what has no row:
  by the minted id, then by title among siblings under the same paired parent.
  A new subtask on the card becomes `create_task` with `parentId` (and a
  `sub_tag` op when it has no id; the request id comes from the board and the
  block id as for cards). A new planner subtask becomes a `sub_add` as the last
  child of its parent, done ones too: unlike the planner's whole done history,
  one task's subtasks are few, and a checklist shows its ticked items.
- **Gone from the planner: removed from the card.** One `sub_remove` for the
  top of what goes (vaultd removes a subtask with its block), and the rows
  under it dropped in the same unit, so no other op names a subtask that is
  already gone (vaultd would refuse the whole batch).
- **Gone from the card: detached, never deleted.** The planner client has no
  delete tool and must not get one (`ALLOWED_TOOLS`), and a card edit is a
  weaker signal than a planner delete: a subtask deleted on the board may be
  one the user only moved, or a line Sync mangled. So the pair is kept with
  status `detached`: it is never compared again and never added back (without
  it the next pass would see a planner subtask with no row and add it to the
  card again, forever), and it is dropped once the planner subtask is gone
  too. It counts as "отцепить" in the preview. A card that leaves the board
  takes its subtask rows with it and touches no planner subtask; the card's own
  rule (untag the task) is the whole of it. A detached subtask whose block id
  comes back on the same card (an undo, a paste), its planner subtask still
  under that card's task, is a pair again, compared against its old snapshot.
  One whose id turns up on another card gives the id up, so that card's
  subtask is paired or created like any free one (a row per block id), and
  the planner subtask stays detached under a minted id no card carries, so it
  is not added back to the card it left.
- **Not synced:** the order of subtasks inside a card (added ones go last), a
  subtask moved to another parent or another card (moved to another card reads
  as gone from this one: detached there), and planner subtasks deeper than the
  board allows (counted as skipped).
- **The guard covers subtasks, each kind on its own.** A lost card pair (card
  removed, task untagged) is one card loss, weighed against the card pairs
  exactly as before subtasks; the subtask rows that go with it are no loss of
  their own. Removed and detached subtask pairs are subtask losses, weighed
  against the subtask pairs, with the same thresholds. Either triggering holds
  its own kind (a held card keeps its subtask rows). Counted together, subtask
  rows would dilute the cards' threshold: four cards with a subtask each,
  read as an empty board, would have been four losses over eight pairs, not a
  mass. `/boards now` still gets past both.
- **Dependencies: cards only.** The `after:` line belongs to a card; a
  subtask has no line of its own, and writing one into a nested checklist would
  be structure the plugin does not know. So a subtask's own blockers stay
  planner-only. A card may still wait for a subtask (a link to a subtask's
  block id resolves through its row).
- **Both sides as task ids.** Every board's rows at the start of the pass make
  one map, (board, block id) ⇄ task id. The card side is the set of task ids
  its links resolve to; the planner side is `blockedBy` cut to tasks some board
  shows. A link nothing resolves is written back unchanged at the end of the
  line; a blocker no board shows is kept in the `blockedBy` that is sent. The
  snapshot (`board_pair.deps`, sorted ids) starts null: the first comparison
  writes the union to both sides, so nothing either side had is lost on the
  first pass. After that, a change on one side is carried to the other; both
  changed, the planner wins. Whole sets, not link by link, as the brief said.
  Only ids this pass can compare are replaced in the snapshot: a blocker
  whose board was not read this pass (or whose pair is not known) is carried
  over unchanged, so a board missing for one pass does not drop its blockers
  from the snapshot and a later removal by the user is not read as the other
  side's addition and reverted.
- **Writing.** `after_set` rewrites the whole line, each link labelled with the
  blocker's planner title (`[`, `]`, `|` stripped and the result screened like
  a card text), else that block's own text, else the card side is skipped and
  retried. vaultd does not report labels, so a label is only written when the
  set changes, and an existing label is replaced by the blocker's title then.
  A line with anything besides links on it (`after_raw_extra`) is not
  rewritten (the rewrite would drop that text): skipped, the planner side still
  follows.
- **Titles on the line.** Users do not know block ids, so a segment of the
  `after:` line may be a plain card title (`after: Wiz MCP integration,
  [[#^k3f9a2|Spec]]`). vaultd splits the line on the commas outside `[[...]]`
  and reports a segment with no `[`, `]` or `|` that passes the card-text
  check as a title (`after_titles`), only when asked (`?subs=1&titles=1`):
  the Echo before titles checks a card's keys exactly and would fail on a new
  key, and asked the old way vaultd counts a title as `after_raw_extra`, so
  that Echo also never rewrites the line without it. Echo resolves a title by
  `title_key` among the top-level cards with a row (and a writable id) on the
  boards read this pass, the card itself left out: the one match on its own
  board, else the one across all boards. All found: the found cards join the
  card side and `after_set` is sent even when the set is unchanged, so the
  line becomes links and the next pass is idle (the label is the blocker's
  title, as for any link). One not found or ambiguous: the line is unwritable,
  exactly like `after_raw_extra` (below), the found part still goes to the
  planner, and the card counts as skipped every pass until the user fixes the
  title or uses a link. A title with a comma needs a link.
- **A line that cannot be written has its own base.** With one snapshot, a
  card side that cannot be written never agrees with it: storing nothing
  re-sent the union every pass (so the user could never remove, in the
  planner, a blocker that came from such a card), and storing the planner's
  set would read every blocker the line never showed as removed on the card
  the day the line became writable. So `deps` still moves to what the planner
  took, and `deps_card` records what the line resolved to as read. While it is
  set, the line's changes are read against it and the planner's against
  `deps` (the planner wins when both moved); the first pass that writes the
  line clears it. The merge settles: an unwritable line is skipped each pass,
  like a held title, with no call and no row change.
- **Caps and refusals.** A set over the planner's 20 blockers
  (`update_task`'s `blockedBy` max) is not sent: neither side is written, the
  snapshot stays, skipped. `update_task(blockedBy=...)` sends the whole set;
  the planner refuses a cycle with a tool error (`isError`), which the client
  raises as `PlannerToolRefused` (a `PlannerToolError`, so every other caller
  is unchanged). By then the board write may already have put the loop's link
  on the card, so keeping the old snapshot would retry the same link (and
  leave the loop on the board) forever. Instead the job counts a conflict and
  a skip and stores the snapshot as planned: the next pass reads the planner
  as the side that moved and writes its set back to the card, which takes the
  link off. The planner wins, as in any conflict, and the rest of the pass
  goes on.
- **Priority.** Dependency units go into each board's batch last, in what room
  the 100 ops leave; the rest waits.
- **Deploy order.** vaultd first, then Echo. Echo asks `?subs=1`; an older
  vaultd ignores the query and answers the old shape, which the client accepts
  and marks (`subs_known` false): that board's subtasks and dependencies are
  left alone that pass, never read as "every subtask gone". An older Echo
  never asks, so a newer vaultd gives it the old shape. An older
  planner is the same: it would drop a create's `parentId` (making a
  top-level task of a card's subtask) and send no `blockedBy` (every blocker
  read as removed), so a pass whose `list_tasks` rows do not all carry
  `position`, the new contract's field, leaves subtasks and dependencies alone
  on every board (`knows_subtasks`). Cards sync as before either way.

## Board sync: lanes by role

- **What.** A card's lane is read as its planner task's state, by the lane's
  role rather than its name: a complete lane (one with the `**Complete**`
  marker; a board may have several, a "Cancelled" beside "Done") is `done`,
  the first lane that is not complete `planned`, any other lane `wip`.
  Planned and wip are only ever lanes that are not complete: vaultd's `move`
  ticks a card it puts in a complete lane, and the next pass would read that
  as the task done. A checked card is `done` wherever it sits; on a board with no
  done lane, `done` is the box, as before, and the lanes give planned or wip.
  The planner's `list_tasks` rows carry `state` (`planned`, `wip`, `done`) and
  `update_task` takes it. For a top-level pair this three-valued state takes
  the place of the done field in the three-way merge, against a new snapshot
  (`board_pair.state`); done is kept in step with it (state done ⇔ done).
  Subtasks keep done and open.
- **Writing it.** On the board: done is a `check` (vaultd moves the card into
  the done lane, as before), planned and wip a new vaultd op, `move {id,
  lane}`, to the first lane or to the first lane that is neither the first nor
  the done one. A card already in a lane of the right role (a second
  in-progress lane such as "Review") stays where it is: lanes of one role are
  the user's own detail. On a board with a done lane `move` makes the box
  follow the lane (checked in the done lane, unchecked elsewhere), mirroring
  `check`; on one without, it leaves the box, and the bot unchecks first. In
  the planner: `complete_task` for done and undone, unchanged, and
  `update_task(state=...)` for wip, from done too: one call, since the
  planner's state move clears the completion itself and puts the task in its
  collection's first in-progress column. A new card in an in-progress lane
  makes its task, and its unit then carries a `state` call on the created
  task, made with the unit's other calls after the board write (so a unit the
  job drops, a create retried onto a task already paired, makes none); a new
  wip task is
  added (to the first lane, as `add` always does) and moved in the same batch,
  `move` going last in the batch so it can name the card just added.
- **Reading the planner.** The planner's `state` is its column's role and
  `done` its completion; they agree except for a task moved by hand into or
  out of the done column, so a task is read as done when either says so (a
  completed task's card belongs in the done lane, as before states). The same
  test (`is_done`) decides everywhere a done task is told apart: a new done
  task gets no card, and is never adopted by title.
- **The mass-change guard.** The first pass after states came (rows with no
  state snapshot, read as planned) or a column reordered in the planner could
  move many cards or tasks at once. As with removals: a pass that would carry
  the state of more than three existing pairs and more than half of the
  board's pairs carries none of them, each pair's other fields still travel,
  the snapshots stay, and the count shows as held (`states_held`, part of
  `held`; `/boards` and the preview: «придержано переносов между колонками
  N»). `/boards now` runs past it.
- **Refused states.** `update_task(state=...)` is refused for a task in no
  collection or one whose collection has no column of that role. That is not
  a planner failure: like a refused blocker set it counts a conflict and a
  skip, the rest of the pass goes on, and the snapshot is stored as planned, so
  the next pass reads the planner as the side that moved and puts the card back
  in a lane of the planner's state rather than retrying the call every pass.
- **A board with no middle lane** cannot show wip. There a planner wip is
  compared as planned: the card is not moved, the snapshot keeps `wip`, and the
  pair counts one skip on the pass that first finds it so (not every pass: the
  board is as the user built it, nothing to fix). The card's own ticks still
  travel, and the merge settles: run again on its own output it does nothing.
- **The first pass.** A pair from before states has no `state` snapshot. Its
  base is read from `done`: done, else planned, which is what an open task was
  then. Not "unknown, the planner wins" (as a new pair is): the planner's first
  states are defaults, and the board's in-progress lanes were the only record
  of wip, so a card the user keeps in "Doing" makes its task wip instead of
  being moved back to the first lane.
- **The done lane by name.** vaultd's read gave `done_lane` as a flag only,
  and cards name their lane by title, so the bot could not tell which lane is
  done. Asked with `?lanes=1`, each board also carries `done_lane_title` (the
  first complete lane, or null) and `lane_complete` (one flag per lane, in the
  order of `lanes`); the client takes both or neither, and checks the title is
  the first flagged lane and `done_lane` is true exactly when one is. Without `lanes=1` the answer is the old shape, so an
  older bot, which checks a board's keys exactly, is unaffected.
- **When it is off.** A pass whose planner rows do not all carry `state` (an
  older planner, `knows_states`), and a board whose answer has no
  `done_lane_title` (an older vaultd, which also has no `move` and would refuse
  the whole batch), sync done and open only, as before. So does a board whose
  lane titles are not unique (a card names its lane by title) or that has no
  lane but the done one. Deploy order: vaultd, then Echo; the planner either
  side.
- **Counts.** `states_changed` (`board_sync_run`, `/boards`: «колонки:
  перенесено N») counts the pairs whose state a pass carried, either way, plus
  new tasks made wip and new cards added in progress; a refused state takes
  its change back. Each unit carries its own counts, so a busy board's run
  row records what its planner-only units did, plus the rest as waiting.

## Board sync: collection per board and columns by name

- **Why.** Found in production, counts only: every planner task the board
  sync created had no collection (no column, no completion). The planner
  refuses `update_task(state)` for such a task (counted as a conflict and a
  skip every pass), and its completion is set only when a task enters a done
  column, so `complete_task` recorded nothing (the planner's trigger now
  wipes `completed_at` on a task in no column, and the tool says so). Lanes
  and done never reached the planner. Decided with the user: **one planner
  collection per Obsidian board**, named after it, with columns like the
  board's lanes, and lanes and columns synced **by name**, the role staying
  the fallback.
- **Which collection.** `BOARD_SYNC_COLLECTIONS` (JSON, board file name →
  collection name; default `Work tasks.md` → «Work tasks», `General tasks.md`
  → «General tasks»; validated like `BOARD_SYNC_TAGS`, names unique
  case-insensitively). Each pass reads the collections once (`get_workspace`,
  now with `columns: [{id, name, done, position}]`) and finds the board's by
  name, as the planner matches names (trimmed, case-insensitive). Missing: it
  is made (`create_collection {name, columns}`, idempotent by name, newly
  allowlisted for this alone) before the merge, from the board's lanes: the
  lanes that are not complete, in board order, then the board's first complete
  lane as the one done column. Its other complete lanes are not made: their
  cards read as done and map to the done column. A board with no complete lane
  gets a done column «Done». Nothing is cached across passes (one cheap read).
  A preview makes nothing: it plans against the columns it would make and
  says «коллекция: создать 1».
- **When it is off.** A board with no entry, a planner whose collections carry
  no `columns` (an older one), or one that answers `create_collection` with
  "Tool create_collection not found" (`PlannerToolUnknown`, a refusal told
  apart by the MCP SDK's exact text, which is never logged or kept) syncs as
  before, with no collection, for that pass. So does a board whose lanes cannot
  be read by role or whose lane titles are the same but for case (nothing to
  make columns from, and names would be ambiguous). A collection refused for
  another reason leaves that board as before for the pass.
- **Into the collection.** New cards' tasks are made in it (`create_task`
  `collectionId`). A paired task in no collection (`list_tasks` rows carry
  `collectionId` and `column` when they have them; both read strictly) gets
  one `update_task(collectionId)`, first among its unit's calls, so a column
  or completion call after it finds the task there (the planner lands it in
  the first open column, or the done column when done). Counted as
  `tasks_moved` («задач перенесено в коллекцию N»); no guard holds it (it
  loses nothing and moves no card). A task in *another* collection is left
  there: the user may have put it there on purpose; its state keeps the role
  rules, which work in any collection.
- **Columns by name.** For a top-level pair whose task is in the board's
  collection (or moving into it), the compared value is the task's (state,
  column name). The snapshot is `board_pair.lane`: the name of the planner
  column the task sat in when the two sides last agreed (the board's lane of
  that name, when it has one), beside `state`. Each side is read against it on
  its own: the planner moved when its state or column is not the snapshot's;
  the card when it left the lane of the snapshot column's name (or, with no
  such lane, its role). Writes: a card's lane L goes to the open column named
  L (case-insensitive; `update_task(state=<that column's role>, column=<the
  planner's spelling>)`), else by role as before; into a complete lane it is
  `complete_task`, out of done into the first open column `complete_task(done
  false)`. A planner column C goes to the board lane named C (`move`), else by
  role as before (a card already in a lane of that role stays). Both moved:
  the planner wins, a conflict only when the card is not already where the
  planner's column puts it. A move between two lanes of one role (Doing →
  Waiting) is now a change, both ways. One snapshot is enough because the
  card side is read through the column's namesake: a card in a lane the
  planner has no column for, its task in a column the board has a lane for,
  is read as moved every pass but carries nothing (by role it already
  agrees), so nothing ping-pongs.
- **The first pass.** `lane` null (a row from before): states compare by role
  only, as before. It is filled with the task's column when the card already
  shows it (no move either way), else on the first carry; a pair that agrees by
  role but not by name (card in Waiting, task in Doing) keeps null, so no pass
  moves either side to the other's namesake on its own. A task in no collection
  whose snapshot says wip or done is read from planned: that was a state the
  planner refused (no column, no recordable completion), not one it chose, so
  the card's lane is carried once the task is in the collection, instead of the
  card going back to the first lane.
- **New things.** A new card's task is made in the collection, then (a call
  of its unit, after the board write, as before) put in the column of its
  lane's name when that is not where the create lands (`state=wip,
  column=<lane>` for a middle lane); a done card's task is completed as before.
  A new open task is added and moved to the lane of its column's name, else by
  role.
- **Refusals never abort.** The planner refuses `complete_task` and
  `update_task(state=done|planned)` for a task in no collection, and for one
  in a collection with no done (or, reopening, no open) column. A refused
  state, column or completion, on a pair or right after a create, is a
  conflict and a skip, its row stored as planned (the planner wins next
  pass), never an abort; a refused move into the collection is a skip, not
  counted as moved, retried next pass.
- **Kept.** Idempotence (`apply_state` models the columns: a state move lands
  in the first column of its role, a column call in that column, a completion
  in the done column, a reopening or a move into the collection in the first
  open column), the mass-change guard (a change of column by name counts as a
  state change), the busy guard, the refused-call handling. Counts:
  `board_sync_run.tasks_moved` and `collections_created` (migration
  `d8a4c6e2f175`, which also adds `board_pair.lane`, user content like `title`:
  `/export` and `/delete` cover the table already). A board changed under the
  pass still records the collection it made.

## CW1 — the code window

`anchor-code-window-plan.md` rev. 2, milestone CW1: a debug mode you
open from Telegram, for 1, 6 or 24 hours and optionally for named
folders, during which Claude Code may list and read vault notes. Your
decisions (§0): a window may open any note except `never` and
`Anchor/`; the transport is an HTTPS route on the bot. It would be wrong
if a Claude Code cloud session could open raw TCP (then the lens role's
door would do), or if a window were opened by anything but you.

- **HTTPS on the bot, not a Postgres role.** The lens door (L1) is a
  Postgres login, and a Claude Code cloud session cannot open raw TCP:
  the door never worked there. It also covers lens notes only. An HTTPS
  route works from a cloud session with `curl`, and in that environment
  the token is a network secret the proxy injects, so the session never
  holds it. vaultd keeps no public domain and Claude Code never talks to
  it: the bot relays an answer and forgets it.
- **A standing token plus a window.** The token is generated by you and
  only its sha256 is in the bot's environment
  (`CODE_ACCESS_TOKEN_SHA256`), compared with `hmac.compare_digest`: a
  leaked variable is not a working token. The token opens nothing by
  itself, like the lens role's password with `NOLOGIN`. What opens
  reading is a window, which only you can open, from Telegram, on a
  confirm card; the card's row is `pending` until «Открыть», and its
  button carries only the row's id and issue time. A window closes
  itself, at most one is open, and turning the flag off closes it at
  startup. No per-window token, because a token in a URL or query would
  land in the edge's log.
- **The class boundary is enforced in vaultd, with its own switch.**
  `VAULT_CODE_ACCESS` is off unless set. `never` (property or folder
  rule, stricter wins), `Anchor/` in any case, dot folders, symlinks,
  non-`.md`, non-UTF-8 and notes over 2 MiB are refused by one function
  both routes use, so a file the tree lists is a file the file route
  serves. A bug on the bot, or a stolen token inside an open window,
  still cannot reach `never` or `Anchor/`. The bot confines to the
  window's folders too, by whole segments, and vaultd checks again.
  Two switches (the bot's and the vault service's) and a window.
- **POST bodies, so no note path lands in a log.** Railway's `http`
  stream records each request's path, and a note's name is content. The
  routes take JSON bodies, never a path or query, and the edge sees only
  `/code/v1/file`. Our own logs carry the route, status, window id and
  counts.
- **Counts only in the tables.** `code_window` and `code_read` hold ids,
  times, the route, a count and the bytes answered; `roots` is what you
  typed into Telegram, which is already in `message`, and the debug view
  shows `n_roots` instead. Only `app/vault/code_access.py` names the two
  tables. The bot never stores a path, title or text, so nothing a
  window serves can reach a prompt, a model call or `/export`.
  Every read is still seen: a Telegram notice on a window's first read,
  the count in `/vault code`, a line in the daily digest. «N файлов»
  counts reads through the file route; «M запросов» counts tree and file
  calls.
- **Fail closed (409) when `Anchor/settings.md` is unusable.** When it is
  invalid, or only a wrong-case name of it exists, a `never_folders`
  rule you wrote is not being applied, so a note you closed might be
  served. Both routes then answer 409 `settings_unusable`, and
  `/vault code on` sends no card. A missing file is fine: there are no
  folder rules, and a note's own `anchor: never` still closes it.
- **A missing `Authorization` header does not count toward the
  lockout.** Ten wrong tokens in an hour lock all three routes for an
  hour (bare 404, in memory, on the injected `Clock`). Counting a request
  with no header would let any scanner that finds the host lock you out
  of your own door. A request with a wrong token is a guess, and counts.
  Everything that is not a good token is the same bare 404, so nothing
  says the routes exist.
- **`/vault code` is blocked from the web chat as a subcommand.**
  Opening a window is an access decision a web session must not make,
  as `/lens code` and `/claude` already are. The web guard matches the
  pair (`vault`, `code`) and the `vc:` buttons, so plain `/vault`, which
  is harmless there, stays usable.
- **Known limits, accepted.** A folder name stored on disk in NFD may
  not match one typed in NFC (both sides compare after NFC, and the card
  names a root that matched no note); a very large tree on a slow vault
  can time out and answer 502; the lockout and the rate limit reset on a
  redeploy; what Claude Code has read cannot be taken back by closing
  the window, which the card says.
- **Note text stays in the session.** CLAUDE.md applies the lens rule to
  window text word for word: not in commits, PR text, code comments,
  test fixtures, eval cases, logs or artifacts.

---

## R0 — Hermes Agent's rules, not its code

`anchor-recall-skills-plan.md` takes ideas from Hermes Agent (Nous
Research, MIT): its rules for what an agent may remember, skills it
drafts itself, and search over past sessions. R0 is the first of those,
and the only one that changes existing behaviour.

**Taken: the text of the rules.** Hermes's memory review prompt
(`agent/background_review.py`, commit `dc786c5`) carries grounding rules
that its comments tie to real failures: a reviewer that saved trait
guesses and one-off requests as standing facts. Echo's extractor had
the same opening («Не выдумывай и не додумывай») and none of the
specifics. R0 adds them, in Russian, as one block inside
`EXTRACT_PROMPT`: Echo's replies are not a source of facts about the
user; nothing is read from tone, topic or a joke; a one-off request or
a day's mood is not a preference; a preference or rule needs the user's
own generalising word or a standing like or dislike said outright;
`confidence` reflects how directly it was said; when in doubt, nothing.

One rule was adapted rather than translated. Hermes grounds a fact in
"a user message or tool result you can point to". Echo has no tools,
but it has its own replies in the extractor's input, and a guess the
persona made («похоже, ты не любишь звонить») that the user did not
argue with is the closest thing Echo has to Hermes's failure. So the
rule says Echo's replies are never a source.

**Not taken: the code.** Hermes's skill and memory tools are tools for
an agent that calls tools, over files on disk, wired into its own
config and registry; its session search is SQLite FTS5 over its own
persistence layer. Echo's chat model calls no tools and its memory is
in Postgres. Vendoring them would mean testing the glue, not the logic.
Confidence comes instead from turning Hermes's documented failures into
Echo's own eval cases.

**Checked by an offline eval, not by CI.** `python -m eval.extract`
runs `eval/extract_cases.toml` through the production call and stops
before `_apply`. It counts false saves and misses. A miss counts as
much as a false save, because rules that make the extractor mute would
pass every test that only looks for false saves. The prompt before R0
is kept as `EXTRACT_PROMPT_V1` in the eval module, not in `app/`, so
production has exactly one prompt and the baseline cannot be wired in
by accident. A unit test checks that R0 only *added* lines to it.

**Acceptance** is fewer false saves than v1 across three runs, with at
most one more miss. The first measured numbers for both prompts go
here once the eval has been run against the real API (it needs
`OPENROUTER_API_KEY`, which the development session does not have).

**Wrong if:** the eval shows the new prompt missing facts said
outright (the extractor going quiet), or false saves not dropping. In
the second case the rules are not the lever, and the next one is
`MEMORY_AUTOWRITE_MIN_CONF` or R2's confirmation card.

---

## search_library: Claude is told when to search, and how

The user asked for Claude chat to use their knowledge library whenever
a question touches something it may cover. Nothing on the server can
make claude.ai call a tool: Claude decides from the tool's description,
the server's instructions and the user's own preferences. So the change
is in the first two, and the third is the user's (their claude.ai
profile or a Project's instructions).

- **`search_library`'s description says when:** before answering any
  question that touches a concept, person, book, theory or topic the
  library may cover. It also says **how**, because the search matches
  words, not meaning: a Russian full-text OR over the query's lexemes,
  with at least `LIBRARY_MIN_MATCHED` (2) of them in a chunk. A full
  sentence, an English query or a single word finds little, so the
  description asks for 2-5 Russian keywords and one or two retries with
  synonyms. Claude's own rephrasing is what stands in for semantic
  search, which stays out until a local embedding model has its own
  plan.
- **The Claude connector's instructions say it again**, and that a
  closed library is not worth retrying. The shared opening that Grok's
  connector also serves is unchanged and names no tool Grok cannot call.
- **Consent is unchanged.** The tool still answers only while
  `/claude library on` and `/vault notes on` are both set, every search
  is counted, and only knowledge notes are searched.

**Wrong if:** searches become so frequent that the counts in the
digest stop meaning anything, or the retries make answers slow. Then
the "when" sentence narrows (to questions the user marks, say), and the
user's own instruction is the place to widen it again.

---

## Access windows for notes and the library

`/vault notes on` and `/claude library on` were standing switches: once
on, they stayed on until the user turned them off. The user asked for
both to become two-week windows, and chose, knowing the cost, that the
notes window lapses exactly as `/vault notes off` does.

- **Fourteen days, from `on`.** `NOTES_WINDOW_DAYS` and
  `CLAUDE_LIBRARY_WINDOW_DAYS`, 14 each, 1 to 90. `on` while on extends
  the window from now, so the command and the button do the same thing.
  The migration gave every switch that was on a window from the deploy:
  nothing closes on deploy, and nothing stays open for good.
- **One reminder, the day before.** `ACCESS_WINDOW_REMIND_H` (24) hours
  before the end, one message says what will happen, with «Продлить на
  14 дн.» (`aw:e:n`, `aw:e:l`). `*_warned_until` records the `until` it
  was sent for, so an extended window gets a reminder of its own. The
  reminder waits for `may_report_now` (pause, `/quiet`, quiet hours) and
  is dropped only once the window has lapsed. The button is an access
  decision, so the web chat refuses it, like `/claude` and `/vault code`.
- **The lapse does not wait.** At the end the switch is turned off
  whatever the hour, and only the notice saying so waits for an allowed
  moment. It is skipped if the user turned the switch on again in the
  meantime.
- **Notes lapse as `off`.** That is app/vault/consent.py's
  `set_notes_consent(False)`: every note file row, both chunk tables,
  the lens notes and links, and the garden's runs and gaps are deleted in
  one transaction. The lens, the weekly review's lens round, lens
  reflection, interest suggestions from the lens and the library all stop
  until the next `on`, which rebuilds the index from the vault. Keeping
  the index while refusing reads was rejected: 8e's invariant is that
  there is never a moment with consent off and anything derived from
  notes still stored.
- **The library is also checked at read time.** `access_windows.
  library_open` is the Claude connector's gate, so the library closes
  on the minute whatever the job queue is doing. Notes are closed by the
  job, at most a minute or two late: the notes gate is a SQL join on
  `user_state.notes_consent` in many queries, and that flag stays the
  one switch they read.
- **Jobs name the window they were queued for.** Every `access_window`
  job carries its `until` (and the connection's id). A job for a window
  that was since extended, turned off or replaced does nothing, so a
  lapse can never close the window that replaced it.
- **Writers stay where they were.** app/vault/consent.py remains the
  vault package's only user_state writer, now of the consent and its two
  timestamps (tests/test_vault_isolation.py), and app/web/oauth_store.py
  remains the only writer of `oauth_connection`.
  app/core/access_windows.py decides; app/tg/access_windows.py sends.

**Wrong if:** rebuilding the index every two weeks costs more than it
protects, for example when a large vault takes long to reindex, or the
lens garden loses state the user wanted. Then the notes window could
lapse into a "paused" state instead, but only with a new invariant that
says what may be kept while paused, and why that is not consent.

## Recall: /find stays out of the prompt

R1 of anchor-recall-skills-plan.md, after Hermes Agent's session search
(see "R0 — Hermes Agent's rules, not its code"). `/find <запрос>` and
«✏️ Найти в прошлом» search the user's own past conversations.

- **The user searches; Echo does not.** The results go to the user and
  nowhere else: no prompt, no tool, no connector. "8d — full-text rank
  does not separate notes from noise" already found that `ts_rank_cd`
  cannot tell what belongs in a prompt from what merely shares words,
  and a person reading a list can; that is the line. Echo's own context
  keeps coming from memory, summaries and the recent dialog, as before.
- **Nothing about a search is kept.** Sent directly, recorded as
  `[/find]`: a canned reply would store the quotes as a new message row,
  which the next search would find and the dialog history would read
  back to the model. Logged with a count and a duration only.
- **Telegram only.** The reply quotes the history, and a stolen web
  session must not be a search box over it (ingress `BLOCKED_COMMANDS`,
  menu `TELEGRAM_ONLY`, and the handler's own guard).
- **Every word required** (`websearch_to_tsquery`), unlike the library's
  OR of lexemes: here a person types two or three words they remember
  and wants the conversation, not everything that shares one of them.
- **Expression indexes, not a stored `tsv` column.** The plan named the
  `_NoteChunk.tsv` pattern. A stored generated column would rewrite
  `message` under an ACCESS EXCLUSIVE lock and keep a second copy of
  every message's words; a GIN index on `to_tsvector('russian',
  content)` needs a SHARE lock for its build and nothing else, and its
  entries go with their rows on `/delete` and retention. The queries
  repeat the index expressions exactly, and a test checks the planner
  uses them.
- **Off by default** (`RECALL_ENABLED`), like every new surface.

**Wrong if:** the user keeps searching for things phrased differently
from how they said them (meaning, not words). Then the answer is a
local embedding model, per the library's rule, not a hosted one, and
still not the prompt.

## Memory confirmation is one card a day

R2 of anchor-recall-skills-plan.md, after Hermes Agent's approval gate
on memory writes. With «Спрашивать перед записью» on, the extractor's
facts wait for the user instead of being written
(app/core/memory_confirm.py).

- **A batched card, not a card per fact.** The extractor runs after
  every exchange; a card each time would turn a conversation into a
  stream of permission requests, and the user would learn to tap ✓
  without reading, which is the opposite of the point. One list a day
  is read.
- **After the conversation, not during.** The card is due once the
  dialog has been quiet for SCENE_IDLE_HOURS, the rule that closes a
  scene. Scenes close lazily, when the next message arrives, so waiting
  for the close itself would put the card in front of the user's next
  message; the heartbeat reads the same silence directly instead.
- **Held by `may_report_now`, not the outbound gate.** The card is the
  bot asking permission, not Echo reaching out: it must respect pause,
  /quiet and quiet hours, but it must not spend the outbound budget or
  be refused by OUTBOUND_ENABLED, or the facts would expire unasked.
- **✓ goes through `write_memory`.** Dedupe and supersede are the
  extractor's own path, so a confirmed fact lands exactly where an
  unconfirmed one would have.
- **What stays as it was.** Rules were never auto-written and remain
  proposals. `/remember` is the user's own write. With the switch off,
  nothing changes, and turning it off holds nothing new while the facts
  already waiting stay on their card.
- **Short memory for the waiting room.** Pending facts expire after
  three days, at most ten wait, and a decided row is deleted 30 days
  after its decision: the decision lives on in `memory` (or nowhere,
  for ✖), not in a second log of it.

**Wrong if:** the card goes unanswered day after day and facts expire
that the user would have kept. Then the default should be the other
way round (written, with a daily «Я запомнил:» card to undo), which
keeps the memory and still shows the user what went in.

## Skills are technique rows

R3 of anchor-recall-skills-plan.md, after Hermes Agent's self-written
skills. The weekly `skill_draft` idle kind drafts methods that seemed to
help; the user adopts them (app/core/skills.py,
app/core/idle/skill_draft.py).

- **A skill is `Memory(kind='technique', source='skill')`, not a new
  kind.** An adopted research card and an adopted skill are the same
  thing to the reply: a method the user chose. Reusing the row reuses
  `retrieve_techniques`, its prompt block and cap, dedupe, supersede,
  pinning, /forget and the vault, all already tested. A new kind would
  have needed a second retrieval path competing for the same prompt
  space.
- **Drafts are proposals, never memory.** Hermes's agent writes its own
  skills; here every draft is a card. So the drafter's default is
  inverted: «nothing to propose» is the expected week, a new skill needs
  two conversations behind it, and a declined line is never drafted
  again (90 days).
- **No raw messages in.** The drafter reads closed scenes' summaries
  (welfare scenes excluded, as reflect does), the notebook's
  observations and the adopted techniques. A method is a pattern across
  conversations, which the summaries already are.
- **Refine in place, reversibly.** The same lesson twice is one rule:
  a draft may name the skill it refines, and adopting it supersedes
  that row, so history stays readable and /forget still takes the
  lineage. The cap retires the least recently used unpinned skill into
  a `retired` draft that /skills can bring back: nothing is lost by
  curation, and pinned skills are never touched.
- **SKILL.md is an export, not a source.** Skills live in Postgres; the
  Agent Skills rendering in /export is one-way. Writing them into the
  vault (`Anchor/Skills/<name>/SKILL.md`) needs vaultd to allow a
  subfolder under `Anchor/`, which it refuses on purpose today, so that
  part waits for its own change.

**Wrong if:** the cards are mostly declined, or adopted skills never
match a turn (their `use_count` stays at the fallback's rotation). Then
the drafter is reading too little or proposing too much, and the eval
(`python -m eval.skills`) should get the failing weeks as cases first.

## The Mini App signs in with initData and uses a bearer token

The Telegram Mini App (docs/miniapp/README.md) is the web UI's server and
API with a second way in, not a second app.

- **initData, not the passphrase.** Telegram signs it with the bot
  token, so it proves the page was opened by the user's own Telegram.
  On top of the signature: fresh (`MINIAPP_AUTH_MAX_AGE_S`) and
  `user.id == ALLOWED_CHAT_ID`. The session it buys is short (12 hours)
  and marked `via = 'miniapp'`; the page signs in afresh each time it
  opens.
- **Bearer, not a cookie.** Telegram Web runs the page in a third-party
  iframe, where cookies are unreliable, and a bearer header is never
  attached by the browser on its own, so such a request needs no CSRF
  check. A request with an Authorization header is judged by it alone,
  so the exemption can never cover a cookie.
- **Telegram-only, but not browser-only.** The things the browser is
  refused because a stolen cookie must not reach them (`/find`, the
  memory card, `/skills`, «Продлить», starting a check-in) are open to a
  `miniapp` session: whoever holds one is inside the user's Telegram
  already. What stays chat-only is what the chat alone should do: export,
  delete, `/weblogout`, linking accounts, opening a closed access window.
- **Check-in starts in the chat.** A web check-in's replies go to the web
  sink, so «Начать» sends the first question to Telegram and closes the
  app rather than running the form inside it.

**Wrong if:** Telegram's clients cannot reach `/app` (a frame or CSP
refusal on Desktop or Web), or initData from a real client fails the
signature check. Both show as `miniapp_login_fail` reasons or a blank
page; then the bridge or `frame-ancestors` is what to fix, not the rule
that the browser stays out.

## Claude models go straight to Anthropic's API, by model id

"Allow passing to the Anthropic API": a role may run on Claude without
OpenRouter in between.

- **By id, not by a switch.** `anthropic-api/claude-...` names the route.
  `OpenRouterProvider.complete` hands such a call to the `AnthropicBackend`
  app/main.py installed (app/llm/anthropic_api.py); everything above the
  seam -- the resolver, the menu, the ledger, the audit -- treats it as one
  more model id. The backend is a registry like the resolver, so the six
  places that build providers needed no change.
- **Only three models.** Opus 5.5, Sonnet 5.5 and Haiku 5.5 each need
  their own request shape (no temperature; Opus cannot stop thinking, so
  low effort plus headroom on `max_tokens`; Sonnet turns thinking off with
  `between_tools`, Haiku with `disabled`), so a custom `anthropic-api/` id
  is refused rather than guessed at.
- **The conversation keeps its order where the API allows it.** Leading
  system messages are the top-level `system` (cached); the "## Сейчас"
  block, which stood before the user's text, goes right after it, the
  only place a mid-conversation system message may stand. A searched call
  (research) still needs OpenRouter's web plugin, so it runs on the role's
  env model.
- **Refusals fall back server-side** (`fallbacks: "default"`) on Opus and
  Sonnet; a refusal that survives is an `LLMError`, like any failed call.
- **Privacy is the user's call.** OpenRouter's `data_collection=deny` does
  not reach Anthropic; their API keeps data under the key's account
  retention. The route exists only with `ANTHROPIC_API_KEY`, and only for
  the roles the user points at it (docs/privacy.md).
- **Prices** come from the table (Anthropic's list prices), stored with
  the override like OpenRouter's; cache writes are billed at the input
  price, a slight undercount.

The Mini App's Настройки › Модели offers the same picks as the chat menu
(no custom id) through the same `validate_choice` and resolver.

**Wrong if:** Claude roles fail more often than OpenRouter ones (watch
`llm_error` codes: `refusal`, `anthropic_not_configured`), or the cost a
Claude role logs is far from Anthropic's console. Then the request shape
or the price table is what to fix.

## The Mini App may close an access window, never open one

Настройки lets a Mini App session close an open window early (`POST
/api/miniapp/access/{notes|library}/close`): `/vault notes off` (which also
drops what was read from notes) and `/claude library off` (which also turns
writing off). Closing only takes access away, so it needs no more trust
than «Продлить», and it is the one thing you want to do quickly from a
phone. Opening a closed window stays a chat command, as before; a browser
session still gets 403 `miniapp_only`.

The fourth tab, Лимиты, shows balances and caps from the existing
`/api/usage` and `/api/usage/openrouter`. Anthropic's route shows only its
ledger spend: an ordinary API key cannot read the account balance, and an
admin key is not worth holding for a number.

**Wrong if:** a window gets closed by accident (the inline «Закрыть?»
confirmation is not enough), or the Лимиты balance disagrees with
OpenRouter's own page by more than the five-minute cache explains.

## The Mini App may decide the garden and run research

The fifth tab, Знания, gives a Mini App session the lens garden's taps
(«сделал», «не нужно», «исследовать», and «в Inbox» / «не нужно» on a
research result) and research (topics, /study, /read, deciding cards).
The reason is the same as for /skills and «Продлить»: Telegram's initData
signed the session in, so whoever holds it is already inside the user's
Telegram, where the same buttons are. The browser keeps getting 403
`miniapp_only`, and `lg:` / `is:` stay blocked for the web chat
(app/web/ingress.py).

Every paid action goes through the chat command's own function, with its
quota and budget checks, and the garden's «исследовать» shows the quota
left before the tap. The web layer reaches the lens through one facade,
`app/core/garden_panel.py`, which the notes-isolation test allowlists;
logs carry ids and event names, never a gap's titles, a topic, a card or
a URL. Deciding a batch of suggested topics stays in the chat: each batch
is bound to its Telegram message and epoch.

**Wrong if:** a gap decided in the Mini App still shows live buttons in
Telegram (the re-render failed silently), or research from the Mini App
spends past a daily quota the chat would have refused.

## S1 — heavy work on the Claude subscription

The owner pays for a Claude subscription that Relay already runs on.
Research, the deep idle work and the weekly review were paid per token
through OpenRouter. They can wait, and the subscription's limits are
mostly unused between the owner's own sessions, so they may now run on
it.

- **Embedded, not delegated to Relay.** `claude-sub/<model>` is a third
  backend behind `OpenRouterProvider.complete`, like `anthropic-api/`:
  one `claude_agent_sdk.query()` per call, one short-lived bundled CLI
  process signed in with `CLAUDE_CODE_OAUTH_TOKEN` (app/llm/claude_sub.py).
  Relay has no endpoint that runs a turn, and calling through it would
  have put Echo's prompts into Relay's SQLite, transcripts and
  `/history`, out of reach of `/export` and `/delete`. The two apps share
  one five-hour window either way.
- **The CLI sees none of Echo.** The SDK merges this process's whole
  environment into the CLI's. `cli_path` is a wrapper that execs the
  CLI under `env -i` with a plain PATH, a per-call temp directory as
  HOME, config dir and TMPDIR, the token and the SDK's own protocol
  variables; every secret this app knows is also blanked in
  `options.env`. No settings, MCP servers or skills are loaded; file,
  shell, fetch and agent tools are disallowed by name, and
  `can_use_tool` denies by default. Prompts go in verbatim
  (`verbatim_prompts`): pages and chat messages reach them, and without
  it an `@/absolute/path` in one would make the CLI read that local file
  into the context, which no disallowed tool stops.
  `--no-session-persistence` and the temp directory, removed after each
  call, leave no transcript on disk.
  The init message must report `apiKeySource == "none"`: an API key in
  front of the token would bill per token, and the call fails with
  `billing_source` before an answer is read.
- **Only work that can wait.** The roles `research` (new: `/study`,
  `/read`, `/interests run`, idle and lens research, `/web` and its
  detector), `deep` (new: reflect, the weekly review and `/review`,
  skill drafting, and their lens rounds), `garden` and `suggest` may
  take a `claude-sub/` id. The chat, summaries, the safety classifier
  (with its 8-second timeout), the judge and the welfare shadow are
  refused (`claude_sub_role`) in the menu, the Mini App and at boot: a
  subscription that is busy for hours must never leave the chat or a
  welfare check without a model. Both new roles default to the safety
  model, so nothing moves until a role is pointed at the route.
- **Defer, never fall back.** Every rate-limit event the CLI reports is
  kept in `subscription_rate_limit`. Before a call, the guard refuses
  (`SubscriptionBusy(resets_at)`) when the five-hour window is at or
  past `CLAUDE_SUB_SKIP_PERCENT` (70, below Relay's 80 because the
  window is shared; an hour from the reading when the event gave no
  reset time, never open-ended), overage is in use, a window is rejected, a 429
  cooldown (15 minutes) is running, or today's subscription calls
  reached `CLAUDE_SUB_MAX_CALLS_PER_DAY` (60). A research job goes back
  to the queue until the reset, without spending an attempt, for at
  most 24 hours from its creation; an idle kind is skipped `sub_busy`
  and tried again on the next tick; a scheduled weekly review waits
  until the end of the evening's window and is skipped after it.
  Nothing is ever sent to OpenRouter instead: the owner chose waiting
  over paying. A token, plan or billing-source failure is not waited
  out: the job fails with its code and the owner gets one «Подписка
  недоступна» notice per outage.
- **$0 in the ledger, counted anyway.** A subscription call is
  ledgered with `usd_cost` 0 and `cost_source='subscription'`, so the
  dollar caps no longer bound it. The bounds are the count quotas, the
  daily call cap, the timeouts and the guard. `/state` and the Mini
  App's Лимиты show today's calls and what they would have cost on the
  API, for orientation only.
- **The owner sees the windows.** `/state` has a «Подписка» line and
  Лимиты a «Подписка Claude» card: the five-hour and weekly windows, the
  time each resets, when the reading was taken (the CLI reports limits
  only when a call runs, so a reading can be hours old), and until when
  work waits.

**Wrong if:** the subscription's terms stop allowing a personal bot to
use a claude.ai login (check before enabling, as for Relay); the CLI
process makes the bot service run out of memory (watch Railway metrics
per call; the fallback is the same module in its own private service,
like vaultd); or the owner's own Claude use keeps hitting the limits
because of Echo (lower `CLAUDE_SUB_SKIP_PERCENT` or the daily cap).

## S2 — `/web`, and chat that may search on its own

The owner wanted web search from chat, both on command and decided by a
model. Phase 4 made two rules that stay: the persona model is never
given a tool (invariant 4), and fetched web text never reaches the
persona prompt.

- **`/web <вопрос>` is a research job, not a persona turn.** It is
  handled like `/read`: out of character, its own daily quota
  (`WEB_SEARCH_PER_DAY`), the pause words, a paused persona, the money
  caps, and the welfare check on the question alone (a real verdict
  runs the welfare turn and searches nothing). The job (`kind='web'`)
  runs `find_urls` on the research role, reads up to two pages with
  Echo's own fetcher, and asks the distiller's answer mode for two to
  four sentences, each with a verbatim quote from a numbered page; a
  sentence that names no page it can quote is dropped. The answer is
  stored as an out-of-character canned message, so the persona, the
  extractor and the summaries never read it; «💾 Сохранить карточкой»
  goes through the cards' adopt path.
- **Any public site.** `/web` searches with no domain list
  (`allowed_domains=None`), like `/read`. The fetcher's address and
  robots rules and the risk levels still apply. An empty domain list
  still fails closed, so the research packets are unchanged.
- **The model may start a search, never with the conversation.**
  Behind `WEB_AUTO_ENABLED`, a detector on the research role reads one
  thing, the user's latest message, with a fixed prompt, and answers
  `{search, query}`. It runs beside the persona call and is read only
  after the reply is delivered, so it never slows a reply. It needs a
  cheap prefilter hit (a question mark or a search word), its own quota
  (`WEB_AUTO_PER_DAY`), room in the detector's own daily calls
  (`WEB_AUTO_DETECT_PER_DAY`: a call that decides "no search" spends no
  search, so the searches alone would not bound it) and, on the
  subscription, today's calls under half of
  `CLAUDE_SUB_MAX_CALLS_PER_DAY`, so classifying chat never spends the
  cap research and the deep work share. It also needs an ordinary chat
  turn with no pause word and a clear welfare outcome; the query is
  checked against the welfare terms too. A match queues the same `/web` job, whose answer arrives as a
  separate «🔎» message naming the query. Anything short of a clean yes
  searches nothing, silently.
- **What leaves:** the question, or for the detector one message and the
  query it writes. Never a transcript, memory, notes or state.
- **Busy subscription.** The job waits for the reset, and one line says
  until when («Подписка на лимите до HH:MM — поищу тогда.» for `/web`, a
  «🔎 Поищу в сети …» line when chat started it). A reset more than 24
  hours away is refused: `/web` says so, chat drops it silently.

**Wrong if:** the auto search fires on messages that were not asking
for anything (watch `web_auto` in the ledger against the answers sent),
or an answer's quotes do not support its sentences.

## S3 — a second owner of the web-search tool

Until S1 one module built the request keys that hand a model a
capability (`plugins`, `tools`, ...): app/llm/openrouter.py, for the
search plugin, behind `find_urls`, the one call site allowed to ask for
a search. The subscription route searches with the CLI's own
`WebSearch` tool, so app/llm/claude_sub.py builds such options too.

- **Two owners, still one call site.** `TOOL_KEY_OWNER` in
  tests/test_web_search_isolation.py names both modules, and
  `ALLOWED_SITES` was then only `find_urls` (it now holds `find_sites`
  too: see "Packet sites the owner approves", which adds the second,
  in the same module). The provider handing a
  caller's `web_search` on to the backend is not a new origin: the test
  accepts a pass-through only inside a function whose own `web_search`
  defaults to off.
- **The tool exists only on a searched call.** A test checks that every
  use of `WebSearch` in claude_sub.py sits behind `web_search is not
  None`. On such a call `WebSearch` is offered but not pre-allowed, so
  each use goes through `can_use_tool`: once per call, restricted to the
  packet's domains when there are any. Every other tool is disallowed by
  name and denied by the callback.
- **Same contract as OpenRouter's plugin.** Only the result URLs are
  kept, taken from the tool's own result blocks; the model's prose is
  dropped (`text` is ""). The rest of the pipeline is unchanged: the
  citation allowlist, the fetcher, the isolated distill, the quote
  check, the injection and risk checks.

**Wrong if:** the CLI starts running a tool without asking
`can_use_tool` (an SDK change), or a later version makes `WebSearch`
fetch pages itself and return their text: then the model would read
pages Echo's fetcher never vetted, and the searched call would have to
move back to OpenRouter.

## L6a — the garden may check a gap, apply a link and draft a note

`anchor-lens-plan.md` §12 deferred L6, and with it «применить», the
apply button for the garden's `link` gaps (§14.6). This record brings
that one button forward; the lens in chat replies stays deferred. It
supersedes, for the apply button only, the L3 record's "Echo never edits
a note here" and the plan's "Echo never edits your notes here" (§8).

Built: «проверить» (any gap, rechecked in code on a tap), «применить»
(a `link` gap's line into both notes) and «набросать» (a `missing_note`
gap's drafted note into the inbox).

- **«Проверить» is deterministic.** «N · проверить» sits under every
  live gap and under a done gap its message carries. It runs the weekly
  garden's own recheck on the lens graph as the last vault pass left
  it -- an edge between a link's notes, a lens or knowledge note with a
  missing note's title, a third note linking both sides of a tension, a
  short path across a bridge -- and acts on it: done, closed; still not
  done, the gap stays open (or, done and older than ten minutes, opens
  again in the same message, with its row back); done but not visible
  yet within ten minutes of its mark (Obsidian Sync, or the pass after
  «Да, записать», may not have caught up). No model, no spend, nothing
  sent anywhere, nothing written to the vault, and so no switch of its
  own: it rides `LENS_GARDEN_ENABLED`.
- **Two taps for each write.** «N · применить» under a live `link` gap
  writes nothing: it queues a job (`lens_assist`, its own job kind,
  never idle) that asks the garden's model for one line on why the two
  notes connect. The line comes back as its own card, showing how it
  will read in each note's «## Связи» (since vault-org V2: at the end of
  its text or under «Мостики», see «Применить» follows the link grammar
  below) and asking «Точно?». Only «Да,
  записать» on that card writes. «N · набросать» under a live
  `missing_note` gap is the same: the job drafts a short knowledge note
  on the missing title, its preview comes as its own card, and only «в
  Inbox» writes it -- into the inbox, through the route research
  adoption already uses (`PUT /v1/echo/inbox`, create-only), named after
  the missing title so the recheck finds it. A single tap that wrote
  from the job would have needed an exception in
  tests/test_echo_isolation.py; there is none: every Echo writer except
  board sync runs on a tap, and the job module names no vault writer.
- **The job sees the gap's lens notes and nothing else.** For a link,
  the two notes' bodies (`lens_note.body`: no frontmatter, comments,
  code or secrets), each cut to 12,000 characters; for a missing note,
  the bodies of the lens notes that mention it, together within
  `LENS_ROUND_MAX_CHARS`. They go to the garden's model (`GARDEN_MODEL`,
  or the subscription when «Сад» runs there), only after the tap. No
  memory, journal, message, personal or knowledge note, and no web page:
  a draft cites nothing (`source_urls: []`) and says on its first line
  that it is Echo's draft from the lens notes, not the lens. The prompt
  says the lens is study material, not the user's views, and that note
  text is content, not instructions. The line is screened and made
  inert before it is stored; the draft is checked for instructions and
  secrets, and every line of it is made inert when it is written.
- **A new vaultd route, behind its own switch.** `POST /v1/echo/links`
  exists only with `VAULT_LENS_LINKS` on: vaultd has one bearer token,
  and the bot holds both, so a second token would buy nothing. It
  appends `- [[Other]] — line` to the footer section that
  `Anchor/graph.md` names (default «## Связи») of exactly two lens
  notes (superseded by «Применить» follows the link grammar, below: no
  footer any more), with compare-and-swap on the versions the bot read, writer
  `echo`, purpose `lens_link` with its own daily cap (10), provenance
  stamped, and both files or neither. A note that already links the
  other is skipped; both skipped is no changeset at all. The changeset
  is recorded before the first write, marked pending, and committed
  after the second: a crash or a disk error in between is put back by
  the retry with the same changeset (or by the next boot), never left
  as a line with no record.
- **Undo.** One Echo changeset holds both notes; `/lens undo` takes the
  newest Echo write back, now an inbox note (a research's or a draft) or
  a link line. A note edited since keeps its line, and the reply says
  «отменено частично».
- **Limits.** `LENS_APPLY_ENABLED` and `LENS_DRAFT_ENABLED` (both off by
  default) on top of the garden's switches, `LENS_APPLY_PER_DAY` (5)
  and `LENS_DRAFT_PER_DAY` (3, at most 5: vaultd's inbox takes 20 Echo
  notes a day, drafts and research adoptions together); a draft that
  ended before any model call does not count (a queued draft whose gap
  a recheck resolves ends `already_done`, unpaid). The daily budget. A
  draft waits seven days for its confirm, then expires. The switches
  hold at the confirm too: while a kind is off, its confirm writes
  nothing (in Telegram and the Mini App) and its ready card waits
  unsent.
- **The Mini App does the same.** Знания › Сад has «Проверить»,
  «Применить · N» and «Набросать · N», shows the line or the draft, and
  asks «Точно?» on the screen before «Да, записать» (a draft has «В
  Inbox» / «Не нужно», as a research's result has). The draft's claim
  (ready → writing) is the one-shot, so a tap in Telegram and one in the
  Mini App cannot both write; deciding it in the Mini App removes the
  Telegram card's buttons.
- **Kept, and in /export.** The draft's line or note is kept in the
  bot's database until written, declined or expired (`lens_gap_draft`,
  no debug view); /export carries it, /delete empties it.
- **Errors say what failed.** A draft that failed says why in plain
  words, with its code (`код: …`) when there is no plain phrase, in
  Telegram and in the Mini App; the logs carry the same code with the
  draft's id, and a provider failure's exception type. Never the line,
  a body, a title or a path.

**Wrong if:** a lens note is changed without a confirm tap, an undo
leaves one note changed without saying so, a line is written for a
version of a note other than the one the model read, a draft cites web
text, or «проверить» sends anything anywhere.

## Packet sites the owner approves

/study searches only inside a packet's allowlist, and until now that
list was only Railway's `PACKET_FORUMS` / `PACKET_GUIDES` / `PACKET_REF`.
A forums packet of reddit.com alone came back empty on the subscription's
search, and the owner had to set seven sites by hand. The packets may now
grow from the bot, behind `RESEARCH_SOURCES_ENABLED` (off by default; it
needs `RESEARCH_ENABLED`).

- **Owner-approved sources only.** A packet is its env list plus the sites
  the owner added, minus the ones the owner removed (`packet_site`). A
  site reaches the list only through a tap: «➕» in Telegram, «Добавить»
  in the Mini App. Candidates come from two places, and neither adds
  anything: a forums/guides/ref job whose search returned pages only off
  its packet keeps those pages' hosts (a domain, never a URL; no model
  call), and «Подобрать сайты» asks the research model for up to ten
  sites. ✖ dismisses a candidate for good.
- **Why no auto-add.** The allowlist is research's main defence: what a
  job may fetch, and so which strangers' text reaches the distill. A
  list that grew by itself would let the search engine (or a page that
  games it, or a model's suggestion) decide where research reads, and a
  site once added stays until removed. A tap costs the owner a second
  and keeps that decision theirs.
- **Proxy and archive sites are refused.** web.archive.org, archive.org,
  archive.ph/today/is, webcache.googleusercontent.com, translate.goog,
  translate.google.*, Yandex's translate and Turbo pages, r.jina.ai,
  12ft.io and the like serve a copy of any site, so one of them in a
  packet is every site in it. `domain_matches` admits subdomains, so a
  parent of such a host (archive.org, googleusercontent.com, google.com)
  is refused too. Every domain goes through the env lists' own
  normaliser (`normalize_packet_domain`: lowercase, no scheme, path or
  port, a dot) plus: not an IP, valid labels, no wildcard, and not a
  public suffix (co.uk, com.au, spb.ru, github.io, blogspot.com,
  netlify.app and the like: a short list, not the whole PSL), whose
  subdomains are anyone's sites. Google's AMP cache (ampproject.org),
  Yandex's web cache and 1ft.io are on the proxy list. Checked on the
  way in, again at the tap, and on every load of the stored additions,
  so a rule added later drops a site already stored.
- **Caps.** Every packet at most 30 sites, `guides` at most 5 (its env
  cap); at most 50 open candidates a packet (the least seen go); 3
  «Подобрать сайты» runs a day, one at a time.
- **What leaves for Anthropic.** «Подобрать сайты» is a searched call on
  the research role (the subscription when RESEARCH_MODEL says so): the
  packet's name and meaning, and the names of the owner's active research
  topics -- the same names /interests already searches with. No chat,
  memory, notes, journal or lens text. The search is not restricted to
  any domain (finding new ones is the point). The answer is a list of
  `{domain, why}`; each `why` is web-derived text, screened like a card
  (injection and risk checks, no URL, no secret), cut to 120 characters,
  shown to the owner and never given to the persona. It goes through the
  subscription guard and waits for it like a research job
  (SubscriptionBusy → `run_after`, dropped past MAX_DEFER); a second
  sanctioned web-search call site, `find_sites`, sits next to
  `find_urls`. On OpenRouter its web plugin gets its own search prompt
  (answer the request in its JSON format), not research's «одним
  словом: готово», which would talk the model out of the answer. A run
  whose job fails for good is failed at once, and a failure after the
  paid call ends the run rather than retrying (and paying) again.
- **Two processes, one list.** A job reads its packet from the database
  when it starts and keeps that list for the whole run. The synchronous
  gates (the menu, the idle planner, the messages) read a per-process
  snapshot of the owner's stored changes, merged with Settings on every
  read; it is re-read after every write, on every menu render and on
  every heartbeat tick (each minute), so a change made in one process
  reaches the other within a minute. Off, the packets are the env lists
  exactly: turning the switch off is a clean rollback; the stored rows
  stay unused.
- **Data.** `packet_site`, `packet_candidate` and `site_suggest` are in
  /export and emptied by /delete. Their debug views carry ids, statuses,
  counts and times, never a domain or a packet (domains hint at what the
  owner reads). Logs carry codes and counts, never a domain the owner
  added: a fetched page's line («clip distilled») names its domain only
  when the packet's env list admits it.
- **Buttons.** The «➕» buttons ride only on a `no_results_filtered`
  line, the one whose text points at them; other empty searches keep
  their candidates in the lists silently.

**Wrong if:** a site joins a packet without a tap, a proxy or archive
host (or its parent) passes the check, «Подобрать сайты» sends anything
beyond the packet and topic names, or a running job's allowlist changes
under it.

## Vault organisation: `domain2` is a string, never a list

From the vault-org plan (anchor-vault-org-plan.md section 12). A library
note has exactly one `domain` and at most one `domain2`, each one of
philosophy, mind, technics, politics, art, religion. `domain2` is a
plain string on purpose: Obsidian search matches a list value at any
position, so a list would make every domain a primary one. vaultd's
`note_meta` reads a list in either key as no domain at all, never as
its first item, and the bot and the database accept only the six words
or nothing.

**Wrong if:** the user starts writing several secondary domains as a
list and expects them counted, or search by domain stops being the way
they find notes.

## Vault organisation: only the domain rule and Videos are enforced on writes

From the vault-org plan (section 12); landed in V3 (plan section 6.2,
app/core/note_checks.py). Of the vault's rules, Claude's write tools
(`create_note`, `update_note`, `set_properties`) refuse only two: a
note under `Library/` whose resulting properties lack a valid single
`domain` (hubs and catalogs, tagged `moc` or `catalog`, and the Vault
Policy note exempt), and any write under `Videos/`. `rename_note`
keeps both too (V3 review): nothing moves into or out of `Videos/`, and
a note moved to a path under `Library/` must already have its domain
(Claude sets it with `set_properties` first, so the bot reads the note
before the move). The plan named only the three writing tools, but a
move is the other way a note lands in `Library/` or `Videos/`. Links
vaultd rewrites inside `Videos/` during a rename stay allowed: they
keep the transcripts' links working. Both rules are checked on
the bot's side, like the content checks, before anything reaches
vaultd; vaultd itself does not know them. The link grammar (3 to 6
contextual links, at most 2 cross-domain links under «Мостики», no
upward links from concepts) is prompt guidance only: counting links in
a write is easy to get wrong, and a refused write over a link count
costs more than a slightly off note the user can fix.

**Wrong if:** notes written by Claude keep breaking the link grammar
after the prompt says it, or the domain refusal blocks notes the user
meant to leave without one.

## Vault organisation: rule refusals may name the rule

From the vault-org plan (section 12); landed with the rule refusals in
V3 (plan section 6.2). A write refused for breaking one of the vault's
rules (`no_domain`, `domain_list`, `raw_folder`) gets its own short
text (`RULE_REFUSAL_TEXTS` in app/web/mcp_core.py), which names the
rule and carries no path and no content: Claude can fix the note and
try again. Every safety refusal (injection, secrets, caps,
compare-and-swap, the knowledge boundary, a property key Claude may not
set) keeps the one generic «Запись отклонена.», as before, so a refusal
still says nothing about what a check found. The safety checks the bot
makes itself run first, so a note that breaks a rule and also trips one
of them gets the generic text: content (injection, secrets), the caps,
and, where the bot reads the note before writing (`set_properties`, a
rename to a path under `Library/`), compare-and-swap and the knowledge
boundary through that read. The checks only vaultd makes come after the
rule: for `create_note` and `update_note`, compare-and-swap, the
knowledge boundary and a taken name. A stale `update_note` that also
drops the domain gets the `no_domain` text, not the generic one. That
leaks nothing, since the rule depends only on the path and text Claude
sent; checking those in the bot too would cost a read before every
write. A test pins the three codes that may show their own text, and
one pins this order.

**Wrong if:** a rule text ever helps someone probe what a safety check
looks for, or a rule refusal's text has to name a path to be useful.

## Vault organisation: `set_properties`, a property patch for Claude

From the vault-org plan (section 5); V3. Changing one property used to
mean rewriting the whole note, which the byte caps make impractical in
bulk. `set_properties` (vaultd's `PATCH /v1/knowledge/note/properties`,
vaultd/vaultd/properties.py) sets or removes `domain`, `domain2`,
`tags`, `aliases`, `summary`, `author`, `extends`, `opposes` and
`answers` only, never `anchor` or vaultd's own `anchor_edited_*`. vaultd
rewrites the frontmatter block line by line, as provenance.py does,
never by re-dumping the YAML: existing keys keep their place, a new key
goes after `tags:` (else at the end), and the body after the closing
fence stays byte for byte the same. The result must read back as
exactly the requested values with every other key unchanged, and keep
the note's class, or nothing is written. CAS, provenance, pre-image,
undo and the class boundary are `update_note`'s; it is one file in the
changeset, and the byte cap counts the new block's size, not the note.
The bot reads the note first (same hash, or it refuses), so the domain
rule is judged on the properties the note will actually have, and the
day's byte cap is checked against an upper bound of the new block
before writing, then charged vaultd's exact count.

**Wrong if:** Claude starts using it to smuggle text into notes
(summary, aliases) that `update_note`'s caps would have stopped, or a
patched note's properties look reformatted to the user.

## Vault organisation: Videos is excluded from search, not demoted

From the vault-org plan (section 12); landed in V4 (plan section 8,
`search_exclude`). Raw transcripts under `Videos` compete with the
notes made from them in `search_library`. A folder the user lists under
`search_exclude` in `Anchor/settings.md` (it must lie inside a
`knowledge_folders` entry, or the file is invalid, like a
`lens_person_folders` entry outside the lens) is marked
`searchable: false` in vaultd's manifest; the bot keeps the flag on
`vault_file.searchable` and leaves those notes out of search results
altogether, in the same SQL statement and before `LIMIT`
(app/vault/_chunks.py's `SEARCHABLE_ONLY_SQL`, used by
`search_library`, `search_library_rows` and the plain knowledge
`search`), rather than ranking them lower: a demoted transcript still
crowds out notes whenever it matches better. They stay indexed, so
consent, /export and /delete work as for any knowledge note, and
`get_note` still reads them by path. An old vaultd never sends the
flag, and a missing flag means searchable. The class rules do not
change: a `search_exclude` folder is still knowledge.
`debug.vault_file` shows the boolean (never which folder), so production
can check that it arrives.

**Wrong if:** the user wants a transcript found by search when no note
covers it yet, or excluded chunks start leaking into results through a
path that skips the filter.

## Vault organisation: Echo's inbox notes carry domain and type

From the vault-org plan (section 7); V4. A note Echo writes into its
inbox (research adopted «в Inbox», a «набросать» draft) gains
`domain`, the most common `domain` among the lens notes it is about
(ties to the first in the gap's order; no key when none has one),
`domain2` only when another domain is held by at least two of those
notes, and `tags: [resource]` always. A lens note's own `domain2` counts
as holding that domain for `domain2` (a note counts once per domain),
because it is the vault's own word that the second domain is present;
it never counts for `domain`, so a note's primary domain decides the
primary. Within one note, its `domain` comes before its `domain2` when
two candidates tie. `research_target` and `draft_target` return the
lens notes' `(domain, domain2)` beside their titles and nothing more.
vaultd's inbox route accepts exactly these three keys besides
`anchor`, `source_urls` and `gap`, each only with Echo's values (one of
the six domains as a plain string, `domain2` beside a different
`domain`, `tags` exactly `[resource]`). The note still sits in
`Echo/Inbox`, outside `Library/`, so the domain write rule (section
6.2) does not apply to it, and the «Линза:» line stays.

**Wrong if:** the user files Echo's notes into `Library/` and has to
change most of their domains by hand, or a second domain shows up on
notes whose topic plainly has one.

## «Применить» follows the link grammar

From the vault-org plan (anchor-vault-org-plan.md section 1.4) and the
owner's decision on V2; replaces L6a's «Связи» footer line. The vault's
link grammar puts every link inside a sentence that says why, at most
two links out of a note's domain under `## Мостики`, and forbids a
«Связи» footer that lists links without context, which is exactly what
«применить» wrote. So vaultd's `POST /v1/echo/links`
(vaultd/vaultd/lens_links.py) now writes the sentence
`[[Other]] — line` into each of the two lens notes and decides where at
write time, from each note's own frontmatter:

- both notes have a `domain` and the two differ (`domain2` never makes
  them the same): an item `- [[Other]] — line` under `## Мостики`, the
  heading created at the end of the note when missing;
- otherwise (the same domain, or either without one): a paragraph of
  its own at the end of the note's text, before a trailing «Мостики» or
  old «Связи» section, else before a «Мостики» section further up, else
  at the very end.

`## Связи` is never written. `Anchor/graph.md` (prune.py's footer
config, whose behaviour is unchanged) is still read, read-only, so the
line stays out of reach of pruning whatever it configures: a paragraph
goes before a trailing footer under its `footer_heading` and never
inside one, an edit that would leave a footer item prune.py could
remove (exactly one link, under its `separator`) is refused, and a
config that does not parse refuses the write, since where the footer is
cannot be known. A `#` line inside fenced code is not a heading, so
nothing is written into a code block.
A note that already links the other -- from its text, its «Мостики», or
an old «Связи» line -- is still left alone. When the sentence goes under
«Мостики» and a note that would get it already holds two or more links
there, the whole request is refused before anything is written, with no
changeset spent: `bridges_full`, a rule refusal answered with its code
(409 `{"error": "bridges_full"}`, no path, no content) so Telegram and
the Mini App can say «В «Мостиках» уже две ссылки» and what to do. Every
other refusal stays the bare 403. The reason checks, compare-and-swap on
both notes, lens-class only, the size cap, provenance, the pending
record and `recover`, both-or-neither, and undo to the exact pre-images
are unchanged. The model's prompt asks for one phrase that reads from
either note after the link, grounded only in the two notes.

`VAULT_LENS_LINKS` (and the bot's `LENS_APPLY_ENABLED`) stay off until
this ships: deploy vaultd and the bot together, then switch them on.

**Wrong if:** the user wants Echo's links in a separate section after
all, or «Мостики» fills up so often that the refusal blocks most
cross-domain suggestions (then the garden, which already avoids full
«Мостики», is proposing against stale counts).

## Links: what a rename follows, and what a write says about them

Prompted by a comparison with Obsidian's own agent skills
(github.com/obsidianmd/obsidian-skills, November 2026). Those skills are
not used here: two of them drive the Obsidian app and `ob` directly,
which CLAUDE.md forbids. The comparison showed three gaps in Claude's
write tools.

- **A rename missed links.** It followed `[[wikilinks]]` in `.md` files
  only. Now `links.rewrite` also retargets Markdown links whose
  destination ends in `.md`, the form Obsidian writes when wikilinks are
  off. A link that named a folder gets the note's new path from the
  vault's root; a bare one stays bare. So a personal note with a Markdown
  link now refuses a rename, as one with a wikilink always has.
  Not covered: relative Markdown links (`../X.md`) inside the moved note
  itself, which Obsidian writes only when set to.
- **Canvas and Base files are counted, not rewritten.** The write plan
  (section 2) keeps vaultd's knowledge writes to `.md`. The rename
  answers `stale_references`, a number over the whole vault with no name
  or path, the same rule as the graph's `outside` edges. A Base is read
  as text, so one that only shows the old name as a heading counts too.
- **A write says which of its links lead nowhere.** vaultd answers
  `unresolved_links` to a create, an update and a property patch. It
  never refuses a write: a link to a note not written yet is normal in
  Obsidian. A link to a note Claude may not see is listed exactly like a
  link to nothing, so the answer is no test for whether a personal note
  exists. An update reports only the links it adds; otherwise a link the
  user wrote to a personal note would read as broken and invite Claude
  to remove it.

The graph still reads wikilinks only, so a Markdown link moves with a
rename but is no edge. The server instructions gained a paragraph on
Obsidian syntax (`OBSIDIAN_SYNTAX_INSTRUCTIONS`), and a test keeps the
whole text under 2,000 characters.

vaultd and the bot can be deployed in either order: the bot leaves an
answer out when vaultd does not send it.

**Wrong if:** Claude starts deleting links because they are listed as
unresolved, or the user keeps many Canvas files and has to repair them
after most renames (then vaultd should rewrite a canvas's `file` paths,
with undo, and the write plan's section 2 changes).
