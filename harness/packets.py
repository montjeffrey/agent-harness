"""Task packets: one plan file that a planner writes and executors work from.

A plan is a JSON file holding packets. Each packet is a unit of work small
enough for one executor: the files it may touch, the test that must fail
first, the checks that prove it, and what is out of scope. This module holds
the format; `packet_checks` compares the packets with each other and with the
repository, `packet_render` writes the document an executor reads, and
`packet_cli` is the command line. None of them uses a model, the code graph or
memory.

The harness never runs a command in a plan and never starts a task from one.
The planner owns the file after ``packet new``; everything here only reads it.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness import plain_text, work
from harness.work import WorkError

SCHEMA = 1
MAX_FILE_BYTES = 1024 * 1024
MAX_PACKETS = 200
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_LINES = re.compile(r"([1-9][0-9]{0,8})(?:-([1-9][0-9]{0,8}))?")
# Windows treats these as devices in any folder, with or without an extension.
_DEVICE_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"{port}{n}" for port in ("com", "lpt") for n in "123456789\u00b9\u00b2\u00b3"}
)

# Invisible characters can carry text that a model reads and a reviewer cannot
# see. Prose may hold the two kinds that emoji and some scripts need: after a
# visible character, at most one variation selector, then at most one joiner.
_SELECTORS, _JOINERS = "\ufe0e\ufe0f", "\u200c\u200d"
_JOINED = re.compile(f"[{_SELECTORS}{_JOINERS}]+")
_ONE_OF_EACH = re.compile(f"[{_SELECTORS}]?[{_JOINERS}]?")
# Drawn as nothing, whatever category Unicode gives them (marks, letters,
# symbols, unassigned). Ideographic variation selectors are among them, so a
# CJK name written with one is refused too.
_BLANKS = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2065\u2800\u3164\ufe00-\ufe0d\uffa0\ufff0-\ufff8"
    "\U000e0000-\U000e0fff]"
)

# What `new` writes where the planner has to fill something in.
UNFINISHED = "TODO"

_PLAN_KEYS = ("schema", "id", "title", "base", "packets")
_PACKET_KEYS = (
    "id", "title", "goal", "depends_on", "edit", "create", "read",
    "red_test", "no_red_test", "checks", "acceptance", "out_of_scope",
)
_PACKET_REQUIRED = ("id", "title", "goal", "checks", "acceptance")


@dataclass(frozen=True)
class Problem:
    """One thing wrong with a plan, naming the packet and field it is about."""

    where: str
    field: str
    message: str

    def __str__(self) -> str:
        return f"{self.where}: {self.field}: {self.message}" if self.field else f"{self.where}: {self.message}"


@dataclass(frozen=True)
class EditRef:
    path: str
    symbol: str | None = None


@dataclass(frozen=True)
class ReadRef:
    path: str
    lines: str | None = None
    why: str | None = None


@dataclass(frozen=True)
class RedTest:
    path: str
    names: tuple[str, ...]
    command: tuple[str, ...]
    expect: str


@dataclass(frozen=True)
class CheckCommand:
    command: tuple[str, ...]
    expect: str


@dataclass(frozen=True)
class Packet:
    id: str
    title: str
    goal: str
    depends_on: tuple[str, ...]
    edit: tuple[EditRef, ...]
    create: tuple[str, ...]
    read: tuple[ReadRef, ...]
    red_test: RedTest | None
    no_red_test: str | None
    checks: tuple[CheckCommand, ...]
    acceptance: tuple[str, ...]
    out_of_scope: tuple[str, ...]

    @property
    def claims(self) -> tuple[str, ...]:
        return tuple(e.path for e in self.edit) + self.create


@dataclass(frozen=True)
class Plan:
    id: str
    title: str
    base: str
    packets: tuple[Packet, ...]


# --------------------------------------------------------------- loading


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key!r}")
        result[key] = value
    return result


def load_plan_file(path: Path) -> Any:
    """Read a plan file; any failure to read or parse it is a ``WorkError``."""
    try:
        with Path(path).open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise WorkError(f"could not read plan file {path}: {exc}") from exc
    if len(raw) > MAX_FILE_BYTES:
        raise WorkError(f"plan file {path} is larger than 1 MiB")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise WorkError(f"plan file {path} is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise WorkError(f"plan file {path} must hold a JSON object")
    return data


# ---------------------------------------------------------------- format


def bad_text(value: object) -> str | None:
    if not isinstance(value, str):
        return "must be a string"
    if not value.strip():
        return "must not be blank"
    if any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in value):
        return "must be one line with no control characters"
    hidden = _hidden(value)
    if hidden is not None:
        return f"must not hold an invisible or direction-changing character (U+{ord(hidden):04X})"
    if "<!--" in value:
        return "must not hold an HTML comment, which a Markdown viewer hides"
    if value.strip() == UNFINISHED or value.startswith(f"{UNFINISHED}:"):
        return f"still holds the skeleton's {UNFINISHED}"
    return None


def _hidden(value: str) -> str | None:
    """The first character in ``value`` that is drawn as nothing, apart from one
    selector then one joiner after a visible character; None when there is none."""
    for ch in value:
        kept = ch in _JOINERS or ch in plain_text.DRAWN_FORMATS
        if (unicodedata.category(ch) in ("Cf", "Cs") and not kept) or _BLANKS.fullmatch(ch):
            return ch
    for run in _JOINED.finditer(value):
        if not _ONE_OF_EACH.fullmatch(run.group()):
            return run.group()[0]
    return None


def _bad_code(value: object) -> str | None:
    """``bad_text``, for a path, command or symbol: rendered as code, so no backtick and no joiner."""
    reason = bad_text(value)
    if reason is not None:
        return reason
    if "`" in str(value):
        return "must not contain a backtick"
    found = _JOINED.search(str(value))
    hidden = found.group()[0] if found else next((c for c in str(value) if unicodedata.category(c) == "Co"), None)
    if hidden is not None:
        return f"must not hold an invisible or direction-changing character (U+{ord(hidden):04X})"
    return None


def _bad_path(path: str) -> str | None:
    """Why a normalised path would name something else, or nothing, on another system."""
    if any(ch in '<>"|' for ch in path):
        return 'holds a character that is not allowed in file names on Windows (<>"|)'
    for part in path.split("/"):
        lowered = part.lower()
        if part[-1] in ". ":
            return f"{part!r} ends in a dot or a space, which Windows drops"
        # `git~1` is the short name Windows gives `.git`.
        if lowered == ".git" or re.fullmatch(r"git~[0-9]+", lowered):
            return f"{part!r} is git's own folder"
        if lowered.split(".")[0].rstrip() in _DEVICE_NAMES:
            return f"{part!r} is a reserved device name on Windows"
    return None


def path_key(path: str) -> str:
    """One key for every spelling that some file system treats as the same file."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


