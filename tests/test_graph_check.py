"""Tests for the SessionStart graph presence/staleness check."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from harness import graph_auto, graph_check, graph_location, memory_store

AUTO_ENV = "AGENT_HARNESS_GRAPH_AUTO"


@pytest.fixture(autouse=True)
def spawned(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Never start a real background worker; record the requests instead.

    Automatic refresh is switched on here; the "off" tests switch it off.
    """
    monkeypatch.setenv(AUTO_ENV, "1")
    calls: list[Path] = []
    monkeypatch.setattr(graph_auto, "_spawn_worker", lambda root, *_rest: calls.append(root))
    return calls


@pytest.fixture(autouse=True)
def enrolled(monkeypatch: pytest.MonkeyPatch) -> set[Path]:
    """The machine registry is never read: enrollment is whatever the test says."""
    roots: set[Path] = set()
    monkeypatch.setattr(memory_store, "is_enrolled", lambda root: Path(root).resolve() in roots)
    return roots


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=30,
    )
    return result.stdout.strip()


def _repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    (root / "app.py").write_text("print('hi')\n", encoding="utf-8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-q", "-m", "init")
    exclude = root / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("graphify-out/\n", encoding="utf-8")
    return _git(root, "rev-parse", "HEAD")


def _write_graph(root: Path, built_at: str | None = None) -> Path:
    out = root / "graphify-out"
    out.mkdir(parents=True)
    payload: dict = {"nodes": [], "links": []}
    if built_at is not None:
        payload["built_at_commit"] = built_at
    graph = out / "graph.json"
    graph.write_text(json.dumps(payload), encoding="utf-8")
    return graph


def test_missing_graph_reports_build_command(tmp_path: Path) -> None:
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "No code graph found" in message
    assert "graph_refresh.py" in message
    assert "confirm with the operator" in message


def test_present_graph_without_git_reports_unknown_not_silent(tmp_path: Path) -> None:
    """HIGH-1/HIGH-2: no git available (real non-git tmp_path, no
    monkeypatching) must surface a visible 'cannot verify' message -- the
    old behavior silently said nothing, which is exactly the bug fixed
    here."""
    _write_graph(tmp_path, built_at="a" * 40)
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "could not verify" in message.lower()
    assert "graph_refresh.py" in message


def test_fresh_graph_is_silent(tmp_path: Path, monkeypatch) -> None:
    head = "ab12cd34" + "0" * 32
    _write_graph(tmp_path, built_at=head[:12])  # short prefix of HEAD counts as fresh
    monkeypatch.setattr(graph_location, "git_head", lambda _root: head)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)
    assert graph_check.check(tmp_path) is None


def test_an_enrolled_repo_with_a_current_graph_is_not_asked_for_its_git_common_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enrolled: set[Path]
) -> None:
    """Session start is a hot path: enrollment answers the consent question on
    its own, so the worktree lookup (one more git process) is skipped."""
    head = "ab12cd34" + "0" * 32
    (tmp_path / ".git").mkdir()
    _write_graph(tmp_path, built_at=head)
    enrolled.add(tmp_path.resolve())
    monkeypatch.setattr(graph_location, "git_head", lambda _root: head)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)

    def unexpected(_root: Path) -> Path | None:
        raise AssertionError("an enrolled repository needs no worktree lookup")

    monkeypatch.setattr(memory_store, "git_common_dir", unexpected)
    assert graph_check.check(tmp_path) is None


def test_stale_graph_reports_refresh(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(AUTO_ENV, "0")  # the manual wording applies only when auto-refresh is off
    _write_graph(tmp_path, built_at="dead" + "b" * 36)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: "f" * 40)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "STALE" in message
    assert "graph_refresh.py" in message


def test_graph_without_commit_field_is_silent(tmp_path: Path, monkeypatch) -> None:
    _write_graph(tmp_path, built_at=None)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: "f" * 40)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)
    assert graph_check.check(tmp_path) is None


