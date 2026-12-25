"""Tests for harness.graph_auto: the detached, local-only background refresh.

No test here runs a real graphify or touches the network. Git is real (a
throwaway `git init` repository); the worker, the spawner and the clock are
injected. The one exception to both is the last test, which starts a real
detached worker and polls (sleeping) for its record.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness import graph_auto, graph_location, graph_refresh, memory_store, procinfo
from harness.graph_auto import Decision

AUTO_ENV = "AGENT_HARNESS_GRAPH_AUTO"
NOW = 1_800_000_000.0
STALE_BUILT = "d" * 40


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(AUTO_ENV, "1")  # switched on; the switch tests change it
    monkeypatch.delenv("HARNESS_GRAPH_BACKEND", raising=False)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=30,
    )
    return result.stdout.strip()


def _repo(root: Path, *, ignore_output: bool = True) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    (root / "app.py").write_text("print('hi')\n", encoding="utf-8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-q", "-m", "init")
    if ignore_output:
        exclude = root / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text("graphify-out/\n", encoding="utf-8")
    return _git(root, "rev-parse", "HEAD")


def _graph(root: Path, built: str | None) -> Path:
    out = root / "graphify-out"
    out.mkdir(parents=True, exist_ok=True)
    payload: dict = {"nodes": [], "links": []}
    if built is not None:
        payload["built_at_commit"] = built
    path = out / "graph.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _sdir() -> Path:
    """The machine-wide folder the refresh keeps its lock, state and logs in."""
    return Path.home() / ".agent-harness" / "graph-auto"


def _lock_path() -> Path:
    return _sdir() / "refresh.lock"


def _repo_dir(root: Path) -> Path:
    return _sdir() / memory_store.project_id_for(root)


def _log_path(root: Path) -> Path:
    return _repo_dir(root) / "refresh.log"


def _write_lock(
    root: Path | None = None, *, started_at: float, pid: int = 4242, head: str = "h",
    create_time: float | None = None,
) -> Path:
    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict = {"pid": pid, "started_at": started_at, "head": head}
    if root is not None:
        payload["repo"] = str(root)
    if create_time is not None:
        payload["create_time"] = create_time
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _own_identity() -> procinfo.ProcessIdentity:
    identity = procinfo.process_identity(os.getpid())
    if identity is None:
        pytest.skip("this platform has no process identity probe")
    return identity


def _write_state(root: Path, **fields: object) -> Path:
    path = _repo_dir(root) / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fields), encoding="utf-8")
    return path


def _state(root: Path) -> dict:
    return json.loads((_repo_dir(root) / "state.json").read_text(encoding="utf-8"))


# --- read_built_commit ----------------------------------------------------------


def test_read_built_commit_reads_the_tail_without_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = "ab12cd34" + "0" * 32
    nodes = [{"id": f"n{i}", "label": "x" * 40} for i in range(3000)]
    path = tmp_path / "graph.json"
    path.write_text(json.dumps({"nodes": nodes, "links": [], "built_at_commit": sha}), encoding="utf-8")
    assert path.stat().st_size > 100 * 1024

    def no_parse(_path: Path) -> dict:
        raise AssertionError("the large file must not be parsed")

    monkeypatch.setattr(graph_location, "load_graph_metadata", no_parse)
    assert graph_auto.read_built_commit(path) == sha


def test_read_built_commit_falls_back_to_parsing_when_key_is_not_in_the_tail(tmp_path: Path) -> None:
    sha = "1234567" + "a" * 33
    nodes = [{"id": f"n{i}", "label": "x" * 40} for i in range(1000)]
    path = tmp_path / "graph.json"
    path.write_text(json.dumps({"built_at_commit": sha, "nodes": nodes, "links": []}), encoding="utf-8")
    assert path.stat().st_size > 8 * 1024
    assert graph_auto.read_built_commit(path) == sha


def test_read_built_commit_is_none_for_garbage_and_missing(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("not json at all", encoding="utf-8")
    assert graph_auto.read_built_commit(bad) is None
    assert graph_auto.read_built_commit(tmp_path / "absent.json") is None


# --- assess ------------------------------------------------------------------------


def test_assess_reports_stale_and_current(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    assert graph_auto.assess(tmp_path) == (True, "stale", STALE_BUILT, head)
    _graph(tmp_path, head)
    assert graph_auto.assess(tmp_path) == (False, "current", head, head)
    _graph(tmp_path, head[:12])  # a short prefix counts as the same commit
    assert graph_auto.assess(tmp_path)[:2] == (False, "current")


def test_assess_missing_invalid_and_unknown(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    assert graph_auto.assess(tmp_path) == (True, "missing", None, head)

    (tmp_path / "graphify-out").mkdir()
    (tmp_path / "graphify-out" / "graph.json").write_text("{truncated", encoding="utf-8")
    assert graph_auto.assess(tmp_path)[:2] == (True, "invalid")

    _graph(tmp_path, None)
    assert graph_auto.assess(tmp_path)[:2] == (False, "unknown")


def test_assess_is_unknown_when_git_cannot_answer(tmp_path: Path) -> None:
    _graph(tmp_path, STALE_BUILT)  # not a git repository
    assert graph_auto.assess(tmp_path)[:2] == (False, "unknown")


def test_assess_ignores_a_dirty_working_tree(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    (tmp_path / "app.py").write_text("print('edited')\n", encoding="utf-8")
    _graph(tmp_path, STALE_BUILT)
    assert graph_auto.assess(tmp_path)[:2] == (True, "stale")
    _graph(tmp_path, head)
    assert graph_auto.assess(tmp_path)[:2] == (False, "current")


# --- request_refresh ---------------------------------------------------------------


def _request(
    root: Path, calls: list[Path], keys: list[str] | None = None, **kwargs: object
) -> graph_auto.Outcome:
    def spawn(spawned_root: Path, key: str) -> None:
        calls.append(spawned_root)
        if keys is not None:
            keys.append(key)

    return graph_auto.request_refresh(root, now=NOW, spawn=spawn, **kwargs)  # type: ignore[arg-type]


def test_stale_graph_starts_exactly_one_refresh(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    calls: list[Path] = []
    outcome = _request(tmp_path, calls)
    assert outcome.decision is Decision.STARTED
    assert (outcome.built, outcome.head) == (STALE_BUILT, head)
    assert calls == [tmp_path]


def test_current_graph_is_not_needed(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, head)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.NOT_NEEDED
    assert calls == []


def test_live_lock_means_running_and_no_spawn(tmp_path: Path) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_lock(tmp_path, started_at=NOW - 10)  # no identity fields: age decides
    calls: list[Path] = []
    outcome = _request(tmp_path, calls)
    assert outcome.decision is Decision.RUNNING
    assert outcome.detail.startswith("since ")
    assert calls == []


def test_lock_older_than_the_stale_limit_is_ignored(tmp_path: Path) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.STARTED
    assert calls == [tmp_path]


# --- lock identity (real process probes, nothing mocked away) ----------------------


def test_lock_naming_this_process_is_live(tmp_path: Path) -> None:
    identity = _own_identity()
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_lock(tmp_path, started_at=NOW - 10, pid=identity.pid, create_time=identity.create_time)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.RUNNING
    assert calls == []


def test_lock_with_a_reused_pid_is_stale(tmp_path: Path) -> None:
    identity = _own_identity()
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_lock(tmp_path, started_at=NOW - 10, pid=identity.pid,
                create_time=identity.create_time + 12345.0)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.STARTED
    assert calls == [tmp_path]


def test_unknown_process_state_keeps_a_young_lock_and_drops_an_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    monkeypatch.setattr(graph_auto.procinfo, "process_state", lambda identity: "unknown")
    _write_lock(tmp_path, started_at=NOW - 10, pid=7, create_time=1.0)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.RUNNING
    assert calls == []
    _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1, pid=7, create_time=1.0)
    assert _request(tmp_path, calls).decision is Decision.STARTED
    assert calls == [tmp_path]


def test_failed_attempt_for_the_same_head_is_in_cooldown(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_state(tmp_path, head=head, ok=False, error="graphify update failed (exit 2)",
                 started_at=NOW - 100, finished_at=NOW - 60, seconds=40)
    calls: list[Path] = []
    outcome = _request(tmp_path, calls)
    assert outcome.decision is Decision.COOLDOWN
    assert "graphify update failed (exit 2)" in outcome.detail
    assert calls == []


def test_failed_attempt_is_retried_once_head_moves(tmp_path: Path) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_state(tmp_path, head="e" * 40, ok=False, error="boom",
                 started_at=NOW - 100, finished_at=NOW - 60, seconds=40)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.STARTED
    assert calls == [tmp_path]


def test_failed_attempt_is_retried_after_the_cooldown(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    finished = NOW - graph_auto.RETRY_AFTER_SECONDS - 1
    _write_state(tmp_path, head=head, ok=False, error="boom",
                 started_at=finished - 5, finished_at=finished, seconds=5)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.STARTED
    assert calls == [tmp_path]


def test_successful_attempt_that_left_the_graph_stale_is_cooldown(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_state(tmp_path, head=head, ok=True, error="",
                 started_at=NOW - 500, finished_at=NOW - 400, seconds=100)
    calls: list[Path] = []
    outcome = _request(tmp_path, calls)
    assert outcome.decision is Decision.COOLDOWN
    assert "already ran" in outcome.detail
    assert calls == []


def test_env_switch_disables_the_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    calls: list[Path] = []
    for value in ("0", "off", "FALSE", "No"):
        monkeypatch.setenv(AUTO_ENV, value)
        assert _request(tmp_path, calls).decision is Decision.DISABLED
    assert calls == []


def _switch_file() -> Path:
    return Path.home() / ".agent-harness" / "graph-auto" / "enabled"


def test_the_refresh_is_off_without_the_env_value_or_the_switch_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    monkeypatch.delenv(AUTO_ENV, raising=False)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.DISABLED
    monkeypatch.setenv(AUTO_ENV, "maybe")  # not a recognised value: the file decides
    assert _request(tmp_path, calls).decision is Decision.DISABLED
    assert calls == []


def test_switch_resolution_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(AUTO_ENV, raising=False)
    assert graph_auto.switch_status()[0] is False
    _switch_file().parent.mkdir(parents=True)
    _switch_file().write_text("", encoding="utf-8")
    assert graph_auto.switch_status()[0] is True
    for value in ("0", "off", "false", "no", " OFF "):
        monkeypatch.setenv(AUTO_ENV, value)
        assert graph_auto.switch_status()[0] is False
    _switch_file().unlink()
    for value in ("1", "on", "true", "YES"):
        monkeypatch.setenv(AUTO_ENV, value)
        assert graph_auto.switch_status()[0] is True


def test_enable_disable_and_status_commands(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(AUTO_ENV, raising=False)
    assert graph_auto.main(["status"]) == 0
    off = capsys.readouterr().out
    assert "off" in off.lower() and "graph-auto" in off
    assert not _switch_file().exists()

    assert graph_auto.main(["enable"]) == 0
    capsys.readouterr()
    assert _switch_file().is_file()
    assert graph_auto.main(["status"]) == 0
    assert "on" in capsys.readouterr().out.lower()

    monkeypatch.setenv(AUTO_ENV, "0")
    assert graph_auto.main(["status"]) == 0
    forced = capsys.readouterr().out
    assert "off" in forced.lower() and AUTO_ENV in forced
    monkeypatch.delenv(AUTO_ENV)

    assert graph_auto.main(["disable"]) == 0
    capsys.readouterr()
    assert not _switch_file().exists()
    assert graph_auto.main(["disable"]) == 0  # already off is not an error


def test_missing_graph_is_not_built_unless_allowed(tmp_path: Path) -> None:
    _repo(tmp_path)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.NOT_NEEDED
    assert calls == []


def test_missing_graph_is_built_when_allowed_and_output_is_ignored(tmp_path: Path) -> None:
    _repo(tmp_path, ignore_output=True)
    calls: list[Path] = []
    assert _request(tmp_path, calls, allow_build=True).decision is Decision.STARTED
    assert calls == [tmp_path]


def test_missing_graph_is_not_built_into_a_visible_output_folder(tmp_path: Path) -> None:
    _repo(tmp_path, ignore_output=False)
    calls: list[Path] = []
    outcome = _request(tmp_path, calls, allow_build=True)
    assert outcome.decision is Decision.UNAVAILABLE
    assert "not ignored" in outcome.detail
    assert "agent-harness-enroll" in outcome.detail and ".git/info/exclude" in outcome.detail
    assert ".gitignore" not in outcome.detail
    assert calls == []
    line = graph_auto.describe(outcome, tmp_path)
    assert line is not None and " run " not in line  # the manual command skips this guard


def test_stale_graph_with_a_visible_output_folder_is_refused(tmp_path: Path) -> None:
    _repo(tmp_path, ignore_output=False)
    _graph(tmp_path, STALE_BUILT)
    calls: list[Path] = []
    outcome = _request(tmp_path, calls)
    assert outcome.decision is Decision.UNAVAILABLE
    assert "not ignored" in outcome.detail
    assert calls == []


def test_invalid_graph_with_a_visible_output_folder_is_refused(tmp_path: Path) -> None:
    _repo(tmp_path, ignore_output=False)
    (tmp_path / "graphify-out").mkdir()
    (tmp_path / "graphify-out" / "graph.json").write_text("{truncated", encoding="utf-8")
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.UNAVAILABLE
    assert calls == []


def test_symlinked_output_folder_is_refused(tmp_path: Path) -> None:
    _repo(tmp_path)
    elsewhere = tmp_path.parent / (tmp_path.name + "-elsewhere")
    elsewhere.mkdir()
    (elsewhere / "graph.json").write_text(
        json.dumps({"nodes": [], "links": [], "built_at_commit": STALE_BUILT}), encoding="utf-8"
    )
    try:
        (tmp_path / "graphify-out").symlink_to(elsewhere, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this OS refuses to create symlinks here")
    calls: list[Path] = []
    outcome = _request(tmp_path, calls)
    assert outcome.decision is Decision.UNAVAILABLE
    assert "symbolic link" in outcome.detail
    assert calls == []


def test_symlinked_graph_file_is_refused(tmp_path: Path) -> None:
    _repo(tmp_path)
    out = tmp_path / "graphify-out"
    out.mkdir()
    target = tmp_path / "real.json"
    target.write_text(json.dumps({"nodes": [], "links": [], "built_at_commit": STALE_BUILT}), encoding="utf-8")
    try:
        (out / "graph.json").symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("this OS refuses to create symlinks here")
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.UNAVAILABLE
    assert calls == []


# --- attempts are recorded before they can die; cooldown arithmetic ----------------


def test_two_requests_in_a_row_spawn_once(tmp_path: Path) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.STARTED
    second = _request(tmp_path, calls)
    assert second.decision is Decision.RUNNING
    assert "starting" in second.detail
    assert calls == [tmp_path]


def test_worker_records_its_start_before_it_runs(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    seen: list[dict] = []

    def runner(root: Path) -> None:
        seen.append(_state(root))

    assert graph_auto.run_worker(tmp_path, runner=runner, now=NOW) == 0
    assert seen[0]["head"] == head and seen[0]["started_at"] == NOW
    assert seen[0]["finished_at"] is None and seen[0]["ok"] is None


def test_worker_killed_after_it_started_is_a_cooldown_then_retried(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_state(tmp_path, head=head, started_at=NOW - 100, finished_at=None, ok=None)
    calls: list[Path] = []
    outcome = _request(tmp_path, calls)
    assert outcome.decision is Decision.COOLDOWN
    assert "did not finish" in outcome.detail
    assert calls == []

    _write_state(tmp_path, head=head, finished_at=None, ok=None,
                 started_at=NOW - graph_auto.RETRY_AFTER_SECONDS - 1)
    assert _request(tmp_path, calls).decision is Decision.STARTED
    assert calls == [tmp_path]


def test_young_unfinished_attempt_is_starting_not_a_second_spawn(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_state(tmp_path, head=head, started_at=NOW - 5, finished_at=None, ok=None)
    calls: list[Path] = []
    outcome = _request(tmp_path, calls)
    assert outcome.decision is Decision.RUNNING and "starting" in outcome.detail
    assert calls == []


def test_repository_without_commits_does_not_respawn_every_session(tmp_path: Path) -> None:
    tmp_path.mkdir(exist_ok=True)
    _git(tmp_path, "init", "-q")
    exclude = tmp_path / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("graphify-out/\n", encoding="utf-8")
    calls: list[Path] = []
    assert _request(tmp_path, calls, allow_build=True).decision is Decision.STARTED
    assert _request(tmp_path, calls, allow_build=True).decision is Decision.RUNNING
    assert calls == [tmp_path]


def test_worker_records_a_repository_without_commits_under_a_stable_key(tmp_path: Path) -> None:
    tmp_path.mkdir(exist_ok=True)
    _git(tmp_path, "init", "-q")
    assert graph_auto.run_worker(tmp_path, runner=lambda root: None, now=NOW) == 0
    assert _state(tmp_path)["head"] == "none"


def test_a_finish_time_in_the_future_is_not_a_cooldown(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_state(tmp_path, head=head, ok=False, error="boom",
                 started_at=NOW + 1000, finished_at=NOW + 1005, seconds=5)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.STARTED
    assert calls == [tmp_path]


def test_spawn_failure_degrades_to_unavailable(tmp_path: Path) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)

    def boom(_root: Path, _key: str) -> None:
        raise OSError("cannot start")

    outcome = graph_auto.request_refresh(tmp_path, now=NOW, spawn=boom)
    assert outcome.decision is Decision.UNAVAILABLE
    assert "cannot start" in outcome.detail


# --- run_worker ----------------------------------------------------------------------


def test_worker_success_writes_state_and_removes_the_lock(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    seen_lock: list[bool] = []

    def runner(root: Path) -> None:
        seen_lock.append(_lock_path().exists())
        _graph(root, head)

    assert graph_auto.run_worker(tmp_path, runner=runner, now=NOW) == 0
    assert seen_lock == [True]
    state = _state(tmp_path)
    assert state["ok"] is True and state["head"] == head
    assert not _lock_path().exists()
    assert graph_auto.assess(tmp_path)[:2] == (False, "current")


@pytest.mark.parametrize("exc", [RuntimeError("line one\nline two " + "x" * 400), SystemExit("update failed")])
def test_worker_failure_records_a_one_line_error(tmp_path: Path, exc: BaseException) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)

    def runner(_root: Path) -> None:
        raise exc

    assert graph_auto.run_worker(tmp_path, runner=runner, now=NOW) == 1
    state = _state(tmp_path)
    assert state["ok"] is False
    assert state["error"] and "\n" not in state["error"] and len(state["error"]) <= 300
    assert not _lock_path().exists()


def test_second_worker_backs_off_while_the_lock_is_live(tmp_path: Path) -> None:
    _repo(tmp_path)
    lock = _write_lock(tmp_path, started_at=NOW - 10)

    def runner(_root: Path) -> None:
        raise AssertionError("must not run while another worker holds the lock")

    assert graph_auto.run_worker(tmp_path, runner=runner, now=NOW) == 0
    assert lock.exists()  # the other worker's lock is left alone


def test_worker_takes_over_a_stale_lock(tmp_path: Path) -> None:
    _repo(tmp_path)
    _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1)
    ran: list[Path] = []
    assert graph_auto.run_worker(tmp_path, runner=ran.append, now=NOW) == 0
    assert ran == [tmp_path]
    assert not _lock_path().exists()
    leftovers = [p.name for p in _sdir().iterdir() if p.name.startswith("refresh.lock")]
    assert leftovers == []  # no guard file stays behind


def _takeover_guard(_root: Path) -> Path:
    return _lock_path().with_name("refresh.lock.takeover")


def test_a_lock_that_turns_live_during_takeover_is_never_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This worker judges the lock stale; before it acts, a rival finishes its
    own takeover and holds a live lock. The rival's lock must survive, on any
    filesystem (hard links may be unavailable)."""
    _repo(tmp_path)
    lock = _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1)
    real_lock_info = graph_auto._lock_info
    calls: list[Path] = []

    def stale_then_rival_takes_over(path: Path, now: float) -> dict | None:
        calls.append(path)
        if len(calls) == 1:
            verdict = real_lock_info(path, now)  # the stale lock, read honestly
            _write_lock(tmp_path, started_at=NOW - 1, pid=999, head="rival")
            return verdict
        return real_lock_info(path, now)

    def no_hard_links(src: object, dst: object) -> None:
        raise OSError("hard links are not supported here")

    monkeypatch.setattr(graph_auto, "_lock_info", stale_then_rival_takes_over)
    monkeypatch.setattr(graph_auto.os, "link", no_hard_links)
    ran: list[Path] = []
    assert graph_auto.run_worker(tmp_path, runner=ran.append, now=NOW) == 0
    assert ran == []
    assert json.loads(lock.read_text(encoding="utf-8"))["head"] == "rival"


