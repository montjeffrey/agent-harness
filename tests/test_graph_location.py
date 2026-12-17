"""Tests for the shared graph-location contract (harness.graph_location):
repo-bound discovery and fresh/stale/dirty/invalid health reporting.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness import graph_location
from harness.graph_location import GraphHealth


def _write_graph(root: Path, built_at: str | None = None) -> Path:
    out = root / "graphify-out"
    out.mkdir(parents=True)
    payload: dict = {"nodes": [], "links": []}
    if built_at is not None:
        payload["built_at_commit"] = built_at
    graph = out / "graph.json"
    graph.write_text(json.dumps(payload), encoding="utf-8")
    return graph


def _make_git_marker(root: Path) -> None:
    (root / ".git").mkdir(parents=True)


# --- repo-bound discovery -------------------------------------------------


def test_find_graph_in_repo_bounded_to_start_without_git_boundary(tmp_path: Path) -> None:
    """HIGH-3: with no `.git` boundary anywhere, discovery must NOT walk
    unbounded -- it only ever checks `start` itself, never an ancestor
    that could belong to an unrelated project (zip extract, pre-`git init`
    checkout, scratch dir under home)."""
    _write_graph(tmp_path)
    nested = tmp_path / "a" / "b" / "c"
    nested.mkdir(parents=True)
    assert graph_location.find_graph_in_repo(nested, stop_at=tmp_path) is None


def test_find_graph_in_repo_finds_graph_at_start_without_git_boundary(tmp_path: Path) -> None:
    graph = _write_graph(tmp_path)
    assert graph_location.find_graph_in_repo(tmp_path) == graph


def test_find_graph_in_repo_returns_none_when_missing(tmp_path: Path) -> None:
    empty_dir = tmp_path / "no_graph_here"
    empty_dir.mkdir()
    assert graph_location.find_graph_in_repo(empty_dir) is None


def test_find_graph_in_repo_does_not_borrow_unrelated_ancestor_graph_several_levels_up(
    tmp_path: Path,
) -> None:
    """No `.git` anywhere: a graph.json several levels up (e.g. left behind
    by an unrelated project or a scratch checkout) must never be borrowed."""
    _write_graph(tmp_path)
    deeply_nested = tmp_path / "unrelated" / "scratch" / "workdir"
    deeply_nested.mkdir(parents=True)
    assert graph_location.find_graph_in_repo(deeply_nested, stop_at=tmp_path) is None


def test_find_graph_in_repo_resolves_symlinks_and_stays_within_boundary(tmp_path: Path) -> None:
    real_repo = tmp_path / "real_repo"
    _make_git_marker(real_repo)
    graph = _write_graph(real_repo)

    outside = tmp_path / "outside"
    outside.mkdir()
    link = outside / "link_to_repo"
    try:
        link.symlink_to(real_repo, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported/permitted in this environment")

    found = graph_location.find_graph_in_repo(link)
    assert found == graph
    # the resolved graph must live inside the real repo boundary, not
    # wherever the (unresolved) symlink happened to sit
    assert real_repo.resolve() in found.resolve().parents


def test_nested_repo_never_borrows_parent_graph(tmp_path: Path) -> None:
    """A nested repo (its own .git) must not resolve to an outer repo's graph."""
    parent = tmp_path / "parent"
    _make_git_marker(parent)
    _write_graph(parent)

    nested_repo = parent / "vendor" / "nested-repo"
    _make_git_marker(nested_repo)
    start = nested_repo / "src"
    start.mkdir(parents=True)

    assert graph_location.find_graph_in_repo(start) is None


