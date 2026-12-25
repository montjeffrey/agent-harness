"""A graph that breaks after a successful refresh is reported and refreshed again.

Git is real; the worker's runner, the spawner and the clock are injected.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from harness import graph_auto, graph_check, graph_location, memory_store
from harness.graph_auto import Decision

NOW = 1_800_000_000.0
LATER = NOW + graph_auto.RETRY_AFTER_SECONDS
BEHIND = "d" * 40


def _cut_short(path: Path) -> None:
    path.write_bytes(path.read_bytes()[:20])


def _head_damaged(path: Path) -> None:
    """Unreadable, with the commit stamp at the end still intact.

    The size changes too: a coarse clock can give two writes the same time.
    """
    path.write_bytes(b"\xff\xfe\x00" + path.read_bytes())


def _name_damaged(path: Path) -> None:
    """One byte that is not UTF-8, inside a string of an otherwise sound graph."""
    path.write_bytes(path.read_bytes().replace(b'"nodes": []', b'"nodes": ["\xff"]'))


def _deleted(path: Path) -> None:
    path.unlink()


BREAKS = [_cut_short, _head_damaged, _name_damaged, _deleted]


@pytest.fixture(autouse=True)
def _switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_HARNESS_GRAPH_AUTO", "1")


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=30,
    )
    return result.stdout.strip()


def _repo(root: Path) -> str:
    _git(root, "init", "-q")
    (root / "app.py").write_text("print('hi')\n", encoding="utf-8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-q", "-m", "init")
    (root / ".git" / "info").mkdir(exist_ok=True)
    (root / ".git" / "info" / "exclude").write_text("graphify-out/\n", encoding="utf-8")
    return _git(root, "rev-parse", "HEAD")


def _graph_path(root: Path) -> Path:
    return root / graph_location.GRAPH_RELATIVE_PATH


def _graph(root: Path, built: str) -> Path:
    path = _graph_path(root)
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"nodes": [], "links": [], "built_at_commit": built}), encoding="utf-8")
    return path


def _state_path(root: Path) -> Path:
    return Path.home() / ".agent-harness" / "graph-auto" / memory_store.project_id_for(root) / "state.json"


def _state(root: Path) -> dict:
    return json.loads(_state_path(root).read_text(encoding="utf-8"))


def _refreshed(root: Path, built: str | None) -> None:
    """A successful worker run at NOW that leaves a graph built at `built`, or none."""
    def runner(repo: Path) -> None:
        if built is not None:
            _graph(repo, built)

    assert graph_auto.run_worker(root, runner=runner, now=NOW) == 0
    # Without the worker's note, an older stamp reads as behind.
    _graph_path(root).with_name(graph_location.VERIFIED_NAME).unlink(missing_ok=True)


def _request(root: Path, now: float, calls: list[Path]) -> graph_auto.Outcome:
    return graph_auto.request_refresh(
        root, allow_build=True, now=now, spawn=lambda repo, _key: calls.append(repo)
    )


@pytest.mark.parametrize("broken", BREAKS)
@pytest.mark.parametrize("behind", [False, True])
def test_a_graph_that_broke_after_a_good_refresh_is_refreshed_again(
    tmp_path: Path, broken: Callable[[Path], None], behind: bool
) -> None:
    head = _repo(tmp_path)
    _refreshed(tmp_path, BEHIND if behind else head)
    calls: list[Path] = []
    if behind:  # told about the older commit, then quiet
        assert _request(tmp_path, NOW + 1, calls).decision is Decision.COOLDOWN
        assert _request(tmp_path, NOW + 2, calls).decision is Decision.SETTLED
    broken(_graph_path(tmp_path))
    outcome = _request(tmp_path, LATER, calls)
    assert outcome.decision is Decision.STARTED and calls == [tmp_path]
    expected = "missing" if broken is _deleted else "invalid"
    assert outcome.detail == expected and outcome.built is None
    line = graph_auto.describe(outcome, tmp_path)
    assert line == graph_auto.describe(graph_auto.Outcome(Decision.STARTED, expected), tmp_path)


@pytest.mark.parametrize("broken", BREAKS)
@pytest.mark.parametrize("behind", [False, True])
def test_within_the_hour_every_session_is_told_what_is_wrong(
    tmp_path: Path, broken: Callable[[Path], None], behind: bool
) -> None:
    head = _repo(tmp_path)
    _refreshed(tmp_path, BEHIND if behind else head)
    calls: list[Path] = []
    if behind:
        _request(tmp_path, NOW + 1, calls)
    broken(_graph_path(tmp_path))
    for now in (NOW + 2, NOW + 3, LATER - 1):
        outcome = _request(tmp_path, now, calls)
        assert outcome.decision is Decision.COOLDOWN
        line = graph_auto.describe(outcome, tmp_path)
        assert line is not None
        assert "a refresh for this commit ran, the graph file is missing or cannot be read now" in line
        assert "older commit" not in line and "out of date" not in line
        assert "graph_auto.py" in line and " run " in line
    assert calls == []


@pytest.mark.parametrize("broken", BREAKS)
def test_a_graph_noted_as_current_under_an_older_stamp_is_refreshed_when_it_breaks(
    tmp_path: Path, broken: Callable[[Path], None]
) -> None:
    _repo(tmp_path)
    assert graph_auto.run_worker(tmp_path, runner=lambda repo: _graph(repo, BEHIND) and None, now=NOW) == 0
    calls: list[Path] = []
    assert _request(tmp_path, NOW + 1, calls).decision is Decision.NOT_NEEDED
    broken(_graph_path(tmp_path))
    assert _request(tmp_path, LATER, calls).decision is Decision.STARTED
    assert calls == [tmp_path]


@pytest.mark.parametrize("broken", BREAKS)
def test_a_failed_retry_does_not_end_the_retries(tmp_path: Path, broken: Callable[[Path], None]) -> None:
    def failing(_repo_root: Path) -> None:
        raise RuntimeError("no graph today")

    _refreshed(tmp_path, _repo(tmp_path))
    broken(_graph_path(tmp_path))
    calls: list[Path] = []
    for tries in range(1, 4):
        due = NOW + tries * graph_auto.RETRY_AFTER_SECONDS
        assert _request(tmp_path, due - 1, calls).decision is Decision.COOLDOWN
        assert _request(tmp_path, due, calls).decision is Decision.STARTED
        assert graph_auto.run_worker(tmp_path, runner=failing, now=due) != 0
        assert len(calls) == tries


@pytest.mark.parametrize("finished", ["absent", None, "soon", True, NOW + 10_000, float("nan")])
def test_an_unusable_finish_time_never_blocks_a_new_request(tmp_path: Path, finished: object) -> None:
    head = _repo(tmp_path)
    record: dict = {"head": head, "ok": True, "reported": True}
    if finished != "absent":
        record["finished_at"] = finished
    _state_path(tmp_path).parent.mkdir(parents=True)
    _state_path(tmp_path).write_text(json.dumps(record), encoding="utf-8")
    calls: list[Path] = []
    assert _request(tmp_path, NOW, calls).decision is Decision.STARTED
    assert calls == [tmp_path]


def _on_a_new_commit(root: Path) -> None:
    (root / "notes.txt").write_text("n\n", encoding="utf-8")
    _git(root, "add", "notes.txt")
    _git(root, "commit", "-q", "-m", "notes")


def test_a_graph_damaged_while_the_last_refresh_was_for_another_commit(tmp_path: Path) -> None:
    built = _repo(tmp_path)
    _graph(tmp_path, built)
    _on_a_new_commit(tmp_path)
    assert graph_auto.run_worker(tmp_path, runner=lambda _repo: None, now=NOW) == 0
    _git(tmp_path, "checkout", "-q", built)
    calls: list[Path] = []
    assert _request(tmp_path, NOW + 1, calls).decision is Decision.NOT_NEEDED
    _head_damaged(_graph_path(tmp_path))
    assert _request(tmp_path, NOW + 2, calls).detail == "invalid"
    assert calls == [tmp_path]


@pytest.mark.parametrize("broken", BREAKS)
def test_a_repository_without_a_commit(tmp_path: Path, broken: Callable[[Path], None]) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / ".git" / "info").mkdir(exist_ok=True)
    (tmp_path / ".git" / "info" / "exclude").write_text("graphify-out/\n", encoding="utf-8")
    _refreshed(tmp_path, BEHIND)
    calls: list[Path] = []
    assert _request(tmp_path, NOW + 1, calls).decision is Decision.NOT_NEEDED
    broken(_graph_path(tmp_path))
    assert _request(tmp_path, LATER - 1, calls).decision is Decision.COOLDOWN
    assert _request(tmp_path, LATER, calls).decision is Decision.STARTED


@pytest.mark.parametrize("broken", BREAKS)
def test_a_graph_built_by_hand_after_a_refresh_that_left_none(tmp_path: Path, broken: Callable[[Path], None]) -> None:
    head = _repo(tmp_path)
    _refreshed(tmp_path, None)
    calls: list[Path] = []
    assert _request(tmp_path, NOW + 1, calls).decision is Decision.COOLDOWN
    _graph(tmp_path, head)
    assert _request(tmp_path, NOW + 2, calls).decision is Decision.NOT_NEEDED
    broken(_graph_path(tmp_path))
    assert _request(tmp_path, LATER - 1, calls).decision is Decision.COOLDOWN
    assert _request(tmp_path, LATER, calls).decision is Decision.STARTED


def test_each_version_of_a_good_graph_is_parsed_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    head = _repo(tmp_path)
    parse, parsed = graph_location.load_graph_metadata, []
    monkeypatch.setattr(graph_location, "load_graph_metadata", lambda path: parsed.append(path) or parse(path))
    _graph(tmp_path, head)
    for now in (NOW, NOW + 1, NOW + 2):
        assert _request(tmp_path, now, []).decision is Decision.NOT_NEEDED
    assert len(parsed) == 1
    _graph(tmp_path, head[:12])  # built again
    for now in (NOW + 3, NOW + 4):
        assert _request(tmp_path, now, []).decision is Decision.NOT_NEEDED
    assert len(parsed) == 2


def test_a_linked_worktree_is_not_sent_to_a_graph_that_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary = tmp_path / "primary"
    primary.mkdir()
    head = _repo(primary)
    _git(primary, "worktree", "add", "-q", str(tmp_path / "linked"), "-b", "x")
    monkeypatch.setattr(memory_store, "is_enrolled", lambda _root: True)
    _refreshed(primary, head)
    assert "query it with" in (graph_check.check(tmp_path / "linked") or "")
    assert graph_auto.run_worker(primary, runner=lambda repo: _head_damaged(_graph_path(repo))) == 0
    told = [graph_check.check(tmp_path / "linked") or "" for _ in range(2)]
    assert "still cannot be read" in told[0] and not any("query it with" in text for text in told)


def test_the_worker_records_whether_it_left_a_readable_graph(tmp_path: Path) -> None:
    head = _repo(tmp_path)
    _refreshed(tmp_path, None)
    assert _state(tmp_path)["graph"] is False
    _refreshed(tmp_path, head)
    assert _state(tmp_path)["graph"] is True


def test_a_refresh_that_left_no_graph_is_told_once_then_quiet(tmp_path: Path) -> None:
    _repo(tmp_path)
    _refreshed(tmp_path, None)
    calls: list[Path] = []
    first = _request(tmp_path, NOW + 1, calls)
    assert first.decision is Decision.COOLDOWN and "still missing" in first.detail
    for now in (NOW + 2, LATER, LATER * 2):
        assert _request(tmp_path, now, calls).decision is Decision.SETTLED
    assert calls == []


def test_a_refresh_that_left_an_unreadable_graph_is_not_called_older(tmp_path: Path) -> None:
    head = _repo(tmp_path)

    def runner(repo: Path) -> None:
        _cut_short(_graph(repo, head))

    assert graph_auto.run_worker(tmp_path, runner=runner, now=NOW) == 0
    calls: list[Path] = []
    first = _request(tmp_path, LATER, calls)
    assert first.decision is Decision.COOLDOWN and "cannot be read" in first.detail
    assert _request(tmp_path, LATER, calls).decision is Decision.SETTLED
    assert calls == []


@pytest.mark.parametrize("broken", BREAKS)
def test_the_session_start_check_and_the_request_command_print_the_line(
    tmp_path: Path,
    broken: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    head = _repo(tmp_path)
    monkeypatch.setattr(memory_store, "is_enrolled", lambda _root: True)
    monkeypatch.setattr(graph_auto, "_spawn_worker", lambda *_args: None)
    assert graph_auto.run_worker(tmp_path, runner=lambda repo: _graph(repo, head) and None) == 0
    broken(_graph_path(tmp_path))
    for _ in range(2):
        message = graph_check.check(tmp_path)
        assert message is not None and "cannot be read now" in message and " run " in message
        assert graph_auto.main(["request", str(tmp_path)]) == 0
        assert "cannot be read now" in capsys.readouterr().out
