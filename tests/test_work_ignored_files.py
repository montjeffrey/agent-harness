"""A task start never changes or removes a file that Git does not track."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from harness import mcp_server, memory_store, work

NOW = datetime(2026, 8, 24, 12, 0, tzinfo=timezone.utc)
IN_THE_WAY = "switching it could overwrite files that Git does not track"
HALF_WAY = "it may have stopped half-way: `git status` shows changes in the checkout"
LOCKED = " is there: remove it if no other Git program is running"
HOOK = "a hook that Git ran may still be running"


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


@pytest.mark.parametrize(
    ("committed", "own"), [(".env", ".ENV"), ("lib/caf\u00e9", "lib/CAFE\u0301")], ids=["capitals", "accent"],
)
def test_an_ignored_file_with_the_name_in_another_spelling_is_kept(repo: Path, committed: str, own: str) -> None:
    _ahead(repo, committed)
    _ignore(repo, ".env", ".ENV", "lib")
    mine = _write(repo, own, "mine\n")
    one_file = (repo / committed).exists()

    task, choice = _start(repo)

    assert mine.read_text(encoding="utf-8") == "mine\n"
    assert (task.worktree == str(repo)) is not one_file
    assert choice.note.endswith(f"{IN_THE_WAY}: {committed}") is one_file


@pytest.mark.parametrize("own", [False, True], ids=["free", "in the way"])
def test_a_name_is_found_on_the_disk_under_any_locale(repo: Path, own: bool) -> None:
    _ahead(repo, "caf\u00e9")
    _ignore(repo, "caf*")
    if own:
        _write(repo, "caf\u00e9", "mine\n")
    ascii_names = {**os.environ, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}

    started = subprocess.run(
        [sys.executable, "-m", "harness.work", "start", "--summary", "x", "--session", "s", "--path", "app.py", "--project", str(repo)],
        cwd=Path(work.__file__).parents[1], env=ascii_names, capture_output=True, check=False,
    )

    assert started.returncode == 0, started.stderr
    assert (f"{IN_THE_WAY}: caf\u00e9".encode() in started.stdout) is own
    assert ((repo / "caf\u00e9").read_text(encoding="utf-8") == "mine\n") is own


def test_a_tracked_file_whose_name_changes_only_in_capitals_is_not_in_the_way(repo: Path) -> None:
    before = _commit(repo, "a readme", "docs/readme")
    _run(repo, "mv", "docs/readme", "docs/README")
    _run(repo, "commit", "-q", "-m", "another name")
    tip = _run(repo, "rev-parse", "HEAD")
    _run(repo, "reset", "-q", "--hard", before)

    task, choice = _start(repo, base=tip)

    _expect(repo, task, choice, None)
    assert os.listdir(repo / "docs") == ["README"] and _run(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("own", ["a repository", "a name in other capitals", "a folder that cannot be read"])
def test_what_git_does_not_list_in_a_folder_of_tracked_files_is_kept(repo: Path, own: str) -> None:
    before = _commit(repo, "a folder", "part/env")
    _run(repo, "rm", "-q", "-r", "part")
    tip = _commit(repo, "a file", "part")
    _run(repo, "reset", "-q", "--hard", before)
    if own == "a repository":
        _run(repo / "part", "init", "-q")
        mine = repo / "part" / ".git" / "HEAD"
    elif own == "a name in other capitals":
        if (repo / "PART").exists():
            pytest.skip("this disk ignores capitals")
        _run(repo, "config", "core.ignorecase", "true")
        mine = _write(repo, "part/ENV", "mine\n")
    else:
        mine = repo / "part" / "closed"
        mine.mkdir(mode=0)
        if os.access(mine, os.R_OK):
            pytest.skip("needs a folder that cannot be read")
    assert _run(repo, "ls-files", "--others") == ""

    task, choice = _start(repo, base=tip)

    assert mine.exists()
    _expect(repo, task, choice, "part")


@pytest.mark.skipif(sys.platform in ("win32", "darwin"), reason="needs a very long path")
def test_a_folder_of_any_depth_is_looked_through(repo: Path) -> None:
    before = _commit(repo, "a folder", "part/env")
    _run(repo, "rm", "-q", "-r", "part")
    tip = _commit(repo, "a file", "part")
    _run(repo, "reset", "-q", "--hard", before)
    _ignore(repo, "mine")
    folder = repo / "part"
    try:
        for _ in range(sys.getrecursionlimit()):
            folder /= "d"
            folder.mkdir()
        (folder / "mine").write_text("mine\n", encoding="utf-8")

        task, choice = _start(repo, base=tip)

        assert (folder / "mine").exists()
        _expect(repo, task, choice, "part")
    finally:  # too deep for the cleanup of old test folders
        subprocess.run(["rm", "-rf", str(repo / "part")], check=True)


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


def _failing_hook(root: Path, line: str) -> None:
    hook = _write(root, ".git/hooks/post-checkout", f"#!/bin/sh\n{line}\nexit 1\n")
    hook.chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="needs an executable hook")
@pytest.mark.parametrize("tag", [None, "main"])
def test_a_hook_that_fails_after_the_switch_ends_the_start(repo: Path, tag: str | None) -> None:
    _ahead(repo, "new.py")
    _failing_hook(repo, "printf '\\tnot a path\\n' >&2")
    if tag:
        _run(repo, "tag", tag)  # of the same name as the branch
    before = _state(repo)

    with pytest.raises(work.WorkError, match="git switch"):
        _start(repo)

    assert _state(repo) == before
    assert not (repo / "new.py").exists()
    assert len(_run(repo, "worktree", "list").splitlines()) == 1
    assert work.list_tasks(repo) == []


@pytest.mark.skipif(sys.platform == "win32", reason="needs an executable hook")
@pytest.mark.parametrize("failure", ["hook", "record"])
def test_undoing_a_start_keeps_what_a_hook_made(repo: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    before = _commit(repo, "a file", "part")
    _run(repo, "rm", "-q", "part")
    tip = _commit(repo, "a folder", "part/env")
    _run(repo, "reset", "-q", "--hard", before)
    _failing_hook(repo, "[ -d part ] || exit 0\ngit init -q part/own")
    if failure == "record":
        _write(repo, ".git/hooks/post-checkout", "#!/bin/sh\n[ -d part ] || exit 0\ngit init -q part/own\n")

        def full_disk(*_args: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(work, "_save_tasks", full_disk)
    _ignore(repo, "own")

    with pytest.raises(work.WorkError) as caught:
        _start(repo, base=tip)

    branch = _run(repo, "branch", "--show-current")
    assert (repo / "part" / "own" / ".git" / "HEAD").is_file() and branch != "main"
    assert str(caught.value).endswith(
        f"; the checkout is still on {branch}, which has no task, instead of main"
        "; going back could overwrite files that Git does not track: part"
    )


@pytest.mark.parametrize("worktree_mode", ["always", "never"])
def test_a_record_that_cannot_be_read_does_not_hide_why_a_start_failed(
    repo: Path, monkeypatch: pytest.MonkeyPatch, worktree_mode: str
) -> None:
    _ahead(repo, "new.py")

    def full_disk(*_args: object) -> None:
        def unreadable(*_args: object) -> list[work.Task]:
            raise work.WorkError("cannot read the record")

        monkeypatch.setattr(work, "_load_tasks", unreadable)
        raise work.WorkError("disk full")

    monkeypatch.setattr(work, "_save_tasks", full_disk)

    with pytest.raises(work.WorkError) as caught:
        _start(repo, worktree_mode=worktree_mode)

    branches = _run(repo, "branch", "--list", "codex/*", "--format=%(refname:short)").splitlines()
    assert len(branches) == 1
    said = str(caught.value)
    assert said.startswith("disk full; ") and branches[0] in said and said.endswith("cannot read the record")


def test_an_ignored_file_that_a_stopped_switch_wrote_is_named(repo: Path) -> None:
    _ahead(repo, ".env", "z.bin")
    _ignore(repo, ".env")
    _write(repo, ".git/info/attributes", "z.bin filter=broken\n")
    _run(repo, "config", "filter.broken.smudge", "exit 1")
    _run(repo, "config", "filter.broken.required", "true")
    before = _state(repo)

    with pytest.raises(work.WorkError) as caught:
        _start(repo)

    assert _state(repo) == before
    assert (repo / ".env").exists()  # Git wrote it before it stopped
    assert str(caught.value).endswith("; it may have stopped half-way: this was not in the checkout before: .env")


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_a_link_in_the_place_of_a_folder_that_git_was_told_not_to_look_at_is_kept(
    repo: Path, tmp_path: Path, flag: str
) -> None:
    before = _commit(repo, "a folder", "part/env")
    _write(repo, "part/env", "newer\n")
    _run(repo, "commit", "-q", "-a", "-m", "newer")
    tip = _run(repo, "rev-parse", "HEAD")
    _run(repo, "reset", "-q", "--hard", before)
    _run(repo, "update-index", flag, "part/env")
    shutil.rmtree(repo / "part")
    (tmp_path / "elsewhere").mkdir()
    try:
        (repo / "part").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    except OSError:
        pytest.skip("this system makes no symbolic links")
    _ignore(repo, "part")

    task, choice = _start(repo, base=tip)

    assert (repo / "part").is_symlink()
    _expect(repo, task, choice, "part")


def test_a_changed_file_outside_of_a_sparse_checkout_is_kept(repo: Path) -> None:
    before = _commit(repo, "a folder", "part/env")
    _run(repo, "rm", "-q", "-r", "part")
    tip = _commit(repo, "no folder")
    _run(repo, "reset", "-q", "--hard", before)
    _run(repo, "config", "sparse.expectFilesOutsideOfPatterns", "true")
    _run(repo, "sparse-checkout", "set", "--no-cone", "/*", "!/part")
    mine = _write(repo, "part/env", "mine\n")

    task, choice = _start(repo, base=tip)

    assert mine.read_text(encoding="utf-8") == "mine\n"
    _expect(repo, task, choice, "part/env")


@pytest.mark.skipif(sys.platform == "win32", reason="needs an executable hook")
def test_a_checkout_that_a_hook_changed_is_named_and_left_as_it_is(repo: Path) -> None:
    _ahead(repo, "app.lock")
    _failing_hook(repo, "echo changed >> app.lock")

    with pytest.raises(work.WorkError, match="git switch") as caught:
        _start(repo)

    branch = _run(repo, "branch", "--show-current")
    assert f"the checkout is still on {branch}, which has no task, instead of main" in str(caught.value)
    assert (repo / "app.lock").read_text(encoding="utf-8").endswith("changed\n")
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

    assert str(caught.value).endswith(f"; {HALF_WAY}")
    assert IN_THE_WAY not in str(caught.value)
    assert _state(repo) == before
    assert work.list_tasks(repo) == []


@pytest.mark.parametrize("worktree_mode", ["never", "always"])
@pytest.mark.parametrize("problem", [OSError("disk full"), KeyboardInterrupt()], ids=["error", "interrupt"])
def test_a_start_that_cannot_be_recorded_is_undone(
    repo: Path, monkeypatch: pytest.MonkeyPatch, problem: BaseException, worktree_mode: str,
) -> None:
    _ahead(repo, "new.py")
    _run(repo, "tag", "main")  # of the same name as the branch
    if worktree_mode == "always":  # this is then no part of the start
        _write(repo, "draft.txt", "mine\n")
    before = _state(repo)

    def stop(*_args: object) -> None:
        raise problem

    monkeypatch.setattr(work, "_save_tasks", stop)

    with pytest.raises(type(problem)):
        _start(repo, worktree_mode=worktree_mode)

    assert _state(repo) == before
    assert len(_run(repo, "worktree", "list").splitlines()) == 1


def test_a_tag_does_not_change_the_name_of_the_branch(repo: Path) -> None:
    _run(repo, "tag", "main")

    assert work.repository_for(repo).current_branch == "main"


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

    with pytest.raises(work.WorkError, match="^disk full; the checkout is still on codex/"):
        _start(repo, base=tip)

    assert (repo / "old.cfg").read_text(encoding="utf-8") == "mine\n"


@pytest.mark.parametrize("done", [False, True])
@pytest.mark.parametrize(
    ("command", "worktree_mode"), [("branch", "never"), ("switch", "never"), ("worktree", "always")],
)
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


def test_an_interrupt_in_the_middle_of_a_switch_names_what_stays(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ahead(repo, "new.py")
    before = _state(repo)
    git = work._git

    def interrupted(folder: Path, *args: str, **kwargs: str) -> str:
        if args[0] != "switch":
            return git(folder, *args, **kwargs)
        _write(repo, "new.py", "half of")
        _write(repo, ".git/index.lock", "")
        raise KeyboardInterrupt

    monkeypatch.setattr(work, "_git", interrupted)

    with pytest.raises(KeyboardInterrupt) as caught:
        _start(repo)

    half_way, lock = caught.value.__notes__
    assert half_way == HALF_WAY
    assert Path(lock.removesuffix(LOCKED)) == repo / ".git" / "index.lock"
    assert _state(repo) == before


@pytest.mark.parametrize("worktree_mode", ["always", "never"])
def test_a_second_interrupt_does_not_end_the_undoing(
    repo: Path, monkeypatch: pytest.MonkeyPatch, worktree_mode: str,
) -> None:
    _ahead(repo, "new.py")
    before = _state(repo)
    git, again = work._git, []

    def interrupted(folder: Path, *args: str, **kwargs: str) -> str:
        if args[:2] in (("worktree", "remove"), ("branch", "-D")) and args[0] not in again:
            again.append(args[0])
            raise KeyboardInterrupt
        return git(folder, *args, **kwargs)

    def stop(*_args: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(work, "_git", interrupted)
    monkeypatch.setattr(work, "_save_tasks", stop)

    with pytest.raises(KeyboardInterrupt) as caught:
        _start(repo, worktree_mode=worktree_mode)

    assert again and not hasattr(caught.value, "__notes__")
    assert _state(repo) == before
    assert len(_run(repo, "worktree", "list").splitlines()) == 1


def test_an_undoing_that_is_interrupted_each_time_names_what_may_stay(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    git = work._git

    def interrupted(folder: Path, *args: str, **kwargs: str) -> str:
        if args[:2] == ("branch", "-D"):
            raise KeyboardInterrupt
        return git(folder, *args, **kwargs)

    def full_disk(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(work, "_git", interrupted)
    monkeypatch.setattr(work, "_save_tasks", full_disk)

    with pytest.raises(work.WorkError) as caught:
        _start(repo)

    [branch] = [name for name in _run(repo, "branch", "--format=%(refname:short)").split() if name != "main"]
    text = f"disk full; undoing it was interrupted: the branch {branch} and files in "
    assert str(caught.value).startswith(text) and str(caught.value).endswith(" may stay")


@pytest.mark.parametrize("worktree_mode", ["auto", "never"])
def test_a_git_that_is_running_does_not_change_what_a_file_in_the_way_does(
    repo: Path, monkeypatch: pytest.MonkeyPatch, worktree_mode: str,
) -> None:
    _ahead(repo, "app.lock")
    _ignore(repo, "app.lock")
    _write(repo, "app.lock", "mine\n")
    _write(repo, ".git/index.lock", "")

    if worktree_mode == "never":
        with pytest.raises(work.WorkError, match=f"^cannot use the primary checkout: {IN_THE_WAY}: app.lock; retry"):
            _start(repo, worktree_mode=worktree_mode)
    else:
        task, choice = _start(repo, worktree_mode=worktree_mode)
        assert Path(task.worktree) != repo and choice.note.endswith(f"{IN_THE_WAY}: app.lock")
    assert (repo / "app.lock").read_text(encoding="utf-8") == "mine\n"


def _too_slow(folder: Path, *args: str) -> work.WorkError:
    slow = work.WorkError(f"could not run git {args[0]}")
    slow.__cause__ = subprocess.TimeoutExpired(["git", "-C", str(folder), *args], 30)
    return slow


@pytest.mark.parametrize("worktree_mode", ["auto", "never"])
def test_a_git_that_runs_out_of_time_ends_the_start_and_names_its_lock(
    repo: Path, monkeypatch: pytest.MonkeyPatch, worktree_mode: str,
) -> None:
    _ahead(repo, "app.lock")
    before = _state(repo)
    git = work._git

    def slow(folder: Path, *args: str, **kwargs: str) -> str:
        if args[0] != "switch":
            return git(folder, *args, **kwargs)
        _write(repo, ".git/index.lock", "")
        raise _too_slow(folder, *args)

    monkeypatch.setattr(work, "_git", slow)

    with pytest.raises(work.WorkError) as caught:
        _start(repo, worktree_mode=worktree_mode)

    problem, lock, hook = str(caught.value).split("; ")
    assert (problem, hook) == ("could not run git switch", HOOK)
    assert Path(lock.removesuffix(LOCKED)) == repo / ".git" / "index.lock"
    assert _state(repo) == before


@pytest.mark.skipif(sys.platform == "win32", reason="there no signal ends a program")
def test_a_git_that_is_killed_ends_the_start_and_names_its_lock(repo: Path) -> None:
    _ahead(repo, "app.lock")
    before = _state(repo)
    lock, monitor = repo / ".git" / "index.lock", _write(repo, ".git/monitor", "#!/bin/sh\nprintf 't\\0/\\0'\n")
    monitor.chmod(0o755)
    _run(repo, "config", "core.fsmonitor", str(monitor))
    _run(repo, "update-index", "--fsmonitor")
    once = f"[ -e '{lock}' ] && mkdir '{lock}.seen' && kill -9 $PPID"  # Git asks it while it holds the lock
    monitor.write_text(monitor.read_text(encoding="utf-8").replace("\n", f"\n{once}\n", 1), encoding="utf-8")

    with pytest.raises(work.WorkError, match="git switch") as caught:
        _start(repo)

    assert str(caught.value).endswith(f"{lock}{LOCKED}; {HOOK}")
    assert _state(repo) == before


@pytest.mark.parametrize("slow_twice", [False, True])
def test_a_way_back_that_runs_out_of_time_says_that_a_hook_may_run(
    repo: Path, monkeypatch: pytest.MonkeyPatch, slow_twice: bool,
) -> None:
    _ahead(repo, "new.py")
    before = _state(repo)
    git = work._git

    def slow(folder: Path, *args: str, **kwargs: str) -> str:
        done = git(folder, *args, **kwargs)
        if args[0] == "switch" and (slow_twice or args[-1] == "main"):
            raise _too_slow(folder, *args)
        return done

    def full_disk(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(work, "_git", slow)
    monkeypatch.setattr(work, "_save_tasks", full_disk)

    with pytest.raises(work.WorkError) as caught:
        _start(repo)

    assert str(caught.value) == f"{'could not run git switch' if slow_twice else 'disk full'}; {HOOK}"
    assert _state(repo) == before


def test_the_command_prints_what_stays_before_the_interrupt_ends_it(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    _ahead(repo, "new.py")
    git = work._git

    def interrupted(folder: Path, *args: str, **kwargs: str) -> str:
        if args[0] == "switch":
            _write(repo, "new.py", "half of")
            raise KeyboardInterrupt
        return git(folder, *args, **kwargs)

    monkeypatch.setattr(work, "_git", interrupted)

    with pytest.raises(KeyboardInterrupt):
        work.main(["start", "--project", str(repo), "--summary", "Change", "--session", "chat-a", "--path", "app.py"])

    assert capsys.readouterr().err == f"{HALF_WAY}\n"


def test_an_interrupt_during_the_look_for_a_lock_keeps_what_else_stays(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ahead(repo, "new.py")
    git, looks = work._git, []

    def interrupted(folder: Path, *args: str, **kwargs: str) -> str:
        if args[0] == "switch":
            _write(repo, "new.py", "half of")
            raise KeyboardInterrupt
        if args[-1] == "index.lock" and not looks:
            looks.append(args)
            raise KeyboardInterrupt
        return git(folder, *args, **kwargs)

    monkeypatch.setattr(work, "_git", interrupted)

    with pytest.raises(KeyboardInterrupt) as caught:
        _start(repo)

    assert looks and caught.value.__notes__ == [HALF_WAY]


@pytest.mark.parametrize("worktree_mode", ["always", "never"])
def test_an_interrupt_before_the_record_is_written_is_undone(
    repo: Path, monkeypatch: pytest.MonkeyPatch, worktree_mode: str,
) -> None:
    _ahead(repo, "new.py")
    before = _state(repo)

    def stop(**_fields: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(work, "Task", stop)

    with pytest.raises(KeyboardInterrupt):
        _start(repo, worktree_mode=worktree_mode)

    assert _state(repo) == before
    assert len(_run(repo, "worktree", "list").splitlines()) == 1


@pytest.mark.parametrize("worktree_mode", ["always", "never"])
def test_an_interrupt_after_the_record_is_written_leaves_the_task(
    repo: Path, monkeypatch: pytest.MonkeyPatch, worktree_mode: str,
) -> None:
    _ahead(repo, "new.py")
    save = work._save_tasks

    def saved(*args: object) -> None:
        save(*args)
        raise KeyboardInterrupt

    monkeypatch.setattr(work, "_save_tasks", saved)

    with pytest.raises(KeyboardInterrupt):
        _start(repo, worktree_mode=worktree_mode)

    [task] = work.list_tasks(repo)
    assert _run(Path(task.worktree), "branch", "--show-current") == task.branch
    assert (Path(task.worktree) / "new.py").exists()


def test_a_look_for_changes_writes_nothing(repo: Path) -> None:
    os.utime(repo / "app.py", (1, 1))  # Git could note the new time in the index
    index = repo / ".git" / "index"
    before = index.read_bytes()

    assert not work._working_tree_dirty(work.repository_for(repo))
    assert index.read_bytes() == before


def test_a_checkout_that_cannot_be_looked_at_may_have_changes(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ahead(repo, "new.py")
    git = work._git

    def full_disk(folder: Path, *args: str, **kwargs: str) -> str:
        if args[0] == "switch":
            monkeypatch.setattr(work, "_working_tree_dirty", lambda _repo: git(folder, "no-such-command"))
            _write(repo, ".git/index.lock", "")
            raise work.WorkError("no space left")
        return git(folder, *args, **kwargs)

    monkeypatch.setattr(work, "_git", full_disk)

    with pytest.raises(work.WorkError) as caught:
        _start(repo)

    problem, half_way, lock = str(caught.value).split("; ")
    assert (problem, half_way) == ("no space left", HALF_WAY)
    assert Path(lock.removesuffix(LOCKED)) == repo / ".git" / "index.lock"


@pytest.mark.skipif(sys.platform == "win32", reason="there a filter keeps its folder until it ends")
def test_a_worktree_that_git_had_no_time_to_finish_is_removed(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ahead(repo, "a.txt", "z.slow")
    _write(repo, ".git/info/attributes", "*.slow filter=x\n")
    _run(repo, "config", "filter.x.smudge", "sleep 4; cat")
    before = _state(repo)
    run = subprocess.run

    def hurried(command: list[str], **options: object) -> subprocess.CompletedProcess:
        return run(command, **{**options, "timeout": 1.5} if "add" in command else options)

    monkeypatch.setattr(work.subprocess, "run", hurried)

    with pytest.raises(work.WorkError, match=f"timed out after 1.5 seconds; {HOOK}$"):
        _start(repo, worktree_mode="always")

    assert _state(repo) == before
    assert len(_run(repo, "worktree", "list").splitlines()) == 1
    assert [*(work.state_dir(work.repository_for(repo)) / "worktrees").iterdir()] == []


def test_a_worktree_that_git_removes_only_in_part_is_removed(
    repo: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _state(repo)
    git, cut_off = work._git, []

    def limited(folder: Path, *args: str, **kwargs: str) -> str:
        if args[:2] == ("worktree", "remove") and not cut_off:
            cut_off.append(folder)
            (Path(args[-1]) / ".git").unlink()
            raise work.WorkError("timed out")
        return git(folder, *args, **kwargs)

    def full_disk(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(work, "_git", limited)
    monkeypatch.setattr(work, "_save_tasks", full_disk)

    with pytest.raises(OSError, match="^disk full$"):
        _start(repo, worktree_mode="always")

    assert cut_off
    assert _state(repo) == before
    assert len(_run(repo, "worktree", "list").splitlines()) == 1
    assert [*(work.state_dir(work.repository_for(repo)) / "worktrees").iterdir()] == []


@pytest.mark.parametrize("problem", [OSError("disk full"), KeyboardInterrupt()], ids=["error", "interrupt"])
def test_what_cannot_be_removed_of_a_worktree_is_named(
    repo: Path, monkeypatch: pytest.MonkeyPatch, problem: BaseException,
) -> None:
    git = work._git

    def stuck(folder: Path, *args: str, **kwargs: str) -> str:
        if args[:2] in (("worktree", "remove"), ("branch", "-D")):
            raise work.WorkError("no")
        return git(folder, *args, **kwargs)

    def stop(*_args: object) -> None:
        raise problem

    monkeypatch.setattr(work, "_git", stuck)
    monkeypatch.setattr(work.shutil, "rmtree", lambda *_args, **_options: None)
    monkeypatch.setattr(work, "_save_tasks", stop)

    with pytest.raises((work.WorkError, KeyboardInterrupt)) as caught:
        _start(repo, worktree_mode="always")

    [folder] = (work.state_dir(work.repository_for(repo)) / "worktrees").iterdir()
    branch = _run(folder, "branch", "--show-current")
    stays = [f"{folder} could not be removed", f"the branch {branch}, which has no task, could not be removed"]
    if isinstance(problem, OSError):
        assert str(caught.value) == "; ".join(["disk full", *stays])
    else:
        assert caught.value.__notes__ == stays


@pytest.mark.skipif(sys.platform == "win32", reason="needs an executable hook")
@pytest.mark.parametrize("changed", ["app.lock", "made-by-the-hook"])
def test_a_checkout_that_a_hook_changed_is_named_when_the_record_fails(
    repo: Path, monkeypatch: pytest.MonkeyPatch, changed: str,
) -> None:
    _ahead(repo, "app.lock")
    hook = _write(repo, ".git/hooks/post-checkout", f"#!/bin/sh\necho changed >> {changed}\n")
    hook.chmod(0o755)

    def full_disk(*_args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(work, "_save_tasks", full_disk)

    with pytest.raises(work.WorkError) as caught:
        _start(repo)

    branch = _run(repo, "branch", "--show-current")
    still = "" if branch == "main" else f"the checkout is still on {branch}, which has no task, instead of main; "
    assert bool(still) == (changed == "app.lock")  # Git goes back unless that would lose a change
    assert str(caught.value) == f"disk full; {still}{HALF_WAY}"


# --- submodules -------------------------------------------------------------
#
# Git does not look for files of one's own in the folder of a submodule before
# it replaces what stands there. Each layout below is one commit.

SUBMODULE = "submodule "
LAYOUTS: dict[str, dict[str, str]] = {
    "nothing": {},
    "file": {"lib": "text"},
    "folder": {"lib/keep": "text"},
    "folder with env": {"lib/env": "text"},
    "folder with a file in": {"lib/in": "text"},
    "folder with lib.py": {"lib/lib.py": "text"},
    "folder with a folder lib.py": {"lib/lib.py/part": "text"},
    "folder with in": {"lib/keep": "text", "lib/in": SUBMODULE + "in 1"},
    "lib 1": {"lib": SUBMODULE + "lib 1"},
    "lib 1 and a file": {"lib": SUBMODULE + "lib 1", "file": "text"},
    "lib 2": {"lib": SUBMODULE + "lib 2"},
    "lib 1 with in": {"lib": SUBMODULE + "lib 3"},
    "lib 1 with newer in": {"lib": SUBMODULE + "lib 4"},
}
LIBRARIES: dict[str, dict[str, dict[str, str]]] = {
    "in": {"in 1": {"in.py": "text"}, "in 2": {"in.py": "text", "env": "text"}},
    "lib": {
        "lib 1": {"lib.py": "text"},
        "lib 2": {"lib.py": "text", "env": "text"},
        "lib 3": {"lib.py": "text", "in": SUBMODULE + "in 1"},
        "lib 4": {"lib.py": "text", "in": SUBMODULE + "in 2"},
    },
}


def _build(root: Path, layouts: dict[str, dict[str, str]], known: dict[str, tuple[Path, str]]) -> dict[str, tuple[Path, str]]:
    """A repository with a commit for each layout: name -> (the repository, the commit)."""
    root.mkdir()
    _run(root, "init", "-q", "--initial-branch=main")
    _run(root, "config", "user.name", "Test User")
    _run(root, "config", "user.email", "test@example.test")
    first = _commit(root, "initial", "app.py")
    commits: dict[str, tuple[Path, str]] = {}
    for name, layout in layouts.items():
        modules = ""
        for path, what in layout.items():
            if what.startswith(SUBMODULE):
                source, commit = known[what.removeprefix(SUBMODULE)]
                _run(root, "update-index", "--add", "--cacheinfo", f"160000,{commit},{path}")
                modules += f'[submodule "{source.name}"]\n\tpath = {path}\n\turl = {source.as_posix()}\n'
            else:
                _write(root, path, what)
                _run(root, "add", "--", path)
        if modules:
            _write(root, ".gitmodules", modules)
            _run(root, "add", ".gitmodules")
        _run(root, "commit", "-q", "--allow-empty", "-m", name)
        commits[name] = (root, _run(root, "rev-parse", "HEAD"))
        _run(root, "branch", f"at-{name.replace(' ', '-')}")
        _run(root, "reset", "-q", "--hard", first)
        shutil.rmtree(root / "lib", ignore_errors=True)
    return commits


@pytest.fixture(scope="module")
def layouts(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[Path, str]]:
    root = tmp_path_factory.mktemp("layouts")
    known = _build(root / "in", LIBRARIES["in"], {})
    known |= _build(root / "lib", LIBRARIES["lib"], known)
    commits = _build(root / "repo", LAYOUTS, known)
    # Every submodule was used here before, so Git needs no download for a switch.
    for name in ("folder with in", "lib 1 with in"):
        _run(root / "repo", "checkout", "-q", "--detach", commits[name][1])
        _run(root / "repo", "submodule", "update", "-q", "--init", "--recursive")
        _run(root / "repo", "submodule", "deinit", "-q", "-f", "--all")
        shutil.rmtree(root / "repo" / "lib")
        _run(root / "repo", "reset", "-q", "--hard")
    _run(root / "repo", "checkout", "-q", "main")
    return commits


@pytest.mark.parametrize(
    ("old", "new", "recurse", "own", "in_the_way"),
    [
        # A file or folder of the new commit where the submodule was.
        ("lib 1", "file", False, "lib/env", "lib"),
        ("lib 1", "file", False, "", "lib"),
        ("lib 1", "folder with env", False, "lib/env", "lib/env"),
        ("lib 1", "folder with env", False, "lib/other", None),
        ("lib 1", "folder with a file in", False, "lib/in/env", "lib/in"),
        ("lib 1", "folder with a file in", False, "lib/other", None),
        ("lib 1 with in", "file", False, "lib/in/env", "lib"),
        ("folder with in", "file", False, "lib/in/env", "lib"),
        # A new submodule needs a folder where a file stands.
        ("nothing", "lib 1", False, "lib", "lib"),
        ("lib 1", "folder with in", False, "lib/in", "lib/in"),
        # A file in the place of the submodule's folder.
        ("lib 1", "folder", False, "lib", "lib"),
        ("lib 1", "lib 2", False, "lib", "lib"),
        ("lib 1", "nothing", False, "lib", None),
        ("lib 1 with in", "file", False, "lib/in", "lib"),
        # What the submodule tracked is untracked to Git once the submodule is gone.
        ("lib 1", "folder with lib.py", False, "", "lib/lib.py"),
        ("lib 1", "folder with a folder lib.py", False, "", "lib/lib.py"),
        # No submodule any more: its folder stays when it holds something.
        ("lib 1", "nothing", False, "lib/env", None),
        # Another commit of the submodule, or one that was not there: its folder stays as it is.
        ("lib 1", "lib 2", False, "lib/env", None),
        ("nothing", "lib 1", False, "lib/lib.py", None),
        # Under submodule.recurse Git changes the files in it too, and some by force.
        ("lib 1", "lib 2", True, "lib/env", "lib"),
        ("lib 1", "lib 2", True, "lib/lib.py", "lib"),
        ("lib 1", "nothing", True, "lib/env", "lib"),
        ("lib 1", "lib 1 and a file", True, "lib/env", None),
        ("lib 1 with in", "lib 1 with newer in", True, "lib/in/env", "lib"),
        ("lib 1 with in", "lib 1 with newer in", True, "lib/in/in.py", "lib"),
        ("nothing", "lib 1", True, "lib/lib.py", "lib"),
        ("folder", "lib 1", True, "", "lib"),
    ],
)
def test_files_in_the_folder_of_a_submodule_are_kept(
    layouts: dict[str, tuple[Path, str]], tmp_path: Path, old: str, new: str, recurse: bool, own: str, in_the_way: str | None
) -> None:
    repo = _at(layouts, old, tmp_path)
    if own:
        if (repo / own).is_dir():
            shutil.rmtree(repo / own)
        _write(repo, own, "mine\n")
    # Neither this nor the same line in .gitmodules hides the change.
    _run(repo, "config", "submodule.lib.ignore", "all")
    _run(repo, "config", "submodule.recurse", str(recurse).lower())

    task, choice = _start(repo, base=layouts[new][1])

    if own:
        assert (repo / own).read_text(encoding="utf-8") == "mine\n"
    _expect(repo, task, choice, in_the_way)


@pytest.mark.parametrize(
    ("new", "recurse", "in_the_way"),
    [
        ("lib 1", False, None),
        ("lib 1", True, "lib"),
        ("file", False, "lib"),
        ("folder", False, None),
        ("folder with env", False, "lib/env"),
    ],
)
def test_a_repository_in_the_checkout_is_kept(
    layouts: dict[str, tuple[Path, str]], tmp_path: Path, new: str, recurse: bool, in_the_way: str | None
) -> None:
    repo = _at(layouts, "nothing", tmp_path)
    mine = repo / "lib"
    mine.mkdir()
    _run(mine, "init", "-q")
    _write(mine, "env", "mine\n")
    _run(repo, "config", "submodule.recurse", str(recurse).lower())

    task, choice = _start(repo, base=layouts[new][1])

    assert (mine / "env").read_text(encoding="utf-8") == "mine\n" and (mine / ".git" / "HEAD").is_file()
    _expect(repo, task, choice, in_the_way)


def _expect(repo: Path, task: work.Task, choice: work.BaseChoice, in_the_way: str | None) -> None:
    if in_the_way:
        assert Path(task.worktree) != repo and choice.note.endswith(f"{IN_THE_WAY}: {in_the_way}")
    else:
        assert task.worktree == str(repo) and choice.note is None
        assert _run(repo, "rev-parse", "HEAD") == task.base_sha


def _at(layouts: dict[str, tuple[Path, str]], name: str, tmp_path: Path) -> Path:
    """A clean checkout of the layout that ignores the names of the files put into it."""
    repo = tmp_path / "repo"
    shutil.copytree(layouts[name][0], repo, symlinks=True)
    _run(repo, "checkout", "-q", "-B", "work", layouts[name][1])
    _run(repo, "submodule", "update", "-q", "--init", "--recursive")
    for head in (repo / ".git").rglob("HEAD"):
        if (head.parent / "objects").is_dir():
            _write(head.parent, "info/exclude", "env\nother\nlib.py\nin\n/lib\n")
    memory_store.register_project(repo)
    return repo


@pytest.mark.parametrize(("new", "in_the_way"), [("file", "lib"), ("lib 2", "lib")])
def test_the_history_in_the_folder_of_a_submodule_is_kept(
    layouts: dict[str, tuple[Path, str]], tmp_path: Path, new: str, in_the_way: str | None
) -> None:
    repo = _at(layouts, "lib 1", tmp_path)
    (repo / "lib" / ".git").unlink()
    shutil.move(repo / ".git" / "modules" / "lib", repo / "lib" / ".git")
    _run(repo, "config", "--file", str(repo / "lib" / ".git" / "config"), "--unset", "core.worktree")
    _run(repo, "config", "submodule.recurse", "true")

    task, choice = _start(repo, base=layouts[new][1])

    assert (repo / "lib" / ".git" / "HEAD").is_file()
    _expect(repo, task, choice, in_the_way)


def test_a_submodule_that_a_sparse_checkout_leaves_out_is_kept(layouts: dict[str, tuple[Path, str]], tmp_path: Path) -> None:
    repo = _at(layouts, "lib 1", tmp_path)
    _run(repo, "config", "submodule.lib.ignore", "all")
    _run(repo, "config", "submodule.recurse", "true")
    _run(repo, "sparse-checkout", "set", "--no-cone", "/*", "!/lib")
    mine = _write(repo, "lib/lib.py", "mine\n")

    task, choice = _start(repo, base=layouts["lib 1 and a file"][1])

    assert mine.is_file() and mine.read_text(encoding="utf-8") == "mine\n"
    _expect(repo, task, choice, None)


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
@pytest.mark.parametrize(
    ("new", "stays", "in_the_way"),
    [("file", True, "lib"), ("folder with lib.py", True, "lib/lib.py"), ("file", False, "lib"), ("lib 2", True, None)],
)
def test_a_file_of_a_submodule_that_git_was_told_not_to_look_at_is_kept(
    layouts: dict[str, tuple[Path, str]], tmp_path: Path, flag: str, new: str, stays: bool, in_the_way: str | None
) -> None:
    repo = _at(layouts, "lib 1", tmp_path)
    mine = repo / "lib" / "lib.py"
    _run(repo / "lib", "update-index", flag, "lib.py")
    if stays:
        mine.write_text("mine\n", encoding="utf-8")
    else:
        mine.unlink()

    task, choice = _start(repo, base=layouts[new][1])

    assert not stays or mine.read_text(encoding="utf-8") == "mine\n"
    _expect(repo, task, choice, in_the_way)


@pytest.mark.parametrize(
    ("new", "own", "in_the_way"),
    [
        ("file", "env", "lib"),
        ("file", "a link", "lib"),
        ("file", "nothing", None),
        ("file", "no folder", None),
        ("lib 2", "env", None),
    ],
)
def test_files_in_the_folder_of_a_submodule_that_is_not_checked_out_are_kept(
    layouts: dict[str, tuple[Path, str]], tmp_path: Path, new: str, own: str, in_the_way: str | None
) -> None:
    repo = _at(layouts, "lib 1", tmp_path)
    _run(repo, "submodule", "deinit", "-q", "-f", "lib")
    _run(repo, "config", "submodule.lib.ignore", "all")
    mine = repo / "lib" / own
    if own == "env":
        mine.write_text("mine\n", encoding="utf-8")
    elif own == "a link":
        try:
            mine.symlink_to(tmp_path, target_is_directory=True)
        except OSError:
            pytest.skip("needs symbolic links")
    elif own == "no folder":
        (repo / "lib").rmdir()

    task, choice = _start(repo, base=layouts[new][1])

    if own in ("env", "a link"):
        assert os.path.lexists(mine)
    _expect(repo, task, choice, in_the_way)
