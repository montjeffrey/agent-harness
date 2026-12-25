"""Task-scoped branches, private plans, and path conflict coordination."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from harness import local_commits, mcp_server, memory_store, work

NOW = datetime(2026, 8, 24, 12, 0, tzinfo=timezone.utc)


def _run(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _run(root, "init")
    _run(root, "config", "user.name", "Test User")
    _run(root, "config", "user.email", "test@example.test")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("value = 1\n", encoding="utf-8")
    (root / "README.md").write_text("# Test\n", encoding="utf-8")
    _run(root, "add", ".")
    _run(root, "commit", "-m", "initial")
    memory_store.register_project(root)  # the MCP tools only act on enrolled projects
    return root


def test_start_records_a_private_plan_and_switches_a_clean_primary_checkout(repo: Path) -> None:
    task = work.start(repo, "Change the app value", "codex-chat-a", ["src/app.py"], now=NOW)

    assert task.status == work.ACTIVE
    assert task.worktree == str(repo)
    assert task.base_sha == _run(repo, "rev-parse", "HEAD")
    assert _run(repo, "branch", "--show-current") == task.branch
    assert Path(task.plan_path).is_file()
    assert not Path(task.plan_path).is_relative_to(repo)
    assert _run(repo, "status", "--porcelain") == ""


def test_active_overlapping_paths_are_refused_even_for_two_codex_sessions(repo: Path) -> None:
    work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)

    with pytest.raises(work.WorkError, match="overlap active task"):
        work.start(repo, "Change source tree", "codex-chat-b", ["src"], now=NOW)


def test_parallel_non_overlapping_task_gets_an_external_worktree(repo: Path) -> None:
    first = work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)
    second = work.start(repo, "Change readme", "claude-chat-b", ["README.md"], agent="claude", now=NOW)

    assert first.worktree == str(repo)
    assert Path(second.worktree).is_dir()
    assert not Path(second.worktree).is_relative_to(repo)
    assert _run(repo, "-C", second.worktree, "branch", "--show-current") == second.branch
    assert _run(repo, "status", "--porcelain") == ""

    # Agents operate from the returned worktree, so task state must resolve
    # through Git's common directory rather than the original checkout path.
    assert work.find_task(Path(second.worktree), second.id)[1] == second


def test_dirty_primary_checkout_causes_auto_mode_to_isolate(repo: Path) -> None:
    (repo / "uncommitted.txt").write_text("local work\n", encoding="utf-8")

    task = work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)

    assert Path(task.worktree).is_dir()
    assert Path(task.worktree) != repo
    assert (repo / "uncommitted.txt").exists()


def test_diff_uses_the_recorded_base_and_includes_uncommitted_changes(repo: Path) -> None:
    task = work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)
    target = Path(task.worktree) / "src" / "app.py"
    target.write_text("value = 2\n", encoding="utf-8")

    result = work.diff(repo, task.id)

    assert "-value = 1" in result
    assert "+value = 2" in result


def test_finish_requires_owning_session_and_releases_path_claim(repo: Path) -> None:
    task = work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)

    with pytest.raises(work.WorkError, match="belongs to session"):
        work.finish(repo, task.id, "codex-chat-b", now=NOW)

    finished = work.finish(repo, task.id, "codex-chat-a", now=NOW)
    replacement = work.start(repo, "Take over application", "codex-chat-b", ["src/app.py"], now=NOW)

    assert finished.status == work.DONE
    assert replacement.status == work.ACTIVE


def test_cli_reports_recoverable_error_shape_for_invalid_path(repo: Path, capsys: pytest.CaptureFixture) -> None:
    rc = work.main([
        "start", "--project", str(repo), "--summary", "Bad claim", "--session", "codex-chat-a", "--path", "../outside"
    ])

    captured = capsys.readouterr()
    assert rc == 2
    assert "status: error" in captured.err
    assert "next_actions:" in captured.err


def test_mcp_work_actions_expose_start_status_diff_and_finish(repo: Path) -> None:
    started = mcp_server.dispatch_work(
        "work_start",
        {"project": str(repo), "summary": "Change application", "session": "codex-chat-a", "paths": "src/app.py"},
    )
    task_id = started.split("started ", 1)[1].split("\n", 1)[0]
    (repo / "src" / "app.py").write_text("value = 2\n", encoding="utf-8")

    status = mcp_server.dispatch_work("work_status", {"project": str(repo), "active_only": True})
    changed = mcp_server.dispatch_work("work_diff", {"project": str(repo), "task_id": task_id})
    finished = mcp_server.dispatch_work(
        "work_finish", {"project": str(repo), "task_id": task_id, "session": "codex-chat-a"}
    )

    assert "status: success" in started
    assert task_id in status
    assert "+value = 2" in changed
    assert "released path claims" in finished


def test_mcp_work_start_surfaces_overlap_as_a_recoverable_error(repo: Path) -> None:
    mcp_server.dispatch_work(
        "work_start",
        {"project": str(repo), "summary": "Change application", "session": "codex-chat-a", "paths": "src/app.py"},
    )

    out = mcp_server.dispatch_work(
        "work_start",
        {"project": str(repo), "summary": "Change source", "session": "codex-chat-b", "paths": "src"},
    )

    assert "status: error" in out
    assert "overlap active task" in out


# --- the base a task starts from -------------------------------------------
#
# A checkout's local `main` can sit months behind its remote (seen: the ECC
# clone's local main 4,217 commits behind origin/main). Basing a task on that
# HEAD makes every diff and PR carry the whole gap. When HEAD is strictly
# behind the remote default branch, it holds nothing the remote lacks, so the
# remote tip is the base. When HEAD has commits of its own, it stays the base
# -- moving would drop them -- and the caller is warned instead. Remote-
# tracking refs are used as they are: `work_start` never fetches.


@pytest.fixture
def clone(tmp_path: Path, repo: Path) -> Path:
    """A clone whose origin/HEAD -> origin/main, like any `git clone`."""
    remote = tmp_path / "remote.git"
    _run(tmp_path, "init", "--bare", "--initial-branch=main", str(remote))
    _run(repo, "branch", "-M", "main")
    _run(repo, "remote", "add", "origin", str(remote))
    _run(repo, "push", "-q", "origin", "main")
    root = tmp_path / "clone"
    _run(tmp_path, "clone", "-q", str(remote), str(root))
    _run(root, "config", "user.name", "Test User")
    _run(root, "config", "user.email", "test@example.test")
    memory_store.register_project(root)
    return root


def _advance_remote(seed: Path, name: str) -> str:
    """Land a commit on the remote's main from the seed repository."""
    tip = _commit(seed, name, f"upstream {name}")
    _run(seed, "push", "-q", "origin", "main")
    return tip


