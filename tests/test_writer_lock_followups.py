"""Review follow-ups for the store write lock."""

from __future__ import annotations

import errno
import json
import os
import re
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from harness import memory_review, memory_store, memory_tasks

NOW = datetime(2026, 11, 14, tzinfo=timezone.utc)
REPO_ROOT = Path(memory_store.__file__).resolve().parent.parent


def _discovery(summary: str) -> dict:
    return {"type": "discovery", "scope": "project", "summary": summary, "source": {"manual": True}}


def test_a_nested_acquire_on_a_not_yet_existing_dotdot_path_does_not_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key was computed before mkdir, so the nested call resolved to a
    different key and waited the full timeout on a lock this process held."""
    monkeypatch.setattr(memory_store, "WRITE_LOCK_TIMEOUT_SECONDS", 3.0)
    store = tmp_path / "a" / ".." / "store"
    done: list[object] = []

    def run() -> None:
        try:
            memory_tasks.confirm(store, "Plan.", "the human said yes", tasks=["step"], now=NOW)
            done.append(True)
        except BaseException as exc:  # noqa: BLE001
            done.append(exc)

    t = threading.Thread(target=run)
    t.start()
    t.join(timeout=15)
    assert done == [True]


def test_a_write_lock_path_that_is_a_directory_fails_with_its_name(tmp_path: Path) -> None:
    store = tmp_path / "memory"
    (store / memory_store.WRITE_LOCK_NAME).mkdir(parents=True)

    with pytest.raises(OSError, match=r"memory write lock at .*\.write\.lock"):
        memory_store.append_entries([_discovery("x")], store, now=NOW)


def test_a_lock_another_writer_keeps_ends_in_a_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(memory_store, "WRITE_LOCK_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(memory_store, "_try_os_lock", lambda _fd: False)
    with pytest.raises(TimeoutError, match="another writer is holding it"):
        memory_store.append_entries([_discovery("x")], tmp_path / "memory", now=NOW)


@pytest.mark.parametrize("name", ["ENOLCK", "EOPNOTSUPP", "EIO"])
def test_a_lock_that_cannot_work_is_named_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Such as on a drive without system locks: waiting would not change the answer."""
    fcntl = pytest.importorskip("fcntl")
    number = getattr(errno, name)

    def fail(*_args: object) -> None:
        raise OSError(number, os.strerror(number))

    monkeypatch.setattr(fcntl, "flock", fail)
    monkeypatch.setattr(memory_store.time, "sleep", lambda _seconds: pytest.fail("waited"))
    store = tmp_path / "memory"
    message = f"cannot lock {store / '.write.lock'} ([Errno {number}] {os.strerror(number)}); "
    with pytest.raises(OSError, match=re.escape(message)):
        memory_store.append_entries([_discovery("x")], store, now=NOW)
    assert not (store / "inbox.jsonl").exists()


_HOLDER = chr(10).join([
    "import sys, time",
    "from pathlib import Path",
    "from harness import memory_store",
    "d, flag = Path(sys.argv[1]), Path(sys.argv[2])",
    "with memory_store.writer_lock(d):",
    "    flag.write_text('held')",
    "    time.sleep(2.0)",
])


@pytest.mark.parametrize("which", ["review", "claim"])
def test_read_modify_rewrite_waits_for_a_writer_holding_the_lock(tmp_path: Path, which: str) -> None:
    """`apply_review` and the claim writers read the inbox and then replaced
    it without the write lock, so an append from another process in between
    was lost. They must now wait for the holder."""
    import time

    from harness import memory_claims

    store = tmp_path / "memory"
    memory_store.append_entries(
        [{"type": "task", "scope": "project", "summary": "work", "source": {"manual": True}}],
        store, now=NOW,
    )
    flag = tmp_path / "flag"
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(store), str(flag)], cwd=REPO_ROOT, env=env
    )
    try:
        deadline = time.monotonic() + 30
        while not flag.exists():
            assert time.monotonic() < deadline and holder.poll() is None
            time.sleep(0.02)
        started = time.monotonic()
        entry_id = "mem-2026-11-14-001"
        if which == "review":
            memory_review.apply_review(store, entry_id, "reject", note="n", now=NOW)
        else:
            memory_claims.claim(store, entry_id, "claude", now=NOW)
        waited = time.monotonic() - started
    finally:
        holder.wait(timeout=60)

    assert waited > 0.8, f"{which} did not wait for the write lock ({waited:.2f}s)"
