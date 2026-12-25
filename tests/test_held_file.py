"""A lock file has one holder at a time, also beside a copy of the harness from
before system locks, and leaves nothing to recover."""

from __future__ import annotations

import errno
import os
import re
import socket
import subprocess
import sys
import threading
import time
import types
from collections.abc import Callable
from pathlib import Path

import pytest

from harness import memory_store, work


@pytest.fixture
def repo(tmp_path: Path) -> work.Repository:
    subprocess.run(["git", "init", "-q", str(tmp_path / "r")], check=True)
    subprocess.run(["git", "-C", str(tmp_path / "r"), "-c", "user.name=t", "-c", "user.email=t@example.test",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    return work.repository_for(tmp_path / "r")


@pytest.fixture
def tasks_lock(repo: work.Repository) -> Path:
    lock = work.state_dir(repo) / "tasks.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    return lock


def _old(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


def _leave_behind(lock: Path) -> None:
    """Have a process take the lock and end without giving it back."""
    code = (
        "import os, sys; from pathlib import Path; from harness import memory_store\n"
        "with memory_store.held_file(Path(sys.argv[1])) as held:\n"
        "    os._exit(0 if held else 1)\n"
    )
    root = str(Path(memory_store.__file__).resolve().parents[1])
    subprocess.run([sys.executable, "-c", code, str(lock)], check=True, env={**os.environ, "PYTHONPATH": root})
    assert lock.exists()


def _id_of_an_ended_process() -> str:
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()
    return str(child.pid)


def _system_locks_fail(monkeypatch: pytest.MonkeyPatch, number: int) -> None:
    def fail(*_args: object) -> None:
        raise OSError(number, os.strerror(number))

    if os.name == "nt":
        import msvcrt

        monkeypatch.setattr(msvcrt, "locking", fail)
    else:
        import fcntl

        monkeypatch.setattr(fcntl, "flock", fail)


def test_only_one_task_change_runs_at_a_time_however_old_the_lock(repo: work.Repository) -> None:
    with work._state_lock(repo):
        _old(work.state_dir(repo) / "tasks.lock", 3600)
        with pytest.raises(work.WorkError, match="in progress"):
            with work._state_lock(repo):
                pytest.fail("two holders")
    with work._state_lock(repo):
        pass


@pytest.mark.parametrize("age", [0, 3600])
def test_a_file_left_by_a_killed_process_does_not_block(
    repo: work.Repository, tasks_lock: Path, age: int
) -> None:
    _leave_behind(tasks_lock)
    _old(tasks_lock, age)
    with work._state_lock(repo):
        pass


def test_a_file_from_another_machine_counts_for_five_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some shared drives grant a system lock on one machine while it is held on another."""
    lock = tmp_path / "x.lock"
    _leave_behind(lock)
    monkeypatch.setattr(socket, "gethostname", lambda: "another-machine")
    with memory_store.held_file(lock) as held:
        assert held is False
    _old(lock, 301)
    with memory_store.held_file(lock) as held:
        assert held is True
    assert b"another" not in memory_store._this_machine()


def test_the_id_is_synced_before_the_lock_counts_as_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A network drive may show other machines an empty file until then. One that cannot
    do it can still be used."""
    synced: list[int] = []

    def fsync(fd: int) -> None:
        synced.append(os.fstat(fd).st_size)
        raise OSError(errno.EINVAL, os.strerror(errno.EINVAL))

    monkeypatch.setattr(os, "fsync", fsync)
    with memory_store.held_file(tmp_path / "x.lock") as held:
        assert held and synced and synced[0] > 0


@pytest.mark.parametrize("ended", [False, True])
def test_a_process_id_holds_the_lock_for_five_minutes(
    repo: work.Repository, tasks_lock: Path, ended: bool
) -> None:
    """A copy from before system locks holds it this way, and takes it over at that
    age. One that does not run here may run on another machine that shares the folder."""
    held_by = _id_of_an_ended_process() if ended else str(os.getpid())
    tasks_lock.write_text(held_by, encoding="utf-8")
    with pytest.raises(work.WorkError, match="in progress"):
        with work._state_lock(repo):
            pytest.fail("two holders")
    assert tasks_lock.read_text(encoding="utf-8") == held_by
    _old(tasks_lock, 301)
    with work._state_lock(repo):
        pass


@pytest.mark.parametrize("age", [5, -3600])
def test_a_file_that_was_just_made_counts_before_its_id_is_written(tmp_path: Path, age: int) -> None:
    lock = tmp_path / "x.lock"
    lock.touch()
    with memory_store.held_file(lock) as held:
        assert held is False
    assert lock.exists()
    _old(lock, age)  # its maker was stopped before it came to that
    with memory_store.held_file(lock) as held:
        assert held is True


@pytest.mark.parametrize("content", ["", "4294967295"])
def test_the_file_of_an_earlier_copy_is_not_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    """On Windows, that copy could not remove it meanwhile, and would leave it behind."""
    lock = tmp_path / "x.lock"
    lock.write_text(content, encoding="utf-8")
    real_open = os.open

    def only_new_ones(path: object, flags: int, *args: object) -> int:
        assert flags & os.O_EXCL
        return real_open(path, flags, *args)

    monkeypatch.setattr(os, "open", only_new_ones)
    monkeypatch.setattr(Path, "read_bytes", lambda _path: pytest.fail("opened"))
    with memory_store.held_file(lock) as held:
        assert held is False


# What a copy from before system locks does with `tasks.lock`, until its input ends.
_EARLIER_COPY = """
import os, sys, time
lock = sys.argv[1]
try:
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
except FileExistsError:
    print("in progress" if time.time() - os.stat(lock).st_mtime <= 300 else "left behind")
    sys.exit()
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write(str(os.getpid()))
print("held", flush=True)
sys.stdin.read()
os.unlink(lock)
"""


def _earlier_copy(lock: Path) -> tuple[subprocess.Popen[str], str]:
    child = subprocess.Popen([sys.executable, "-c", _EARLIER_COPY, str(lock)], text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    return child, child.stdout.readline().strip()


def test_an_earlier_copy_and_this_one_never_hold_the_lock_together(
    repo: work.Repository, tasks_lock: Path
) -> None:
    child, said = _earlier_copy(tasks_lock)
    assert said == "held"
    with pytest.raises(work.WorkError, match="in progress"):
        with work._state_lock(repo):
            pytest.fail("two holders")
    child.communicate()

    with work._state_lock(repo):
        child, said = _earlier_copy(tasks_lock)
        child.communicate()
        assert said == "in progress"

    child, said = _earlier_copy(tasks_lock)  # at once, not five minutes later
    child.communicate()
    assert said == "held"


@pytest.mark.parametrize("left_behind", [False, True])
def test_the_file_is_new_while_the_lock_is_held_and_gone_afterwards(
    tmp_path: Path, left_behind: bool
) -> None:
    lock = tmp_path / "x.lock"
    if left_behind:
        lock.write_text("1", encoding="utf-8")
        _old(lock, 3600)
    with memory_store.held_file(lock) as held:
        assert held and abs(time.time() - lock.stat().st_mtime) < 60
    assert not lock.exists()


@pytest.mark.parametrize("name", ["ENOLCK", "ENOSYS", "EOPNOTSUPP", "EINVAL"])
def test_a_drive_without_system_locks_is_locked_by_the_file_and_its_id(
    repo: work.Repository, tasks_lock: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    _system_locks_fail(monkeypatch, getattr(errno, name))
    with work._state_lock(repo):
        assert tasks_lock.read_text(encoding="utf-8") == str(os.getpid())
        with pytest.raises(work.WorkError, match="in progress"):
            with work._state_lock(repo):
                pytest.fail("two holders")
    assert not tasks_lock.exists()


def test_a_lock_that_fails_for_another_reason_is_not_called_held(
    repo: work.Repository, tasks_lock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _system_locks_fail(monkeypatch, errno.EIO)
    with pytest.raises(OSError, match=re.escape(os.strerror(errno.EIO))):
        with memory_store.held_file(tasks_lock):
            pytest.fail("held without a lock")
    message = f"cannot use the task lock at {tasks_lock}: {os.strerror(errno.EIO)}"
    with pytest.raises(work.WorkError, match=re.escape(message) + "$"):
        with work._state_lock(repo):
            pytest.fail("held without a lock")


def _give_to_another_user(
    lock: Path, monkeypatch: pytest.MonkeyPatch, when_opened: Callable[[], None] = lambda: None
) -> None:
    """The file can be opened neither to read it nor to ask for its system lock."""
    real_open = os.open

    def refuse(path: object, flags: int, *args: object) -> int:
        if flags & os.O_CREAT or Path(str(path)) != lock:
            return real_open(path, flags, *args)
        when_opened()
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))

    def unreadable(path: Path) -> bytes:
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))

    monkeypatch.setattr(os, "open", refuse)
    monkeypatch.setattr(Path, "read_bytes", unreadable)


def test_a_file_of_another_user_counts_for_five_minutes(
    repo: work.Repository, tasks_lock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _leave_behind(tasks_lock)
    _give_to_another_user(tasks_lock, monkeypatch)
    with pytest.raises(work.WorkError, match="in progress"):
        with work._state_lock(repo):
            pytest.fail("two holders")
    assert tasks_lock.exists()
    _old(tasks_lock, 301)
    with work._state_lock(repo):
        pass


def test_a_file_that_another_user_makes_anew_meanwhile_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "x.lock"
    _leave_behind(lock)
    _old(lock, 301)
    _give_to_another_user(lock, monkeypatch, when_opened=lambda: os.utime(lock))
    with memory_store.held_file(lock) as held:
        assert held is False
    assert lock.exists()


def test_an_error_of_the_task_change_is_not_taken_for_one_of_the_lock(repo: work.Repository) -> None:
    with pytest.raises(FileNotFoundError, match="plan.md"):
        with work._state_lock(repo):
            raise FileNotFoundError("plan.md")


def test_many_threads_never_overlap(tmp_path: Path) -> None:
    inside, most, entered = 0, 0, 0
    guard = threading.Lock()

    def worker() -> None:
        nonlocal inside, most, entered
        for _ in range(50):
            with memory_store.held_file(tmp_path / "x.lock") as held:
                if not held:
                    continue
                with guard:
                    inside += 1
                    entered += 1
                    most = max(most, inside)
                time.sleep(0.0005)
                with guard:
                    inside -= 1

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert most == 1 and entered


def test_the_system_frees_a_killed_holders_lock(tmp_path: Path) -> None:
    lock = tmp_path / "x.lock"
    code = (
        "import sys, time; from pathlib import Path; from harness import memory_store\n"
        "with memory_store.held_file(Path(sys.argv[1])) as held:\n"
        "    print(held, flush=True); time.sleep(60)\n"
    )
    root = str(Path(memory_store.__file__).resolve().parents[1])
    child = subprocess.Popen([sys.executable, "-c", code, str(lock)], stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "PYTHONPATH": root})
    try:
        assert child.stdout.readline().strip() == "True"
        with memory_store.held_file(lock) as held:
            assert held is False
    finally:
        child.kill()
        child.wait()
        child.stdout.close()
    with memory_store.held_file(lock) as held:
        assert held is True


def test_a_new_file_that_someone_else_has_locked_is_not_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(memory_store, "_os_lock", lambda _fd, _seconds: False)
    with memory_store.held_file(tmp_path / "x.lock") as held:
        assert held is False


@pytest.mark.skipif(os.name == "nt", reason="Windows does not delete a file that is open")
def test_the_file_is_still_locked_when_it_is_deleted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let go of first, it could be left behind for another process, and replaced by that one."""
    lock = tmp_path / "x.lock"
    unlink = Path.unlink
    free: list[bool] = []

    def try_it_first(path: Path, missing_ok: bool = False) -> None:
        with path.open("rb") as file:
            free.append(memory_store._try_os_lock(file.fileno()))
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", try_it_first)
    with memory_store.held_file(lock) as held:
        assert held
    assert free == [False]


@pytest.mark.skipif(os.name == "nt", reason="Windows does not delete a file that is open")
def test_a_lock_on_a_deleted_file_does_not_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = tmp_path / "x.lock"
    take = memory_store._try_os_lock

    def deleted_first(fd: int) -> bool:
        lock.unlink()
        return take(fd)

    monkeypatch.setattr(memory_store, "_try_os_lock", deleted_first)
    with memory_store.held_file(lock) as held:
        assert held is False


@pytest.mark.skipif(os.name == "nt", reason="Windows does not delete a file that is open")
def test_a_file_someone_else_put_in_its_place_is_left(tmp_path: Path) -> None:
    lock = tmp_path / "x.lock"
    with memory_store.held_file(lock) as held:
        assert held
        lock.unlink()
        lock.write_text("someone else", encoding="utf-8")
    assert lock.read_text(encoding="utf-8") == "someone else"


@pytest.fixture
def windows_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """The steps for Windows, on any system, with its own lock call behind them.
    There, only the handle that has a file locked can read it."""
    if os.name == "nt":
        return
    import fcntl

    def locking(fd: int, mode: int, _bytes: int) -> None:
        fcntl.flock(fd, mode)

    def read_bytes(path: Path) -> bytes:
        with path.open("rb") as file:
            try:
                fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise PermissionError(errno.EACCES, "locked", str(path)) from None
            return file.read()

    fake = types.SimpleNamespace(
        LK_NBLCK=fcntl.LOCK_EX | fcntl.LOCK_NB, LK_UNLCK=fcntl.LOCK_UN, locking=locking
    )
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    monkeypatch.setattr(memory_store, "_IS_WINDOWS", True)
    monkeypatch.setattr(Path, "read_bytes", read_bytes)


def test_on_windows_a_file_left_by_a_killed_process_does_not_block(
    tmp_path: Path, windows_rules: None
) -> None:
    lock = tmp_path / "x.lock"
    _leave_behind(lock)
    with memory_store.held_file(lock) as held:
        assert held is True
        with memory_store.held_file(lock) as second:
            assert second is False


@pytest.mark.parametrize("removable", [True, False])
def test_on_windows_the_file_is_closed_before_it_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows_rules: None, removable: bool
) -> None:
    """An open file cannot be removed there. One that another process has open stays,
    and must not look like one in use to any version."""
    lock = tmp_path / "x.lock"
    opened: list[int] = []
    create, unlink = memory_store._create_lock_file, Path.unlink

    def remember(path: Path) -> int | None:
        opened.append(create(path))
        return opened[-1]

    def remove(path: Path, missing_ok: bool = False) -> None:
        with pytest.raises(OSError):
            os.fstat(opened[-1])
        if not removable:
            raise PermissionError(errno.EACCES, "open in another process")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(memory_store, "_create_lock_file", remember)
    monkeypatch.setattr(Path, "unlink", remove)
    with memory_store.held_file(lock) as held:
        assert held
    assert opened and lock.exists() is not removable
    if not removable:
        assert time.time() - lock.stat().st_mtime > memory_store.ID_LOCK_SECONDS


def test_on_windows_a_left_behind_file_that_is_open_elsewhere_is_not_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows_rules: None
) -> None:
    lock = tmp_path / "x.lock"
    lock.touch()
    _old(lock, 3600)

    def remove(_path: Path, missing_ok: bool = False) -> None:
        raise PermissionError(errno.EACCES, "open in another process")

    monkeypatch.setattr(Path, "unlink", remove)
    with memory_store.held_file(lock) as held:
        assert held is False


def test_on_windows_a_file_that_is_just_being_removed_is_opened_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows_rules: None
) -> None:
    lock = tmp_path / "x.lock"
    lock.touch()
    _old(lock, 3600)
    real_open = os.open
    refused: list[int] = []

    def refused_at_first(path: object, flags: int, *args: object) -> int:
        if flags not in refused:
            refused.append(flags)
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
        return real_open(path, flags, *args)

    monkeypatch.setattr(os, "open", refused_at_first)
    with memory_store.held_file(lock) as held:
        assert held is True
    assert len(refused) == 2  # once when making the file, once when looking at the one there


def test_on_windows_a_file_that_may_not_be_opened_is_not_tried_for_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, windows_rules: None
) -> None:
    now = [0.0]

    def refused(path: object, *_args: object) -> int:
        if now[0] > 5:
            pytest.fail("still trying")
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))

    def wait(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(os, "open", refused)
    monkeypatch.setattr(memory_store.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(memory_store.time, "sleep", wait)
    with pytest.raises(PermissionError):
        with memory_store.held_file(tmp_path / "x.lock"):
            pytest.fail("held without a lock")
