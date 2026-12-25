"""Portable hierarchical memory: storage model and entry contract.

Markdown is the human-readable source of truth for accepted memory; this
module owns the compact append-oriented JSONL side (the proposal inbox) plus
the machine-scope project registry. Nothing here opens a network socket, and
nothing is ever summarized by an AI model in this layer.

Two storage scopes:

    <project>/.agent-harness/        project-owned, machine-local, never in git
      scope.md                       purpose, boundaries, acceptance criteria
      memory/active.md               bounded weekly working context
      memory/durable.md              stable project knowledge
      memory/inbox.jsonl             proposed entries awaiting review
      memory/archive/YYYY-Www.md     immutable weekly records

    ~/.agent-harness/memory/         machine-owned, local, never committed
      registry.json                  stable project ids -> locations
      durable.md                     reusable cross-project knowledge
      inbox.jsonl                    machine-scope proposals

Project storage sits beside the code but is excluded from git through the
repository's private ``.git/info/exclude`` (ADR 0004), so memory never shows
up in anyone's status, diff, or commit -- not even as a ``.gitignore`` change.
The machine registry, not git, is what links projects to each other.

Entry contract (schema 1) -- one JSON object per line:

    schema      int, required, always ``1`` for this phase
    id          str, required, ``mem-YYYY-MM-DD-NNN``, unique per store
    ts          str, required, ISO 8601 UTC with a ``Z`` suffix
    type        str, required, one of ENTRY_TYPES
    scope       str, required, one of SCOPES
    status      str, required, one of STATUSES (default "proposed")
    confidence  str, required, one of CONFIDENCES (default "inferred")
    summary     str, required, one concise durable statement
    source      dict, optional -- {project, commit, file, manual}
    tags        list[str], optional

Trust rules enforced here rather than at the CLI, so every writer gets them:
an ``inferred`` entry cannot be ``accepted`` (review is what promotes it),
and an ``accepted`` entry must carry a source or an explicit manual
confirmation. The one exception is an entry that `memory_curation` accepts:
it is marked ``source.auto``, stays ``inferred`` and is shown with a label.
Unknown extra fields are preserved for forward compatibility; readers skip
records whose ``schema`` they do not understand and skip malformed lines
outright rather than raising.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from harness import atomicwrite, plain_text

SCHEMA_VERSION = 1

ENTRY_TYPES: tuple[str, ...] = (
    "decision",
    "discovery",
    "task",
    "blocker",
    "lesson",
    "relationship",
)

# Every key schema 1 defines. Named here, beside the contract in the module
# docstring, so the one place that asks "which fields does this version not
# recognise?" cannot answer from a list that quietly fell behind the schema.
# Adding a field to the contract without adding it here would make compaction
# read it as an unknown extra -- harmless, but it would flatter whichever
# duplicate happened to carry it.
SCHEMA_1_FIELDS: frozenset[str] = frozenset(
    {
        "schema",
        "id",
        "ts",
        "type",
        "scope",
        "status",
        "confidence",
        "summary",
        "source",
        "tags",
    }
)

SCOPES: tuple[str, ...] = ("project", "machine")

STATUSES: tuple[str, ...] = (
    "proposed",
    "accepted",
    "rejected",
    "superseded",
    "resolved",
)

# Statuses that no longer represent live knowledge. Context selection skips
# these outright, and review refuses to act on an entry already in one.
CLOSED_STATUSES: frozenset[str] = frozenset({"rejected", "superseded", "resolved"})

CONFIDENCES: tuple[str, ...] = ("confirmed", "inferred")

MAX_SUMMARY_CHARS = 500

_ID_RE = re.compile(r"^mem-(\d{4}-\d{2}-\d{2})-(\d{3,})$")

# Patterns that indicate a probable credential. Deliberately shaped to match
# *assignments* and known key prefixes rather than the mere mention of a word
# like "password" -- ordinary prose about rotating an API key must survive.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bsk_(?:live|test)_[A-Za-z0-9]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\bnpm_[A-Za-z0-9]{20,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{30,}"),
    re.compile(r"hooks\.slack\.com/services/[A-Za-z0-9/]{10,}"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}", re.IGNORECASE),
    # A JWT: three base64url segments, the first two starting `eyJ` ({"...).
    # The header run is capped: `-` is in the class and is also a word
    # boundary, so an uncapped run restarted at every `-eyJ` and rescanned the
    # rest of the text each time (quadratic on `eyJaaaaa-` repeated).
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,512}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"),
    # Credentials embedded in a URL: scheme://user:password@host. The scheme is
    # capped for the same reason: `.` and `-` are in the class and are word
    # boundaries, so `a.a.a.` restarted at every letter (20k characters took
    # about a second, 200k over a minute).
    re.compile(r"\b[a-z][a-z0-9+.-]{0,40}://[^/\s:@]+:[^/\s@]+@", re.IGNORECASE),
    # .netrc: machine <host> login <user> password <secret>
    re.compile(r"\bmachine\s+\S+\s+login\s+\S+\s+password\s+\S+", re.IGNORECASE),
    # name=value, name: value and JSON "name": "value". An optional closing
    # quote after the name lets the JSON and quoted-YAML forms through.
    re.compile(
        # `(?<![\w-])` starts a match only at a word boundary: an unanchored
        # leading `[\w-]*` made every position of a long word a fresh start and
        # the scan quadratic (20k letters took ~9 s). The trailing run is capped
        # for the same reason.
        r"(?<![\w-])[\w-]*(?:password|passwd|secret|token|api[ _-]?key|access[ _-]?key"
        r"|private[ _-]?key)[\w-]{0,64}[\"']?\s*[=:]\s*[\"']?\S{6,}",
        re.IGNORECASE,
    ),
)


@dataclass(frozen=True)
class ExcludeResult:
    """Outcome of `ensure_git_exclude` (or `ensure_graph_git_exclude`) for
    one repository.

    `status` is one of:

        not-git   the project is not inside a git repository; nothing done
        tracked   git already tracks files there; nothing done (graph only)
        present   the exclusion was already there; nothing written
        added     the exclusion line was appended
        failed    the exclude file could not be found, read or written (see
                  `note`)

    `path` is the exclude file consulted, or None for ``not-git``,
    ``tracked`` and a file that could not be found. `line` is the one that
    was appended.
    """

    status: str
    path: Path | None = None
    note: str = ""
    line: str = ""

    @property
    def changed(self) -> bool:
        return self.status == "added"


@dataclass(frozen=True)
class InitResult:
    """Outcome of `init_project`: the stable id plus what was newly created.

    `exclude` reports what happened to the repository's git exclusion; it is
    informational, never a failure -- see `ensure_git_exclude`.
    """

    project_id: str
    root: Path
    created: tuple[str, ...]
    exclude: ExcludeResult = ExcludeResult("not-git")


def machine_memory_dir() -> Path:
    """Machine-scope memory root, created lazily on first write."""
    return Path.home() / ".agent-harness" / "memory"


def project_memory_dir(project_root: Path) -> Path:
    """Project-scope memory root for `project_root`."""
    return Path(project_root) / ".agent-harness" / "memory"


def format_ts(dt: datetime) -> str:
    """Render a datetime as ISO 8601 UTC with a literal ``Z`` suffix."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _find_secret(value: str) -> bool:
    return any(pattern.search(value) for pattern in _SECRET_PATTERNS)


