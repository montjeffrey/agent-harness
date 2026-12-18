"""Shared graph-location contract: where a repo's graph.json lives, and
whether it can be trusted.

This module is the single source of truth for two concerns that used to be
duplicated (and subtly inconsistent) across `graph_query.py` and
`graph_check.py`:

1. **Discovery** -- given a starting directory, find that repo's
   `graphify-out/graph.json`. Discovery is **repository-bound**: it walks
   upward from `start` but stops at the nearest repo boundary (a directory
   containing a `.git` entry, which covers plain repos, worktrees, and
   submodules -- all of which have *some* `.git` path). A nested repo
   (a `.git` boundary between `start` and an outer repo's graph) will
   **never** resolve to the outer repo's graph.json. If no `.git` boundary
   exists anywhere in the ancestry, discovery is bounded to `start` itself
   only -- it never walks unbounded, since without a repo boundary there is
   no principled place to stop, and an unbounded walk risks silently
   borrowing an unrelated ancestor's graph (a zip extract, a scratch dir
   under home, a checkout made before `git init`).

2. **Health** -- given a graph.json path, classify it as `fresh`, `stale`,
   `dirty`, `unknown`, `invalid`, or `missing`. Corrupt/truncated JSON is
   always `invalid`; an uncommitted change is always `dirty` (changes
   under the harness's own output directories, `HARNESS_OUTPUT_DIRS`, do
   not count -- they are not source the graph describes -- and neither does
   an untracked file graphify already scanned); and if
   git's clean/dirty state or HEAD commit cannot be determined at all (git
   not installed, not a repo, PATH issue, etc.) the result is `unknown` --
   never silently `fresh`. `fresh` is only ever returned when the working
   tree is affirmatively known to be clean AND HEAD is affirmatively known.

Public API (stable -- consumed by graph_query.py, graph_check.py,
graph_refresh.py, and the Wave 3 Query Contract Agent):

    GRAPH_RELATIVE_PATH            -- Path("graphify-out") / "graph.json"
    INDEX_RELATIVE_PATH            -- Path("graphify-out") / "semantic-index"
    HARNESS_OUTPUT_DIRS            -- ("graphify-out", ".agent-harness")
    GraphHealth                    -- str Enum: FRESH/STALE/DIRTY/UNKNOWN/INVALID/MISSING
    find_repo_root(start)          -> Path | None
    find_graph_in_repo(start=None) -> Path | None   (never raises)
    load_graph_metadata(path)      -> dict | None    (None means invalid/corrupt)
    git_head(repo_root)            -> str | None
    git_is_dirty(repo_root, graph_path=None, nodes=None) -> bool | None  (None: could not tell)
    report_health(graph_path, repo_root=None) -> GraphHealth
    record_verified(graph_path, commit)      -- a refresh found the graph current at `commit`
    verified_commit(graph_path)    -> str | None    (None unless it is about this very file)
"""

from __future__ import annotations

import json
import subprocess
from enum import Enum
from pathlib import Path

from harness.atomicwrite import atomic_sibling

GRAPH_RELATIVE_PATH = Path("graphify-out") / "graph.json"

# What a session in a repository with a graph is told at start. It is the
# only per-project pointer to the graph tools: enrollment writes no
# instruction files, the user-scope protocol is graph-free by design, and
# agents never told were measured making no graph calls (SWE-bench pilot,
# 2026-11-02). Printed by the SessionStart memory hook, which runs at user
# and project scope alike.
NAV_HINT = (
    "_agent-harness: this repository has a code graph. Where X is defined: "
    "`graph_find X`. Who calls X: `graph_callers X` (or `Class.method`). "
    "One call each, ranked path:line rows; keep Grep for string literals "
    "and error text._\n"
)

