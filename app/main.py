"""Entry point. MODE=webhook|polling.

Webhook mode: aiohttp app with three routes (webhook, healthz, readyz);
worker tasks start on_startup and are cancelled on_cleanup; the engine
is disposed on_cleanup. We do not use aiogram's SimpleRequestHandler —
it feeds the dispatcher inline, which contradicts plan section 6.1's
"enqueue and return 200 fast".

Polling mode: same worker, app.tg.polling.run_polling() instead of the
web app. Dev only.

Both modes run app.startup.run_startup_tasks() first (user_state
upsert + persona_version sync, plan section 5), then register bot
commands, before the worker/transport starts.

The LLM provider (1c) is constructed once here and threaded through
build_dispatcher() -> build_router(), so every turn shares one
AsyncOpenAI client/connection pool, and closed on shutdown in both
modes -- an unclosed client leaks its underlying HTTP connections.

3a builds the one SystemClock here and threads it the same way
(phase-3 plan section 3). One instance, injected into the dispatcher
for the handler path and into the worker for the job path, so nothing
under app/core/ ever reads the wall clock for itself and a test can
substitute a FrozenClock at either entry point.

2a adds a second provider for background work (scene summaries now;
the extractor and the welfare classifier later). It runs the same model
as chat today, by decision, but is a separate LLMProvider because its
max_tokens and temperature differ and because compute_cost is
model-aware. Both share one AsyncOpenAI client, built here and closed
here: neither provider owns it (see app/llm/openrouter.py), so shutdown
closes the client directly rather than through either one.

Runtime model choice (docs/decisions.md) builds the one
`ModelResolver` (app/llm/models.py) here too, in main(), and installs
it before `build_providers` runs; it is loaded from
`llm_model_override` at startup (`_on_startup`, `_run_polling_mode`),
before the first update or job is handled. Every provider built from
then on -- the three below, the welfare shadow's decider, and the ones
the judge, the garden, the suggester and the in-bot trial build for
themselves -- resolves its model through it per request, so a switch in
⚙️ Настройки › 🧠 Модели reaches the next call with no rebuild.
Installed rather than passed because `build_providers(settings)` and
the builders under app/core/ keep their signatures (tests pin the
first; eval/run.py shares the others and must stay on env).
"""

from __future__ import annotations

# ruff: noqa: E402 -- the diagnostics below must run before the imports.

import faulthandler
import sys

# 6e deploy diagnostics: the process never logged anything in the
# Docker image, so start the stack-dump timer before any heavy import.
# If startup (imports included) has not finished within
# STARTUP_TRACE_AFTER_S, every thread's stack goes to stderr, repeating.
if __name__ == "__main__":  # `python -m app.main` only, never on import in tests
    print("app.main: importing", file=sys.stderr, flush=True)
    faulthandler.dump_traceback_later(90, repeat=True, file=sys.stderr)

import asyncio
import logging

import aiohttp
from aiogram import Bot, Dispatcher
from aiohttp import web

from app.config import Settings, check_runtime_settings, get_settings
from app.core.clock import Clock, SystemClock
from app.db.session import create_engine_and_sessionmaker, dispose_engine
from app.llm import anthropic_api, claude_sub
from app.llm import models as llm_models
from app.llm.catalog import ModelCatalog
from app.llm.openrouter import OpenRouterDecisionProvider, OpenRouterProvider, build_client
from app.llm.provider import DecisionProvider, LLMProvider
from app.log import setup_logging
from app.planner import auth as planner_auth
from app.planner.client import PlannerClient, build_planner_client
from app.startup import run_startup_tasks
from app.tg.planner import LINK_FAILED, LINKED_OK
from app.tg.polling import run_polling
from app.tg.router import build_router, register_commands
from app.tg.webhook import handle_webhook, healthz, readyz
from app.web import board_sync_trigger, mcp, mcp_claude, oauth, oauth_store
from app.web import code_access as code_access_web
from app.web import auth as web_auth
from app.web.hub import WebHub
from app.web.routes import setup_web
from app.web.sink import make_web_bot
from app.web.tail import start_tail, stop_tail
from app.worker import run_worker, stop_worker

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/telegram/webhook"


