"""A note reported as saved can be read back, whatever the file held before."""

from __future__ import annotations

import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from harness import (
    handoff,
    mcp_server,
    memory,
    memory_claims,
    memory_compact,
    memory_index,
    memory_maintain,
    memory_review,
    memory_store,
)
from hooks.claude import memory_context_hook as start_hook

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
ENTRY = {"type": "lesson", "scope": "project", "summary": "Quote paths."}


def _saved(directory: Path) -> list[dict]:
    return list(memory_store.iter_entries(directory))


def _raw(directory: Path) -> bytes:
    return (directory / "inbox.jsonl").read_bytes()


@pytest.mark.parametrize("tail", ['{"schema": 1, "id": "mem-2026-12-25-009", "summ', "{", "\u00e9".encode()[:1]])
def test_a_note_after_a_half_written_line_is_readable(tmp_path: Path, tail: str | bytes) -> None:
    memory_store.append_entries([ENTRY], tmp_path, now=NOW)
    with (tmp_path / "inbox.jsonl").open("ab") as fh:
        fh.write(tail if isinstance(tail, bytes) else tail.encode())

    memory_store.append_entries([{**ENTRY, "summary": "Second."}], tmp_path, now=NOW)

    assert [e["summary"] for e in _saved(tmp_path)] == ["Quote paths.", "Second."]
    raw = (tmp_path / "inbox.jsonl").read_bytes().split(b"\n")
    assert (tail if isinstance(tail, bytes) else tail.encode()) in raw  # kept, not repaired


def test_a_complete_last_line_without_its_newline_is_kept(tmp_path: Path) -> None:
    memory_store.append_entries([ENTRY], tmp_path, now=NOW)
    path = tmp_path / "inbox.jsonl"
    path.write_bytes(path.read_bytes().rstrip(b"\r\n"))

    memory_store.append_entries([ENTRY], tmp_path, now=NOW)

    assert [e["id"] for e in _saved(tmp_path)] == ["mem-2026-12-25-001", "mem-2026-12-25-002"]


@pytest.mark.parametrize("ch", ["\u2028", "\u2029", "\x85", "\x1c", "\x0c"])
def test_a_line_separator_inside_a_field_does_not_split_the_record(tmp_path: Path, ch: str) -> None:
    memory_store.append_entries([{**ENTRY, "source": {"file": f"a{ch}b"}}], tmp_path, now=NOW)

    assert [e["source"] for e in _saved(tmp_path)] == [{"file": f"a{ch}b"}]
    [line] = memory_store.read_lines(tmp_path)
    assert json.loads(line)["source"] == {"file": f"a{ch}b"}


# --- bytes that are not UTF-8 ---------------------------------------------------

UNDECODED = "Gr\u00f6\u00dfe pr\u00fcfen."  # as another program may save it


def _note(**fields: object) -> str:
    return json.dumps({
        "schema": 1, "id": "mem-2026-12-24-001", "ts": "2026-12-24T00:00:00Z", "type": "task", "scope": "project",
        "status": "proposed", "confidence": "inferred", "summary": UNDECODED, **fields,
    }, ensure_ascii=False) + "\r\n"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    memory_store.init_project(root, now=NOW)
    return root


def _store(project: Path, *lines: bytes) -> Path:
    directory = memory_store.project_memory_dir(project)
    (directory / "inbox.jsonl").write_bytes(b"".join(lines))
    return directory


@pytest.mark.parametrize("data", [
    _note().encode("cp1252"),
    _note(summary="\u041f\u0440\u043e\u0432\u0435\u0440\u044c.").encode("cp1251"),
    _note(summary="\u6700\u521d\u306b\u8868\u3092\u78ba\u8a8d").encode("cp932"),  # one letter ends in a backslash
    _note().encode("utf-16"),
], ids=["cp1252", "cp1251", "cp932", "utf-16"])
def test_a_line_in_another_encoding_keeps_its_bytes_through_every_write(project: Path, data: bytes) -> None:
    directory = _store(project, data)
    memory_store.append_entries([{**ENTRY, "type": "task", "summary": f"Task {n}."} for n in range(4)], directory, now=NOW)
    tags = [handoff.HANDOFF_TAG, handoff._session_tag("s-1")]
    notes = [{**ENTRY, "summary": f"Turn {n}.", "tags": tags, "source": {"session": "s-1"}} for n in range(2)]
    writes = [
        lambda: memory_claims.claim(directory, "mem-2026-12-25-001", "codex", now=NOW),
        lambda: memory_claims.release(directory, "mem-2026-12-25-001", "codex", now=NOW),
        lambda: memory_review.apply_review(directory, "mem-2026-12-25-002", "supersede", summary="Newer.", now=NOW),
        lambda: memory_review.apply_reviews(directory, [memory_review.Decision("mem-2026-12-25-003", "reject")], now=NOW),
        lambda: handoff._replace_group(directory, "s-1", notes[:1], NOW),
        lambda: handoff._replace_group(directory, "s-1", notes[1:], NOW),
        lambda: memory_compact.compact(project, now=NOW),
    ]
    for number, write in enumerate(writes):
        before = _raw(directory)
        write()
        assert _raw(directory) != before and _raw(directory).startswith(data), number


