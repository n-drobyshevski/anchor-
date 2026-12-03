# Echo — Gemini connector plan

Version: 2026-12-03 (rev. 1, before any dry run) · Scope: read access to Echo from the **Gemini app** (gemini.google.com, and the Gemini mobile app once connected) through a custom app, alongside Grok and Claude.
Parent docs: `anchor-claude-connector-plan.md` (C1–C3), `docs/claude-connector.md`, `docs/decisions.md` ("C2 — the dry run's answers"), `app/web/oauth.py`, `app/web/oauth_store.py`, `app/web/mcp_core.py`. For this feature, **this file wins**. Every earlier invariant stays in force, the Claude connector's above all.

**Status (2026-12-03): parked at G0.1.** The user's Gemini settings show no custom-apps option, so nothing below is built. Resume only once it appears.

Milestones are **G0–G3**. G0 is a check you do by hand and a probe; nothing else starts until G0 is written up in `docs/decisions.md`.

---

## 0. Goal

In a Gemini chat you can say "read my journal for the last two weeks, then search the web for what research says about the pattern you see", and Gemini reads the journal from Echo. The same four conditions as Claude's (connector plan §0) must all hold:

- the connection was approved **by you, typing a code into Telegram**, with a command that names Gemini (`/gemini connect <code>`);
- you have opened a **time-boxed window** with `/gemini`;
- the read is **for the scopes** that window allows;
- **every read is announced** in Telegram.

The connector is **read-only**. Nothing Gemini does through it can change Echo.

**Precondition, checked first (G0.1).** Google's help page for custom apps (support.google.com/gemini/answer/17209137, read 2026-12-03) says you must be **18 or over and in the US**, signed in with a **personal** Google account, with **History** (Gemini Apps Activity) **on**, and use Gemini **in English**. If "Custom apps" does not appear in your Gemini settings, this plan stops at G0 and nothing is built.

---

## 1. What is different from Claude

The authorization server (`app/web/oauth.py`) was written for exactly one client and pins it in constants. Gemini is a second client with other rules, according to Google's own guide (developers.google.com/connected-apps/mcp/oauth, updated 2026-09-14) and the help page:

| | claude.ai (measured, C2) | Gemini (documented, to be measured in G0) |
|---|---|---|
| Discovery | 401 → path-suffixed RFC 9728 → root RFC 8414 | RFC 8414 `/.well-known/oauth-authorization-server`, then `/.well-known/openid-configuration`; for a path-based issuer, paths under it too. **"Uses the first URL that returns a response — including an error"**: a 404 on the first path it tries stops discovery. |
| Registration | CIMD, `client_id` = claude.ai's metadata URL | DCR (`registration_endpoint` is part of Google's discovery check), or a client ID and secret typed into the custom-app form under "Advanced features" |
| Redirect URI | `https://claude.ai/api/mcp/auth_callback` | `https://oauth-redirect.googleusercontent.com/r/*` and `/a/*`, plus `-sandbox` and `-test` hosts. The exact path after `/r/` or `/a/` is not documented. |
| PKCE | S256 | S256 ("mandatory for all OAuth 2.1") |
| Refresh | rotated, reuse = theft | Google: "you must avoid rotating the Refresh Token" for persistent linking |
| Transport | Streamable HTTP, stateless JSON | Streamable HTTP only; protocol up to `2025-11-25` (already our first supported version) |
| Results | text content | text content; "`structuredContent` is not yet supported" (we send none) |
| Annotations | shown | `readOnlyHint: true` expected on query tools; `destructiveHint` / `openWorldHint` trigger confirmations. Ours are already `readOnlyHint: true, destructiveHint: false, openWorldHint: false`. |
| Who else can use it | Claude Code (connector plan §6.3) | Gemini web and mobile on your account. Not Claude Code. |

The MCP side (`mcp_core.serve`) needs nothing new. Almost all of the work is in the authorization server, which has to learn that it has more than one client.