def _reject_secrets(record: dict) -> None:
    """Raise if any string anywhere in the record looks like a credential."""

    def walk(node: object) -> None:
        if isinstance(node, str):
            if _find_secret(node):
                raise ValueError(
                    "it appears to contain a secret; memory stores facts "
                    "about work, never credential material"
                )
        elif isinstance(node, dict):
            for key, val in node.items():
                walk(key)
                walk(val)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)

    walk(record)


def has_evidence(source: Mapping | None) -> bool:
    """Whether `source` carries real evidence for an accepted entry.

    `project` deliberately does not count: it is attribution (which project
    the entry came from) and is attached automatically to every project-scope
    entry, so honouring it would make the accepted-needs-evidence rule
    unenforceable. Only a commit, a file, or an explicit human attestation
    counts as evidence.

    Public rather than private because compaction ranks duplicate proposals by
    the evidence they carry, and it must mean by "evidence" exactly what review
    means. Two definitions would drift, and the drift has a sharp edge: dedup
    would keep whichever twin it judged best-evidenced, and review would then
    refuse to accept it.
    """
    if not source:
        return False
    if source.get("manual") is True:
        return True
    return any(source.get(key) for key in ("commit", "file"))


def is_auto_accepted(source: object) -> bool:
    """Whether `source` carries the mark of acceptance by policy, not review."""
    return isinstance(source, Mapping) and source.get("auto") is True


DOCUMENT_FLAG = "document text, unreviewed"


def is_unreviewed_document(source: object) -> bool:
    """Whether an entry's words are a repository document's own and no review
    has accepted them. The digest is what ingestion records; a matching one
    says the file is unchanged, not that what it says is right."""
    return isinstance(source, Mapping) and bool(source.get("digest")) and source.get("manual") is not True


def status_flag(entry: Mapping) -> str:
    """The marker a rendered entry must carry, or "" when it needs none.

    A reviewed, accepted entry is the unmarked case. Anything else says what it
    is: its status when not accepted, that it is a document's own text, or
    ``auto`` when it was accepted by policy. One function for every renderer,
    so an unreviewed entry cannot be labelled in the context packet and
    unlabelled in the session-start list.
    """
    status = str(entry.get("status") or "")
    if status != "accepted":
        return status
    if is_unreviewed_document(entry.get("source")):
        return DOCUMENT_FLAG
    return "auto" if is_auto_accepted(entry.get("source")) else ""


def validate_entry(entry: dict, now: datetime | None = None) -> dict:
    """Validate one entry against the schema-1 contract and return a
    normalized copy (never mutates the input).

    Fills in `schema`, `ts`, `status` ("proposed") and `confidence`
    ("inferred") when absent. Raises ValueError for an unknown enum value, a
    missing/blank/oversized summary, a probable secret, or a violation of the
    inferred/accepted trust rules. `id` is left to `append_entries`, which
    allocates it against the destination store.
    """
    if not isinstance(entry, dict):
        raise ValueError(f"entry must be a dict, got {type(entry).__name__}")

    rec = dict(entry)
    now = now or datetime.now(timezone.utc)

    schema = rec.setdefault("schema", SCHEMA_VERSION)
    if schema != SCHEMA_VERSION:
        raise ValueError(f"unsupported schema version: {schema!r}")

    entry_type = rec.get("type")
    if entry_type not in ENTRY_TYPES:
        raise ValueError(
            f"unknown or missing type: {entry_type!r} (expected one of {ENTRY_TYPES})"
        )

    scope = rec.get("scope")
    if scope not in SCOPES:
        raise ValueError(f"unknown or missing scope: {scope!r} (expected one of {SCOPES})")

    status = rec.setdefault("status", "proposed")
    if status not in STATUSES:
        raise ValueError(f"unknown status: {status!r} (expected one of {STATUSES})")

    confidence = rec.setdefault("confidence", "inferred")
    if confidence not in CONFIDENCES:
        raise ValueError(
            f"unknown confidence: {confidence!r} (expected one of {CONFIDENCES})"
        )

    summary = rec.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("summary is required and must be a non-empty string")
    summary = rec["summary"] = plain_text.visible(summary)
    if not summary.strip() and status not in CLOSED_STATUSES:  # an older one can still be closed
        raise ValueError("summary holds no visible text")
    if len(summary) > MAX_SUMMARY_CHARS:
        raise ValueError(
            f"summary exceeds the {MAX_SUMMARY_CHARS}-character limit "
            f"({len(summary)}); record the detail in durable.md instead"
        )

    tags = rec.get("tags")
    if tags is not None:
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise ValueError(f"tags must be a list of strings, got {tags!r}")
        rec["tags"] = clean_tags(tags)

    source = rec.get("source")
    if source is not None and not isinstance(source, dict):
        raise ValueError(f"source must be a dict, got {type(source).__name__}")

    # Trust rules. Order matters: an inferred entry is refused before we ever
    # ask whether it has a source, so the diagnostic names the real problem.
    #
    # `source.auto` is the one exception, and it is a label rather than
    # evidence: curation writes it on every entry it accepts. Such an entry is
    # accepted while staying `inferred`, so nothing downstream can mistake it
    # for one a human confirmed, and `has_evidence` does not count the mark.
    if status == "accepted" and not is_auto_accepted(source):
        if confidence == "inferred":
            raise ValueError(
                "an inferred entry cannot be accepted directly; it stays "
                "proposed until review confirms it"
            )
        if not has_evidence(source):
            raise ValueError(
                "an accepted entry requires a source (commit/file/project) or "
                "an explicit manual confirmation"
            )

    ts = rec.get("ts")
    if not ts:
        rec["ts"] = format_ts(now)
    elif not isinstance(ts, str):
        raise ValueError(f"ts must be a string, got {type(ts).__name__}")

    _reject_secrets(rec)
    return rec


def one_line(value: object) -> str:
    """Stored text folded onto a single line (see `memory_context`)."""
    return " ".join(plain_text.visible(str(value)).split())