def parents(path: str) -> Iterator[str]:
    """The folders above ``path``, nearest first."""
    while "/" in path:
        path = path.rpartition("/")[0]
        yield path


def bad_id(value: object) -> str | None:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        return "must be 1-64 characters of a-z, 0-9 and '-', starting with a letter or digit"
    if value in _DEVICE_NAMES:
        return f"{value!r} is a reserved device name"
    return None


class _Ctx:
    """Collects format problems for one place in a plan."""

    def __init__(self, where: str, problems: list[Problem]) -> None:
        self.where = where
        self.problems = problems

    def add(self, field: str, message: str) -> None:
        self.problems.append(Problem(self.where, field, message))

    def keys(self, obj: object, field: str, allowed: tuple[str, ...], required: tuple[str, ...]) -> bool:
        if not isinstance(obj, dict):
            self.add(field, "must be an object")
            return False
        for key in obj:
            if key not in allowed:
                self.add(field, f"unknown key {key!r}")
        for key in required:
            if key not in obj:
                self.add(f"{field}.{key}" if field else key, "is missing")
        return True

    def text(self, value: object, field: str, *, code: bool = False) -> str | None:
        reason = _bad_code(value) if code else bad_text(value)
        if reason:
            self.add(field, reason)
            return None
        return str(value)

    def ident(self, value: object, field: str) -> str | None:
        reason = bad_id(value)
        if reason:
            self.add(field, reason)
            return None
        return str(value)

    def texts(self, value: object, field: str, *, minimum: int = 0, code: bool = False) -> tuple[str, ...]:
        items = [
            self.text(item, f"{field}[{n}]", code=code)
            for n, item in enumerate(_list_of(self, value, field, minimum))
        ]
        return tuple(item for item in items if item is not None)

    def path(self, value: object, field: str) -> str | None:
        reason = _bad_code(value)
        if reason:
            self.add(field, reason)
            return None
        text = str(value)
        if ":" in text:
            self.add(field, "must not contain ':' (not a repository-relative path)")
            return None
        try:
            path = work.normalize_paths([text])[0]
        except WorkError as exc:
            self.add(field, str(exc))
            return None
        reason = _bad_path(path)
        if reason:
            self.add(field, reason)
            return None
        return path

    def command(self, value: object, field: str) -> tuple[str, ...]:
        if not isinstance(value, list) or not value:
            self.add(field, "must be a non-empty list of non-empty strings, not a shell string")
            return ()
        for item in value:
            reason = _bad_code(item)
            if reason:
                self.add(field, f"must be a non-empty list of non-empty strings: {item!r} {reason}")
                return ()
        return tuple(value)

    def lines(self, value: object, field: str) -> str | None:
        match = _LINES.fullmatch(value) if isinstance(value, str) else None
        if match is None or (match.group(2) and int(match.group(1)) > int(match.group(2))):
            self.add(field, "must be N or N-M with 1 <= N <= M")
            return None
        return str(value)


