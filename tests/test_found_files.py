"""Which files an expression picks, held against the `find` of this system where that is the same program."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from harness.found_files import NO, PERHAPS, YES, Found, either, left_out


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for name in ("src/app.py", "src/core/app.py", "src/core/notes.md", "src/.hidden/a.py", "docs/a.md", "docs/api/b.md", "x.py"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("x\n", encoding="utf-8")
    (tmp_path / "empty").mkdir()
    return tmp_path


def _picked(tree: Path, found: Found) -> set[str]:
    """Every path below `tree` that it picks, or in which or around which it picks something."""
    return {path.relative_to(tree).as_posix() for path in tree.rglob("*") if found.picks_in(path) != NO}


# One start folder and one expression per line.
EXPRESSIONS = r"""
. -name *.py
. -name app.*
. -iname APP.PY
. -name [!a]*.py
. -type f
. -type d -name core
. ! -name *.py -type f
. -path ./src/*
. -path src/*
. -path */core/* -name *.md
src -path src/core
./src -path ./src/c*
src/core -name core
. -maxdepth 1 -name *.py
. -maxdepth 0
. -mindepth 2 -name a*
. -mindepth 1 -maxdepth 1 -type d
. -name core -prune -o -name *.py
. -path ./src -prune -o -type f
. -mindepth 3 -name src -prune -o -name *.md
. ( -name *.md -o -name x.* ) ! -path */api/*
. -name core -o -name *.md
. ! ( -type d -o -name *.py )
. -type f -name *.py -path *hidden*
docs/a.md
docs/a.md -name a.md
"""


@pytest.mark.skipif(os.name == "nt" or shutil.which("find") is None, reason="`find` is another program on Windows")
@pytest.mark.parametrize("line", EXPRESSIONS.strip().splitlines())
def test_an_expression_picks_what_find_picks(tree: Path, line: str) -> None:
    root, *tests = line.split()
    ran = subprocess.run(["find", root, *tests, "-print"], cwd=tree, capture_output=True, text=True, check=True)
    printed = {Path(os.path.normpath(name)) for name in ran.stdout.splitlines()}
    expected = {
        path.relative_to(tree).as_posix() for path in tree.rglob("*")
        for one in printed if (rel := path.relative_to(tree)) == one or rel.is_relative_to(one) or one.is_relative_to(rel)
    }
    assert _picked(tree, Found(tree / root, root, (*tests, "-act"), sure=True)) == expected


@pytest.mark.parametrize(
    ("pattern", "names"),
    [
        ("*.py", {"x.py"}),
        ("**/*.py", {"x.py", "src/app.py", "src/core/app.py", "src/.hidden/a.py"}),
        ("src/*.py", {"src/app.py"}),
        ("src/**/app.py", {"src/app.py", "src/core/app.py"}),
        ("*/*/*.md", {"src/core/notes.md", "docs/api/b.md"}),
    ],
)
def test_only_two_stars_stand_for_folders(tree: Path, pattern: str, names: set[str]) -> None:
    picked = _picked(tree, Found(tree, tests=("-glob", pattern, "-act")))
    assert {name for name in picked if (tree / name).is_file()} == names


def test_what_is_left_out_is_left_out_with_all_that_is_in_it(tree: Path) -> None:
    def files(*patterns: str) -> set[str]:
        return {name for name in _picked(tree, Found(tree, tests=(*left_out(patterns), "-act"), names=("*.md", "*.py")))
                if (tree / name).is_file()}

    assert files("src", "./docs/api/") == {"docs/a.md", "x.py"}
    assert files("**/core/**", "*.md") == {"src/app.py", "src/.hidden/a.py", "x.py"}
    assert files() == {name for name in _picked(tree, Found(tree)) if (tree / name).is_file()}
    assert either("-name", []) == left_out([]) == ()


def test_the_answer_says_how_sure_it_is(tree: Path) -> None:
    app = tree / "src" / "app.py"
    assert Found(tree, sure=True).picks_in(app) == YES
    assert Found(tree).picks_in(app) == PERHAPS
    assert Found(tree, tests=("-name", "*.py", "-perhaps", "-act"), sure=True).picks_in(app) == PERHAPS
    assert Found(tree, tests=("-perhaps", "-name", "*.md", "-act"), sure=True).picks_in(app) == NO
    assert Found(tree, tests=("!", "-perhaps", "-act"), sure=True).picks_in(app) == PERHAPS
    assert Found(tree, tests=("-perhaps", "-o", "-act"), sure=True).picks_in(app) == PERHAPS
    assert Found(tree / "docs", sure=True).picks_in(app) == NO


def test_a_folder_changes_with_all_that_is_in_it_or_not_at_all(tree: Path) -> None:
    app = tree / "src" / "app.py"
    found = Found(tree, tests=("-name", "src", "-act"), sure=True)
    assert (found.picks_in(app), found._replace(whole=False).picks_in(app)) == (YES, NO)
    assert Found(app, whole=False, sure=True).picks_in(app) == YES


def test_a_link_is_picked_but_not_followed(tree: Path) -> None:
    try:
        (tree / "docs" / "link").symlink_to(tree / "src", target_is_directory=True)
    except OSError:
        pytest.skip("links need a right that this account does not have")
    found = Found(tree / "docs", tests=("-name", "app.py", "-act"), sure=True)
    assert found.picks_in(tree / "src" / "app.py") == found.picks_in(tree / "docs" / "link") == NO
    assert Found(tree / "docs", tests=("-type", "l", "-act"), sure=True).picks_in(tree / "docs" / "link") == YES


@pytest.mark.parametrize("tests", [(), ("(",), (")",), ("!",), ("-name",), ("-o",), ("-o", "-act"), ("(", ")", "-act"), ("-act", ")")])
def test_half_an_expression_does_not_raise(tree: Path, tests: tuple[str, ...]) -> None:
    Found(tree, tests=tests, sure=True).picks_in(tree / "src" / "app.py")


def test_a_large_folder_is_not_read_to_the_end(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    deep = tree / "a" / "b" / "c" / "d.txt"
    deep.parent.mkdir(parents=True)
    deep.write_text("x\n", encoding="utf-8")
    found = Found(tree, tests=("-name", "d.txt", "-act"), sure=True)
    assert found.picks_in(tree / "a") == found.picks_in(deep) == YES
    looks = iter(range(6))
    assert [found.picks_in(tree / "a", looks) for _ in range(2)] == [YES, NO]  # five for the first
    monkeypatch.setattr("harness.found_files._MAX_FILES", 4)
    assert found.picks_in(tree / "a") == NO
