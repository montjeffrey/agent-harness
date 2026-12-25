"""A task start never changes or removes a file that Git does not track."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from harness import mcp_server, memory_store, work

NOW = datetime(2026, 8, 24, 12, 0, tzinfo=timezone.utc)
IN_THE_WAY = "switching it could overwrite files that Git does not track"


def _run(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), "-c", "protocol.file.allow=always", *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _commit(root: Path, message: str, *names: str) -> str:
    for name in names:
        _write(root, name, f"committed {name!r}\n")
        _run(root, "add", "-f", "--", name)
    _run(root, "commit", "-q", "--allow-empty", "-m", message)
    return _run(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _run(root, "init", "-q", "--initial-branch=main")
    _run(root, "config", "user.name", "Test User")
    _run(root, "config", "user.email", "test@example.test")
    _commit(root, "initial", "app.py")
    memory_store.register_project(root)
    return root


def _ahead(root: Path, *names: str) -> str:
    """A newer commit holding ``names``, on origin/main only: the checkout is behind it."""
    before = _run(root, "rev-parse", "HEAD")
    tip = _commit(root, "newer", *names)
    _run(root, "update-ref", "refs/remotes/origin/main", tip)
    _run(root, "reset", "-q", "--hard", before)
    return tip


def _ignore(root: Path, *patterns: str) -> None:
    with (root / ".git" / "info" / "exclude").open("a", encoding="utf-8") as fh:
        fh.writelines(f"{pattern}\n" for pattern in patterns)


def _state(root: Path) -> tuple[str, str, str]:
    return (
        _run(root, "rev-parse", "HEAD"),
        _run(root, "branch", "--show-current"),
        _run(root, "branch", "--list"),
    )


def _start(root: Path, **kwargs):
    return work.start_with_base(root, "Change the app", "codex-chat-a", ["app.py"], now=NOW, **kwargs)


def test_auto_uses_a_worktree_when_an_ignored_file_is_in_the_way(repo: Path) -> None:
    tip = _ahead(repo, ".env")
    _ignore(repo, ".env")
    _write(repo, ".env", "SECRET=mine\n")
    head, branch, _ = _state(repo)

    task, choice = _start(repo)

    assert task.base_sha == tip
    assert Path(task.worktree) != repo
    assert _run(Path(task.worktree), "rev-parse", "HEAD") == tip
    assert (repo / ".env").read_text(encoding="utf-8") == "SECRET=mine\n"
    assert _state(repo)[:2] == (head, branch)
    assert "behind origin/main" in choice.note
    assert f"{IN_THE_WAY}: .env" in choice.note
    assert f"  - {choice.note}\n" in Path(task.plan_path).read_text(encoding="utf-8")


def test_never_names_the_ignored_file_and_changes_nothing(repo: Path) -> None:
    _ahead(repo, ".env")
    _ignore(repo, ".env")
    _write(repo, ".env", "SECRET=mine\n")
    before = _state(repo)

    with pytest.raises(work.WorkError) as refused:
        _start(repo, worktree_mode="never")

    message = str(refused.value)
    assert message.startswith("cannot use the primary checkout: ")
    assert message.endswith(f"{IN_THE_WAY}: .env; retry with --worktree auto or always")
    assert (repo / ".env").read_text(encoding="utf-8") == "SECRET=mine\n"
    assert _state(repo) == before
    assert work.list_tasks(repo) == []


@pytest.mark.parametrize(
    ("committed", "kept", "named"),
    [
        ("data", "data/cache/blob", "data"),  # a folder here, a file there
        ("conf/local.ini", "conf", "conf"),  # a file here, a folder there
        ("name with space é.txt", "name with space é.txt", "name with space é.txt"),
        ("deep/er/one", "deep", "deep"),
        (" first", " first", " first"),
    ],
)
def test_ignored_files_of_every_shape_are_kept(repo: Path, committed: str, kept: str, named: str) -> None:
    _ahead(repo, committed)
    _ignore(repo, "data/", "/conf", "name*", "/deep", "/ first")
    _write(repo, kept, "mine\n")

    task, choice = _start(repo)

    assert Path(task.worktree) != repo
    assert choice.note.endswith(f"{IN_THE_WAY}: {named}")
    assert (repo / kept).read_text(encoding="utf-8") == "mine\n"


@pytest.mark.skipif(sys.platform == "win32", reason="needs symbolic links")
def test_an_ignored_symbolic_link_where_the_commit_has_a_folder_is_kept(repo: Path, tmp_path: Path) -> None:
    _ahead(repo, "link/file")
    _ignore(repo, "link")
    (repo / "link").symlink_to(tmp_path)

    task, choice = _start(repo)

    assert Path(task.worktree) != repo
    assert f"{IN_THE_WAY}: link" in choice.note
    assert (repo / "link").is_symlink()


@pytest.mark.parametrize("newer", [True, False])
def test_an_explicit_base_keeps_a_file_ignored_by_the_users_excludes(
    repo: Path, tmp_path: Path, newer: bool
) -> None:
    if newer:
        base = _ahead(repo, ".env")
    else:
        base = _commit(repo, "had it", ".env")
        _run(repo, "rm", "-q", ".env")
        _commit(repo, "dropped it")
    excludes = _write(tmp_path, "excludes", ".env\n")
    _run(repo, "config", "core.excludesFile", str(excludes))
    _write(repo, ".env", "mine\n")

    task, choice = _start(repo, base=base)

    assert task.base_sha == base
    assert Path(task.worktree) != repo
    assert choice.note.endswith(f"{IN_THE_WAY}: .env")
    assert (repo / ".env").read_text(encoding="utf-8") == "mine\n"


def test_the_note_counts_what_is_in_the_way_and_nothing_else(repo: Path) -> None:
    _commit(repo, "shapes", "tracked-file", "tracked-folder/inner")
    before = _run(repo, "rev-parse", "HEAD")
    _run(repo, "rm", "-q", "-r", "tracked-file", "tracked-folder")
    tip = _commit(repo, "newer", "free", "kept/1", "kept/2", "one", "tracked-file/inner", "tracked-folder", "two/x")
    _run(repo, "update-ref", "refs/remotes/origin/main", tip)
    _run(repo, "reset", "-q", "--hard", before)
    _ignore(repo, "one", "/two", "other", "/kept")
    for name in ("one", "two", "other", "kept/2", "kept/3"):
        _write(repo, name, "mine\n")

    _, choice = _start(repo)

    assert choice.note.endswith(f"{IN_THE_WAY}: kept/2 (and 2 more)")


@pytest.mark.skipif(sys.platform == "win32", reason="needs a line break in a name")
@pytest.mark.parametrize("own_repository", [False, True])
@pytest.mark.parametrize("name", ["lib/a\nline", "lib/a\rline", "lib/a\r\nline"])
def test_a_name_with_a_line_break_is_named_in_full(repo: Path, name: str, own_repository: bool) -> None:
    _ahead(repo, name)
    _ignore(repo, "lib")
    if own_repository:
        (repo / "lib").mkdir()
        _run(repo / "lib", "init", "-q")
    _write(repo, name, "mine\n")

    _, choice = _start(repo)

    assert choice.note.endswith(f"{IN_THE_WAY}: {name!r}")
    assert (repo / name).read_text(encoding="utf-8") == "mine\n"


@pytest.mark.skipif(sys.platform in ("win32", "darwin"), reason="needs names that are any bytes")
def test_many_awkward_names_make_a_one_line_note(repo: Path) -> None:
    names = [os.fsdecode(b"a-\xff"), os.fsdecode(b"b\nline"), *(f"{'c' * 60}{number}" for number in range(100))]
    _ahead(repo, *names)
    _ignore(repo, "a*", "b*", "c*")
    for name in names:
        _write(repo, name, "mine\n")

    out = mcp_server.dispatch_work(
        "work_start",
        {"project": str(repo), "summary": "Change the app", "session": "codex-chat-a", "paths": "app.py"},
    )

    note = next(line for line in out.splitlines() if line.startswith("base_note: "))
    assert note.endswith(f"{IN_THE_WAY}: {names[0]!r} (and 101 more)")
    out.encode("utf-8")
    assert {(repo / name).read_text(encoding="utf-8") for name in names} == {"mine\n"}


def test_nothing_in_the_way_switches_the_checkout(repo: Path) -> None:
    _commit(repo, "shapes", "becomes-folder", "becomes-file/inner", "src/a")
    before = _run(repo, "rev-parse", "HEAD")
    _run(repo, "rm", "-q", "-r", "becomes-folder", "becomes-file")
    tip = _commit(repo, "newer", "becomes-folder/inner", "becomes-file", "src/b", "empty", ".env.example")
    _run(repo, "update-ref", "refs/remotes/origin/main", tip)
    _run(repo, "reset", "-q", "--hard", before)
    _ignore(repo, ".env", "*.log", "empty")
    _write(repo, ".env", "mine\n")
    _write(repo, "src/run.log", "mine\n")
    (repo / "empty" / "nested").mkdir(parents=True)

    task, choice = _start(repo)

    assert task.worktree == str(repo)
    assert _run(repo, "rev-parse", "HEAD") == tip
    assert IN_THE_WAY not in choice.note
    assert (repo / ".env").read_text(encoding="utf-8") == "mine\n"
    assert (repo / "src" / "run.log").read_text(encoding="utf-8") == "mine\n"


@pytest.mark.skipif(sys.platform == "win32", reason="needs an executable hook")
def test_a_hook_that_fails_after_the_switch_ends_the_start(repo: Path) -> None:
    _ahead(repo, "new.py")
    hook = _write(repo, ".git/hooks/post-checkout", "#!/bin/sh\nprintf '\\tnot a path\\n' >&2\nexit 1\n")
    hook.chmod(0o755)
    before = _state(repo)

    with pytest.raises(work.WorkError, match="git switch"):
        _start(repo)

    assert _state(repo) == before
    assert not (repo / "new.py").exists()
    assert len(_run(repo, "worktree", "list").splitlines()) == 1
    assert work.list_tasks(repo) == []


def test_a_branch_that_cannot_be_created_ends_the_start_before_the_switch(repo: Path) -> None:
    _ahead(repo, "new.py")
    _run(repo, "branch", "codex")  # no room for codex/<task>
    before = _state(repo)

    with pytest.raises(work.WorkError, match="codex"):
        _start(repo)

    assert _state(repo) == before
    assert _run(repo, "status", "--porcelain") == ""
    assert work.list_tasks(repo) == []


def test_a_switch_that_stops_half_way_is_reported_in_the_words_of_git(repo: Path) -> None:
    _write(repo, ".git/info/attributes", "z.bin filter=x\n")
    _ahead(repo, "a.py", "z.bin")
    _run(repo, "config", "filter.x.smudge", "exit 1")
    _run(repo, "config", "filter.x.required", "true")
    before = _state(repo)

    with pytest.raises(work.WorkError, match="git switch.*filter") as caught:
        _start(repo)

    assert IN_THE_WAY not in str(caught.value)
    assert _state(repo) == before
    assert work.list_tasks(repo) == []


def test_undoing_a_failed_start_keeps_an_ignored_file(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _commit(repo, "has it", "old.cfg")
    before = _run(repo, "rev-parse", "HEAD")
    _run(repo, "rm", "-q", "old.cfg")
    tip = _commit(repo, "newer")
    _run(repo, "reset", "-q", "--hard", before)
    _ignore(repo, "old.cfg")

    def full_disk(*_args: object) -> None:
        _write(repo, "old.cfg", "mine\n")
        raise OSError("disk full")

    monkeypatch.setattr(work, "_save_tasks", full_disk)

    with pytest.raises(OSError, match="disk full"):
        _start(repo, base=tip)

    assert (repo / "old.cfg").read_text(encoding="utf-8") == "mine\n"


@pytest.mark.parametrize("done", [False, True])
@pytest.mark.parametrize(("command", "worktree_mode"), [("switch", "never"), ("worktree", "always")])
def test_an_interrupted_start_leaves_no_branch(
    repo: Path, monkeypatch: pytest.MonkeyPatch, command: str, worktree_mode: str, done: bool,
) -> None:
    _ahead(repo, "new.py")
    before = _state(repo)
    git = work._git

    def interrupted(folder: Path, *args: str, **kwargs: str) -> str:
        if args[0] != command:
            return git(folder, *args, **kwargs)
        monkeypatch.setattr(work, "_git", git)
        if done:  # a hook runs after Git has changed the checkout
            git(folder, *args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(work, "_git", interrupted)

    with pytest.raises(KeyboardInterrupt):
        _start(repo, worktree_mode=worktree_mode)

    assert _state(repo) == before
    assert len(_run(repo, "worktree", "list").splitlines()) == 1
    assert work.list_tasks(repo) == []