---

## 2. Out of scope (do not build)

- **The library and every write tool.** `search_library`, `list_tree` and the six write tools stay Claude-only. Gemini gets the four read scopes, as Grok does. A later plan can change that.
- **Lens notes, the code window, any vault note.** Unchanged rules (Phase 8e §10, `anchor-lens-plan.md`, `anchor-code-window-plan.md`).
- **Any change to Claude's behaviour.** G1 is a refactor; `tests/test_claude_oauth.py`, `tests/test_claude_access.py` and `tests/test_claude_privacy.py` pass **unmodified**.
- **Gemini Enterprise, Gemini CLI, the Gemini API, and listing in Google's app directory.**
- **Echo's own web search.** `app/research/search.py` stays the only module that asks for one (`tests/test_web_search_isolation.py`). Gemini's Google Search happens on Google's side, in Gemini's chat, and never touches Echo.

---

## 3. New config

```
GEMINI_ACCESS_ENABLED=false           # master switch; off = /mcp/gemini, /oauth/register and Gemini's authorize path answer aiohttp's own 404
GEMINI_WINDOW_MAX_HOURS=24            # /gemini offers 1 h and 24 h
GEMINI_MAX_CALLS_PER_MINUTE=30        # its own limiter, apart from Grok's and Claude's
GEMINI_OAUTH_PROBE=off                # G0 only; removed in G2, as CLAUDE_OAUTH_PROBE was
```

Webhook mode and an `https://` `PUBLIC_URL` are required, as for Claude. **Turning the flag off revokes every Gemini connection at the next start.** The shared OAuth routes (metadata, `/oauth/token`, `/oauth/revoke`) exist while either flag is on; each client is refused at every step while its own flag is off.

**Constants, not settings**, in a per-client table in `oauth_store.py` (§5):

| Constant | Claude (unchanged) | Gemini |
|---|---|---|
| Access-token lifetime | 60 min | 60 min |
| Connection lifetime | 30 days, absolute | 30 days, absolute |
| Refresh token | rotated, 30 s retry grace | **not rotated** (§5.3), capped by the connection |
| Client authentication at `/oauth/token` | none (public client) | **client secret** (§5.1) |
| Allowed `redirect_uri` | exactly claude.ai's | the exact value(s) G0 records, on Google's hosts only |

No new dependency.

---

## 4. Endpoints

`<ISS>` = `https://<PUBLIC_URL>` (unchanged, shared). Gemini's resource is `<RG>` = `https://<PUBLIC_URL>/mcp/gemini`.

| Route | Change |
|---|---|
| `POST /mcp/gemini` | New. `app/web/mcp_gemini.py`, the same shape as `mcp_claude.py`: bearer token bound to `<RG>`, window check, `mcp_core.serve`. A Claude token never works here, nor a Gemini token on `/mcp/claude`. |
| `GET /.well-known/oauth-authorization-server` | Gains `registration_endpoint` and `client_secret_post` / `client_secret_basic` in `token_endpoint_auth_methods_supported` (keeping `none` first). It keeps `client_id_metadata_document_supported: true`. **C2 measured that claude.ai picks CIMD when both are offered**; G1 adds a test that the claude.ai flow is byte-for-byte unchanged, and G3's manual check reconnects Claude. |
| `GET /.well-known/oauth-authorization-server/mcp/gemini`, `GET /.well-known/openid-configuration` | Only if G0 shows Gemini asks for them first. Same document. If Gemini checks RFC 8414's issuer-matches-URL rule on the path-suffixed copy, G0 says so, and the smallest fix is proposed then. |
| `GET /.well-known/oauth-protected-resource/mcp/gemini` | New, RFC 9728 for `<RG>`. Served even if Gemini never asks. |
| `POST /oauth/register` | New, RFC 7591, Gemini only (§5.1). |
| `GET /oauth/authorize`, `/oauth/authorize/status` | Shared. The client is chosen by `client_id`; everything else is that client's rules. The waiting page names the client: «подключение Gemini», `/gemini connect K7QX4M`. |
| `POST /oauth/token`, `POST /oauth/revoke` | Shared, dispatch by client (§5.3). |

