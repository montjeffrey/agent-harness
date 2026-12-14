"""Keep a repository's code graph current without blocking the session.

The SessionStart graph check calls `request_refresh`. When the graph was built
at a different commit than HEAD (or is corrupt, or is missing in a repository
that may build one), this module starts ONE detached background worker that
runs `graphify update` -- the AST-only pass -- and records what happened.

Guarantees:

* **Never blocks.** `request_refresh` does a few git calls and one process
  spawn; the work happens in the detached worker. It never raises.
* **Never calls a model.** The worker runs only `update`, never `extract` or
  `label`, never passes `--backend`, never reads the user config's
  `key_command`, and hands graphify an environment without
  `HARNESS_GRAPH_BACKEND` or any credential-looking variable
  (`local_only_env`). A semantic index is updated only when one exists, in a
  child process with a deadline.
* **Consent is the caller's job, safety is ours.** `request_refresh` refuses
  (Decision.UNAVAILABLE) unless `graphify-out/` is git-ignored and neither it
  nor its graph.json is a symlink.
* **One at a time.** A lock file in `graphify-out/` is created with
  `O_EXCL`; a lock is live while it is younger than `LOCK_STALE_SECONDS` and
  its process still exists. A stale lock is replaced only under a second
  guard file and is never moved. A failed attempt is not repeated for the
  same HEAD for `RETRY_AFTER_SECONDS`; a successful one is not repeated for
  the same HEAD at all (the session is told instead).
* **Degrades to a message.** Missing graphify, a spawn failure or an output
  folder git does not ignore each become one explanatory line, never an
  exception.
* **Independent of the working tree.** Uncommitted edits neither trigger nor
  suppress a refresh; only the commit gap does.

Off by default. `python graph_auto.py enable` (or `AGENT_HARNESS_GRAPH_AUTO=1`)
switches it on for this machine; `disable` (or `AGENT_HARNESS_GRAPH_AUTO=0`)
switches it off again; `status` says which and why.

State lives outside every repository, in `~/.agent-harness/graph-auto/`: the
machine-wide `refresh.lock`, and per repository `<project-id>/state.json` (last
attempt) and `<project-id>/refresh.log` (graphify's output).

Usage (the worker and a manual retry):
    python graph_auto.py run <repo-root>
    python graph_auto.py request <repo-root>
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from harness import atomicwrite, graph_location, graph_refresh, memory_store, pathsafe, procinfo

log = logging.getLogger(__name__)

SWITCH_ENV = "AGENT_HARNESS_GRAPH_AUTO"
_OFF_VALUES = frozenset({"0", "off", "false", "no"})
_ON_VALUES = frozenset({"1", "on", "true", "yes"})
SWITCH_NAME = "enabled"

LOCK_NAME = "refresh.lock"
STATE_NAME = "state.json"
LOG_NAME = "refresh.log"

WORKER_TIMEOUT_SECONDS = 1800
LOCK_STALE_SECONDS = WORKER_TIMEOUT_SECONDS + 300
RETRY_AFTER_SECONDS = 3600
SPAWN_GRACE_SECONDS = 60
LOG_MAX_BYTES = 256 * 1024
MIN_INDEX_SECONDS = 60
NO_HEAD_KEY = "none"

HARNESS_ROOT = Path(__file__).resolve().parent.parent

_IS_WINDOWS = sys.platform == "win32"
_TAIL_BYTES = 8 * 1024
_BUILT_RE = re.compile(r'"built_at_commit"\s*:\s*"([0-9a-fA-F]{7,64})"')
_ERROR_MAX_CHARS = 300
_GIT_TIMEOUT_SECONDS = 10
_UNPARSEABLE_LOCK_GRACE_SECONDS = 30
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
# and the filtered environment (it may download an embedding model).
_INDEX_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from pathlib import Path; from harness import graph_refresh; "
    "graph_refresh.update_semantic_index(Path(sys.argv[2]))"
)
_SECRET_NAME_RE = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL", re.IGNORECASE)


class Decision(str, Enum):
    STARTED = "started"
    RUNNING = "running"
    COOLDOWN = "cooldown"
    BUSY = "busy"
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
    if not head.startswith(built) and not built.startswith(head):
        return True, "stale", built, head
    return False, "current", built, head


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
        present = switch_file().exists()
    except OSError:
        present = False
    if present:
        return True, f"switched on by {switch_file()}"
    return False, "off by default (no switch file)"


def enabled() -> bool:
    return switch_status()[0]


_GITFILE_MAX_BYTES = 4096


def checkout_kind(root: Path) -> tuple[str, Path | None]:
    """`(kind, primary)` for `root`, read from its `.git` entry without running git.

    kind is "primary" (`.git` is a folder), "linked" (a worktree: `.git` is a
    file whose `gitdir:` names `<primary>/.git/worktrees/<name>`; `primary` is
    that checkout), "none" (no `.git`), or "other" (a submodule's gitfile, a
    separate git dir, or anything unreadable or odd). Only a primary checkout
    is ever refreshed or built.
    """
    dotgit = Path(root) / ".git"
    try:
        if dotgit.is_dir():
            return "primary", None
        if not dotgit.exists():
            return "none", None
        with dotgit.open("rb") as fh:
            text = fh.read(_GITFILE_MAX_BYTES).decode("utf-8", errors="replace")
    except OSError:
        return "other", None
    primary = _worktree_primary(Path(root), text)
    return ("linked", primary) if primary is not None else ("other", None)


def _worktree_primary(root: Path, gitfile_text: str) -> Path | None:
    line = next((ln for ln in gitfile_text.splitlines() if ln.startswith("gitdir:")), "")
    value = line[len("gitdir:"):].strip()
    if not value:
        return None
    gitdir = Path(value)
    if not gitdir.is_absolute():
        gitdir = root / gitdir
    gitdir = Path(os.path.normpath(gitdir))
    admin = gitdir.parent  # <primary>/.git/worktrees
    if admin.name != "worktrees" or admin.parent.name != ".git":
        return None
    primary = admin.parent.parent
    return primary if (primary / ".git").is_dir() else None


def repo_state_dir(repo_root: Path) -> Path:
    """One folder per repository inside the state folder, named by its project id."""
    return state_dir() / memory_store.project_id_for(repo_root)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _process_gone(info: dict) -> bool:
    """True only when the lock names a process identity that is affirmatively gone.

    A lock without identity fields, or a probe that cannot tell, is not
    "gone": age alone then decides.
    """
    pid, created = info.get("pid"), info.get("create_time")
    if not isinstance(pid, int) or not isinstance(created, (int, float)):
        return False
    exe = info.get("exe")
    identity = procinfo.ProcessIdentity(pid, float(created), exe if isinstance(exe, str) else None)
    return procinfo.process_state(identity) == "gone"


def _lock_info(lock_path: Path, now: float) -> dict | None:
    """The lock's content when it is live, else None (absent or stale)."""
    if not lock_path.exists():
        return None
    info = _read_json(lock_path)
    if info is None:
        # Mid-write or damaged: give a just-created lock a moment, then drop it.
        try:
            age = now - lock_path.stat().st_mtime
        except OSError:
            return None
        return {} if age < _UNPARSEABLE_LOCK_GRACE_SECONDS else None
    started = info.get("started_at")
    if not isinstance(started, (int, float)) or now - started >= LOCK_STALE_SECONDS:
        return None
    if _process_gone(info):
        return None
    return info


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