def _list_of(ctx: _Ctx, value: object, field: str, minimum: int = 0) -> list[Any]:
    if not isinstance(value, list):
        ctx.add(field, "must be a list")
        return []
    if len(value) < minimum:
        ctx.add(field, f"needs at least {minimum} entr{'y' if minimum == 1 else 'ies'}")
    return value


def _parse_edit(ctx: _Ctx, raw: object) -> tuple[EditRef, ...]:
    out: list[EditRef] = []
    for n, item in enumerate(_list_of(ctx, raw, "edit")):
        field = f"edit[{n}]"
        if not ctx.keys(item, field, ("path", "symbol"), ("path",)):
            continue
        path = ctx.path(item.get("path"), f"{field}.path")
        symbol = ctx.text(item["symbol"], f"{field}.symbol", code=True) if "symbol" in item else None
        if path is not None:
            out.append(EditRef(path, symbol))
    return tuple(out)


def _parse_create(ctx: _Ctx, raw: object) -> tuple[str, ...]:
    paths = (ctx.path(item, f"create[{n}]") for n, item in enumerate(_list_of(ctx, raw, "create")))
    return tuple(p for p in paths if p is not None)


def _parse_read(ctx: _Ctx, raw: object) -> tuple[ReadRef, ...]:
    out: list[ReadRef] = []
    for n, item in enumerate(_list_of(ctx, raw, "read")):
        field = f"read[{n}]"
        if not ctx.keys(item, field, ("path", "lines", "why"), ("path",)):
            continue
        path = ctx.path(item.get("path"), f"{field}.path")
        lines = ctx.lines(item["lines"], f"{field}.lines") if "lines" in item else None
        why = ctx.text(item["why"], f"{field}.why") if "why" in item else None
        if path is not None:
            out.append(ReadRef(path, lines, why))
    return tuple(out)


def _parse_red_test(ctx: _Ctx, raw: object) -> RedTest | None:
    required = ("path", "names", "command", "expect")
    if not ctx.keys(raw, "red_test", required, required):
        return None
    assert isinstance(raw, dict)
    path = ctx.path(raw.get("path"), "red_test.path")
    names = ctx.texts(raw.get("names"), "red_test.names", minimum=1, code=True) if "names" in raw else ()
    command = ctx.command(raw.get("command"), "red_test.command") if "command" in raw else ()
    expect = ctx.text(raw.get("expect"), "red_test.expect") if "expect" in raw else None
    if path is None or not names or not command or expect is None:
        return None
    return RedTest(path, names, command, expect)


def _parse_checks(ctx: _Ctx, raw: object) -> tuple[CheckCommand, ...]:
    out: list[CheckCommand] = []
    for n, item in enumerate(_list_of(ctx, raw, "checks", minimum=1)):
        field = f"checks[{n}]"
        if not ctx.keys(item, field, ("command", "expect"), ("command", "expect")):
            continue
        command = ctx.command(item["command"], f"{field}.command") if "command" in item else ()
        expect = ctx.text(item["expect"], f"{field}.expect") if "expect" in item else None
        if command and expect is not None:
            out.append(CheckCommand(command, expect))
    return tuple(out)