# Sibling of GRAPH_RELATIVE_PATH, inside the same graphify-out/ directory
# (kept out of git by enroll's `.git/info/exclude` line). This is the single
# source of truth for where the optional [semantic] extra's ChromaDB-backed
# index lives -- harness.graph_index
# and harness.doctor both derive from this constant rather than duplicating
# the literal "semantic-index" path fragment.
INDEX_RELATIVE_PATH = Path("graphify-out") / "semantic-index"

# Directories the harness itself writes beside a project: the graph build's
# output and project memory. Changes under them are never source changes, so
# `git_is_dirty` ignores them. Without this a graph is DIRTY the moment it is
# built: an untracked graphify-out/ shows up in `git status` and the graph
# condemns itself (observed on a freshly enrolled clone, 2026-10-12).
HARNESS_OUTPUT_DIRS = (GRAPH_RELATIVE_PATH.parent.as_posix(), ".agent-harness")


# Beside graph.json, so it goes wherever the graph goes and is deleted with it.
VERIFIED_NAME = "harness-verified.json"
_VERIFIED_MAX_BYTES = 4096
# graphify's own record of the files it scanned, beside graph.json. It is
# written after the build, so a file that changed within this long before its
# row may have been edited while the build ran. Background builds are stopped
# well before this (`graph_auto.WORKER_TIMEOUT_SECONDS`).
MANIFEST_NAME = "manifest.json"
_MANIFEST_MAX_BYTES = 64 * 1024 * 1024
_LONGEST_BUILD_SECONDS = 2 * 3600.0


class GraphHealth(str, Enum):
    FRESH = "fresh"
    STALE = "stale"
    DIRTY = "dirty"
    UNKNOWN = "unknown"
    INVALID = "invalid"
    MISSING = "missing"


def find_repo_root(start: Path, stop_at: Path | None = None) -> Path | None:
    """Walk upward from `start` looking for a `.git` entry.

    Returns the first ancestor (inclusive of `start`) containing `.git`, or
    None if no repo boundary is found.

    `stop_at` caps the walk at that directory (inclusive): nothing above it
    is examined. Production callers leave it None and walk to the filesystem
    root. It exists because "no `.git` anywhere in the ancestry" is a real,
    load-bearing state that is otherwise impossible to construct in a test --
    any repo above the test directory (a dotfiles repo in the user's home,
    say) silently satisfies the walk and makes the no-boundary tests assert
    the opposite of what they read as.
    """
    current = start.resolve()
    boundary = stop_at.resolve() if stop_at is not None else None
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
        if boundary is not None and candidate == boundary:
            return None
    return None


def _ancestors_within_boundary(start: Path, repo_root: Path | None) -> list[Path]:
    """Ancestors of `start` (inclusive) to search for a graph.

    When `repo_root` is known, the walk stops at `repo_root` -- it never
    crosses into a parent directory's own repo. When `repo_root` is None
    (no `.git` boundary found anywhere), there is no principled boundary to
    walk to, so the search is bounded to `start` itself only -- it never
    walks unbounded up the filesystem, which would risk silently borrowing
    an unrelated ancestor's graph.json.
    """
    current = start.resolve()
    if repo_root is None:
        return [current]
    bounded: list[Path] = []
    for candidate in (current, *current.parents):
        bounded.append(candidate)
        if candidate == repo_root:
            break
    return bounded


def find_graph_in_repo(
    start: Path | None = None, stop_at: Path | None = None
) -> Path | None:
    """Locate `graphify-out/graph.json`, bounded to `start`'s own repo.

    Never raises. Returns None if no graph.json exists within the
    discoverable boundary. `stop_at` caps the repo-boundary search -- see
    `find_repo_root`; production callers leave it None.
    """
    current = (start or Path.cwd()).resolve()
    repo_root = find_repo_root(current, stop_at=stop_at)
    for candidate in _ancestors_within_boundary(current, repo_root):
        graph_path = candidate / GRAPH_RELATIVE_PATH
        if graph_path.exists():
            return graph_path
    return None