def test_nested_repo_finds_its_own_graph_not_parents(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    _make_git_marker(parent)
    _write_graph(parent, built_at="parentcommit")

    nested_repo = parent / "vendor" / "nested-repo"
    _make_git_marker(nested_repo)
    own_graph = _write_graph(nested_repo, built_at="nestedcommit")

    start = nested_repo / "src"
    start.mkdir(parents=True)

    found = graph_location.find_graph_in_repo(start)
    assert found == own_graph


def test_find_repo_root_stops_at_nearest_git_marker(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    _make_git_marker(parent)
    nested_repo = parent / "vendor" / "nested-repo"
    _make_git_marker(nested_repo)
    start = nested_repo / "src"
    start.mkdir(parents=True)

    assert graph_location.find_repo_root(start) == nested_repo


def test_find_repo_root_returns_none_with_no_git_marker(tmp_path: Path) -> None:
    empty_dir = tmp_path / "no_git_here"
    empty_dir.mkdir()
    assert graph_location.find_repo_root(empty_dir, stop_at=tmp_path) is None


# --- health reporting -------------------------------------------------


def test_report_health_missing_graph(tmp_path: Path) -> None:
    health = graph_location.report_health(tmp_path / "graphify-out" / "graph.json")
    assert health == GraphHealth.MISSING


def test_report_health_invalid_for_corrupt_json(tmp_path: Path) -> None:
    out = tmp_path / "graphify-out"
    out.mkdir()
    graph = out / "graph.json"
    graph.write_text('{"nodes": [truncated garbage', encoding="utf-8")
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.INVALID


def test_report_health_invalid_for_wrong_shape(tmp_path: Path) -> None:
    out = tmp_path / "graphify-out"
    out.mkdir()
    graph = out / "graph.json"
    graph.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.INVALID


def test_report_health_never_reports_fresh_for_invalid(tmp_path: Path, monkeypatch) -> None:
    """Regression guard: even if git state looks pristine, corrupt JSON must
    never be reported as fresh."""
    out = tmp_path / "graphify-out"
    out.mkdir()
    graph = out / "graph.json"
    graph.write_text("not json at all", encoding="utf-8")
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: "a" * 40)
    assert graph_location.report_health(graph, tmp_path) != GraphHealth.FRESH
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.INVALID


def test_report_health_dirty_when_working_tree_has_changes(tmp_path: Path, monkeypatch) -> None:
    graph = _write_graph(tmp_path, built_at="a" * 40)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: True)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: "a" * 40)
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


def test_report_health_never_reports_fresh_when_dirty(tmp_path: Path, monkeypatch) -> None:
    """Regression guard: a dirty working tree must never be reported fresh,
    even when built_at_commit matches HEAD exactly."""
    head = "a" * 40
    graph = _write_graph(tmp_path, built_at=head)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: True)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: head)
    assert graph_location.report_health(graph, tmp_path) != GraphHealth.FRESH


def test_report_health_stale_when_commit_mismatches(tmp_path: Path, monkeypatch) -> None:
    graph = _write_graph(tmp_path, built_at="dead" + "b" * 36)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: "f" * 40)
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.STALE


def test_report_health_fresh_when_clean_and_matching(tmp_path: Path, monkeypatch) -> None:
    head = "ab12cd34" + "0" * 32
    graph = _write_graph(tmp_path, built_at=head[:12])
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: head)
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.FRESH


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         *args],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True, timeout=30,
    )
    return result.stdout.strip()


def _git_init_with_file(root: Path, name: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    (root / name).write_text("x = 1\n", encoding="utf-8")


def _committed_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    (root / "app.py").write_text("print('hi')\n", encoding="utf-8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-q", "-m", "init")
    return _git(root, "rev-parse", "HEAD")


def test_graph_git_exclusion_names_the_graph_output_directory() -> None:
    """memory_store spells the exclude line literally; it must not drift
    from the directory graphs are actually written to."""
    from harness import memory_store

    expected = f"{graph_location.GRAPH_RELATIVE_PATH.parent.as_posix()}/"
    assert memory_store.GRAPH_EXCLUDE_LINE == expected
    assert expected.rstrip("/") in graph_location.HARNESS_OUTPUT_DIRS


def test_untracked_harness_output_does_not_make_the_graph_dirty(tmp_path: Path) -> None:
    """Real git, no exclude line: the graph's own untracked output directory
    (and project memory beside it) must not condemn a graph just built."""
    head = _committed_repo(tmp_path)
    graph = _write_graph(tmp_path, built_at=head)
    (tmp_path / "graphify-out" / "cache").mkdir()
    (tmp_path / "graphify-out" / "cache" / "x.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".agent-harness").mkdir()
    (tmp_path / ".agent-harness" / "scope.md").write_text("# scope\n", encoding="utf-8")
    assert "graphify-out" in _git(tmp_path, "status", "--porcelain")

    assert graph_location.git_is_dirty(tmp_path) is False
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.FRESH


def test_source_changes_still_make_the_graph_dirty_beside_harness_output(
    tmp_path: Path,
) -> None:
    head = _committed_repo(tmp_path)
    graph = _write_graph(tmp_path, built_at=head)
    (tmp_path / "app.py").write_text("print('changed')\n", encoding="utf-8")
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY

    _git(tmp_path, "checkout", "--", "app.py")
    (tmp_path / "new_module.py").write_text("x = 1\n", encoding="utf-8")
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


def test_only_the_graph_dirs_own_output_is_ignored_not_any_graphify_out(
    tmp_path: Path,
) -> None:
    """The exclusion is anchored at repo_root: a nested project's
    `sub/graphify-out/` is still a change to this repository."""
    head = _committed_repo(tmp_path)
    graph = _write_graph(tmp_path, built_at=head)
    nested = tmp_path / "sub" / "graphify-out"
    nested.mkdir(parents=True)
    (nested / "graph.json").write_text("{}", encoding="utf-8")
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


def test_report_health_unknown_when_git_state_cannot_be_determined(tmp_path: Path) -> None:
    """HIGH-1 regression guard: a REAL non-git tmp_path (no `.git` anywhere,
    `git status`/`git rev-parse` will both fail) with a valid graph present
    must never be silently reported FRESH. No monkeypatching of the git
    helpers here -- this exercises the real subprocess path."""
    graph = _write_graph(tmp_path, built_at="a" * 40)
    health = graph_location.report_health(graph, tmp_path)
    assert health != GraphHealth.FRESH
    assert health == GraphHealth.UNKNOWN


def test_report_health_unknown_when_dirty_undetermined_but_head_known(tmp_path: Path, monkeypatch) -> None:
    graph = _write_graph(tmp_path, built_at="a" * 40)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: None)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: "a" * 40)
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.UNKNOWN


