"""The work commands print any name or text, whatever the console's code page can show."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ARROW = "\u2192"  # not in cp1252, the usual code page of a pipe on Windows


def _git(repo: Path, *args: str) -> None:
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false")
    subprocess.run(["git", "-C", str(repo), *identity, *args], check=True, capture_output=True)


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "one")
    return repo


def _work(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    home = repo.parent / "home"
    home.mkdir(exist_ok=True)
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "PYTHONIOENCODING": "cp1252", "PYTHONPATH": str(ROOT)}
    return subprocess.run(
        [sys.executable, "-m", "harness.work", *args, "--project", str(repo)],
        cwd=repo, env=env, capture_output=True, check=False, timeout=60,
    )


def test_diff_prints_the_bytes_of_a_change_the_code_page_cannot_show(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    started = _work(repo, "start", "--summary", "arrows", "--session", "s", "--path", "a.txt", "--worktree", "never")
    assert started.returncode == 0, started.stderr
    task = next(word for word in started.stdout.decode("utf-8").split() if word.startswith("work-"))
    (repo / "a.txt").write_text(f"one {ARROW} two\n", encoding="utf-8")
    shown = _work(repo, "diff", task)
    assert shown.returncode == 0, shown.stderr
    assert f"+one {ARROW} two".encode() in shown.stdout


def test_start_names_a_base_the_code_page_cannot_show(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "branch", f"a{ARROW}b")
    started = _work(repo, "start", "--summary", "arrows", "--session", "s", "--path", "a.txt", "--worktree", "never", "--base", f"a{ARROW}b")
    assert started.returncode == 0, started.stderr
    assert f"base_source: a{ARROW}b".encode() in started.stdout


def test_errors_name_what_the_code_page_cannot_show(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    for args in (("diff", f"work-{ARROW}"), ("diff", "one", f"two-{ARROW}")):  # refused by the command, and by its parser
        refused = _work(repo, *args)
        assert refused.returncode == 2
        assert ARROW.encode() in refused.stderr