def test_a_second_worker_does_not_take_over_while_another_is_taking_over(tmp_path: Path) -> None:
    """However long the first one has been at it: the guard has no age."""
    _repo(tmp_path)
    lock = _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1)
    guard = _takeover_guard(tmp_path)
    ran: list[Path] = []
    with memory_store.held_file(guard) as held:
        assert held
        long_ago = time.time() - 3600
        os.utime(guard, (long_ago, long_ago))
        assert graph_auto.run_worker(tmp_path, runner=ran.append, now=NOW) == 0
        assert ran == [] and lock.exists()
    assert graph_auto.run_worker(tmp_path, runner=ran.append, now=NOW) == 0
    assert ran == [tmp_path]


@pytest.mark.parametrize("age", [31, 3600, -3600])
def test_a_guard_file_left_behind_never_blocks(tmp_path: Path, age: int) -> None:
    _repo(tmp_path)
    _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1)
    guard = _takeover_guard(tmp_path)
    guard.write_text("", encoding="utf-8")
    os.utime(guard, (time.time() - age, time.time() - age))
    ran: list[Path] = []
    assert graph_auto.run_worker(tmp_path, runner=ran.append, now=NOW) == 0
    assert ran == [tmp_path]


def test_takeover_loses_when_a_rival_creates_the_lock_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stale lock is gone and a rival creates its own before this worker
    does: this worker backs off and leaves the rival's lock alone."""
    _repo(tmp_path)
    lock = _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1)
    real_open = os.open

    def rival_creates_it_first(path: object, flags: int, *args: object) -> int:
        if Path(str(path)) == lock and not lock.exists():
            _write_lock(tmp_path, started_at=NOW - 1, pid=999, head="rival")
        return real_open(path, flags, *args)

    monkeypatch.setattr(graph_auto.os, "open", rival_creates_it_first)
    ran: list[Path] = []
    assert graph_auto.run_worker(tmp_path, runner=ran.append, now=NOW) == 0
    assert ran == []
    assert json.loads(lock.read_text(encoding="utf-8"))["head"] == "rival"