def build_providers(settings: Settings):
    """The chat, background and safety providers, and the client they share.

    Returns (provider, cheap_provider, safety_provider, client). The
    caller owns `client` and must close it on shutdown; calling close()
    on any of the three providers is a no-op, by design
    (app/llm/openrouter.py).

    Three rather than two since H2. The split is not about cost -- the
    safety model is cheaper than the one it replaced -- but about what
    each call is for. `provider` and `cheap_provider` produce prose; the
    safety provider produces strict JSON verdicts that decide whether
    the persona speaks at all, and it is the only one whose model was
    chosen for schema compliance instead of voice.

    Each is bound to its role (`persona`, `cheap`, `safety`) on the
    resolver main() installed, so its model is resolved per request;
    `model=` stays the env setting, the default the resolver falls back
    to. With no resolver installed (a test calling this directly) the
    bindings are empty and the providers are pinned to env, as before.
    """
    client = build_client(settings.OPENROUTER_API_KEY)
    provider = OpenRouterProvider(
        api_key=settings.OPENROUTER_API_KEY,
        model=settings.LLM_MODEL,
        max_tokens=settings.LLM_MAX_TOKENS,
        temperature=settings.LLM_TEMPERATURE,
        data_collection=settings.LLM_DATA_COLLECTION,
        client=client,
        **llm_models.resolver_kwargs("persona"),
        # No structured_outputs here on purpose: no main-model call ever
        # passes a json_schema, so the constructor default is unreachable
        # rather than merely unset. Said out loud because H2 exists
        # partly to remove assumptions that were only ever implicit.
    )
    cheap_provider = OpenRouterProvider(
        api_key=settings.OPENROUTER_API_KEY,
        model=settings.LLM_MODEL_CHEAP,
        max_tokens=settings.LLM_CHEAP_MAX_TOKENS,
        temperature=settings.LLM_CHEAP_TEMPERATURE,
        data_collection=settings.LLM_DATA_COLLECTION,
        client=client,
        structured_outputs=settings.LLM_STRUCTURED_OUTPUTS,
        **llm_models.resolver_kwargs("cheap"),
    )
    safety_provider = OpenRouterProvider(
        api_key=settings.OPENROUTER_API_KEY,
        model=settings.LLM_MODEL_SAFETY,
        max_tokens=settings.LLM_SAFETY_MAX_TOKENS,
        temperature=settings.LLM_SAFETY_TEMPERATURE,
        data_collection=settings.LLM_DATA_COLLECTION,
        client=client,
        structured_outputs=settings.LLM_STRUCTURED_OUTPUTS,
        **llm_models.resolver_kwargs("safety"),
    )
    return provider, cheap_provider, safety_provider, client


def install_claude_sub(settings: Settings, sessionmaker, clock: Clock) -> bool:
    """Connect the Claude subscription route (app/llm/claude_sub.py) when
    CLAUDE_SUB_ENABLED and the token are set and the CLI starts through
    its wrapper (`probe`). Every provider reads the registry at request
    time, the worker's included (it runs in this process), so a role
    pointed at `claude-sub/...` reaches the subscription from its next
    call. Off, or with a CLI that does not start, the route stays
    uninstalled and such a call fails with `claude_sub_off`: nothing
    falls back. Returns whether it was installed."""
    if not (settings.CLAUDE_SUB_ENABLED and settings.CLAUDE_CODE_OAUTH_TOKEN):
        return False
    if not claude_sub.probe():
        return False
    claude_sub.install(
        claude_sub.ClaudeSubBackend(
            settings.CLAUDE_CODE_OAUTH_TOKEN,
            limits=claude_sub.LimitStore(sessionmaker, settings, clock),
            timeout_s=settings.CLAUDE_SUB_TIMEOUT_S,
            search_turns=settings.CLAUDE_SUB_SEARCH_TURNS,
        )
    )
    logger.info("startup step", extra={"event": "claude_sub_installed"})
    return True


async def _close_claude_sub() -> None:
    backend = claude_sub.installed()
    if backend is not None:
        await backend.close()
        claude_sub.install(None)


def build_welfare_decider(settings: Settings, client) -> OpenRouterDecisionProvider | None:
    """The welfare shadow's decision model, on the shared client.

    With a resolver installed (production: main() installs one first)
    it is always built, bound to the `welfare_shadow` role, even when
    WELFARE_SHADOW_MODEL is empty: 🫀 Welfare-тень can turn the shadow
    on from the menu, and «выкл» can turn it off, at any time, so
    whether it runs is decided per turn -- app/core/welfare_shadow.py's
    `active()` reads the decider's `enabled`, and an off shadow makes no
    call and writes no row, exactly as an absent one.

    With none installed nothing could ever turn it on, so it stays None
    (no call, no row) unless WELFARE_SHADOW_MODEL is set, as before.
    """
    binding = llm_models.resolver_kwargs("welfare_shadow")
    if not binding and not settings.WELFARE_SHADOW_MODEL:
        return None
    return OpenRouterDecisionProvider(
        model=settings.WELFARE_SHADOW_MODEL,
        data_collection=settings.LLM_DATA_COLLECTION,
        client=client,
        **binding,
    )