def clean_tags(tags: object) -> list[str]:
    """An entry's tags, each on a single line and none of them empty.

    For saving an entry and again for reading one, since the tags of older
    entries were stored as they came.
    """
    if not isinstance(tags, (list, tuple)):
        return []
    return [tag for tag in (one_line(t) for t in tags if isinstance(t, str)) if tag]


def for_display(value: object, clean: Callable[[str], str] = one_line) -> object:
    """A copy of stored data with `clean` applied to every string in it.

    Only for showing it: ids, paths and commits are looked up as recorded. A
    field name or an id that `clean` changes is spelled out in JSON instead,
    because without the difference it could be taken for another one.
    """
    if isinstance(value, str):
        return clean(value)
    if isinstance(value, dict):
        return {
            _spelled_out(name, clean): _spelled_out(item, clean) if name == "id" else for_display(item, clean)
            for name, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [for_display(item, clean) for item in value]
    return value


def _spelled_out(value: object, clean: Callable[[str], str]) -> object:
    """The value itself, or in JSON if `clean` would change it."""
    return value if for_display(value, clean) == value else json.dumps(value)


WRITE_LOCK_NAME = ".write.lock"
WRITE_LOCK_TIMEOUT_SECONDS = 30.0

# How long a process id in a lock file counts (see `_has_recent_id`).
ID_LOCK_SECONDS = 300

_IS_WINDOWS = os.name == "nt"


def _errnos(*names: str) -> frozenset[int]:
    """These error numbers, as far as this system has them."""
    return frozenset(getattr(errno, name) for name in names if hasattr(errno, name))


_LOCKED_BY_SOMEONE = _errnos("EACCES", "EAGAIN", "EWOULDBLOCK", "EDEADLK")
# EINVAL is what Windows makes of a drive that does not know the request.
_NO_SYSTEM_LOCKS = _errnos("ENOLCK", "ENOSYS", "EOPNOTSUPP", "ENOTSUP", "EINVAL")

# One entry per store this process has locked: (thread lock, holder depth).
# The OS lock is per process (and on Windows per handle), so threads and
# re-entrant callers are serialized here and only the outermost one touches it.
_process_locks: dict[str, threading.RLock] = {}
_process_locks_guard = threading.Lock()
_lock_depth: dict[str, int] = {}


def _try_os_lock(fd: int) -> bool:
    """Take an exclusive lock on byte 0 of `fd` if no one holds it.

    Any other failure is raised: a drive without locks must not look like a
    lock that someone else has.
    """
    try:
        if _IS_WINDOWS:
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in _LOCKED_BY_SOMEONE:
            return False
        raise
    return True


def _os_lock(fd: int, seconds: float) -> bool:
    """Wait up to `seconds` for an exclusive lock on byte 0 of `fd`."""
    deadline = time.monotonic() + seconds
    while not _try_os_lock(fd):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


def _os_unlock(fd: int) -> None:
    if _IS_WINDOWS:
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def _this_machine() -> bytes:
    """The mark of a lock file made on this machine. A hash, so it does not tell the name."""
    import socket

    return hashlib.sha256(os.fsencode(socket.gethostname())).hexdigest()[:16].encode("ascii")


def _has_recent_id(path: Path) -> bool:
    """Whether the file at `path` is a lock by existing, and not one left behind.

    Such a file has the id of its maker in it, but not the mark of this machine.
    It was made by a copy of the harness from before system locks, or on a drive
    without them, or on another machine: some shared drives keep system locks to
    each machine. Only the age counts, as it does for that copy. Looking for the
    process would not do: it may run on another machine, or in a container, that
    shares this folder.
    """
    mark = _this_machine()
    try:
        info = path.stat()
        age = time.time() - info.st_mtime
        if not info.st_size:
            # Just made, and the id follows. Some drives round file times to two seconds.
            return abs(age) < 3
        if age > ID_LOCK_SECONDS:
            return False
        # One too short to be marked is not opened: on Windows its maker could
        # not remove it meanwhile, and a copy from before system locks would fail.
        return info.st_size < len(mark) or not path.read_bytes().endswith(mark)
    except FileNotFoundError:
        return False
    except PermissionError:
        return True  # another user's, or on Windows one that its holder has locked


@contextmanager
def held_file(
    path: Path, in_use: Callable[[Path], bool] = _has_recent_id
) -> Iterator[bool]:
    """Hold `path` as a lock, or yield False when someone else does.

    The file is there while the lock is held, and a system lock on it shows
    that its maker still runs. The system frees that one when its holder ends,
    however it ends, so a file left behind is told from one in use at any age.

    A copy of the harness from before system locks may run beside this one. It
    holds the lock by the file existing and never looks for a system lock:
    `in_use` tells its file from one left behind. The same goes for a file from
    another machine, whose system lock may not be seen here. A drive without
    system locks is used the way that copy uses it, with only this process's id
    in the file.
    """
    maker = str(os.getpid()).encode("ascii")
    marked = maker + b" " + _this_machine()  # now, so that the file is not empty for long
    fd = _create_lock_file(path)
    # Asked before the file is opened: on Windows an open file cannot be
    # removed, and its holder may be about to do that.
    if fd is None and not in_use(path):
        _clear_left_behind(path, in_use)
        fd = _create_lock_file(path)
    if fd is None:
        yield False
        return
    try:
        # Another process may have the new file locked while it looks at it.
        locked = _lock_file(fd, 1.0)
        if locked is not False:
            os.write(fd, marked if locked else maker)
            with suppress(OSError):
                os.fsync(fd)  # some shared drives show it to other machines only then
        yield locked is not False and _is_at(fd, path)
    finally:
        # A file that stays is one left behind, which is no reason to fail here.
        with suppress(OSError):
            _remove_lock_file(fd, path)


def _open_lock_file(path: Path, flags: int = 0) -> int:
    """Open `path`, which Windows refuses while another process removes it."""
    deadline = time.monotonic() + 1.0
    while True:
        try:
            return os.open(path, os.O_RDWR | flags, 0o600)
        except PermissionError:
            if not _IS_WINDOWS or time.monotonic() >= deadline:
                raise
        time.sleep(0.01)


def _create_lock_file(path: Path) -> int | None:
    try:
        return _open_lock_file(path, os.O_CREAT | os.O_EXCL)
    except FileExistsError:
        return None


def _lock_file(fd: int, seconds: float) -> bool | None:
    """`_os_lock`, or None on a drive that has no system locks."""
    try:
        return _os_lock(fd, seconds)
    except OSError as exc:
        if exc.errno in _NO_SYSTEM_LOCKS:
            return None
        raise


def _clear_left_behind(path: Path, in_use: Callable[[Path], bool]) -> None:
    """Remove the lock file at `path` if its holder has ended."""
    try:
        fd = _open_lock_file(path)
    except FileNotFoundError:
        return
    except PermissionError:
        # Another user's file. Its system lock cannot be asked for, so the age
        # decides; to remove it takes only a right to the folder.
        if not in_use(path):
            path.unlink(missing_ok=True)
        return
    left_behind = False
    try:
        # Asked again, since another file may be there by now, and before locking
        # it: on Windows not even this process could read it afterwards.
        left_behind = not in_use(path) and _lock_file(fd, 0.0) is not False
    finally:
        if left_behind:
            _remove_lock_file(fd, path)
        else:
            _close_lock_file(fd)


def _is_at(fd: int, path: Path) -> bool:
    try:
        return os.path.samestat(os.fstat(fd), os.stat(path))
    except OSError:
        return False


def _close_lock_file(fd: int) -> None:
    with suppress(OSError):  # a drive without system locks has none to free
        _os_unlock(fd)
    os.close(fd)


def _remove_lock_file(fd: int, path: Path) -> None:
    """Remove the file open as `fd` from `path` and let go of its lock."""
    try:
        # While still locked: later on, the file at `path` may be someone else's.
        if not _IS_WINDOWS and _is_at(fd, path):
            path.unlink(missing_ok=True)
    finally:
        _close_lock_file(fd)
    if _IS_WINDOWS:
        # There, an open file cannot be removed. One that another process has open
        # stays, with a time that tells every version it is left behind.
        try:
            path.unlink(missing_ok=True)
        except OSError:
            long_ago = time.time() - 2 * ID_LOCK_SECONDS
            with suppress(OSError):
                os.utime(path, (long_ago, long_ago))


@contextmanager
def writer_lock(directory: Path) -> Iterator[None]:
    """Serialize id allocation and appends to one store, across processes.

    `next_entry_id` reads the inbox and `append_entries` writes it, so two
    writers that both read before either wrote handed out the same id. The
    lock is an OS advisory lock on ``<directory>/.write.lock`` (`msvcrt` on
    Windows, `fcntl` elsewhere), so a crashed holder frees it automatically and
    there is no stale-lock cleanup. Re-entrant within a thread, so a caller
    that reserves ids and then appends can hold it across both.
    """
    directory = Path(directory)
    # Create first, then resolve: the key must be the same for the outer call
    # and any nested one (`a/../store` resolves differently before and after it
    # exists, and a second key would try to take the OS lock this process holds).
    directory.mkdir(parents=True, exist_ok=True)
    key = str(directory.resolve())
    with _process_locks_guard:
        thread_lock = _process_locks.setdefault(key, threading.RLock())
    with thread_lock:
        depth = _lock_depth.get(key, 0)
        if depth:
            _lock_depth[key] = depth + 1
            try:
                yield
            finally:
                _lock_depth[key] -= 1
            return
        lock_path = directory / WRITE_LOCK_NAME
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT)
        except OSError as exc:
            # A store can ship `.write.lock` as a directory (or otherwise
            # unopenable); say which path to remove rather than failing every
            # write with a bare errno.
            raise OSError(
                f"cannot open the memory write lock at {lock_path} ({exc}); "
                "remove or replace that path"
            ) from exc
        try:
            try:
                locked = _os_lock(fd, WRITE_LOCK_TIMEOUT_SECONDS)
            except OSError as exc:
                raise OSError(
                    f"cannot lock {lock_path} ({exc}); the memory store is only written "
                    "on a drive with working file locks"
                ) from exc
            if not locked:
                raise TimeoutError(
                    f"timed out after {WRITE_LOCK_TIMEOUT_SECONDS:.0f}s waiting for the memory "
                    f"write lock ({WRITE_LOCK_NAME}); another writer is holding it"
                )
            _lock_depth[key] = 1
            try:
                yield
            finally:
                _lock_depth.pop(key, None)
                _os_unlock(fd)
        finally:
            os.close(fd)


