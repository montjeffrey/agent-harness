"""SessionStart hook: keep the code graph current, or say why it is not.

Claude Code runs this at session start with hook JSON on stdin ({"cwd": ...}).
Anything printed to stdout is injected into the agent's context.

When the graph was built at a different commit than HEAD, is corrupt, or is
missing, this starts ONE detached background refresh (`harness.graph_auto`)
and tells the session in a single line -- but only in a repository this
machine enrolled, or a linked worktree of one, and only when `graphify-out/`
is git-ignored. Consent comes from the machine registry, never from the
repository, so the hook can be installed for every project without side
effects. The refresh is `graphify update` only: AST-based, local, no model
call, and credential-looking variables are removed from its environment. It
never blocks the session, runs one at a time, and backs off after a failure. Set AGENT_HARNESS_GRAPH_AUTO=0 to turn it off; the hook then only
reports, with the exact manual command.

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

import json
import sys
from pathlib import Path

from harness import graph_auto, graph_location, memory_store
from harness.graph_auto import Decision
from harness.graph_location import GraphHealth
from harness.graph_refresh import _quote_for_display

HARNESS_ROOT = Path(__file__).resolve().parent.parent

_REPORTED = (Decision.STARTED, Decision.RUNNING, Decision.COOLDOWN, Decision.UNAVAILABLE)


def find_graph(start: Path) -> Path | None:
    """Repo-bound graph discovery. See `harness.graph_location.find_graph_in_repo`."""
    return graph_location.find_graph_in_repo(start)


def _eligibility(root: Path) -> tuple[bool, bool]:
    """`(may refresh automatically, root is a linked worktree)`.

    Consent comes from this machine's registry, never from the repository: a
    cloned repository can ship a graph, a `.agent-harness/` folder or anything
    else. A repository qualifies when this machine enrolled it, or when it is
    a linked worktree whose primary checkout is enrolled -- the worktree then
    gets its own graph so answers match the code edited there.
    """
    primary = _primary_checkout(root)
    linked = primary is not None
    if memory_store.is_enrolled(root):
        return True, linked
    if primary is not None and memory_store.is_enrolled(primary):
        return True, True
    return False, linked


def _primary_checkout(root: Path) -> Path | None:
    """The primary checkout when `root` is a linked worktree, else None (one git call)."""
    common = memory_store.git_common_dir(root)
    primary = common.parent if common is not None and common.name == ".git" else None
    if primary is None or primary.resolve() == root.resolve():
        return None
    return primary


def _may_refresh(root: Path) -> bool:
    """`_eligibility(root)[0]`, asking git only when the registry does not settle it.

    Session start runs this for every repository that has a graph, so an
    enrolled repository answers from the registry alone.
    """
    if memory_store.is_enrolled(root):
        return True
    primary = _primary_checkout(root)
    return primary is not None and memory_store.is_enrolled(primary)


def _missing_graph(cwd: Path, user_scope: bool) -> str | None:
    repo = graph_location.find_repo_root(cwd)
    if repo is not None:
        eligible, linked = _eligibility(repo)
        if eligible:
            outcome = graph_auto.request_refresh(repo, allow_build=True)
            if outcome.decision is Decision.STARTED and linked:
                return (
                    "[agent-harness] No code graph for this worktree yet. A local build was "
                    "started in the background (no model call) so this worktree gets its own "
                    "graph and answers match the code being edited here."
                )
            if outcome.decision in _REPORTED:
                return graph_auto.describe(outcome, repo)
    if user_scope:
        return None
    target = repo or cwd
    auto = _quote_for_display(str(HARNESS_ROOT / "harness" / "graph_auto.py"))
    refresh = _quote_for_display(str(HARNESS_ROOT / "harness" / "graph_refresh.py"))
    target_q = _quote_for_display(str(target))
    return (
        "[agent-harness] No code graph found for this project. Query "
        "tools (graph_query.py) will not work until one is built. Build it "
        "locally (AST only, no model call, no API key) with:\n"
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
        outcome = graph_auto.request_refresh(repo_root)
        if outcome.decision in _REPORTED:
            return graph_auto.describe(outcome, repo_root)
    return _health_message(graph_path, repo_root)


def _cwd_from_stdin() -> Path:
    """The hook payload's `cwd`, or the process's own when it is absent or unusable."""
    try:
        cwd = json.load(sys.stdin).get("cwd")
    except Exception:  # noqa: BLE001 -- undecodable, empty or non-object stdin
        return Path.cwd()
    return Path(cwd) if isinstance(cwd, str) and cwd else Path.cwd()


def main(argv: list[str] | None = None) -> int:
    """Always returns 0: a session must never be blocked by this check."""
    try:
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
