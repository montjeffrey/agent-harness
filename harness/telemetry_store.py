"""Local-only, never-transmitted telemetry event store.

One JSON object per line (JSONL), UTF-8, appended to month-sharded files
under ``~/.agent-harness/telemetry/events-YYYYMM.jsonl``. Nothing in this
module opens a network socket, and no record is ever deleted automatically
in this phase (retention policy: none yet -- left for a future phase).

Schema (version 2) -- one JSON object per line:

    schema          int, required; ``2`` for new records, ``1`` still read
    ts              str, required, ISO 8601 UTC with a ``Z`` suffix
    agent           str, required, one of AGENTS
    event           str, required, one of EVENTS
    project         str | None, optional
    session_id      str | None, optional
    input_tokens    int, optional -- omitted (not zero) when unknown
    output_tokens   int, optional -- omitted (not zero) when unknown
    cost_usd        float, optional -- only when the source reports cost
                    directly; this toolkit never estimates cost from a
                    price table
    model           str, optional
    limit_remaining int | float, optional
    limit_kind      str, optional ("requests" | "tokens" | "percent") --
                    required whenever limit_remaining is present
    source          str, optional -- local file path only

Added in version 2, all optional, so a version-1 record is still a valid
version-2 record once its ``schema`` number is ignored:

    machine            str -- random id from ``~/.agent-harness/machine.json``
                       (see `machine_identity`); never the hostname
    cache_write_tokens int -- the part of ``input_tokens`` written to cache
    cache_read_tokens  int -- the part of ``input_tokens`` read from cache
    tool_calls         int -- tool_use blocks in the response
    harness_tool_calls int -- the subset named ``mcp__agent-harness__*``
    harness_tools      dict[str, int] -- that subset by short tool name
                       (``memory_remember``), omitted when empty
    subagent           bool -- ``true`` for a subagent turn, omitted otherwise

``input_tokens`` keeps its version-1 meaning: every input token of the turn,
cached or not. The cache fields split it rather than add to it, so a
version-1 reader summing ``input_tokens`` gets the same total as before.

Unknown extra fields on a record are preserved (forward-compat for a future
schema version); readers skip any record whose ``schema`` is not a version
this module understands, and skip malformed lines outright, rather than
raising -- a corrupt or partially-written line must never crash a reader.

Config files elsewhere in this toolkit (``~/.agent-harness/config.json``)
get an ownership/permission trust check because their content can drive
shell execution (`key_command`). Telemetry files carry no such risk -- they
are only ever read and written as inert JSON by this module -- so no trust
check is performed here.
"""

from __future__ import annotations

import json
import os
import secrets
from collections.abc import Iterable, Iterator
from datetime import datetime, timezone
from pathlib import Path

from harness import atomicwrite

SCHEMA_VERSION = 2

# Every version a reader in this module accepts. Version 2 only added
# optional fields, so nothing reads differently between the two.
SUPPORTED_SCHEMAS: tuple[int, ...] = (1, 2)

_COUNT_FIELDS: tuple[str, ...] = (
    "cache_write_tokens",
    "cache_read_tokens",
    "tool_calls",
    "harness_tool_calls",
)

AGENTS: tuple[str, ...] = ("claude-code", "codex", "gemini")

EVENTS: tuple[str, ...] = (
    "session_start",
    "session_end",
    "usage",
    "rate_limit",
    "collector_error",
)

_VALID_LIMIT_KINDS: tuple[str, ...] = ("requests", "tokens", "percent")


def telemetry_dir() -> Path:
    """Root directory for all telemetry files, created lazily on first write."""
    return Path.home() / ".agent-harness" / "telemetry"


def machine_path() -> Path:
    return Path.home() / ".agent-harness" / "machine.json"


def _read_machine_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not data["id"]:
        return None
    return data


