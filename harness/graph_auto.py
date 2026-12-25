"""Keep a repository's code graph current without blocking the session.

The SessionStart graph check calls `request_refresh`. When the graph was built
at a different commit than HEAD (or is corrupt, or is missing in a repository
that may build one), this module starts ONE detached background worker that
runs `graphify update` -- the AST-only pass -- and records what happened.

Off by default. `python graph_auto.py enable` (or `AGENT_HARNESS_GRAPH_AUTO=1`)
switches it on for this machine; `disable` (or `AGENT_HARNESS_GRAPH_AUTO=0`)
switches it off again; `status` says which and why.

Guarantees:

* **Never blocks.** `request_refresh` does a few git calls and one process
  spawn; the work happens in the detached worker. It never raises.
* **No hosted model, no credentials by name.** The worker runs only `update`, never
  `extract` or `label`, never passes `--backend`, never reads the user config's
  `key_command`, and runs in an environment without `HARNESS_GRAPH_BACKEND` or
  any variable whose NAME looks like a credential (`local_only_env`). If a
  semantic index already exists, its update runs in a child process with a
  deadline and may load or download a local embedding model.
* **Primary checkouts only.** A linked worktree is never refreshed or built;
  it uses its primary checkout's graph. Consent is the caller's job (the
  machine registry), safety is ours: `request_refresh` refuses
  (Decision.UNAVAILABLE) unless `graphify-out/` is git-ignored, holds no
  tracked file, and neither it nor its graph.json is a symlink.
* **One at a time, per machine.** `refresh.lock` in the state folder is created
  with `O_EXCL` and names its worker's process and repository. A lock is live
  while its owner is alive (up to `LOCK_HARD_CAP_SECONDS`), or, when that
  cannot be told, while it is younger than `LOCK_STALE_SECONDS`. A stale lock
  is replaced only under a lock on a second file and is never moved. A request
  that finds another repository's refresh running does nothing and is made
  again at a later session start. A failed attempt is not repeated for the
  same HEAD for `RETRY_AFTER_SECONDS`. A successful one that left the graph
  behind, or left no readable graph, is not repeated for the same HEAD (the
  session is told once instead). A graph that could be read since and is
  later cut short, damaged or deleted is built again once
  `RETRY_AFTER_SECONDS` have passed since the last refresh for the same HEAD
  finished; until then every session is told that the graph file is missing
  or cannot be read.
* **No state inside the repository.** State lives in `~/.agent-harness/graph-auto/`:
  the switch, the lock, and per repository `<project-id>/state.json`,
  `<project-id>/readable.json` and `<project-id>/refresh.log`. The worker runs
  from that folder; only graphify itself runs from the repository root, where
  it writes `graphify-out/`, and an existing semantic index is updated in place
  there.
* **Degrades to a message.** Missing graphify, a spawn failure or an output
  folder git does not ignore each become one explanatory line, never an
  exception.
* **Independent of the working tree.** Uncommitted edits neither trigger nor
  suppress a refresh; only the commit gap does.

Usage:
    python graph_auto.py enable | disable | status
    python graph_auto.py run <repo-root>        # the worker; also a manual retry
    python graph_auto.py request <repo-root>
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

if not __package__:  # run as a script: use the harness this file ships in, not an installed copy
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness import (
    atomicwrite,
    console,
    graph_location,
    graph_refresh,
    memory_store,
    pathsafe,
    procinfo,
)

log = logging.getLogger(__name__)

SWITCH_ENV = "AGENT_HARNESS_GRAPH_AUTO"
_OFF_VALUES = frozenset({"0", "off", "false", "no"})
_ON_VALUES = frozenset({"1", "on", "true", "yes"})
SWITCH_NAME = "enabled"

LOCK_NAME = "refresh.lock"
STATE_NAME = "state.json"
READABLE_NAME = "readable.json"
LOG_NAME = "refresh.log"

WORKER_TIMEOUT_SECONDS = 1800
LOCK_STALE_SECONDS = WORKER_TIMEOUT_SECONDS + 300
LOCK_HARD_CAP_SECONDS = 4 * WORKER_TIMEOUT_SECONDS
RETRY_AFTER_SECONDS = 3600
SPAWN_GRACE_SECONDS = 60
MAX_UNSTARTED_ATTEMPTS = 3
LOG_MAX_BYTES = 256 * 1024
MIN_INDEX_SECONDS = 60
NO_HEAD_KEY = "none"
_LOST_GRAPH = "a refresh for this commit ran, the graph file is missing or cannot be read now"

HARNESS_ROOT = Path(__file__).resolve().parent.parent

_IS_WINDOWS = sys.platform == "win32"
_TAIL_BYTES = 8 * 1024
_BUILT_RE = re.compile(r'"built_at_commit"\s*:\s*"([0-9a-fA-F]{7,64})"')
_ERROR_MAX_CHARS = 300
_GIT_TIMEOUT_SECONDS = 10
_UNPARSEABLE_LOCK_GRACE_SECONDS = 30
_FUTURE_SLACK_SECONDS = 60
TAKEOVER_SUFFIX = ".takeover"
_TAKEOVER_ABANDONED_SECONDS = 30

# Runs in the detached child. The harness root goes first on sys.path so a
# `harness` directory in the caller's working directory can never shadow it.
_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from harness import graph_auto; "
    "raise SystemExit(graph_auto.main(['run', sys.argv[2], sys.argv[3]]))"
)
# The semantic-index update runs in its own child so it can have a deadline
# and the filtered environment (it may download an embedding model). Unlike
# `graph_refresh.update_semantic_index`, which swallows its own failures, an
# error here ends the child with a non-zero exit so the status is truthful.
_INDEX_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "import json; from pathlib import Path; from harness import graph_index, graph_location; "
    "p = Path(sys.argv[2]) / graph_location.GRAPH_RELATIVE_PATH; "
    "graph_index.update_index(json.loads(p.read_text(encoding='utf-8')), graph_index.index_path_for(p))"
)
_SECRET_NAME_RE = re.compile(
    r"KEY|TOKEN|SECRET|PASS|CREDENTIAL|AUTH|(?:^|_)PAT(?:_|$)|_PWD$|_URL$|_URI$|_DSN$", re.IGNORECASE
)
# The backend choice, and graphify's output-folder override: the graph is read
# from `graphify-out/`, so it must be written there.
_DROPPED_NAMES = frozenset({"HARNESS_GRAPH_BACKEND", "GRAPHIFY_OUT"})
WORKERS_ENV = "GRAPHIFY_MAX_WORKERS"


class Decision(str, Enum):
    STARTED = "started"
    RUNNING = "running"
    COOLDOWN = "cooldown"
    BUSY = "busy"
    SETTLED = "settled"
    NOT_NEEDED = "not_needed"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class Outcome:
    decision: Decision
    detail: str = ""
    built: str | None = None
    head: str | None = None
    # False when the refusal is a safety guard that the manual `run` command
    # would skip, so the session line must not offer that command.
    manual: bool = True


# --- reading the graph ---------------------------------------------------------------


def read_built_commit(graph_path: Path) -> str | None:
    """The graph's `built_at_commit`, read cheaply. Never raises.

    graph.json can be many megabytes and graphify writes the stamp last, so
    only the final 8 KiB is scanned first; a full parse is the fallback.
    """
    try:
        with graph_path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - _TAIL_BYTES))
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    found = _BUILT_RE.findall(tail)
    if found:
        return found[-1]
    metadata = graph_location.load_graph_metadata(graph_path)
    value = metadata.get("built_at_commit") if metadata else None
    return value if isinstance(value, str) and value else None


def _readable(graph_path: Path, folder: Path) -> bool:
    """Whether the whole file parses as a graph. Never raises.

    The version that last did is noted in `folder`, so that this parses a graph
    of many megabytes only after a change of it, not at every session start.
    """
    note = folder / READABLE_NAME
    try:
        version = graph_location.file_signature(graph_path)
        if _read_json(note) == version:
            return True
        if graph_location.load_graph_metadata(graph_path) is None:
            return False
    except Exception:  # noqa: BLE001 -- e.g. nesting too deep to parse: not readable
        return False
    try:
        folder.mkdir(parents=True, exist_ok=True)
        _write_state(note, version)
    except OSError as exc:
        log.warning("could not note that the graph is readable: %s", exc)
    return True


def assess(repo_root: Path) -> tuple[bool, str, str | None, str | None]:
    """`(needed, reason, built, head)`; reason is missing/invalid/stale/current/unknown.

    Deliberately ignores the working tree: only the commit gap matters.
    """
    graph_path = repo_root / graph_location.GRAPH_RELATIVE_PATH
    head = graph_location.git_head(repo_root)
    if not graph_path.exists():
        return True, "missing", None, head
    if head is None:
        return False, "unknown", None, None
    built = read_built_commit(graph_path)
    if built is None:
        if graph_location.load_graph_metadata(graph_path) is None:
            return True, "invalid", None, head
        return False, "unknown", None, head
    if head.startswith(built) or built.startswith(head) or graph_location.verified_commit(graph_path) == head:
        return False, "current", built, head
    return True, "stale", built, head


# --- request side -------------------------------------------------------------------------


def state_dir() -> Path:
    """Where this machine keeps the switch (and, later, the refresh state)."""
    return Path.home() / ".agent-harness" / "graph-auto"


def switch_file() -> Path:
    return state_dir() / SWITCH_NAME


def switch_status() -> tuple[bool, str]:
    """`(on, why)`: the environment variable first, then the machine's switch file.

    Costs one environment read and, when the variable does not decide, one
    file-existence check: no git, no registry.
    """
    value = os.environ.get(SWITCH_ENV, "").strip().lower()
    if value in _OFF_VALUES:
        return False, f"{SWITCH_ENV} is set to {value!r}"
    if value in _ON_VALUES:
        return True, f"{SWITCH_ENV} is set to {value!r}"
    try:
        path = switch_file()
        present = path.exists()
    except Exception:  # noqa: BLE001 -- no usable home folder means off, never an error
        return False, "off (no usable home folder)"
    if present:
        return True, f"switched on by {path}"
    return False, "off by default (no switch file)"


def enabled() -> bool:
    return switch_status()[0]


_GITFILE_MAX_BYTES = 4096


def _read_small(path: Path) -> str | None:
    """The first bytes of a regular file as text; None for anything else, or on any error.

    A FIFO, device, folder or symbolic link is never opened.
    """
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        with open(path, "rb") as fh:
            return fh.read(_GITFILE_MAX_BYTES).decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return None


def checkout_kind(root: Path) -> tuple[str, Path | None]:
    """`(kind, primary)` for `root`, read from its `.git` entry without running git.

    kind is "primary" (`.git` is a folder), "linked" (a worktree: `.git` is a
    file whose `gitdir:` names `<primary>/.git/worktrees/<name>`, and that
    folder's own `gitdir` file names this `.git` back; `primary` is that
    checkout), "none" (no `.git`), or "other" (a submodule's gitfile, a
    separate git dir, a folder that only claims to be a worktree, or anything
    unreadable or odd). Only a primary checkout is ever refreshed or built.
    """
    dotgit = Path(root) / ".git"
    try:
        if dotgit.is_dir():
            return "primary", None
        if not dotgit.exists():
            return "none", None
    except (OSError, ValueError):
        return "other", None
    text = _read_small(dotgit)
    primary = _worktree_primary(Path(root), text) if text is not None else None
    return ("linked", primary) if primary is not None else ("other", None)


def _local_path(value: str) -> bool:
    """False for an empty value, one with a NUL byte, or a network (UNC) path: never looked up.

    Windows reads any two leading separators as a network path, in every mix
    of `\\` and `/`; that also covers the `\\\\?\\` long-path prefix, which git
    does not write.
    """
    if not value or "\x00" in value:
        return False
    return not (len(value) >= 2 and value[0] in "\\/" and value[1] in "\\/")


def _worktree_primary(root: Path, gitfile_text: str) -> Path | None:
    """The primary checkout `root` is a worktree of, proven by git's two-way link.

    The `.git` file alone proves nothing: any folder can ship one naming any
    repository on the machine. Git also records the worktree in the primary
    (`<primary>/.git/worktrees/<name>/gitdir` holds the path of the worktree's
    `.git`), and a folder cannot write that record for itself.
    """
    line = next((ln for ln in gitfile_text.splitlines() if ln.startswith("gitdir:")), "")
    value = line[len("gitdir:"):].strip()
    if not _local_path(value):
        return None
    gitdir = Path(value)
    if not gitdir.is_absolute():
        gitdir = root / gitdir
    gitdir = Path(os.path.normpath(gitdir))
    admin = gitdir.parent  # <primary>/.git/worktrees
    if admin.name != "worktrees" or admin.parent.name != ".git":
        return None
    back = (_read_small(gitdir / "gitdir") or "").strip()
    if not _local_path(back):
        return None
    target = Path(back) if Path(back).is_absolute() else gitdir / back
    try:
        if not os.path.samefile(target, root / ".git"):
            return None
    except (OSError, ValueError):
        return None
    return admin.parent.parent


def repo_state_dir(repo_root: Path) -> Path:
    """One folder per repository inside the state folder, named by its project id."""
    return state_dir() / memory_store.project_id_for(repo_root)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _identity_of(info: dict) -> procinfo.ProcessIdentity | None:
    """The owner process a lock names, or None when it records no usable identity."""
    pid, created = info.get("pid"), info.get("create_time")
    if not isinstance(pid, int) or isinstance(pid, bool) or not _is_number(created):
        return None
    exe = info.get("exe")
    return procinfo.ProcessIdentity(pid, float(created), exe if isinstance(exe, str) else None)


def _lock_info(lock_path: Path, now: float) -> dict | None:
    """The lock's content when it is live, else None (absent or stale).

    With an owner identity the process decides: gone is stale at once, alive is
    live up to `LOCK_HARD_CAP_SECONDS`, and "cannot tell" falls back to age.
    Age alone: live while `started_at` is at most `LOCK_STALE_SECONDS` ago and
    not more than a minute in the future.
    """
    if not lock_path.exists():
        return None
    info = _read_json(lock_path)
    if info is None:
        # Mid-write or damaged: live only while the file's own time is recent
        # (a future-dated file counts as old), then dropped.
        try:
            file_age = time.time() - lock_path.stat().st_mtime
        except OSError:
            return None
        return {} if abs(file_age) < _UNPARSEABLE_LOCK_GRACE_SECONDS else None
    started = info.get("started_at")
    if not _is_number(started):
        return None
    age = now - started
    if age < -_FUTURE_SLACK_SECONDS:
        return None
    identity = _identity_of(info)
    if identity is not None:
        state = procinfo.process_state(identity)
        if state == "gone":
            return None
        if state == "alive":
            return info if age < LOCK_HARD_CAP_SECONDS else None
    return info if age < LOCK_STALE_SECONDS else None


def _output_ignored(repo_root: Path) -> bool:
    try:
        result = subprocess.run(
            ["git", "check-ignore", "-q", "graphify-out/"],
            cwd=repo_root, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _since(started_at: object) -> str:
    if isinstance(started_at, (int, float)):
        return "since " + time.strftime("%H:%M:%SZ", time.gmtime(started_at))
    return "since an unknown time"


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _held(state: dict | None, key: str, reason: str, now: float, was_readable: bool) -> Outcome | None:
    """Whether the recorded attempt for this HEAD still blocks a new spawn.

    A successful attempt blocks for good, except when a readable graph was
    there at its finish or later (or its record does not say) and the file is
    now missing or invalid: then it blocks only for `RETRY_AFTER_SECONDS` from
    its finish.

    Every comparison is `0 <= age < window`: a timestamp in the future (clock
    set back, a copied folder) never counts as a recent attempt. A request
    that no worker ever recorded a start for blocks only for the spawn grace,
    then is simply made again; after `MAX_UNSTARTED_ATTEMPTS` in a row it is
    reported and left alone for `RETRY_AFTER_SECONDS`.
    """
    if state is None or state.get("head") != key:
        return None
    finished = state.get("finished_at")
    if state.get("ok") is True:
        if reason in ("missing", "invalid") and (was_readable or state.get("graph") is not False):
            if _is_number(finished) and 0 <= now - finished < RETRY_AFTER_SECONDS:
                return Outcome(Decision.COOLDOWN, _LOST_GRAPH)
            return None
        still = {"missing": "is still missing", "invalid": "still cannot be read"}.get(
            reason, "still reports an older commit"
        )
        return Outcome(
            Decision.COOLDOWN,
            f"the refresh for this commit already ran and the graph {still}",
        )
    if _is_number(finished):
        if 0 <= now - finished < RETRY_AFTER_SECONDS:
            return Outcome(Decision.COOLDOWN, str(state.get("error") or "unknown error"))
        return None
    started = state.get("started_at")
    begun = started if _is_number(started) else state.get("requested_at")
    if not _is_number(begun):
        return None
    age = now - begun
    if 0 <= age < SPAWN_GRACE_SECONDS:
        return Outcome(Decision.RUNNING, "starting")
    if _is_number(started) and 0 <= age < RETRY_AFTER_SECONDS:
        return Outcome(Decision.COOLDOWN, "the last refresh did not finish")
    if _unstarted_attempts(state, key) >= MAX_UNSTARTED_ATTEMPTS and 0 <= age < RETRY_AFTER_SECONDS:
        return Outcome(
            Decision.COOLDOWN,
            f"the background worker did not start in {MAX_UNSTARTED_ATTEMPTS} attempts",
        )
    return None


def _unstarted_attempts(state: dict | None, key: str) -> int:
    """How many requests in a row for this HEAD no worker ever recorded a start for."""
    if state is None or state.get("head") != key or _is_number(state.get("started_at")):
        return 0
    attempts = state.get("attempts")
    return attempts if isinstance(attempts, int) and attempts > 0 else 1


def _refusal(repo_root: Path) -> str | None:
    """Why the output folder may not be written automatically, or None."""
    out = repo_root / "graphify-out"
    if out.is_symlink() or (out / "graph.json").is_symlink():
        return "graphify-out/ (or its graph.json) is a symbolic link; refusing to write through it"
    if memory_store.tracked_files(repo_root, "graphify-out"):
        return "git tracks files under graphify-out/, so a refresh would change tracked files"
    if not _output_ignored(repo_root):
        return (
            "graphify-out/ is not ignored by git, so an automatic refresh could write files "
            "that show up in `git status`; enrolling the repository (`agent-harness-enroll`) "
            "lists it in .git/info/exclude"
        )
    return None


def _record_request(folder: Path, key: str, now: float, attempts: int = 1) -> bool:
    """Note, before the worker starts, that one is about to be. False when it could not be written."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        _write_state(folder / STATE_NAME, {"head": key, "requested_at": now, "attempts": attempts})
    except OSError as exc:
        log.warning("could not record the refresh request: %s", exc)
        return False
    return True


