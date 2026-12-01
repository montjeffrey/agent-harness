"""PostToolUse hook (matcher `Grep`): when the agent Greps for a symbol, add
the graph's answer beside the Grep result.

Telling an agent the graph tools exist was measured not to be enough: in the
SWE-bench pilot (2026-11-02) agents with the tools preloaded and documented
still made no graph calls, and located code with Grep. So the hint arrives
where the decision is made -- right after a Grep for `class QuerySet`,
`def _filter_or_exclude` or a bare `QuerySet` -- and it carries what that Grep
could not give:

    graph: `_filter_or_exclude` (django/db/models/query.py:L952) is called
    from django/db/models/query.py:L942, ...:L950, ...:L986. ...

The call sites lead because the definition is what the Grep already found:
replaying the pilot's own Greps showed agents searching `def X` with context
lines, which returns the definition's location and body in one call. Who
calls X across files is the question Grep answers badly and the graph well.

Claude Code adds a PostToolUse hook's `additionalContext` alongside the tool
result. The Grep itself is never blocked or altered.

Bounded on purpose:

- Only identifier-shaped patterns (`X`, `class X`, `def X`, `Class.method`),
  or an alternation of them (`def a|def b|ordering`), whose branches are
  tried in order for the first one the graph can answer -- in the pilot most
  symbol Greps were alternations. Any other regex, a string literal or an
  error message is Grep's job and gets no hint.
- Only a definition the graph names exactly. A name the graph merely
  contains somewhere earns silence, not a guess.
- At most MAX_HINTS hints per session -- by the third the agent has seen
  the point -- charged only when a hint is delivered, so Greps the graph has
  nothing to add to (an attribute, a method only ever called on an instance)
  do not use the budget up. A symbol already looked up is not looked up again,
  and MAX_LOADS bounds the graph parses (about a second each on a large
  repository); past either, a Grep costs one small state-file read.

Fails open, always: any error exits 0 with no output, because a hint must
never get in the way of a search.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

MAX_HINTS = 3
MAX_LOADS = 8
MAX_LOCATIONS = 3
MAX_CALL_SITES = 3
MIN_NAME = 4  # shorter names (`get`, `id`) define something in every module

_DEF = re.compile(r"(?:async\s+)?(?:class|def|function)\s+([A-Za-z_]\w*)")
_NAME = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?")


def symbol_of(pattern: str) -> str | None:
    """The symbol a Grep pattern is looking for, or None if it is not one.

    Undoes the escaping an agent writes around a name (`\\b`, `\\(`, `\\.`,
    `\\s+`, `^`) before deciding, so `def _filter_or_exclude\\(` and
    `\\bQuerySet\\b` both count.
    """
    text = pattern.strip()
    text = re.sub(r"\\b", "", text)
    text = re.sub(r"\\s[+*]?", " ", text)
    text = text.replace("\\(", "(").replace("\\.", ".").strip("^$ ")
    match = _DEF.fullmatch(text.removesuffix("("))
    if match:
        name = match.group(1)
    else:
        name = text.removesuffix("(")
        if not _NAME.fullmatch(name):
            return None
    return name if len(name.rpartition(".")[2]) >= MIN_NAME else None


MAX_BRANCHES = 4


def symbols_of(pattern: str) -> list[str]:
    """The symbols a Grep pattern looks for: one for `def X`, each
    symbol-shaped branch of an alternation in order, none otherwise. A
    branch that is not a symbol (`order_by\\(\\*ordering`) is skipped, not
    a reason to drop the rest."""
    if "|" not in pattern:
        symbol = symbol_of(pattern)
        return [symbol] if symbol else []
    found = []
    for branch in pattern.split("|"):
        symbol = symbol_of(branch)
        if symbol and symbol not in found:
            found.append(symbol)
    return found[:MAX_BRANCHES]


def _state_path(session_id: str) -> Path:
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]
    # The temp directory is shared between users on POSIX, so the directory
    # carries the uid and is created owner-only; Windows' is already per user.
    owner = f"-{os.getuid()}" if hasattr(os, "getuid") else ""
    return Path(tempfile.gettempdir()) / f"agent-harness{owner}" / "grep-hints" / digest


# What a state file that cannot be trusted is read as: nothing left to spend.
# Only a missing file is a fresh session; one that is unreadable or is not a
# budget was not written by this hook, and must not hand the budget back.
_SPENT = {"hints": MAX_HINTS, "loads": MAX_LOADS, "seen": []}


def _read_state(path: Path) -> dict:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"hints": 0, "loads": 0, "seen": []}
    except OSError:
        return dict(_SPENT)
    try:
        state = json.loads(text)
    except ValueError:
        return dict(_SPENT)
    if not (isinstance(state, dict)
            and isinstance(state.get("hints", 0), int)
            and isinstance(state.get("loads", 0), int)
            and isinstance(state.get("seen") or [], list)):
        return dict(_SPENT)
    return state


def _write_state(path: Path, state: dict) -> None:
    """Written beside the target and moved over it, so a Grep running in
    parallel reads the old state or the new one, never a truncated file.

    The staged file is created exclusively under a random name: the
    directory may already exist and belong to someone else on a shared temp
    directory, and a predictable name there could be a planted symlink."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, staged = tempfile.mkstemp(dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(state))
        os.replace(staged, path)
    except BaseException:
        try:
            os.unlink(staged)
        except OSError:
            pass
        raise