def test_a_takeover_never_removes_a_lock_that_a_rival_made_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock is released before this worker has the guard, so there is none left to
    remove. A rival that needs no guard to create one may do so at any moment."""
    lock = _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1)
    guard, unlink = graph_auto._takeover_guard, Path.unlink
    took: list[bool] = []

    def released_first(path: Path) -> contextlib.AbstractContextManager[bool]:
        unlink(path)
        return guard(path)

    def rival_creates_one_first(path: Path, missing_ok: bool = False) -> None:
        if path == lock:
            took.append(graph_auto._create_lock(path, "rival", NOW, tmp_path))
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(graph_auto, "_takeover_guard", released_first)
    monkeypatch.setattr(Path, "unlink", rival_creates_one_first)
    took.append(graph_auto._acquire_lock(lock, "k", NOW, tmp_path))
    assert took.count(True) == 1


def test_a_takeover_cannot_land_while_the_lock_is_being_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It would land between the reading and the deleting, and its lock be the one deleted."""
    lock = _lock_path()
    lock.parent.mkdir(parents=True)
    began = NOW - graph_auto.LOCK_HARD_CAP_SECONDS - 1
    assert graph_auto._create_lock(lock, "k", began, tmp_path)
    read = graph_auto._read_json
    took: list[bool] = []

    def rival_after_the_reading(path: Path) -> dict | None:
        found = read(path)
        monkeypatch.setattr(graph_auto, "_read_json", read)
        took.append(graph_auto._acquire_lock(lock, "rival", NOW, tmp_path))
        return found

    monkeypatch.setattr(graph_auto, "_read_json", rival_after_the_reading)
    graph_auto._release_lock(lock, began)
    assert took == [False] and not lock.exists()


def test_a_lock_is_left_while_another_worker_may_be_taking_it_over(tmp_path: Path) -> None:
    lock = _lock_path()
    lock.parent.mkdir(parents=True)
    assert graph_auto._create_lock(lock, "k", NOW, tmp_path)
    with graph_auto._takeover_guard(lock) as held:
        assert held
        graph_auto._release_lock(lock, NOW)
    assert lock.exists()


@pytest.mark.parametrize("same_pid", [False, True])
def test_worker_never_deletes_a_lock_that_is_no_longer_its_own(tmp_path: Path, same_pid: bool) -> None:
    _repo(tmp_path)
    lock = _lock_path()

    def runner(root: Path) -> None:
        _write_lock(root, started_at=NOW + 5, pid=os.getpid() if same_pid else 999, head="rival")

    assert graph_auto.run_worker(tmp_path, runner=runner, now=NOW) == 0
    assert json.loads(lock.read_text(encoding="utf-8"))["head"] == "rival"


