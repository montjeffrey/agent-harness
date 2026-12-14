"""Tests for harness.graph_auto: the detached, local-only background refresh.

No test here runs a real graphify, touches the network or sleeps. Git is real
(a throwaway `git init` repository); the worker, the spawner and the clock are
injected.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from harness import graph_auto, graph_location, graph_refresh
from harness.graph_auto import Decision

NOW = 1_800_000_000.0
STALE_BUILT = "d" * 40


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(graph_auto.DISABLE_ENV, raising=False)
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


def _write_lock(root: Path, *, started_at: float, pid: int = 4242, head: str = "h") -> Path:
    out = root / "graphify-out"
    out.mkdir(parents=True, exist_ok=True)
    path = out / graph_auto.LOCK_NAME
    path.write_text(json.dumps({"pid": pid, "started_at": started_at, "head": head}), encoding="utf-8")
    return path


def _write_state(root: Path, **fields: object) -> Path:
    out = root / "graphify-out"
    out.mkdir(parents=True, exist_ok=True)
    path = out / graph_auto.STATE_NAME
    path.write_text(json.dumps(fields), encoding="utf-8")
    return path


def _state(root: Path) -> dict:
    return json.loads((root / "graphify-out" / graph_auto.STATE_NAME).read_text(encoding="utf-8"))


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


def _request(root: Path, calls: list[Path], **kwargs: object) -> graph_auto.Outcome:
    return graph_auto.request_refresh(root, now=NOW, spawn=calls.append, **kwargs)  # type: ignore[arg-type]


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


def test_live_lock_means_running_and_no_spawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_lock(tmp_path, started_at=NOW - 10)
    monkeypatch.setattr(graph_auto, "_pid_alive", lambda pid: True)
    calls: list[Path] = []
    outcome = _request(tmp_path, calls)
    assert outcome.decision is Decision.RUNNING
    assert outcome.detail.startswith("since ")
    assert calls == []


def test_lock_older_than_the_stale_limit_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1)
    monkeypatch.setattr(graph_auto, "_pid_alive", lambda pid: True)
    calls: list[Path] = []
    assert _request(tmp_path, calls).decision is Decision.STARTED
    assert calls == [tmp_path]


def test_lock_whose_process_is_gone_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)
    _write_lock(tmp_path, started_at=NOW - 10)
    monkeypatch.setattr(graph_auto, "_pid_alive", lambda pid: False)
    calls: list[Path] = []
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
        monkeypatch.setenv(graph_auto.DISABLE_ENV, value)
        assert _request(tmp_path, calls).decision is Decision.DISABLED
    assert calls == []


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
    assert "agent-harness-enroll" in outcome.detail
    assert calls == []


def test_spawn_failure_degrades_to_unavailable(tmp_path: Path) -> None:
    _repo(tmp_path)
    _graph(tmp_path, STALE_BUILT)

    def boom(_root: Path) -> None:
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
        seen_lock.append((root / "graphify-out" / graph_auto.LOCK_NAME).exists())
        _graph(root, head)

    assert graph_auto.run_worker(tmp_path, runner=runner, now=NOW) == 0
    assert seen_lock == [True]
    state = _state(tmp_path)
    assert state["ok"] is True and state["head"] == head
    assert not (tmp_path / "graphify-out" / graph_auto.LOCK_NAME).exists()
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
    assert not (tmp_path / "graphify-out" / graph_auto.LOCK_NAME).exists()


def test_second_worker_backs_off_while_the_lock_is_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path)
    lock = _write_lock(tmp_path, started_at=NOW - 10)
    monkeypatch.setattr(graph_auto, "_pid_alive", lambda pid: True)

    def runner(_root: Path) -> None:
        raise AssertionError("must not run while another worker holds the lock")

    assert graph_auto.run_worker(tmp_path, runner=runner, now=NOW) == 0
    assert lock.exists()  # the other worker's lock is left alone


def test_worker_takes_over_a_stale_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(tmp_path)
    _write_lock(tmp_path, started_at=NOW - graph_auto.LOCK_STALE_SECONDS - 1)
    monkeypatch.setattr(graph_auto, "_pid_alive", lambda pid: True)
    ran: list[Path] = []
    assert graph_auto.run_worker(tmp_path, runner=ran.append, now=NOW) == 0
    assert ran == [tmp_path]
    assert not (tmp_path / "graphify-out" / graph_auto.LOCK_NAME).exists()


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
    assert seen["index"] == [tmp_path]


def test_local_refresh_names_the_distribution_when_graphify_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_graphify(monkeypatch, available=False)
    with pytest.raises(RuntimeError, match="graphifyy"):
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
    graph_auto._spawn_worker(tmp_path)
    ((argv, kwargs),) = fake_popen.calls
    assert argv[0] == sys.executable and argv[1] == "-c"
    assert argv[3] == str(graph_auto.HARNESS_ROOT) and argv[4] == str(tmp_path)
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL and kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["start_new_session"] is True
    assert kwargs["close_fds"] is True
    assert "creationflags" not in kwargs


def test_spawn_windows_uses_creation_flags_and_retries_without_breakaway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_popen: type[_FakePopen]
) -> None:
    monkeypatch.setattr(graph_auto, "_IS_WINDOWS", True)
    fake_popen.fail_first_with_breakaway = True
    graph_auto._spawn_worker(tmp_path)
    assert len(fake_popen.calls) == 2
    first, second = fake_popen.calls[0][1], fake_popen.calls[1][1]
    breakaway = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    assert first["creationflags"] & breakaway
    assert not second["creationflags"] & breakaway
    assert "start_new_session" not in first
    assert second["stdin"] is subprocess.DEVNULL


# --- describe ------------------------------------------------------------------------------


def test_describe_each_decision(tmp_path: Path) -> None:
    built, head = "a" * 40, "b" * 40
    started = graph_auto.describe(
        graph_auto.Outcome(Decision.STARTED, built=built, head=head), tmp_path
    )
    assert started is not None and started.startswith("[agent-harness] ")
    assert built[:12] in started and head[:12] in started and "background" in started
    assert "no model call" in started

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
    monkeypatch.setattr(graph_auto, "run_worker", lambda root, **kw: ran.append(root) or 0)
    assert graph_auto.main(["run", str(tmp_path)]) == 0
    assert ran == [tmp_path]

    monkeypatch.setattr(
        graph_auto, "request_refresh",
        lambda root, **kw: graph_auto.Outcome(Decision.RUNNING, "since now"),
    )
    assert graph_auto.main(["request", str(tmp_path)]) == 0
    assert "already running" in capsys.readouterr().out
