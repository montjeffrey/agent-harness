"""Curation of a store with entries that were edited by hand, or one that cannot be written."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from harness import mcp_server, memory, memory_curation, memory_policy, memory_store

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
SUMMARY = "Quote Windows paths."


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    memory_store.init_project(root, now=NOW)
    path = memory_policy.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({memory_policy.ACCEPTANCE_KEY: "auto"}), encoding="utf-8")
    return root


def _remember(root: Path, summary: str = SUMMARY, **fields: object) -> str:
    directory = memory_store.project_memory_dir(root)
    record = {"type": "lesson", "scope": "project", "summary": summary, **fields}
    memory_store.append_entries([record], directory=directory, now=NOW)
    return [str(entry.get("id")) for entry in memory_store.iter_entries(directory)][-1]


@pytest.mark.parametrize("status", ["accepted", "rejected", "superseded", "proposed"])
@pytest.mark.parametrize(
    "damage",
    [
        {"id": None},
        {"id": ["x"]},
        {"summary": None},
        {"summary": {"a": 1}},
        {"source": "hand-edited"},
        {"source": [1]},
        {"tags": 5},
        {"type": ["lesson"]},
        {"scope": {}},
        {"review_note": 7},
        {"id": "mem-\udcff\n"},
    ],
    ids=repr,
)
def test_a_malformed_entry_never_stops_the_pass(project: Path, status: str, damage: dict) -> None:
    directory = memory_store.project_memory_dir(project)
    _remember(project)
    [line] = memory_store.read_lines(directory)
    memory_store.write_lines([json.dumps({**json.loads(line), "status": status, **damage})], directory)
    _remember(project, "quote  windows paths")
    sound = _remember(project, "Something else entirely.")

    result = memory_curation.curate(project, now=NOW)

    assert sound in result.auto_accepted
    # The id of a proposal is printed as stored.
    if status != "proposed":
        memory_curation.render(result).encode("utf-8")


@pytest.mark.parametrize("file", ["a\0b", "loop"])
def test_a_pointer_to_nothing_readable_never_stops_the_pass(project: Path, file: str) -> None:
    if sys.platform != "win32":
        (project / "loop").symlink_to("loop")
    pointer = _remember(project, "A document.", tags=["ingested"], source={"file": file, "digest": "0" * 64})
    sound = _remember(project)

    result = memory_curation.curate(project, now=NOW)

    assert [entry_id for entry_id, _ in result.pending] == [pointer]
    assert result.auto_accepted == (sound,)


def test_a_store_that_cannot_be_written_never_hides_the_memory(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _remember(project)
    _remember(project)
    before = memory_store.read_lines(memory_store.project_memory_dir(project))

    def refuse(*_args: object, **_options: object) -> None:
        raise PermissionError(13, "Read-only file system")

    monkeypatch.setattr(memory_store, "write_lines", refuse)

    packet = mcp_server.dispatch_memory("memory_context", {"project": str(project)})

    assert "memory curation skipped: [Errno 13] Read-only file system" in packet
    assert SUMMARY in packet
    assert memory_store.read_lines(memory_store.project_memory_dir(project)) == before
    # Curation asked for by name ends in the error itself.
    assert memory.main(["curate", "--project", str(project)]) == 2
    assert "curation failed: [Errno 13] Read-only file system" in capsys.readouterr().err