# --- the local-only graphify step -------------------------------------------------------


def _patch_graphify(monkeypatch: pytest.MonkeyPatch, *, available: bool = True) -> dict:
    seen: dict = {"runs": [], "index": []}
    monkeypatch.setattr(
        graph_refresh, "detect_graphify",
        lambda: graph_refresh.GraphifyStatus(available, "1.0" if available else None,
                                            None if available else "No module named graphify"),
    )
    monkeypatch.setattr(graph_refresh, "update_semantic_index", seen["index"].append)

    def fail(*_a: object, **_k: object) -> None:
        raise AssertionError("a key lookup must never happen in a local refresh")

    for name in ("ensure_api_key", "scoped_api_key", "load_user_config"):
        monkeypatch.setattr(graph_refresh, name, fail)
    return seen


def test_local_refresh_runs_one_keyless_update(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_graphify(monkeypatch)
    monkeypatch.setenv("HARNESS_GRAPH_BACKEND", "nvidia-nim")
    monkeypatch.setenv("NVIDIA_API_KEY", "k1")
    monkeypatch.setenv("OPENAI_API_KEY", "k2")

    def fake_run(cmd, **kwargs):  # noqa: ANN001
        seen["runs"].append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(graph_auto.subprocess, "run", fake_run)
    graph_auto._run_local_refresh(tmp_path)

    assert len(seen["runs"]) == 1
    cmd, kwargs = seen["runs"][0]
    assert cmd == [sys.executable, "-P", "-m", "graphify", "update", str(tmp_path)]
    assert "--backend" not in cmd
    env = kwargs["env"]
    assert "HARNESS_GRAPH_BACKEND" not in env
    assert not [name for name in env if name.endswith("_API_KEY")]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["timeout"] == graph_auto.WORKER_TIMEOUT_SECONDS
    assert seen["index"] == []  # no semantic index exists for this graph: nothing to update
    assert graph_auto._run_local_refresh(tmp_path) == "skipped"


def _index_dir(root: Path) -> Path:
    path = root / "graphify-out" / "semantic-index"
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_existing_index_is_updated_in_a_filtered_child_with_a_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _patch_graphify(monkeypatch)
    _index_dir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "k2")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "t")

    def fake_run(cmd, **kwargs):  # noqa: ANN001
        seen["runs"].append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(graph_auto.subprocess, "run", fake_run)
    assert graph_auto._run_local_refresh(tmp_path) == "updated"

    assert seen["index"] == []  # never in-process
    update, child = seen["runs"]
    assert update[0][3] == "graphify" and update[0][4] == "update"
    assert child[0][:3] == [sys.executable, "-P", "-c"]
    assert child[0][-2:] == [str(graph_auto.HARNESS_ROOT), str(tmp_path)]
    env = child[1]["env"]
    assert "OPENAI_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
    assert child[1]["stdin"] is subprocess.DEVNULL
    assert 60 <= child[1]["timeout"] <= graph_auto.WORKER_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    ("child_result", "expected"),
    [(subprocess.CompletedProcess([], 1), "failed"), (subprocess.TimeoutExpired([], 60), "timeout")],
)
def test_index_failure_or_timeout_never_fails_the_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child_result: object, expected: str
) -> None:
    _patch_graphify(monkeypatch)
    _index_dir(tmp_path)

    def fake_run(cmd, **kwargs):  # noqa: ANN001
        if cmd[2] == "-c":
            if isinstance(child_result, BaseException):
                raise child_result
            return child_result
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(graph_auto.subprocess, "run", fake_run)
    assert graph_auto._run_local_refresh(tmp_path) == expected


def test_worker_records_the_index_status_and_stays_ok(tmp_path: Path) -> None:
    _repo(tmp_path)
    assert graph_auto.run_worker(tmp_path, runner=lambda root: "failed", now=NOW) == 0
    state = _state(tmp_path)
    assert state["ok"] is True and state["index"] == "failed"
    assert graph_auto.run_worker(tmp_path, runner=lambda root: None, now=NOW) == 0
    assert _state(tmp_path)["index"] == "skipped"


def test_worker_truncates_an_oversized_log(tmp_path: Path) -> None:
    _repo(tmp_path)
    log_path = _log_path(tmp_path)
    log_path.parent.mkdir(parents=True)
    log_path.write_bytes(b"x" * (300 * 1024))
    assert graph_auto.run_worker(tmp_path, runner=lambda root: None, now=NOW) == 0
    assert log_path.stat().st_size <= graph_auto.LOG_MAX_BYTES


def test_local_refresh_names_the_distribution_when_graphify_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_graphify(monkeypatch, available=False)
    with pytest.raises(RuntimeError, match=r'inject agent-harness-kit "graphifyy\[sql\]"'):
        graph_auto._run_local_refresh(tmp_path)


def test_local_refresh_failure_and_timeout_raise(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_graphify(monkeypatch)
    monkeypatch.setattr(
        graph_auto.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 3)
    )
    with pytest.raises(RuntimeError, match="exit 3"):
        graph_auto._run_local_refresh(tmp_path)

    def hang(cmd, **kw):  # noqa: ANN001
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    monkeypatch.setattr(graph_auto.subprocess, "run", hang)
    with pytest.raises(RuntimeError, match="timed out"):
        graph_auto._run_local_refresh(tmp_path)


def test_local_only_env_drops_model_credentials() -> None:
    env = graph_auto.local_only_env({
        "PATH": "/bin", "HARNESS_GRAPH_BACKEND": "openai", "OPENAI_API_KEY": "x",
        "NVIDIA_API_KEY": "y", "KEEP": "1",
    })
    assert env["PATH"] == "/bin" and env["KEEP"] == "1"
    assert "HARNESS_GRAPH_BACKEND" not in env
    assert not [name for name in env if name.endswith("_API_KEY")]
    assert env["GRAPHIFY_VIZ_NODE_LIMIT"] == graph_refresh.VIZ_NODE_LIMIT


def test_local_only_env_drops_anything_that_looks_like_a_credential() -> None:
    survivors = {
        "PATH": "/bin", "SYSTEMROOT": "C:/Windows", "TEMP": "/tmp", "HOME": "/home/u",
        "USERPROFILE": "C:/Users/u", "APPDATA": "C:/Users/u/AppData",
    }
    secrets = {
        "ANTHROPIC_AUTH_TOKEN": "a", "AWS_SECRET_ACCESS_KEY": "b",
        "GOOGLE_APPLICATION_CREDENTIALS": "c", "some_api_key": "d", "DB_PASSWORD": "e",
        "PGPASSWD": "f", "harness_graph_backend": "openai",
    }
    env = graph_auto.local_only_env({**survivors, **secrets})
    for name, value in survivors.items():
        assert env[name] == value
    assert not set(secrets) & set(env)


# --- spawning ------------------------------------------------------------------------------


class _FakePopen:
    calls: list[tuple[list[str], dict]] = []
    fail_first_with_breakaway = False

    def __init__(self, argv: list[str], **kwargs: object) -> None:
        flags = int(kwargs.get("creationflags", 0) or 0)  # type: ignore[call-overload]
        breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
        if self.fail_first_with_breakaway and flags & breakaway:
            self.calls.append((argv, kwargs))
            raise OSError("access denied")
        self.calls.append((argv, kwargs))


@pytest.fixture
def fake_popen(monkeypatch: pytest.MonkeyPatch) -> type[_FakePopen]:
    _FakePopen.calls = []
    _FakePopen.fail_first_with_breakaway = False
    monkeypatch.setattr(graph_auto.subprocess, "Popen", _FakePopen)
    return _FakePopen


def test_spawn_posix_is_detached_in_its_own_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_popen: type[_FakePopen]
) -> None:
    monkeypatch.setattr(graph_auto, "_IS_WINDOWS", False)
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("HARNESS_GRAPH_BACKEND", "openai")
    graph_auto._spawn_worker(tmp_path, "abc123")
    ((argv, kwargs),) = fake_popen.calls
    assert argv[:3] == [sys.executable, "-P", "-c"]
    assert argv[4:] == [str(graph_auto.HARNESS_ROOT), str(tmp_path), "abc123"]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL and kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["start_new_session"] is True
    assert kwargs["close_fds"] is True
    assert "creationflags" not in kwargs


