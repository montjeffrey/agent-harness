"""Read a repository's own text, and nothing a link reaches instead.

Text that goes into memory is read again by every later session, so it may
only come from a regular file that sits at the path it is recorded under. A
link, wherever it points, records one file's name beside another file's text;
one that leaves the repository would copy a file the repository never held,
and one that stays inside can reach an ignored file such as `.env`.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path, PurePosixPath

MAX_TEXT_BYTES = 1024 * 1024


def regular_file(root: Path, relative: str) -> Path | None:
    """The file at `relative` under `root`, or None unless it is a regular file
    reached without following a link."""
    parts = PurePosixPath(relative).parts
    if not parts or PurePosixPath(relative).is_absolute() or ".." in parts:
        return None
    try:
        base = Path(root).resolve()
        target = base.joinpath(*parts)
        # `C:\x` is not absolute by the rule above, but on Windows a part with a
        # drive or a root takes the place of the folder it is joined to.
        if not target.is_relative_to(base):
            return None
        # Comparing real paths also covers Windows junctions, which are not
        # reported as links; the lstat covers a link back to the same path.
        real = os.path.normcase(os.path.realpath(target))
        if real != os.path.normcase(str(target)) or not stat.S_ISREG(target.lstat().st_mode):
            return None
    except (OSError, ValueError):
        return None
    return target


def read_text(root: Path, relative: str, max_bytes: int = MAX_TEXT_BYTES) -> str | None:
    """The text of `relative`, or None when it is not a readable regular file
    of at most `max_bytes`."""
    path = regular_file(root, relative)
    if path is None:
        return None
    try:
        if path.stat().st_size > max_bytes:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
