"""SessionStart hook: keep the code graph current, or say why it is not.

Claude Code runs this at session start with hook JSON on stdin ({"cwd": ...}).
Anything printed to stdout is injected into the agent's context.

By default this only reports: when the graph is missing, stale, dirty, invalid
or of unverifiable git state, it says so and names the manual command.

When this machine has switched automatic refresh on (`python graph_auto.py
enable`, or `AGENT_HARNESS_GRAPH_AUTO=1`), a stale, corrupt or missing graph in
a primary checkout that this machine enrolled instead starts ONE detached
background refresh (`harness.graph_auto`) and the session is told in a single
line -- but only when `graphify-out/` is git-ignored and holds no tracked file.
Linked worktrees never build a graph of their own: the session is pointed at
the primary checkout's graph, and a stale or missing one is refreshed for the
primary. Consent comes from the machine registry, never from the repository, so
the hook can be installed for every project without side effects. The refresh
is `graphify update` only: AST-based and local; no hosted model is called, and
variables whose names look like credentials are removed from its environment. It never blocks the session, runs one at a time
on the machine, and backs off after a failure. With the switch off the hook
does no more than it always did: one environment read and one file check.

`--user-scope` (for a hook installed once for all projects): a repository that
has no graph and is not eligible for an automatic build prints nothing.

Classification of an existing graph is delegated to
`harness.graph_location.report_health` -- this module only turns a
`GraphHealth` value into a human-readable message. There is exactly one place
that decides invalid/dirty/unknown/stale/fresh; duplicating that branching
here would let the two drift.

Always exits 0 -- a broken graph check must never block a session.
"""

from __future__ import annotations

import sys
from pathlib import Path

if not __package__:  # run as a script: use the harness this file ships in, not an installed copy
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness import console, graph_auto, graph_location, memory_store
from harness.graph_auto import Decision
from harness.graph_location import GraphHealth
from harness.graph_refresh import _quote_for_display

HARNESS_ROOT = Path(__file__).resolve().parent.parent

_REPORTED = (Decision.STARTED, Decision.RUNNING, Decision.BUSY, Decision.COOLDOWN, Decision.UNAVAILABLE)


def find_graph(start: Path) -> Path | None:
    """Repo-bound graph discovery. See `harness.graph_location.find_graph_in_repo`."""
    return graph_location.find_graph_in_repo(start)


_PREFIX = "[agent-harness] "


def _may_refresh(root: Path) -> bool:
    """Whether `root` is a primary checkout this machine enrolled.

    Consent comes from this machine's registry, never from the repository: a
    cloned repository can ship a graph, a `.agent-harness/` folder or anything
    else. Linked worktrees and submodules are never refreshed themselves.
    """
    return graph_auto.checkout_kind(root)[0] == "primary" and memory_store.is_enrolled(root)


def _requested(outcome: graph_auto.Outcome, root: Path) -> str | None:
    """The session line for a request's outcome; "" when it was said before; None when there is none."""
    if outcome.decision is Decision.SETTLED:
        return ""
    if outcome.decision in _REPORTED:
        return graph_auto.describe(outcome, root)
    return None


def _linked_worktree(primary: Path, user_scope: bool) -> str | None:
    """The line for a session in a linked worktree whose primary checkout is enrolled.

    No graph is built per worktree. A stale or missing primary graph is
    refreshed for the primary, and the session is told where the graph is.
    """
    lead = (
        f"{_PREFIX}This is a linked worktree: no code graph is built per worktree; "
        "the primary checkout's graph is used. "
    )
    outcome = graph_auto.request_refresh(primary, allow_build=True)
    reported = _requested(outcome, primary)
    if reported:
        return lead + reported.removeprefix(_PREFIX)
    graph = primary / graph_location.GRAPH_RELATIVE_PATH
    unreadable = outcome.decision is Decision.SETTLED and outcome.built is None
    if user_scope or unreadable or not graph.exists():
        return None
    verified = graph_location.verified_commit(graph)
    built = graph_auto.read_built_commit(graph)
    at = built[:12] if built else "an unknown commit"
    if verified:
        at += f" and is current for {verified[:12]}"
    query = _quote_for_display(str(HARNESS_ROOT / "harness" / "graph_query.py"))
    return (
        f"{lead}It was built at {at}; query it with: "
        f"python {query} --graph {_quote_for_display(str(graph))} <command> ..."
    )