def test_report_health_unknown_when_dirty_false_but_head_unknown(tmp_path: Path, monkeypatch) -> None:
    graph = _write_graph(tmp_path, built_at="a" * 40)
    monkeypatch.setattr(graph_location, "git_is_dirty", lambda *_args: False)
    monkeypatch.setattr(graph_location, "git_head", lambda _root: None)
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.UNKNOWN


def test_load_graph_metadata_returns_none_for_invalid_utf8(tmp_path: Path) -> None:
    """MEDIUM-1 regression guard: invalid UTF-8 bytes must degrade to
    INVALID (None), never raise UnicodeDecodeError."""
    path = tmp_path / "graph.json"
    path.write_bytes(b"\xff\xfe not valid utf-8 at all")
    assert graph_location.load_graph_metadata(path) is None


def test_report_health_invalid_for_binary_garbage_not_a_crash(tmp_path: Path) -> None:
    out = tmp_path / "graphify-out"
    out.mkdir()
    graph = out / "graph.json"
    graph.write_bytes(b"\xff\xfe\x00\x01binary garbage")
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.INVALID


def test_load_graph_metadata_returns_none_for_truncated_file(tmp_path: Path) -> None:
    path = tmp_path / "graph.json"
    path.write_text('{"nodes": [{"id": "n1"', encoding="utf-8")
    assert graph_location.load_graph_metadata(path) is None


# --- INDEX_RELATIVE_PATH: shared constant for the optional semantic index --


def test_index_relative_path_is_sibling_of_graph_relative_path() -> None:
    assert graph_location.INDEX_RELATIVE_PATH.parent == graph_location.GRAPH_RELATIVE_PATH.parent
    assert graph_location.INDEX_RELATIVE_PATH.name == "semantic-index"
    assert graph_location.INDEX_RELATIVE_PATH != graph_location.GRAPH_RELATIVE_PATH


def test_load_graph_metadata_parses_valid_graph(tmp_path: Path) -> None:
    path = tmp_path / "graph.json"
    path.write_text(json.dumps({"nodes": [], "links": [], "built_at_commit": "abc123"}), encoding="utf-8")
    metadata = graph_location.load_graph_metadata(path)
    assert metadata is not None
    assert metadata["built_at_commit"] == "abc123"


# --- git subprocesses must never inherit the caller's stdin ---------------
#
# Regression guard for a real 20 s-per-call hang: inside the stdio MCP server
# the process stdin is the live JSON-RPC pipe, and a git child that inherits
# it blocks before git even starts (GIT_TRACE emits nothing) until the 10 s
# timeout fires. `memory_context` reaches both calls below via
# `memory_graph.build_annotator` -> `report_health`, so the two of them cost a
# flat 20 s. Closing stdin brings each call back to ~0.03 s.
#
# This can only be reproduced end-to-end through a running server (see
# tests/test_mcp_stdio.py); these assertions are the cheap deterministic
# guard that must never be allowed to regress.