def next_entry_id(directory: Path, now: datetime | None = None) -> str:
    """Return the next unused ``mem-YYYY-MM-DD-NNN`` id for `directory`.

    Scans existing entries for the same date and continues past the highest
    sequence number found, so ids stay unique within a store even when the
    inbox has been hand-edited.
    """
    now = now or datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    highest = 0
    for rec in iter_entries(directory):
        match = _ID_RE.match(str(rec.get("id", "")))
        if match and match.group(1) == day:
            highest = max(highest, int(match.group(2)))
    return f"mem-{day}-{highest + 1:03d}"


def append_entries(
    entries: Iterable[dict],
    directory: Path,
    now: datetime | None = None,
) -> int:
    """Validate and append `entries` as JSONL to ``<directory>/inbox.jsonl``.

    All entries are validated before anything is written -- a single invalid
    entry raises ValueError and nothing is appended, not even the directory.
    Entries without an `id` are assigned consecutive ids. Returns the number
    of entries written.
    """
    now = now or datetime.now(timezone.utc)
    normalized = [validate_entry(e, now=now) for e in entries]
    if not normalized:
        return 0

    day = now.strftime("%Y-%m-%d")
    directory = Path(directory)
    with writer_lock(directory):
        seed = _ID_RE.match(next_entry_id(directory, now=now))
        counter = int(seed.group(2)) if seed else 1
        for rec in normalized:
            if not rec.get("id"):
                rec["id"] = f"mem-{day}-{counter:03d}"
                counter += 1

        lines = "".join(json.dumps(rec, ensure_ascii=False) + "\n" for rec in normalized)
        with (directory / "inbox.jsonl").open("ab+") as fh:
            # A write cut short leaves half a line. Ending it first keeps this
            # record whole; the half line is skipped by every reader.
            if fh.seek(0, os.SEEK_END):
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    lines = "\n" + lines
            fh.write(lines.encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
    return len(normalized)


def read_lines(directory: Path) -> list[str]:
    """Every non-blank raw line of ``<directory>/inbox.jsonl``, verbatim.

    Deliberately does no parsing: a caller that intends to rewrite the file
    needs to see the lines `iter_entries` filters out (malformed JSON, a
    future schema version) so it can carry them across untouched instead of
    silently deleting them. An unreadable or missing file yields ``[]``.

    Split on line feeds alone: a string may hold U+2028 and other characters
    `str.splitlines` would also break at. A byte that is not UTF-8 becomes a
    lone surrogate, which `write_lines` turns back into that byte.
    """
    path = Path(directory) / "inbox.jsonl"
    if not path.is_file():
        return []
    try:
        text = path.read_bytes().decode("utf-8", errors="surrogateescape")
    except OSError:
        return []
    return [line for line in text.split("\n") if line.strip()]


def is_utf8(line: str) -> bool:
    """Whether a line from `read_lines` held only UTF-8. Changing the entry on
    any other line would lose the bytes its letters are made of."""
    try:
        line.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def write_lines(lines: Iterable[str], directory: Path) -> int:
    """Atomically replace ``<directory>/inbox.jsonl`` with `lines`.

    Written to a temp sibling and `replace`d in one step -- the same
    temp-then-replace shape `save_registry` uses. A concurrent reader
    therefore sees either the entire old file or the entire new one, never a
    half-rewritten inbox, and a crash mid-write leaves the original intact.

    The sibling comes from `atomic_sibling` rather than a name derived from
    the destination: two writers rewriting one inbox otherwise share a single
    `inbox.jsonl.tmp` and interleave their lines into it.

    A line the file already has keeps its bytes, whatever their encoding. A
    new line has to be UTF-8, or ValueError is raised and nothing is written.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "inbox.jsonl"
    present = set(read_lines(directory))
    written = 0
    with atomicwrite.atomic_sibling(path) as tmp:
        with tmp.open("wb") as fh:
            for line in lines:
                fh.write(line.encode("utf-8", errors="surrogateescape" if line in present else "strict"))
                fh.write(b"\n")
                written += 1
    return written


def rewrite_entries(
    entries: Iterable[dict],
    directory: Path,
    now: datetime | None = None,
) -> int:
    """Validate `entries` and atomically replace the inbox with them.

    The append path (`append_entries`) is the normal way in; this is the
    narrow exception review needs, because a status transition edits a record
    that is already on disk. Every entry is validated *before* anything is
    written, so one bad record leaves the existing file untouched.

    Unlike `append_entries` this does NOT allocate ids: a rewrite operates on
    records that already have one, and inventing ids here would silently
    renumber the store. An entry without an `id` raises ValueError.

    Note that this drops any line `iter_entries` could not parse. Callers that
    must preserve unparseable lines should splice at the line level with
    `read_lines`/`write_lines` instead.
    """
    now = now or datetime.now(timezone.utc)
    normalized = [validate_entry(e, now=now) for e in entries]
    missing = [r for r in normalized if not r.get("id")]
    if missing:
        raise ValueError(
            f"rewrite_entries requires every entry to carry an id "
            f"({len(missing)} without one); use append_entries to add new records"
        )
    return write_lines(
        (json.dumps(rec, ensure_ascii=False) for rec in normalized), directory
    )


def parse_entry(line: str) -> dict | None:
    """The entry on one inbox line as readers get it, or None when the line is
    malformed or of an unknown schema version. Bytes that are not UTF-8 read as
    U+FFFD, which can be printed, hashed and indexed."""
    line = line.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")
    try:
        rec = json.loads(line.strip())
    except json.JSONDecodeError:
        return None
    if not isinstance(rec, dict) or rec.get("schema") != SCHEMA_VERSION:
        return None
    if rec.get("tags"):
        rec["tags"] = clean_tags(rec["tags"])
    return rec


def iter_entries(
    directory: Path,
    type: str | None = None,
    status: str | None = None,
    scope: str | None = None,
) -> Iterator[dict]:
    """Yield parsed, schema-valid entries from ``<directory>/inbox.jsonl`` in
    on-disk line order.

    Malformed lines (bad JSON, wrong type, unknown schema version) are
    silently skipped -- never raised -- so one corrupt line never blocks
    reading the rest of the store.
    """
    for line in read_lines(directory):
        rec = parse_entry(line)
        if rec is None:
            continue
        if type is not None and rec.get("type") != type:
            continue
        if status is not None and rec.get("status") != status:
            continue
        if scope is not None and rec.get("scope") != scope:
            continue
        yield rec


# --- machine registry -----------------------------------------------------


def _registry_path() -> Path:
    return machine_memory_dir() / "registry.json"


def _restrict_permissions(path: Path) -> None:
    """Best-effort user-only permissions; a no-op where unsupported."""
    try:
        os.chmod(path, 0o700)
    except (OSError, NotImplementedError):
        pass


def load_registry() -> dict:
    """Return the machine project registry, or an empty one.

    A missing, unreadable, or corrupt registry yields an empty registry
    rather than raising -- memory must degrade to reduced functionality, not
    data loss.
    """
    path = _registry_path()
    empty: dict = {"schema": SCHEMA_VERSION, "projects": {}}
    if not path.is_file():
        return empty
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return empty
    if not isinstance(data, dict) or not isinstance(data.get("projects"), dict):
        return empty
    return data


def save_registry(registry: dict) -> None:
    """Write the registry atomically (temp file + replace).

    One registry serves every enrolled project, so two `init` or `enroll`
    runs in different projects can reach this at once -- the case a shared
    `registry.json.tmp` would corrupt. `atomic_sibling` gives each its own.
    """
    directory = machine_memory_dir()
    directory.mkdir(parents=True, exist_ok=True)
    _restrict_permissions(directory)
    path = _registry_path()
    with atomicwrite.atomic_sibling(path) as tmp:
        tmp.write_text(
            json.dumps(registry, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )


def project_id_for(project_root: Path) -> str:
    """Return a stable, readable id for `project_root`.

    Derived from the directory name plus a short digest of the resolved path,
    so it survives repeated init and distinguishes same-named projects in
    different locations.
    """
    resolved = Path(project_root).resolve()
    slug = re.sub(r"[^a-z0-9]+", "-", resolved.name.lower()).strip("-") or "project"
    # A name may hold a lone surrogate; every other path hashes as plain UTF-8.
    digest = hashlib.sha256(str(resolved).encode("utf-8", "surrogatepass")).hexdigest()[:8]
    return f"{slug}-{digest}"


def is_enrolled(project_root: Path) -> bool:
    """Whether this machine's registry lists `project_root`.

    A ``.agent-harness/`` directory proves nothing: it lives inside the
    project tree, so a cloned repository can ship one holding any text and
    any ``status``. The registry lives under the user's home, which a
    repository cannot write, so membership is the only evidence that *this
    machine's operator* ran init/enroll for this checkout. Anything that
    injects stored memory into a session must ask this first.
    """
    return project_id_for(project_root) in load_registry()["projects"]


def is_trusted_store(project_root: Path) -> bool:
    """Enrolled on this machine AND not committed to git.

    The one question every reader of stored memory must ask: enrollment says
    this machine's operator set the project up, and "not tracked" says the
    store's contents were not shipped by the repository (a tracked
    `.agent-harness/` arrives with a clone and can hold any text and status).
    """
    return is_enrolled(project_root) and not tracked_memory_files(project_root)


def trust_established(project_root: Path) -> bool:
    """`is_trusted_store`, but failing closed when git cannot answer.

    `is_trusted_store` reads a failed git call (timeout, missing binary,
    non-zero exit) as "nothing tracked": right for deciding whether to show
    stored notes, where the worst case is a note the operator can see came
    from the store. Accepting entries without a person is different -- a
    store that may have arrived in a commit must not be promoted because git
    happened not to reply. A project outside any repository is still
    trusted: there is nothing git could be tracking.
    """
    return is_enrolled(project_root) and inspect_tracked_files(project_root, ".agent-harness") == ()


def register_project(project_root: Path, now: datetime | None = None) -> str:
    """Record `project_root` in the machine registry and return its id.

    Upsert semantics: `first_seen` is kept from any existing record so the
    registry preserves when a project was first met, while `last_seen` always
    advances to `now`. The write goes through `save_registry`, so it is
    atomic.
    """
    now = now or datetime.now(timezone.utc)
    resolved = Path(project_root).resolve()
    project_id = project_id_for(resolved)
    registry = load_registry()
    stamp = format_ts(now)
    existing = registry["projects"].get(project_id, {})
    registry["projects"][project_id] = {
        **existing,
        "path": str(resolved),
        "name": one_line(resolved.name),
        "first_seen": existing.get("first_seen", stamp),
        "last_seen": stamp,
    }
    save_registry(registry)
    return project_id


def touch_project(project_root: Path, now: datetime | None = None) -> bool:
    """Refresh `last_seen` for an already-registered project.

    Returns True when the registry was updated. Unlike `register_project`
    this never adds a record: touching is a side effect of ordinary commands
    that run in whatever directory the operator happens to be in, and
    enrolling every such directory would fill the registry with noise. Only
    `init`/`enroll` decide what belongs in it.

    Registry upkeep must never be the reason a read-only command fails, so a
    store that cannot be written (read-only home, vanished directory) is
    reported as "not touched" rather than raised.
    """
    project_id = project_id_for(project_root)
    registry = load_registry()
    record = registry["projects"].get(project_id)
    if not isinstance(record, dict):
        return False
    stamp = format_ts(now or datetime.now(timezone.utc))
    if record.get("last_seen") == stamp:
        return False
    record["last_seen"] = stamp
    try:
        save_registry(registry)
    except OSError:
        return False
    return True


@dataclass(frozen=True)
class PruneResult:
    """Outcome of `prune_registry`.

    `removed` holds `(project_id, path, reason)` triples in registry order so
    a caller can report exactly what went and why; `kept` is what survived.
    """

    removed: tuple[tuple[str, str, str], ...]
    kept: tuple[str, ...]
    dry_run: bool

    @property
    def changed(self) -> bool:
        return bool(self.removed)


def prune_registry(
    ids: Iterable[str] = (), dry_run: bool = False
) -> PruneResult:
    """Drop registry records whose path is gone, plus the named `ids`.

    A record is stale when its recorded `path` no longer resolves to an
    existing directory -- the project was deleted, renamed, or lived on a
    drive that is not mounted. Named ids are removed regardless of whether
    their path still exists, which is how an operator retires a project they
    keep on disk but no longer want memory to reason about.

    Raises `LookupError` when a named id is not in the registry: silently
    succeeding on a typo would report "nothing to do" for a project the
    operator believes they just retired.
    """
    named = list(dict.fromkeys(ids))
    registry = load_registry()
    projects = registry["projects"]

    unknown = [pid for pid in named if pid not in projects]
    if unknown:
        raise LookupError(
            "not in the registry: " + ", ".join(sorted(unknown))
        )

    removed: list[tuple[str, str, str]] = []
    kept: list[str] = []
    for project_id, record in projects.items():
        path = str(record.get("path", "")) if isinstance(record, dict) else ""
        if project_id in named:
            removed.append((project_id, path, "named"))
        elif not path or not Path(path).is_dir():
            removed.append((project_id, path, "missing"))
        else:
            kept.append(project_id)

    if removed and not dry_run:
        registry["projects"] = {
            pid: rec for pid, rec in projects.items() if pid in set(kept)
        }
        save_registry(registry)

    return PruneResult(
        removed=tuple(removed), kept=tuple(kept), dry_run=dry_run
    )


# --- project initialization ----------------------------------------------

_SCOPE_TEMPLATE = """# Project scope

