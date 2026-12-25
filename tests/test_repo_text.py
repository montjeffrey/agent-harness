"""Text recorded under a repository path comes from the regular file at that path."""

from __future__ import annotations

import ntpath
import os
import stat
import subprocess
import types
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

import pytest

from harness import handoff, memory_curation, memory_ingest, memory_store, repo_text

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
SESSION = "aaaa1111-0000-0000-0000-000000000000"
ELSEWHERE = "ELSEWHERE-5512 a line that belongs to another file"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("this account cannot create symbolic links")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.test")
    (root / "main.py").write_text("x = 1\n", encoding="utf-8")
    (root / ".gitignore").write_text("private.txt\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial")
    memory_store.init_project(root, now=NOW)
    return root


def _stored(root: Path) -> str:
    path = memory_store.project_memory_dir(root) / "inbox.jsonl"
    return path.read_text(encoding="utf-8") if path.is_file() else ""


@pytest.mark.parametrize("where", ["outside", "inside"])
def test_a_hand_off_quotes_only_the_file_at_the_answer_path(repo: Path, tmp_path: Path, where: str) -> None:
    other = tmp_path / "other.txt" if where == "outside" else repo / "private.txt"
    other.write_text(ELSEWHERE + "\n", encoding="utf-8")
    handoff.record_start(repo, SESSION, now=NOW)
    _link(repo / "notes" / "ANSWER.md", other)

    result = handoff.capture(repo, SESSION, None, last_message="Done.", now=NOW)

    assert result.proposed
    assert "ELSEWHERE-5512" not in _stored(repo)


def test_a_document_is_ingested_only_from_its_own_path(repo: Path) -> None:
    (repo / "private.txt").write_text(f"# {ELSEWHERE}\n\n{ELSEWHERE}\n", encoding="utf-8")
    _link(repo / "README.md", repo / "private.txt")

    memory_ingest.ingest(repo, now=NOW)

    assert "ELSEWHERE-5512" not in _stored(repo)
    assert "ELSEWHERE-5512" not in (repo / ".agent-harness" / "scope.md").read_text(encoding="utf-8")


def test_a_pointer_whose_file_became_a_link_is_not_verified(repo: Path) -> None:
    text = "# Guide\n\nHow to run it.\n"
    (repo / "README.md").write_text(text, encoding="utf-8")
    memory_ingest.ingest(repo, now=NOW)
    (repo / "README.md").unlink()
    (repo / "copy.md").write_text(text, encoding="utf-8")
    _link(repo / "README.md", repo / "copy.md")

    assert memory_curation.curate(repo, now=NOW).accepted == ()


def test_only_a_regular_file_inside_the_root_is_read(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "a.md").write_text("text", encoding="utf-8")
    (tmp_path / "b.md").write_text("other", encoding="utf-8")

    assert repo_text.read_text(root, "docs/a.md") == "text"
    assert repo_text.read_text(root, "docs/a.md", max_bytes=3) is None
    for relative in ("", ".", "docs", "../b.md", "docs/../../b.md", str(tmp_path / "b.md"), "missing.md"):
        assert repo_text.read_text(root, relative) is None


@pytest.mark.parametrize("relative", [
    r"C:\b.md", r"\b.md", "D:b.md", r"D:\b.md", "D:/b.md", r"\\host\share\b.md",
    "docs/D:/b.md", r"docs/\b.md", r"..\b.md", r"docs\..\..\b.md",
])
def test_a_path_that_leaves_the_root_by_windows_rules_is_refused(
    monkeypatch: pytest.MonkeyPatch, relative: str
) -> None:
    """There, a part with a drive or a root takes the place of the folder it is
    joined to. Windows path rules over a made-up disk, so any system can check it."""

    class WindowsPath(PureWindowsPath):
        def resolve(self) -> WindowsPath:
            return self

        def lstat(self) -> types.SimpleNamespace:
            return types.SimpleNamespace(st_mode=stat.S_IFREG, st_size=1)

        stat = lstat

        def read_text(self, **_options: str) -> str:
            return "text" if self == WindowsPath(r"C:\root\docs\a.md") else "other"

    path_rules = types.SimpleNamespace(
        normcase=ntpath.normcase, realpath=lambda path: ntpath.normpath(str(path)))
    monkeypatch.setattr(repo_text, "Path", WindowsPath)
    monkeypatch.setattr(repo_text, "os", types.SimpleNamespace(path=path_rules))
    root = WindowsPath(r"C:\root")

    assert repo_text.read_text(root, "docs/a.md") == "text"
    assert repo_text.read_text(root, relative) is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_pipe_is_never_opened(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "ANSWER.md")
    assert repo_text.read_text(tmp_path, "ANSWER.md") is None


def test_a_linked_folder_is_not_followed(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "away").mkdir()
    (tmp_path / "away" / "a.md").write_text("other", encoding="utf-8")
    _link(root / "docs", tmp_path / "away")
    assert repo_text.read_text(root, "docs/a.md") is None