class _RecordingRun:
    """Stand-in for `subprocess.run` that records kwargs and returns success."""

    def __init__(self, stdout: str = "") -> None:
        self.calls: list[tuple[tuple, dict]] = []
        self._stdout = stdout
        # Optional per-subcommand stdout, so one recorder can answer both
        # `git status --porcelain` and `git rev-parse HEAD` distinctly.
        self.stdout_by_subcommand: dict[str, str] = {}

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        stdout = self._stdout
        for token in args[0]:
            if token in self.stdout_by_subcommand:
                stdout = self.stdout_by_subcommand[token]
                break
        return subprocess.CompletedProcess(args[0], 0, stdout, "")


def test_git_head_closes_stdin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    recorder = _RecordingRun("abc123\n")
    monkeypatch.setattr(graph_location.subprocess, "run", recorder)

    assert graph_location.git_head(tmp_path) == "abc123"

    (_args, kwargs) = recorder.calls[0]
    assert kwargs["stdin"] is subprocess.DEVNULL


def test_git_is_dirty_closes_stdin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    recorder = _RecordingRun("")
    monkeypatch.setattr(graph_location.subprocess, "run", recorder)

    assert graph_location.git_is_dirty(tmp_path) is False

    (_args, kwargs) = recorder.calls[0]
    assert kwargs["stdin"] is subprocess.DEVNULL


