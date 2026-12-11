"""No call site may ask the provider for a web search by accident.

`/search` reached the tree with milestone 1f without a plan behind it, and
it defaulted *on* -- it was the one path in this bot that sent the user's
words to a third party (Exa, via OpenRouter's `web` plugin). Milestone 4a
removed the command, the setting and the plumbing entirely.

That removal does not retire this file: the property that matters was
never "the current five call sites pass False", it is that **no call
site can pass a truthy `web_search=` at all**, now or after a future
milestone adds one back deliberately (milestone 4c's research search
module). So this file keeps guarding it structurally:

- **`_web_search_true_sites`**: an AST walk over all of `app/` finds
  every call that passes a truthy `web_search=`, and asserts the list is
  empty. A new module that reintroduces the parameter without updating
  `ALLOWED_SITES` fails here immediately. One shape is not an origin:
  a pass-through, `web_search=web_search` inside a function whose own
  `web_search` parameter defaults to off -- the provider seam handing a
  caller's request on to the backend that serves it (the Claude
  subscription route, app/llm/claude_sub.py).
- **`_web_search_defaults`**: asserts that any function which still
  declares a `web_search` parameter defaults it to `False`. Vacuously
  true today (no function declares it), but it is cheap insurance for
  whatever declares it next.

The wire itself -- that an ordinary call sends no `plugins`, no `tools`,
no `tool_choice` and no `functions` -- is pinned in
tests/test_openrouter.py. This file covers everything above that seam.

Modelled on tests/test_core_clock_discipline.py, the repo's convention for
a rule that must outlive the people who read the plan.
"""

from __future__ import annotations

import ast
import pathlib

APP = pathlib.Path("app")

# **Exactly one sanctioned call site, and it must never gain another.**
# A second one would be a second place where the user's words leave for
# a third party, and the whole point of the research loop is that there
# is one, behind a quota, discarding everything but the URLs.
#
# 4a emptied this tuple when /search was deleted; 4c adds the entry the
# phase-4 plan section 12 names.
ALLOWED_SITES: tuple[tuple[str, str], ...] = (
    ("app/research/search.py", "find_sites"),
    ("app/research/search.py", "find_urls"),
)

# Request-shaping keys that would hand the model a capability. They may be
# built in exactly one module -- the provider that owns the wire format.
TOOL_KEYS = ("plugins", "tools", "tool_choice", "functions")
# The providers that own a wire format: OpenRouter's, and the Claude
# subscription's (the CLI's options, app/llm/claude_sub.py).
TOOL_KEY_OWNER = (pathlib.Path("app/llm/openrouter.py"), pathlib.Path("app/llm/claude_sub.py"))
CLAUDE_SUB = pathlib.Path("app/llm/claude_sub.py")
# The MCP server core *serves* a `tools` list to an outside client (its
# protocol's own word for it); it never builds a request to a model.
# Only that one key is exempt there. C1 moved it out of app/web/mcp.py,
# which now holds Grok's authentication only.
MCP_SERVER = pathlib.Path("app/web/mcp_core.py")


# --- structural: who passes web_search=True -----------------------------