> Read by `agent-harness-memory` to detect scope drift. Keep it short and
> concrete; every line here is something an agent will be held to.

## Purpose

_What this project is for._

## Boundaries

_What is in scope._

## Exclusions

_What is explicitly out of scope._

## Acceptance criteria

_How we know a change is done and safe._

## Active objective

_The one thing currently being worked on._
"""

_ACTIVE_TEMPLATE = """# Active memory

> Bounded working context, rewritten by `agent-harness-memory compact`.
> Hand edits are preserved until the next compaction.

## Current phase

_Not set yet._

## Open work

_None recorded._

## Blockers

_None recorded._

## Recent accepted decisions

_None yet._
"""

_DURABLE_TEMPLATE = """# Durable project memory

> Stable knowledge promoted from weekly compaction: architecture,
> conventions, confirmed decisions, milestones, recurring lessons, and
> unresolved risks. Entries are superseded, never silently rewritten.
"""


def init_project(project_root: Path, now: datetime | None = None) -> InitResult:
    """Create the project memory layout and register the project.

    Idempotent: existing files are never overwritten, so re-running after
    hand-editing `scope.md` preserves the edits. Returns the stable project
    id and the list of paths newly created.
    """
    now = now or datetime.now(timezone.utc)
    root = Path(project_root)
    base = root / ".agent-harness"
    memory = base / "memory"
    archive = memory / "archive"

    created: list[str] = []
    for directory in (base, memory, archive):
        if not directory.exists():
            created.append(directory.relative_to(root).as_posix())
        directory.mkdir(parents=True, exist_ok=True)

    for path, template in (
        (base / "scope.md", _SCOPE_TEMPLATE),
        (memory / "active.md", _ACTIVE_TEMPLATE),
        (memory / "durable.md", _DURABLE_TEMPLATE),
    ):
        if not path.exists():
            path.write_text(template, encoding="utf-8")
            created.append(path.relative_to(root).as_posix())

    project_id = register_project(root, now=now)
    exclude = ensure_git_exclude(root)

    return InitResult(
        project_id=project_id, root=root, created=tuple(created), exclude=exclude
    )


# --- git exclusion ---------------------------------------------------------

# The directory name as it appears in git pattern files. No leading slash so
# it also covers a project enrolled from a subdirectory of a larger repo, and
# the trailing slash so only a directory of that name is matched.
EXCLUDE_LINE = ".agent-harness/"

_EXCLUDE_COMMENT = (
    "# agent-harness memory is machine-local, never shared through git (ADR 0004)"
)

# The code graph's output directory (`graph_location.GRAPH_RELATIVE_PATH`'s
# parent). Rebuilt per machine, so it is kept out of git the same private way.
GRAPH_EXCLUDE_LINE = "graphify-out/"

_GRAPH_EXCLUDE_COMMENT = (
    "# agent-harness code graph is rebuilt per machine, never shared through git"
)


# Git sets these for its hooks and aliases, and people set them too. They name the repository,
# or the index, that git answers about, whatever the folder it is asked about belongs to.
_NAMES_A_REPOSITORY = frozenset({"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"})

# The last one makes git read a pattern as a plain path.
_NOT_FOR_GIT = _NAMES_A_REPOSITORY | {"GIT_LITERAL_PATHSPECS"}


def _named_repository() -> dict[str, str]:
    """The variables in the environment that name a repository for git, {} as
    a rule. Where a checkout has no ``.git``, or one that names a folder of
    another machine (a linked worktree in a container), they make git work."""
    return {name: value for name, value in os.environ.items() if name in _NAMES_A_REPOSITORY}


def _git_stdout(directory: Path, *args: str, **settings: str) -> str | None:
    """Run one fixed-shape git command; stdout on success, None otherwise.
    `settings` are further environment variables for it. Without any, the
    answer is about the repository around `directory`.

    ``stdin=DEVNULL`` matters: `init_project` also runs in the SessionStart
    hook, whose stdin is a live pipe. A git child that inherits it blocks until
    the timeout instead of returning at once.
    A missing git binary, a timeout, or a non-zero exit all read as "no
    answer" -- memory setup must never depend on git being present.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            # Git prints paths as UTF-8. `text=True` alone decodes with the
            # locale codec (cp1252 on Windows), which turned a non-ASCII
            # project path into mojibake and pointed the exclude write at a
            # directory that does not exist.
            text=True,
            encoding="utf-8",
            errors="replace",
            env={name: value for name, value in os.environ.items() if name not in _NOT_FOR_GIT} | settings,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def git_common_dir(project_root: Path) -> Path | None:
    """The repository's common git directory for `project_root`, or None.

    Resolved through git rather than assumed to be ``<root>/.git`` because
    ``.git`` is a *file* in a linked worktree or a submodule, pointing at the
    real directory. ``info/exclude`` is read from the common directory, so a
    worktree's exclusion is written where every worktree of that repository
    will honour it. Returns None when neither `project_root` nor a folder
    above it has a ``.git`` entry (no git process is started for that), or git
    cannot resolve the one there is.
    """
    checkout = _enclosing_checkout(project_root)
    if checkout is None:
        return None
    query = ("rev-parse", "--git-common-dir")
    out = _git_stdout(checkout, *query)
    if not out and (checkout / ".git").is_dir():
        # Git is missing, or refuses a repository of another user. A clone's own `.git` is the answer.
        out = ".git"
    if not out and (named := _named_repository()):
        out = _git_stdout(checkout, *query, **named)
    return (checkout / out).resolve() if out else None