def _missing_graph(cwd: Path, user_scope: bool) -> str | None:
    repo = graph_location.find_repo_root(cwd)
    kind = "none"
    if repo is not None:
        kind, primary = graph_auto.checkout_kind(repo)
        if kind == "linked" and primary is not None and memory_store.is_enrolled(primary):
            line = _linked_worktree(primary, user_scope)
            if line is not None:
                return line
        elif _may_refresh(repo):
            reported = _requested(graph_auto.request_refresh(repo, allow_build=True), repo)
            if reported is not None:
                return reported or None
    if user_scope:
        return None
    if kind in ("linked", "other"):
        return _manual_missing(cwd)  # no local-build command is offered for a worktree or submodule
    target = repo or cwd
    auto = _quote_for_display(str(HARNESS_ROOT / "harness" / "graph_auto.py"))
    refresh = _quote_for_display(str(HARNESS_ROOT / "harness" / "graph_refresh.py"))
    target_q = _quote_for_display(str(target))
    return (
        "[agent-harness] No code graph found for this project. Query "
        "tools (graph_query.py) will not work until one is built. Build it "
        "locally (AST only; no hosted model is called; credential-named variables are not passed on) with:\n"
        f"  python {auto} run {target_q}\n"
        "Optional model-backed community naming: "
        f"python {refresh} {target_q} --full (needs graphify installed and a "
        "model backend you configured; ~minutes to tens of minutes on large "
        "repos -- confirm with the operator before running)."
    )


def _manual_missing(cwd: Path) -> str:
    refresh_q = _quote_for_display(str(HARNESS_ROOT / "harness" / "graph_refresh.py"))
    cwd_q = _quote_for_display(str(cwd))
    return (
        "[agent-harness] No code graph found for this project. Query "
        "tools (graph_query.py) will not work until one is built. "
        f"Build it with:\n  python {refresh_q} {cwd_q} --full\n"
        "(needs graphify installed and an LLM backend; ~minutes to tens "
        "of minutes on large repos -- confirm with the operator before "
        "running)."
    )


def _health_message(graph_path: Path, repo_root: Path) -> str | None:
    """The manual message for an existing graph's health, or None when it is fine."""
    refresh_q = _quote_for_display(str(HARNESS_ROOT / "harness" / "graph_refresh.py"))
    repo_root_q = _quote_for_display(str(repo_root))
    health = graph_location.report_health(graph_path, repo_root)

    if health is GraphHealth.INVALID:
        return (
            f"[agent-harness] Code graph at {graph_path} is INVALID (corrupt "
            "or truncated graph.json). Query results cannot be trusted. "
            f"Rebuild it with:\n  python {refresh_q} {repo_root_q} --full"
        )

    if health is GraphHealth.DIRTY:
        return (
            "[agent-harness] Working tree has uncommitted changes; the code "
            "graph may not reflect them. Relationship queries may be "
            f"outdated. Refresh with:\n  python {refresh_q} {repo_root_q}"
        )

    if health is GraphHealth.UNKNOWN:
        return (
            "[agent-harness] Could not verify the code graph's git state "
            "(git unavailable, not on PATH, or this isn't a git repo); "
            "freshness cannot be confirmed either way. If unsure, refresh "
            f"with:\n  python {refresh_q} {repo_root_q}"
        )

    if health is GraphHealth.STALE:
        metadata = graph_location.load_graph_metadata(graph_path) or {}
        built = metadata.get("built_at_commit") or "?"
        head = graph_location.git_head(repo_root) or "?"
        return (
            f"[agent-harness] Code graph is STALE: built at commit "
            f"{built[:12]}, HEAD is {head[:12]}. Relationship queries may be "
            f"outdated. Refresh with:\n  python {refresh_q} {repo_root_q}"
        )

    # FRESH or MISSING (MISSING can't actually happen here -- graph_path
    # already exists, having just been discovered by the caller).
    return None


def _manual_check(cwd: Path, user_scope: bool) -> str | None:
    """Automatic refresh is off: exactly the released hook's report, plus the quiet flag."""
    graph_path = find_graph(cwd)
    if graph_path is None:
        return None if user_scope else _manual_missing(cwd)
    return _health_message(graph_path, graph_path.parent.parent)


def check(cwd: Path, *, user_scope: bool = False) -> str | None:
    """Return a context message for the agent, or None when all is well."""
    if not graph_auto.enabled():
        return _manual_check(cwd, user_scope)
    graph_path = find_graph(cwd)
    if graph_path is None:
        return _missing_graph(cwd, user_scope)
    repo_root = graph_path.parent.parent
    if _may_refresh(repo_root):
        reported = _requested(graph_auto.request_refresh(repo_root), repo_root)
        if reported is not None:
            return reported or None
    return _health_message(graph_path, repo_root)


def _cwd_from_stdin() -> Path:
    """The hook payload's `cwd`, or the process's own when it is absent or unusable."""
    cwd = console.read_event().get("cwd")
    return Path(cwd) if isinstance(cwd, str) and cwd else Path.cwd()


def main(argv: list[str] | None = None) -> int:
    """Always returns 0: a session must never be blocked by this check."""
    try:
        console.utf8_output()
        args = sys.argv[1:] if argv is None else argv
        message = check(_cwd_from_stdin(), user_scope="--user-scope" in args)
        if message:
            print(message)
    except Exception as exc:  # noqa: BLE001 -- never block a session start
        try:
            print(f"[agent-harness] graph check skipped ({exc})", file=sys.stderr)
        except Exception:  # noqa: BLE001 -- even a broken stderr must not fail the hook
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
