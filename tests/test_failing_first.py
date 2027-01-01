"""`ci/failing_first.py`: a change comes with a test that fails without it."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ci" / "failing_first.py"
OLD_CODE = "def double(n):\n    return n + 2\n"
NEW_CODE = "def double(n):\n    return n * 2\n"
PASSES_ON_BOTH = "from code_here import double\n\n\ndef test_two():\n    assert double(2) == 4\n"
FAILS_ON_OLD = PASSES_ON_BOTH + "\n\ndef test_three():\n    assert double(3) == 6\n"

pytestmark = pytest.mark.skipif(not (ROOT / ".git").exists(), reason="only a checkout has the scripts of the CI")


def _git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    done = subprocess.run(["git", "-C", str(repo), *identity, *args], check=True, capture_output=True, text=True)
    return done.stdout


def _commit(repo: Path, files: dict[str, str], message: str = "change") -> None:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, {"code_here.py": OLD_CODE, "tests/test_old.py": PASSES_ON_BOTH, "README.md": "one\n"})
    return repo


def _check(repo: Path, *args: str) -> tuple[int, str]:
    done = subprocess.run([sys.executable, str(SCRIPT), *args], cwd=repo, capture_output=True, text=True, timeout=300)
    assert done.stderr == ""
    return done.returncode, done.stdout


def test_a_test_that_fails_without_the_change_is_named(repo: Path) -> None:
    _commit(repo, {"code_here.py": NEW_CODE, "tests/test_old.py": FAILS_ON_OLD})
    assert _check(repo) == (0, "1 of 2 tests fail without the change:\n  tests/test_old.py::test_three\n")


def test_a_test_that_also_passes_without_the_change_is_not_enough(repo: Path) -> None:
    _commit(repo, {"code_here.py": NEW_CODE, "tests/test_new.py": PASSES_ON_BOTH})
    code, said = _check(repo)
    assert code == 1
    assert said.startswith("No test fails without the change: 1 pass on the new code.")


def test_a_test_that_is_skipped_with_the_change_is_not_enough(repo: Path) -> None:
    skipped = FAILS_ON_OLD + "\n\ndef test_four():\n    double(4) == 8 and pytest.skip()\n    assert double(4) == 8\n"
    skipped = "import pytest\n" + skipped.replace("double(3) == 6", "double(3) > 4")
    _commit(repo, {"code_here.py": NEW_CODE.replace("n * 2", "n * 2 if n else 0"), "tests/test_old.py": skipped})
    code, said = _check(repo)
    assert code == 1
    assert said.startswith("No test fails without the change: 2 pass on the new code.")


def test_changed_code_without_a_changed_test_is_refused(repo: Path) -> None:
    _commit(repo, {"code_here.py": NEW_CODE})
    code, said = _check(repo)
    assert code == 1
    assert "no test file was added or changed" in said
    assert "`No-failing-test: <reason>`" in said


def test_removed_code_counts_as_changed(repo: Path) -> None:
    (repo / "code_here.py").unlink()
    _commit(repo, {})
    assert _check(repo)[0] == 1


def test_a_change_without_code_needs_no_test(repo: Path) -> None:
    _commit(repo, {"README.md": "two\n", "tests/test_new.py": PASSES_ON_BOTH})
    assert _check(repo) == (0, "No code changed, so no failing test is needed.\n")


def test_a_reason_in_any_commit_of_the_change_is_taken(repo: Path) -> None:
    _git(repo, "switch", "-q", "-c", "topic")
    _commit(repo, {"code_here.py": NEW_CODE}, "refactor: tidy\n\nNo-failing-test: behavior stays the same")
    _commit(repo, {"README.md": "two\n"})
    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "topic")
    assert _check(repo) == (0, "No failing test, and the commit message says why: behavior stays the same\n")


@pytest.mark.parametrize("message", ["change\n\nNo-failing-test:", "No-failing-test: in the subject", "change"])
def test_a_reason_has_to_be_given_at_the_end_of_the_message(repo: Path, message: str) -> None:
    _commit(repo, {"code_here.py": NEW_CODE}, message)
    assert _check(repo)[0] == 1


def test_a_reason_is_printed_without_control_characters(repo: Path) -> None:
    _commit(repo, {"code_here.py": NEW_CODE}, "tidy\n\nNo-failing-test: one\x1b[2K\ttwo \u00e9")
    said = "No failing test, and the commit message says why: one\\x1b[2K\\ttwo \\xe9\n"
    assert _check(repo) == (0, said)


def test_a_reason_of_an_earlier_change_does_not_count(repo: Path) -> None:
    _commit(repo, {"README.md": "two\n"}, "docs\n\nNo-failing-test: only words")
    _commit(repo, {"code_here.py": NEW_CODE})
    assert _check(repo)[0] == 1


def test_a_test_file_for_a_new_module_is_told_apart(repo: Path) -> None:
    test = "import fresh\n\n\ndef test_it():\n    assert fresh.ONE == 1\n"
    _commit(repo, {"fresh.py": "ONE = 1\n", "tests/test_fresh.py": test})
    code, said = _check(repo)
    assert code == 0
    assert said == (
        "These test files need the new code to load, so no single test was seen failing:\n  tests/test_fresh.py\n"
    )


def test_a_file_that_cannot_load_does_not_hide_a_failing_test(repo: Path) -> None:
    fresh = "import fresh\n\n\ndef test_it():\n    assert fresh.ONE == 1\n"
    changed = {"code_here.py": NEW_CODE, "tests/test_old.py": FAILS_ON_OLD}
    _commit(repo, {**changed, "fresh.py": "ONE = 1\n", "tests/test_fresh.py": fresh})
    assert _check(repo) == (0, "1 of 3 tests fail without the change:\n  tests/test_old.py::test_three\n")


@pytest.mark.parametrize("text", [FAILS_ON_OLD.replace("== 6", "== 7"), "import missing_module\n"])
def test_a_test_has_to_pass_with_the_change(repo: Path, text: str) -> None:
    _commit(repo, {"code_here.py": NEW_CODE, "tests/test_old.py": text})
    code, said = _check(repo)
    assert code == 1
    assert said.startswith("These do not pass on the new code:\n  tests/test_old.py")


def test_a_helper_that_the_new_test_needs_is_there_for_the_old_code(repo: Path) -> None:
    helped = "from helper import SIX\n" + FAILS_ON_OLD.replace("== 6", "== SIX")
    _commit(repo, {"code_here.py": NEW_CODE, "tests/helper.py": "SIX = 6\n", "tests/test_old.py": helped})
    assert _check(repo) == (0, "1 of 2 tests fail without the change:\n  tests/test_old.py::test_three\n")


def test_a_file_that_left_the_tests_folder_is_not_there_for_the_old_code(repo: Path) -> None:
    broken = "import pytest\n\n\n@pytest.fixture(autouse=True)\ndef broken():\n    raise ValueError\n"
    _commit(repo, {"tests/conftest.py": broken})
    (repo / "tests" / "conftest.py").unlink()
    _commit(repo, {"code_here.py": NEW_CODE, "tests/test_new.py": PASSES_ON_BOTH})
    assert _check(repo)[0] == 1


def test_a_test_that_replaces_what_writing_needs_is_still_counted(repo: Path) -> None:
    test = FAILS_ON_OLD.replace("def test_three():", "def test_three(monkeypatch):\n    _replace(monkeypatch)")
    replace = (
        "import os\n\n\ndef _replace(monkeypatch):\n    monkeypatch.setattr('builtins.open', None)\n"
        "    for name in list(os.environ):\n        monkeypatch.delenv(name)\n\n\n"
    )
    _commit(repo, {"code_here.py": NEW_CODE, "tests/test_old.py": replace + test})
    assert _check(repo) == (0, "1 of 2 tests fail without the change:\n  tests/test_old.py::test_three\n")


def test_a_program_that_a_test_starts_gets_the_same_code(repo: Path) -> None:
    started = (
        "import subprocess\nimport sys\n\n\ndef test_three(tmp_path):\n"
        "    ask = 'from code_here import double; print(double(3))'\n"
        "    run = subprocess.run([sys.executable, '-c', ask], cwd=tmp_path, capture_output=True, text=True)\n"
        "    assert run.stdout.strip() == '6', run.stderr\n"
    )
    _commit(repo, {"code_here.py": NEW_CODE, "tests/test_new.py": started})
    assert _check(repo) == (0, "1 of 1 tests fail without the change:\n  tests/test_new.py::test_three\n")


def test_the_checkout_stays_as_it_is(repo: Path) -> None:
    _commit(repo, {"code_here.py": NEW_CODE, "tests/test_old.py": FAILS_ON_OLD})
    before = _git(repo, "rev-parse", "HEAD")
    _check(repo)
    assert _git(repo, "status", "--porcelain") == ""
    assert _git(repo, "rev-parse", "HEAD") == before
    assert len(_git(repo, "worktree", "list").splitlines()) == 1


def test_an_unknown_commit_is_a_failed_check(repo: Path) -> None:
    code, said = _check(repo, "--base", "no-such-commit")
    assert code == 1
    assert said.startswith("The check has no result: git rev-parse failed")
