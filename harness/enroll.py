"""One command to make the harness active in a project.

`agent-harness-enroll` is the per-project half of setup (`bootstrap.ps1` is
the once-per-machine half). Three steps, in the order that degrades best:

    1. create project memory storage and register the project
    2. build the code graph, if graphify and a backend are available
    3. build the semantic index, if the `semantic` extra is present

**This command writes no instruction files.** It does not touch AGENTS.md,
CLAUDE.md, GEMINI.md, or a project's `.claude/settings.json`. Those are
machine-level concerns: the SessionStart hook and the MCP server are
registered once by `bootstrap.ps1` in your *user* settings, where they apply
to every project you open. Duplicating them per-project would mean N copies
of the same configuration drifting apart. `agent-harness-install` still
exists if you specifically want a project-local instruction block.

What is left is exactly what belongs to the project: its memory, its graph,
and the index over both.

Memory comes first deliberately -- it has no prerequisites and cannot fail
on a project that lacks a graph, so a project always ends up with working
memory even when steps 2 and 3 are skipped.

**Memory never enters git.** `.agent-harness/` stays on disk beside the
project, and the memory step lists it in the repository's private
`.git/info/exclude` (ADR 0004) -- never in `.gitignore`, which would itself
show up as a diff in everyone else's work. The project may be any folder of the
repository. One enrolled before this rule covered it gets the exclusion at its
next session start or memory command. If the directory is *already tracked* by
git the exclusion cannot hide it; enroll then prints the `git rm -r --cached`
command and leaves that history change to you.

The graph step does the same for `graphify-out/`, for the same reason: the
graph and its caches are rebuilt per machine, and an untracked build output
would otherwise sit in `git status` forever. A project that deliberately
commits its graph keeps doing so -- the line is only added while git tracks
nothing under `graphify-out/`, and only by this command and install. For a
subdirectory it names the graph of that project alone.

Every step is idempotent, so this is also the right command to re-run later.

Exit codes:

    0  everything applied
    1  memory is set up but at least one step degraded (details on stderr)
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

HARNESS_ROOT = Path(__file__).resolve().parent.parent

try:
    from harness import (
        graph_location,
        graph_refresh,
        memory_index,
        memory_ingest,
        memory_maintain,
        memory_store,
    )
except ImportError:  # running as `python harness/enroll.py`
    sys.path.insert(0, str(HARNESS_ROOT))
    from harness import (
        graph_location,
        graph_refresh,
        memory_index,
        memory_ingest,
        memory_maintain,
        memory_store,
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "path", nargs="?", default=".", help="project root (default: current directory)"
    )
    parser.add_argument(
        "--no-graph", action="store_true",
        help="do not build the code graph",
    )
    parser.add_argument(
        "--refresh-graph", action="store_true",
        help="rebuild the code graph even if one already exists",
    )
    parser.add_argument(
        "--semantic-graph", action="store_true",
        help="opt into Graphify's LLM semantic extraction (requires a configured backend and can incur API cost)",
    )
    parser.add_argument(
        "--no-docs", action="store_true",
        help="do not seed memory from the project's existing documentation",
    )
    parser.add_argument(
        "--no-index", action="store_true",
        help="do not build the semantic index (it can be built later with `index`)",
    )
    return parser.parse_args(argv)


UNTRACK_COMMAND = "git rm -r --cached .agent-harness"

GRAPH_EXCLUDE_LINE = memory_store.GRAPH_EXCLUDE_LINE


def _report_git_exclusion(root: Path, exclude: memory_store.ExcludeResult) -> bool:
    """Print what happened to the git exclusion; True when it needs attention.

    Two things can need attention, and both are reported rather than acted
    on: an exclude file that could not be written, and a `.agent-harness/`
    that git already tracks. The second is deliberately left to the operator.
    Untracking is a visible change to the repository's history that every
    collaborator sees on their next pull, so enroll names the command and
    stops there.
    """
    attention = False
    if exclude.status == "added":
        print(f"                 excluded .agent-harness/ via {exclude.path}")
    elif exclude.status == "present":
        print(f"                 already excluded via {exclude.path}")
    elif exclude.status == "failed":
        attention = True
        print(
            f"                 note: {exclude.note}; memory works, but git "
            "will list .agent-harness/ as untracked until the line is added",
            file=sys.stderr,
        )
    # "not-git": nothing to say -- there is no git for memory to leak into.

    tracked = memory_store.tracked_memory_files(root)
    if tracked:
        attention = True
        print(
            f"                 note: git tracks {len(tracked)} file(s) under "
            ".agent-harness/, so the exclusion cannot hide them. Memory must "
            "not be shared through git (ADR 0004); to untrack it, run in "
            f"{root}:\n                   {UNTRACK_COMMAND}\n"
            "                 enroll does not do this for you -- it changes "
            "history that others will see",
            file=sys.stderr,
        )
    return attention


def _exclude_graph_output(root: Path) -> bool:
    """List `graphify-out/` in `.git/info/exclude`; True when that failed.

    Runs whether or not the build succeeded, so a partial build stays out of
    `git status` too. See `memory_store.ensure_graph_git_exclude` for why a
    committed graph is left alone.
    """
    exclude = memory_store.ensure_graph_git_exclude(root)
    if exclude.status == "tracked":
        print(f"                 git tracks {GRAPH_EXCLUDE_LINE}; not excluding it")
    elif exclude.status == "added":
        print(f"                 excluded {exclude.line} via {exclude.path}")
    elif exclude.status == "failed":
        print(
            f"                 note: {exclude.note}; git will list "
            f"{GRAPH_EXCLUDE_LINE} as untracked until the line is added",
            file=sys.stderr,
        )
        return True
    # "present" and "not-git": nothing worth saying.
    return False


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    root = Path(args.path).expanduser().resolve()
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 1

    degraded = False
    print(f"Enrolling {root}\n")

    # 1. Memory -- no preflight, cannot fail on a graph-less project.
    result = memory_store.init_project(root)
    print(f"[1/4] memory     project id {result.project_id}")
    for created in result.created:
        print(f"                 created {created}")
    if not result.created:
        print("                 already initialized -- left untouched")
    degraded |= _report_git_exclusion(root, result.exclude)

    # 2. Documentation -- the map. Runs before the graph so that a slow or
    # missing graphify never costs the project its pointers, and before the
    # index so the entries proposed here are embedded in the same enrollment
    # rather than waiting for someone to remember to reindex.
    if args.no_docs:
        print("[2/4] docs       skipped (--no-docs)")
    else:
        try:
            ingested = memory_ingest.ingest(root)
            print(f"[2/4] docs       {ingested.describe()}")
            if ingested.scope_seeded:
                print(f"                 scope.md purpose: {ingested.scope_reason[:70]}")
            for name, reason in ingested.rejected[:3]:
                print(f"                 skipped {name}: {reason}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 -- never block enrollment
            degraded = True
            print(f"[2/4] docs       unavailable ({exc})", file=sys.stderr)

    # 3. Code graph -- the thing memory selection gets to reason over.
    if args.no_graph:
        print("[3/4] graph      skipped (--no-graph)")
    else:
        existing = graph_location.find_graph_in_repo(root)
        if existing and not args.refresh_graph:
            print(f"[3/4] graph      already present at {existing}")
        else:
            exc_text = ""
            try:
                refresh_args = [str(root)]
                if args.semantic_graph:
                    refresh_args.append("--full")
                built = graph_refresh.main(refresh_args)
            except SystemExit as exc:
                # graph_refresh is also a CLI entry point and exits rather
                # than returning on failure. SystemExit derives from
                # BaseException, so a bare `except Exception` lets it through
                # and kills enrollment before the index step ever runs.
                built = exc.code if isinstance(exc.code, int) else 1
            except Exception as exc:  # noqa: BLE001 -- never block enrollment
                built, exc_text = 1, str(exc)
                print(f"[3/4] graph      unavailable ({exc_text})", file=sys.stderr)
            if built == 0:
                print("[3/4] graph      built")
            else:
                degraded = True
                if not exc_text:
                    print(
                        "[3/4] graph      not built -- graphify is unavailable, or "
                        "--semantic-graph needs a configured backend; memory works without it",
                        file=sys.stderr,
                    )
        degraded |= _exclude_graph_output(root)

    # 4. Semantic index. This is the one place enrolment touches chromadb,
    # and it is the right place: enrolment is an explicit, one-off operator
    # command, not a retrieval path. `build_indexes` also leaves the manifest
    # that lets `status` and `maintain` report drift later without opening
    # the index.
    if args.no_index:
        print("[4/4] index      skipped (--no-index)")
    elif not memory_index.chromadb_available():
        degraded = True
        reason = memory_index.chromadb_unavailable_reason()
        print(
            "[4/4] index      skipped -- chromadb is not importable"
            + (f" ({reason})" if reason else "")
            + "; context selection will be deterministic until you run\n"
            '                 `python -m pip install -e ".[semantic]"` from the '
            "harness checkout, then `agent-harness-memory index` here",
            file=sys.stderr,
        )
    else:
        try:
            reports = memory_maintain.build_indexes(root)
        except Exception as exc:  # noqa: BLE001 -- never block enrollment
            degraded = True
            reports = []
            print(
                f"[4/4] index      failed ({type(exc).__name__}: {exc}); memory "
                "works without it -- retry with `agent-harness-memory index`",
                file=sys.stderr,
            )
        else:
            built = sum(r.count for r in reports)
            if built:
                detail = ", ".join(f"{r.scope} {r.count}" for r in reports)
                print(f"[4/4] index      embedded {built} entries ({detail})")
            else:
                print("[4/4] index      nothing to index yet")

    print("\nNext:")
    # The active objective is called out by name because it is the one field
    # ingestion deliberately will not guess, and the one that switches semantic
    # selection on -- `semantic_pointless_reason` declines to rank without it.
    print(f"  1. Set the Active objective in {root / '.agent-harness' / 'scope.md'}")
    print("  2. Record:  agent-harness-memory remember --type decision --summary ...")
    print("  3. Review:  agent-harness-memory triage")
    print("  4. Upkeep:  agent-harness-memory maintain  (compacts when due; reports drift)")
    if degraded:
        print("\nSome steps degraded -- see the messages above.", file=sys.stderr)
    return 1 if degraded else 0


if __name__ == "__main__":
    raise SystemExit(main())