def test_start_bases_on_the_remote_default_when_local_head_is_behind(repo: Path, clone: Path) -> None:
    stale = _run(clone, "rev-parse", "HEAD")
    tip = _advance_remote(repo, "upstream.txt")
    _run(clone, "fetch", "-q")
    assert _run(clone, "rev-parse", "main") == stale  # local main untouched by fetch

    task, choice = work.start_with_base(clone, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)

    assert task.base_sha == tip == choice.sha
    assert choice.source == "origin/main"
    assert "behind origin/main" in (choice.note or "")
    assert _run(Path(task.worktree), "rev-parse", "HEAD") == tip
    assert (Path(task.worktree) / "upstream.txt").is_file()
    # Cut from the SHA, not the remote ref, so the task branch tracks nothing.
    assert _run(clone, "config", "--get", "--default", "", f"branch.{task.branch}.remote") == ""


def test_plan_lists_the_base_note_under_base_and_the_branch_once(repo: Path, clone: Path) -> None:
    _advance_remote(repo, "upstream.txt")
    _run(clone, "fetch", "-q")

    task, choice = work.start_with_base(clone, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)

    lines = Path(task.plan_path).read_text(encoding="utf-8").splitlines()
    base = lines.index(f"- Base: `{task.base_sha}`")
    assert lines[base + 1] == f"  - {choice.note}"
    assert lines[base + 2] == f"- Branch: `{task.branch}`"
    assert [line for line in lines if line.startswith("- Branch:")] == [f"- Branch: `{task.branch}`"]


def test_start_falls_back_to_remote_main_without_a_remote_head(repo: Path, clone: Path) -> None:
    tip = _advance_remote(repo, "upstream.txt")
    _run(clone, "fetch", "-q")
    _run(clone, "remote", "set-head", "origin", "--delete")

    task = work.start(clone, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)

    assert task.base_sha == tip