def _read_patterns(path: Path) -> str:
    """The text of a git pattern file, "" when there is none. It is only
    searched for a line, so bytes that are not UTF-8 are kept the way Python
    keeps them in a file name. Line ends are kept too: a bare CR ends no line for git."""
    return path.read_bytes().decode("utf-8", errors="surrogateescape") if path.is_file() else ""


# Characters of a folder's name that mean something else in a pattern. A line end cannot be
# written there at all, but `?` stands for any character.
_PATTERN_ESCAPES = str.maketrans({"\\": "\\\\", "*": "\\*", "?": "\\?", "[": "\\[", "\n": "?"})


def _place(project_root: Path, checkout: Path) -> str:
    """Where a project sits in its checkout, as a git pattern names it: ""
    for the top folder, else a path such as ``apps/web/``."""
    path = Path(project_root).resolve().relative_to(checkout).as_posix()
    return "" if path == "." else f"{path.translate(_PATTERN_ESCAPES)}/"


def _exclusion_present(text: str, name: str, place: str) -> bool:
    """Whether some line of a git pattern file already covers the directory
    `name` of the project at `place` (see `_place`), in any of the spellings
    git treats the same way (with or without a trailing slash). Of the blanks
    around a pattern git drops only the spaces behind it.

    A slash in front or in the middle ties a pattern to one place in the
    repository, so such a line counts only when it is the project's."""
    spellings = {name, f"{place}{name}", f"/{place}{name}"}
    return any(raw.removesuffix("\r").rstrip(" ").removesuffix("/") in spellings for raw in text.split("\n"))


