"""Which commits were written in this clone, and which file versions came from elsewhere.

A commit's author name and date travel with it, so they cannot say who wrote
it. The reflog can: git writes it only in this clone, and records `commit:`
for a commit created here and `pull:`, `merge`, `cherry-pick:` or `checkout:`
for one that was already written. With the reflog turned off nothing counts
as written here, nor does a commit that a tool wrote without `git commit`, so
text is under-credited rather than wrongly credited.

A version of a file, its path with the id of its content, came from elsewhere
when a commit that was not written here held it before one written here did.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Collection, Iterable, Mapping
from pathlib import Path
from typing import NamedTuple

# Runs git in the repository, giving it `stdin` to read; None when git failed.
Git = Callable[..., "str | None"]
# For hooks that run after every turn: in a partial clone git would fetch what
# it lacks, one object at a time. Older versions of git know only the second name.
NO_FETCH = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none"}

COMMIT, MERGE, REVERT, EDITED = "commit", "merge", "revert", "edited"


class Made(NamedTuple):
    """A commit written in this clone."""

    at: int  # seconds since 1970, by the commit's own date
    # Git composes the message of a MERGE or a REVERT from other commits. An
    # EDITED commit is someone else's with changes made here: so may its message be.
    kind: str
    before: str  # what an EDITED one was amended from, to compare it with; "" for its parents, as when it was picked
    author: tuple[str, str, str]  # name, address and time
    subject: str
    replaced: str = ""  # the commit whose place it took: amended, reworded, continued or folded into another


# What a reflog row says git did. A commit's subject can only follow these
# words, so no pattern reads past the first `(...)` or `: ` it is looking for.
_CREATED = (
    (REVERT, re.compile(r'revert: |commit: (?:Revert|Reapply) "')),
    (MERGE, re.compile(r"commit \(merge\): |(?:merge|pull)\b[^(]*: Merge made by |(?:pull|rebase)\b[^(]*\(merge\): ")),
    (COMMIT, re.compile(r"commit(?: \(initial\))?: ")),
)
# These take the place of the commit before them, unless that one is their parent: `continue` can do either.
_AMENDED = re.compile(
    r"(?:commit \(amend\)|filter-branch|(?:pull|rebase)\b[^(]*\((?:squash|fixup|reword|continue)\)): "
)
_REWORDED = re.compile(r"(?:pull|rebase)\b[^(]*\((?:reword|squash)\): ")
_COPIED = re.compile(
    r"(?:(?:pull|rebase)\b[^(]*\((?:pick|edit|fixup|continue)\)|cherry-pick|commit \(cherry-pick\)|am): "
)
_RESOLVED = re.compile(r"(?:commit \(cherry-pick\)|(?:pull|rebase)\b[^(]*\(continue\)): ")
_ONLY_MOVED = re.compile(r"(?:cherry-pick|(?:pull|merge|rebase)\b[^(]*(?:\(\w+\))?): fast-forward $", re.IGNORECASE)

# `git log` without the settings that would change what it prints.
PLAIN_LOG = ("-c", "log.showSignature=false", "-c", "log.follow=false", "--literal-pathspecs", "log")
# What the commits of a `git log` or `git diff-tree` changed, for `_commits`.
_RAW = ("--format=%H %ct %at", "--raw", "-z", "-r", "-c", "--root", "--no-abbrev", "--no-renames")
# Where commits from elsewhere are kept. Not every ref: a stash, and the refs
# some tools keep their snapshots under, hold this clone's own work.
_SEARCHED = ("HEAD", "--branches", "--tags", "--remotes",
             "--glob=refs/pull", "--glob=refs/merge-requests", "--glob=refs/changes")
# Git compares every path with every name, so all but a short list costs more than none.
MAX_PATHS = 10
_MAX_COMMITS = 50_000
# For one run of a hook, which is ended after 15 or 30 seconds and then writes nothing at all.
SEARCH_S = 8
# A name that a list with one path per line cannot hold, or that is not text.
ODD_NAME = re.compile("[\r\n\ufffd]")
# The id git gives instead of the content of a deleted file, and those of an empty file.
_NO_CONTENT = re.compile("0+|e69de29bb2d1d6434b8b29ae775ad8c2e48c5391|"
                         "473a0f4c3be8a93681a267e3b1e9a7dcda1185436fe141f7749120a303721813")


def within(git: Git, seconds: float) -> Git:
    """This git, which gives no answer any more once so many seconds have passed in all."""
    end = time.monotonic() + seconds

    def run(*args: str, **kwargs: str) -> str | None:
        left = end - time.monotonic()
        return git(*args, timeout=left, **kwargs) if left > 0 else None

    return run


class _Row(NamedTuple):
    ref: str
    at: int
    sha: str
    author: tuple[str, str, str]
    subject: str
    action: str
    parents: list[str]


def _reflog(git: Git) -> list[_Row] | None:
    """The rows of every reflog that can record a commit made here, oldest first, or None if git failed."""
    # Fields end in NUL, which no name or message can hold: a commit cannot
    # add a field or a row of its own.
    out = git(*PLAIN_LOG, "-g", "--ignore-missing", "--exclude=refs/remotes/*", "--all", "--date=unix",
              "--format=%gD%x00%H%x00%an%x00%ae%x00%at%x00%s%x00%gs%x00%P%x00")
    if out is None:
        return None
    cells = iter(out.split("\0"))
    rows = []
    for selector, sha, name, mail, written, subject, action, parents in zip(*[cells] * 8):
        ref, _, moment = selector.strip().rstrip("}").partition("@{")
        at = int(moment) if moment.isdigit() else 0
        # Git drops a space at the end, which is the one after the colon when there is no message.
        rows.append(_Row(ref, at, sha, (name, mail, written), subject, f"{action} ", parents.split()))
    return rows[::-1]


def written_here(git: Git, noted: Mapping[str, Made] | None = None) -> tuple[dict[str, Made], set[str]] | None:
    """The commits written in this clone, on any branch or worktree, by id, and the ids of the others it used.

    Amending and rebasing write a commit again under a new id. The new one
    counts when the reflog says that is how it was made and the commit it
    started as was written here. Author, time and subject alone never count:
    anyone can copy them. Someone else's commit counts as EDITED when it was
    amended here, or a conflict in it was solved. `noted` holds commits whose
    reflog may be gone. None when git cannot read a reflog, as when a commit
    that it names is damaged.
    """
    if (rows := _reflog(git)) is None:
        return None
    steps, held = [], {}
    for row in rows:
        before = held.get(row.ref, "")  # what the same ref held, "" when that is not known
        steps.append((row, before if _AMENDED.match(row.action) and before not in row.parents else None))
        held[row.ref] = row.sha
    made = dict(noted or {})
    authors = {one.author: one for one in made.values()}
    subjects = {(one.author, one.subject): one for one in made.values()}

    def origin(row: _Row, replaced: str | None, edited: bool) -> tuple[str, str] | None:
        """The kind of a commit made by this row and what to compare it with."""
        if _ONLY_MOVED.match(row.action):
            return None
        for kind, pattern in _CREATED:
            if pattern.match(row.action):
                return kind, ""
        amended = made.get(replaced or "")
        copied = (
            amended
            or (authors.get(row.author) if _REWORDED.match(row.action) else None)
            or (subjects.get((row.author, row.subject)) if _COPIED.match(row.action) else None)
        )
        if copied and copied.kind != EDITED:
            return copied.kind, ""
        # What a copy was made from is not the later one: that may be the copy itself, amended.
        if copied and copied.at <= row.at or edited and (replaced is not None or _RESOLVED.match(row.action)):
            return EDITED, amended.before if amended else replaced or ""
        return None

    # Rows of the same second come in no order across refs, hence the second
    # look. Only then is it known which commits are someone else's.
    for edited in (False, True):
        for row, replaced in steps:
            if row.sha not in made and (found := origin(row, replaced, edited)):
                one = Made(row.at, *found, row.author, row.subject, replaced or "")
                made[row.sha] = authors[one.author] = subjects[one.author, one.subject] = one
    # Not from every reflog: see `_SEARCHED`.
    used = {row.sha for row, _ in steps if row.ref.startswith("refs/heads/") or not row.ref.startswith("refs/")}
    return made, used - made.keys()


def last_fetched(git: Git) -> list[str]:
    """Commits the last fetch was asked for by name, which no branch may hold."""
    where = git("rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD")
    try:
        text = Path((where or "").strip()).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return re.findall(r"^([0-9a-f]{40,64})\t\t", text, re.M)


class _Commit(NamedTuple):
    sha: str
    at: int  # seconds since 1970
    author_time: str  # which a copy of the commit keeps
    files: dict[str, str]  # with the ids of their new contents


def _commits(out: str) -> list[_Commit]:
    """The commits in `_RAW` output."""
    found: list[_Commit] = []
    cells = iter(out.split("\0"))
    for cell in cells:
        cell = cell.strip("\n")
        if cell.startswith(":"):
            # A mode and an id for each parent and then the result, then a status.
            # A merge lists only what differs from all of its parents.
            found[-1].files[next(cells, "")] = cell.split()[-2]
        elif cell:
            sha, _, dates = cell.partition(" ")
            date, _, author_time = dates.partition(" ")
            found.append(_Commit(sha, int(date) if date.isdigit() else 0, author_time, {}))
    return found


def _believed(at: int, ahead: int = 0) -> int:
    """This date of a commit, or 0 when it is still to come: nothing else says when that commit was made."""
    return at if at <= time.time() + ahead else 0


def _log(git: Git, tips: Iterable[str], paths: Collection[str], *refs: str) -> list[_Commit] | None:
    """The commits in the history of `tips` and `refs` that changed `paths`; None when git cannot say."""
    if not paths or any(ODD_NAME.search(path) for path in paths):
        return None
    lines = [*tips, *(["--", *paths] if len(paths) <= MAX_PATHS else [])]
    out = git(*PLAIN_LOG, "--ignore-missing", *refs, "--stdin", "--full-history", f"--max-count={_MAX_COMMITS}", *_RAW,
              "--", stdin="\n".join(lines) + "\n")
    return None if out is None else _commits(out)


def written_by(git: Git, commits: Mapping[str, str]) -> dict[str, dict[str, str]] | None:
    """What each of these commits changed since the one it comes with, or since its parents for "".

    Its files, with the ids of their contents.
    """
    asked = "".join(f"{sha} {before}".strip() + "\n" for sha, before in commits.items())
    out = git("diff-tree", "--stdin", *_RAW, stdin=asked)
    return None if out is None else {commit.sha: commit.files for commit in _commits(out)}


def versions_of(
    git: Git, path: str, made: Mapping[str, Made], tips: Iterable[str] = (),
) -> list[tuple[int, bool, str]] | None:
    """Every version of a file, oldest first: its date, whether a commit in `made` holds it, and its id."""
    found = _log(git, [*tips, *made], {path}, *_SEARCHED)
    return None if found is None else sorted(
        (made[sha].at if sha in made else _believed(at), sha in made, files[path])
        for sha, at, _, files in found if path in files
    )


def taken(
    git: Git, start: str, written: Mapping[str, Mapping[str, str]], made: Mapping[str, Made], tips: Iterable[str] = (),
) -> set[tuple[str, str]]:
    """Which versions of these files, each a path and the id of its content, came from elsewhere.

    `written` holds the files each commit wrote, and under "" those that are
    not committed. Every branch is searched, fetched ones included, and so is
    each commit in `tips`: a file can be taken from a commit that no branch
    holds. What the history of `start`, or of the commit written upon, holds
    was here already, so to go back to it is a change made here, unless
    someone else's commit was picked and brought it along. A deletion and an
    empty file have no content to tell by, so they only count for such a pick.
    When git cannot say, nothing came from elsewhere.
    """
    edited = {sha for sha in written.keys() & made.keys() - {start} if made[sha].kind == EDITED}
    picked = {sha for sha in edited if not made[sha].replaced}
    copied = {(version, made[sha].author[2]) for sha in picked for version in written[sha].items()}
    versions = {version for files in written.values() for version in files.items()}
    odd = {(path, blob) for path, blob in versions if ODD_NAME.search(path)}
    bare = {(path, blob) for path, blob in versions if _NO_CONTENT.fullmatch(blob)}
    asked = versions - odd - (bare - {version for version, _ in copied})
    # What a commit was picked from may be in the history of `start`, which is long and otherwise need not be searched.
    tips = [*tips, *made, start if picked else f"^{start}"]
    first: dict[tuple[str, str], tuple[int, bool]] = {}  # when it was first held, and whether not by one made here
    for sha, at, author_time, files in _log(git, tips, {path for path, _ in asked}, *_SEARCHED) or ():
        # Of two in the same second the one made here counts, and a clock can be some hours behind the server's.
        holder = (made[sha].at, False) if sha in made else (_believed(at, 86_400), True)
        for version in files.items() & asked:
            if version not in bare or (version, author_time) in copied:
                first[version] = min(holder, first.get(version, holder))
    came = {version for version, (_, foreign) in first.items() if foreign}
    for sha in written.keys() - picked:
        if back := written[sha].items() & came:
            before = _log(git, [start, f"{sha}^@" if sha else "HEAD"], {path for path, _ in back})
            unknown = before is None or len(before) == _MAX_COMMITS  # there may be more than these
            came -= back if unknown else {version for one in before for version in one.files.items() & back}
    return odd | came