def _restore_state(folder: Path, previous: dict | None) -> None:
    """Put back the record that was there before a request that never started a worker."""
    path = folder / STATE_NAME
    try:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            _write_state(path, previous)
    except OSError as exc:
        log.warning("could not restore the refresh state: %s", exc)


def _settled(folder: Path, state: dict, held: Outcome, built: str | None, head: str | None) -> Outcome:
    """A refresh that succeeded but left the graph behind: say so once per commit, then stay quiet."""
    if state.get("reported") is True:
        return Outcome(Decision.SETTLED, held.detail, built, head)
    try:
        _write_state(folder / STATE_NAME, {**state, "reported": True})
    except OSError as exc:
        log.warning("could not mark the refresh as reported: %s", exc)
    return Outcome(held.decision, held.detail, built, head)


def request_refresh(
    repo_root: Path,
    *,
    allow_build: bool = False,
    now: float | None = None,
    spawn: Callable[[Path, str], None] | None = None,
) -> Outcome:
    """Start a background refresh when the graph needs one. Never raises."""
    try:
        return _request_refresh(repo_root, allow_build, now, spawn)
    except Exception as exc:  # noqa: BLE001 -- a graph check must never fail a session
        return Outcome(Decision.UNAVAILABLE, f"{type(exc).__name__}: {exc}")