def ensure_git_exclude(
    project_root: Path,
    line: str = EXCLUDE_LINE,
    comment: str = _EXCLUDE_COMMENT,
    *,
    everywhere: bool = True,
) -> ExcludeResult:
    """Make sure the repository around `project_root` ignores ``.agent-harness/``
    -- or, given `line` and `comment`, another directory the harness writes
    beside the project (enroll passes ``graphify-out/`` this way).

    The one line covers every project in the repository. With `everywhere`
    off, the line for a project below the top folder names that project's
    directory alone.

    The line goes into the repository's private ``.git/info/exclude`` and
    never into ``.gitignore``: the exclusion itself must not surface as a
    diff in anyone else's work, which a shared ``.gitignore`` edit would.
    Idempotent -- an existing line, however spelled, is left alone and the
    file is otherwise untouched. A project that is not in a git repository
    gets ``not-git`` and nothing on disk changes.

    Never raises. Memory storage must exist even when the exclude file cannot
    be written (read-only checkout, odd permissions) or git does not say where
    it is; the failure is reported in the result for the caller to surface as
    a note.
    """
    checkout = _enclosing_checkout(project_root)
    if checkout is None:
        return ExcludeResult("not-git")
    git_dir = git_common_dir(project_root)
    if git_dir is None:
        note = f"git gives no answer about the repository in {checkout}: `git status` there shows why"
        return ExcludeResult("failed", note=note)

    exclude = git_dir / "info" / "exclude"
    if not everywhere:
        # A line for one place counts from git's top folder, and `core.worktree` can make that another one.
        where = _git_stdout(Path(project_root), "rev-parse", "--is-inside-work-tree", "--show-cdup") or ""
        inside, _, up = where.partition("\n")
        if inside == "true":
            checkout = (Path(project_root).resolve() / up).resolve()
    place = _place(project_root, checkout)
    try:
        existing = _read_patterns(exclude)
        if _exclusion_present(existing, line.rstrip("/"), place):
            return ExcludeResult("present", exclude)
        exclude.parent.mkdir(exist_ok=True)  # and no more: git's own folder has to be there
        if place and not everywhere:
            line = f"/{place}{line}"
        with exclude.open("a", encoding="utf-8", errors="surrogateescape") as fh:
            if existing and not existing.endswith("\n"):
                fh.write("\n")
            fh.write(f"{comment}\n{line}\n")
    except (OSError, ValueError) as exc:  # ValueError: a folder's name that has no UTF-8 form
        return ExcludeResult("failed", exclude, f"could not update {exclude}: {exc}")
    return ExcludeResult("added", exclude, line=line)