def _parse_depends(ctx: _Ctx, raw: object) -> tuple[str, ...]:
    ids = (ctx.ident(item, f"depends_on[{n}]") for n, item in enumerate(_list_of(ctx, raw, "depends_on")))
    return tuple(i for i in ids if i is not None)


def _parse_reason(ctx: _Ctx, raw: dict[str, Any]) -> tuple[RedTest | None, str | None]:
    has_red, has_reason = "red_test" in raw, "no_red_test" in raw
    if has_red and has_reason:
        ctx.add("red_test", "a packet has either red_test or no_red_test, not both")
    elif not has_red and not has_reason:
        ctx.add("red_test", "needs red_test, or no_red_test with a one-line reason")
    red = _parse_red_test(ctx, raw["red_test"]) if has_red else None
    reason = ctx.text(raw["no_red_test"], "no_red_test") if has_reason else None
    return red, reason


def _parse_packet(raw: object, index: int, problems: list[Problem]) -> tuple[Packet | None, str | None]:
    """The packet, if it is clean, and its id, if that is well formed."""
    raw_id = raw.get("id") if isinstance(raw, dict) else None
    declared = raw_id if bad_id(raw_id) is None else None
    ctx = _Ctx(declared or f"packets[{index}]", problems)
    before = len(problems)
    if not ctx.keys(raw, "", _PACKET_KEYS, _PACKET_REQUIRED):
        return None, None
    assert isinstance(raw, dict)
    if "id" in raw:
        ctx.ident(raw["id"], "id")
    title = ctx.text(raw["title"], "title") if "title" in raw else None
    goal = ctx.text(raw["goal"], "goal") if "goal" in raw else None
    edit = _parse_edit(ctx, raw.get("edit", []))
    create = _parse_create(ctx, raw.get("create", []))
    if not raw.get("edit") and not raw.get("create"):
        ctx.add("edit", "needs at least one path in edit or create")
    red, reason = _parse_reason(ctx, raw)
    checks = _parse_checks(ctx, raw["checks"]) if "checks" in raw else ()
    acceptance = ctx.texts(raw["acceptance"], "acceptance", minimum=1) if "acceptance" in raw else ()
    packet = Packet(
        id=declared or "", title=title or "", goal=goal or "",
        depends_on=_parse_depends(ctx, raw.get("depends_on", [])),
        edit=edit, create=create, read=_parse_read(ctx, raw.get("read", [])),
        red_test=red, no_red_test=reason, checks=checks, acceptance=acceptance,
        out_of_scope=ctx.texts(raw.get("out_of_scope", []), "out_of_scope"),
    )
    return (packet if len(problems) == before else None), declared


def parse_plan(data: object) -> tuple[Plan | None, list[str], list[Problem]]:
    """Format checks. Returns the clean packets, every declared packet id, and the problems.

    A packet with a format problem is left out of the plan but its id still
    counts as declared, so a dependency on it is not also reported as unknown.
    """
    problems: list[Problem] = []
    ctx = _Ctx("plan", problems)
    if not ctx.keys(data, "", _PLAN_KEYS, _PLAN_KEYS):
        return None, [], problems
    assert isinstance(data, dict)
    if "schema" in data and (type(data["schema"]) is not int or data["schema"] != SCHEMA):
        ctx.add("schema", f"must be the integer {SCHEMA}")
    plan_id = ctx.ident(data["id"], "id") if "id" in data else None
    title = ctx.text(data["title"], "title") if "title" in data else None
    base = data.get("base")
    if "base" in data and not (isinstance(base, str) and _SHA.fullmatch(base)):
        ctx.add("base", "must be a full commit sha (40 or 64 lowercase hex digits)")
        base = None
    raw_packets = data.get("packets")
    if "packets" in data and (not isinstance(raw_packets, list) or not raw_packets):
        ctx.add("packets", "must be a list with at least one packet")
        raw_packets = []
    elif isinstance(raw_packets, list) and len(raw_packets) > MAX_PACKETS:
        ctx.add("packets", f"has {len(raw_packets)} packets, over {MAX_PACKETS}; split the plan")
        raw_packets = []
    parsed = [_parse_packet(raw, n, problems) for n, raw in enumerate(raw_packets or [])]
    clean = tuple(p for p, _ in parsed if p is not None)
    declared = [d for _, d in parsed if d is not None]
    return Plan(plan_id or "", title or "", base or "", clean), declared, problems