def build_dispatcher(
    sessionmaker,
    settings: Settings,
    provider: LLMProvider,
    safety_provider: LLMProvider | None = None,
    clock: Clock | None = None,
    hub: WebHub | None = None,
    code_store: web_auth.CodeStore | None = None,
    claude_pending: oauth_store.PendingStore | None = None,
    welfare_decider: DecisionProvider | None = None,
    model_catalog: ModelCatalog | None = None,
) -> Dispatcher:
    """`hub` and `code_store` (web-chat plan track 2) default to None so
    every caller and test predating the web UI keeps its shorter call;
    both are only passed when WEB_UI_ENABLED, and both thread through to
    build_router()'s `/weblogout` handler -- the one command that needs
    to reach them from inside the ordinary Telegram-side dispatcher.

    `model_catalog` (runtime model choice) is what ⚙️ Настройки › 🧠
    Модели checks a model against; None, as for every caller predating
    it, means no OpenRouter lookup at all (build_router's docstring).
    """
    dp = Dispatcher()
    dp.include_router(
        build_router(
            sessionmaker,
            settings,
            provider,
            safety_provider,
            clock or SystemClock(),
            hub,
            code_store,
            claude_pending,
            welfare_decider,
            model_catalog,
        )
    )
    return dp


def build_planner(settings: Settings) -> tuple[PlannerClient, aiohttp.ClientSession] | tuple[None, None]:
    """The PlannerClient and the aiohttp session it borrows requests from.

    (None, None) when PLANNER_ENABLED is off -- nothing under
    app/planner/ is ever reached in that case (app/core/scheduler.py's
    maybe_enqueue_planner_sync never enqueues, and app/worker.py's
    dispatch for PLANNER_SYNC is unreachable with no job to claim), so
    there is nothing worth holding an idle connection pool open for.

    The caller owns the aiohttp.ClientSession and must close it on
    shutdown, exactly as it owns and closes the LLM client (see
    build_providers above) -- PlannerClient.close() is a no-op by the
    same design.
    """
    if not settings.PLANNER_ENABLED:
        return None, None
    http = aiohttp.ClientSession()
    return build_planner_client(settings, http), http


async def handle_planner_oauth_callback(request: web.Request) -> web.Response:
    """`GET /planner/oauth/callback` -- the browser lands here after consent.

    Plain text, never JSON or HTML: this is a one-shot page a human
    reads once in a browser tab and then closes, not an API response.
    """
    settings: Settings = request.app["settings"]
    if not settings.PLANNER_ENABLED:
        return web.Response(status=404, text="not found")

    error = request.query.get("error")
    if error:
        return web.Response(status=400, text=f"planner denied: {error}")

    code = request.query.get("code")
    state = request.query.get("state")
    if not code or not state:
        return web.Response(status=400, text="missing code or state")

    sessionmaker = request.app["sessionmaker"]
    clock: Clock = request.app["clock"]
    async with sessionmaker() as session:
        try:
            await planner_auth.complete_link(session, settings, clock, code=code, state=state)
        except planner_auth.PlannerAuthError as exc:
            return web.Response(status=400, text=LINK_FAILED.format(reason=str(exc)))

    return web.Response(status=200, text=LINKED_OK)


async def _load_model_overrides() -> None:
    """Fill the installed resolver's cache from `llm_model_override`
    (app/llm/models.py), after migrations and before the worker or the
    webhook can handle anything. Until it runs every role resolves to
    env, which is also what an empty table means; with no resolver
    installed (a test driving startup directly) there is nothing to load.
    """
    resolver = llm_models.installed()
    if resolver is not None:
        logger.info("startup step", extra={"event": "load_model_overrides"})
        await resolver.load()