def test_find_graph_walks_up_from_subdir(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()  # repo boundary -- walk-up must have somewhere to stop
    graph = _write_graph(tmp_path, built_at="c" * 40)
    subdir = tmp_path / "src" / "deep"
    subdir.mkdir(parents=True)
    assert graph_check.find_graph(subdir) == graph


def test_invalid_graph_reports_corrupt_json(tmp_path: Path) -> None:
    out = tmp_path / "graphify-out"
    out.mkdir(parents=True)
    (out / "graph.json").write_text('{"nodes": [truncated', encoding="utf-8")
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "INVALID" in message
    assert "graph_refresh.py" in message


def test_invalid_graph_is_never_reported_fresh(tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "graphify-out"
    out.mkdir(parents=True)
    (out / "graph.json").write_text('{"nodes": [truncated', encoding="utf-8")
    monkeypatch.setattr(graph_location, "git_head", lambda _root: "a" * 40)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "INVALID" in message


def test_dirty_working_tree_reports_dirty_not_fresh(tmp_path: Path, monkeypatch) -> None:
    head = "a" * 40
    _write_graph(tmp_path, built_at=head)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: head)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: True)
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "uncommitted changes" in message
    assert "graph_refresh.py" in message


def test_dirty_takes_precedence_over_fresh_commit_match(tmp_path: Path, monkeypatch) -> None:
    """Regression guard: even when built_at_commit == HEAD, a dirty working
    tree must never be reported as silently fresh."""
    head = "b" * 40
    _write_graph(tmp_path, built_at=head)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: head)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: True)
    assert graph_check.check(tmp_path) is not None


# --- automatic background refresh -------------------------------------------------


def test_stale_graph_starts_a_background_refresh(
    tmp_path: Path, spawned: list[Path], enrolled: set[Path]
) -> None:
    head = _repo(tmp_path)
    enrolled.add(tmp_path.resolve())
    _write_graph(tmp_path, built_at="d" * 40)
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "started in the background" in message
    assert "credential-named variables are not passed on" in message
    assert ("d" * 12) in message and head[:12] in message
    assert spawned == [tmp_path]


def test_stale_and_dirty_still_reports_the_refresh_not_the_dirty_message(
    tmp_path: Path, spawned: list[Path], enrolled: set[Path]
) -> None:
    _repo(tmp_path)
    enrolled.add(tmp_path.resolve())
    _write_graph(tmp_path, built_at="d" * 40)
    (tmp_path / "app.py").write_text("print('edited')\n", encoding="utf-8")
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "started in the background" in message
    assert "uncommitted changes" not in message
    assert spawned == [tmp_path]


def test_running_refresh_is_reported_without_a_second_spawn(
    tmp_path: Path, spawned: list[Path], enrolled: set[Path]
) -> None:
    _repo(tmp_path)
    enrolled.add(tmp_path.resolve())
    _write_graph(tmp_path, built_at="d" * 40)
    lock = Path.home() / ".agent-harness" / "graph-auto" / "refresh.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text(
        json.dumps({"pid": 1, "started_at": time.time(), "head": "h", "repo": str(tmp_path)}),
        encoding="utf-8",
    )
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "already running" in message
    assert spawned == []


def test_failed_refresh_for_this_commit_reports_cooldown_and_the_manual_command(
    tmp_path: Path, spawned: list[Path], enrolled: set[Path]
) -> None:
    head = _repo(tmp_path)
    enrolled.add(tmp_path.resolve())
    _write_graph(tmp_path, built_at="d" * 40)
    state = Path.home() / ".agent-harness" / "graph-auto" / memory_store.project_id_for(tmp_path) / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(
        json.dumps({"head": head, "ok": False, "error": "graphify update failed (exit 2)",
                    "started_at": time.time() - 60, "finished_at": time.time() - 30, "seconds": 30}),
        encoding="utf-8",
    )
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "graphify update failed (exit 2)" in message
    assert "graph_auto.py" in message and " run " in message
    assert spawned == []


def test_env_switch_restores_the_manual_stale_message(
    tmp_path: Path, spawned: list[Path], monkeypatch: pytest.MonkeyPatch, enrolled: set[Path]
) -> None:
    _repo(tmp_path)
    enrolled.add(tmp_path.resolve())
    _write_graph(tmp_path, built_at="d" * 40)
    monkeypatch.setenv(AUTO_ENV, "0")
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "STALE" in message and "graph_refresh.py" in message
    assert spawned == []