def load_graph_metadata(graph_path: Path) -> dict | None:
    """Parse `graph_path` as JSON and sanity-check its top-level shape.

    Returns None (never raises) when the file is missing, unreadable, not
    valid UTF-8, not valid JSON, or does not look like a graphify graph (no
    `nodes`/`links` keys) -- callers treat None as `GraphHealth.INVALID`.
    """
    try:
        text = graph_path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        # ValueError covers UnicodeDecodeError and similar decode failures
        # that `errors="replace"` doesn't already absorb.
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or "nodes" not in data or "links" not in data:
        return None
    return data


def git_head(repo_root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            # stdin=DEVNULL is load-bearing, not hygiene. Inside the stdio MCP
            # server the process stdin is the live JSON-RPC pipe; a git child
            # that inherits it blocks before git even starts (GIT_TRACE emits
            # nothing) until this timeout fires, turning a 0.03 s call into a
            # 10 s one. See git_is_dirty for the same reason.
            cwd=repo_root, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def git_is_dirty(
    repo_root: Path, graph_path: Path | None = None, nodes: list | None = None
) -> bool | None:
    """True if the working tree has uncommitted changes, False if clean,
    None if git status could not be determined (e.g. not a git repo).

    The whole repository is checked (`:/`), except the harness's own output
    directories directly under `repo_root` (`HARNESS_OUTPUT_DIRS`): the graph
    describes source, and its own build products are not source. This holds
    whether those directories are untracked, excluded, or committed.

    A change to a tracked file always counts. With `graph_path`, and the graph's
    `nodes` when the caller has them, an untracked file does not count when
    graphify scanned it and it has not changed since (`_scanned_files`);
    otherwise every untracked file counts, as git's own settings show them.
    """
    excluded = [f":(exclude){name}" for name in HARNESS_OUTPUT_DIRS]
    listed = _git_status(repo_root, [":/", *excluded])
    if listed is None:
        return None
    tracked, untracked = listed
    if tracked:
        return True
    if not untracked:
        return False
    scanned = _scanned_files(Path(graph_path).resolve(), nodes or []) if graph_path is not None else None
    if scanned is None:
        return True
    folders = [name for name in untracked if name.endswith("/")]
    if folders:
        # git lists a new folder once; its files decide.
        inside = _git_status(repo_root, [*(f":/{name}" for name in folders), *excluded], every_file=True)
        if inside is None or inside[0]:
            return True
        untracked = [name for name in untracked if not name.endswith("/")] + inside[1]
        if any(name.endswith("/") for name in untracked):
            return True  # an untracked nested repository
    top = find_repo_root(Path(repo_root)) or Path(repo_root).resolve()
    return not all(_unchanged_since_scan(top / name, scanned) for name in untracked)


def _git_status(repo_root: Path, pathspec: list[str], every_file: bool = False) -> tuple[bool, list[str]] | None:
    """(any tracked change, untracked names relative to the top level), or None if git failed."""
    cmd = ["git", "status", "--porcelain=v1", "-z"]
    if every_file:
        cmd.append("--untracked-files=all")
    try:
        result = subprocess.run(
            [*cmd, "--", *pathspec],
            # stdin=DEVNULL: never let git inherit the caller's stdin. Under
            # the stdio MCP server that stdin is the JSON-RPC pipe, and a git
            # child holding it hangs at startup until the timeout below --
            # 10 s per call, 20 s per memory_context.
            cwd=repo_root, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="surrogateescape",
            timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    untracked: list[str] = []
    for entry in result.stdout.split("\0"):
        if len(entry) < 4:
            continue  # the empty tail
        if entry[:2] != "??":
            return True, []  # a tracked change; the second name of a rename is never reached
        untracked.append(entry[3:])
    return False, untracked


def _scanned_files(graph_path: Path, nodes: list) -> dict[Path, float] | None:
    """Files this graph certainly holds, with the modification time scanned. None if unknown.

    graphify scans the files on disk, not git's index, and its manifest keeps
    one row per file: the modification time, and when the row was written
    (`seen`). Rows are written after the build, so an edit made while it ran
    is recorded as scanned. Only a file that was already older than a background
    build may run is certain; its row stays as it is until the file changes.

    A code-only update also records a changed document, but keeps the nodes a
    language model wrote from its old text and blanks `semantic_hash`. A file
    with such nodes is certain only when that hash is current.
    """
    try:
        with graph_path.with_name(MANIFEST_NAME).open("rb") as fh:
            rows = json.loads(fh.read(_MANIFEST_MAX_BYTES + 1))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(rows, dict):
        return None
    root = graph_path.parent.parent
    model_written = {
        root / node["source_file"]
        for node in nodes
        if isinstance(node, dict) and node.get("_origin") != "ast"
        and node.get("source_file") and isinstance(node["source_file"], str)
    }
    scanned: dict[Path, float] = {}
    for name, row in rows.items():
        if not isinstance(row, dict) or not row.get("ast_hash"):
            continue  # graphify blanks the hash of a file it failed to parse
        mtime, seen = row.get("mtime"), row.get("seen")
        if not isinstance(mtime, float) or not isinstance(seen, float):
            continue
        path = root / name
        if path in model_written and row.get("semantic_hash") != row["ast_hash"]:
            continue
        if seen - mtime > _LONGEST_BUILD_SECONDS:
            scanned[path] = mtime
    return scanned or None


def _unchanged_since_scan(path: Path, scanned: dict[Path, float]) -> bool:
    try:
        return path in scanned and path.stat().st_mtime == scanned[path]
    except OSError:
        return False


def _file_signature(graph_path: Path) -> dict[str, int]:
    stat = graph_path.stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def record_verified(graph_path: Path, commit: str) -> None:
    """Note that a refresh at `commit` found nothing to change in this graph.

    graphify leaves graph.json alone then, older `built_at_commit` included,
    so the stamp by itself reads as stale for good. Raises OSError when the
    note cannot be written.
    """
    note = json.dumps({"commit": commit, **_file_signature(graph_path)})
    with atomic_sibling(graph_path.with_name(VERIFIED_NAME)) as tmp:
        tmp.write_text(note + "\n", encoding="utf-8")


def verified_commit(graph_path: Path) -> str | None:
    """The commit this exact graph file was last found current at. Never raises."""
    try:
        with graph_path.with_name(VERIFIED_NAME).open("rb") as fh:
            note = json.loads(fh.read(_VERIFIED_MAX_BYTES))
        signature = _file_signature(graph_path)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(note, dict) or {k: note.get(k) for k in signature} != signature:
        return None
    commit = note.get("commit")
    return commit if isinstance(commit, str) and commit else None


def report_health(graph_path: Path, repo_root: Path | None = None) -> GraphHealth:
    """Classify `graph_path`'s health. Never returns FRESH for a corrupt,
    dirty, or undetermined git state.

    FRESH is only ever returned when `git_is_dirty()` affirmatively returns
    `False` AND `git_head()` returns a real commit -- if either could not be
    determined (git absent, PATH issue, not a repo, etc.), the result is
    UNKNOWN rather than being silently treated as clean/fresh.
    """
    if not graph_path.exists():
        return GraphHealth.MISSING
    metadata = load_graph_metadata(graph_path)
    if metadata is None:
        return GraphHealth.INVALID

    graph_path = Path(graph_path).resolve()
    root = repo_root or graph_path.parent.parent
    dirty = git_is_dirty(root, graph_path, metadata["nodes"] if isinstance(metadata["nodes"], list) else None)
    if dirty:
        return GraphHealth.DIRTY

    head = git_head(root)
    if dirty is None or head is None:
        return GraphHealth.UNKNOWN

    built = metadata.get("built_at_commit")
    if built and not head.startswith(built) and not built.startswith(head):
        return GraphHealth.FRESH if verified_commit(graph_path) == head else GraphHealth.STALE
    return GraphHealth.FRESH
