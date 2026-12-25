"""Which files a command picks by a pattern, worked out without running it.

`find`, a formatter that is pointed at a folder and a list that Git prints all
pick files by their names. Each of them is written as one `find` expression,
and that is followed here for the files a caller asks about.
"""

from __future__ import annotations

import os
import re
from collections import deque
from collections.abc import Container, Iterable, Iterator
from fnmatch import fnmatchcase
from itertools import islice, repeat
from pathlib import Path
from typing import NamedTuple

NO, PERHAPS, YES = 0, 1, 2
_MAX_FILES = 2000  # files and folders looked at for one question


class Found(NamedTuple):
    """The files that a command picks below a folder, or that one file."""

    root: Path
    shown: str = "."  # the folder as the command names it, which `-path` compares with
    # A `find` expression. `-act` is what the command does to a file, `-glob` a pattern in which only `**`
    # stands for folders, and `-perhaps` a test of which only the running command knows the answer.
    tests: tuple[str, ...] = ("-act",)
    names: tuple[str, ...] = ()  # patterns of which the name of such a file has to fit one; none for any name
    whole: bool = True  # whether a folder changes with all that is in it
    sure: bool = False  # whether it changes all of these files, not some of them
    states: tuple[str, ...] = ()  # only files with such changes that are not committed, see `work.uncommitted`

    def picks_in(self, wanted: Path, looks: Iterator[object] = repeat(None), without: Container[Path] = ()) -> int:
        """Whether it picks this file or folder, one around it, or something in it that is not one of `without`.

        Each file or folder looked at takes one of `looks`, so that a caller can limit several questions together.
        """
        root = Path(os.path.realpath(self.root))
        if not (wanted.is_relative_to(root) or root.is_relative_to(wanted)):
            return NO
        way = wanted.relative_to(root).parts if wanted.is_relative_to(root) else ()
        answer = NO
        waiting: list[tuple[Path, tuple[str, ...], int]] = [(root, (), YES)]
        for _ in islice(looks, _MAX_FILES):
            if not waiting or answer == YES:
                break
            path, inside, most = waiting.pop()
            step = _Step(self, path, inside)
            answer = max(answer, min(step.picked, most))
            if step.below and not (inside and path.is_symlink()):
                names = way[len(inside):len(inside) + 1] or _names_in(path)
                most = min(most, YES - step.pruned)
                waiting += [(path / name, (*inside, name), most) for name in names if path / name not in without]
        return answer if self.sure else min(answer, PERHAPS)


def either(test: str, patterns: Iterable[str]) -> tuple[str, ...]:
    """The part of an expression in which one of these patterns has to fit; nothing where there is none."""
    parts = [part for pattern in patterns for part in ("-o", test, pattern)][1:]
    return ("(", *parts, ")") if parts else ()


def left_out(patterns: Iterable[str]) -> tuple[str, ...]:
    """The start of an expression that leaves alone what these name, in any folder, with all that is in it."""
    names = (re.sub(r"^(\./|/|\*\*/)+|(/\*{0,2})+$", "", pattern) for pattern in patterns)
    parts = either("-path", ["*/" + name.replace("**/", "*") for name in names if name])
    return (*parts, "-prune", "-o") if parts else ()


class _Step:
    """One file or folder on its way through the expression."""

    def __init__(self, found: Found, path: Path, inside: tuple[str, ...]) -> None:
        self.path, self.inside, self.tests = path, inside, deque(found.tests)
        self.shown = "/".join((found.shown.rstrip("/"), *inside)) if inside else found.shown
        self.name = self.shown.rstrip("/").rpartition("/")[2] or self.shown
        self.picked, self.pruned, self.last, self.least = NO, NO, False, 0
        self._either(YES)
        early = len(inside) < self.least  # up there no test counts, `-prune` included
        self.pruned = NO if early else self.pruned
        self.below = not self.last and self.pruned != YES
        if early or (found.names and not any(fnmatchcase(self.name, one) for one in found.names)):
            self.picked = NO
        if self.picked and not found.whole and self._is("d"):
            self.picked = NO

    def _either(self, reached: int) -> int:
        """`a -o b`, where the second is only looked at when the first does not fit."""
        fits = self._all(reached)
        while self.tests and self.tests[0] == "-o":
            self.tests.popleft()
            fits = max(fits, self._all(min(reached, YES - fits)))
        return fits

    def _all(self, reached: int) -> int:
        fits = YES
        while self.tests and self.tests[0] not in ("-o", ")"):
            fits = min(fits, self._one(min(reached, fits)))
        return fits

    def _one(self, reached: int) -> int:
        test = self.tests.popleft()
        if test == "!":
            return YES - self._one(reached) if self.tests else NO
        if test == "(":
            fits = self._either(reached)
            if self.tests:
                self.tests.popleft()
            return fits
        if test == "-act":
            self.picked = max(self.picked, reached)
        elif test == "-prune":
            self.pruned = max(self.pruned, reached)
        elif test == "-perhaps":
            return PERHAPS
        elif test in _TESTS and self.tests:
            return YES if _TESTS[test](self, self.tests.popleft()) else NO
        return YES

    def _is(self, kinds: str) -> bool:
        kind = "l" if self.path.is_symlink() else "d" if self.path.is_dir() else "f"
        return kind in kinds

    def _spans(self, pattern: str) -> bool:
        """Whether a pattern fits this path when `*` stops at a folder and `**` does not."""
        at = {0}
        for part in pattern.split("/"):
            if part == "**":
                at = set(range(min(at), len(self.inside) + 1)) if at else at
            else:
                at = {n + 1 for n in at if n < len(self.inside) and fnmatchcase(self.inside[n], part)}
        return len(self.inside) in at

    def _at_most(self, depth: str) -> bool:
        self.last = len(self.inside) >= int(depth)
        return True

    def _at_least(self, depth: str) -> bool:
        self.least = int(depth)
        return True


_TESTS = {
    "-name": lambda step, pattern: fnmatchcase(step.name, pattern),
    "-iname": lambda step, pattern: fnmatchcase(step.name.lower(), pattern.lower()),
    "-path": lambda step, pattern: fnmatchcase(step.shown, pattern),
    "-ipath": lambda step, pattern: fnmatchcase(step.shown.lower(), pattern.lower()),
    "-glob": _Step._spans, "-type": _Step._is, "-maxdepth": _Step._at_most, "-mindepth": _Step._at_least,
}


def _names_in(folder: Path) -> list[str]:
    """What is in a folder; nothing for a file, or for a folder that may not be read."""
    try:
        with os.scandir(folder) as entries:
            return [entry.name for entry in islice(entries, _MAX_FILES)]
    except (OSError, ValueError):
        return []