async def _on_startup(app: web.Application) -> None:
    settings: Settings = app["settings"]
    bot: Bot = app["bot"]
    sessionmaker = app["sessionmaker"]

    # Migrations already ran (the Railway start command is
    # `alembic upgrade head && python -m app.main`); this is the
    # "then upsert user_state... then persona_version" step that
    # follows, per plan section 5's last line.
    logger.info("startup step", extra={"event": "startup_tasks"})
    async with sessionmaker() as session:
        await run_startup_tasks(session, settings)
    await _load_model_overrides()

    # build_planner() must run inside a running event loop: aiohttp
    # 3.14's ClientSession() calls asyncio.get_running_loop() in its
    # constructor. main() is synchronous, so the session is built here
    # instead, once on_startup is actually running on the loop.
    planner_client, planner_http = build_planner(settings)
    app["planner_client"] = planner_client
    app["planner_http"] = planner_http

    logger.info("startup step", extra={"event": "set_webhook"})
    await bot.set_webhook(
        url=settings.PUBLIC_URL.rstrip("/") + WEBHOOK_PATH,
        secret_token=settings.TELEGRAM_SECRET_TOKEN,
        allowed_updates=["message", "callback_query"],
    )
    logger.info("startup step", extra={"event": "register_commands"})
    await register_commands(
        bot,
        web_ui_enabled=settings.WEB_UI_ENABLED,
        miniapp_url=settings.PUBLIC_URL.rstrip("/") + "/app" if settings.MINIAPP_ENABLED else None,
    )

    # Web-chat plan track 2: started only when WEB_UI_ENABLED, after the
    # worker knows about web_bot but before anything can race it -- the
    # tail task's cursor is read at start_tail() time (app/web/tail.py),
    # so it must not start before build_webhook_app has already wired
    # everything else into `app`.
    web_bot = app.get("web_bot")
    if web_bot is not None:
        app["web_tail_task"] = await start_tail(sessionmaker, app["web_hub"])

    logger.info("startup step", extra={"event": "run_worker"})
    app["worker_tasks"] = await run_worker(
        sessionmaker,
        app["dp"],
        bot,
        settings,
        app["cheap_provider"],
        app["clock"],
        app["provider"],
        app["safety_provider"],
        web_bot,
        app["planner_client"],
    )
    faulthandler.cancel_dump_traceback_later()
    logger.info("startup complete", extra={"event": "startup"})


async def _on_cleanup(app: web.Application) -> None:
    await stop_worker(app["worker_tasks"])
    web_tail_task = app.get("web_tail_task")
    if web_tail_task is not None:
        await stop_tail(web_tail_task)
    web_bot = app.get("web_bot")
    if web_bot is not None:
        # WebSinkSession.close() is a no-op (it never opens a real HTTP
        # connection), but this Bot is a resource app/main.py created
        # and owns, exactly like the real one two lines below -- an
        # unclosed session is an unclosed session regardless of what its
        # close() actually does.
        await web_bot.session.close()
    await app["llm_client"].close()
    backend = anthropic_api.installed()
    if backend is not None:
        await backend.close()
    await _close_claude_sub()
    if app["planner_http"] is not None:
        await app["planner_http"].close()
    await dispose_engine(app["engine"])
    await app["bot"].session.close()
    logger.info("cleanup complete", extra={"event": "cleanup"})