def _enclosing_def(tree: ast.AST, node: ast.AST):
    """The innermost def containing `node`, or None."""
    best = None
    best_start = -1
    for candidate in ast.walk(tree):
        if not isinstance(candidate, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        end = getattr(candidate, "end_lineno", candidate.lineno)
        if candidate.lineno <= node.lineno <= end and candidate.lineno > best_start:
            best, best_start = candidate, candidate.lineno
    return best


def _enclosing_function(tree: ast.AST, node: ast.AST) -> str:
    """Name of the innermost def containing `node`, or "<module>"."""
    best = _enclosing_def(tree, node)
    return "<module>" if best is None else best.name


def _declares_off(function) -> bool:
    """`function` has a `web_search` parameter that defaults to off."""
    if function is None:
        return False
    args = function.args
    pairs = list(zip(args.args[len(args.args) - len(args.defaults):], args.defaults))
    pairs += [(a, d) for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is not None]
    return any(
        arg.arg == "web_search"
        and isinstance(default, ast.Constant)
        and default.value in (False, None)
        for arg, default in pairs
    )


def _web_search_true_sites(path: pathlib.Path) -> list[tuple[str, str, int]]:
    """Every call in `path` that could originate a `web_search=True`.

    Returns (file, enclosing function, line). Two shapes are not an
    origin and are skipped: an explicit `web_search=False`, which is the
    thing we want, and a pass-through -- `web_search=web_search` inside a
    function whose own `web_search` defaults to off, which only hands on
    what its caller asked for (that caller is the origin, and is found
    where it is). Anything else -- a different variable, an expression,
    a truthy literal -- is reported, because it cannot be proved False
    from here.
    """
    tree = ast.parse(path.read_text())
    found: list[tuple[str, str, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if keyword.arg != "web_search":
                continue
            value = keyword.value
            if isinstance(value, ast.Constant) and not value.value:
                continue
            if (
                isinstance(value, ast.Name)
                and value.id == "web_search"
                and _declares_off(_enclosing_def(tree, node))
            ):
                continue
            found.append((str(path), _enclosing_function(tree, node), node.lineno))
    return found


def _web_search_defaults(
    path: pathlib.Path, *, _accept_all: bool = False
) -> list[tuple[str, str, int]]:
    """Every function in `path` whose `web_search` parameter is not off.

    A missing default counts as a violation too: a required parameter
    cannot be forgotten at a call site, but it also cannot be audited by
    the walk above, so the rule is simply "declare it off".

    `_accept_all` reports every declaration instead of only the bad
    ones, which is how the guard-the-guard test checks that there is
    something here to audit at all.
    """
    tree = ast.parse(path.read_text())
    found: list[tuple[str, str, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        args = node.args
        pairs = list(zip(args.args[len(args.args) - len(args.defaults):], args.defaults))
        pairs += [(a, d) for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is not None]
        declared = {a.arg for a in args.args + args.kwonlyargs}
        defaulted = {a.arg for a, _ in pairs}
        if "web_search" in declared and "web_search" not in defaulted:
            found.append((str(path), node.name, node.lineno))
            continue
        for arg, default in pairs:
            if arg.arg != "web_search":
                continue
            # False for the old boolean spelling, None for 4c's
            # `WebSearch | None`. Both mean "off unless asked"; nothing
            # else does.
            if _accept_all or not (
                isinstance(default, ast.Constant) and default.value in (False, None)
            ):
                found.append((str(path), node.name, node.lineno))
    return found


def _app_modules() -> list[pathlib.Path]:
    return sorted(APP.rglob("*.py"))


def test_there_are_app_modules_to_check():
    """Guards the guard: a glob matching nothing makes the rest vacuous."""
    modules = _app_modules()
    assert len(modules) > 15
    names = {str(p) for p in modules}
    assert "app/tg/router.py" in names
    assert "app/core/turn.py" in names
    assert "app/core/outbound_send.py" in names
    assert "app/worker.py" in names


def test_no_call_site_asks_for_a_web_search():
    sites = [site for path in _app_modules() for site in _web_search_true_sites(path)]
    assert [(f, fn) for f, fn, _ in sites] == list(ALLOWED_SITES), (
        "web_search=True has no sanctioned call site today (4a). Found:\n  "
        + "\n  ".join(f"{f}:{line} in {fn}()" for f, fn, line in sites)
    )


def test_every_web_search_parameter_defaults_to_off():
    """A `web_search` parameter must be off unless a caller asks.

    Live since 4c: the provider Protocol and OpenRouterProvider both
    declare `web_search: WebSearch | None = None`. A required parameter,
    or one defaulting to anything else, would make searching the
    behaviour a caller has to opt *out* of.
    """
    offenders = [site for path in _app_modules() for site in _web_search_defaults(path)]
    assert offenders == [], (
        "a web_search parameter must default to False or None:\n  "
        + "\n  ".join(f"{f}:{line} in {fn}()" for f, fn, line in offenders)
    )


def test_the_provider_seam_actually_declares_the_parameter():
    """Guards the guard above, which would pass just as happily on a
    codebase where nothing can search at all."""
    declared = {
        fn
        for path in _app_modules()
        for _, fn, _ in _web_search_defaults(path, _accept_all=True)
    }
    assert "complete" in declared


def test_the_default_detector_actually_detects(tmp_path):
    sample = tmp_path / "defaults.py"
    sample.write_text(
        "def good(a, *, web_search: bool = False): ...\n"
        "def also_good(a, *, web_search=None): ...\n"
        "def bad_true(a, *, web_search: bool = True): ...\n"
        "def bad_required(a, *, web_search: bool): ...\n"
        "def unrelated(a, *, other=True): ...\n"
    )
    assert [fn for _, fn, _ in _web_search_defaults(sample)] == ["bad_true", "bad_required"]


def test_the_detector_actually_detects(tmp_path):
    """A guard that cannot fail is not a guard."""
    sample = tmp_path / "offender.py"
    sample.write_text(
        "async def innocent():\n"
        "    await p.complete(m, conversation_id='a')\n"
        "async def explicit_false():\n"
        "    await p.complete(m, conversation_id='a', web_search=False)\n"
        "async def offender():\n"
        "    await p.complete(m, conversation_id='a', web_search=True)\n"
        "async def sneaky(flag):\n"
        "    await p.complete(m, conversation_id='a', web_search=flag)\n"
        "async def passes_on(m, *, web_search=None):\n"
        "    await p.complete(m, conversation_id='a', web_search=web_search)\n"
        "async def passes_on_a_global(m):\n"
        "    await p.complete(m, conversation_id='a', web_search=web_search)\n"
        "async def passes_on_but_on(m, *, web_search=True):\n"
        "    await p.complete(m, conversation_id='a', web_search=web_search)\n"
    )
    found = _web_search_true_sites(sample)
    functions = [fn for _, fn, _ in found]
    assert functions == ["offender", "sneaky", "passes_on_a_global", "passes_on_but_on"], found


def test_no_module_outside_the_provider_builds_a_tool_request():
    """`plugins`/`tools` are wire-format concerns. If they appear in
    app/core/ or app/tg/, some caller is shaping a request behind the
    provider's back."""
    offenders: list[str] = []
    for path in _app_modules():
        if path in TOOL_KEY_OWNER:
            continue
        source = path.read_text()
        for key in TOOL_KEYS:
            if path == MCP_SERVER and key == "tools":
                continue
            if f'"{key}"' in source or f"'{key}'" in source:
                offenders.append(f"{path}: {key}")
    assert offenders == [], (
        f"only {', '.join(map(str, TOOL_KEY_OWNER))} may build a tool/plugin request:\n  "
        + "\n  ".join(offenders)
    )


# --- the Claude subscription route: its search tool only when asked ----------


def _off_guarded(parents: dict, node: ast.AST) -> bool:
    """`node` sits under a test that includes `web_search is not None`
    (an `if`, a conditional expression, or the left of an `and`)."""

    def is_guard(test: ast.AST) -> bool:
        return any(
            isinstance(part, ast.Compare)
            and isinstance(part.left, ast.Name)
            and part.left.id == "web_search"
            and len(part.ops) == 1
            and isinstance(part.ops[0], ast.IsNot)
            and isinstance(part.comparators[0], ast.Constant)
            and part.comparators[0].value is None
            for part in ast.walk(test)
        )

    child, parent = node, parents.get(node)
    while parent is not None:
        if isinstance(parent, (ast.If, ast.IfExp)) and child is not parent.test and is_guard(parent.test):
            return True
        if isinstance(parent, ast.BoolOp) and isinstance(parent.op, ast.And):
            index = parent.values.index(child) if child in parent.values else -1
            if any(is_guard(value) for value in parent.values[:index]):
                return True
        child, parent = parent, parents.get(parent)
    return False


def test_the_subscription_route_searches_only_when_asked():
    """app/llm/claude_sub.py names the CLI's search tool once
    (`SEARCH_TOOL`), and every place that hands it to the CLI -- the
    call's tool list and the permission callback's allow -- is behind
    `web_search is not None`. The message collector only *reads* search
    results (and only on a searched call); it grants nothing."""
    source = CLAUDE_SUB.read_text()
    tree = ast.parse(source)
    assert source.count('"WebSearch"') == 1, "the search tool is named once, as SEARCH_TOOL"
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    collector = next(
        node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and node.name == "_Collector"
    )
    inside_collector = set(ast.walk(collector))
    uses = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id == "SEARCH_TOOL" and isinstance(node.ctx, ast.Load)
    ]
    assert len(uses) >= 2, "the guard below must have something to check"
    unguarded = [
        node.lineno
        for node in uses
        if node not in inside_collector and not _off_guarded(parents, node)
    ]
    assert unguarded == [], f"SEARCH_TOOL used without `web_search is not None` at {unguarded}"