def _write_machine_file(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomicwrite.atomic_sibling(path) as tmp:
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def machine_identity(create: bool = True) -> dict | None:
    """This machine's telemetry identity: ``{"id": ..., "label": ...}``.

    The id is random, made once and kept in `machine_path()`. It is never
    derived from the hostname, user name or hardware, because exported
    records leave this machine (to a synced folder) and the id is all that
    has to tie them together. `label` is whatever the user set with
    `set_machine_label`, or absent.

    Returns None only when `create` is False and no identity exists yet.
    """
    path = machine_path()
    data = _read_machine_file(path)
    if data is not None or not create:
        return data
    data = {"id": "m-" + secrets.token_hex(6), "created": format_ts(datetime.now(timezone.utc))}
    _write_machine_file(path, data)
    return data


def set_machine_label(label: str | None) -> dict:
    """Set (or, with a blank `label`, clear) the user label on this machine."""
    data = dict(machine_identity(create=True) or {})
    label = (label or "").strip()
    if label:
        data["label"] = label
    else:
        data.pop("label", None)
    _write_machine_file(machine_path(), data)
    return data


def export_target() -> Path | None:
    """The folder the daily background run exports to, or None (opt-in).

    Kept in `machine_path()` beside the id and label: it is a fact about
    this machine (each machine's synced folder sits at its own path), and
    it is never copied into an export, whose card is built from the id and
    label alone.
    """
    data = _read_machine_file(machine_path()) or {}
    value = data.get("export_to")
    return Path(value) if isinstance(value, str) and value.strip() else None


def set_export_target(path: str | os.PathLike | None) -> dict:
    """Set (or, with a blank `path`, clear) this machine's export target.

    Stored absolute: the background run starts in whatever directory the
    session did, so a relative path would point somewhere new every day.
    """
    data = dict(machine_identity(create=True) or {})
    text = str(path or "").strip()
    if text:
        data["export_to"] = os.path.abspath(os.path.expanduser(text))
    else:
        data.pop("export_to", None)
    _write_machine_file(machine_path(), data)
    return data


KEY_SALT_BYTES = 32


def key_salt_path() -> Path:
    """The secret that keys exported project names (see `telemetry_export`).

    It sits beside `machine_path()`, outside the telemetry folder and never
    inside an export: anyone who can read the synced export folder must not
    hold it, or they could test guessed project names against the keys.
    """
    return Path.home() / ".agent-harness" / "project-key-salt"


class KeySaltError(Exception):
    """The salt cannot be used: its file is damaged, went missing after it was
    made, or cannot be written. It is never silently replaced: a new salt
    would stop this machine's keys matching the others'."""


def key_cache_path() -> Path:
    """The local cache of project sources (see `telemetry_export.ProjectKeys`)."""
    return telemetry_dir() / "project_keys.json"


def key_salt_marker_path() -> Path:
    """An empty file written once a salt exists on this machine.

    It outlives the salt file, so a salt that later goes missing is known to
    be lost rather than never made. It holds nothing secret.
    """
    path = key_salt_path()
    return path.with_name(path.name + ".made")


def _mark_salt_made(required: bool = False) -> None:
    """Write the marker. When the salt was just made or set (`required`), a
    marker that cannot be written is reported, because without it a later
    loss of the salt could go unnoticed; on a plain read it is best effort."""
    marker = key_salt_marker_path()
    try:
        if not marker.exists():
            marker.touch()
    except OSError as exc:
        if required:
            raise KeySaltError(
                f"the project-key salt is in place, but its marker {marker} could not be written ({exc}); "
                "fix that and create it as an empty file, so that a later loss of the salt is noticed"
            ) from None


def _lost_salt_evidence() -> tuple[str, bool] | None:
    """Why a missing salt counts as lost, or None when none was ever made.

    Returns ``(reason, known)``. Known evidence is the marker file, or a
    non-empty ``sources`` map in the key cache: a project's source is cached
    only after the salt for its key was obtained. The unsalted ``keys``
    format, an empty ``sources`` map and a cache that is not JSON are not
    evidence. A marker or cache that cannot be opened right now (locked, no
    permission) also stops a new salt, with ``known`` False: not being able
    to tell is not a first use, and not a reason to delete anything either.
    """
    try:
        os.stat(key_salt_marker_path())
        return "one was made or set on this machine before", True
    except FileNotFoundError:
        pass
    except OSError as exc:
        return f"its marker file cannot be checked ({exc})", False
    try:
        data = json.loads(key_cache_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"the key cache cannot be read right now ({exc})", False
    except ValueError:
        return None
    sources = data.get("sources") if isinstance(data, dict) else None
    if isinstance(sources, dict) and sources:
        return "this machine has already exported keys made with one", True
    return None


def _salt_write_failed(path: Path, exc: OSError) -> str:
    return (
        f"could not write the project-key salt at {path} ({exc}); make sure that path is a regular file "
        "this user can write (remove a folder or release a lock there), then run again"
    )


def parse_key_salt(text: str) -> bytes:
    """`text` as a salt: exactly 64 hex characters, a BOM and blanks allowed.

    Raises ValueError on anything else. The message never quotes `text`.
    """
    text = (text or "").lstrip("\ufeff").strip()
    try:
        salt = bytes.fromhex(text)
    except ValueError:
        raise ValueError("the salt must be hex") from None
    if len(salt) != KEY_SALT_BYTES:
        raise ValueError(f"the salt must be {KEY_SALT_BYTES * 2} hex characters ({KEY_SALT_BYTES} bytes)")
    if len(set(salt)) == 1:
        raise ValueError("the salt must be random, not one repeated byte")
    return salt


def _read_key_salt(path: Path) -> bytes | None:
    """The salt in `path`; None only when the file does not exist.

    A file that is locked, not UTF-8 (PowerShell 5.1 writes UTF-16 with
    `>`), empty, truncated or not hex raises KeySaltError instead, so a
    transient or fixable problem never leads to a new salt being written
    over it. Error text never quotes the file's content.
    """
    fix = f"fix or replace {path} with `agent-harness-telemetry machine --set-salt -` and the salt from another machine"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise KeySaltError(f"cannot read the project-key salt ({exc}); {fix}") from None
    if not raw.strip():
        raise KeySaltError(
            f"the project-key salt file is empty (a first use may have been interrupted). If no other machine "
            f"uses this machine's salt, delete {path} and, if it exists, {key_salt_marker_path()}, and run "
            "again; otherwise restore it with `agent-harness-telemetry machine --set-salt -` and the salt from "
            "another machine"
        )
    try:
        return parse_key_salt(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise KeySaltError(f"the project-key salt file is not UTF-8 text; {fix}") from None
    except ValueError as exc:
        raise KeySaltError(f"the project-key salt file is unusable ({exc}); {fix}") from None


def _salt_bytes(salt: bytes) -> bytes:
    return (salt.hex() + "\n").encode("ascii")


def _write_private(path: Path, data: bytes) -> None:
    # Created owner-only before the secret is written into it; on Windows
    # the profile folder's ACL already keeps it to this user.
    path.touch(mode=0o600)
    if os.name != "nt":
        os.chmod(path, 0o600)
    path.write_bytes(data)


def _write_key_salt(salt: bytes) -> None:
    """Replace the salt file (an explicit `set_key_salt`)."""
    path = key_salt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomicwrite.atomic_sibling(path) as tmp:
        _write_private(tmp, _salt_bytes(salt))


def _place_without_link(tmp: Path, path: Path, data: bytes) -> None:
    """Put the finished `tmp` at `path` only if `path` does not exist, on a
    filesystem without hard links. Never overwrites another writer's salt.

    Windows renames, which refuses an existing target and shows a whole file
    or none. Elsewhere rename would overwrite, so the salt is created with an
    exclusive open and written in; if that write fails the target is removed
    again so no truncated salt is left behind.
    """
    if os.name == "nt":
        try:
            os.rename(tmp, path)
        except FileExistsError:
            pass
        return
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    try:
        handle = os.fdopen(fd, "wb")
    except BaseException:
        os.close(fd)
        _unlink_quietly(path)
        raise
    try:
        with handle:
            handle.write(data)
    except BaseException:
        _unlink_quietly(path)
        raise


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _create_key_salt(salt: bytes) -> None:
    """Write the first salt only if no other process has made one meanwhile.

    The file is written in full beside the target, then placed with a step
    that fails if the target exists, so the first writer always wins and a
    failed write leaves no salt behind. Hard-linking shows a whole file or
    none; without hard links see `_place_without_link` for the one short
    window on POSIX where a reader can see the file before its content.
    """
    path = key_salt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}-{secrets.token_hex(8)}.tmp")
    try:
        _write_private(tmp, _salt_bytes(salt))
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
        except OSError:
            _place_without_link(tmp, path, _salt_bytes(salt))
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def key_salt(create: bool = True) -> bytes | None:
    """This user's project-key salt: 32 random bytes, made once and kept.

    Every machine whose exports should group together needs the same salt;
    copy it with `machine --show-salt` and `machine --set-salt -`. Only a
    salt that never existed is created (when `create` is True). An unusable
    file, a salt that went missing after it was made, and a failed write each
    raise KeySaltError, for readers (`create` False) as well.
    """
    path = key_salt_path()
    salt = _read_key_salt(path)
    if salt is not None:
        _mark_salt_made()
        return salt
    evidence = _lost_salt_evidence()
    if evidence is not None:
        salt = _read_key_salt(path)  # another process may have made it since the first read
        if salt is not None:
            return salt
        reason, known = evidence
        if not known:
            raise KeySaltError(
                f"the project-key salt {path} is missing, and {reason}, so it is not known whether one existed "
                "here and no new salt was made: run the command again, and if this keeps happening, restore the "
                "salt from another machine with `agent-harness-telemetry machine --set-salt -`"
            )
        raise KeySaltError(
            f"the project-key salt {path} is missing, but {reason}; "
            "making a new salt would silently re-key every project. Either restore the salt from another machine "
            "with `agent-harness-telemetry machine --set-salt -`, or, to accept new keys knowingly, "
            f"delete {key_salt_marker_path()} and {key_cache_path()} and run again"
        )
    if not create:
        return None
    try:
        _create_key_salt(secrets.token_bytes(KEY_SALT_BYTES))
    except OSError as exc:
        raise KeySaltError(_salt_write_failed(path, exc)) from None
    salt = _read_key_salt(path)  # whichever writer won
    if salt is None:
        raise KeySaltError(f"could not create the project-key salt at {path}")
    _mark_salt_made(required=True)
    return salt


def set_key_salt(value: str) -> bytes:
    """Replace the salt with `value`, exactly 64 hex characters.

    Raises ValueError on anything else and leaves the current salt alone;
    raises KeySaltError when the file cannot be written.
    """
    salt = parse_key_salt(value)
    try:
        _write_key_salt(salt)
    except OSError as exc:
        raise KeySaltError(_salt_write_failed(key_salt_path(), exc)) from None
    _mark_salt_made(required=True)
    return salt


def _month_shard_path(now: datetime) -> Path:
    return telemetry_dir() / f"events-{now.strftime('%Y%m')}.jsonl"


def format_ts(dt: datetime) -> str:
    """Render a datetime as ISO 8601 UTC with a literal ``Z`` suffix."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(value: str) -> datetime:
    """Parse an ISO 8601 ``...Z`` timestamp into an aware UTC datetime.

    Raises ValueError on anything that doesn't parse -- callers that need to
    tolerate bad input (e.g. `iter_events`) catch that themselves.
    """
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def validate_record(record: dict, now: datetime | None = None) -> dict:
    """Validate one record against the schema contract and return a
    normalized copy (never mutates the input).

    - Fills in `schema` (SCHEMA_VERSION) and `ts` (from `now`) when absent.
    - Raises ValueError for a missing/unknown `agent` or `event`, an
      unsupported `schema` version, or `limit_remaining` present without a
      matching `limit_kind`.
    - Unknown extra fields are preserved as-is.
    """
    if not isinstance(record, dict):
        raise ValueError(f"record must be a dict, got {type(record).__name__}")

    rec = dict(record)
    now = now or datetime.now(timezone.utc)

    schema = rec.setdefault("schema", SCHEMA_VERSION)
    if schema not in SUPPORTED_SCHEMAS:
        raise ValueError(f"unsupported schema version: {schema!r}")

    agent = rec.get("agent")
    if agent not in AGENTS:
        raise ValueError(f"unknown or missing agent: {agent!r} (expected one of {AGENTS})")

    event = rec.get("event")
    if event not in EVENTS:
        raise ValueError(f"unknown or missing event: {event!r} (expected one of {EVENTS})")

    ts = rec.get("ts")
    if not ts:
        rec["ts"] = format_ts(now)
    elif not isinstance(ts, str):
        raise ValueError(f"ts must be a string, got {type(ts).__name__}")
    else:
        try:
            parse_ts(ts)
        except ValueError as exc:
            raise ValueError(f"ts is not valid ISO 8601: {ts!r}") from exc

    for key in _COUNT_FIELDS:
        value = rec.get(key)
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < 0):
            raise ValueError(f"{key} must be a non-negative int, got {value!r}")

    machine = rec.get("machine")
    if machine is not None and not isinstance(machine, str):
        raise ValueError(f"machine must be a string, got {type(machine).__name__}")

    if "limit_remaining" in rec and rec["limit_remaining"] is not None:
        limit_kind = rec.get("limit_kind")
        if limit_kind not in _VALID_LIMIT_KINDS:
            raise ValueError(
                "limit_remaining present but limit_kind missing/invalid "
                f"(got {limit_kind!r}, expected one of {_VALID_LIMIT_KINDS})"
            )

    return rec


def append_events(records: Iterable[dict], now: datetime | None = None) -> int:
    """Validate and append `records` as JSONL to the current month's shard.

    All records are validated before anything is written -- a single invalid
    record raises ValueError and nothing is appended. Returns the number of
    records written.
    """
    now = now or datetime.now(timezone.utc)
    normalized = [validate_record(r, now=now) for r in records]
    if not normalized:
        return 0

    telemetry_dir().mkdir(parents=True, exist_ok=True)
    path = _month_shard_path(now)
    with path.open("a", encoding="utf-8") as fh:
        for rec in normalized:
            fh.write(json.dumps(rec, ensure_ascii=False))
            fh.write("\n")
    return len(normalized)


def iter_events(
    since: datetime | None = None,
    agent: str | None = None,
    project: str | None = None,
    directory: Path | None = None,
) -> Iterator[dict]:
    """Yield parsed, schema-valid records across all month shards, oldest
    file first, in on-disk line order within each file.

    Malformed lines (bad JSON, wrong type, unknown/missing schema version)
    are silently skipped -- never raised -- so one corrupt line never blocks
    reading the rest of the store.

    `directory` defaults to `telemetry_dir()`; callers that need to point at
    an explicit path (e.g. doctor's telemetry check) can override it.
    """
    directory = directory if directory is not None else telemetry_dir()
    yield from iter_shards(sorted(directory.glob("events-*.jsonl")) if directory.is_dir() else [],
                           since=since, agent=agent, project=project)


def iter_shards(
    paths: Iterable[Path],
    since: datetime | None = None,
    agent: str | None = None,
    project: str | None = None,
) -> Iterator[dict]:
    """`iter_events` over an explicit list of shard files, in the given order.

    The export tree (one folder per machine) is read through this, so it
    gets exactly the tolerant parsing the local store does.
    """
    since_utc = since
    if since_utc is not None and since_utc.tzinfo is None:
        since_utc = since_utc.replace(tzinfo=timezone.utc)

    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            if rec.get("schema") not in SUPPORTED_SCHEMAS:
                continue
            if agent is not None and rec.get("agent") != agent:
                continue
            if project is not None and rec.get("project") != project:
                continue
            if since_utc is not None:
                ts = rec.get("ts")
                if not isinstance(ts, str):
                    continue
                try:
                    if parse_ts(ts) < since_utc:
                        continue
                except ValueError:
                    continue
            yield rec