def test_start_keeps_a_head_that_has_commits_the_remote_lacks(repo: Path, clone: Path) -> None:
    tip = _advance_remote(repo, "upstream.txt")
    _run(clone, "fetch", "-q")
    local = _commit(clone, "local.txt", "unpushed local work")

    task, choice = work.start_with_base(clone, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)

    assert task.base_sha == local != tip
    assert choice.source == "HEAD"
    assert "diverged" in (choice.note or "") and "origin/main" in (choice.note or "")


def test_start_keeps_a_head_ahead_of_the_remote_without_a_warning(clone: Path) -> None:
    local = _commit(clone, "local.txt", "unpushed local work")

    task, choice = work.start_with_base(clone, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)

    assert task.base_sha == local
    assert choice.note is None


def test_start_accepts_an_explicit_base_and_refuses_a_bad_one(repo: Path, clone: Path) -> None:
    old = _run(clone, "rev-parse", "HEAD")
    _advance_remote(repo, "upstream.txt")
    _run(clone, "fetch", "-q")

    task = work.start(clone, "Change application", "codex-chat-a", ["src/app.py"], base=old, now=NOW)
    assert task.base_sha == old

    with pytest.raises(work.WorkError, match="not a commit"):
        work.start(clone, "Change readme", "codex-chat-b", ["README.md"], base="no-such-ref", now=NOW)


def test_mcp_work_start_reports_where_the_base_came_from(repo: Path, clone: Path) -> None:
    tip = _advance_remote(repo, "upstream.txt")
    _run(clone, "fetch", "-q")

    out = mcp_server.dispatch_work(
        "work_start",
        {"project": str(clone), "summary": "Change application", "session": "codex-chat-a", "paths": "src/app.py"},
    )

    lines = out.splitlines()
    assert lines[0] == "status: success"
    assert f"base: {tip}" in lines
    assert "base_source: origin/main" in lines
    assert any(line.startswith("base_note: ") and "behind origin/main" in line for line in lines)


# --- git subprocesses must never inherit the caller's stdin ---------------
#
# The `work_*` tools run inside the long-lived stdio MCP server, whose stdin
# is the live JSON-RPC pipe. A git child that inherits that pipe blocks before
# git even starts -- GIT_TRACE emits nothing -- until the 30 s timeout fires,
# so every call costs its whole timeout instead of milliseconds. Closing stdin
# is the fix; this is the deterministic guard that must never regress.
# (The end-to-end reproduction needs a running server: tests/test_mcp_stdio.py.)