def test_a_note_in_another_encoding_is_shown_by_every_command(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    notes = [
        _note(), _note(id="mem-2026-12-24-002", status="accepted", type="decision"),
        _note(id="mem-2026-12-24-003", summary=UNDECODED.replace("\u00fc", "\u00e4")),  # reads like the first one
    ]
    directory = _store(project, *(note.encode("cp1252") for note in notes))
    before = _raw(directory)
    for command in ("status", "context", "context --json", "context --query note", "review list", "triage list",
                    "triage template", "claim list", "curate", "maintain --force", "compact"):
        memory.main([*command.split(), "--project", str(project)])
        captured = capsys.readouterr()
        assert captured.err == "", command
        if command not in ("curate", "maintain --force", "compact"):
            assert "Gr\ufffd\ufffde pr\ufffdfen." in captured.out, command
    for tool in ("memory_status", "memory_context", "memory_tasks", "memory_curate"):
        assert "failed" not in mcp_server.dispatch_memory(tool, {"project": str(project)}), tool
    assert "Gr\ufffd" in mcp_server.dispatch_memory("memory_search", {"project": str(project), "query": "pr"})
    assert "Gr\ufffd" in start_hook.emit(project, "s-1")
    assert _raw(directory) == before
    index = memory_index.index_dir_for(memory_store.project_id_for(project))
    memory_maintain.write_manifest(index, _saved(directory), now=NOW)
    assert not memory_maintain.project_drift(project)["project"].stale


def test_a_note_in_another_encoding_is_not_changed_itself(project: Path) -> None:
    directory = _store(project, _note().encode("cp1252"))
    entry_id = "mem-2026-12-24-001"
    before = _raw(directory)
    for change, start in (
        (lambda: memory_claims.claim(directory, entry_id, "codex", now=NOW), ""),
        (lambda: memory_review.apply_review(directory, entry_id, "reject", now=NOW), ""),
        (lambda: memory_review.apply_reviews(directory, [memory_review.Decision(entry_id, "reject", line=7)], now=NOW),
         rf"reject {entry_id} \(line 7\): "),
    ):
        with pytest.raises(ValueError, match=f"^{start}{entry_id} holds bytes that are not UTF-8"):
            change()
    assert _raw(directory) == before


def test_compaction_leaves_a_note_in_another_encoding_where_it_is(project: Path) -> None:
    kept = [
        _note(status="resolved"),
        _note(id="mem-2026-12-24-002", summary="Pr\u00fcfen."), _note(id="mem-2026-12-24-003", summary="Pr\u00f6fen."),
        _note(id="mem-2026-12-24-004", type="decision", status="accepted"),
        _note(id="mem-2026-12-24-005"),
    ]
    data = [line.encode("cp1252") for line in kept]
    # A copy of a note that was corrected, and then closed, under the same id.
    directory = _store(project, *data, _note(id="mem-2026-12-24-005", status="resolved", summary="Done.").encode())

    result = memory_compact.compact(project, now=NOW)

    assert (result.archived, result.duplicates, result.promoted) == (1, 0, 0)
    assert _raw(directory) == b"".join(data)
    assert "\ufffd" not in result.archive_path.read_text(encoding="utf-8")


def test_new_text_has_to_be_utf_8(project: Path) -> None:
    directory = _store(project, _note().encode("cp1252"), _note(id="mem-2026-12-24-002").encode())
    before = _raw(directory)
    # How Python passes on a file name that is not UTF-8.
    with pytest.raises(ValueError, match="utf-8"):
        memory_review.apply_review(directory, "mem-2026-12-24-002", "resolve", file="caf\udce9.py", now=NOW)
    assert _raw(directory) == before


def test_output_in_a_code_page_does_not_stop_at_a_character_it_lacks(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(project, _note().encode("cp1252"))
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    for show in (
        lambda: memory.main(["review", "list", "--project", str(project)]),
        lambda: start_hook.main([str(project)]),
    ):
        output = io.BytesIO()
        monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(output, encoding="cp1252"))
        show()
        sys.stdout.flush()
        assert b"mem-2026-12-24-001" in output.getvalue()
