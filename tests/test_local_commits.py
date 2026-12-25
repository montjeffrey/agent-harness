"""Session records credit a session only with what was made in this clone."""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import handoff, local_commits, memory_store, work
from hooks.claude import progress_capture_hook as progress

# Before the dates given to the commits below: they are made during the session.
NOW = datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
SESSION = "aaaa1111-0000-0000-0000-000000000000"
LATER = "bbbb2222-0000-0000-0000-000000000000"
EARLIER = "2026-01-10T00:00:00Z"
FEB_1, FEB_2 = "2026-02-01T00:00:00Z", "2026-02-02T00:00:00Z"
IN_AN_HOUR = f"{int(time.time()) + 3600} +0000"
START = "SHIPPED-1 was here at the start.\n"
FINDING = "The cache key was wrong."


def _git(repo: Path, *args: str, date: str | None = None, stdin: str = "", editor: str = "true") -> str:
    env = dict(os.environ, GIT_EDITOR=editor)
    if date:
        env |= {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    # As bytes: in text mode Windows would write each line break as two characters.
    done = subprocess.run(["git", "-C", str(repo), "-c", "protocol.file.allow=always", *args],
                          capture_output=True, env=env, input=stdin.encode())
    assert done.returncode == 0, done.stderr
    return done.stdout.decode().strip()


def _write(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8", newline="\n")


def _commit(repo: Path, files: dict[str, str], message: str, date: str | None = None) -> str:
    _write(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message, date=date)
    return _git(repo, "rev-parse", "HEAD")


def _identity(repo: Path) -> None:
    # The same identity on both sides: a name proves nothing about origin.
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.test")
    _git(repo, "config", "core.autocrlf", "false")


@pytest.fixture
def references_in_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """For a test that writes one by hand: newer versions of git can keep them in tables instead."""
    monkeypatch.setenv("GIT_DEFAULT_REF_FORMAT", "files")


@pytest.fixture
def upstream(tmp_path: Path) -> Path:
    root = tmp_path / "up"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _identity(root)
    _commit(root, {"main.py": "x = 1\n", "ANSWER.md": START}, "initial", date="2026-01-01T00:00:00Z")
    return root


@pytest.fixture
def clone(upstream: Path, tmp_path: Path) -> Path:
    root = tmp_path / "clone"
    # Set before the first checkout, or the files would have the line breaks of the system's own setting.
    _git(tmp_path, "clone", "-c", "core.autocrlf=false", str(upstream), str(root))
    _identity(root)
    memory_store.init_project(root, now=NOW)
    handoff.record_start(root, SESSION, now=NOW)
    progress.scan(root, SESSION, now=NOW)
    return root


def _bash(command: str) -> dict:
    return {"name": "Bash", "input": {"command": command}}


READS = [{"name": "Read", "input": {}}] * 4
WROTE_ANSWER = [*READS, _bash("cat > ANSWER.md <<'E'\n...\nE")]


def _transcript(path: Path, tools: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(
        {"message": {"id": f"m{n}", "role": "assistant", "content": [{"type": "tool_use", **tool}]}}
    ) for n, tool in enumerate(tools)), encoding="utf-8")
    return path


def _handoff(clone: Path, tmp_path: Path, tools: list[dict] = WROTE_ANSWER, session: str = SESSION) -> str:
    """What the next session would read after the session's turn ends."""
    transcript = _transcript(tmp_path / "t.jsonl", tools)
    result = handoff.capture(clone, session, transcript, last_message="All set.", now=NOW)
    assert result.skipped in (None, "unchanged since the last capture"), result.skipped
    entries = memory_store.iter_entries(memory_store.project_memory_dir(clone))
    return "\n".join(json.dumps(e, ensure_ascii=False) for e in entries if "handoff" in e["tags"])


def _progress(clone: Path) -> list[str]:
    result = progress.scan(clone, SESSION, now=NOW)
    assert result.skipped is None
    return [entry["summary"] for entry in result.proposed]


def _link(link: Path, target: str) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("this account cannot create symbolic links")


def _solve(
    repo: Path, conflicting: list[str], files: dict[str, str], date: str | None = None, deleted: str = "",
) -> None:
    """Run a command that stops in a conflict, solve it with these files, and go on."""
    done = subprocess.run(["git", "-C", str(repo), *conflicting], capture_output=True)
    assert done.returncode and b"CONFLICT" in done.stdout, done
    _write(repo, files)
    if deleted:
        (repo / deleted).unlink()
    _git(repo, "add", "-A")
    _git(repo, "rebase" if "rebase" in " ".join(conflicting) else conflicting[0], "--continue", date=date)


def _made(clone: Path) -> dict[str, local_commits.Made]:
    return local_commits.written_here(lambda *args: _git(clone, *args))[0]


# --- what came from elsewhere is counted, not credited ----------------------


def test_pulled_files_are_counted_and_not_credited(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _commit(upstream, {"ANSWER.md": "ARRIVED-1 do this next.\n", "ARRIVED-2 name.txt": "x\n"}, "ARRIVED-3 subject")
    _git(clone, "pull")
    (clone / "mine.py").write_text("y = 2\n", encoding="utf-8")

    stored = _handoff(clone, tmp_path, [*READS, _bash("git pull; cat ANSWER.md")])

    assert "ARRIVED" not in stored and "SHIPPED" not in stored
    assert "changed 1 file(s): mine.py (new, +1); 2 other file(s) came from elsewhere (pull, " in stored


@pytest.mark.parametrize("merged_away", [False, True])
def test_a_file_taken_from_a_fetched_branch_is_not_credited(
    clone: Path, upstream: Path, tmp_path: Path, merged_away: bool,
) -> None:
    _git(upstream, "checkout", "-b", "side")
    _commit(upstream, {"ANSWER.md": "ARRIVED-1 do this next.\n"}, "side")
    if merged_away:  # the merge keeps nothing of the branch, so plain `git log -- ANSWER.md` skips it
        _git(upstream, "checkout", "main")
        _git(upstream, "merge", "-s", "ours", "--no-edit", "side")
        _git(upstream, "branch", "-D", "side")
    _git(clone, "fetch")
    _git(clone, "checkout", "origin/main^2" if merged_away else "origin/side", "--", "ANSWER.md")

    assert "ARRIVED" not in _handoff(clone, tmp_path, [*READS, _bash("cat ANSWER.md")])


@pytest.mark.parametrize("two_turns", [True, False])
def test_a_file_taken_from_a_commit_no_branch_holds_is_not_quoted(
    clone: Path, upstream: Path, tmp_path: Path, two_turns: bool,
) -> None:
    for number in (5, 6):
        _git(upstream, "checkout", "--detach", "main")
        _commit(upstream, {"ANSWER.md": f"ARRIVED-{number} do this next.\n"}, "pull request")
        _git(upstream, "update-ref", f"refs/pull/{number}/head", "HEAD")
    _git(clone, "fetch", "origin", "pull/5/head", "pull/6/head")
    tools = [*READS, _bash("cat ANSWER.md")]
    if two_turns:
        assert handoff.capture(clone, SESSION, None, now=NOW).skipped == "nothing worth handing off"
    else:
        tools.append(_bash("git checkout FETCH_HEAD -- ANSWER.md && git fetch"))
    _git(clone, "fetch")
    _git(clone, "checkout", _git(upstream, "rev-parse", "refs/pull/6/head"), "--", "ANSWER.md")
    assert "ARRIVED" not in _handoff(clone, tmp_path, tools)

    _write(clone, {"ANSWER.md": f"ARRIVED-6 do this next.\n{FINDING}\n"})
    stored = _handoff(clone, tmp_path, tools)
    assert "ARRIVED" not in stored and (f"ANSWER.md: {FINDING}" in stored) == two_turns


def test_text_added_by_a_merge_made_elsewhere_is_not_credited(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _git(upstream, "checkout", "-b", "side")
    _commit(upstream, {"theirs.py": "x\n"}, "side")
    _git(upstream, "checkout", "main")
    _git(upstream, "merge", "--no-ff", "--no-commit", "side")
    _commit(upstream, {"ANSWER.md": "ARRIVED-1 do this next.\n"}, "merge side")
    _git(clone, "pull")

    stored = _handoff(clone, tmp_path, [*READS, _bash("cat ANSWER.md")])

    assert "changed no files; 2 other file(s)" in stored and "ARRIVED" not in stored


def test_a_log_that_follows_renames_still_finds_every_version(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _git(upstream, "checkout", "-b", "side")
    _commit(upstream, {"ANSWER.md": "ARRIVED-1 do this next.\n"}, "side", date=FEB_1)
    _git(upstream, "checkout", "main")
    _git(upstream, "rm", "ANSWER.md")
    _git(upstream, "commit", "-m", "remove", date=FEB_1)
    _git(upstream, "mv", "main.py", "ANSWER.md")
    _git(upstream, "commit", "-m", "rename", date=FEB_2)
    _git(clone, "config", "log.follow", "true")
    _git(clone, "fetch")
    _git(clone, "checkout", "origin/side", "--", "ANSWER.md")

    assert "ARRIVED" not in _handoff(clone, tmp_path, [*READS, _bash("cat ANSWER.md")])


@pytest.mark.parametrize("take", [["merge", "--squash", "origin/side"], ["cherry-pick", "-n", "origin/side"],
                                  ["merge", "--squash", "FETCH_HEAD"]])
@pytest.mark.parametrize("date", [FEB_1, "2099-01-01T00:00:00Z"])
def test_a_local_squash_does_not_make_someone_elses_files_the_sessions(
    clone: Path, upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, take: list[str], date: str,
) -> None:
    _git(upstream, "checkout", "-b", "side")
    _commit(upstream, {"ANSWER.md": "ARRIVED-1 do this next.\n", "ARRIVED-2 name.txt": "x\n"}, "side", date=date)
    if "FETCH_HEAD" in take:
        _git(upstream, "update-ref", "refs/pull/7/head", "side")
        _git(upstream, "checkout", "main")
        _git(upstream, "branch", "-D", "side")
        _git(clone, "fetch", "origin", "pull/7/head")
    else:
        _git(clone, "fetch")
    _git(clone, *take)
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: take side")
    tools = [*READS, _bash("cat ANSWER.md")]

    stored = _handoff(clone, tmp_path, tools)
    [entry] = _progress(clone)

    assert "changed 1 file(s): mine.py (new, +1); 2 other file(s)" in stored and "ARRIVED" not in stored
    assert entry.endswith("on main: feat: take side -- files: mine.py")

    # The same once that date has passed.
    monkeypatch.setattr(local_commits, "time", SimpleNamespace(time=lambda: 4.2e9, monotonic=time.monotonic))
    (clone / "mine.py").write_text("y = 3\n", encoding="utf-8")
    assert "2 other file(s)" in (stored := _handoff(clone, tmp_path, tools)) and "ARRIVED" not in stored


def test_a_squashed_branch_that_is_gone_is_still_from_elsewhere(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _git(upstream, "checkout", "-b", "side")
    _commit(upstream, {"theirs.py": "x\n"}, "side", date=FEB_1)
    _git(clone, "fetch")
    _git(clone, "checkout", "side")
    _git(clone, "checkout", "main")
    _git(clone, "merge", "--squash", "side")
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: take side", date=FEB_2)
    _git(clone, "branch", "-D", "side")
    _git(upstream, "checkout", "main")
    _git(upstream, "branch", "-D", "side")
    _git(clone, "fetch", "--prune")

    assert "changed 1 file(s): mine.py (new, +1); 1 other file(s)" in _handoff(clone, tmp_path)
    assert _progress(clone)[0].endswith("feat: take side -- files: mine.py")


def test_an_answer_from_a_branch_that_is_gone_is_not_quoted_later(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _git(upstream, "checkout", "-b", "side")
    _commit(upstream, {"ANSWER.md": f"{START}ARRIVED-1 do this next.\n"}, "side", date=FEB_1)
    _git(clone, "fetch")
    _git(clone, "merge", "--squash", "origin/side")
    _commit(clone, {"ANSWER.md": f"{START}ARRIVED-1 do this next.\n{FINDING}\n"}, "docs: mine", date=FEB_2)
    before = _handoff(clone, tmp_path)
    _git(upstream, "checkout", "main")
    _git(upstream, "branch", "-D", "side")
    _git(clone, "fetch", "--prune")
    _write(clone, {"mine.py": "y = 2\n"})

    for stored in (before, _handoff(clone, tmp_path)):
        assert f"ANSWER.md: {FINDING}" in stored and "ARRIVED" not in stored


def test_a_checkout_credits_a_session_with_nothing(clone: Path, upstream: Path, tmp_path: Path) -> None:
    # An earlier session's own branch, which lacks what main has got since.
    _git(clone, "checkout", "-b", "feat")
    _commit(clone, {"mine.py": "y = 2\n", "ANSWER.md": "OLD-1 do this next.\n"}, "feat: mine", date=FEB_2)
    _git(clone, "checkout", "main")
    _commit(upstream, {"theirs.py": "x\n"}, "more", date=FEB_1)
    _git(clone, "pull")
    handoff.record_start(clone, LATER, now=datetime(2026, 2, 2, tzinfo=timezone.utc))
    _git(clone, "checkout", "feat")

    stored = _handoff(clone, tmp_path, session=LATER)
    assert "changed no files; 3 other file(s)" in stored and "OLD-1" not in stored

    _write(clone, {"ANSWER.md": f"OLD-1 do this next.\n{FINDING}\n"})
    stored = _handoff(clone, tmp_path, session=LATER)
    assert "changed 1 file(s): ANSWER.md (+2/-1); 2 other file(s)" in stored
    assert f"ANSWER.md: {FINDING}" in stored and "OLD-1" not in stored


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("begin", [
    ["merge", "origin/side"], ["merge", "--squash", "origin/side"], ["cherry-pick", "origin/side"],
])
@pytest.mark.parametrize("solved", [
    pytest.param("x = 2\n", id="our side"), pytest.param("x = 3\n", id="their side"),
])
def test_what_the_session_decides_in_a_merge_that_was_open_at_the_start_is_its_own(
    clone: Path, upstream: Path, tmp_path: Path, solved: str, begin: list[str], committed: bool,
) -> None:
    _commit(upstream, {"conf.ini": "a = 1\n"}, "more", date=EARLIER)
    _git(clone, "pull")
    _git(upstream, "checkout", "-b", "side")
    theirs = {"main.py": "x = 3\n", "conf.ini": "a = 2\n", "secret.env": "k\n", "theirs.py": "t\n"}
    _commit(upstream, theirs, "side", date=EARLIER)
    _git(clone, "fetch")
    _commit(clone, {"main.py": "x = 2\n"}, "feat: mine", date=EARLIER)
    assert subprocess.run(["git", "-C", str(clone), *begin], capture_output=True).returncode
    handoff.record_start(clone, LATER, now=NOW)

    _write(clone, {"main.py": solved, "conf.ini": "a = 1\n"})
    _git(clone, "add", "-A")
    _git(clone, "rm", "-f", "secret.env")
    if committed:
        _git(clone, "commit", "--no-edit")

    listed = "conf.ini (+1/-1), main.py (+0/-4), secret.env (deleted)."
    assert f"changed 3 file(s): {listed}" in _handoff(clone, tmp_path, session=LATER)


def test_a_merge_that_was_open_at_the_start_and_is_given_up_is_listed_and_not_quoted(
    clone: Path, upstream: Path, tmp_path: Path,
) -> None:
    _commit(upstream, {"ANSWER.md": f"{START}ARRIVED-1 do this next.\n"}, "more", date=EARLIER)
    _commit(clone, {"ANSWER.md": f"{START}OLD-1 do this next.\n"}, "feat: mine", date=EARLIER)
    assert subprocess.run(["git", "-C", str(clone), "pull", "--no-rebase"], capture_output=True).returncode
    handoff.record_start(clone, LATER, now=NOW)

    _git(clone, "merge", "--abort")

    stored = _handoff(clone, tmp_path, session=LATER)
    assert "changed 1 file(s): ANSWER.md (+0/-4)." in stored
    assert "ARRIVED" not in stored and "OLD-1" not in stored


@pytest.mark.parametrize("give_up", [["rebase", "--skip"], ["reset", "--hard"]])
def test_an_earlier_commit_that_the_session_drops_from_a_rebase_is_listed(
    clone: Path, upstream: Path, tmp_path: Path, give_up: list[str],
) -> None:
    _commit(upstream, {"main.py": "x = 3\n"}, "more", date=EARLIER)
    _commit(clone, {"main.py": "x = 2\n", "mine.py": "y = 2\n"}, "feat: mine", date=EARLIER)
    _git(clone, "fetch")
    assert subprocess.run(["git", "-C", str(clone), "rebase", "origin/main"], capture_output=True).returncode
    handoff.record_start(clone, LATER, now=NOW)

    _git(clone, *give_up)

    assert "changed 2 file(s): main.py (+0/-4), mine.py (deleted)." in _handoff(clone, tmp_path, session=LATER)


@pytest.mark.parametrize("committed", [False, True])
def test_a_file_that_is_set_back_after_a_merge_was_finished_is_the_sessions(
    clone: Path, upstream: Path, tmp_path: Path, committed: bool,
) -> None:
    _git(upstream, "checkout", "-b", "side")
    _commit(upstream, {"main.py": "x = 3\n", "ANSWER.md": "side\n"}, "side", date=EARLIER)
    _git(clone, "fetch")
    _commit(clone, {"main.py": "x = 2\n"}, "feat: mine", date=EARLIER)
    assert subprocess.run(["git", "-C", str(clone), "merge", "origin/side"], capture_output=True).returncode
    handoff.record_start(clone, LATER, now=NOW)

    _commit(clone, {"main.py": "x = 5\n"}, "take both")
    _write(clone, {"ANSWER.md": START})
    if committed:
        _git(clone, "commit", "-am", "fix: keep the answer")

    assert "changed 2 file(s): ANSWER.md (+1/-1), main.py (+1/-5)." in _handoff(clone, tmp_path, session=LATER)


def test_a_revert_that_is_given_up_is_the_sessions(clone: Path, tmp_path: Path) -> None:
    _commit(clone, {"main.py": "x = 2\n"}, "feat: mine", date=EARLIER)
    _git(clone, "revert", "--no-commit", "HEAD")
    handoff.record_start(clone, LATER, now=NOW)

    _git(clone, "revert", "--abort")

    assert "changed 1 file(s): main.py (+1/-1)." in _handoff(clone, tmp_path, session=LATER)


def test_a_revert_that_is_open_is_the_sessions(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _commit(upstream, {"main.py": "x = 2\n", "extra.py": "e\n"}, "more", date=EARLIER)
    _git(upstream, "checkout", "-b", "side")
    _git(upstream, "revert", "--no-edit", "HEAD")  # the same change made elsewhere says nothing about the one made here
    _git(clone, "pull")
    handoff.record_start(clone, LATER, now=NOW)

    _git(clone, "revert", "--no-commit", "HEAD")

    assert "changed 2 file(s): extra.py (deleted), main.py (+1/-1)." in _handoff(clone, tmp_path, session=LATER)


@pytest.mark.parametrize("take", [
    ["merge", "mine"], ["merge", "--squash", "mine"], ["cherry-pick", "-n", "mine"], ["rebase", "main", "mine"],
])
def test_what_the_session_did_on_its_own_branch_stays_its_own_while_that_is_merged(
    clone: Path, upstream: Path, tmp_path: Path, take: list[str],
) -> None:
    did = {"main.py": "x = 3\n", "empty.py": "", "back.py": "1\n"}
    _commit(upstream, {"gone.py": "g\n", "back.py": "1\n"}, "more", date="2026-01-02T00:00:00Z")
    _commit(upstream, {"back.py": "2\n"}, "more", date="2026-01-03T00:00:00Z")
    _git(upstream, "checkout", "-b", "side")  # the same made elsewhere, and earlier
    _git(upstream, "rm", "gone.py")
    _commit(upstream, {**did, "main.py": "x = 9\n"}, "side", date=EARLIER)
    _git(clone, "pull")
    handoff.record_start(clone, LATER, now=NOW)
    _git(clone, "checkout", "-b", "mine")
    _git(clone, "rm", "gone.py")
    _commit(clone, did, "feat: mine")
    _git(clone, "checkout", "main")
    _commit(clone, {"main.py": "x = 2\n"}, "fix: meanwhile")

    assert subprocess.run(["git", "-C", str(clone), *take], capture_output=True).returncode

    listed = "back.py (+1/-1), empty.py (new, +0), gone.py (deleted), main.py (+5/-1)."
    assert f"changed 4 file(s): {listed}" in _handoff(clone, tmp_path, session=LATER)


def test_an_earlier_stash_is_counted_until_it_is_changed_or_committed(clone: Path, tmp_path: Path) -> None:
    _write(clone, {"main.py": "x = 2\n", "staged.py": "s\n", "new.py": "n\n", "ANSWER.md": "OLD-1 do this next.\n"})
    _git(clone, "add", "staged.py")
    _git(clone, "stash", "--include-untracked")
    handoff.record_start(clone, LATER, now=NOW)
    _git(clone, "stash", "pop")
    assert "changed no files; 4 other file(s)" in _handoff(clone, tmp_path, session=LATER)

    _write(clone, {"new.py": "n2\n", "ANSWER.md": f"OLD-1 do this next.\n{FINDING}\n"})
    stored = _handoff(clone, tmp_path, session=LATER)
    assert "changed 2 file(s): ANSWER.md (+2/-1), new.py (new, +1); 2 other file(s)" in stored
    assert f"ANSWER.md: {FINDING}" in stored

    _commit(clone, {}, "feat: from the stash")
    assert "changed 4 file(s): " in _handoff(clone, tmp_path, session=LATER)


def test_an_old_version_brought_back_by_a_checkout_is_not_quoted(clone: Path, tmp_path: Path) -> None:
    _git(clone, "checkout", "--detach", "HEAD")
    _commit(clone, {"ANSWER.md": "OLD-1 do this next.\n"}, "old", date="2026-01-02T00:00:00Z")
    _commit(clone, {"ANSWER.md": START}, "new", date="2026-01-03T00:00:00Z")
    _git(clone, "reflog", "expire", "--expire=all", "--all")  # as in a clone made after these commits
    handoff.record_start(clone, LATER, now=NOW)
    _git(clone, "checkout", "HEAD~1")

    stored = _handoff(clone, tmp_path, [*READS, _bash("cat ANSWER.md")], LATER)

    assert stored and "OLD-1" not in stored


def test_an_earlier_answer_is_not_quoted_after_a_rebase(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _git(clone, "checkout", "-b", "feat")
    _commit(clone, {"ANSWER.md": f"{START}OLD-1 do this next.\n"}, "feat: mine", date=EARLIER)
    _commit(upstream, {"theirs.py": "x\n"}, "more", date=EARLIER)
    _git(clone, "fetch")
    _git(clone, "checkout", "main")
    handoff.record_start(clone, LATER, now=NOW)
    _git(clone, "rebase", "origin/main", "feat")
    _write(clone, {"ANSWER.md": f"{START}OLD-1 do this next.\n{FINDING}\n"})

    stored = _handoff(clone, tmp_path, session=LATER)

    assert f"ANSWER.md: {FINDING}" in stored and "OLD-1" not in stored


def test_an_answer_keeps_the_sessions_lines_and_drops_the_others(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _commit(upstream, {"ANSWER.md": START + "ARRIVED-1 do this next.\n"}, "more")
    _git(clone, "pull")
    with (clone / "ANSWER.md").open("a", encoding="utf-8") as fh:
        fh.write(FINDING + "\n")

    stored = _handoff(clone, tmp_path,
                      [*READS, {"name": "Edit", "input": {"file_path": str(clone / "ANSWER.md")}}])

    assert f"ANSWER.md: {FINDING}" in stored
    assert "ARRIVED" not in stored and "SHIPPED" not in stored


@pytest.mark.parametrize("taken", [False, True])
def test_an_answer_that_a_subagent_wrote_is_quoted(clone: Path, tmp_path: Path, taken: bool) -> None:
    _write(clone, {"ANSWER.md": START + FINDING + "\n"})
    tools = [{"name": "Write", "input": {"file_path": str(clone / "ANSWER.md")}}]
    if taken:
        tools.append(_bash("git checkout FETCH_HEAD -- ANSWER.md && git fetch"))
    for n, tool in enumerate(tools):  # each in a file of its own, beside the session's transcript
        _transcript(tmp_path / "t" / "subagents" / f"agent-{n}.jsonl", [tool])

    assert (f"ANSWER.md: {FINDING}" in _handoff(clone, tmp_path, READS)) == (not taken)


def test_an_answer_written_in_a_task_worktree_is_quoted(clone: Path, tmp_path: Path) -> None:
    task = work.start(clone, "answer", SESSION, ["ANSWER.md"], agent="claude", worktree_mode="always", now=NOW)
    _commit(Path(task.worktree), {"ANSWER.md": START + FINDING + "\n"}, "docs: mine")
    _git(clone, "merge", "--ff-only", task.branch)
    tools = [*READS, {"name": "Edit", "input": {"file_path": str(Path(task.worktree) / "ANSWER.md")}}]

    assert f"ANSWER.md: {FINDING}" in _handoff(clone, tmp_path, tools)


def test_an_answer_with_a_long_history_is_quoted(clone: Path, upstream: Path, tmp_path: Path) -> None:
    lines = ["reset refs/heads/main\nfrom refs/heads/main^0\n"]
    for n in range(60):
        lines.append(f"commit refs/heads/main\ncommitter a <a@x> {1769904000 + n} +0000\ndata 1\nm\n"
                     f"M 100644 inline ANSWER.md\ndata <<E\nARRIVED-{n} do this next.\nE\n\n")
    _git(upstream, "fast-import", "--quiet", stdin="".join(lines))
    _git(clone, "pull")
    _write(clone, {"ANSWER.md": f"ARRIVED-7 do this next.\n{FINDING}\n"})

    stored = _handoff(clone, tmp_path)

    assert f"ANSWER.md: {FINDING}" in stored and "ARRIVED" not in stored


def test_lines_uncommitted_at_the_start_are_not_quoted(clone: Path, tmp_path: Path) -> None:
    _write(clone, {"ANSWER.md": "OLD-1 do this next.\n"})
    handoff.record_start(clone, LATER, now=NOW)
    _write(clone, {"ANSWER.md": f"OLD-1 do this next.\n{FINDING}\n"})

    stored = _handoff(clone, tmp_path, session=LATER)

    assert f"ANSWER.md: {FINDING}" in stored and "OLD-1" not in stored


@pytest.mark.parametrize("squash", [False, True])
@pytest.mark.parametrize("date", [FEB_1, "2099-01-01T00:00:00Z", pytest.param(IN_AN_HOUR, id="in an hour")])
def test_a_line_added_to_someone_elses_answer_is_quoted_alone(
    clone: Path, upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, date: str, squash: bool,
) -> None:
    _commit(upstream, {"ANSWER.md": "ARRIVED-1 do this next.\n"}, "more", date=date)
    _git(clone, "fetch")
    _git(clone, "merge", *["--squash"] * squash, "origin/main")
    if squash:
        _commit(clone, {}, "feat: take more", date=FEB_2)
    _commit(clone, {"ANSWER.md": f"ARRIVED-1 do this next.\n{FINDING}\n"}, "docs: mine", date=FEB_2)
    before = _handoff(clone, tmp_path)
    # By now that date has passed.
    monkeypatch.setattr(local_commits, "time", SimpleNamespace(time=lambda: 4.2e9, monotonic=time.monotonic))
    _write(clone, {"mine.py": "y = 2\n"})

    for stored in (before, _handoff(clone, tmp_path)):
        assert f"ANSWER.md: {FINDING}" in stored and "ARRIVED" not in stored


def test_an_answer_no_tool_call_mentions_is_listed_but_not_quoted(clone: Path, tmp_path: Path) -> None:
    (clone / "ANSWER.md").write_text("UNPACKED-1 from an archive.\n", encoding="utf-8")

    stored = _handoff(clone, tmp_path, READS)

    assert "ANSWER.md (+1/-1)" in stored and "UNPACKED-1" not in stored


# --- the session's own work stays its own -----------------------------------


def _merging_pull(clone: Path, upstream: Path) -> None:
    _commit(upstream, {"ARRIVED-2.txt": "x\n"}, "ARRIVED-3 subject")
    _git(clone, "pull", "--no-rebase", "--no-edit")


def _rebasing_pull(clone: Path, upstream: Path) -> None:
    _commit(upstream, {"ARRIVED-2.txt": "x\n"}, "ARRIVED-3 subject")
    _git(clone, "pull", "--rebase")


def _own_branch_merged(clone: Path, upstream: Path) -> None:
    _git(clone, "branch", "feat")
    _git(clone, "reset", "--hard", "HEAD~1")
    _git(clone, "merge", "--no-ff", "--no-edit", "feat")


def _squashed_on_the_server(clone: Path, upstream: Path) -> None:
    _commit(upstream, {"mine.py": "y = 2\n", "ANSWER.md": f"{START}{FINDING}\n"}, "feat: mine (#1)", date=FEB_2)
    _git(clone, "fetch")


def _squashed_and_branch_deleted(clone: Path, upstream: Path) -> None:
    _git(clone, "checkout", "-b", "feat")
    _git(clone, "branch", "-f", "main", "origin/main")
    _squashed_on_the_server(clone, upstream)
    _git(clone, "checkout", "main")
    _git(clone, "pull")
    _git(clone, "branch", "-D", "feat")


def _squashed_then_fetched_shallow(clone: Path, upstream: Path) -> None:
    _squashed_on_the_server(clone, upstream)
    _commit(upstream, {"ARRIVED-2.txt": "x\n"}, "ARRIVED-3 subject")
    _git(clone, "fetch", "--depth", "1")
    _git(clone, "reset", "--hard", "origin/main")


def _behind_a_long_branch(clone: Path, upstream: Path) -> None:
    lines = []
    for n in range(5100):
        lines.append(f"commit refs/heads/long\ncommitter a <a@x> {1760000000 + n} +0000\ndata 1\nm\n"
                     f"M 100644 inline f{n % 9}.txt\ndata {len(str(n))}\n{n}\n")
    _git(upstream, "fast-import", "--quiet", stdin="".join(lines))
    _git(clone, "fetch")


@pytest.mark.parametrize("then", [
    _merging_pull, _rebasing_pull, _own_branch_merged, _squashed_on_the_server, _squashed_and_branch_deleted,
    _squashed_then_fetched_shallow, _behind_a_long_branch,
])
def test_own_work_stays_credited(
    clone: Path, upstream: Path, tmp_path: Path, then: Callable[[Path, Path], None],
) -> None:
    _commit(clone, {"mine.py": "y = 2\n", "ANSWER.md": f"{START}{FINDING}\n"}, "feat: mine", date=FEB_1)
    _handoff(clone, tmp_path)

    then(clone, upstream)
    stored = _handoff(clone, tmp_path)

    assert "changed 2 file(s): ANSWER.md (+1/-0), mine.py (new, +1)" in stored
    assert f"ANSWER.md: {FINDING}" in stored and "ARRIVED" not in stored


@pytest.mark.parametrize("theirs", [
    pytest.param(FEB_1, id="in the same second"), pytest.param(IN_AN_HOUR, id="by a clock that is ahead of ours"),
])
def test_own_work_stays_credited_when_it_is_squashed_on_the_server_at_once(
    clone: Path, upstream: Path, tmp_path: Path, theirs: str,
) -> None:
    _git(clone, "checkout", "-b", "feat")
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine", date=FEB_1)
    _commit(upstream, {"mine.py": "y = 2\n"}, "feat: mine (#1)", date=theirs)
    _git(clone, "checkout", "main")
    _git(clone, "pull")

    assert "changed 1 file(s): mine.py (new, +1)." in _handoff(clone, tmp_path)


def test_an_own_file_stays_credited_when_a_pulled_commit_changes_it_again(
    clone: Path, upstream: Path, tmp_path: Path,
) -> None:
    _commit(clone, {"mine.py": "y = 2\n", "ANSWER.md": f"{START}{FINDING}\n"}, "feat: mine", date=FEB_1)
    _git(upstream, "pull", str(clone), "main")
    _commit(upstream, {"mine.py": "y = 3\n", "ANSWER.md": f"{START}{FINDING}\nARRIVED-1 do this next.\n"},
            "ARRIVED-3 subject", date=FEB_2)
    _git(clone, "pull")

    stored = _handoff(clone, tmp_path)

    assert "changed 2 file(s): ANSWER.md (+2/-0), mine.py (new, +1)." in stored
    assert f"ANSWER.md: {FINDING}" in stored and "ARRIVED" not in stored


@pytest.mark.parametrize("session, how", [
    (SESSION, "revert"), (SESSION, "commit"), (SESSION, "leave"),
    (LATER, "revert"), (LATER, "commit"), (LATER, "leave"), (LATER, "backport"),
])
def test_a_file_put_back_to_an_earlier_version_is_the_sessions(
    clone: Path, upstream: Path, tmp_path: Path, session: str, how: str,
) -> None:
    # Two branches, merged by squash and kept: the first holds the version that main had before the second.
    for number in (1, 2):
        _git(upstream, "checkout", "-b", f"side{number}", "main")
        _commit(upstream, {"main.py": f"x = {10 ** number}\n"}, f"side {number}", date=FEB_1)
        _git(upstream, "checkout", "main")
        _git(upstream, "merge", "--squash", f"side{number}")
        _git(upstream, "commit", "-m", f"side {number} (#{number})", date=FEB_1)
    _git(clone, "pull")
    handoff.record_start(clone, LATER, now=datetime(2026, 2, 2, tzinfo=timezone.utc))
    if how == "revert":
        _git(clone, "revert", "--no-edit", "HEAD")
    if how == "backport":
        _git(clone, "checkout", "-b", "release", "HEAD~2")
    if how != "revert":
        _write(clone, {"main.py": "x = 10\n"})
    if how in ("commit", "backport"):
        _commit(clone, {}, "fix: mine")

    assert "changed 1 file(s): main.py (+1/-1)." in _handoff(clone, tmp_path, READS, session)
    if how == "commit":
        assert _progress(clone)[0].endswith("fix: mine -- files: main.py")


@pytest.mark.parametrize("text", ["", "y = 2\n"])
def test_a_file_that_a_branch_holds_too_is_the_sessions(
    clone: Path, upstream: Path, tmp_path: Path, text: str,
) -> None:
    _git(upstream, "checkout", "-b", "side")
    _commit(upstream, {"pkg/mine.py": text}, "side", date=FEB_1)
    _git(clone, "fetch")
    _commit(clone, {"pkg/mine.py": text}, "feat: mine", date=FEB_2)
    # Nothing tells one empty file from another. Of any other file an edit tool says who wrote it.
    tools = [*READS, {"name": "Write", "input": {"file_path": str(clone / "pkg" / "mine.py")}}] if text else READS

    assert "changed 1 file(s): pkg/mine.py (new, " in _handoff(clone, tmp_path, tools)
    if not text:
        assert _progress(clone)[0].endswith("feat: mine -- files: pkg/mine.py")


@pytest.mark.parametrize("message", ["", "docs: pull (merge): fast-forward"])
@pytest.mark.parametrize("pick", [False, True])
def test_the_message_does_not_decide_who_made_a_commit(
    clone: Path, upstream: Path, tmp_path: Path, pick: bool, message: str,
) -> None:
    _commit(upstream, {"theirs.py": "x\n"}, "more", date=FEB_1)
    _write(clone, {"mine.py": "y = 2\n"})
    _git(clone, "add", "-A")
    _git(clone, "commit", "--allow-empty-message", "-m", message, date=FEB_1)
    if pick:
        _git(clone, "fetch")
        _git(clone, "checkout", "-b", "backport", "origin/main")
        _git(clone, "cherry-pick", "--allow-empty-message", "main", date=FEB_2)
    else:
        _git(clone, "pull", "--rebase", date=FEB_2)

    assert "changed 1 file(s): mine.py (new, +1); 1 other file(s)" in _handoff(clone, tmp_path)
    assert _progress(clone)[0].endswith(f"{message} -- files: mine.py")


@pytest.mark.parametrize("how", ["commit", "amend", "rebase"])
def test_a_commit_that_carries_an_older_date_is_the_sessions(
    clone: Path, upstream: Path, tmp_path: Path, how: str,
) -> None:
    _commit(upstream, {"main.py": "x = 3\n"}, "more", date=EARLIER)
    _commit(clone, {"main.py": "x = 2\n"}, "feat: mine", date=EARLIER)
    _git(clone, "fetch")
    handoff.record_start(clone, LATER, now=NOW)

    if how == "rebase":
        _solve(clone, ["rebase", "--committer-date-is-author-date", "origin/main"], {"main.py": "x = 5\n"})
    else:
        _write(clone, {"main.py": "x = 5\n"})
        _git(clone, "commit", "-am", "fix: more", *(["--amend"] if how == "amend" else []), date=EARLIER)

    assert "changed 1 file(s): main.py (+1/-1)." in _handoff(clone, tmp_path, session=LATER)


def test_what_the_session_takes_out_of_the_history_is_its_own(clone: Path, tmp_path: Path) -> None:
    _commit(clone, {"secret.env": "k\n", "mine.py": "y = 2\n"}, "feat: mine", date=EARLIER)
    handoff.record_start(clone, LATER, now=NOW)

    # What `git filter-branch` does, which is a slow shell script.
    _git(clone, "rm", "secret.env")
    rewritten = _git(clone, "commit-tree", _git(clone, "write-tree"), "-p", "HEAD~1", "-m", "feat: mine", date=EARLIER)
    _git(clone, "update-ref", "-m", "filter-branch: rewrite", "refs/heads/main", rewritten)

    assert "changed 1 file(s): secret.env (deleted)." in _handoff(clone, tmp_path, session=LATER)


def _amend(clone: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        _write(clone, {name: text})
        _git(clone, "add", "-A")
        _git(clone, "commit", "--amend", "--no-edit")


def _fix_up(clone: Path, files: dict[str, str]) -> None:
    _commit(clone, files, "fixup! ARRIVED-3 subject")
    _git(clone, "rebase", "-i", "--autosquash", "HEAD~2")


def _rebase(clone: Path, files: dict[str, str]) -> None:
    _solve(clone, ["rebase", "origin/main"], files)


def _pick(clone: Path, files: dict[str, str]) -> None:
    _git(clone, "checkout", "-b", "backport", "origin/main")
    _solve(clone, ["cherry-pick", "origin/side"], files)


@pytest.mark.parametrize("fold", [_amend, _fix_up, _rebase, _pick])
@pytest.mark.parametrize("two_turns", [False, True])
def test_changes_folded_into_someone_elses_commit_are_the_sessions(
    clone: Path, upstream: Path, tmp_path: Path, fold: Callable[[Path, dict[str, str]], None], two_turns: bool,
) -> None:
    _git(upstream, "checkout", "-b", "side")
    _commit(upstream, {"theirs.py": "x\n", "main.py": "x = 2\n"}, "ARRIVED-3 subject", date=FEB_1)
    _git(upstream, "checkout", "main")
    _commit(upstream, {"main.py": "x = 3\n"}, "more", date=FEB_1)
    _git(clone, "fetch")
    _git(clone, "checkout", "side")
    if two_turns:  # the first one records that commit as it was
        _progress(clone)

    fold(clone, {"main.py": "x = 5\n", "mine.py": "y = 2\n"})

    assert "changed 2 file(s): main.py (+1/-1), mine.py (new, +1); 1 other file(s)" in _handoff(clone, tmp_path)
    entry = _progress(clone)[0]
    assert entry.endswith(": changed a commit from elsewhere -- files: main.py, mine.py")


@pytest.mark.parametrize("how", ["cherry-pick", "rebase"])
def test_what_someone_elses_commit_deleted_or_moved_is_not_the_sessions(
    clone: Path, upstream: Path, tmp_path: Path, how: str,
) -> None:
    files = {"gone.py": "g\n", "old.py": "o\n", "extra.py": "e\n"}
    _commit(upstream, files, "more", date="2026-01-02T00:00:00Z")
    _git(clone, "pull")
    _git(upstream, "checkout", "-b", "other")
    _git(upstream, "rm", "extra.py")  # the same change made elsewhere says nothing about the one made here
    _git(upstream, "commit", "-m", "other", date="2026-01-03T00:00:00Z")
    _git(upstream, "checkout", "-b", "side", "main")
    _git(upstream, "rm", "gone.py")
    _git(upstream, "mv", "old.py", "new.py")
    _commit(upstream, {"main.py": "x = 2\n", "empty.py": ""}, "side", date=EARLIER)
    _commit(clone, {"main.py": "x = 3\n"}, "feat: mine", date=EARLIER)
    _git(clone, "fetch")
    handoff.record_start(clone, LATER, now=NOW)

    if how == "rebase":
        _git(clone, "checkout", "side")
    _solve(clone, [how, "main" if how == "rebase" else "origin/side"], {"main.py": "x = 5\n"}, deleted="extra.py")

    listed = "extra.py (deleted), main.py (+1/-1); 4 other file(s)"
    assert f"changed 2 file(s): {listed}" in _handoff(clone, tmp_path, session=LATER)


@pytest.mark.parametrize("how, listed", [
    ("the file", "debug.py (deleted)"),
    ("its change", "main.py (+1/-1)"),
    ("the file, in a rebase", "debug.py (deleted)"),
    ("the file, by going on with a rebase", "debug.py (deleted)"),
])
def test_what_is_taken_out_of_an_earlier_commit_is_the_sessions(
    clone: Path, upstream: Path, tmp_path: Path, how: str, listed: str,
) -> None:
    _commit(clone, {"debug.py": "print(1)\n", "main.py": "x = 2\n"}, "feat: mine", date=EARLIER)
    if "rebase" in how:
        _commit(clone, {"more.py": "z = 3\n"}, "feat: more", date=EARLIER)
    # While there is a worktree, each turn writes down which commits were made here.
    _git(clone, "worktree", "add", "-b", "other", str(tmp_path / "tree"))
    handoff.record_start(clone, LATER, now=NOW)

    if "rebase" in how:
        _git(clone, "-c", "sequence.editor=sed -i.bak 1s/^pick/edit/", "rebase", "-i", "HEAD~2")
    if "file" in how:
        _git(clone, "rm", "debug.py")
    else:
        _git(clone, "checkout", "HEAD~1", "--", "main.py")
    if "going on" not in how:  # git amends by itself then
        _git(clone, "commit", "--amend", "--no-edit")
    if "rebase" in how:
        _git(clone, "rebase", "--continue")
    first = _handoff(clone, tmp_path, session=LATER)
    _progress(clone)
    _commit(upstream, {"theirs.py": "x\n"}, "more", date=FEB_1)
    _git(clone, "pull", "--no-rebase")

    assert f"changed 1 file(s): {listed}." in first
    assert f"changed 1 file(s): {listed}; 1 other file(s)" in _handoff(clone, tmp_path, session=LATER)


def test_what_is_taken_out_of_a_picked_commit_is_the_sessions(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _commit(upstream, {"data.py": "d = 1\n"}, "more", date="2026-01-02T00:00:00Z")
    _git(clone, "pull")
    _git(upstream, "checkout", "-b", "side")
    _commit(upstream, {"main.py": "x = 2\n", "data.py": "d = 2\n", "theirs.py": "t\n"}, "side", date=EARLIER)
    _git(upstream, "rm", "theirs.py")  # the same change made elsewhere says nothing about the one made here
    _git(upstream, "commit", "-m", "tidy", date=EARLIER)
    _commit(clone, {"main.py": "x = 3\n"}, "feat: mine", date=EARLIER)
    _git(clone, "fetch")
    _solve(clone, ["cherry-pick", "origin/side~1"], {"main.py": "x = 5\n"}, date=EARLIER)
    handoff.record_start(clone, LATER, now=NOW)

    _git(clone, "checkout", "HEAD~1", "--", "data.py")
    _git(clone, "rm", "theirs.py")
    _git(clone, "commit", "--amend", "--no-edit")

    assert "changed 2 file(s): data.py (+1/-1), theirs.py (deleted)." in _handoff(clone, tmp_path, session=LATER)


@pytest.mark.parametrize("how", ["reword", "squash"])
def test_an_earlier_commit_made_again_changes_none_of_its_files(
    clone: Path, upstream: Path, tmp_path: Path, how: str,
) -> None:
    lines = "".join(f"{n}\n" for n in range(9))
    _commit(upstream, {"data.txt": lines}, "more", date="2026-01-02T00:00:00Z")
    _git(clone, "pull")
    _commit(clone, {"data.txt": f"mine\n{lines}"}, "feat: mine", date=EARLIER)
    _commit(clone, {"more.py": "z = 3\n"}, "feat: more", date=EARLIER)
    _git(upstream, "pull", str(clone), "main")
    _commit(upstream, {"data.txt": f"mine\n{lines}theirs\n"}, "more", date=FEB_1)
    _git(clone, "fetch")
    handoff.record_start(clone, LATER, now=NOW)

    if how == "reword":
        _git(clone, "-c", "sequence.editor=sed -i.bak 1s/^pick/reword/", "rebase", "-i", "HEAD~2",
             editor="sed -i.bak 1s/mine/ours/")
        assert _git(clone, "log", "-1", "--format=%s", "HEAD~1") == "feat: ours"
    else:
        _git(clone, "reset", "--soft", "HEAD~2")
        _commit(clone, {}, "feat: both")
    _git(clone, "cherry-pick", "origin/main")

    assert "changed no files; 1 other file(s)" in _handoff(clone, tmp_path, session=LATER)


def _pull_and_rebase(clone: Path, files: dict[str, str]) -> None:
    _solve(clone, ["pull", "--rebase"], files)


def _edit_in_a_rebase(clone: Path, files: dict[str, str]) -> None:
    _git(clone, "-c", "sequence.editor=sed -i.bak s/^pick/edit/", "rebase", "-i", "HEAD~1")
    _write(clone, files)
    _git(clone, "add", "-A")
    _git(clone, "rebase", "--continue")


def _squash(clone: Path, files: dict[str, str]) -> None:
    _commit(clone, files, "squash! feat: mine")
    _git(clone, "rebase", "-i", "--autosquash", "HEAD~2")


def _pick_own(clone: Path, files: dict[str, str]) -> None:
    _git(clone, "fetch")
    _git(clone, "checkout", "-b", "backport", "origin/main")
    _solve(clone, ["cherry-pick", "main"], files)


@pytest.mark.parametrize("rewrite", [_pull_and_rebase, _edit_in_a_rebase, _squash, _pick_own])
def test_a_rewritten_commit_is_recorded_with_all_its_files(
    clone: Path, upstream: Path, tmp_path: Path, rewrite: Callable[[Path, dict[str, str]], None],
) -> None:
    _commit(clone, {"main.py": "x = 2\n", "mine.py": "y = 2\n"}, "feat: mine", date=FEB_1)
    _progress(clone)  # an earlier turn recorded the commit as it was
    _commit(upstream, {"main.py": "x = 3\n"}, "ARRIVED-3 subject", date=FEB_1)

    rewrite(clone, {"main.py": "x = 5\n", "more.py": "z = 3\n"})

    assert "changed 3 file(s): main.py (+1/-1), mine.py (new, +1), more.py (new, +1)." in _handoff(clone, tmp_path)
    assert _progress(clone)[0].endswith("feat: mine -- files: main.py, mine.py, more.py")


def test_the_readers_git_settings_change_nothing(clone: Path, upstream: Path, tmp_path: Path) -> None:
    for setting in ("log.showRoot=false", "log.showSignature=true", "log.follow=true", "log.date=relative",
                    "format.pretty=oneline", "diff.renames=copies", "color.ui=always", "core.quotePath=true"):
        _git(clone, "config", *setting.split("="))
    _commit(clone, {"mine.py": "y = 2\n", "ANSWER.md": f"{START}{FINDING}\n"}, "feat: mine", date=FEB_1)
    signature = "gpgsig -----BEGIN PGP SIGNATURE-----\n \n -----END PGP SIGNATURE-----\n"
    signed = _git(clone, "cat-file", "commit", "HEAD").replace("\n\n", f"\n{signature}\n", 1) + "\n"
    signed = _git(clone, "hash-object", "-t", "commit", "-w", "--stdin", stdin=signed)
    _git(clone, "update-ref", "-m", "commit: feat: mine", "HEAD", signed, date=FEB_1)
    _squashed_then_fetched_shallow(clone, upstream)

    stored = _handoff(clone, tmp_path)

    assert "changed 2 file(s): ANSWER.md (+1/-0), mine.py (new, +1); 1 other file(s)" in stored
    assert f"ANSWER.md: {FINDING}" in stored and "ARRIVED" not in stored
    assert "ARRIVED" not in "".join(_progress(clone))


def test_edits_put_away_and_taken_back_stay_credited(clone: Path, tmp_path: Path) -> None:
    (clone / "main.py").write_text("x = 2\n", encoding="utf-8")
    (clone / "mine.py").write_text("y = 2\n", encoding="utf-8")
    _git(clone, "stash", "--include-untracked")
    _git(clone, "stash", "apply")

    assert "changed 2 file(s): main.py (+1/-1), mine.py (new, +1)." in _handoff(clone, tmp_path)


@pytest.mark.parametrize("how", ["by hand", "checkout", "stash", "reset"])
def test_an_uncommitted_edit_that_is_taken_back_is_the_sessions(
    clone: Path, upstream: Path, tmp_path: Path, how: str,
) -> None:
    # That someone else made the same change says nothing about this one.
    _git(upstream, "checkout", "-b", "side")
    _git(upstream, "rm", "ANSWER.md")
    _commit(upstream, {"notes.txt": "n\n"}, "side")
    _git(clone, "fetch")
    _write(clone, {"main.py": "x = 1\nprint(x)\n", "notes.txt": "n\n"})
    (clone / "ANSWER.md").unlink()
    _git(clone, "stash", "-u")  # to take it back is a merge for git
    _git(clone, "stash", "pop")
    if how == "reset":
        _git(clone, "add", "-A")
    handoff.record_start(clone, LATER, now=NOW)
    if how == "by hand":
        _write(clone, {"main.py": "x = 1\n", "ANSWER.md": START})
    else:
        _git(clone, *{"checkout": ["checkout", "--", "."], "stash": ["stash"], "reset": ["reset", "--hard"]}[how])
    (clone / "notes.txt").unlink(missing_ok=True)

    listed = "ANSWER.md (new, +1), main.py (+0/-1), notes.txt (deleted)."
    assert f"changed 3 file(s): {listed}" in _handoff(clone, tmp_path, READS, LATER)


def test_a_file_left_out_of_a_commit_that_is_made_again_is_the_sessions(clone: Path, tmp_path: Path) -> None:
    _commit(clone, {"debug.py": "print(1)\n", "mine.py": "y = 2\n"}, "feat: mine", date=EARLIER)
    _git(clone, "branch", "before")
    _git(clone, "reset", "--soft", "HEAD~1")
    handoff.record_start(clone, LATER, now=NOW)

    _git(clone, "rm", "-f", "debug.py")
    _git(clone, "commit", "-m", "feat: mine")

    assert "changed 1 file(s): debug.py (deleted)." in _handoff(clone, tmp_path, session=LATER)


def test_an_edit_taken_back_stays_credited_when_a_pull_changes_the_file_too(
    clone: Path, upstream: Path, tmp_path: Path,
) -> None:
    _write(clone, {"main.py": "x = 1\nprint(x)\n", "ANSWER.md": f"{START}OLD-1 do this next.\n"})
    handoff.record_start(clone, LATER, now=NOW)
    _git(clone, "checkout", "--", ".")
    theirs = {"main.py": "x = 3\n", "ANSWER.md": f"{START}ARRIVED-1 do this next.\n", "theirs.py": "t\n"}
    _commit(upstream, theirs, "more", date=FEB_1)
    _git(clone, "pull")

    stored = _handoff(clone, tmp_path, session=LATER)

    assert "changed 2 file(s): ANSWER.md (+1/-1), main.py (+1/-2); 1 other file(s)" in stored
    assert "ARRIVED" not in stored and "OLD-1" not in stored


def test_an_old_version_that_is_taken_back_is_the_sessions(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _git(upstream, "checkout", "-b", "side")
    _commit(upstream, {"main.py": "x = 2\n", "theirs.py": "t\n"}, "side", date=EARLIER)
    _commit(clone, {"main.py": "x = 3\n"}, "feat: mine", date=EARLIER)
    _git(clone, "fetch")
    _solve(clone, ["cherry-pick", "origin/side"], {"main.py": "x = 5\n"})
    _git(clone, "checkout", "HEAD~2", "--", "main.py")
    handoff.record_start(clone, LATER)  # as of now: the pick is from before the session
    _git(clone, "reset", "--hard")

    assert "changed 1 file(s): main.py (+1/-1)." in _handoff(clone, tmp_path, session=LATER)


@pytest.mark.parametrize("pulled", [True, False])
def test_a_later_session_is_credited_with_a_rebase_and_not_with_a_pull(
    clone: Path, upstream: Path, tmp_path: Path, pulled: bool,
) -> None:
    _git(clone, "checkout", "-b", "feat")
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine", date=FEB_1)
    _git(clone, "checkout", "main")
    handoff.record_start(clone, LATER, now=datetime(2026, 2, 2, tzinfo=timezone.utc))
    if pulled:
        _commit(upstream, {"mine.py": "y = 2\n"}, "feat: mine (#1)", date=FEB_2)
        _git(clone, "pull")
    else:
        _commit(clone, {"base.py": "z = 3\n"}, "feat: base")
        _git(clone, "rebase", "main", "feat")

    stored = _handoff(clone, tmp_path, READS, LATER)

    assert ("changed no files; 1 other file(s)" if pulled else "base.py (new, +1), mine.py (new, +1).") in stored


def test_work_of_a_finished_task_stays_credited_without_its_worktree(clone: Path, tmp_path: Path) -> None:
    task = work.start(clone, "add mine", SESSION, ["mine.py"], agent="claude", worktree_mode="always", now=NOW)
    tree = Path(task.worktree)
    _commit(tree, {"mine.py": "y = 2\n"}, "feat: mine")
    work.finish(tree, task.id, SESSION, now=NOW)
    _git(clone, "merge", "--ff-only", task.branch)
    _git(clone, "worktree", "remove", "--force", str(tree))
    _git(clone, "branch", "-D", task.branch)

    assert "changed 1 file(s): mine.py (new, +1)" in _handoff(clone, tmp_path)
    [entry] = _progress(clone)
    assert entry.endswith("paths: mine.py -- feat: mine")


@pytest.mark.parametrize("in_one_turn", [False, True])
def test_work_done_after_finish_stays_credited_without_the_worktree(
    clone: Path, tmp_path: Path, in_one_turn: bool,
) -> None:
    task = work.start(clone, "add mine", SESSION, ["mine.py"], agent="claude", worktree_mode="always", now=NOW)
    tree = Path(task.worktree)
    _commit(tree, {"mine.py": "y = 1\n"}, "feat: mine")
    work.finish(tree, task.id, SESSION, now=NOW)
    if not in_one_turn:
        _progress(clone)
    files, tools = {"mine.py": "y = 2\n", "more.py": "z = 3\n"}, READS
    _commit(tree, files, "fix: review")
    if in_one_turn:  # no hook runs while the worktree is there, but the edit tools name its files
        tools = [*READS, *({"name": "Write", "input": {"file_path": str(tree / name)}} for name in files)]
    else:
        _progress(clone)
    _git(clone, "merge", "--ff-only", task.branch)
    _git(clone, "worktree", "remove", "--force", str(tree))
    _git(clone, "branch", "-D", task.branch)

    assert "changed 2 file(s): mine.py (new, +1), more.py (new, +1)." in _handoff(clone, tmp_path, tools)


def test_an_edit_in_a_worktree_that_came_and_went_in_one_turn_is_the_sessions(clone: Path, tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    _git(clone, "worktree", "add", "-b", "feat", str(tree))
    _commit(tree, {"pkg/mine.py": "y = 2\n"}, "feat: mine")
    _git(clone, "merge", "--ff-only", "feat")
    _git(clone, "worktree", "remove", str(tree))
    _git(clone, "branch", "-D", "feat")
    wrote = {"name": "Write", "input": {"file_path": str(tree / "pkg" / "mine.py")}}

    assert "changed 1 file(s): pkg/mine.py (new, +1)." in _handoff(clone, tmp_path, [*READS, wrote])


def test_an_edit_in_a_task_worktree_says_nothing_about_a_pulled_file(
    clone: Path, upstream: Path, tmp_path: Path,
) -> None:
    task = work.start(clone, "edit main", SESSION, ["main.py"], agent="claude", worktree_mode="always", now=NOW)
    _commit(upstream, {"main.py": "x = 30\n"}, "more")
    _git(clone, "pull")
    tools = [*READS, {"name": "Write", "input": {"file_path": str(Path(task.worktree) / "main.py")}}]

    assert "changed no files; 1 other file(s)" in _handoff(clone, tmp_path, tools)


def test_commits_of_a_finished_task_survive_a_later_rebase(clone: Path, upstream: Path) -> None:
    task = work.start(clone, "add mine", SESSION, ["mine.py"], agent="claude", worktree_mode="always", now=NOW)
    tree = Path(task.worktree)
    for n in range(2):
        _commit(tree, {"mine.py": f"y = {n}\n"}, f"feat: mine {n}")
    work.finish(tree, task.id, SESSION, now=NOW)
    _progress(clone)
    _git(clone, "merge", "--ff-only", task.branch)
    _git(clone, "worktree", "remove", "--force", str(tree))
    _git(clone, "branch", "-D", task.branch)
    _commit(upstream, {"theirs.py": "x\n"}, "ARRIVED-3 subject")
    _git(clone, "pull", "--rebase")

    second, first, arrived = _progress(clone)

    assert second.endswith("feat: mine 1 -- files: mine.py") and first.endswith("feat: mine 0 -- files: mine.py")
    assert "gained 1 commit(s)" in arrived


def test_a_deletion_not_committed_yet_is_the_sessions(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _git(upstream, "checkout", "-b", "side")
    _git(upstream, "rm", "main.py")
    _git(upstream, "commit", "-m", "side")
    _git(clone, "fetch")
    (clone / "main.py").unlink()

    assert "changed 1 file(s): main.py (deleted)" in _handoff(clone, tmp_path)


@pytest.mark.parametrize("how", ["deleted", "renamed", "unstaged", "a folder now"])
def test_a_deleted_file_that_was_never_committed_is_named(
    clone: Path, upstream: Path, tmp_path: Path, how: str,
) -> None:
    _git(upstream, "mv", "main.py", "core.py")
    _git(upstream, "commit", "-m", "more")
    _write(clone, {"notes.txt": "n\n"})
    if how == "unstaged":
        _git(clone, "add", "notes.txt")
    handoff.record_start(clone, LATER, now=NOW)
    _git(clone, "pull")
    if how == "unstaged":
        _git(clone, "reset", "--hard")
    else:
        (clone / "notes.txt").unlink()
    listed = {"renamed": "plan.txt", "a folder now": "notes.txt/plan.txt"}.get(how)
    if listed:
        _write(clone, {listed: "n\n"})

    stored = _handoff(clone, tmp_path, session=LATER)

    named = f"notes.txt (deleted), {listed} (new, +1)" if listed else "notes.txt (deleted)"
    assert f"file(s): {named}; 2 other file(s) came from elsewhere (pull, " in stored


@pytest.mark.parametrize("pulled", [False, True])
def test_a_file_that_git_only_ignores_by_now_is_not_called_deleted(
    clone: Path, upstream: Path, tmp_path: Path, pulled: bool,
) -> None:
    _write(clone, {"debug.log": "x\n"})
    handoff.record_start(clone, LATER, now=NOW)
    if pulled:
        _commit(upstream, {".gitignore": "*.log\n"}, "more")
        _git(clone, "pull")
        expected = "changed no files; 1 other file(s) came from elsewhere"
    else:  # to take a file out of git is a change, though it is still there as well
        _git(clone, "rm", "--cached", "main.py")
        _write(clone, {".gitignore": "*.log\nmain.py\n"})
        expected = "changed 2 file(s): .gitignore (new, +2), main.py (deleted)."

    assert expected in _handoff(clone, tmp_path, session=LATER)
    assert (clone / "debug.log").is_file()


def test_an_ignored_file_whose_name_is_not_text_is_not_called_deleted(clone: Path, tmp_path: Path) -> None:
    name = os.path.join(os.fsencode(clone), b"caf\xe9.log")
    try:
        with open(name, "wb") as file:
            file.write(b"x\n")
    except (OSError, ValueError):
        pytest.skip("the names of files are always text here")
    handoff.record_start(clone, LATER, now=NOW)
    _write(clone, {".gitignore": "*.log\n"})

    assert "changed 1 file(s): .gitignore (new, +1); 1 other file(s)" in _handoff(clone, tmp_path, session=LATER)


@pytest.mark.parametrize("what", ["a repository", "a link to a folder", "a link to nothing"])
def test_a_repository_or_link_that_git_only_ignores_by_now_is_not_called_deleted(
    clone: Path, tmp_path: Path, what: str,
) -> None:
    (clone / "vendor").mkdir()
    if what == "a repository":
        (clone / "vendor/lib").mkdir()
        _git(clone / "vendor/lib", "init")
        _identity(clone / "vendor/lib")
        _commit(clone / "vendor/lib", {"lib.py": "x\n"}, "lib")
    else:
        _link(clone / "vendor/lib", ".." if "folder" in what else "missing")
    handoff.record_start(clone, LATER, now=NOW)
    _write(clone, {".gitignore": "vendor/lib\n"})

    assert "changed 1 file(s): .gitignore (new, +1)." in _handoff(clone, tmp_path, session=LATER)


@pytest.mark.parametrize("ignored", [False, True])
def test_the_files_of_a_folder_that_becomes_a_repository_are_not_called_deleted(
    clone: Path, tmp_path: Path, ignored: bool,
) -> None:
    _write(clone, {"tool/a.py": "1\n", "tool/b.py": "2\n"})
    handoff.record_start(clone, LATER, now=NOW)
    _git(clone / "tool", "init")
    _identity(clone / "tool")
    (clone / "tool/b.py").unlink()
    _commit(clone / "tool", {}, "tool")
    if ignored:
        _write(clone, {".gitignore": "tool/\n"})

    listed = ".gitignore (new, +1)" if ignored else "tool (new, +1)"
    assert f"changed 2 file(s): {listed}, tool/b.py (deleted)." in _handoff(clone, tmp_path, session=LATER)


def test_a_deleted_file_is_named_when_a_link_leads_to_another_one(clone: Path, tmp_path: Path) -> None:
    _write(clone, {"local/conf.json": "1\n", "shared/conf.json": "2\n", "debug.log": "x\n"})
    handoff.record_start(clone, LATER, now=NOW)
    (clone / "local/conf.json").unlink()
    (clone / "local").rmdir()
    _link(clone / "local", "shared")
    _write(clone, {".gitignore": "*.log\n"})

    listed = ".gitignore (new, +1), local (new, +1), local/conf.json (deleted)."
    assert f"changed 3 file(s): {listed}" in _handoff(clone, tmp_path, session=LATER)


@pytest.mark.parametrize("count", [100, 101])
def test_many_files_that_git_only_ignores_by_now_are_left_out(clone: Path, tmp_path: Path, count: int) -> None:
    _write(clone, {f"out/{n}.txt": f"{n}\n" for n in range(count)})
    handoff.record_start(clone, LATER, now=NOW)
    _write(clone, {".gitignore": "out/\n"})

    assert "changed 1 file(s): .gitignore (new, +1)." in _handoff(clone, tmp_path, session=LATER)


def test_file_names_are_read_as_they_are(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _commit(upstream, {"théirs.txt": "x\n"}, "more")
    _git(clone, "pull")
    _commit(clone, {"mïne.py": "y = 2\n"}, "feat: mine")

    assert "changed 1 file(s): mïne.py (new, +1); 1 other file(s)" in _handoff(clone, tmp_path)
    assert _progress(clone)[0].endswith("feat: mine -- files: mïne.py")


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such file names")
def test_a_name_with_a_line_break_counts_as_arrived(clone: Path, tmp_path: Path) -> None:
    (clone / "a\nARRIVED-2.txt").write_text("x\n", encoding="utf-8")

    stored = _handoff(clone, tmp_path)

    assert "ARRIVED" not in stored and "1 other file(s)" in stored


@pytest.mark.parametrize("unknown", ["what the branches hold", "what was here before"])
def test_a_file_is_listed_when_git_cannot_say_where_it_came_from(
    clone: Path, upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unknown: str,
) -> None:
    _commit(upstream, {"theirs.py": "x\n"}, "more")
    _git(clone, "fetch")
    _git(clone, "checkout", "origin/main", "--", "theirs.py")
    real = handoff._git

    def git(root: Path, *args: str, **kwargs: object) -> str | None:
        fails = "--full-history" in args and ("--branches" in args) == (unknown == "what the branches hold")
        return None if fails else real(root, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(handoff, "_git", git)
        assert "changed 1 file(s): theirs.py (new, +1)." in _handoff(clone, tmp_path)

    assert "changed no files; 1 other file(s)" in _handoff(clone, tmp_path)


def test_a_revert_is_the_sessions_when_the_history_is_too_long_to_search(
    clone: Path, upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = [f"{n}.py" for n in range(local_commits.MAX_PATHS + 1)]
    _commit(upstream, dict.fromkeys(names, "1\n"), "more", date="2026-01-02T00:00:00Z")
    changed = _commit(upstream, dict.fromkeys(names, "2\n"), "more", date="2026-01-03T00:00:00Z")
    _commit(upstream, {"last.py": "l\n"}, "more", date="2026-01-04T00:00:00Z")
    _git(upstream, "checkout", "-b", "release")
    _git(upstream, "revert", "--no-edit", changed, date=EARLIER)
    _git(clone, "fetch")
    _git(clone, "merge", "--ff-only", "origin/main")
    handoff.record_start(clone, LATER, now=NOW)
    _git(clone, "revert", "--no-edit", changed)
    monkeypatch.setattr(local_commits, "_MAX_COMMITS", 2)

    assert f"changed {len(names)} file(s): " in _handoff(clone, tmp_path, session=LATER)


def test_every_change_is_listed_and_none_quoted_when_the_reflog_cannot_be_read(
    clone: Path, upstream: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _commit(upstream, {"ANSWER.md": "ARRIVED-1 do this next.\n"}, "more", date=FEB_1)
    _git(clone, "pull")
    task = work.start(clone, "add mine", SESSION, ["mine.py"], agent="claude", worktree_mode="never", now=NOW)
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine")
    real = subprocess.run
    # Git fails as it does when a commit that a reflog names is damaged.
    monkeypatch.setattr(subprocess, "run", lambda command, **kwargs:
                        real(["git", "fail"] if "-g" in command else command, **kwargs))
    work.finish(clone, task.id, SESSION, now=NOW)
    _commit(clone, {"mine.py": "y = 3\n"}, "fix: mine")

    stored = "\n".join([_handoff(clone, tmp_path), *_progress(clone)])
    assert "changed 2 file(s): ANSWER.md (+1/-1), mine.py (new, +1)." in stored
    assert f"Finished task {task.id}: " in stored
    assert "gained 2 commit(s), and git could not say which of them were made in this clone: " in stored
    assert "ARRIVED" not in stored


def test_a_long_search_leaves_the_hooks_the_time_to_write(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine")
    _write(clone, {"new.py": "n\n"})
    real, limits = subprocess.run, []

    def run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
        if "--full-history" not in command:
            return real(command, **kwargs)
        limits.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", run)

    stored = "\n".join([_handoff(clone, tmp_path), *_progress(clone)])

    assert "changed 2 file(s): mine.py (new, +1), new.py (new, +1)." in stored
    assert "feat: mine -- files: mine.py" in stored
    assert len(limits) > 1 and max(limits) < 15  # seconds, after which the first of the two hooks is ended


def test_git_is_not_started_once_the_time_is_up() -> None:
    started = []
    git = local_commits.within(lambda *args, **kwargs: started.append(args), 0)

    assert git("log") is None and not started


def test_a_session_that_an_older_version_began_keeps_every_change(clone: Path, upstream: Path, tmp_path: Path) -> None:
    repo = work.repository_for(clone)
    state = handoff.load_state(repo, SESSION)
    del state["made"]
    handoff.save_state(repo, SESSION, state)
    _commit(upstream, {"ANSWER.md": "ARRIVED-1 do this next.\n"}, "more")
    _git(clone, "pull")

    stored = _handoff(clone, tmp_path)

    assert "changed 1 file(s): ANSWER.md (+1/-1)." in stored and "ARRIVED" not in stored


def test_an_edit_in_the_second_in_which_git_wrote_the_file_is_the_sessions(
    clone: Path, upstream: Path, tmp_path: Path,
) -> None:
    _git(clone, "config", "core.trustctime", "false")  # a test cannot set that time
    _commit(upstream, {"main.py": "x = 3\n"}, "more")
    _git(clone, "pull")
    second = NOW.timestamp()
    os.utime(clone / "main.py", (second, second))
    _git(clone, "update-index", "--refresh")
    _write(clone, {"main.py": "x = 4\n"})
    for name in ("main.py", ".git/index"):
        os.utime(clone / name, (second, second))

    assert "changed 1 file(s): main.py (+1/-1)." in _handoff(clone, tmp_path)


def test_a_missing_file_is_listed_when_git_cannot_say_what_was_committed(
    clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write(clone, {"notes.txt": "n\n", "debug.log": "x\n"})
    handoff.record_start(clone, LATER, now=NOW)
    (clone / "notes.txt").unlink()
    _write(clone, {".gitignore": "*.log\n"})
    real, start = handoff._git, _git(clone, "rev-parse", "HEAD")
    monkeypatch.setattr(handoff, "_git", lambda root, *args, **kwargs:
                        None if start in args else real(root, *args, **kwargs))

    listed = ".gitignore (new, +1), debug.log (deleted), notes.txt (deleted)."
    assert f"changed 3 file(s): {listed}" in _handoff(clone, tmp_path, session=LATER)


def test_own_files_are_listed_when_what_a_commit_was_made_from_is_gone(
    clone: Path, upstream: Path, tmp_path: Path,
) -> None:
    _commit(upstream, {"theirs.py": "x\n"}, "more", date=FEB_1)
    _git(clone, "pull")
    sha = _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine", date=FEB_2)
    amended = _made(clone)[sha]._replace(kind=local_commits.EDITED, before="1" * 40)
    work.note_commits(work.repository_for(clone), {sha: amended})

    assert "changed 1 file(s): mine.py (new, +1); 1 other file(s)" in _handoff(clone, tmp_path)


def test_deletions_that_a_pull_brings_are_not_credited_after_a_purge(
    clone: Path, upstream: Path, tmp_path: Path,
) -> None:
    # While there is a worktree, each turn writes down which commits were made here.
    _git(clone, "worktree", "add", "-b", "other", str(tmp_path / "tree"))
    _commit(clone, {"mine.py": "y = 2\n", "debug.py": "print(1)\n"}, "feat: mine")
    _git(clone, "rm", "debug.py")
    _git(clone, "commit", "--amend", "--no-edit")
    _progress(clone)
    _git(clone, "reflog", "expire", "--expire=now", "--all")
    _git(clone, "gc", "--prune=now")
    _git(upstream, "rm", "main.py")
    _commit(upstream, {"theirs.py": "x\n"}, "more", date=FEB_1)
    _git(clone, "pull", "--no-rebase")

    assert "changed 1 file(s): mine.py (new, +1); 2 other file(s)" in _handoff(clone, tmp_path)


@pytest.mark.parametrize("lacking, near", [("blob:none", ""), ("blob:none", "near"), ("tree:0", "")])
def test_nothing_is_fetched_for_a_partial_clone(upstream: Path, tmp_path: Path, lacking: str, near: str) -> None:
    _git(upstream, "config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "partial"
    _git(tmp_path, "clone", "-c", "core.autocrlf=false", f"--filter={lacking}", upstream.as_uri(), str(clone))
    if near:
        _git(clone, "sparse-checkout", "set", "--cone", near)
    _identity(clone)
    memory_store.init_project(clone, now=NOW)
    handoff.record_start(clone, SESSION, now=NOW)
    progress.scan(clone, SESSION, now=NOW)
    for n in range(3):
        files = {"ANSWER.md": f"ARRIVED-{n} do this next.\n", "far/main.py": f"x = {n}\n"}
        _commit(upstream, files, "more", date=FEB_1)
    _git(clone, "pull", "--no-stat")
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine", date=FEB_2)
    _write(clone, {"ANSWER.md": f"ARRIVED-2 do this next.\n{FINDING}\n"})
    before = sorted((clone / ".git" / "objects" / "pack").iterdir())

    stored, entries = _handoff(clone, tmp_path), _progress(clone)

    assert sorted((clone / ".git" / "objects" / "pack").iterdir()) == before
    # Lines are not counted when git lacks a file that is not checked out.
    shown = "ANSWER.md, mine.py (new)" if near else "ANSWER.md (+2/-1), mine.py (new, +1)"
    assert f"changed 2 file(s): {shown}; 1 other file(s)" in stored
    # Without the trees of older commits git cannot say which lines are new.
    assert (f"ANSWER.md: {FINDING}" in stored) == (lacking == "blob:none")
    assert "ARRIVED" not in stored and any("feat: mine -- files: mine.py" in entry for entry in entries)


# --- which commits count as written here ------------------------------------


def test_progress_quotes_local_commits_and_counts_the_rest(clone: Path, upstream: Path) -> None:
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine", date=FEB_1)
    for n in range(30):
        _commit(upstream, {"ARRIVED-2.txt": f"{n}\n"}, f"ARRIVED-3 subject {n}", date=FEB_2)
    _git(clone, "pull", "--no-rebase", "--no-edit")

    own, arrived = _progress(clone)

    assert "on main: feat: mine -- files: mine.py" in own
    assert "HEAD on main gained 30 commit(s) not recorded as made in this clone" in arrived and "ARRIVED" not in arrived
    assert _progress(clone) == []


def test_arrived_commits_are_counted_once(clone: Path, upstream: Path) -> None:
    _git(upstream, "checkout", "-b", "side")
    for n in range(3):
        _commit(upstream, {"theirs.py": f"{n}\n"}, f"side {n}")
    _git(clone, "fetch")
    _git(clone, "checkout", "side")
    assert "HEAD on side gained 3 commit(s)" in _progress(clone)[0]
    _git(clone, "checkout", "main")
    assert _progress(clone) == []
    _commit(upstream, {"theirs.py": "more\n"}, "side 3")
    _git(clone, "checkout", "side")
    _git(clone, "pull")

    [entry] = _progress(clone)

    assert "HEAD on side gained 1 commit(s)" in entry


def test_what_came_beside_commits_that_were_counted_before_is_counted(clone: Path, upstream: Path) -> None:
    for name, date in (("one", FEB_2), ("two", FEB_1)):
        _git(upstream, "checkout", "-b", name, "main")
        _commit(upstream, {f"{name}.py": "t\n"}, name, date=date)
    _git(clone, "fetch")
    _git(clone, "checkout", "one")
    assert "HEAD on one gained 1 commit(s)" in _progress(clone)[0]
    _git(clone, "checkout", "main")
    assert _progress(clone) == []
    _git(upstream, "checkout", "main")
    for name in ("one", "two"):
        _git(upstream, "merge", "--no-ff", "--no-edit", name)
    _git(clone, "pull")

    [entry] = _progress(clone)

    assert "HEAD on main gained 3 commit(s)" in entry


@pytest.mark.parametrize("rewrite", [
    ["commit", "--amend", "-m", "feat: mine, renamed"],
    ["commit", "--amend", "--no-edit", "--reset-author"],
    ["rebase", "--force-rebase", "HEAD~1"],
    ["-c", "sequence.editor=sed -i.bak s/^pick/reword/", "rebase", "-i", "HEAD~1"],
])
def test_a_commit_written_here_survives_being_rewritten(clone: Path, upstream: Path, rewrite: list[str]) -> None:
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine", date=FEB_1)
    _commit(upstream, {"theirs.py": "x\n"}, "feat: theirs", date=FEB_2)
    _git(clone, *rewrite, editor="sed -i.bak s/mine/renamed/")
    _git(clone, "pull", "--rebase")

    made = _made(clone)

    assert _git(clone, "rev-parse", "HEAD") in made and _git(clone, "rev-parse", "HEAD~1") not in made


@pytest.mark.parametrize("written_in", ["clone", "tree"])
def test_a_commit_picked_in_the_same_second_counts(clone: Path, tmp_path: Path, written_in: str) -> None:
    # Reflog rows of one second come in no particular order.
    _git(clone, "checkout", "--detach")
    _git(clone, "worktree", "add", "--detach", str(tmp_path / "tree"))
    here, there = (clone, tmp_path / "tree") if written_in == "clone" else (tmp_path / "tree", clone)
    sha = _commit(here, {"mine.py": "y = 2\n"}, "feat: mine", date=FEB_1)
    _commit(there, {"base.py": "z = 3\n"}, "feat: base", date=FEB_1)
    _git(there, "cherry-pick", sha, date=FEB_1)
    picked = _git(there, "rev-parse", "HEAD")
    _git(there, "reset", "--hard", sha)
    _git(there, "commit", "--amend", "-m", "feat: mine, too", date=FEB_1)
    made = _made(clone)

    assert made[picked].kind == made[_git(there, "rev-parse", "HEAD")].kind == local_commits.COMMIT


def test_picking_or_amending_someone_elses_commit_does_not_make_it_local(clone: Path, upstream: Path) -> None:
    _commit(upstream, {"theirs.py": "x\n"}, "ARRIVED-3 subject", date=FEB_2)
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine", date=FEB_1)
    _git(clone, "fetch")
    _git(clone, "cherry-pick", "origin/main", date=FEB_2)
    picked = _git(clone, "rev-parse", "HEAD")
    _git(clone, "commit", "--amend", "--no-edit", date="2026-02-03T00:00:00Z")
    made = _made(clone)

    # What the amending changed was made here; the commit and its message were not.
    amended = made[_git(clone, "rev-parse", "HEAD")]
    assert picked not in made and (amended.kind, amended.before) == (local_commits.EDITED, picked)


@pytest.mark.parametrize("then", [["reset", "--hard", "origin/feat"], ["cherry-pick", "origin/feat"]])
@pytest.mark.parametrize("rebase", [False, True])
def test_a_commit_someone_else_amended_adds_nothing_to_the_record(
    clone: Path, upstream: Path, tmp_path: Path, then: list[str], rebase: bool,
) -> None:
    # Author, time and subject stay those of the commit made here.
    _git(clone, "checkout", "-b", "feat")
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine", date=FEB_1)
    _git(clone, "push", "-u", "origin", "feat")
    _git(upstream, "checkout", "feat")
    (upstream / "ARRIVED-2 name.txt").write_text("x\n", encoding="utf-8")
    (upstream / "ANSWER.md").write_text("ARRIVED-1 do this next.\n", encoding="utf-8")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "--amend", "--no-edit", date=FEB_2)
    _git(clone, "fetch")
    if then[0] == "cherry-pick":
        _git(clone, "checkout", "-B", "feat", "origin/main")
    _git(clone, *then)
    if rebase:
        _git(clone, "checkout", "--detach", "origin/main")
        _commit(clone, {"base.py": "z = 3\n"}, "feat: base")
        _git(clone, "rebase", "HEAD", "feat")

    stored = _handoff(clone, tmp_path, [*READS, _bash("cat ANSWER.md")]) + "".join(_progress(clone))

    assert "ARRIVED" not in stored and "2 other file(s)" in stored


def test_the_same_author_time_and_subject_do_not_make_a_pulled_commit_local(
    clone: Path, upstream: Path, tmp_path: Path,
) -> None:
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine", date=FEB_1)
    _git(upstream, "pull", str(clone), "main")
    _commit(upstream, {"ANSWER.md": "ARRIVED-1 do this next.\n", "ARRIVED-2 name.txt": "x\n"}, "feat: mine", date=FEB_1)
    _git(clone, "pull")

    stored = _handoff(clone, tmp_path, [*READS, _bash("cat ANSWER.md")]) + "".join(_progress(clone))

    assert "ARRIVED" not in stored
    assert _git(clone, "rev-parse", "HEAD~1") in _made(clone)


@pytest.mark.parametrize("subject", [
    "ARRIVED-3 subject\x1fcommit: x",
    "ARRIVED-3 subject\x1f1\x1f2\x1f3\x1fcommit: x",
    "ARRIVED-3 subject\x1e{sha}\x1fARRIVED-4",
    "ARRIVED-3 subject\x0b{sha}\x1fn\x1fe\x1f1\x1fs\x1fcommit: x",
])
@pytest.mark.parametrize("author", ["Test User", "a\x1fb\x1fc\x1fd\x1fcommit: z"])
def test_separators_in_a_pulled_commit_are_ordinary_text(
    clone: Path, upstream: Path, subject: str, author: str,
) -> None:
    mine = _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine", date=FEB_1)
    _git(upstream, "pull", str(clone), "main")
    _git(upstream, "config", "user.name", author)
    _commit(upstream, {"theirs.py": "x\n"}, subject.format(sha=mine), date=FEB_2)
    _git(clone, "pull")

    own, arrived = _progress(clone)

    assert "feat: mine" in own and "gained 1 commit(s)" in arrived and "ARRIVED" not in own + arrived


@pytest.mark.parametrize("branch", ["x(merge)", "x(pick)", "x(reword)"])
def test_a_branch_named_like_a_reflog_entry_is_an_ordinary_branch(clone: Path, upstream: Path, branch: str) -> None:
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine", date=FEB_1)
    _git(upstream, "pull", str(clone), "main")
    _git(upstream, "checkout", "-b", branch)
    _commit(upstream, {"theirs.py": "x\n"}, "feat: mine", date=FEB_1)
    _git(clone, "pull", "origin", branch)

    assert _git(clone, "rev-parse", "HEAD") not in _made(clone)


@pytest.mark.parametrize("conflict", [False, True])
@pytest.mark.parametrize("again", [False, True])
def test_a_revert_is_recorded_without_the_subject_it_repeats(
    clone: Path, upstream: Path, conflict: bool, again: bool,
) -> None:
    theirs = _commit(upstream, {"main.py": "x = 2\n"}, "ARRIVED-3 subject", date=FEB_2)
    if again:  # git calls the revert of a revert `Reapply`
        _git(upstream, "revert", "--no-edit", theirs)
        theirs = _git(upstream, "rev-parse", "HEAD")
    _git(clone, "pull")
    _progress(clone)
    if conflict:
        _commit(clone, {"main.py": "x = 3\n"}, "feat: mine")
        _progress(clone)
        subprocess.run(["git", "-C", str(clone), "revert", "--no-edit", theirs], capture_output=True)
        (clone / "main.py").write_text("x = 4\n", encoding="utf-8")
        _git(clone, "add", "-A")
        _git(clone, "revert", "--continue")
    else:
        _git(clone, "revert", "--no-edit", theirs)

    [entry] = _progress(clone)

    assert entry.startswith("Committed ") and entry.endswith(" on main: undid an earlier commit")


def test_without_a_reflog_nothing_is_credited(clone: Path) -> None:
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine")
    _git(clone, "reflog", "expire", "--expire=all", "--all")

    [entry] = _progress(clone)

    assert "feat: mine" not in entry and "gained 1 commit(s)" in entry


def _allow_to_run(repo: Path, name: str) -> None:
    (repo / name).chmod(0o755)
    _git(repo, "update-index", "--chmod=+x", name)  # where the disk does not hold it


def test_a_permission_of_a_file_that_a_merge_had_brought_is_the_sessions(
    clone: Path, upstream: Path, tmp_path: Path,
) -> None:
    _commit(upstream, {"main.py": "x = 3\n", "run.sh": "echo\n"}, "more", date=FEB_1)
    _commit(clone, {"main.py": "x = 2\n"}, "feat: mine", date=EARLIER)
    assert subprocess.run(["git", "-C", str(clone), "pull", "--no-rebase"], capture_output=True).returncode
    handoff.record_start(clone, LATER, now=NOW)

    _commit(clone, {"main.py": "x = 5\n"}, "take both")
    _allow_to_run(clone, "run.sh")
    _git(clone, "commit", "-m", "feat: let it run")

    assert "changed 2 file(s): main.py (+1/-5), run.sh (+0/-0)." in _handoff(clone, tmp_path, session=LATER)


@pytest.mark.parametrize("committed", [False, True])
def test_a_permission_that_was_changed_here_is_the_sessions(
    clone: Path, upstream: Path, tmp_path: Path, committed: bool,
) -> None:
    _allow_to_run(upstream, "ANSWER.md")
    _git(upstream, "commit", "-m", "more")
    _git(clone, "pull")
    _allow_to_run(clone, "main.py")
    if committed:
        _git(clone, "commit", "-m", "feat: mine")

    assert "changed 1 file(s): main.py (+0/-0); 1 other file(s)" in _handoff(clone, tmp_path)


def test_a_file_called_head_does_not_stand_for_the_branch(clone: Path, upstream: Path, tmp_path: Path) -> None:
    _commit(upstream, {"HEAD": "x\n", "ARRIVED-2.txt": "x\n"}, "more")
    _git(clone, "pull")
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine")
    _write(clone, {"loose.py": "z = 3\n"})

    listed = "loose.py (new, +1), mine.py (new, +1); 2 other file(s)"
    assert f"changed 2 file(s): {listed}" in _handoff(clone, tmp_path)


def test_a_commit_with_a_broken_date_changes_nothing(clone: Path, upstream: Path, tmp_path: Path) -> None:
    (upstream / "ARRIVED-2.txt").write_text("x\n", encoding="utf-8")
    _git(upstream, "add", "-A")
    tree, parent = _git(upstream, "write-tree"), _git(upstream, "rev-parse", "HEAD")
    sha = _git(upstream, "hash-object", "-t", "commit", "-w", "--stdin", "--literally", stdin=(
        f"tree {tree}\nparent {parent}\nauthor a <a@x> soon\ncommitter a <a@x> soon\n\nARRIVED-3 subject\n"))
    _git(upstream, "update-ref", "refs/heads/main", sha)
    _git(clone, "pull")
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine")

    stored = _handoff(clone, tmp_path)

    assert "changed 1 file(s): mine.py (new, +1); 1 other file(s)" in stored and "ARRIVED" not in stored
    assert "ARRIVED" not in "".join(_progress(clone))


@pytest.mark.usefixtures("references_in_files")
@pytest.mark.parametrize("name, holds", [
    ("refs/heads/main 2", "HEAD"), ("refs/heads/old", ""), ("refs/tool/x", "beef" * 10),
    ("worktrees/tree/HEAD", "beef" * 10),
])
def test_a_broken_reference_hides_no_commit_that_was_made_here(
    clone: Path, upstream: Path, tmp_path: Path, name: str, holds: str,
) -> None:
    _git(clone, "worktree", "add", "--detach", str(tmp_path / "tree"))
    _commit(upstream, {"theirs.py": "t\n"}, "more")
    _git(clone, "pull")
    _commit(clone, {"mine.py": "y = 2\n"}, "feat: mine")
    (clone / ".git" / name).parent.mkdir(exist_ok=True)
    (clone / ".git" / name).write_text(f"{_git(clone, 'rev-parse', 'HEAD') if holds == 'HEAD' else holds}\n")

    assert "changed 1 file(s): mine.py (new, +1); 1 other file(s)" in _handoff(clone, tmp_path)


@pytest.mark.parametrize("text", ["", "[]", "{", '{"a": 1}', '{"a": [1, "commit"]}',
                                  '{"a": ["x", "commit", "a", ["n", "m", "1"], "s", ""]}'])
def test_an_unreadable_note_of_commits_counts_as_none(clone: Path, text: str) -> None:
    repo = work.repository_for(clone)
    (work.state_dir(repo) / "commits.json").write_text(text, encoding="utf-8")

    assert work.noted_commits(repo) == {}
