"""The weekly archives can be read back, entry by entry."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from harness import memory_compact, memory_review, memory_store

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)

# As earlier versions wrote it: with the line breaks of a summary, without review notes.
EARLIER = """# Archive 2026-W45

## Compaction 2026-11-02T08:00:00Z

- `mem-2026-11-01-001` lesson/rejected (2026-11-01T09:00:00Z): Quote Windows paths.
  - source: project: app

## Compaction 2026-11-04T08:00:00Z

- `mem-2026-11-03-001` task/rejected (2026-11-03T09:00:00Z): Release steps:

## Before
- `make lint` comes first
- `make ship` comes last
  - source: project: app
- `mem-2026-11-03-002` lesson/superseded (2026-11-03T10:00:00Z): Restart by hand.
"""


def _store(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    memory_store.init_project(root, now=NOW)
    return memory_store.project_memory_dir(root)


def _read(directory: Path) -> list[tuple]:
    fields = ("type", "status", "summary", "review_note")
    return [tuple(e[f] for f in fields) for e in memory_compact.archived_entries(directory)]


def test_every_compaction_of_a_week_is_read_back(tmp_path: Path) -> None:
    directory = _store(tmp_path)
    for summary, note in (("Quote paths.", "not here"), ("Use tabs.", None), ("Run make.", "too slow")):
        record = {"type": "lesson", "scope": "project", "summary": summary, "source": {"project": "app"}}
        memory_store.append_entries([record], directory=directory, now=NOW)
        [entry] = memory_store.iter_entries(directory)
        memory_review.apply_review(directory, entry["id"], "reject", note=note, now=NOW)
        memory_compact.compact(directory.parent.parent, now=NOW)

    assert _read(directory) == [
        ("lesson", "rejected", "Quote paths.", "not here"),
        ("lesson", "rejected", "Use tabs.", None),
        ("lesson", "rejected", "Run make.", "too slow"),
    ]


@pytest.mark.parametrize("odd", [{"type": "design note"}, {"type": "a/b"}, {"ts": "2026-11-20 (Fri)"}])
def test_an_entry_with_an_odd_head_is_read_back_and_ends_the_one_before(tmp_path: Path, odd: dict[str, str]) -> None:
    directory = _store(tmp_path)
    entry = {"id": "mem-2026-11-20-001", "type": "lesson", "status": "rejected", "ts": "2026-11-20T00:00:00Z"}
    entries = [{**entry, "summary": "Use tabs."}, {**entry, "id": "mem-2026-11-20-002", "summary": "Run make.", **odd}]
    (directory / "archive").mkdir(exist_ok=True)
    text = memory_compact.render_archive("2026-W47", entries, NOW)
    (directory / "archive" / "2026-W47.md").write_text(text, encoding="utf-8")

    assert _read(directory) == [
        ("lesson", "rejected", "Use tabs.", None),
        (odd.get("type", "lesson"), "rejected", "Run make.", None),
    ]


def test_an_archive_that_an_earlier_version_wrote_is_read_back(tmp_path: Path) -> None:
    directory = _store(tmp_path)
    (directory / "archive").mkdir(exist_ok=True)
    (directory / "archive" / "2026-W45.md").write_text(EARLIER, encoding="utf-8")

    steps = "Release steps:\n\n## Before\n- `make lint` comes first\n- `make ship` comes last"
    assert _read(directory) == [
        ("lesson", "rejected", "Quote Windows paths.", None),
        ("task", "rejected", steps, None),
        ("lesson", "superseded", "Restart by hand.", None),
    ]


def test_a_line_that_only_resembles_a_head_is_part_of_the_summary(tmp_path: Path) -> None:
    directory = _store(tmp_path)
    (directory / "archive").mkdir(exist_ok=True)
    summary = "Order:\n- `make lint` ci/fast (needs node): first\n## Compaction runs weekly\n  - source: the wiki\n- last"
    entry = f"- `mem-2026-11-01-001` lesson/rejected (2026-11-01T09:00:00Z): {summary}\n  - source: project: app\n"
    (directory / "archive" / "2026-W45.md").write_text(entry, encoding="utf-8")

    assert _read(directory) == [("lesson", "rejected", summary, None)]


@pytest.mark.parametrize(
    "remark",
    [
        "## Remarks\nCI deploys now.\n",
        "\nCI deploys now.\n",
        "- `mem-2026-10-01-002` lesson/rej\n",
        "  - review note: see the thread\n  - source: thread on the move\n",
    ],
)
@pytest.mark.parametrize("source", ["  - source: project: app\n", ""])
def test_what_a_person_adds_below_an_entry_is_no_part_of_it(tmp_path: Path, source: str, remark: str) -> None:
    directory = _store(tmp_path)
    (directory / "archive").mkdir(exist_ok=True)
    entry = f"- `mem-2026-11-01-001` lesson/rejected (2026-11-01T09:00:00Z): Use tabs.\n{source}  - review note: no\n"
    (directory / "archive" / "2026-W45.md").write_text(entry + remark + entry, encoding="utf-8")

    assert _read(directory) == [("lesson", "rejected", "Use tabs.", "no")] * 2


def test_a_second_source_that_a_person_adds_is_no_part_of_the_summary(tmp_path: Path) -> None:
    directory = _store(tmp_path)
    (directory / "archive").mkdir(exist_ok=True)
    entry = "- `mem-2026-11-01-001` lesson/rejected (2026-11-01T09:00:00Z): Use tabs.\n  - source: project: app\n"
    (directory / "archive" / "2026-W45.md").write_text(entry + "  - source: thread on the move\n", encoding="utf-8")

    assert _read(directory) == [("lesson", "rejected", "Use tabs.", None)]


@pytest.mark.parametrize("heading", ["## Compaction 2026-11-04T08:00:00Z", "# Archive 2026-W46"])
def test_a_heading_ends_an_entry_that_has_no_source_and_no_note(tmp_path: Path, heading: str) -> None:
    directory = _store(tmp_path)
    (directory / "archive").mkdir(exist_ok=True)
    entry = "- `mem-2026-11-01-001` lesson/rejected (2026-11-01T09:00:00Z): Use tabs.\n"
    (directory / "archive" / "2026-W45.md").write_text(f"{entry}\n{heading}\n\n{entry}", encoding="utf-8")

    assert _read(directory) == [("lesson", "rejected", "Use tabs.", None)] * 2


def test_what_is_no_file_among_the_archives_is_left_out(tmp_path: Path) -> None:
    directory = _store(tmp_path)
    (directory / "archive" / "2026-W01.md").mkdir(parents=True)
    if sys.platform != "win32":
        (directory / "archive" / "2026-W02.md").symlink_to("gone.md")

    assert _read(directory) == []