def _request_refresh(
    repo_root: Path, allow_build: bool, now: float | None, spawn: Callable[[Path, str], None] | None,
) -> Outcome:
    current = time.time() if now is None else now
    if not enabled():
        return Outcome(Decision.DISABLED)
    repo_root = Path(os.path.abspath(repo_root))  # the worker runs from another folder
    if checkout_kind(repo_root)[0] in ("linked", "other"):
        return Outcome(
            Decision.UNAVAILABLE,
            "automatic refresh covers primary checkouts only; a linked worktree uses its "
            "primary checkout's graph",
            manual=False,
        )
    folder = repo_state_dir(repo_root)
    needed, reason, built, head = assess(repo_root)
    # The commit stamp at the end of a damaged file can still read well.
    if reason not in ("missing", "invalid") and not _readable(repo_root / graph_location.GRAPH_RELATIVE_PATH, folder):
        needed, reason, built = True, "invalid", None
    if not needed or (reason == "missing" and not allow_build):
        return Outcome(Decision.NOT_NEEDED, built=built, head=head)
    refused = _refusal(repo_root)
    if refused is not None:
        return Outcome(Decision.UNAVAILABLE, refused, built, head, manual=False)

    key = head or NO_HEAD_KEY
    lock = _lock_info(state_dir() / LOCK_NAME, current)
    if lock is not None:
        if _lock_is_for(lock, repo_root):
            return Outcome(Decision.RUNNING, _since(lock.get("started_at")), built, head)
        return Outcome(Decision.BUSY, "another repository's graph refresh is running", built, head)
    state = _read_json(folder / STATE_NAME)
    held = _held(state, key, reason, current, (folder / READABLE_NAME).exists())
    if held is not None:
        # A lost graph is told to every session, so it is never marked as reported.
        if state is not None and state.get("ok") is True and held.detail != _LOST_GRAPH:
            return _settled(folder, state, held, built, head)
        return Outcome(held.decision, held.detail, built, head)

    # Recorded first, so a worker that starts at once finds the request and
    # writes its own record after it, never before.
    earlier = _unstarted_attempts(state, key)
    _record_request(folder, key, current, 1 if earlier >= MAX_UNSTARTED_ATTEMPTS else earlier + 1)
    try:
        (spawn or _spawn_worker)(repo_root, key)
    except OSError as exc:
        _restore_state(folder, state)
        return Outcome(Decision.UNAVAILABLE, f"could not start the background refresh: {exc}", built, head)
    return Outcome(Decision.STARTED, reason, built, head)