Security headers, `no-store` and the access log stay exactly as they are.

---

## 5. Connecting

### 5.1 Registration: DCR with a secret, pinned to Google's callback

**Recommended: DCR**, as the Claude plan's §5.1 already specified and reviewed, with two additions.

- `POST /oauth/register` accepts a registration only when:
  - every `redirect_uris` entry is on the Gemini allowlist that G0 records (an exact string, or at most a fixed prefix on `oauth-redirect.googleusercontent.com` with a strict charset for the remainder, if G0 shows the path varies per registration);
  - `grant_types` is within `authorization_code` and `refresh_token`, and `response_types` within `code`.
  Anything else is `invalid_redirect_uri` or `invalid_client_metadata`, and nothing is stored.
- **It issues a client secret** (256-bit, only its sha256 stored) and answers `token_endpoint_auth_method: client_secret_post` or `client_secret_basic`, whichever Gemini asked for. Why: the refresh token does not rotate (§5.3), so a stolen refresh token must not be enough on its own.
- Registrations go in a new `oauth_client` table (§7), capped at 5 per address per hour and 20 unused in total, and deleted after 1 h unless a connection uses them. **No eviction by count**, so a stranger cannot push out yours.
- **Registering grants nothing.** A registrant still needs you to type the code from your own screen into Telegram.

**Fallback: a manual client.** If G0 shows Gemini's form completes with "Advanced features" (Client ID and Secret) and no `registration_endpoint`, `/gemini setup` in Telegram mints one client ID and secret and shows them once, to paste into Gemini. The rest is identical. The choice is recorded in `docs/decisions.md` after G0, and only one of the two is built.

### 5.2 Approval

Unchanged from the Claude plan's §5.2 (in memory, a typed code, a browser-binding cookie, no Telegram message from any web request), with these differences:

- The pending request records its **client**. `/gemini connect <code>` matches only Gemini's pending requests, and `/claude connect <code>` only Claude's. A code shown on a Gemini page and typed after `/claude connect` answers «Код не найден или устарел.» and counts as a failure.
- The lockout (5 wrong codes per hour) stays **shared**: guessing codes for either client is one budget.
- `/gemini connect` replies: «Подключено. Старое подключение Gemini (если было) закрыто. Читать Gemini сможет только в окне: /gemini». Claude's connection is not touched.

### 5.3 Token, refresh and revocation

- **Authorization code:** unchanged, plus client authentication: `client_secret_post` or `_basic`, compared in constant time against the registration's hash. A wrong or missing secret is `invalid_client` (401).
- **`resource`:** if G0 shows Gemini sends none, the code is bound to `<RG>` by its client instead. A `resource` that is sent must still equal `<RG>`.
- **Refresh, Gemini only:** the same refresh token is returned, and only a new access token is minted. It needs the client secret every time. It never outlives the connection's absolute 30 days. Claude keeps rotation and reuse detection exactly as today.
- **Revocation:** unchanged, plus client authentication for Gemini.
- **One connection per client.** Redeeming a Gemini code revokes the previous Gemini connection, its tokens and windows, and nothing of Claude's. The partial unique index becomes per client (§7).

---

## 6. Reading

### 6.1 `/gemini`

