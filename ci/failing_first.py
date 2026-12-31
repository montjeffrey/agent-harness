"""Check that a change to the code comes with a test that fails without it.

The test files that a pull request adds or changes run twice: on the new code,
and on the old code with the new `tests/` folder in it. At least one test has to
pass on the new code and fail on the old. A change that cannot have such a test,
like a pure refactoring, says why in a line at the end of a commit message:

    No-failing-test: moves a function, behavior stays the same
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

CODE_SUFFIXES = (".py", ".sh", ".ps1")
TRAILER = "No-failing-test"
TIMEOUT_S = 600
SHOWN = 10


class CheckError(Exception):
    """The check could not come to a result."""


@dataclass(frozen=True)
class Results:
    passed: frozenset[str]
    failed: frozenset[str]
    unloaded: frozenset[str]  # test files, as pytest names them: `tests.test_x`


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, encoding="utf-8", errors="surrogateescape"
    )
    if done.returncode != 0:
        raise CheckError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout


def changed_files(repo: Path, base: str, head: str, kinds: str) -> list[str]:
    out = git(repo, "diff", "--name-only", "--no-renames", "-z", f"--diff-filter={kinds}", base, head)
    return [name for name in out.split("\0") if name]


def is_code(name: str) -> bool:
    return name.endswith(CODE_SUFFIXES) and not name.startswith("tests/")


def is_test_file(name: str) -> bool:
    return name.startswith("tests/") and Path(name).name.startswith("test_") and name.endswith(".py")


def stated_reason(repo: Path, base: str, head: str) -> str | None:
    out = git(repo, "log", f"--format=%(trailers:key={TRAILER},valueonly,unfold)", f"{base}..{head}")
    return next((line.strip() for line in out.splitlines() if line.strip()), None)


def start_pytest(tree: Path, files: list[str], report: Path, log: Path) -> subprocess.Popen[bytes]:
    command = [
        sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
        "--continue-on-collection-errors", f"--junitxml={report}", *files,
    ]
    env = {**os.environ, "PYTHONPATH": str(tree), "PYTHONDONTWRITEBYTECODE": "1"}
    with log.open("wb") as out:
        return subprocess.Popen(command, cwd=tree, env=env, stdout=out, stderr=subprocess.STDOUT)


def finish_pytest(run: subprocess.Popen[bytes], report: Path, log: Path, which: str) -> Results:
    try:
        run.wait(timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise CheckError(f"the tests on the {which} code did not end within {TIMEOUT_S} seconds") from None
    try:
        return read_report(report)
    except (OSError, ET.ParseError):
        tail = log.read_text(encoding="utf-8", errors="replace")[-2000:]
        raise CheckError(f"pytest left no report for the {which} code:\n{tail}") from None


def read_report(report: Path) -> Results:
    passed: set[str] = set()
    failed: set[str] = set()
    unloaded: set[str] = set()
    for case in ET.parse(report).iter("testcase"):
        where, name = case.get("classname") or "", case.get("name") or ""
        if case.find("failure") is None and case.find("error") is None:
            if case.find("skipped") is None:
                passed.add(f"{where}::{name}")
        elif where:
            failed.add(f"{where}::{name}")
        else:  # pytest reports a file that it cannot load without a class name
            unloaded.add(name)
    return Results(frozenset(passed - failed), frozenset(failed), frozenset(unloaded))


def run_both(repo: Path, base: str, head: str, files: list[str]) -> tuple[Results, Results]:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        root = Path(folder).resolve()
        trees = {"old": root / "old", "new": root / "new"}
        runs: dict[str, subprocess.Popen[bytes]] = {}
        try:
            git(repo, "worktree", "add", "--quiet", "--detach", str(trees["old"]), base)
            git(repo, "worktree", "add", "--quiet", "--detach", str(trees["new"]), head)
            git(trees["old"], "rm", "-r", "-q", "--ignore-unmatch", "tests")
            git(trees["old"], "checkout", head, "--", "tests")
            for which, tree in trees.items():
                runs[which] = start_pytest(tree, files, root / f"{which}.xml", root / f"{which}.log")
            old, new = (
                finish_pytest(runs[which], root / f"{which}.xml", root / f"{which}.log", which) for which in trees
            )
            return old, new
        finally:
            for run in runs.values():
                if run.poll() is None:
                    run.kill()
                    run.wait()
            for tree in trees.values():
                subprocess.run(
                    ["git", "-C", str(repo), "worktree", "remove", "--force", str(tree)], capture_output=True
                )


def listed(names: list[str]) -> str:
    more = [f"  and {len(names) - SHOWN} more"] if len(names) > SHOWN else []
    return "\n".join([*(f"  {name}" for name in names[:SHOWN]), *more])


def check(repo: Path, base: str, head: str) -> tuple[bool, str]:
    """Whether the change is covered, and what to tell its author."""
    if not any(is_code(name) for name in changed_files(repo, base, head, "ACDMT")):
        return True, "No code changed, so no failing test is needed."
    reason = stated_reason(repo, base, head)
    if reason is not None:
        return True, f"No failing test, and the commit message says why: {reason}"
    ask = f"Add one, or end a commit message with the line `{TRAILER}: <reason>`."
    files = [name for name in changed_files(repo, base, head, "AMT") if is_test_file(name)]
    if not files:
        return False, f"The code changed, and no test file was added or changed. {ask}"
    old, new = run_both(repo, base, head, files)
    if new.failed or new.unloaded:
        return False, f"These do not pass on the new code:\n{listed(sorted(new.failed | new.unloaded))}"
    proof = sorted(new.passed & old.failed)
    if proof:
        return True, f"{len(proof)} of {len(new.passed)} tests fail without the change:\n{listed(proof)}"
    # A test file for a new module cannot load without it. That shows that the
    # tests need the change, not that each of them checks something.
    waiting = sorted(
        module for module in old.unloaded if any(test.startswith((f"{module}::", f"{module}.")) for test in new.passed)
    )
    if waiting:
        return True, f"These test files need the new code to load, so no single test was seen failing:\n{listed(waiting)}"
    return False, f"No test fails without the change: {len(new.passed)} pass on the new code. {ask}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check that a change comes with a test that fails without it.")
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--base", default="HEAD^1", help="the code without the change (default: %(default)s)")
    parser.add_argument("--head", default="HEAD", help="the code with the change (default: %(default)s)")
    args = parser.parse_args(argv)
    try:
        # By id, because `HEAD` is another commit inside the old checkout.
        base, head = (
            git(args.repo, "rev-parse", "--verify", "--end-of-options", f"{name}^{{commit}}").strip()
            for name in (args.base, args.head)
        )
        passed, message = check(args.repo, base, head)
    except CheckError as exc:
        passed, message = False, f"The check has no result: {exc}"
    print(message.encode("ascii", "backslashreplace").decode("ascii"))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