def _lock_is_for(lock: dict, repo_root: Path) -> bool:
    """Whether the lock's worker is refreshing `repo_root` (a lock that names no repository is assumed to be)."""
    repo = lock.get("repo")
    if not isinstance(repo, str):
        return True
    return memory_store.project_id_for(Path(repo)) == memory_store.project_id_for(repo_root)


def _spawn_worker(repo_root: Path, key: str) -> None:
    """Start the detached worker and return without waiting for it.

    It runs from the state folder (never from the repository, so it holds no
    handle inside a worktree) with an environment that has no credential-named
    variables and no backend choice.
    """
    folder = state_dir()
    folder.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, "-P", "-c", _BOOTSTRAP, str(HARNESS_ROOT), str(repo_root), key]
    common = {
        "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL, "close_fds": True,
        "cwd": folder, "env": local_only_env(os.environ),
    }
    if not _IS_WINDOWS:
        subprocess.Popen(argv, start_new_session=True, **common)  # noqa: S603
        return
    base = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    try:
        subprocess.Popen(argv, creationflags=base | breakaway, **common)  # noqa: S603
    except OSError:
        # The parent's job object may forbid breakaway; run inside it instead.
        subprocess.Popen(argv, creationflags=base, **common)  # noqa: S603


# --- worker side ------------------------------------------------------------------------------