def build_webhook_app(
    settings: Settings,
    bot: Bot,
    dp: Dispatcher,
    sessionmaker,
    engine,
    provider: LLMProvider,
    cheap_provider: LLMProvider,
    safety_provider: LLMProvider,
    llm_client,
    clock: Clock,
    hub: WebHub | None = None,
    code_store: web_auth.CodeStore | None = None,
    planner_client: PlannerClient | None = None,
    planner_http: aiohttp.ClientSession | None = None,
    claude_pending: oauth_store.PendingStore | None = None,
    model_catalog: ModelCatalog | None = None,
) -> web.Application:
    """`hub` (web-chat plan track 2) is passed in, not built here, so the
    same WebHub instance `main()` handed to `build_dispatcher()` (for
    `/weblogout`) is the one `setup_web()` wires SSE subscribers into --
    two hubs would mean `/weblogout` could close streams `GET /api/events`
    never subscribed to. Non-None here is exactly the WEB_UI_ENABLED
    signal: main() only ever constructs and passes one when it is set,
    so this function needs no separate settings check of its own to
    decide whether to call setup_web(). `code_store` gets the same
    share-one-instance treatment for the same reason: /weblogout's
    kill switch (app/tg/router.py) must invalidate the very CodeStore
    POST /api/auth/passphrase issues codes into, not a second, empty one.
    `claude_pending` is shared the same way: `/claude connect` in
    Telegram must match codes in the very store /oauth/authorize fills,
    and /delete must empty it.
    """
    app = web.Application()
    app["settings"] = settings
    app["bot"] = bot
    app["dp"] = dp
    app["sessionmaker"] = sessionmaker
    app["engine"] = engine
    app["provider"] = provider
    app["cheap_provider"] = cheap_provider
    app["safety_provider"] = safety_provider
    app["llm_client"] = llm_client
    # The Mini App's model editor (app/web/miniapp_api.py) checks picks
    # against the very catalog the chat menu uses, when main() passes it.
    app["model_catalog"] = (
        model_catalog if model_catalog is not None else ModelCatalog(llm_client, settings)
    )
    app["clock"] = clock
    app["planner_client"] = planner_client
    app["planner_http"] = planner_http

    app.router.add_post(WEBHOOK_PATH, handle_webhook)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/readyz", readyz)
    # Claude access (docs/claude-connector.md), before Grok's
    # /mcp/{token}, which would otherwise match /mcp/claude. Off, none
    # of these routes exist: aiohttp's own 404.
    if settings.CLAUDE_ACCESS_ENABLED:
        # `is not None`, never `or`: an empty PendingStore has len() 0,
        # and `or` once silently gave /oauth/authorize a second store
        # that /claude connect never saw (docs/decisions.md).
        pending = claude_pending if claude_pending is not None else oauth_store.PendingStore(clock)
        oauth.register(app, settings, pending)
        mcp_claude.register(app, settings)
    if settings.GROK_ACCESS_ENABLED:
        mcp.register(app, settings)
    # CW1 (anchor-code-window-plan.md section 4.4): Claude Code's code
    # window. Off, /code/v1/* does not exist: aiohttp's own 404.
    if settings.CODE_ACCESS_ENABLED:
        code_access_web.register(app, settings)

    # P2: registered unconditionally, like the planner's own /api/mcp
    # route mirrors -- the handler itself 404s when PLANNER_ENABLED is
    # off, rather than the route's existence leaking the setting.
    app.router.add_get("/planner/oauth/callback", handle_planner_oauth_callback)
    # The planner's "Sync with Obsidian" button: registered the same way,
    # 404s itself unless board sync, the planner link and the anon key
    # are all there (app/web/board_sync_trigger.py).
    board_sync_trigger.register(app)

    if hub is not None:
        web_bot = make_web_bot(settings.TELEGRAM_BOT_TOKEN, hub)
        app["web_hub"] = hub
        app["web_bot"] = web_bot
        setup_web(app, hub=hub, web_bot=web_bot, code_store=code_store)
        # A live SSE stream (GET /api/events) otherwise holds up
        # AppRunner.cleanup's server.shutdown(...) for the full 60s
        # shutdown_timeout on every deploy: hub.close_all() sends every
        # open stream its poison pill up front, so routes.events' own
        # loop ends on its next iteration instead of needing to be
        # force-cancelled (a low-severity finding: "No on_shutdown hook
        # closes the hub"). on_shutdown runs before on_cleanup, so this
        # fires well before _on_cleanup below tears down the worker/bots.
        app.on_shutdown.append(_on_web_shutdown)

    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    return app


async def _on_web_shutdown(app: web.Application) -> None:
    app["web_hub"].close_all()


async def _run_polling_mode(
    settings: Settings,
    bot: Bot,
    dp: Dispatcher,
    sessionmaker,
    engine,
    cheap_provider: LLMProvider,
    safety_provider: LLMProvider,
    llm_client,
    clock: Clock,
    provider: LLMProvider | None = None,
) -> None:
    async with sessionmaker() as session:
        await run_startup_tasks(session, settings)
    await _load_model_overrides()

    # See _on_startup: built here, inside the running loop, not in
    # main() before asyncio.run() starts it.
    planner_client, planner_http = build_planner(settings)

    await bot.delete_webhook(drop_pending_updates=False)
    await register_commands(bot)
    worker_tasks = await run_worker(
        sessionmaker, dp, bot, settings, cheap_provider, clock, provider, safety_provider,
        planner_client=planner_client,
    )
    faulthandler.cancel_dump_traceback_later()
    try:
        # Polling mode serves no HTTP (plan/AGENTS: dev only), so
        # /planner_link's callback has nowhere to land here -- linking
        # is a webhook-mode-only flow, same as PUBLIC_URL itself.
        await run_polling(bot, sessionmaker, settings)
    finally:
        await stop_worker(worker_tasks)
        if planner_http is not None:
            await planner_http.close()
        await llm_client.close()
        await _close_claude_sub()
        await dispose_engine(engine)
        await bot.session.close()