def test_git_helper_closes_stdin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[dict] = []

    def fake_run(args, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(args, 0, "output\n", "")

    monkeypatch.setattr(work.subprocess, "run", fake_run)

    assert work._git(tmp_path, "rev-parse", "HEAD") == "output"
    assert calls[0]["stdin"] is subprocess.DEVNULL


# --- git output is UTF-8, whatever the locale says --------------------------
#
# `text=True` alone decodes with the locale encoding -- cp1252 on Windows.
# A diff holding a UTF-8 byte cp1252 leaves undefined (0x81, 0x8d, 0x8f,
# 0x90, 0x9d) kills subprocess's reader thread; the exception is swallowed
# and `stdout` comes back None, so `_git` crashed on `.strip()` with
# "'NoneType' object has no attribute 'strip'" (work_diff on a real repo).


def test_git_helper_decodes_output_as_utf8(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Deterministic guard: on a UTF-8 locale the bug cannot reproduce, so the
    decoding contract itself is pinned for every platform."""
    calls: list[dict] = []

    def fake_run(args, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess(args, 0, "output\n", "")

    monkeypatch.setattr(work.subprocess, "run", fake_run)

    work._git(tmp_path, "rev-parse", "HEAD")

    assert calls[0]["encoding"] == "utf-8"
    assert calls[0]["errors"] == "replace"


def test_diff_survives_utf8_bytes_the_locale_cannot_decode(repo: Path) -> None:
    task = work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)
    # U+201D is E2 80 9D in UTF-8; 0x9d has no cp1252 mapping.
    (Path(task.worktree) / "src" / "app.py").write_text('value = "”quoted”"\n', encoding="utf-8")

    result = work.diff(repo, task.id)

    assert '+value = "”quoted”"' in result


def test_repository_for_closes_stdin_on_every_git_call(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    """Whole-path guard: `repository_for` runs two git commands, the combined
    rev-parse and the branch-resolution call that bypasses `_git`. Neither may
    inherit stdin; the narrower `repository_root_for` is held to the same."""
    calls: list[dict] = []
    real_run = subprocess.run

    def recording_run(args, **kwargs):
        calls.append(kwargs)
        return real_run(args, **kwargs)

    monkeypatch.setattr(work.subprocess, "run", recording_run)

    work.repository_for(repo)
    assert len(calls) == 2, f"expected every git call to be recorded, saw {len(calls)}"
    work.repository_root_for(repo)
    assert len(calls) == 3

    for kwargs in calls:
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs.get("encoding") == "utf-8"


# --- git evidence recorded at finish ---------------------------------------
#
# `finish` releases the claim and records where the work ended. It must not
# do anything else to git: the branch and worktree stay exactly as they were.


def _commit(repo: Path, name: str, message: str) -> str:
    (repo / name).write_text(f"{message}\n", encoding="utf-8")
    _run(repo, "add", name)
    _run(repo, "commit", "-m", message)
    return _run(repo, "rev-parse", "HEAD")


def test_finish_records_branch_base_and_final_sha_without_touching_git(repo: Path) -> None:
    task = work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)
    tip = _commit(Path(task.worktree), "src/app.py", "change the value")

    finished = work.finish(repo, task.id, "codex-chat-a", now=NOW)

    assert finished.status == work.DONE
    assert finished.branch == task.branch
    assert finished.base_sha == task.base_sha != tip
    assert finished.final_sha == tip
    # Nothing was rebased, merged, or removed.
    assert _run(repo, "rev-parse", task.branch) == tip
    assert _run(repo, "branch", "--show-current") == task.branch
    assert Path(finished.worktree).is_dir()
    # And the record round-trips through the store.
    assert work.find_task(repo, task.id)[1].final_sha == tip


def test_finish_in_an_external_worktree_reads_the_branch_tip(repo: Path) -> None:
    work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)
    second = work.start(repo, "Change readme", "claude-chat-b", ["README.md"], agent="claude", now=NOW)
    tip = _commit(Path(second.worktree), "README.md", "rewrite readme")

    finished = work.finish(repo, second.id, "claude-chat-b", now=NOW)

    assert finished.final_sha == tip
    assert _run(repo, "rev-parse", "HEAD") != tip  # the primary checkout was not touched


def test_finish_still_releases_a_task_whose_branch_is_gone(repo: Path) -> None:
    task = work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)
    _run(repo, "switch", "-c", "elsewhere")
    _run(repo, "branch", "-D", task.branch)

    finished = work.finish(repo, task.id, "codex-chat-a", now=NOW)

    assert finished.status == work.DONE
    assert finished.final_sha is None
    assert work.list_tasks(repo, active_only=True) == []


def test_finish_reads_the_reflog_while_others_can_take_the_lock(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    task = work.start(repo, "Change the app value", "sess", ["src/app.py"], now=NOW)
    final = _commit(repo, "src/app.py", "change the value")
    repository = work.repository_for(repo)
    real, free = local_commits.written_here, []

    def written_here(*args):
        with work._state_lock(repository):  # fails when it is held
            free.append(True)
        return real(*args)

    monkeypatch.setattr(local_commits, "written_here", written_here)

    assert work.finish(repo, task.id, "sess", now=NOW).final_sha == final
    assert free == [True] and final in work.noted_commits(repository)


def test_the_newest_commits_are_noted_and_only_when_they_are_new(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(work, "MAX_NOTED_COMMITS", 2)
    repository = work.repository_for(repo)
    work.save_session_marker(repository, "sess", {})  # as the hook does before
    noted = work._noted_path(repository)
    made = {str(at) * 40: local_commits.Made(at, local_commits.COMMIT, "", ("a", "a@x", "1"), "m") for at in (3, 1, 2)}

    work.note_commits(repository, made)
    assert [one.at for one in work.noted_commits(repository).values()] == [2, 3]

    noted.write_text(noted.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    before = noted.read_bytes()
    work.note_commits(repository, made)
    assert noted.read_bytes() == before


def test_records_written_before_final_sha_existed_still_load(repo: Path) -> None:
    task = work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)
    state = work.state_path(work.repository_for(repo))
    payload = json.loads(state.read_text(encoding="utf-8"))
    for item in payload["tasks"]:
        item.pop("final_sha")
    state.write_text(json.dumps(payload), encoding="utf-8")

    [loaded] = work.list_tasks(repo)

    assert loaded.id == task.id and loaded.final_sha is None


def test_cli_finish_reports_the_final_sha(repo: Path, capsys: pytest.CaptureFixture) -> None:
    task = work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)
    tip = _commit(Path(task.worktree), "src/app.py", "change the value")

    rc = work.main(["finish", task.id, "--session", "codex-chat-a", "--project", str(repo)])

    assert rc == 0
    assert f"final: {tip}" in capsys.readouterr().out


# --- helpers the hooks build on --------------------------------------------


def test_commits_are_listed_newest_first(repo: Path) -> None:
    base = _run(repo, "rev-parse", "HEAD")
    first = _commit(repo, "a.py", "first change")
    (repo / "b.py").write_text("b\n", encoding="utf-8")
    (repo / "c.py").write_text("c\n", encoding="utf-8")
    _run(repo, "add", "b.py", "c.py")
    _run(repo, "commit", "-m", "second change")
    second = _run(repo, "rev-parse", "HEAD")

    assert work.commit_ids(repo, base) == [second, first]
    assert work.commit_ids(repo, base, limit=1) == [second]
    assert work.commit_ids(repo, "") == []
    assert work.commit_count(repo, base, second) == 2
    assert work.commit_count(repo, "", second) is None


def test_reading_commits_closes_stdin_like_every_other_git_call(
    monkeypatch: pytest.MonkeyPatch, repo: Path
) -> None:
    head = _run(repo, "rev-parse", "HEAD")  # before the patch: `_run` is not under test
    calls: list[dict] = []
    real_run = subprocess.run

    def recording_run(args, **kwargs):
        calls.append(kwargs)
        return real_run(args, **kwargs)

    monkeypatch.setattr(work.subprocess, "run", recording_run)
    work.commit_ids(repo, head)
    assert calls and all(kwargs["stdin"] is subprocess.DEVNULL for kwargs in calls)


def test_session_markers_round_trip_and_never_raise_on_garbage(repo: Path) -> None:
    repository = work.repository_for(repo)
    assert work.load_session_marker(repository, "sess") is None

    path = work.save_session_marker(repository, "sess", {"head": "abc", "reported_tasks": []})

    assert path.is_relative_to(work.state_dir(repository))
    assert not path.is_relative_to(repo)
    assert work.load_session_marker(repository, "sess") == {"head": "abc", "reported_tasks": []}
    assert work.session_marker_path(repository, "sess") != work.session_marker_path(repository, "other")
    path.write_text("{garbage", encoding="utf-8")
    assert work.load_session_marker(repository, "sess") is None


def test_active_and_recorded_tasks_read_state_for_a_resolved_repository(repo: Path) -> None:
    repository = work.repository_for(repo)
    assert work.active_tasks(repository) == [] and work.recorded_tasks(repository) == []
    task = work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)
    assert [t.id for t in work.active_tasks(repository)] == [task.id]
    work.finish(repo, task.id, "codex-chat-a", now=NOW)
    assert work.active_tasks(repository) == []
    assert [t.id for t in work.recorded_tasks(repository)] == [task.id]


def test_primary_root_is_the_same_from_a_linked_worktree(repo: Path) -> None:
    work.start(repo, "Change application", "codex-chat-a", ["src/app.py"], now=NOW)
    second = work.start(repo, "Change readme", "claude-chat-b", ["README.md"], agent="claude", now=NOW)

    from_primary = work.repository_for(repo)
    from_worktree = work.repository_for(Path(second.worktree))

    assert work.primary_root(from_primary) == repo.resolve()
    assert work.primary_root(from_worktree) == repo.resolve()
    assert from_worktree.root != from_primary.root


def test_failed_worktree_add_does_not_leave_its_branch_behind(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`git worktree add -b` creates the branch before it populates the
    checkout; a failure after that left an orphan `codex/work-*` branch."""
    real_git = work._git

    def failing_git(directory: Path, *args: str) -> str:
        if args[:2] == ("worktree", "add"):
            real_git(directory, "branch", args[3], args[-1])  # what git did before failing
            raise work.WorkError("git worktree add failed: simulated checkout failure")
        return real_git(directory, *args)

    monkeypatch.setattr(work, "_git", failing_git)
    branches_before = _run(repo, "branch", "--list")

    with pytest.raises(work.WorkError, match="simulated checkout failure"):
        work.start(repo, "Change app", "codex-chat-a", ["src/app.py"], worktree_mode="always", now=NOW)

    assert _run(repo, "branch", "--list") == branches_before
    assert work.list_tasks(repo) == []