def repair_git_exclude(project_root: Path) -> bool:
    """Add the exclusion to a project that was enrolled without it; True when
    the line was written.

    `init_project` writes the line once. It is missing where a project was
    enrolled in a subdirectory before those were covered, or before its
    repository was created, and where the repository was cloned again since.

    Runs each time the harness is used for a project, so the usual answer, the
    line is there, must be cheap: in a clone it takes no git process. Nothing
    is written for a store that is not trusted (`is_trusted_store`): one this
    machine never enrolled, or one git tracks, which its readers report. Nor
    where a link leads out of git's own folder, perhaps to a file that the
    repository tracks. Never raises; see `ensure_git_exclude`.
    """
    root = Path(project_root)
    checkout = _enclosing_checkout(root)
    if checkout is None:
        return False
    # Only where `.git` is a file does git have to say what it points to.
    git_dir = checkout / ".git" if (checkout / ".git").is_dir() else git_common_dir(root)
    if git_dir is None:
        return False
    exclude = git_dir / "info" / "exclude"
    try:
        patterns = _read_patterns(exclude)
    except OSError:
        patterns = ""
    if _exclusion_present(patterns, EXCLUDE_LINE.rstrip("/"), _place(root, checkout)):
        return False
    if not os.path.lexists(Path(os.path.realpath(exclude)).parent.parent / "HEAD"):
        return False
    return is_trusted_store(root) and ensure_git_exclude(root).changed


def ensure_graph_git_exclude(project_root: Path) -> ExcludeResult:
    """List ``graphify-out/`` in the repository's ``.git/info/exclude``.

    The single path through which enroll and install keep the graph's build
    output out of git -- never through ``.gitignore``, for ADR 0004's reason.
    Returns ``tracked`` without writing when git already tracks anything
    under ``graphify-out/``: that project has chosen to commit its graph,
    and an exclude line would only hide newly added outputs from the people
    reviewing them. Another project of the repository may have chosen that
    too, so below the top folder the line names this project's graph alone.
    Graph health never depends on this line -- `graph_location.git_is_dirty`
    ignores the directory either way.

    Never raises; see `ensure_git_exclude`.
    """
    name = GRAPH_EXCLUDE_LINE.rstrip("/")
    # What counts is the repository that gets the line: the one around the project, if git reads it.
    tracked = _listing_around(project_root, name)
    if tracked is None:
        tracked = inspect_tracked_files(project_root, name)
    if tracked is None and _enclosing_checkout(project_root):
        note = f"git does not say whether it tracks {GRAPH_EXCLUDE_LINE}: `git status` in the project shows why"
        return ExcludeResult("failed", note=note)
    if tracked:
        return ExcludeResult("tracked")
    return ensure_git_exclude(project_root, GRAPH_EXCLUDE_LINE, _GRAPH_EXCLUDE_COMMENT, everywhere=False)


def tracked_memory_files(project_root: Path) -> tuple[str, ...]:
    """Paths under ``.agent-harness/`` that git currently tracks (or has
    staged), relative to `project_root`; empty when none or not a repo.

    An exclude line only keeps *untracked* files out of git. A directory
    that was committed before the exclusion existed stays tracked until
    someone runs ``git rm -r --cached .agent-harness`` -- a visible history
    change this module deliberately never performs on the caller's behalf.
    """
    return tracked_files(project_root, ".agent-harness")


def tracked_files(project_root: Path, relative_dir: str) -> tuple[str, ...]:
    """Paths under `relative_dir` (relative to `project_root`) that git
    currently tracks or has staged; empty when none, not a repo or no answer."""
    return inspect_tracked_files(project_root, relative_dir) or ()


def _inside_git_repository(directory: Path) -> bool:
    """Whether `directory` or one of its parents has a ``.git`` entry (a
    directory, or the file a linked worktree or submodule carries)."""
    current = Path(directory).resolve()
    return any(os.path.exists(candidate / ".git") for candidate in (current, *current.parents))


def _enclosing_checkout(directory: Path) -> Path | None:
    """The top folder of the checkout `directory` is in, else None. The search
    is git's: a ``.git`` directory without a ``HEAD`` (which may be a link that
    leads to no file) is passed over, and ``GIT_CEILING_DIRECTORIES`` ends it."""
    current = Path(directory).resolve()
    ceilings = os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep)
    limits = {Path(os.path.realpath(ceiling)) for ceiling in ceilings if os.path.isabs(ceiling)}
    for folder in (current, *current.parents):
        if folder in limits and folder != current:
            return None
        if os.path.isfile(folder / ".git") or os.path.lexists(folder / ".git" / "HEAD"):
            return folder
    return None


def _listing(project_root: Path, relative_dir: str, **settings: str) -> tuple[str, ...] | None:
    """What git tracks under `relative_dir`, or None when it gives no answer."""
    # `:(icase)`: a clone on a case-insensitive filesystem can ship
    # `.AGENT-HARNESS/` and still be read as `.agent-harness/`; a literal
    # pathspec would not list it.
    out = _git_stdout(project_root, "ls-files", "-z", "--", f":(icase){relative_dir}", **settings)
    return None if out is None else tuple(p for p in out.split("\0") if p)


def _listing_around(project_root: Path, relative_dir: str) -> tuple[str, ...] | None:
    """`_listing` of the repository around the project, past a limit someone set
    for git's search or the edge of a file system. ``()`` outside every one."""
    if not _inside_git_repository(project_root):
        return ()
    return _listing(project_root, relative_dir, GIT_CEILING_DIRECTORIES="", GIT_DISCOVERY_ACROSS_FILESYSTEM="1")


def inspect_tracked_files(project_root: Path, relative_dir: str) -> tuple[str, ...] | None:
    """`tracked_files`, except that it says when it could not find out.

    Returns ``()`` when the project is outside any repository or git lists
    nothing, the tracked paths when it lists some, and None when the project
    is inside a repository and git gave no answer.

    What any repository tracks came with it, so the question goes to the one
    around the project, and also to one that the environment names. Inside a
    checkout that one has to answer too: git works with it here.
    """
    around = _listing_around(project_root, relative_dir)
    named = _named_repository()
    if around or not named:
        return around
    also = _listing(project_root, relative_dir, **named)
    return () if also is None and not _inside_git_repository(project_root) else also