# If startup has not finished by then, dump every thread's stack to
# stderr (and keep dumping) so a hang is visible in the deploy log
# instead of a silent healthcheck timeout. Cancelled in _on_startup.
STARTUP_TRACE_AFTER_S = 90


def main() -> None:
    # stderr, unbuffered, before anything that could hang: proves the
    # process got past `alembic upgrade head &&` in the start command.
    print("app.main: imports done, starting", file=sys.stderr, flush=True)
    faulthandler.enable(file=sys.stderr)
    settings = get_settings()
    setup_logging(settings.LOG_LEVEL)
    # Before anything is constructed: Bot() and the LLM client both
    # reject an empty credential, and dying here kills the healthcheck.
    check_runtime_settings(settings)

    engine, sessionmaker = create_engine_and_sessionmaker(settings.DATABASE_URL)
    bot = Bot(token=settings.TELEGRAM_BOT_TOKEN)
    # Runtime model choice: installed before any provider is built, so
    # each one binds to it; loaded once the event loop runs
    # (_load_model_overrides). Constructing it touches no database.
    llm_models.install(llm_models.ModelResolver(settings, sessionmaker))
    # The Anthropic route (app/llm/anthropic_api.py): connected only with
    # a key. Every provider reads it at request time, so a role switched
    # to `anthropic-api/...` reaches Anthropic from its next call.
    if settings.ANTHROPIC_API_KEY:
        anthropic_api.install(anthropic_api.AnthropicBackend(settings.ANTHROPIC_API_KEY))
    provider, cheap_provider, safety_provider, llm_client = build_providers(settings)
    clock = SystemClock()
    install_claude_sub(settings, sessionmaker, clock)
    # Web-chat plan track 2: one WebHub per process, built here (never
    # inside build_webhook_app) so build_dispatcher()'s /weblogout
    # handler and build_webhook_app()'s setup_web() share the exact same
    # instance -- see build_webhook_app's docstring. None when disabled,
    # which is the single signal both functions key off of.
    hub = WebHub() if settings.WEB_UI_ENABLED else None
    # Built alongside `hub`, for the same reason: build_dispatcher()'s
    # /weblogout handler and build_webhook_app()'s setup_web() must
    # share this exact CodeStore instance, not one each (see
    # build_webhook_app's docstring).
    code_store = web_auth.CodeStore() if settings.WEB_UI_ENABLED else None
    # Claude access: one PendingStore, shared by /oauth/authorize (which
    # fills it) and /claude connect and /delete (which match and empty it).
    claude_pending = oauth_store.PendingStore(clock) if settings.CLAUDE_ACCESS_ENABLED else None
    # On the chat providers' own client: same key, same pool. One
    # instance for the chat menu and the Mini App, so both share a cache.
    model_catalog = ModelCatalog(llm_client, settings)
    dp = build_dispatcher(
        sessionmaker, settings, provider, safety_provider, clock, hub, code_store,
        claude_pending=claude_pending,
        welfare_decider=build_welfare_decider(settings, llm_client),
        model_catalog=model_catalog,
    )
    # planner_client/planner_http are NOT built here: see _on_startup
    # and _run_polling_mode, which build them once the event loop is
    # actually running.

    if settings.MODE == "webhook":
        app = build_webhook_app(
            settings,
            bot,
            dp,
            sessionmaker,
            engine,
            provider,
            cheap_provider,
            safety_provider,
            llm_client,
            clock,
            hub,
            code_store,
            claude_pending=claude_pending,
            model_catalog=model_catalog,
        )
        # access_log=None: the default access log prints the request
        # path and query: /mcp/{token} carries a credential in its path,
        # and /oauth/authorize's query carries `state`.
        web.run_app(app, host="0.0.0.0", port=settings.PORT, access_log=None)
    else:
        asyncio.run(
            _run_polling_mode(
                settings,
                bot,
                dp,
                sessionmaker,
                engine,
                cheap_provider,
                safety_provider,
                llm_client,
                clock,
                provider,
            )
        )


if __name__ == "__main__":
    main()