def local_only_env(environ: Mapping[str, str]) -> dict[str, str]:
    """A copy of `environ` for the worker: no backend choice, nothing credential-shaped.

    Any name containing KEY, TOKEN, SECRET, PASS, CREDENTIAL or AUTH, a PAT
    part, or ending in _PWD, _URL, _URI or _DSN (case-insensitive) is dropped:
    a blunt filter on purpose, because the worker needs none of them and a
    missed one would hand a secret to code this module does not control. It
    works on names only, so a secret under an unrelated name still passes.
    PYTHONPATH keeps only its absolute entries.
    graphify's output-folder override is dropped too, and unless the user set
    a worker count, graphify gets half the cores: a background refresh must
    not take the whole machine.
    """
    env = {
        name: value for name, value in environ.items()
        if name.upper() not in _DROPPED_NAMES and not _SECRET_NAME_RE.search(name)
    }
    env["GRAPHIFY_VIZ_NODE_LIMIT"] = graph_refresh.VIZ_NODE_LIMIT
    for name in [name for name in env if name.upper() == "PYTHONPATH"]:
        # graphify runs from the repository root: a relative or empty entry
        # there would import the repository's files ahead of the standard library.
        entries = [entry for entry in env[name].split(os.pathsep) if entry and os.path.isabs(entry)]
        if entries:
            env[name] = os.pathsep.join(entries)
        else:
            del env[name]
    if not any(name.upper() == WORKERS_ENV for name in env):
        env[WORKERS_ENV] = str(max(1, (os.cpu_count() or 2) // 2))
    return env


def _update_index(repo_root: Path, log_file: object, deadline: float) -> str:
    """Update an existing semantic index in a child with a deadline: updated/failed/timeout."""
    remaining = max(MIN_INDEX_SECONDS, int(deadline - time.monotonic()))
    argv = [sys.executable, "-P", "-c", _INDEX_BOOTSTRAP, str(HARNESS_ROOT), str(repo_root)]
    try:
        result = subprocess.run(
            argv, env=local_only_env(os.environ), stdin=subprocess.DEVNULL,
            stdout=log_file, stderr=log_file, timeout=remaining, check=False,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError:
        return "failed"
    return "updated" if result.returncode == 0 else "failed"


def _run_local_refresh(repo_root: Path) -> str:
    """The AST-only update. Returns the semantic-index status; raises RuntimeError on failure.

    The index is touched only when one already exists for this graph, and a
    problem there never fails the refresh (it is reported in the state file).
    """
    began = time.monotonic()
    status = graph_refresh.detect_graphify()
    if not status.available:
        raise RuntimeError(
            f"graphify is not installed or not runnable ({status.error or 'unknown error'}); "
            "install the `graphifyy[sql]` distribution, or with pipx run "
            "`pipx inject agent-harness-kit \"graphifyy[sql]\"`"
        )
    folder = repo_state_dir(repo_root)
    folder.mkdir(parents=True, exist_ok=True)
    cmd = graph_refresh.build_graphify_command("update", repo_root, graph_refresh.AUTO_BACKEND)
    with (folder / LOG_NAME).open("ab") as log_file:
        try:
            # From the repository: graphify stamps the commit it finds there
            # and keeps its manifest relative to the folder it runs in.
            result = subprocess.run(
                cmd, cwd=repo_root, env=local_only_env(os.environ), stdin=subprocess.DEVNULL,
                stdout=log_file, stderr=log_file,
                timeout=WORKER_TIMEOUT_SECONDS, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(
                f"graphify update timed out after {WORKER_TIMEOUT_SECONDS} s"
            ) from exc
        if result.returncode != 0:
            raise RuntimeError(f"graphify update failed (exit {result.returncode}); see {folder / LOG_NAME}")
        from harness import graph_index

        graph_path = repo_root / graph_location.GRAPH_RELATIVE_PATH
        if not graph_index.index_path_for(graph_path).exists():
            return "skipped"
        return _update_index(repo_root, log_file, began + WORKER_TIMEOUT_SECONDS)


def _one_line(exc: BaseException) -> str:
    text = " ".join(str(exc.code if isinstance(exc, SystemExit) else exc).split())
    return (text or type(exc).__name__)[:_ERROR_MAX_CHARS]


def _lock_payload(key: str, now: float, repo_root: Path) -> dict:
    payload: dict = {"pid": os.getpid(), "started_at": now, "head": key, "repo": str(repo_root)}
    identity = procinfo.process_identity(os.getpid())
    if identity is not None:
        payload["create_time"] = identity.create_time
        payload["exe"] = identity.exe
    return payload


def _create_lock(lock_path: Path, key: str, now: float, repo_root: Path) -> bool:
    """Create the lock if no file is there. The exclusive create is the arbiter."""
    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(_lock_payload(key, now, repo_root), fh)
    return True


def _guard_in_use(guard: Path) -> bool:
    """Whether another worker made the guard only just now.

    One from before system locks holds it by the file existing, writes nothing
    into it and is done in a moment, so its age is all there is to go by.
    """
    try:
        return abs(time.time() - guard.stat().st_mtime) < _TAKEOVER_ABANDONED_SECONDS
    except FileNotFoundError:
        return False


def _takeover_guard(lock_path: Path) -> contextlib.AbstractContextManager[bool]:
    return memory_store.held_file(lock_path.with_name(lock_path.name + TAKEOVER_SUFFIX), _guard_in_use)


def _acquire_lock(lock_path: Path, key: str, now: float, repo_root: Path) -> bool:
    """Create the lock exclusively; replace a stale one under a takeover guard.

    A stale lock is deleted only by the worker holding the guard, and only
    after reading the lock again while holding it. The guard is a system lock:
    a worker that stalls while holding it keeps it, and one that dies blocks
    the others for `_TAKEOVER_ABANDONED_SECONDS` at most. Whoever loses any
    step backs off; the worker that holds the live lock is the one that runs.
    """
    if _create_lock(lock_path, key, now, repo_root):
        return True
    if _lock_info(lock_path, now) is not None:
        return False
    with _takeover_guard(lock_path) as held:
        if not held:
            return False
        # First, as the lock may have been released by now. Another worker can make
        # its own at any moment then, and the unlink below would remove that one.
        if _create_lock(lock_path, key, now, repo_root):
            return True
        if _lock_info(lock_path, now) is not None:
            return False
        lock_path.unlink(missing_ok=True)
        return _create_lock(lock_path, key, now, repo_root)


def _release_lock(lock_path: Path, started: float) -> None:
    """Delete the lock only if it still names this worker.

    Under the guard, so a takeover cannot land between the reading and the
    deleting. When another worker holds the guard the lock is left: this
    process is about to end, which makes it stale.
    """
    with _takeover_guard(lock_path) as held:
        info = _read_json(lock_path) if held else None
        if info is not None and info.get("pid") == os.getpid() and info.get("started_at") == started:
            lock_path.unlink(missing_ok=True)


def _write_state(path: Path, state: dict) -> None:
    with atomicwrite.atomic_sibling(path) as tmp:
        tmp.write_text(json.dumps(state), encoding="utf-8")


def run_worker(
    repo_root: Path,
    *,
    runner: Callable[[Path], str | None] | None = None,
    now: float | None = None,
    key: str | None = None,
) -> int:
    """Run one refresh under the machine-wide lock and record it. Returns 0 or 1; never raises.

    `key` is the commit key the requester computed; when absent (a manual
    run) it is read from git.
    """
    try:
        return _run_worker(repo_root, runner or _run_local_refresh, now, key)
    except Exception as exc:  # noqa: BLE001 -- the worker has no one to report to
        log.warning("automatic graph refresh failed unexpectedly: %s", exc)
        return 1


def _trim_log(log_path: Path) -> None:
    """Keep only the newest part of a log that outgrew `LOG_MAX_BYTES`."""
    try:
        size = log_path.stat().st_size
        if size <= LOG_MAX_BYTES:
            return
        with log_path.open("rb") as fh:
            fh.seek(size - LOG_MAX_BYTES // 2)
            tail = fh.read()
        log_path.write_bytes(tail)
    except OSError as exc:
        log.warning("could not trim %s: %s", log_path, exc)


def _note_verified(repo_root: Path, head: str) -> None:
    """After a refresh that succeeded: if graphify left an older stamp, note the commit it checked.

    Only when HEAD is still the commit the refresh was asked for, since one
    made meanwhile may hold files graphify had already read.
    """
    graph_path = repo_root / graph_location.GRAPH_RELATIVE_PATH
    built = read_built_commit(graph_path)
    if built is None or head.startswith(built) or built.startswith(head):
        return
    if graph_location.git_head(repo_root) != head:
        return
    try:
        graph_location.record_verified(graph_path, head)
    except OSError as exc:
        log.warning("could not note the commit the graph was checked at: %s", exc)


def _run_worker(
    repo_root: Path, runner: Callable[[Path], str | None], now: float | None, key: str | None,
) -> int:
    started = time.time() if now is None else now
    key = key or graph_location.git_head(repo_root) or NO_HEAD_KEY
    folder = repo_state_dir(repo_root)
    lock = state_dir() / LOCK_NAME
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if not _acquire_lock(lock, key, started, repo_root):
            return 0
    except OSError as exc:
        log.warning("automatic graph refresh backed off: %s", exc)
        return 0
    error = ""
    index = "skipped"
    try:
        _trim_log(folder / LOG_NAME)
        # Recorded before the work so a worker that dies still leaves a trace.
        _write_state(folder / STATE_NAME, {
            "head": key, "started_at": started, "finished_at": None, "ok": None,
        })
        try:
            index = runner(repo_root) or "skipped"
            _note_verified(repo_root, key)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 -- recorded, not raised
            error = _one_line(exc)
        readable = _readable(repo_root / graph_location.GRAPH_RELATIVE_PATH, folder)
        if not readable:  # a graph from before this refresh no longer counts
            with contextlib.suppress(OSError):
                (folder / READABLE_NAME).unlink(missing_ok=True)
        finished = time.time() if now is None else now
        _write_state(folder / STATE_NAME, {
            "head": key, "started_at": started, "finished_at": finished,
            "ok": not error, "error": error, "index": index,
            "graph": readable,
            "seconds": round(finished - started, 1),
        })
    finally:
        _trim_log(folder / LOG_NAME)  # one run's output is bounded too
        _release_lock(lock, started)
    return 1 if error else 0


# --- the session line -----------------------------------------------------------------------------


def _manual_command(repo_root: Path) -> str:
    script = pathsafe.shell_quote(str(Path(__file__).resolve()))
    return f"python {script} run {pathsafe.shell_quote(str(repo_root))}"


def describe(outcome: Outcome, repo_root: Path) -> str | None:
    """The one line for the session, or None when there is nothing to say."""
    prefix = "[agent-harness] "
    decision = outcome.decision
    if decision is Decision.STARTED:
        local = "no hosted model is called; credential-named variables are not passed on"
        if outcome.detail == "invalid":
            return (
                f"{prefix}Code graph is INVALID (corrupt or truncated). A local rebuild was started in "
                f"the background ({local}); graph tools work once it finishes."
            )
        if outcome.built is None:
            return (
                f"{prefix}No code graph yet. A local build was started in the background "
                f"({local}); graph tools will work once it finishes."
            )
        return (
            f"{prefix}Code graph was built at {outcome.built[:12]}, HEAD is "
            f"{(outcome.head or '?')[:12]}. A local refresh was started in the background "
            f"({local}); graph tools answer from the older graph until it finishes."
        )
    if decision is Decision.RUNNING:
        return (
            f"{prefix}Code graph is missing or out of date; a background refresh is already "
            f"running ({outcome.detail})."
        )
    if decision is Decision.BUSY:
        return (
            f"{prefix}Code graph is out of date; {outcome.detail}. "
            "This repository's refresh will be requested at a later session start."
        )
    if decision is Decision.COOLDOWN:
        if outcome.detail == _LOST_GRAPH:
            return (
                f"{prefix}Code graph cannot be used: {outcome.detail}. "
                f"Retry by hand with:\n  {_manual_command(repo_root)}"
            )
        return (
            f"{prefix}Code graph is out of date and the last automatic refresh did not fix it: "
            f"{outcome.detail}. Retry by hand with:\n  {_manual_command(repo_root)}"
        )
    if decision is Decision.UNAVAILABLE:
        if not outcome.manual:
            return f"{prefix}Automatic code graph refresh is unavailable: {outcome.detail}."
        return (
            f"{prefix}Automatic code graph refresh is unavailable: {outcome.detail}. "
            f"Run it by hand with:\n  {_manual_command(repo_root)}"
        )
    return None


def _print_status() -> None:
    on, why = switch_status()
    print(f"automatic graph refresh: {'on' if on else 'off'} ({why})")
    print(f"state folder: {state_dir()}")


def _set_switch(turn_on: bool) -> int:
    path = switch_file()
    try:
        if turn_on:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")
        else:
            path.unlink(missing_ok=True)
    except OSError as exc:
        print(f"could not change {path}: {exc}", file=sys.stderr)
        return 1
    _print_status()
    return 0


def main(argv: list[str] | None = None) -> int:
    console.utf8_output()
    parser = argparse.ArgumentParser(description="Local-only background refresh of the code graph.")
    parser.add_argument("action", choices=("run", "request", "enable", "disable", "status"))
    parser.add_argument("repo_root", type=Path, nargs="?")
    parser.add_argument("key", nargs="?", help="the commit key a requester computed (workers only)")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.action in ("enable", "disable"):
        return _set_switch(args.action == "enable")
    if args.action == "status":
        _print_status()
        return 0
    if args.repo_root is None:
        parser.error(f"{args.action} needs a repository root")
    root = Path(os.path.abspath(args.repo_root))
    if args.action == "run":
        return run_worker(root, key=args.key)
    outcome = request_refresh(root, allow_build=True)
    line = describe(outcome, root)
    if outcome.decision is Decision.DISABLED:
        line = "[agent-harness] Automatic graph refresh is off; switch it on with: python graph_auto.py enable"
    if line:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
