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
  `key_command`, and hands graphify an environment with every `*_API_KEY` and
  `HARNESS_GRAPH_BACKEND` removed (`local_only_env`).
* **One at a time.** A lock file in `graphify-out/` is created with
  `O_EXCL`; a lock is live while it is younger than `LOCK_STALE_SECONDS` and
  its process still exists. A failed attempt is not repeated for the same
  HEAD for `RETRY_AFTER_SECONDS`; a successful one is not repeated for the
  same HEAD at all (the session is told instead).
* **Degrades to a message.** Missing graphify, a spawn failure or an output
  folder git does not ignore each become one explanatory line, never an
  exception.
* **Independent of the working tree.** Uncommitted edits neither trigger nor
  suppress a refresh; only the commit gap does.

Opt out with `AGENT_HARNESS_GRAPH_AUTO=0` (also `off`, `false`, `no`).

State lives beside the graph, inside `graphify-out/`: `.auto-refresh.json`
(last attempt), `.auto-refresh.lock` (a running worker) and
`.auto-refresh.log` (graphify's output).

Usage (the worker and a manual retry):
    python graph_auto.py run <repo-root>
    python graph_auto.py request <repo-root>
"""

from __future__ import annotations

import argparse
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

from harness import atomicwrite, graph_location, graph_refresh, pathsafe, procinfo

log = logging.getLogger(__name__)

DISABLE_ENV = "AGENT_HARNESS_GRAPH_AUTO"
_DISABLED_VALUES = frozenset({"0", "off", "false", "no"})

STATE_NAME = ".auto-refresh.json"
LOCK_NAME = ".auto-refresh.lock"
LOG_NAME = ".auto-refresh.log"

WORKER_TIMEOUT_SECONDS = 1800
LOCK_STALE_SECONDS = WORKER_TIMEOUT_SECONDS + 300
RETRY_AFTER_SECONDS = 3600

HARNESS_ROOT = Path(__file__).resolve().parent.parent

_IS_WINDOWS = sys.platform == "win32"
_TAIL_BYTES = 8 * 1024
_BUILT_RE = re.compile(r'"built_at_commit"\s*:\s*"([0-9a-fA-F]{7,64})"')
_ERROR_MAX_CHARS = 300
_GIT_TIMEOUT_SECONDS = 10
_UNPARSEABLE_LOCK_GRACE_SECONDS = 30

# Runs in the detached child. The harness root goes first on sys.path so a
# `harness` directory in the caller's working directory can never shadow it.
_BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from harness import graph_auto; "
    "raise SystemExit(graph_auto.main(['run', sys.argv[2]]))"
)


class Decision(str, Enum):
    STARTED = "started"
    RUNNING = "running"
    COOLDOWN = "cooldown"
    NOT_NEEDED = "not_needed"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class Outcome:
    decision: Decision
    detail: str = ""
    built: str | None = None
    head: str | None = None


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


def _disabled() -> bool:
    return os.environ.get(DISABLE_ENV, "").strip().lower() in _DISABLED_VALUES


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pid_alive(pid: int) -> bool:
    """Whether a process with this PID exists (age-only where procinfo has no probe)."""
    if not (_IS_WINDOWS or sys.platform == "darwin" or sys.platform.startswith("linux")):
        return True
    return procinfo.process_identity(pid) is not None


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
    pid = info.get("pid")
    if not isinstance(started, (int, float)) or now - started >= LOCK_STALE_SECONDS:
        return None
    if isinstance(pid, int) and not _pid_alive(pid):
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


def _cooldown(state: dict | None, head: str | None, reason: str, now: float) -> Outcome | None:
    if state is None or head is None or state.get("head") != head:
        return None
    if state.get("ok") is True:
        still = "is still missing" if reason == "missing" else "still reports an older commit"
        return Outcome(
            Decision.COOLDOWN,
            f"the refresh for this commit already ran and the graph {still}",
        )
    finished = state.get("finished_at")
    if isinstance(finished, (int, float)) and now - finished < RETRY_AFTER_SECONDS:
        return Outcome(Decision.COOLDOWN, str(state.get("error") or "unknown error"))
    return None


def request_refresh(
    repo_root: Path,
    *,
    allow_build: bool = False,
    now: float | None = None,
    spawn: Callable[[Path], None] | None = None,
) -> Outcome:
    """Start a background refresh when the graph needs one. Never raises."""
    try:
        return _request_refresh(repo_root, allow_build, now, spawn)
    except Exception as exc:  # noqa: BLE001 -- a graph check must never fail a session
        return Outcome(Decision.UNAVAILABLE, f"{type(exc).__name__}: {exc}")


def _request_refresh(
    repo_root: Path, allow_build: bool, now: float | None, spawn: Callable[[Path], None] | None,
) -> Outcome:
    current = time.time() if now is None else now
    needed, reason, built, head = assess(repo_root)
    if _disabled():
        return Outcome(Decision.DISABLED, built=built, head=head)
    if not needed or (reason == "missing" and not allow_build):
        return Outcome(Decision.NOT_NEEDED, built=built, head=head)
    if reason == "missing" and not _output_ignored(repo_root):
        return Outcome(
            Decision.UNAVAILABLE,
            "the output folder graphify-out/ is not ignored by git, so an automatic "
            "build could end up committed; `agent-harness-enroll` adds the exclusion",
            built=built, head=head,
        )

    out = repo_root / "graphify-out"
    lock = _lock_info(out / LOCK_NAME, current)
    if lock is not None:
        return Outcome(Decision.RUNNING, _since(lock.get("started_at")), built, head)
    held = _cooldown(_read_json(out / STATE_NAME), head, reason, current)
    if held is not None:
        return Outcome(held.decision, held.detail, built, head)

    try:
        (spawn or _spawn_worker)(repo_root)
    except OSError as exc:
        return Outcome(Decision.UNAVAILABLE, f"could not start the background refresh: {exc}", built, head)
    return Outcome(Decision.STARTED, reason, built, head)


def _spawn_worker(repo_root: Path) -> None:
    """Start the detached worker and return without waiting for it."""
    argv = [sys.executable, "-c", _BOOTSTRAP, str(HARNESS_ROOT), str(repo_root)]
    common = {
        "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL, "close_fds": True,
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
    """A copy of `environ` with every model credential and backend choice removed."""
    env = {
        name: value for name, value in environ.items()
        if name != "HARNESS_GRAPH_BACKEND" and not name.endswith("_API_KEY")
    }
    env["GRAPHIFY_VIZ_NODE_LIMIT"] = graph_refresh.VIZ_NODE_LIMIT
    return env


def _run_local_refresh(repo_root: Path) -> None:
    """The AST-only update. Raises RuntimeError on any failure."""
    status = graph_refresh.detect_graphify()
    if not status.available:
        raise RuntimeError(
            f"graphify is not installed or not runnable ({status.error or 'unknown error'}); "
            "install the `graphifyy` distribution, or with pipx run "
            "`pipx inject agent-harness-kit graphifyy`"
        )
    out = repo_root / "graphify-out"
    out.mkdir(parents=True, exist_ok=True)
    cmd = graph_refresh.build_graphify_command("update", repo_root, graph_refresh.AUTO_BACKEND)
    with (out / LOG_NAME).open("ab") as log_file:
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
        raise RuntimeError(f"graphify update failed (exit {result.returncode}); see {LOG_NAME}")
    graph_refresh.update_semantic_index(repo_root)


def _one_line(exc: BaseException) -> str:
    text = " ".join(str(exc.code if isinstance(exc, SystemExit) else exc).split())
    return (text or type(exc).__name__)[:_ERROR_MAX_CHARS]


def _acquire_lock(lock_path: Path, head: str | None, now: float) -> bool:
    """Create the lock exclusively; take over a stale one once."""
    for _attempt in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if _lock_info(lock_path, now) is not None:
                return False
            try:
                lock_path.unlink(missing_ok=True)
            except OSError:
                return False
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"pid": os.getpid(), "started_at": now, "head": head}, fh)
        return True
    return False


def _write_state(path: Path, state: dict) -> None:
    with atomicwrite.atomic_sibling(path) as tmp:
        tmp.write_text(json.dumps(state), encoding="utf-8")


def run_worker(
    repo_root: Path,
    *,
    runner: Callable[[Path], None] | None = None,
    now: float | None = None,
) -> int:
    """Run one refresh under the lock and record it. Returns 0 or 1; never raises."""
    try:
        return _run_worker(repo_root, runner or _run_local_refresh, now)
    except Exception as exc:  # noqa: BLE001 -- the worker has no one to report to
        log.warning("automatic graph refresh failed unexpectedly: %s", exc)
        return 1


def _run_worker(repo_root: Path, runner: Callable[[Path], None], now: float | None) -> int:
    out = repo_root / "graphify-out"
    out.mkdir(parents=True, exist_ok=True)
    started = time.time() if now is None else now
    head = graph_location.git_head(repo_root)
    lock = out / LOCK_NAME
    if not _acquire_lock(lock, head, started):
        return 0
    error = ""
    try:
        try:
            runner(repo_root)
        except (Exception, SystemExit) as exc:  # noqa: BLE001 -- recorded, not raised
            error = _one_line(exc)
        finished = time.time() if now is None else now
        _write_state(out / STATE_NAME, {
            "head": head, "started_at": started, "finished_at": finished,
            "ok": not error, "error": error, "seconds": round(finished - started, 1),
        })
    finally:
        lock.unlink(missing_ok=True)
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
    if decision is Decision.COOLDOWN:
        return (
            f"{prefix}Code graph is out of date and the last automatic refresh did not fix it: "
            f"{outcome.detail}. Retry by hand with:\n  {_manual_command(repo_root)}"
        )
    if decision is Decision.UNAVAILABLE:
        return (
            f"{prefix}Automatic code graph refresh is unavailable: {outcome.detail}. "
            f"Run it by hand with:\n  {_manual_command(repo_root)}"
        )
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local-only background refresh of the code graph.")
    parser.add_argument("action", choices=("run", "request"))
    parser.add_argument("repo_root", type=Path)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.action == "run":
        return run_worker(args.repo_root)
    line = describe(request_refresh(args.repo_root, allow_build=True), args.repo_root)
    if line:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