def test_missing_graph_in_an_unenrolled_repo_gives_the_local_build_command(
    tmp_path: Path, spawned: list[Path]
) -> None:
    _repo(tmp_path)
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "graph_auto.py" in message and " run " in message
    assert "LLM backend" not in message
    assert "--full" in message  # only as the optional model-backed pass
    assert spawned == []


def test_user_scope_stays_silent_for_a_missing_graph_in_an_unenrolled_repo(
    tmp_path: Path, spawned: list[Path]
) -> None:
    _repo(tmp_path)
    assert graph_check.check(tmp_path, user_scope=True) is None
    assert spawned == []


def test_user_scope_stays_silent_outside_a_repository(tmp_path: Path) -> None:
    assert graph_check.check(tmp_path, user_scope=True) is None


def test_missing_graph_in_an_enrolled_repo_starts_a_build(
    tmp_path: Path, spawned: list[Path], enrolled: set[Path]
) -> None:
    _repo(tmp_path)
    enrolled.add(tmp_path.resolve())
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "No code graph yet" in message and "background" in message
    assert spawned == [tmp_path]


def test_stale_graph_in_an_unenrolled_repo_gets_the_manual_message_and_no_spawn(
    tmp_path: Path, spawned: list[Path]
) -> None:
    """A cloned repository can ship a graph; the machine registry, not the
    graph, says whether this operator wants the harness to run in it."""
    _repo(tmp_path)
    _write_graph(tmp_path, built_at="d" * 40)
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "STALE" in message and "graph_refresh.py" in message
    assert spawned == []


def test_stale_graph_with_visible_output_reports_unavailable_without_a_run_command(
    tmp_path: Path, spawned: list[Path], enrolled: set[Path]
) -> None:
    _repo(tmp_path)
    (tmp_path / ".git" / "info" / "exclude").write_text("", encoding="utf-8")
    enrolled.add(tmp_path.resolve())
    _write_graph(tmp_path, built_at="d" * 40)
    message = graph_check.check(tmp_path)
    assert message is not None
    assert "not ignored" in message and ".gitignore" not in message
    assert " run " not in message
    assert spawned == []


# --- automatic refresh is off unless this machine switched it on ---------------------


def _main_manual_missing(cwd: Path) -> str:
    """The missing-graph message as the released hook words it."""
    refresh = graph_check._quote_for_display(str(graph_check.HARNESS_ROOT / "harness" / "graph_refresh.py"))
    cwd_q = graph_check._quote_for_display(str(cwd))
    return (
        "[agent-harness] No code graph found for this project. Query "
        "tools (graph_query.py) will not work until one is built. "
        f"Build it with:\n  python {refresh} {cwd_q} --full\n"
        "(needs graphify installed and an LLM backend; ~minutes to tens "
        "of minutes on large repos -- confirm with the operator before "
        "running)."
    )


def _main_manual_stale(root: Path, built: str, head: str) -> str:
    refresh = graph_check._quote_for_display(str(graph_check.HARNESS_ROOT / "harness" / "graph_refresh.py"))
    root_q = graph_check._quote_for_display(str(root))
    return (
        f"[agent-harness] Code graph is STALE: built at commit "
        f"{built[:12]}, HEAD is {head[:12]}. Relationship queries may be "
        f"outdated. Refresh with:\n  python {refresh} {root_q}"
    )