def test_report_health_closes_stdin_on_every_git_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Whole-path guard: no git call report_health makes may inherit stdin."""
    _make_git_marker(tmp_path)
    graph = _write_graph(tmp_path, built_at="abc123")
    # Clean tree ("" from `status --porcelain`) so report_health goes on to
    # call `rev-parse HEAD` as well -- a dirty tree short-circuits after one
    # call and would leave the second site unguarded.
    recorder = _RecordingRun()
    recorder.stdout_by_subcommand = {"status": "", "rev-parse": "abc123\n"}
    monkeypatch.setattr(graph_location.subprocess, "run", recorder)

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.FRESH
    assert len(recorder.calls) == 2, "report_health should make two git calls"
    for _args, kwargs in recorder.calls:
        assert kwargs["stdin"] is subprocess.DEVNULL


# --- untracked files the graph already covers ------------------------------------------------
#
# graphify scans the files on disk, not git's index, and records each file it
# scanned in graphify-out/manifest.json: the modification time it saw, and when
# it wrote that row. It writes the row after the build, so an edit made while
# the build ran is recorded as if it had been scanned; only a file that was
# already old when its row was written is certain to be what the graph holds.


def _untracked(root: Path, name: str, text: str = "note\n") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


HOUR = 3600.0


def _read_by_graph(graph: Path, names: list[str], *, age: float = 24 * HOUR) -> None:
    """The manifest graphify leaves, keyed relative to the folder it scanned.
    Each file was last changed `age` seconds before its row was written."""
    root = graph.parent.parent
    now = time.time()
    rows = {}
    for name in names:
        os.utime(root / name, (now - age, now - age))
        rows[name] = {"mtime": (root / name).stat().st_mtime, "seen": now, "ast_hash": "x"}
    (graph.parent / "manifest.json").write_text(json.dumps(rows), encoding="utf-8")


def _covered_repo(root: Path, names: list[str]) -> Path:
    head = _committed_repo(root)
    for name in names:
        _untracked(root, name)
    graph = _write_graph(root, built_at=head)
    _read_by_graph(graph, ["app.py", *names])
    return graph


def test_an_untracked_file_the_graph_read_does_not_make_it_dirty(tmp_path: Path) -> None:
    graph = _covered_repo(tmp_path, ["docs/plans/01-old.md", "notes/draft.txt"])

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.FRESH


def test_an_untracked_file_the_graph_did_not_read_makes_it_dirty(tmp_path: Path) -> None:
    graph = _covered_repo(tmp_path, ["docs/plans/01-old.md"])
    _untracked(tmp_path, "docs/plans/02-new.md")

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


def test_an_untracked_file_changed_since_the_graph_read_it_makes_it_dirty(tmp_path: Path) -> None:
    graph = _covered_repo(tmp_path, ["docs/plans/01-old.md"])
    (tmp_path / "docs/plans/01-old.md").write_text("changed\n", encoding="utf-8")

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


def test_a_renamed_untracked_file_makes_it_dirty(tmp_path: Path) -> None:
    """A rename keeps every timestamp on some systems; the new name is still unread."""
    graph = _covered_repo(tmp_path, ["old_name.py"])
    os.replace(tmp_path / "old_name.py", tmp_path / "new_name.py")

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


def test_a_file_copied_in_with_an_old_date_makes_it_dirty(tmp_path: Path) -> None:
    graph = _covered_repo(tmp_path, [])
    path = _untracked(tmp_path, "imported/old-report.md")
    os.utime(path, (1_000_000_000, 1_000_000_000))

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


def test_a_tracked_change_is_dirty_even_if_the_graph_read_it(tmp_path: Path) -> None:
    graph = _covered_repo(tmp_path, [])
    (tmp_path / "app.py").write_text("print('changed')\n", encoding="utf-8")
    graph.write_text(graph.read_text(encoding="utf-8"), encoding="utf-8")
    _read_by_graph(graph, ["app.py"])

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


def test_without_a_manifest_every_untracked_file_counts(tmp_path: Path) -> None:
    graph = _covered_repo(tmp_path, ["docs/plans/01-old.md"])
    (graph.parent / "manifest.json").unlink()

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY
    assert graph_location.git_is_dirty(tmp_path) is True


@pytest.mark.parametrize("content", ["", "not json", "[]", '{"a.md": 5}', '{"a.md": {"mtime": "x"}}'])
def test_an_unusable_manifest_counts_every_untracked_file(tmp_path: Path, content: str) -> None:
    graph = _covered_repo(tmp_path, ["a.md"])
    (graph.parent / "manifest.json").write_text(content, encoding="utf-8")

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


def test_an_untracked_folder_is_judged_by_the_files_inside_it(tmp_path: Path) -> None:
    graph = _covered_repo(tmp_path, ["new_pkg/a.py"])
    _untracked(tmp_path, "new_pkg/deep/b.py")

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


def test_an_untracked_nested_repository_counts(tmp_path: Path) -> None:
    graph = _covered_repo(tmp_path, [])
    _git_init_with_file(tmp_path / "vendored", "lib.py")

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


def test_a_graph_in_a_subfolder_matches_paths_to_its_own_folder(tmp_path: Path) -> None:
    head = _committed_repo(tmp_path)
    service = tmp_path / "svc"
    _untracked(service, "notes/plan.md")
    graph = _write_graph(service, built_at=head)
    _read_by_graph(graph, ["notes/plan.md"])

    assert graph_location.report_health(graph, service) == GraphHealth.FRESH
    _untracked(service, "new_module.py")
    assert graph_location.report_health(graph, service) == GraphHealth.DIRTY


def test_untracked_names_with_spaces_and_non_ascii_letters_are_matched(tmp_path: Path) -> None:
    graph = _covered_repo(tmp_path, ["docs/plans/my plan \u00e9t\u00e9.md"])

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.FRESH


def test_a_real_graphify_build_covers_the_untracked_files_it_read(tmp_path: Path) -> None:
    """The manifest as graphify really writes it, not as these tests imitate it."""
    from harness import graph_refresh

    if not graph_refresh.detect_graphify().available:
        pytest.skip("graphify is not installed here")
    _committed_repo(tmp_path)
    (tmp_path / ".git" / "info" / "exclude").write_text("graphify-out/\n", encoding="utf-8")
    helper = _untracked(tmp_path, "helper.py", "def helper():\n    return 1\n")
    os.utime(helper, (time.time() - 24 * HOUR, time.time() - 24 * HOUR))
    subprocess.run(
        [sys.executable, "-P", "-m", "graphify", "update", str(tmp_path)],
        cwd=tmp_path, capture_output=True, check=True, timeout=600,
    )
    graph = tmp_path / "graphify-out" / "graph.json"
    rows = json.loads((graph.parent / "manifest.json").read_text(encoding="utf-8"))
    if "seen" not in rows["helper.py"]:
        assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY
        pytest.skip("this graphify does not record when it scanned a file")

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.FRESH
    _untracked(tmp_path, "later.py", "def later():\n    return 2\n")
    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


@pytest.mark.parametrize("age", [0.0, 60.0, 1 * HOUR])
def test_a_file_changed_shortly_before_it_was_recorded_counts(tmp_path: Path, age: float) -> None:
    """It may have been edited while the build ran. graphify keeps the row as it
    is while the file stays unchanged, so later builds do not hide this."""
    graph = _covered_repo(tmp_path, ["src/victim.py"])
    _read_by_graph(graph, ["src/victim.py"], age=age)

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


@pytest.mark.parametrize("seen", [None, "x", True, 10**400, float("nan")])
def test_a_row_that_does_not_say_when_it_was_written_counts(tmp_path: Path, seen: object) -> None:
    graph = _covered_repo(tmp_path, ["a.md"])
    rows = json.loads((graph.parent / "manifest.json").read_text(encoding="utf-8"))
    rows["a.md"]["seen"] = seen
    (graph.parent / "manifest.json").write_text(json.dumps(rows), encoding="utf-8")

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


def test_without_a_manifest_new_folders_are_not_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer is already known, so no second git process is started."""
    graph = _covered_repo(tmp_path, ["new_pkg/a.py"])
    (graph.parent / "manifest.json").unlink()
    calls: list[bool] = []
    real = graph_location._git_status

    def counted(repo_root, pathspec, every_file=False):  # noqa: ANN001, ANN202
        calls.append(every_file)
        return real(repo_root, pathspec, every_file)

    monkeypatch.setattr(graph_location, "_git_status", counted)

    assert graph_location.git_is_dirty(tmp_path, graph) is True
    assert calls == [False]


