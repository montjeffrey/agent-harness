"""Curation weighs an agent's note against what the store has already decided."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from harness import (
    memory_compact,
    memory_curation,
    memory_ingest,
    memory_policy,
    memory_review,
    memory_store,
)

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
SUMMARY = "Quote Windows paths."
REPEAT = "quote  Windows paths"
ALIKE = "only in capitals, marks or spaces"


def _project(tmp_path: Path, policy: str = "auto") -> Path:
    root = tmp_path / "project"
    root.mkdir()
    memory_store.init_project(root, now=NOW)
    path = memory_policy.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({memory_policy.ACCEPTANCE_KEY: policy}), encoding="utf-8")
    return root


def _directory(root: Path) -> Path:
    return memory_store.project_memory_dir(root)


def _entries(root: Path) -> dict[str, dict]:
    return {str(e.get("id")): e for e in memory_store.iter_entries(_directory(root))}


def _remember(root: Path, summary: str = SUMMARY, **fields: object) -> str:
    record = {"type": "lesson", "scope": "project", "summary": summary, **fields}
    memory_store.append_entries([record], directory=_directory(root), now=NOW)
    return list(_entries(root))[-1]


def _review(root: Path, entry_id: str, action: str, **options: str) -> None:
    memory_review.apply_review(_directory(root), entry_id, action, now=NOW, **options)


def _turned_down(root: Path, action: str, summary: str = SUMMARY) -> str:
    entry_id = _remember(root, summary)
    if action == "reject":
        _review(root, entry_id, "reject")
    else:
        _review(root, entry_id, "supersede", summary="Use pathlib for Windows paths.")
    return entry_id


@pytest.mark.parametrize("policy", ["review", "auto"])
def test_a_repeat_of_an_accepted_entry_is_rejected_as_its_duplicate(
    tmp_path: Path, policy: str
) -> None:
    root = _project(tmp_path, policy)
    original = _remember(root)
    _review(root, original, "accept")
    before = _entries(root)[original]
    repeat = _remember(root, REPEAT)

    result = memory_curation.curate(root, now=NOW)
    second = memory_curation.curate(root, now=NOW)

    assert result.rejected == (repeat,)
    assert result.auto_accepted == ()
    assert result.pending == ()
    assert _entries(root)[repeat]["review_note"] == (
        f"automatic curation: exact duplicate of {original}"
    )
    assert _entries(root)[original] == before
    assert second.changed is False


@pytest.mark.parametrize("policy", ["review", "auto"])
@pytest.mark.parametrize(
    ("accepted", "note"),
    [
        ("The request timeout is 1.5 seconds.", "The request timeout is 15 seconds."),
        ("Retry only when attempts < 3.", "Retry only when attempts > 3."),
        ("Build the parser with C.", "Build the parser with C++."),
        ("Set the offset to -1.", "Set the offset to 1."),
        ("Separate columns with , not ;", "Separate columns with ; not ,"),
        ("Run git add . before the hook.", "Run git add before the hook."),
        ("Call save in background jobs.", "Call save! in background jobs."),
        ("The setting is maxRetries.", "The setting is maxretries."),
        ("Pass -v to the runner.", "Pass -V to the runner."),
        ("Press G to see the end.", "Press g to see the end."),
        ("Edit Config.yml first.", "Edit config.yml first."),
        ("Import with `import User`.", "Import with `import user`."),
        ("Import with ``import User``.", "Import with ``import user``."),
        ("Read it with ``SELECT * FROM `User` LIMIT 5``.", "Read it with ``SELECT * FROM `user` LIMIT 5``."),
        ("Start with `import User", "Start with `import user"),
        ("The heater draws 5 MW.", "The heater draws 5 mW."),
        ("Call OrderService first.", "Call orderService first."),
        ("The class is User, not user.", "The class is user, not User."),
        ("Rename column Status to status.", "Rename column status to Status."),
        ("Delete it with git branch -d Main", "Delete it with git branch -d main"),
        ("Compare with git diff main... --stat", "Compare with git diff main.. --stat"),
        ("Copy it with scp app.tar deploy: today", "Copy it with scp app.tar deploy today"),
        ("Read it with SELECT id, name", "Read it with SELECT id name"),
        ("Copy the folder with cp -r src/.", "Copy the folder with cp -r src/"),
        ("List the commits with git log main..", "List the commits with git log main"),
        ("\u0932\u0921\u093c\u0915\u093e", "\u0932\u0921\u093c\u0915\u0940"),
    ],
)
def test_a_note_that_differs_in_a_symbol_or_a_capital_is_not_a_repeat(
    tmp_path: Path, policy: str, accepted: str, note: str
) -> None:
    root = _project(tmp_path, policy)
    original = _remember(root, accepted)
    _review(root, original, "accept")
    other = _remember(root, note)

    result = memory_curation.curate(root, now=NOW)

    reasons = {
        "review": memory_curation.NEEDS_HUMAN_EVIDENCE,
        "auto": f"differs from {original}, which is accepted, {ALIKE}",
    }
    assert result.pending == ((other, reasons[policy]),)
    assert result.changed is False


def test_two_new_notes_that_differ_in_a_symbol_are_both_kept(tmp_path: Path) -> None:
    root = _project(tmp_path)
    first = _remember(root, "The request timeout is 1.5 seconds.")
    second = _remember(root, "The request timeout is 15 seconds.")

    result = memory_curation.curate(root, now=NOW)

    assert result.auto_accepted == (first,)
    assert result.pending == (
        (second, f"differs from {first}, which is accepted, {ALIKE}"),
    )


@pytest.mark.parametrize(
    ("accepted", "repeat"),
    [
        ("Don't re-run  the tests, ask first.", "don't re-run the tests, ask first"),
        ("Run `make test`.", "run `make test`"),
        ("Run ``git log `x` `` and stop.", "run ``git log `x` `` and stop"),
        ("L'installation demande Python 3.11.", "l'installation demande Python 3.11"),
        ("Call build().", "call build()"),
        ('Print "done".', 'print "done"'),
        ("Stop at 5%.", "stop at 5%"),
        ("The title is \u201cHome\u201d.", "The title is \u201cHome\u201d"),
        ("Der Titel ist \u201eStart\u201c.", "der Titel ist \u201eStart\u201c"),
        ("Le titre est \u00ab\u00a0Accueil\u00a0\u00bb.", "le titre est \u00ab Accueil \u00bb"),
        ("\u0932\u0921\u093c\u0915\u093e.", "\u0932\u0921\u093c\u0915\u093e"),
        ("Build it with C++.", "build it with C++"),
    ],
)
def test_a_note_that_differs_only_in_form_is_a_repeat(tmp_path: Path, accepted: str, repeat: str) -> None:
    root = _project(tmp_path)
    _review(root, _remember(root, accepted), "accept")
    second = _remember(root, repeat)

    assert memory_curation.curate(root, now=NOW).rejected == (second,)


def test_the_reason_says_whether_the_note_is_the_one_a_person_turned_down(tmp_path: Path) -> None:
    root = _project(tmp_path)
    fewer = _turned_down(root, "reject", "Retry when attempts < 3.")
    corrected = _remember(root, "Retry when attempts > 3.")
    assert memory_curation.curate(root, now=NOW).pending == (
        (corrected, f"differs from {fewer}, which is rejected, {ALIKE}"),
    )
    _review(root, corrected, "reject")
    again = _remember(root, "retry when attempts > 3")

    result = memory_curation.curate(root, now=NOW)

    assert result.pending == ((again, f"repeats {corrected}, which is rejected"),)


def test_an_archive_that_is_not_utf8_stops_automatic_acceptance(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _turned_down(root, "reject")
    memory_compact.compact(root, now=NOW)
    [archive] = (_directory(root) / "archive").glob("*.md")
    archive.write_text(archive.read_text(encoding="utf-8"), encoding="utf-16")
    repeat = _remember(root)

    with pytest.raises(OSError, match="is not UTF-8") as caught:
        memory_curation.curate(root, now=NOW)

    assert str(archive) in str(caught.value)
    assert _entries(root)[repeat]["status"] == "proposed"


@pytest.mark.parametrize("summary", [SUMMARY, "Quote paths:\n\n- on Windows\n- in scripts"])
@pytest.mark.parametrize("action", ["reject", "supersede"])
def test_what_a_person_turned_down_is_still_known_after_compaction(
    tmp_path: Path, action: str, summary: str
) -> None:
    root = _project(tmp_path)
    original = _turned_down(root, action, summary)
    memory_compact.compact(root, now=NOW)
    assert original not in _entries(root)
    repeat = _remember(root, summary)

    result = memory_curation.curate(root, now=NOW)

    assert result.auto_accepted == ()
    status = {"reject": "rejected", "supersede": "superseded"}[action]
    assert result.pending == ((repeat, f"repeats {original}, which is {status}"),)


def test_a_letter_counts_the_same_in_both_of_its_forms(tmp_path: Path) -> None:
    root = _project(tmp_path)
    accepted, rejected = _remember(root, "Read Pr\u00fcfung.txt."), _remember(root, "Skip Pr\u00fcfung.txt.")
    _review(root, accepted, "accept")
    _review(root, rejected, "reject")
    first, second = _remember(root, "Read Pru\u0308fung.txt."), _remember(root, "Skip Pru\u0308fung.txt.")

    result = memory_curation.curate(root, now=NOW)

    assert result.rejected == (first,)
    assert result.pending == ((second, f"repeats {rejected}, which is rejected"),)


@pytest.mark.parametrize("action", ["reject", "supersede"])
def test_a_repeat_of_what_a_person_turned_down_waits_for_a_person(
    tmp_path: Path, action: str
) -> None:
    root = _project(tmp_path)
    original = _turned_down(root, action)
    repeat = _remember(root, REPEAT)
    later = _remember(root, SUMMARY)

    result = memory_curation.curate(root, now=NOW)
    second = memory_curation.curate(root, now=NOW)

    assert result.auto_accepted == ()
    assert result.rejected == (later,)
    [(pending_id, reason)] = result.pending
    assert pending_id == repeat
    assert original in reason
    assert _entries(root)[repeat]["status"] == "proposed"
    assert second.changed is False
    assert second.pending == result.pending


def test_the_review_policy_reports_a_repeat_of_a_rejected_entry_as_any_other_note(
    tmp_path: Path,
) -> None:
    root = _project(tmp_path, "review")
    _turned_down(root, "reject")
    repeat = _remember(root, REPEAT)

    result = memory_curation.curate(root, now=NOW)

    assert result.pending == ((repeat, memory_curation.NEEDS_HUMAN_EVIDENCE),)


def test_an_accepted_entry_outweighs_an_earlier_rejection(tmp_path: Path) -> None:
    root = _project(tmp_path)
    _turned_down(root, "reject")
    accepted = _remember(root)
    _review(root, accepted, "accept")
    repeat = _remember(root, REPEAT)

    result = memory_curation.curate(root, now=NOW)

    assert result.rejected == (repeat,)
    assert _entries(root)[repeat]["review_note"].endswith(accepted)


@pytest.mark.parametrize("compacted", [False, True])
def test_a_duplicate_that_curation_rejected_is_not_a_person_turning_it_down(
    tmp_path: Path, compacted: bool
) -> None:
    root = _project(tmp_path)
    first = _remember(root, type="task")
    duplicate = _remember(root, REPEAT, type="task")
    memory_curation.curate(root, now=NOW)
    assert _entries(root)[duplicate]["status"] == "rejected"
    _review(root, first, "resolve", note="done")
    if compacted:
        memory_compact.compact(root, now=NOW)
    again = _remember(root, type="task")

    result = memory_curation.curate(root, now=NOW)

    assert result.auto_accepted == (again,)


@pytest.mark.parametrize(
    "fields",
    [
        {"source": {"commit": "abc1234"}},
        {"source": {"file": "README.md"}},
        {"source": {"confirmation": "owner: yes"}},
        {"tags": ["handoff"]},
        {"tags": ["progress"]},
        {"type": "relationship"},
    ],
    ids=["commit", "file", "confirmation", "handoff", "progress", "relationship"],
)
def test_a_proposal_that_is_not_a_note_stays_pending_beside_an_accepted_twin(
    tmp_path: Path, fields: dict
) -> None:
    root = _project(tmp_path)
    original = _remember(root, type=fields.get("type", "lesson"))
    _review(root, original, "accept")
    # A repeating note ahead of it is rejected without becoming its original.
    if "type" not in fields:
        _remember(root, REPEAT)
    other = _remember(root, **fields)

    result = memory_curation.curate(root, now=NOW)

    assert [entry_id for entry_id, _ in result.pending] == [other]
    assert _entries(root)[other]["status"] == "proposed"


def test_a_document_that_nobody_reviewed_is_no_original_for_a_note(tmp_path: Path) -> None:
    root = _project(tmp_path, "review")
    (root / "deploy.md").write_text("Deploy with make ship.\n", encoding="utf-8")
    source = {"file": "deploy.md", "digest": memory_ingest.digest_bytes(b"Deploy with make ship.\n")}
    pointer = _remember(root, "Deploy with make ship.", tags=[memory_ingest.INGEST_TAG], source=source)
    assert memory_curation.curate(root, now=NOW).accepted == (pointer,)
    (root / "deploy.md").write_text("Deploy with make release.\n", encoding="utf-8")
    note = _remember(root, "Deploy with make ship.")

    assert memory_curation.curate(root, now=NOW).pending == ((note, memory_curation.NEEDS_HUMAN_EVIDENCE),)
