"""Claude's read-only MCP endpoint: bearer tokens and windows (C2).

`POST /mcp/claude` is the same stateless JSON-RPC server as Grok's
(app/web/mcp_core.py); only the gate in front of it differs.

- **Authentication is the OAuth access token** from app/web/oauth.py,
  in the `Authorization: Bearer` header only -- never a URL. A missing,
  malformed, expired, revoked or foreign token, a token for another
  audience, or one whose connection is revoked, past its absolute
  lifetime or not the current one, all get the same 401 with the
  `WWW-Authenticate` challenge that sends claude.ai to the metadata.
  401 is reserved for token problems, as the MCP spec requires.
- **Reading needs a window.** A connected Claude sees every tool it
  may ever use in `tools/list` (clients cache tool lists), but a
  `tools/call` outside an open `/claude` window, or for a scope the
  window leaves out, is a tool result with `isError: true` and
  «Доступ закрыт. Открой его в Telegram: /claude» -- not a 403, which
  would send claude.ai into re-authorisation on every call.
- **Every read is announced** in Telegram: «Claude (подключение #3)
  прочитал: журнал (14)», on a window's first read and then at most
  every grants.NOTIFY_EVERY.
- Its own rate limiter, keyed by connection, apart from Grok's.
- **`search_library` (C3) needs no window.** It is gated by the
  connection's own standing switch, `library_read` -- `/claude library
  on|off` in Telegram (app/tg/claude.py) -- checked here and passed to
  the shared core as `Reader.library`, never through `grant.scopes`
  like the four scopes above. Off: «Библиотека закрыта...». On but
  notes off: «Заметки выключены...». See app/web/mcp_core.py's
  `_serve_search_library`.

Logs carry the connection id, the grant id, the tool and a count.
"""

from __future__ import annotations

import re

from aiohttp import web

from app.config import Settings
from app.core import access_windows, grants
from app.web import mcp_core, oauth, oauth_store

PATH = oauth.MCP_PATH
_BEARER_RE = re.compile(r"^Bearer ([A-Za-z0-9_-]{43})$")

CLOSED_TEXT = "Доступ закрыт. Открой его в Telegram: /claude"
NOTIFY_TEXT = "Claude (подключение #{connection}) прочитал: {{what}}. Закрыть: /revoke"
# Vault-org plan section 6.1: the vault's organisation (section 1), short.
# With mcp_core's CREATE_NOTE_RULES and UPDATE_NOTE_RULES, under 900
# characters (tests/test_vault_org_rules.py). Only `domain` and Videos are
# enforced (note_checks.py); the link counts are guidance.
VAULT_RULES_INSTRUCTIONS = (
    " Vault rules: a note under Library/ needs `domain`, one of philosophy, mind, technics,"
    " politics, art, religion; `domain2` is optional and one string, never a list (moc and"
    " catalog hubs and Vault Policy are exempt). Typed relations go in the properties author,"
    " extends, opposes, answers, as quoted wikilinks. Link 3-6 notes of the same cluster, each"
    " in a sentence saying why; at most 2 cross-domain links, under `## Мостики`; concepts never"
    " link up to a hub or a course part; no «Связи» footer. A concept note needs a second source"
    " or a central role; a person note needs a concept they author or a debate. Videos/ is raw"
    " material: read it, never write there."
)
# The Obsidian syntax a model gets wrong when it knows only Markdown. The
# whole of INSTRUCTIONS stays under 2,000 characters
# (tests/test_vault_org_rules.py): Claude Code cuts them at 2 KB.
OBSIDIAN_SYNTAX_INSTRUCTIONS = (
    " Obsidian syntax: a link finds a note by its file name, never by an alias, so write"
    " [[Note|other wording]], not [[alias]]. In a table escape the pipe, [[Note\\|wording]], and"
    " leave a blank line above the table. [[Note#Heading]] links a heading, [[Note#^id]] a"
    " paragraph that ends with ^id. Quote wikilinks in properties. A tag has no spaces and is"
    " never only digits. A callout starts with > [!note]."
)
INSTRUCTIONS = mcp_core.SERVER_INSTRUCTIONS + (
    " Read only what the user's current question needs; do not browse the rest."
    # The user's request: their knowledge library is consulted by
    # default, not on demand. Its tool description says how to search;
    # this says when. A closed library answers with a refusal naming
    # the Telegram command, which is not worth retrying in the same chat.
    " The user's knowledge library (search_library) is their reference shelf: whenever a"
    " question touches a concept, person, book, theory or topic it may cover, search it"
    " first and build on what it holds. If it answers that the library is closed, say so"
    " once and do not retry."
    + OBSIDIAN_SYNTAX_INSTRUCTIONS
    + VAULT_RULES_INSTRUCTIONS
)


def _unauthorized(settings: Settings) -> web.StreamResponse:
    return web.Response(status=401, headers={"WWW-Authenticate": oauth.challenge(settings)})


async def handle(request: web.Request) -> web.StreamResponse:
    settings: Settings = request.app["settings"]
    if not settings.CLAUDE_ACCESS_ENABLED:
        return web.HTTPNotFound()
    match = _BEARER_RE.match(request.headers.get("Authorization", ""))
    if match is None:
        return _unauthorized(settings)

    clock = request.app["clock"]
    async with request.app["sessionmaker"]() as session:
        connection = await oauth_store.authenticate_bearer(
            session, clock, match.group(1), oauth.resource(settings)
        )
        if connection is None:
            return _unauthorized(settings)
        window = await grants.find_open_window(session, clock, connection.id)
        # Access windows: the switch and its 14-day window, checked on
        # the minute here rather than left to the lapse job.
        library_read = access_windows.library_open(connection, clock)
        # Belt and suspenders (W2b): write can never be true while read
        # is false at the switch itself (app/web/oauth_store.py's
        # set_library/set_library_write), but this reader-level `and`
        # means a future bug there fails closed, not open.
        library_write = connection.library_write and library_read

    reader = mcp_core.Reader(
        listed=grants.SCOPES + (grants.LIBRARY_SCOPE, mcp_core.WRITE_SCOPE),
        grant=window,
        limit_key=connection.id,
        notice=NOTIFY_TEXT.format(connection=connection.id),
        refusal=mcp_core.Refusal(CLOSED_TEXT),
        instructions=INSTRUCTIONS,
        library=mcp_core.LibraryAccess(
            open=library_read, closed=mcp_core.Refusal(mcp_core.LIBRARY_CLOSED_TEXT)
        ),
        write=mcp_core.LibraryAccess(
            open=library_write, closed=mcp_core.Refusal(mcp_core.WRITE_CLOSED_TEXT)
        ),
        connection_id=connection.id,
        # Overridable so a test can hand the eight write tools a fake
        # vaultd (tests/claude_write_fake.py) without a real VaultClient
        # ever reaching the network; production never sets this key, so
        # the Reader's own default (VaultClient.from_settings) applies.
        vault_client_factory=request.app.get(
            "vault_client_factory", mcp_core.VaultClient.from_settings
        ),
    )
    return await mcp_core.serve(request, reader, request.app["claude_limiter"])


def register(app: web.Application, settings: Settings) -> None:
    app["claude_limiter"] = mcp_core.RateLimiter(settings.CLAUDE_MAX_CALLS_PER_MINUTE)
    app.router.add_route("*", PATH, handle)