@pytest.fixture
def switch_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Switch off, and any registry read, worktree lookup or refresh request fails the test."""
    monkeypatch.delenv(AUTO_ENV, raising=False)

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("nothing beyond the released hook's work may run while automatic refresh is off")

    monkeypatch.setattr(memory_store, "is_enrolled", boom)
    monkeypatch.setattr(memory_store, "git_common_dir", boom)
    monkeypatch.setattr(graph_auto, "checkout_kind", boom)
    monkeypatch.setattr(graph_auto, "request_refresh", boom)


def test_off_missing_graph_message_equals_the_released_text(tmp_path: Path, switch_off: None) -> None:
    assert graph_check.check(tmp_path) == _main_manual_missing(tmp_path)


def test_off_stale_graph_message_equals_the_released_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch_off: None, spawned: list[Path]
) -> None:
    built, head = "d" * 40, "f" * 40
    _write_graph(tmp_path, built_at=built)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: head)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)
    assert graph_check.check(tmp_path) == _main_manual_stale(tmp_path, built, head)
    assert spawned == []


def test_off_dirty_invalid_unknown_and_fresh_are_the_released_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch_off: None
) -> None:
    head = "a" * 40
    graph = _write_graph(tmp_path, built_at=head)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: head)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)
    assert graph_check.check(tmp_path) is None
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: True)
    assert "Working tree has uncommitted changes" in (graph_check.check(tmp_path) or "")
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: None)
    assert "Could not verify the code graph's git state" in (graph_check.check(tmp_path) or "")
    graph.write_text('{"nodes": [truncated', encoding="utf-8")
    assert f"Code graph at {graph} is INVALID" in (graph_check.check(tmp_path) or "")


def test_off_in_an_enrolled_repository_starts_nothing(
    tmp_path: Path, switch_off: None, spawned: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_graph(tmp_path, built_at="d" * 40)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: "f" * 40)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)
    message = graph_check.check(tmp_path)
    assert message is not None and "STALE" in message and "started in the background" not in message
    assert spawned == []


def test_off_user_scope_stays_quiet_when_there_is_no_graph(tmp_path: Path, switch_off: None) -> None:
    assert graph_check.check(tmp_path, user_scope=True) is None


def test_the_switch_file_turns_it_on_and_an_env_off_value_beats_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spawned: list[Path], enrolled: set[Path]
) -> None:
    _repo(tmp_path)
    enrolled.add(tmp_path.resolve())
    _write_graph(tmp_path, built_at="d" * 40)
    monkeypatch.delenv(AUTO_ENV, raising=False)
    switch = Path.home() / ".agent-harness" / "graph-auto" / "enabled"
    switch.parent.mkdir(parents=True)
    switch.write_text("", encoding="utf-8")
    message = graph_check.check(tmp_path)
    assert message is not None and "started in the background" in message
    assert spawned == [tmp_path]
    monkeypatch.setenv(AUTO_ENV, "off")
    again = graph_check.check(tmp_path)
    # (the repository holds the isolated home, so the manual report may say dirty or stale)
    assert again is not None and "started in the background" not in again
    assert "graph_refresh.py" in again
    assert spawned == [tmp_path]


def test_main_passes_user_scope_through(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    seen: list[bool] = []
    monkeypatch.setattr(graph_check, "check", lambda cwd, user_scope=False: seen.append(user_scope))
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    assert graph_check.main(["--user-scope"]) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    assert graph_check.main([]) == 0
    assert seen == [True, False]


# --- linked worktrees never build; they use the primary checkout's graph ---------------


def _fake_linked_worktree(primary: Path, worktree: Path, name: str = "wt") -> Path:
    """A worktree folder shaped like `git worktree add` made it, without running git."""
    (primary / ".git" / "worktrees" / name).mkdir(parents=True, exist_ok=True)
    worktree.mkdir(parents=True, exist_ok=True)
    (worktree / ".git").write_text(f"gitdir: {primary / '.git' / 'worktrees' / name}\n", encoding="utf-8")
    back_link = primary / ".git" / "worktrees" / name / "gitdir"
    back_link.write_text(f"{(worktree / '.git').as_posix()}\n", encoding="utf-8")
    return worktree


def test_a_folder_that_only_claims_to_be_a_worktree_gets_nothing_from_the_primary(
    tmp_path: Path, primary_repo: tuple[Path, str], spawned: list[Path]
) -> None:
    """Without git's back-link the folder is not this repository's worktree:
    it is not pointed at that graph and cannot cause that repository to refresh."""
    primary, _head = primary_repo
    _write_graph(primary, built_at="0" * 40)  # stale: a real worktree would start a refresh
    stranger = _fake_linked_worktree(primary, tmp_path / "stranger")
    (primary / ".git" / "worktrees" / "wt" / "gitdir").unlink()
    message = graph_check.check(stranger)
    assert message is not None and "No code graph found" in message and "linked worktree" not in message
    assert spawned == []


def test_a_primary_graph_without_a_commit_stamp_is_described_in_full_words(
    tmp_path: Path, primary_repo: tuple[Path, str], spawned: list[Path]
) -> None:
    primary, _head = primary_repo
    _write_graph(primary, built_at=None)
    worktree = _fake_linked_worktree(primary, tmp_path / "wt")
    message = graph_check.check(worktree)
    assert message is not None and "built at an unknown commit;" in message
    assert spawned == []


@pytest.fixture
def primary_repo(tmp_path: Path, enrolled: set[Path]) -> tuple[Path, str]:
    primary = tmp_path / "primary"
    head = _repo(primary)
    enrolled.add(primary.resolve())
    return primary, head


@pytest.mark.parametrize("nested", [True, False], ids=["inside-the-primary-tree", "beside-it"])
def test_a_worktree_is_pointed_at_the_primary_graph_and_builds_nothing(
    tmp_path: Path, primary_repo: tuple[Path, str], spawned: list[Path], nested: bool
) -> None:
    primary, head = primary_repo
    graph = _write_graph(primary, built_at=head)
    worktree = _fake_linked_worktree(primary, primary / "wt" if nested else tmp_path / "wt")
    message = graph_check.check(worktree)
    assert message is not None and message.count("\n") == 0
    assert "linked worktree" in message and "no code graph is built per worktree" in message
    assert str(graph) in message and head[:12] in message
    assert "graph_query.py --graph" in message
    assert spawned == []


def test_a_worktree_session_is_quiet_in_user_scope_when_the_primary_graph_is_current(
    tmp_path: Path, primary_repo: tuple[Path, str], spawned: list[Path]
) -> None:
    primary, head = primary_repo
    _write_graph(primary, built_at=head)
    worktree = _fake_linked_worktree(primary, tmp_path / "wt")
    assert graph_check.check(worktree, user_scope=True) is None
    assert spawned == []


def test_a_stale_primary_graph_is_refreshed_for_the_primary_not_the_worktree(
    tmp_path: Path, primary_repo: tuple[Path, str], spawned: list[Path]
) -> None:
    primary, _head = primary_repo
    _write_graph(primary, built_at="d" * 40)
    worktree = _fake_linked_worktree(primary, tmp_path / "wt")
    message = graph_check.check(worktree, user_scope=True)
    assert message is not None and "linked worktree" in message and "started in the background" in message
    assert spawned == [primary]


def test_a_missing_primary_graph_is_built_for_the_primary_only(
    tmp_path: Path, primary_repo: tuple[Path, str], spawned: list[Path]
) -> None:
    primary, _head = primary_repo
    worktree = _fake_linked_worktree(primary, tmp_path / "wt")
    message = graph_check.check(worktree)
    assert message is not None and "linked worktree" in message and "background" in message
    assert spawned == [primary]


def test_a_worktree_of_an_unenrolled_primary_gets_the_manual_report_and_no_build(
    tmp_path: Path, spawned: list[Path]
) -> None:
    primary = tmp_path / "primary"
    head = _repo(primary)
    _write_graph(primary, built_at=head)
    worktree = _fake_linked_worktree(primary, tmp_path / "wt")
    message = graph_check.check(worktree)
    assert message is not None and "No code graph found" in message
    assert message == _main_manual_missing(worktree)  # no automatic-build command is offered for a worktree
    assert graph_check.check(worktree, user_scope=True) is None
    assert spawned == []


def test_a_gitfile_that_is_not_a_worktree_never_builds(
    tmp_path: Path, enrolled: set[Path], spawned: list[Path]
) -> None:
    """A submodule's `.git` file points into `.git/modules/`; it is not a worktree of anything."""
    outer = tmp_path / "outer"
    _repo(outer)
    enrolled.add(outer.resolve())
    (outer / ".git" / "modules" / "sub").mkdir(parents=True)
    sub = outer / "sub"
    sub.mkdir()
    (sub / ".git").write_text("gitdir: ../.git/modules/sub\n", encoding="utf-8")
    enrolled.add(sub.resolve())
    message = graph_check.check(sub)
    assert message is not None and "No code graph found" in message
    assert spawned == []