The same as `/claude` (connector plan §6.1) without the library lines: status («Подключение #4 от 03.12, до 02.01» or «Нет подключения» plus setup steps), the picker (Память, Журнал, Диалоги 7 / 30 / 90, Состояние; 1 h / 24 h), [Открыть] [Отмена]. Callback prefix `gm:`, the same `is_fresh` and `is_web_sink` guards. `/gemini disconnect` ends the connection.

`/revoke` closes Gemini windows too: «Доступ закрыт: Grok (0), Claude (1), Gemini (1).» Grok's own text stays when only Grok was open (`tests/test_grok_access.py` unmodified).

The menu: a Gemini row next to Claude's, typed commands only for `connect` (as `/claude connect` is), and the web sink never reaches any of it.

### 6.2 Tools

`tools/list` returns the four read tools only. Outside a window, or for a scope the window leaves out, `isError: true` with «Доступ закрыт. Открой его в Telegram: /gemini». Google's guide wants recoverable problems as text and terminal ones as JSON-RPC errors in -32300..-32502; G0 checks that Gemini shows our `isError` text and does not loop. A rate-limit refusal uses Google's code if G0 shows Gemini needs it.

Notices: «Gemini (подключение #4) прочитал: журнал (14). Закрыть: /revoke», on a window's first read and then at most every `grants.NOTIFY_EVERY`, through the same function as Grok's and Claude's.

`SERVER_INSTRUCTIONS` adds the same sentence as Claude's: read only what the user's current question needs.

### 6.3 Web search in the same chat

Google's pages do not say whether Gemini runs Google Search and a custom app in one turn. G3 tries it. Either way, Echo is not involved: our tools say `openWorldHint: false`, and nothing here calls out.

**The risk it adds** is the one `docs/claude-connector.md` names for write-capable connectors, made larger: a web page Gemini reads can carry instructions, and Gemini then holds your journal in the same context. Gemini's other connected apps (Gmail, Drive, Calendar, Keep) can send and write. The doc recommends opening a window only for the chat that needs it, keeping it 1 h, and not combining an Echo read with untrusted pages in a chat where Gmail or another writing app is on.

### 6.4 What leaves

- **Anything Gemini reads goes to Google** and stays in that Gemini chat. **Custom apps need Gemini Apps Activity on**, and with it on, Google's Gemini privacy notice says chats can be used to improve Google's products and **a sample can be read by human reviewers** and kept separately from your account for up to 3 years. G0.1 re-reads the Gemini Apps Privacy Hub and quotes it in `docs/gemini-connector.md`; if it says something else, the doc says that instead.
- Closing a window stops further reads. It cannot recall what was already read, nor anything a reviewer already has.
- The picker text, `/privacy` and `docs/privacy.md` each gain one sentence that says this plainly.
- Stored by Echo: hashes of codes, tokens and client secrets, the registration's redirect URI, ids and timestamps. Never exported, purged by `/delete`.

---

## 7. Data model

```sql
oauth_connection
  + client text not null default 'claude' check (client in ('claude','gemini'))
  ~ the partial unique index "one active connection" becomes unique (client) where revoked_at is null

access_grant
  ~ ck_access_grant_client: client in ('grok','claude','gemini')
  ~ the pairing check: (client in ('claude','gemini')) = (connection_id is not null)
  -- a window's client must equal its connection's client: enforced in grants.create_grant and tested

oauth_client (                               -- DCR registrations, Gemini only (§5.1)
  client_id            text primary key,     -- random, not a URL
  client_secret_sha256 text not null,
  redirect_uri         text not null,        -- one of the G0 allowlist; checked in code and by a CHECK on its prefix
  auth_method          text not null check (auth_method in ('client_secret_post','client_secret_basic')),
  created_at           timestamptz not null,
  used_at              timestamptz           -- set when a connection is created from it; unused rows go after 1 h
);
```

`oauth_request` and `oauth_token` are unchanged; a non-rotating refresh token simply never gets `replaced_by`.

- **`/delete`:** `oauth_client` joins `PURGED_TABLES`, child-first.
- **`/export`:** `oauth_client` joins `NOT_EXPORTED` ("credentials; hashes only"). `access_grant` and `oauth_connection` export `client`.
- **Retention:** unused registrations after 1 h, registrations of revoked connections with the connection (30 days).
- **Debug views:** `debug.oauth_connection` gains `client`. `debug.oauth_client` exposes `created_at` and `used_at` only: never the id, hash or redirect URI.

---

## 8. Code layout

- **`app/web/oauth_clients.py` (G1, new).** A frozen `OAuthClient` per client: name, resource path, how a `client_id` is recognised (CIMD constant or a DCR lookup), allowed redirect URIs, auth method, rotation policy, the flag that enables it, the Telegram command, and the waiting-page wording. `oauth.py` and `oauth_store.py` take one instead of reading module constants. **The Claude entry is the current constants, unchanged.**
- **`app/web/oauth.py` / `oauth_store.py` (G1, G2):** client dispatch; `register` (G2); secret checks; non-rotating refresh. Still the only writers of `oauth_*`.
- **`app/web/mcp_gemini.py` (G2):** as `mcp_claude.py`, minus library and write.
- **`app/core/grants.py`:** `GEMINI`, client-aware `list_active` and `find_open_window(connection_id)` (unchanged signature: a connection has one client).
- **`app/tg/gemini.py` (G2):** `/gemini`, `/gemini connect`, `/gemini disconnect`. It shares the picker code with `app/tg/claude.py` instead of copying it. `app/tg/access.py` names three clients.
- **`app/web/oauth_probe.py` (G0 only):** as C2's probe was: shapes, never values. Deleted in G2.

**Isolation (AST):** `mcp_gemini.py` gets the rules `mcp_claude.py` has, plus: it imports nothing from `app.web.claude_write`, `app.vault`, or `notes_knowledge`. The "only `oauth.py`/`oauth_store.py` write `oauth_*`" test now covers `oauth_client`.

**Claude Code.** Gemini's tools never appear in Claude Code, so the guard hook needs nothing new. The rule that Claude Code never calls Echo's connector stays as it is.

---

## 9. Milestones

| Milestone | Mode | Contents |
|---|---|---|
| **G0. Measure** | nothing user-facing | G0.1 (you): does "Custom apps" appear in Gemini settings? Re-read Google's help and privacy pages. G0.2: the probe, run as C2's was (`GEMINI_OAUTH_PROBE=dcr`, then `manual`), records the discovery paths and their order, the DCR body (`redirect_uris`, `token_endpoint_auth_method`, `grant_types`, `scope`, `client_name`, field names only), the authorize parameters (`redirect_uri` exact, `scope`, `resource` or not), and the token request's client authentication. Results go in `docs/decisions.md` ("G0 — the dry run's answers") and pin the constants. |
| **G1. Many clients** | behaviour unchanged | `oauth_clients.py`, the dispatch, the `client` column and the per-client index. All Claude and Grok tests pass unmodified; new tests show the Claude flow is byte-for-byte the same, metadata included apart from the two added fields. |
| **G2. Gemini** | `GEMINI_ACCESS_ENABLED=false` until G3 | Registration (or the manual client, per G0), secrets, non-rotating refresh, `/mcp/gemini`, `/gemini`, notices, `/revoke`, menu, retention, purge/export, debug view, `docs/gemini-connector.md`, the privacy lines. The probe is deleted. |
| **G3. Manual check** | then the flag stays on | Below. |

**G3's manual check:**
1. Add the custom app in gemini.google.com with the URL `https://<PUBLIC_URL>/mcp/gemini`, connect, and type the code into Telegram with `/gemini connect`.
2. Ask Gemini to read the journal with no window: it gets «Доступ закрыт…».
3. `/gemini`, Журнал, 1 h. Ask again: it works, and Telegram shows the notice.
4. In the same chat, ask Gemini to also search the web. Note whether it does both in one answer. That is the open question from the start.
5. Wait over an hour (an access-token refresh) and ask again: still connected.
6. `/revoke`: «Доступ закрыт…» on the next question.
7. Reconnect Claude in claude.ai: it still works, and its connection did not change Gemini's.
8. Open the Gemini app on the phone: the app is there and behaves the same.

---

## 10. Tests (required)

On top of the existing Claude and Grok suites, all unmodified:

- **Metadata:** the added fields; the Claude-visible document otherwise unchanged; every discovery path G0 pins answers 200.
- **Register:** each wrong `redirect_uri` (other host, `http`, a `-test` host if not pinned, extra query, trailing slash) refused with nothing stored; the caps; expiry of unused registrations; a secret returned once and only its hash stored.
- **Authorize:** a Gemini `client_id` with Claude's `redirect_uri` and the reverse are refused; a Gemini request with Claude's resource and the reverse are refused.
- **Approval:** `/claude connect` with a Gemini code fails and counts; `/gemini connect` with a Claude code the same; still no Telegram message from any web request.
- **Token:** a wrong or missing secret is `invalid_client`; `_post` and `_basic` each work only for the method registered; a Claude code presented with Gemini's client id fails.
- **Refresh:** Gemini's refresh returns the same refresh token and a new access token, needs the secret, works repeatedly, stops at the absolute expiry; Claude's still rotates and still detects reuse.
- **Connections:** a new Gemini connection revokes the old Gemini one and leaves Claude's alone, and the reverse; the per-client index refuses a second active one.
- **Endpoint:** each token works only on its own resource; no window → `isError`; `tools/list` has exactly the four read tools; the library and write tools are refused even if a window somehow named them.
- **Windows and `/revoke`:** three clients counted; Grok's text kept when only Grok was open.
- **Privacy:** over a full Gemini connect-and-read flow, no log record carries a token, code, secret, `state`, confirmation code, handle, cookie, client id or redirect URI (caplog); the debug views expose none of them.
- **Delete/export:** coverage tests include `oauth_client`.
- **Flag:** with `GEMINI_ACCESS_ENABLED` off, `/mcp/gemini` and `/oauth/register` are aiohttp's own 404 and Gemini's `client_id` is refused at authorize; Claude unaffected. With both flags off, every OAuth route is 404, as today.
- **Isolation:** §8's AST rules; `tests/test_web_search_isolation.py` unchanged and passing.

---

## 11. Verify before coding (G0), and report

1. **Availability (you):** the custom-apps option, your account type, and what the settings page is called.
2. **Discovery:** which `/.well-known` paths Gemini requests, in what order, and whether it starts from an unauthenticated `POST /mcp/gemini` and reads the 401's challenge.
3. **Registration:** whether Gemini proceeds with DCR when `registration_endpoint` is present; the request's field names, the `redirect_uris` values (logged as host plus a shape: length, charset, fixed or varying path), the auth method it asks for. And whether the form finishes with a manual client and no `registration_endpoint`.
4. **Authorize:** the exact parameter names; whether `resource` and `scope` are sent and their form.
5. **Token:** how the client authenticates, and whether Gemini ever presents one refresh token twice.
6. **Errors:** what Gemini shows for an `isError` result and for a 401 mid-chat.
7. **Privacy:** the current wording of the Gemini Apps Privacy Hub on activity, human review and retention.

If any answer contradicts this plan, stop and propose the smallest change, as C2 did.

---

## 12. Decisions for you

1. **DCR or a manual client.** DCR is recommended: nothing to copy by hand, and the C2 rules for it were already reviewed. A manual client is simpler code, if Gemini's form accepts it without a registration endpoint (G0.3).
2. **Non-rotating refresh for Gemini.** Recommended, because Google asks for it and a confidential client covers the main risk. The alternative is rotation with the 30 s grace, at the risk of Gemini losing the connection on a retried refresh.
3. **The human-review point (§6.4).** If that is a dealbreaker for dialogs in particular, `/gemini` can leave Диалоги out of its picker entirely, keeping memory, journal and state.