def test_spawn_runs_in_the_state_folder_with_a_filtered_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_popen: type[_FakePopen]
) -> None:
    monkeypatch.setattr(graph_auto, "_IS_WINDOWS", False)
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("HARNESS_GRAPH_BACKEND", "openai")
    graph_auto._spawn_worker(tmp_path, "abc123")
    kwargs = fake_popen.calls[0][1]
    assert Path(kwargs["cwd"]) == _sdir() and _sdir().is_dir()  # not inside the repository
    env = kwargs["env"]
    assert "OPENAI_API_KEY" not in env and "HARNESS_GRAPH_BACKEND" not in env
    assert env["GRAPHIFY_VIZ_NODE_LIMIT"] == graph_refresh.VIZ_NODE_LIMIT


def test_spawn_windows_uses_creation_flags_and_retries_without_breakaway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_popen: type[_FakePopen]
) -> None:
    monkeypatch.setattr(graph_auto, "_IS_WINDOWS", True)
    fake_popen.fail_first_with_breakaway = True
    graph_auto._spawn_worker(tmp_path, "abc123")
    assert len(fake_popen.calls) == 2
    first, second = fake_popen.calls[0][1], fake_popen.calls[1][1]
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    assert first["creationflags"] & breakaway
    assert not second["creationflags"] & breakaway
    assert "start_new_session" not in first
    assert second["stdin"] is subprocess.DEVNULL
    assert "env" in second and Path(second["cwd"]) == _sdir()


# --- state lives outside the repository; one refresh per machine ---------------------