def test_a_worktree_with_its_own_hand_built_graph_is_never_refreshed(
    tmp_path: Path, primary_repo: tuple[Path, str], spawned: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, _head = primary_repo
    _write_graph(primary, built_at="d" * 40)
    worktree = _fake_linked_worktree(primary, tmp_path / "wt")
    _write_graph(worktree, built_at="e" * 40)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: "f" * 40)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)
    message = graph_check.check(worktree)
    assert message is not None and "STALE" in message and "graph_refresh.py" in message
    assert spawned == []


def test_a_real_linked_worktree_uses_the_primary_graph(
    tmp_path: Path, primary_repo: tuple[Path, str], spawned: list[Path]
) -> None:
    primary, head = primary_repo
    graph = _write_graph(primary, built_at=head)
    worktree = tmp_path / "wt"
    _git(primary, "worktree", "add", "-q", str(worktree), "-b", "side")
    message = graph_check.check(worktree)
    assert message is not None and str(graph) in message and "linked worktree" in message
    assert spawned == []


def test_a_repeat_of_an_unchanged_graph_is_silent_after_it_was_said_once(
    tmp_path: Path, spawned: list[Path], enrolled: set[Path]
) -> None:
    head = _repo(tmp_path)
    enrolled.add(tmp_path.resolve())
    _write_graph(tmp_path, built_at="d" * 40)
    state = Path.home() / ".agent-harness" / "graph-auto" / memory_store.project_id_for(tmp_path) / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(
        json.dumps({"head": head, "ok": True, "started_at": time.time() - 500, "finished_at": time.time() - 400}),
        encoding="utf-8",
    )
    first = graph_check.check(tmp_path)
    assert first is not None and "already ran" in first
    assert graph_check.check(tmp_path) is None
    assert graph_check.check(tmp_path, user_scope=True) is None
    assert spawned == []