def test_a_file_graphify_failed_to_parse_counts(tmp_path: Path) -> None:
    graph = _covered_repo(tmp_path, ["broken.py"])
    rows = json.loads((graph.parent / "manifest.json").read_text(encoding="utf-8"))
    rows["broken.py"]["ast_hash"] = ""
    (graph.parent / "manifest.json").write_text(json.dumps(rows), encoding="utf-8")

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.DIRTY


@pytest.mark.parametrize(
    ("origin", "semantic_hash", "expected"),
    [
        ("semantic", "", GraphHealth.DIRTY),
        ("semantic", "x", GraphHealth.FRESH),
        ("ast", "", GraphHealth.FRESH),
        (None, "", GraphHealth.DIRTY),
    ],
)
def test_a_document_whose_model_written_nodes_are_out_of_date_counts(
    tmp_path: Path, origin: str | None, semantic_hash: str, expected: GraphHealth
) -> None:
    """A code-only update records an edited document but keeps the nodes a
    language model wrote from its old text, and blanks `semantic_hash`."""
    graph = _covered_repo(tmp_path, ["docs/plan.md"])
    data = json.loads(graph.read_text(encoding="utf-8"))
    data["nodes"].append({"id": "plan", "source_file": "docs/plan.md", "_origin": origin})
    graph.write_text(json.dumps(data), encoding="utf-8")
    rows = json.loads((graph.parent / "manifest.json").read_text(encoding="utf-8"))
    rows["docs/plan.md"]["semantic_hash"] = semantic_hash
    (graph.parent / "manifest.json").write_text(json.dumps(rows), encoding="utf-8")

    assert graph_location.report_health(graph, tmp_path) == expected


def test_an_untracked_folder_the_graph_covers_is_clean(tmp_path: Path) -> None:
    graph = _covered_repo(tmp_path, ["new_pkg/a.py", "new_pkg/deep/b.py"])

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.FRESH


def test_a_repository_that_hides_untracked_files_keeps_doing_so(tmp_path: Path) -> None:
    graph = _covered_repo(tmp_path, [])
    _git(tmp_path, "config", "status.showUntrackedFiles", "no")
    _untracked(tmp_path, "scratch/later.md")

    assert graph_location.report_health(graph, tmp_path) == GraphHealth.FRESH


def test_a_relative_graph_path_is_matched_like_an_absolute_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = _covered_repo(tmp_path, ["notes/plan.md"])
    monkeypatch.chdir(tmp_path)

    assert graph_location.report_health(Path("graphify-out/graph.json")) == GraphHealth.FRESH


def test_the_safety_gap_is_longer_than_a_background_build_may_run() -> None:
    from harness import graph_auto

    assert graph_location._LONGEST_BUILD_SECONDS > graph_auto.WORKER_TIMEOUT_SECONDS