def _held(state: dict | None, key: str, reason: str, now: float) -> Outcome | None:
    """Whether the recorded attempt for this HEAD still blocks a new spawn.

    Every comparison is `0 <= age < window`: a timestamp in the future (clock
    set back, a copied folder) never counts as a recent attempt.
    """
    if state is None or state.get("head") != key:
        return None
    if state.get("ok") is True:
        still = "is still missing" if reason == "missing" else "still reports an older commit"
        return Outcome(
            Decision.COOLDOWN,
            f"the refresh for this commit already ran and the graph {still}",
        )
    finished = state.get("finished_at")
    if _is_number(finished):
        if 0 <= now - finished < RETRY_AFTER_SECONDS:
            return Outcome(Decision.COOLDOWN, str(state.get("error") or "unknown error"))
        return None
    begun = state.get("started_at") if _is_number(state.get("started_at")) else state.get("requested_at")
    if not _is_number(begun):
        return None
    age = now - begun
    if 0 <= age < SPAWN_GRACE_SECONDS:
        return Outcome(Decision.RUNNING, "starting")
    if 0 <= age < RETRY_AFTER_SECONDS:
        return Outcome(Decision.COOLDOWN, "the last refresh did not finish")
    return None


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


def _record_request(folder: Path, key: str, now: float) -> None:
    """Note that a worker was just spawned, unless it already recorded its start."""
    path = folder / STATE_NAME
    existing = _read_json(path)
    if existing is not None and existing.get("head") == key and _is_number(existing.get("started_at")):
        return
    try:
        folder.mkdir(parents=True, exist_ok=True)
        _write_state(path, {"head": key, "requested_at": now})
    except OSError as exc:
        log.warning("could not record the refresh request: %s", exc)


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
    if checkout_kind(repo_root)[0] in ("linked", "other"):
        return Outcome(
            Decision.UNAVAILABLE,
            "automatic refresh covers primary checkouts only; a linked worktree uses its "
            "primary checkout's graph",
            manual=False,
        )
    needed, reason, built, head = assess(repo_root)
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
    folder = repo_state_dir(repo_root)
    held = _held(_read_json(folder / STATE_NAME), key, reason, current)
    if held is not None:
        return Outcome(held.decision, held.detail, built, head)

    try:
        (spawn or _spawn_worker)(repo_root, key)
    except OSError as exc:
        return Outcome(Decision.UNAVAILABLE, f"could not start the background refresh: {exc}", built, head)
    _record_request(folder, key, current)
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
    """A copy of `environ` without the backend choice or anything credential-shaped.

    Any name containing KEY, TOKEN, SECRET, PASSWORD, PASSWD or CREDENTIAL
    (case-insensitive) is dropped: a blunt filter on purpose, because the
    worker needs none of them and a missed one would hand a secret to code
    this module does not control.
    """
    env = {
        name: value for name, value in environ.items()
        if name.upper() != "HARNESS_GRAPH_BACKEND" and not _SECRET_NAME_RE.search(name)
    }
    env["GRAPHIFY_VIZ_NODE_LIMIT"] = graph_refresh.VIZ_NODE_LIMIT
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
            "install the `graphifyy` distribution, or with pipx run "
            "`pipx inject agent-harness-kit graphifyy`"
        )
    folder = repo_state_dir(repo_root)
    folder.mkdir(parents=True, exist_ok=True)
    cmd = graph_refresh.build_graphify_command("update", repo_root, graph_refresh.AUTO_BACKEND)
    with (folder / LOG_NAME).open("ab") as log_file:
        try:
            result = subprocess.run(
                cmd, env=local_only_env(os.environ), stdin=subprocess.DEVNULL,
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


def _hold_takeover(guard: Path) -> bool:
    """Create the takeover guard exclusively.

    A guard left by a worker that died is removed here, and this attempt still
    backs off: the next one proceeds. Its age is real file time, not `now`. A
    guard dated well in the future (clock set back, folder restored) counts as
    abandoned too, so it cannot block takeovers for good.
    """
    try:
        os.close(os.open(guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        try:
            age = time.time() - guard.stat().st_mtime
        except OSError:
            return False
        abandoned = abs(age) >= _TAKEOVER_ABANDONED_SECONDS
        if abandoned:
            with contextlib.suppress(OSError):
                guard.unlink()
        return False
    return True


def _acquire_lock(lock_path: Path, key: str, now: float, repo_root: Path) -> bool:
    """Create the lock exclusively; replace a stale one under a takeover guard.

    A stale lock is deleted only by the worker holding the guard file, and only
    after reading the lock again while holding it. The lock is never moved, so
    one that a rival made live in the meantime is never taken away, whatever
    the filesystem supports. Whoever loses any step backs off; the worker that
    holds the live lock is the one that runs.
    """
    if _create_lock(lock_path, key, now, repo_root):
        return True
    if _lock_info(lock_path, now) is not None:
        return False
    guard = lock_path.with_name(lock_path.name + TAKEOVER_SUFFIX)
    if not _hold_takeover(guard):
        return False
    try:
        if _lock_info(lock_path, now) is not None:
            return False
        lock_path.unlink(missing_ok=True)
        return _create_lock(lock_path, key, now, repo_root)
    finally:
        with contextlib.suppress(OSError):
            guard.unlink()


def _release_lock(lock_path: Path, started: float) -> None:
    """Delete the lock only if it still names this worker."""
    info = _read_json(lock_path)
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


def _truncate_oversized_log(log_path: Path) -> None:
    try:
        if log_path.stat().st_size > LOG_MAX_BYTES:
            log_path.write_bytes(b"")
    except OSError:
        pass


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
        _truncate_oversized_log(folder / LOG_NAME)
        # Recorded before the work so a worker that dies still leaves a trace.
        _write_state(folder / STATE_NAME, {
            "head": key, "started_at": started, "finished_at": None, "ok": None,
        })
        try:
            index = runner(repo_root) or "skipped"
        except (Exception, SystemExit) as exc:  # noqa: BLE001 -- recorded, not raised
            error = _one_line(exc)
        finished = time.time() if now is None else now
        _write_state(folder / STATE_NAME, {
            "head": key, "started_at": started, "finished_at": finished,
            "ok": not error, "error": error, "index": index,
            "seconds": round(finished - started, 1),
        })
    finally:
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
        if outcome.detail == "invalid":
            return (
                f"{prefix}Code graph is INVALID (corrupt or truncated). A local rebuild was started in the "
                "background (no model call); graph tools work once it finishes."
            )
        if outcome.built is None:
            return (
                f"{prefix}No code graph yet. A local build was started in the background "
                "(no model call); graph tools will work once it finishes."
            )
        return (
            f"{prefix}Code graph was built at {outcome.built[:12]}, HEAD is "
            f"{(outcome.head or '?')[:12]}. A local refresh was started in the background "
            "(no model call); graph tools answer from the older graph until it finishes."
        )
    if decision is Decision.RUNNING:
        return f"{prefix}Code graph is out of date; a background refresh is already running ({outcome.detail})."
    if decision is Decision.BUSY:
        return (
            f"{prefix}Code graph is out of date; {outcome.detail}. "
            "This repository's refresh will be requested at a later session start."
        )
    if decision is Decision.COOLDOWN:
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
    if args.action == "run":
        return run_worker(args.repo_root, key=args.key)
    outcome = request_refresh(args.repo_root, allow_build=True)
    line = describe(outcome, args.repo_root)
    if outcome.decision is Decision.DISABLED:
        line = "[agent-harness] Automatic graph refresh is off; switch it on with: python graph_auto.py enable"
    if line:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