def test_another_repositorys_running_refresh_is_reported_and_nothing_starts(
    tmp_path: Path, spawned: list[Path], enrolled: set[Path]
) -> None:
    _repo(tmp_path)
    enrolled.add(tmp_path.resolve())
    _write_graph(tmp_path, built_at="d" * 40)
    lock = Path.home() / ".agent-harness" / "graph-auto" / "refresh.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text(
        json.dumps({"pid": 1, "started_at": time.time(), "head": "h", "repo": str(tmp_path / "elsewhere")}),
        encoding="utf-8",
    )
    message = graph_check.check(tmp_path)
    assert message is not None and "another repository" in message and "later session start" in message
    assert spawned == []


# --- the hook entry point never fails ------------------------------------------------


def test_main_survives_a_numeric_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import io

    seen: list[Path] = []
    monkeypatch.setattr(graph_check, "check", lambda cwd, **kw: seen.append(cwd))
    monkeypatch.setattr("sys.stdin", io.StringIO('{"cwd": 12345}'))
    assert graph_check.main([]) == 0
    assert seen == [Path.cwd()]


def test_main_survives_undecodable_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    monkeypatch.setattr(graph_check, "check", lambda cwd, **kw: None)
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"\xff\xfe\x00bad"), encoding="utf-8"))
    assert graph_check.main([]) == 0


def test_main_survives_a_message_the_console_cannot_encode(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    class _BadOut:
        def write(self, _text: str) -> int:
            raise UnicodeEncodeError("ascii", "é", 0, 1, "cannot encode")

        def flush(self) -> None:
            return None

    monkeypatch.setattr(graph_check, "check", lambda cwd, **kw: "café")
    monkeypatch.setattr("sys.stdin", io.StringIO("{}"))
    monkeypatch.setattr("sys.stdout", _BadOut())
    assert graph_check.main([]) == 0