def test_a_refresh_adds_only_its_note_to_the_output_folder(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    graph = _graph(tmp_path, STALE_BUILT)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.STARTED
    assert graph_auto.run_worker(tmp_path, runner=lambda root: None, now=NOW, key=head) == 0
    assert sorted(p.name for p in graph.parent.iterdir()) == ["graph.json", graph_location.VERIFIED_NAME]
    assert _state(tmp_path)["head"] == head


def test_another_repositorys_live_refresh_blocks_without_recording_a_request(tmp_path: Path) -> None:
    other, mine = tmp_path / "other", tmp_path / "mine"
    _repo(mine)
    _graph(mine, STALE_BUILT)
    other.mkdir()
    _write_lock(other, started_at=NOW - 10)
    calls: list[Path] = []
    outcome = _request(mine, calls)
    assert outcome.decision is Decision.BUSY
    assert "another repository" in (graph_auto.describe(outcome, mine) or "")
    assert calls == []
    assert not (_repo_dir(mine) / "state.json").exists()  # no request, so no cooldown either


def test_the_same_repositorys_live_refresh_is_running(tmp_path: Path) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_lock(tmp_path, started_at=NOW - 10)
    assert _request(tmp_path, []).decision is Decision.RUNNING


def test_the_requester_hands_its_commit_key_to_the_worker(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    keys: list[str] = []
    assert _request(tmp_path, [], keys).decision is Decision.STARTED
    assert keys == [head]


def test_the_worker_uses_the_key_it_was_given_and_never_asks_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_git(_root: Path) -> str:
        raise AssertionError("the worker must use the requester's key")

    monkeypatch.setattr(graph_location, "git_head", no_git)
    assert graph_auto.run_worker(tmp_path, runner=lambda root: None, now=NOW, key="k" * 40) == 0
    assert _state(tmp_path)["head"] == "k" * 40


def test_the_lock_names_the_repository_it_belongs_to(tmp_path: Path) -> None:
    seen: list[dict] = []

    def runner(_root: Path) -> None:
        seen.append(json.loads(_lock_path().read_text(encoding="utf-8")))

    assert graph_auto.run_worker(tmp_path, runner=runner, now=NOW, key="abc") == 0
    assert seen[0]["repo"] == str(tmp_path) and seen[0]["head"] == "abc"


def test_the_log_goes_to_the_state_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_graphify(monkeypatch)
    monkeypatch.setattr(
        graph_auto.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0)
    )
    graph_auto._run_local_refresh(tmp_path)
    assert _log_path(tmp_path).is_file()
    assert not (tmp_path / "graphify-out").exists()


def test_files_tracked_under_the_output_folder_are_refused(tmp_path: Path) -> None:
    _repo(tmp_path)
    graph = _graph(tmp_path, STALE_BUILT)
    _git(tmp_path, "add", "-f", str(graph))
    _git(tmp_path, "commit", "-q", "-m", "track the graph")
    calls: list[Path] = []
    outcome = _request(tmp_path, calls)
    assert outcome.decision is Decision.UNAVAILABLE
    assert "tracks" in outcome.detail
    assert calls == []


# --- which kind of checkout a folder is, read without running git ---------------------


def _fake_linked(primary: Path, worktree: Path, gitdir: str | None = None) -> None:
    admin = primary / ".git" / "worktrees" / "wt"
    admin.mkdir(parents=True, exist_ok=True)
    worktree.mkdir(parents=True, exist_ok=True)
    (worktree / ".git").write_text(f"gitdir: {gitdir or admin}\n", encoding="utf-8")
    (admin / "gitdir").write_text(f"{(worktree / '.git').as_posix()}\n", encoding="utf-8")  # git's back-link


def test_checkout_kind_needs_the_primary_to_list_the_worktree_back(tmp_path: Path) -> None:
    """A `.git` file can name any repository on the machine; only git's own
    back-link in that repository proves the folder is one of its worktrees."""
    primary = tmp_path / "primary"
    admin = primary / ".git" / "worktrees" / "wt"
    admin.mkdir(parents=True)
    stranger = tmp_path / "stranger"
    stranger.mkdir()
    (stranger / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    assert graph_auto.checkout_kind(stranger) == ("other", None)  # no back-link at all

    (admin / "gitdir").write_text(f"{(tmp_path / 'the-real-one' / '.git').as_posix()}\n", encoding="utf-8")
    assert graph_auto.checkout_kind(stranger) == ("other", None)  # the back-link names another folder

    (admin / "gitdir").write_text(f"{(stranger / '.git').as_posix()}\n", encoding="utf-8")
    kind, found = graph_auto.checkout_kind(stranger)
    assert kind == "linked" and found is not None and found.resolve() == primary.resolve()


@pytest.mark.parametrize(
    "content",
    [
        b"gitdir: a\x00b/.git/worktrees/x\n",
        b"gitdir: //nohost.invalid/share/r/.git/worktrees/x\n",
        b"gitdir: \\\\nohost.invalid\\share\\r\\.git\\worktrees\\x\n",
        b"gitdir: \\/nohost.invalid/share/r/.git/worktrees/x\n",
        b"gitdir: /\\nohost.invalid\\share\\r\\.git\\worktrees\\x\n",
        b"gitdir: \\\\?\\UNC\\nohost.invalid\\share\\r\\.git\\worktrees\\x\n",
    ],
    ids=["nul-byte", "network-path", "network-path-backslashes", "mixed-slashes", "mixed-slashes-reversed",
         "long-path-prefix"],
)
def test_checkout_kind_never_follows_a_malformed_or_network_gitdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    """Session start must not stall on, or send sign-in data to, a host a folder names."""
    folder = tmp_path / "x"
    folder.mkdir()
    (folder / ".git").write_bytes(content)
    reads: list[Path] = []
    real = graph_auto._read_small

    def spy(path: Path) -> str | None:
        reads.append(Path(path))
        return real(path)

    monkeypatch.setattr(graph_auto, "_read_small", spy)
    looked = _spy_on_stat(monkeypatch)
    assert graph_auto.checkout_kind(folder) == ("other", None)
    assert reads == [folder / ".git"]  # nothing the gitfile names was opened
    assert not [path for path in looked if "nohost" in path or "\x00" in path]  # nor even looked up


def _spy_on_stat(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every path handed to os.stat / os.lstat (pathlib goes through them too)."""
    looked: list[str] = []
    for name in ("stat", "lstat"):
        real = getattr(os, name)

        def spy(path: object, *args: object, _real: object = real, **kwargs: object) -> object:
            looked.append(str(path))
            return _real(path, *args, **kwargs)  # type: ignore[operator]

        monkeypatch.setattr(os, name, spy)
    return looked


def test_a_network_path_in_the_primarys_back_link_is_never_looked_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = tmp_path / "primary"
    worktree = tmp_path / "wt"
    _fake_linked(primary, worktree)
    (primary / ".git" / "worktrees" / "wt" / "gitdir").write_text("\\/nohost.invalid/share/wt/.git\n", encoding="utf-8")
    looked = _spy_on_stat(monkeypatch)
    assert graph_auto.checkout_kind(worktree) == ("other", None)
    assert not [path for path in looked if "nohost" in path]


def test_the_worker_imports_nothing_through_a_relative_python_path(tmp_path: Path) -> None:
    """graphify runs from the repository root, where a relative or empty
    PYTHONPATH entry would put the repository's own files ahead of the standard library."""
    one, two = str(tmp_path / "one"), str(tmp_path / "two")
    mixed = os.pathsep.join(["relative", "", one, ".", two, ""])
    assert graph_auto.local_only_env({"PYTHONPATH": mixed})["PYTHONPATH"] == os.pathsep.join([one, two])
    assert graph_auto.local_only_env({"PythonPath": mixed})["PythonPath"] == os.pathsep.join([one, two])
    assert "PYTHONPATH" not in graph_auto.local_only_env({"PYTHONPATH": os.pathsep.join(["relative", ""])})


def test_checkout_kind_is_other_when_dot_git_is_neither_a_folder_nor_a_regular_file(tmp_path: Path) -> None:
    assert graph_auto._read_small(tmp_path) is None  # a folder is not read as a gitfile
    assert graph_auto._read_small(tmp_path / "absent") is None


def test_a_relative_repository_path_is_resolved_before_the_worker_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker runs from another folder: `.` there would be the wrong place."""
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    monkeypatch.chdir(tmp_path)
    calls: list[Path] = []
    assert _request(Path("."), calls).decision is Decision.STARTED
    assert calls == [tmp_path.resolve()]

    seen: list[Path] = []
    monkeypatch.setattr(graph_auto, "run_worker", lambda root, **_k: seen.append(root) or 0)
    assert graph_auto.main(["run", "."]) == 0
    assert seen == [tmp_path.resolve()]


def test_no_home_folder_means_off_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(AUTO_ENV, raising=False)

    def no_home(cls: type) -> Path:  # noqa: ARG001
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(graph_auto.Path, "home", classmethod(no_home))
    assert graph_auto.switch_status()[0] is False
    assert graph_auto.enabled() is False


def test_a_worker_that_never_starts_is_reported_after_three_attempts(tmp_path: Path) -> None:
    """A worker killed before it records anything must not be respawned every minute for ever."""
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    calls: list[Path] = []

    def ask(at: float) -> graph_auto.Outcome:
        return graph_auto.request_refresh(tmp_path, now=at, spawn=lambda root, _key: calls.append(root))

    step = graph_auto.SPAWN_GRACE_SECONDS + 1
    for attempt in range(3):
        assert ask(NOW + attempt * step).decision is Decision.STARTED
    fourth = ask(NOW + 3 * step)
    assert fourth.decision is Decision.COOLDOWN and "did not start" in fourth.detail
    assert len(calls) == 3
    assert ask(NOW + 3 * step + graph_auto.RETRY_AFTER_SECONDS + 1).decision is Decision.STARTED
    assert len(calls) == 4


def test_one_runs_output_cannot_grow_the_log_without_bound(tmp_path: Path) -> None:
    _repo(tmp_path)

    def noisy(root: Path) -> str:
        with _log_path(root).open("ab") as fh:
            fh.write(b"x" * (graph_auto.LOG_MAX_BYTES * 2) + b"THE-END\n")
        return "skipped"

    assert graph_auto.run_worker(tmp_path, runner=noisy, now=NOW, key="k") == 0
    data = _log_path(tmp_path).read_bytes()
    assert len(data) <= graph_auto.LOG_MAX_BYTES and data.endswith(b"THE-END\n")


def test_local_only_env_drops_tokens_passwords_and_service_addresses_under_other_names() -> None:
    dropped = {
        "GH_PAT": "a", "DB_PASS": "b", "PROXY_AUTH": "c", "DATABASE_URL": "postgres://u:p@h/d",
        "OPENAI_BASE_URL": "https://example.invalid", "SENTRY_DSN": "d", "MYSQL_PWD": "e",
    }
    kept = {"PATH": "/bin", "PWD": "/work", "OLDPWD": "/", "HTTPS_PROXY": "http://p:1"}
    env = graph_auto.local_only_env({**dropped, **kept})
    assert not [name for name in dropped if name in env]
    for name, value in kept.items():
        assert env[name] == value


def test_session_lines_claim_only_what_the_filter_does(tmp_path: Path) -> None:
    started = graph_auto.describe(graph_auto.Outcome(Decision.STARTED, built="a" * 40, head="b" * 40), tmp_path)
    assert started is not None
    assert "no hosted model is called" in started and "credential-named variables are not passed on" in started
    assert "no API key is passed on" not in started
    running = graph_auto.describe(graph_auto.Outcome(Decision.RUNNING, "since 10:00:00Z"), tmp_path)
    assert running is not None and "missing or out of date" in running  # it may be the first build


# --- where graphify runs, where it writes, and how many cores it takes ------------------


def test_graphify_runs_from_the_repository_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """graphify reads the commit to stamp and keeps its manifest relative to
    the folder it runs in, so the update must run from the repository."""
    seen = _patch_graphify(monkeypatch)

    def fake_run(cmd, **kwargs):  # noqa: ANN001
        seen["runs"].append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(graph_auto.subprocess, "run", fake_run)
    graph_auto._run_local_refresh(tmp_path)
    assert Path(seen["runs"][0][1]["cwd"]) == tmp_path


def test_worker_environment_keeps_graphify_writing_where_the_graph_is_read() -> None:
    env = graph_auto.local_only_env({"GRAPHIFY_OUT": "elsewhere", "Graphify_Out": "x", "PATH": "p"})
    assert not [name for name in env if name.upper() == "GRAPHIFY_OUT"]
    assert env["PATH"] == "p"


def test_worker_environment_caps_graphify_workers_unless_the_user_chose(monkeypatch: pytest.MonkeyPatch) -> None:
    """A background refresh must not take every core of the machine."""
    monkeypatch.setattr(graph_auto.os, "cpu_count", lambda: 12)
    assert graph_auto.local_only_env({})["GRAPHIFY_MAX_WORKERS"] == "6"
    assert graph_auto.local_only_env({"GRAPHIFY_MAX_WORKERS": "3"})["GRAPHIFY_MAX_WORKERS"] == "3"
    monkeypatch.setattr(graph_auto.os, "cpu_count", lambda: None)
    assert graph_auto.local_only_env({})["GRAPHIFY_MAX_WORKERS"] == "1"


def test_checkout_kind_reads_the_dot_git_entry(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert graph_auto.checkout_kind(plain) == ("none", None)

    primary = tmp_path / "primary"
    (primary / ".git").mkdir(parents=True)
    assert graph_auto.checkout_kind(primary) == ("primary", None)

    worktree = tmp_path / "wt"
    _fake_linked(primary, worktree)
    kind, found = graph_auto.checkout_kind(worktree)
    assert kind == "linked" and found is not None and found.resolve() == primary.resolve()


def test_checkout_kind_accepts_a_relative_gitdir(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    worktree = tmp_path / "wt"
    _fake_linked(primary, worktree, gitdir="../primary/.git/worktrees/wt")
    kind, found = graph_auto.checkout_kind(worktree)
    assert kind == "linked" and found is not None and found.resolve() == primary.resolve()


@pytest.mark.parametrize(
    "content",
    ["gitdir: ../.git/modules/sub\n", "gitdir: ../outer/.git\n", "not a gitfile\n", "", "gitdir:\n"],
    ids=["submodule", "separate-git-dir", "garbage", "empty", "no-path"],
)
def test_checkout_kind_is_other_for_anything_that_is_not_a_worktree(tmp_path: Path, content: str) -> None:
    (tmp_path / "outer" / ".git" / "modules" / "sub").mkdir(parents=True)
    folder = tmp_path / "outer" / "sub"
    folder.mkdir()
    (folder / ".git").write_text(content, encoding="utf-8")
    assert graph_auto.checkout_kind(folder) == ("other", None)


def test_checkout_kind_needs_a_real_primary_git_folder(tmp_path: Path) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {tmp_path / 'gone' / '.git' / 'worktrees' / 'wt'}\n", encoding="utf-8")
    assert graph_auto.checkout_kind(worktree) == ("other", None)


def test_a_linked_worktree_is_never_refreshed_or_built(tmp_path: Path) -> None:
    primary = tmp_path / "primary"
    _repo(primary)
    worktree = tmp_path / "wt"
    _fake_linked(primary, worktree)
    calls: list[Path] = []
    outcome = _request(worktree, calls, allow_build=True)
    assert outcome.decision is Decision.UNAVAILABLE and "primary checkout" in outcome.detail
    assert calls == []


# --- lock liveness --------------------------------------------------------------------


def test_the_hard_cap_is_four_worker_timeouts() -> None:
    assert graph_auto.LOCK_HARD_CAP_SECONDS == 4 * graph_auto.WORKER_TIMEOUT_SECONDS


def test_an_alive_owner_keeps_the_lock_past_the_age_limit_up_to_the_hard_cap(tmp_path: Path) -> None:
    identity = _own_identity()
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 100,
                pid=identity.pid, create_time=identity.create_time)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.RUNNING
    assert calls == []
    _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_HARD_CAP_SECONDS - 1,
                pid=identity.pid, create_time=identity.create_time)
    assert _request(tmp_path, calls).decision is Decision.STARTED
    assert calls == [tmp_path]


def test_a_gone_owner_makes_even_a_young_lock_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    monkeypatch.setattr(graph_auto.procinfo, "process_state", lambda identity: "gone")
    _write_lock(tmp_path, started_at=NOW - 1, pid=7, create_time=1.0)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.STARTED


def test_a_lock_started_far_in_the_future_is_stale_without_identity(tmp_path: Path) -> None:
    lock = _write_lock(tmp_path, started_at=NOW + 30)  # clock skew: still live
    assert graph_auto._lock_info(lock, NOW) is not None
    lock = _write_lock(tmp_path, started_at=NOW + 61)
    assert graph_auto._lock_info(lock, NOW) is None


def test_an_unparseable_lock_is_live_only_while_its_file_is_young(tmp_path: Path) -> None:
    lock = _lock_path()
    lock.parent.mkdir(parents=True)
    lock.write_text("{half a payl", encoding="utf-8")
    assert graph_auto._lock_info(lock, NOW) is not None
    for offset in (-3600, 3600):  # long ago, and dated in the future
        stamp = time.time() + offset
        os.utime(lock, (stamp, stamp))
        assert graph_auto._lock_info(lock, NOW) is None


# --- the index child's status is the child's real exit status ---------------------------


def test_the_index_child_exits_non_zero_when_the_update_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from harness import graph_index

    graph = _graph(tmp_path, STALE_BUILT)

    def fail(_graph: object, _index: object) -> None:
        raise RuntimeError("index update broke")

    monkeypatch.setattr(graph_index, "update_index", fail)
    monkeypatch.setattr(sys, "argv", ["-c", str(graph_auto.HARNESS_ROOT), str(tmp_path)])
    with pytest.raises(RuntimeError, match="index update broke"):
        exec(compile(graph_auto._INDEX_BOOTSTRAP, "<index-child>", "exec"), {})  # noqa: S102
    assert graph.exists()


# --- the request is recorded before the spawn ---------------------------------------------


def test_the_request_is_on_record_before_the_worker_starts(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    seen: list[dict] = []

    def spawn(root: Path, key: str) -> None:
        seen.append(_state(root))

    assert graph_auto.request_refresh(tmp_path, now=NOW, spawn=spawn).decision is Decision.STARTED
    assert seen == [{"head": head, "requested_at": NOW, "attempts": 1}]


def test_a_fast_worker_record_is_never_overwritten_by_the_requester(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)

    def spawn(root: Path, key: str) -> None:
        _write_state(root, head=key, started_at=NOW + 1, finished_at=None, ok=None)

    assert graph_auto.request_refresh(tmp_path, now=NOW, spawn=spawn).decision is Decision.STARTED
    assert _state(tmp_path)["started_at"] == NOW + 1 and _state(tmp_path)["head"] == head


def test_a_failed_spawn_puts_the_previous_record_back(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    finished = NOW - graph_auto.RETRY_AFTER_SECONDS - 90
    previous = {"head": head, "started_at": finished - 10, "finished_at": finished, "ok": False, "error": "x"}
    _write_state(tmp_path, **previous)

    def spawn(root: Path, key: str) -> None:
        raise OSError("cannot start")

    assert graph_auto.request_refresh(tmp_path, now=NOW, spawn=spawn).decision is Decision.UNAVAILABLE
    assert _state(tmp_path) == previous

    (_repo_dir(tmp_path) / "state.json").unlink()
    assert graph_auto.request_refresh(tmp_path, now=NOW, spawn=spawn).decision is Decision.UNAVAILABLE
    assert not (_repo_dir(tmp_path) / "state.json").exists()


def test_a_request_no_worker_ever_started_is_retried_after_the_grace_not_reported(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    calls: list[Path] = []
    _write_state(tmp_path, head=head, requested_at=NOW - 10)
    assert _request(tmp_path, calls).decision is Decision.RUNNING
    _write_state(tmp_path, head=head, requested_at=NOW - graph_auto.SPAWN_GRACE_SECONDS - 1)
    assert _request(tmp_path, calls).decision is Decision.STARTED
    assert calls == [tmp_path]


@pytest.mark.parametrize("error", [PermissionError("denied"), OSError("disk")])
def test_a_worker_that_cannot_handle_the_lock_backs_off_and_records_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    def broken(*_a: object, **_k: object) -> bool:
        raise error

    monkeypatch.setattr(graph_auto, "_create_lock", broken)
    ran: list[Path] = []
    assert graph_auto.run_worker(tmp_path, runner=ran.append, now=NOW, key="k") == 0
    assert ran == []
    assert not (_repo_dir(tmp_path) / "state.json").exists()


# --- a takeover guard another worker just created is not deleted --------------------------


def test_a_guard_another_worker_just_created_is_left_alone(tmp_path: Path) -> None:
    """A worker from before system locks holds the guard by its file existing."""
    _repo(tmp_path)
    lock = _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1)
    guard = _takeover_guard(tmp_path)
    guard.write_text("", encoding="utf-8")
    ran: list[Path] = []
    assert graph_auto.run_worker(tmp_path, runner=ran.append, now=NOW) == 0
    assert ran == [] and lock.exists() and guard.exists()


def test_a_guard_replaced_after_the_staleness_check_is_not_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path)
    _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1)
    guard = _takeover_guard(tmp_path)
    guard.write_text("", encoding="utf-8")
    long_ago = time.time() - 3600
    os.utime(guard, (long_ago, long_ago))
    in_use = graph_auto._guard_in_use
    answers: list[bool] = []

    def swapped_in_between(path: Path) -> bool:
        answers.append(in_use(path))
        if len(answers) == 1:  # the first look says left behind; a rival then replaces the guard
            path.unlink()
            path.write_text("", encoding="utf-8")
        return answers[-1]

    monkeypatch.setattr(graph_auto, "_guard_in_use", swapped_in_between)
    ran: list[Path] = []
    assert graph_auto.run_worker(tmp_path, runner=ran.append, now=NOW) == 0
    assert answers[0] is False and ran == [] and guard.exists()  # the rival's guard survives


@pytest.mark.skipif(os.name == "nt", reason="the call for system locks is another one there")
@pytest.mark.parametrize("name", ["ENOLCK", "ENOSYS", "EOPNOTSUPP"])
def test_a_stale_lock_is_replaced_on_a_drive_without_system_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    import errno
    import fcntl

    def unsupported(*_args: object) -> None:
        raise OSError(getattr(errno, name), "no locks here")

    monkeypatch.setattr(fcntl, "flock", unsupported)
    _repo(tmp_path)
    _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1)
    ran: list[Path] = []
    assert graph_auto.run_worker(tmp_path, runner=ran.append, now=NOW) == 0
    assert ran == [tmp_path] and not _lock_path().exists()


# --- a refresh that changed nothing is reported once per commit ---------------------------


def test_an_unchanged_graph_after_a_successful_refresh_is_reported_once(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_state(tmp_path, head=head, ok=True, error="", started_at=NOW - 500, finished_at=NOW - 400)
    calls: list[Path] = []
    first = _request(tmp_path, calls)
    assert first.decision is Decision.COOLDOWN and "already ran" in first.detail
    second = _request(tmp_path, calls)
    assert second.decision is Decision.SETTLED
    assert graph_auto.describe(second, tmp_path) is None
    assert calls == []
    # A new commit starts over: the worker's record for it carries no such mark.
    assert _state(tmp_path)["head"] == head


# --- wording ------------------------------------------------------------------------------


def test_the_session_lines_do_not_overclaim(tmp_path: Path) -> None:
    for outcome in (
        graph_auto.Outcome(Decision.STARTED, built="a" * 40, head="b" * 40),
        graph_auto.Outcome(Decision.STARTED),
        graph_auto.Outcome(Decision.STARTED, "invalid"),
    ):
        line = graph_auto.describe(outcome, tmp_path)
        assert line is not None
        assert "credential-named variables are not passed on" in line
        assert "no model call" not in line


# --- describe ------------------------------------------------------------------------------


def test_describe_each_decision(tmp_path: Path) -> None:
    built, head = "a" * 40, "b" * 40
    started = graph_auto.describe(
        graph_auto.Outcome(Decision.STARTED, built=built, head=head), tmp_path
    )
    assert started is not None and started.startswith("[agent-harness] ")
    assert built[:12] in started and head[:12] in started and "background" in started
    assert "credential-named variables are not passed on" in started

    built_new = graph_auto.describe(graph_auto.Outcome(Decision.STARTED, head=head), tmp_path)
    assert built_new is not None and built_new.startswith("[agent-harness] No code graph yet")

    running = graph_auto.describe(graph_auto.Outcome(Decision.RUNNING, "since 10:00:00Z"), tmp_path)
    assert running is not None and "already running" in running and "since 10:00:00Z" in running

    cooldown = graph_auto.describe(graph_auto.Outcome(Decision.COOLDOWN, "boom"), tmp_path)
    assert cooldown is not None and "boom" in cooldown and "graph_auto.py" in cooldown

    unavailable = graph_auto.describe(graph_auto.Outcome(Decision.UNAVAILABLE, "no spawn"), tmp_path)
    assert unavailable is not None and "no spawn" in unavailable and "graph_auto.py" in unavailable

    assert graph_auto.describe(graph_auto.Outcome(Decision.NOT_NEEDED), tmp_path) is None
    assert graph_auto.describe(graph_auto.Outcome(Decision.DISABLED), tmp_path) is None


def test_describe_quotes_paths_with_spaces(tmp_path: Path) -> None:
    root = tmp_path / "my project"
    line = graph_auto.describe(graph_auto.Outcome(Decision.COOLDOWN, "boom"), root)
    assert line is not None
    assert "my project" in line
    assert line.count("run ") >= 1
    run_part = line.split(" run ", 1)[1]
    assert run_part.startswith(('"', "'")) or "\\ " in run_part


# --- main ------------------------------------------------------------------------------------


def test_main_run_and_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    ran: list[Path] = []
    keys: list[object] = []
    monkeypatch.setattr(
        graph_auto, "run_worker", lambda root, **kw: ran.append(root) or keys.append(kw.get("key")) or 0
    )
    assert graph_auto.main(["run", str(tmp_path)]) == 0
    assert graph_auto.main(["run", str(tmp_path), "abc123"]) == 0
    assert ran == [tmp_path, tmp_path] and keys == [None, "abc123"]

    monkeypatch.setattr(
        graph_auto, "request_refresh",
        lambda root, **kw: graph_auto.Outcome(Decision.RUNNING, "since now"),
    )
    assert graph_auto.main(["request", str(tmp_path)]) == 0
    assert "already running" in capsys.readouterr().out


# --- one real detached spawn ---------------------------------------------------------------


def test_real_spawn_returns_at_once_and_the_worker_records_its_failure(tmp_path: Path) -> None:
    """The one test that starts a real detached worker. Without graphify in the
    test interpreter the worker must record a failure naming it and release
    its lock. Skipped when graphify IS installed: the worker would then run a
    real graphify update."""
    if graph_refresh.detect_graphify().available:
        pytest.skip("graphify is installed here; the worker would run a real graphify update")
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    state_path = _repo_dir(tmp_path) / "state.json"
    lock_path = _lock_path()

    begun = time.monotonic()
    graph_auto._spawn_worker(tmp_path, graph_location.git_head(tmp_path) or "none")
    assert time.monotonic() - begun < 10

    deadline = time.monotonic() + 90
    state: dict = {}
    while time.monotonic() < deadline:
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        if state.get("ok") is False:
            break
        time.sleep(0.5)
    assert state.get("ok") is False, f"worker never recorded a failure: {state}"
    assert "graphify" in state["error"]

    while lock_path.exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    assert not lock_path.exists()


# --- a commit that changes nothing in the graph -------------------------------------------------
#
# graphify leaves graph.json alone, old commit stamp included, when the new
# commit changes no structure. The graph is then current under an old stamp.


@pytest.fixture
def repo_root(tmp_path: Path) -> Path:
    """Not `tmp_path` itself: the test home is in there and would count as an uncommitted change."""
    return tmp_path / "repo"


def _commit_docs(root: Path, text: str = "docs") -> str:
    (root / "NOTES.md").write_text(text, encoding="utf-8")
    _git(root, "add", "NOTES.md")
    _git(root, "commit", "-q", "-m", text)
    return _git(root, "rev-parse", "HEAD")


def _verified_repo(root: Path) -> tuple[Path, str]:
    """A repository whose graph a refresh checked at HEAD and left as it was."""
    graph = _graph(root, _repo(root))
    head = _commit_docs(root)
    assert graph_auto.run_worker(root, runner=lambda _root: None) == 0
    return graph, head


def test_a_refresh_that_changes_nothing_settles_the_commit(repo_root: Path) -> None:
    graph, head = _verified_repo(repo_root)

    assert graph_location.verified_commit(graph) == head
    assert graph_location.report_health(graph, repo_root) is graph_location.GraphHealth.FRESH
    outcome = graph_auto.request_refresh(repo_root, spawn=lambda *_: pytest.fail("no refresh is needed"))
    assert outcome.decision is Decision.NOT_NEEDED


def test_the_next_commit_needs_its_own_refresh(repo_root: Path) -> None:
    graph, _ = _verified_repo(repo_root)
    _commit_docs(repo_root, "more docs")
    started: list[str] = []

    assert graph_location.report_health(graph, repo_root) is graph_location.GraphHealth.STALE
    outcome = graph_auto.request_refresh(repo_root, spawn=lambda _root, key: started.append(key))
    assert outcome.decision is Decision.STARTED and len(started) == 1


def test_a_graph_file_that_changed_afterwards_is_judged_by_its_own_stamp(repo_root: Path) -> None:
    graph, _ = _verified_repo(repo_root)
    graph.write_text(graph.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    assert graph_location.verified_commit(graph) is None
    assert graph_location.report_health(graph, repo_root) is graph_location.GraphHealth.STALE


def test_a_commit_made_during_the_refresh_is_not_settled(repo_root: Path) -> None:
    graph = _graph(repo_root, _repo(repo_root))
    _commit_docs(repo_root)

    def commits_meanwhile(root: Path) -> None:
        _commit_docs(root, "meanwhile")

    assert graph_auto.run_worker(repo_root, runner=commits_meanwhile) == 0

    assert graph_location.verified_commit(graph) is None


def test_a_failed_refresh_settles_nothing(repo_root: Path) -> None:
    graph = _graph(repo_root, _repo(repo_root))
    _commit_docs(repo_root)

    def fails(_root: Path) -> None:
        raise RuntimeError("no")

    assert graph_auto.run_worker(repo_root, runner=fails) == 1

    assert graph_location.verified_commit(graph) is None


def test_a_graph_graphify_stamped_itself_gets_no_extra_file(repo_root: Path) -> None:
    _graph(repo_root, _repo(repo_root))

    assert graph_auto.run_worker(repo_root, runner=lambda _root: None) == 0

    assert [p.name for p in (repo_root / "graphify-out").iterdir()] == ["graph.json"]


@pytest.mark.parametrize("content", [
    b"", b"not json", b"[]", b'{"commit": 5}', b'{"commit": "x", "size": "1", "mtime_ns": null}', b"\xff" * 9000,
], ids=["empty", "text", "list", "wrong-type", "wrong-signature", "binary"])
def test_an_unusable_verified_file_is_ignored(repo_root: Path, content: bytes) -> None:
    graph, _ = _verified_repo(repo_root)
    (graph.parent / graph_location.VERIFIED_NAME).write_bytes(content)

    assert graph_location.verified_commit(graph) is None


def test_a_real_graphify_run_after_a_docs_commit_settles_it(repo_root: Path) -> None:
    """With graphify installed, the case the stub stands for. The first run builds."""
    if not graph_refresh.detect_graphify().available:
        pytest.skip("graphify is not installed here")
    _repo(repo_root)
    (repo_root / "data.csv").write_text("a\n", encoding="utf-8")
    _git(repo_root, "add", "data.csv")
    _git(repo_root, "commit", "-q", "-m", "data")
    assert graph_auto.run_worker(repo_root) == 0
    graph = repo_root / "graphify-out" / "graph.json"
    (repo_root / "data.csv").write_text("a\nb\n", encoding="utf-8")
    _git(repo_root, "commit", "-qam", "more data")
    head = _git(repo_root, "rev-parse", "HEAD")

    assert graph_auto.run_worker(repo_root) == 0

    assert graph_auto.read_built_commit(graph) != head
    assert graph_location.report_health(graph, repo_root) is graph_location.GraphHealth.FRESH