MAX_TEXT = 200


def _clean(text: object) -> str:
    """Graph text made safe to sit inside a one-line hint. Paths, locations
    and labels come from graph.json, which a repository can ship itself: they
    are flattened to one line, lose their backticks and are cut short, so
    they cannot break out of the sentence they are quoted in."""
    return " ".join(str(text).replace("`", "").split())[:MAX_TEXT]


def _harness_first() -> None:
    # The harness beside this file, never a stale install found first on
    # sys.path; see memory_context_hook._harness.
    root = str(Path(__file__).resolve().parents[2])
    if sys.path[:1] != [root]:
        sys.path.insert(0, root)


def _graph_location():
    """Only what finding the graph needs, so a symbol Grep in a repository
    with no graph never pays for the query module."""
    _harness_first()
    from harness import graph_location

    return graph_location


def _harness():
    _harness_first()
    from harness import graph_location, graph_query

    return graph_location, graph_query


def hint(symbol: str, graph: dict) -> str:
    """The one-line answer for `symbol`, or "" when the graph has none.

    With one definition: its resolved call sites. With several (a method
    name many classes define): which of them have resolved callers, named
    `Class.method` so the follow-up call is one that returns something.
    Definitions with no resolved call (no call is not "unused": instance and
    getattr dispatch are not in the graph) are never offered.
    """
    _, graph_query = _harness()
    found = graph_query.definitions(graph, symbol)
    if not found:
        return ""
    if len(found) > 1:
        return _several(graph_query, graph, symbol, found)
    node = found[0]
    sites = graph_query.call_sites(graph, node["id"])
    if not sites:
        return ""
    where = ", ".join(_clean(site) for site in sites[:MAX_CALL_SITES])
    more = f" (+{len(sites) - MAX_CALL_SITES} more)" if len(sites) > MAX_CALL_SITES else ""
    return (f"graph: `{symbol}` ({_clean(node['source_file'])}:{_clean(node['source_location'])}) is called "
            f"from {where}{more}. `graph_callers {_clean(node['id'])}` lists callers in one call.")


def _several(graph_query, graph: dict, symbol: str, found: list[dict]) -> str:
    sites = graph_query.call_sites_of(graph, [n["id"] for n in found])
    called = [n for n in found if sites[n["id"]]]
    if not called:
        return ""
    method = symbol.rpartition(".")[2]
    owner = graph_query.owners(graph, [n["id"] for n in called])
    # A method is named `Class.method`, which `graph_callers` resolves. A plain
    # function several modules define has no such name -- its node id is only a
    # handle for the follow-up call -- so it is listed by where it is.
    name = {n["id"]: _clean(f"{owner[n['id']]}.{method}" if n["id"] in owner else n["id"]) for n in called}

    def _row(n: dict) -> str:
        loc = f"{_clean(n['source_file'])}:{_clean(n['source_location'])}"
        count = len(sites[n["id"]])
        calls = f"{count} call site{'s' if count > 1 else ''}"
        return f"`{name[n['id']]}` ({loc}, {calls})" if n["id"] in owner else f"{loc} ({calls})"

    where = ", ".join(_row(n) for n in called[:MAX_LOCATIONS])
    more = f" (+{len(called) - MAX_LOCATIONS} more)" if len(called) > MAX_LOCATIONS else ""
    return (f"graph: {len(found)} definitions of `{symbol}`; {len(called)} with resolved callers: "
            f"{where}{more}. `graph_callers {name[called[0]['id']]}` lists one's callers.")


def run(payload: dict) -> str:
    """The additionalContext for one PostToolUse event, or ""."""
    if payload.get("tool_name") != "Grep":
        return ""
    tool_input = payload.get("tool_input")
    pattern = tool_input.get("pattern") if isinstance(tool_input, dict) else None
    symbols = symbols_of(pattern) if isinstance(pattern, str) else []
    if not symbols:
        return ""
    cwd = payload.get("cwd")
    graph_path = _graph_location().find_graph_in_repo(Path(cwd) if isinstance(cwd, str) and cwd else None)
    if graph_path is None:
        return ""
    _, graph_query = _harness()
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return _first_hint(symbols, graph_query.load_graph(graph_path))
    path = _state_path(session_id)
    state = _read_state(path)
    seen = state.get("seen") or []
    symbols = [s for s in symbols if s not in seen]
    if (not symbols or state.get("hints", 0) >= MAX_HINTS
            or state.get("loads", 0) >= MAX_LOADS):
        return ""
    state["seen"] = [*seen, *symbols]
    state["loads"] = state.get("loads", 0) + 1
    _write_state(path, state)  # before the parse: a timed-out load still counts
    text = _first_hint(symbols, graph_query.load_graph(graph_path))
    if text:
        state["hints"] = state.get("hints", 0) + 1
        _write_state(path, state)
    return text


def _first_hint(symbols: list[str], graph: dict) -> str:
    for symbol in symbols:
        text = hint(symbol, graph)
        if text:
            return text
    return ""


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        text = run(payload) if isinstance(payload, dict) else ""
        if text:
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PostToolUse", "additionalContext": text}}))
    except (Exception, SystemExit):  # noqa: BLE001 -- a hint must never get in the way of a search
        # SystemExit too: load_graph refuses an oversized or vanished graph with one.
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
