"""Curation applies a decision only to the entry as it was when the decision was made."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import pytest

from harness import memory_curation, memory_ingest, memory_policy, memory_review, memory_store

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)

Write = Callable[[Path, str], None]


def _project(tmp_path: Path, policy: str = "review") -> Path:
    root = tmp_path / "project"
    root.mkdir()
    memory_store.init_project(root, now=NOW)
    path = memory_policy.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({memory_policy.ACCEPTANCE_KEY: policy}), encoding="utf-8")
    return root


def _entries(root: Path) -> list[dict]:
    return list(memory_store.iter_entries(memory_store.project_memory_dir(root)))


def _entry(root: Path, entry_id: str) -> dict:
    [entry] = [e for e in _entries(root) if e["id"] == entry_id]
    return entry


def _ingest_documents(root: Path) -> list[str]:
    (root / "README.md").write_text("# Project\n\nA documented project.\n", encoding="utf-8")
    (root / "CONTRIBUTING.md").write_text("# Contributing\n\nRun tests.\n", encoding="utf-8")
    memory_ingest.ingest(root, now=NOW)
    ids = [e["id"] for e in _entries(root)]
    assert len(ids) == 2
    return ids


def _remember_duplicates(root: Path) -> list[str]:
    memory_store.append_entries(
        [
            {"type": "lesson", "scope": "project", "summary": summary}
            for summary in ("Quote Windows paths.", "quote Windows paths", "quote  Windows paths")
        ],
        directory=memory_store.project_memory_dir(root),
        now=NOW,
    )
    return [e["id"] for e in _entries(root)]


def _rewrite(change: Callable[[dict], dict]) -> Write:
    def write(directory: Path, entry_id: str) -> None:
        lines = []
        for line in memory_store.read_lines(directory):
            record = json.loads(line)
            if record["id"] == entry_id:
                record = change(record)
            lines.append(json.dumps(record))
        memory_store.write_lines(lines, directory)

    return write


def _source(**fields: str) -> Write:
    return _rewrite(lambda r: {**r, "source": {**(r.get("source") or {}), **fields}})


def _field(**fields: object) -> Write:
    return _rewrite(lambda r: {**r, **fields})


def _review(action: str, **options: str) -> Write:
    def write(directory: Path, entry_id: str) -> None:
        memory_review.apply_review(directory, entry_id, action, now=NOW, **options)

    return write


def _remove(directory: Path, entry_id: str) -> None:
    lines = memory_store.read_lines(directory)
    memory_store.write_lines(
        [line for line in lines if json.loads(line)["id"] != entry_id], directory
    )


REWRITES = {
    "file": _source(file="OTHER.md"),
    "digest": _source(digest="0" * 64),
    "summary": _field(summary="Another statement."),
    "tag": _field(tags=["progress"]),
}

REVIEWS = {
    "accepted": _review("accept"),
    "rejected": _review("reject"),
    "resolved": _rewrite(
        lambda r: {**r, "status": "resolved", "resolution": {"ts": r["ts"], "note": "done"}}
    ),
    "superseded": _review("supersede", summary="Replacement."),
    "removed": _remove,
}


def _curate_with_write(
    root: Path, monkeypatch: pytest.MonkeyPatch, write: Write, entry_id: str
) -> tuple[memory_curation.CurationResult, list[dict]]:
    """Curate with `write` landing between the snapshot and the first decision.

    Returns the result and the store as `write` left it.
    """
    directory = memory_store.project_memory_dir(root)
    real = memory_store.iter_entries
    left: list[dict] = []

    def snapshot_then_write(*args, **kwargs):
        entries = list(real(*args, **kwargs))
        monkeypatch.setattr(memory_store, "iter_entries", real)
        write(directory, entry_id)
        left.extend(real(directory))
        return iter(entries)

    monkeypatch.setattr(memory_store, "iter_entries", snapshot_then_write)
    return memory_curation.curate(root, now=NOW), left


def _assert_refused(
    root: Path, result: memory_curation.CurationResult, left: list[dict], entry_id: str
) -> None:
    assert result.pending == ((entry_id, memory_curation.AUTO_ACCEPT_REFUSED),)
    assert entry_id not in result.accepted + result.rejected + result.auto_accepted
    after = {e["id"]: e for e in _entries(root)}
    before = {e["id"]: e for e in left}
    assert after.get(entry_id) == before.get(entry_id)


@pytest.mark.parametrize("policy", ["review", "auto"])
@pytest.mark.parametrize("change", REWRITES)
def test_a_pointer_rewritten_after_the_snapshot_stays_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, policy: str
) -> None:
    root = _project(tmp_path, policy)
    first, second = _ingest_documents(root)

    result, left = _curate_with_write(root, monkeypatch, REWRITES[change], first)

    _assert_refused(root, result, left, first)
    assert result.accepted == (second,)


@pytest.mark.parametrize("change", REVIEWS)
def test_a_pointer_reviewed_after_the_snapshot_does_not_stop_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    root = _project(tmp_path)
    first, second = _ingest_documents(root)
    # Only a task or blocker can be resolved.
    if change == "resolved":
        _field(type="task")(memory_store.project_memory_dir(root), first)

    result, left = _curate_with_write(root, monkeypatch, REVIEWS[change], first)

    _assert_refused(root, result, left, first)
    assert result.accepted == (second,)


def test_a_document_that_is_ingested_again_gets_its_new_pointer_accepted(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _ingest_documents(root)
    (root / "README.md").write_text("# Project\n\nA documented project.\n\nMore.\n", encoding="utf-8")
    memory_ingest.ingest(root, now=NOW)
    [stale, fresh] = [e["id"] for e in _entries(root) if e["source"]["file"] == "README.md"]

    result = memory_curation.curate(root, now=NOW)

    assert fresh in result.accepted and result.rejected == ()
    assert result.pending == ((stale, "source file changed since ingestion"),)


@pytest.mark.parametrize("change", ["summary", "rejected", "removed"])
def test_a_duplicate_stays_when_its_original_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    root = _project(tmp_path)
    first, second, third = _remember_duplicates(root)

    result, _ = _curate_with_write(root, monkeypatch, {**REWRITES, **REVIEWS}[change], first)

    assert result.rejected == ()
    assert dict(result.pending)[second] == memory_curation.DUPLICATE_KEPT
    assert _entry(root, second)["status"] == _entry(root, third)["status"] == "proposed"


@pytest.mark.parametrize("change", ["summary", "tag"])
def test_a_duplicate_rewritten_after_the_snapshot_stays_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    root = _project(tmp_path)
    first, second, third = _remember_duplicates(root)

    result, left = _curate_with_write(root, monkeypatch, REWRITES[change], second)

    assert (second, memory_curation.DUPLICATE_KEPT) in result.pending
    assert _entry(root, second) == {e["id"]: e for e in left}[second]
    assert result.rejected == (third,)


@pytest.mark.parametrize("change", REVIEWS)
def test_a_duplicate_reviewed_after_the_snapshot_does_not_stop_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    root = _project(tmp_path)
    first, second, third = _remember_duplicates(root)
    if change == "resolved":
        # Duplicates share a type, so all three become tasks.
        for entry_id in (first, second, third):
            _field(type="task")(memory_store.project_memory_dir(root), entry_id)

    result, left = _curate_with_write(root, monkeypatch, REVIEWS[change], second)

    assert (second, memory_curation.DUPLICATE_KEPT) in result.pending
    after = {e["id"]: e for e in _entries(root)}
    assert after.get(second) == {e["id"]: e for e in left}.get(second)
    assert result.rejected == (third,)
    assert after[third]["status"] == "rejected"
