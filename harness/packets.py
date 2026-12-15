"""Task packets: one plan file that a planner writes and executors work from.

A plan is a JSON file holding packets. Each packet is a unit of work small
enough for one executor: the files it may touch, the test that must fail
first, the checks that prove it, and what is out of scope. This module checks
a plan with no model, no graph and no memory, works out which packets may run
in parallel, and renders one packet as a short Markdown document.

The harness never runs a command in a plan and never starts a task from one.
The planner owns the file after ``packet new``; everything here only reads it.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
import unicodedata
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from harness import work
from harness.work import WorkError

SCHEMA = 1
RENDER_BUDGET = 6000
MAX_FILE_BYTES = 1024 * 1024
MAX_PACKETS = 200
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_LINES = re.compile(r"([1-9][0-9]{0,8})(?:-([1-9][0-9]{0,8}))?")
# Windows treats these as devices in any folder, with or without an extension.
_DEVICE_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{n}" for n in range(1, 10)}
    | {f"lpt{n}" for n in range(1, 10)}
)

# Characters that reorder text or take no space: a name holding one can look
# like another name. Joiners stay legal in prose, where emoji and some scripts
# need them.
_DECEPTIVE = frozenset("\u200b\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff")
_LINK_MODES = {"120000": "a symbolic link", "160000": "a submodule"}

# What `new` writes where the planner has to fill something in.
_UNFINISHED = "TODO"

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


@dataclass(frozen=True)
class Analysis:
    plan: Plan | None
    problems: tuple[Problem, ...]
    warnings: tuple[str, ...]
    waves: tuple[tuple[str, ...], ...]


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


def _bad_text(value: object) -> str | None:
    if not isinstance(value, str):
        return "must be a string"
    if not value.strip():
        return "must not be blank"
    if any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in value):
        return "must be one line with no control characters"
    if any(ch in _DECEPTIVE or unicodedata.category(ch) == "Cs" for ch in value):
        return "must not hold an invisible or direction-changing character"
    if value.strip() == _UNFINISHED or value.startswith(f"{_UNFINISHED}:"):
        return f"still holds the skeleton's {_UNFINISHED}"
    return None


def _bad_code(value: object) -> str | None:
    """``_bad_text``, for a value the rendering puts in a code span."""
    reason = _bad_text(value)
    if reason is not None:
        return reason
    if "`" in str(value):
        return "must not contain a backtick"
    if any(unicodedata.category(ch) in ("Cf", "Co") for ch in str(value)):
        return "must not hold an invisible or direction-changing character"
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


def _path_key(path: str) -> str:
    """One key for every spelling that some file system treats as the same file."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


def _parents(path: str) -> Iterator[str]:
    """The folders above ``path``, nearest first."""
    while "/" in path:
        path = path.rpartition("/")[0]
        yield path


def _bad_id(value: object) -> str | None:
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
        reason = _bad_code(value) if code else _bad_text(value)
        if reason:
            self.add(field, reason)
            return None
        return str(value)

    def ident(self, value: object, field: str) -> str | None:
        reason = _bad_id(value)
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
    declared = raw_id if _bad_id(raw_id) is None else None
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


# ----------------------------------------------------------------- graph


def _ancestors(plan: Plan) -> dict[str, frozenset[str]]:
    """Every packet each packet depends on, directly or through others."""
    direct = {p.id: [d for d in p.depends_on if d != p.id] for p in plan.packets}
    result: dict[str, frozenset[str]] = {}
    for pid in direct:
        seen: set[str] = set()
        todo = list(direct[pid])
        while todo:
            node = todo.pop()
            if node not in seen:
                seen.add(node)
                todo.extend(direct.get(node, ()))
        result[pid] = frozenset(seen)
    return result


def _cycles(deps: dict[str, list[str]]) -> list[list[str]]:
    state: dict[str, int] = {}  # 1 while on the current path, 2 once finished
    found: list[list[str]] = []
    seen: set[frozenset[str]] = set()
    for root in deps:
        if root in state:
            continue
        state[root] = 1
        path = [root]
        stack = [(root, iter(deps[root]))]
        while stack:
            node, successors = stack[-1]
            for nxt in successors:
                if state.get(nxt) == 1:
                    cycle = path[path.index(nxt):] + [nxt]
                    if frozenset(cycle) not in seen:
                        seen.add(frozenset(cycle))
                        found.append(cycle)
                elif nxt not in state:
                    state[nxt] = 1
                    path.append(nxt)
                    stack.append((nxt, iter(deps[nxt])))
                    break
            else:
                state[node] = 2
                path.pop()
                stack.pop()
    return found


def _dependency_problems(plan: Plan, declared: list[str]) -> list[Problem]:
    problems: list[Problem] = []
    for pid in sorted({d for d in declared if declared.count(d) > 1}, key=declared.index):
        problems.append(Problem(pid, "id", "duplicate packet id"))
    known = set(declared)
    edges: dict[str, list[str]] = {}
    for packet in plan.packets:
        edges.setdefault(packet.id, [])
        for dep in packet.depends_on:
            if dep == packet.id:
                problems.append(Problem(packet.id, "depends_on", "a packet cannot depend on itself"))
            elif dep not in known:
                problems.append(Problem(packet.id, "depends_on", f"unknown packet {dep!r}"))
            else:
                edges[packet.id].append(dep)
    for cycle in _cycles({k: [d for d in v if d in edges] for k, v in edges.items()}):
        problems.append(Problem("plan", "depends_on", "dependency cycle " + " -> ".join(cycle)))
    return problems


def _claim_problems(packet: Packet) -> list[Problem]:
    problems: list[Problem] = []
    edits = {_path_key(e.path) for e in packet.edit}
    created: set[str] = set()
    for path in packet.create:
        key = _path_key(path)
        if key in edits:
            problems.append(Problem(packet.id, "create", f"{path} is in both edit and create"))
        elif key in created:
            problems.append(Problem(packet.id, "create", f"{path} is listed twice"))
        created.add(key)
    red = packet.red_test
    if red is not None and red.path not in packet.claims:
        problems.append(Problem(packet.id, "red_test.path", f"{red.path} is not in edit or create"))
    return problems


def _shared_claims(plan: Plan) -> dict[tuple[int, int], tuple[str, str]]:
    """Packets (by position) whose claims overlap, with the first path each one claims there.

    Looks every claim and its parent folders up in one index, so the cost
    follows the number of claims and not the number of packet pairs.
    """
    owners: dict[str, dict[int, str]] = {}
    keyed = [[(_path_key(path), path) for path in packet.claims] for packet in plan.packets]
    for n, claims in enumerate(keyed):
        for key, path in claims:
            owners.setdefault(key, {}).setdefault(n, path)
    shared: dict[tuple[int, int], tuple[str, str]] = {}
    for n, claims in enumerate(keyed):
        for key, path in claims:
            for place in (key, *_parents(key)):
                for m, other in owners.get(place, {}).items():
                    if m < n:
                        shared.setdefault((m, n), (other, path))
                    elif m > n:
                        shared.setdefault((n, m), (path, other))
    return shared


def _collision_problems(plan: Plan, ancestors: dict[str, frozenset[str]]) -> list[Problem]:
    problems: list[Problem] = []
    for (m, n), (a, b) in sorted(_shared_claims(plan).items()):
        left, right = plan.packets[m], plan.packets[n]
        if left.id in ancestors[right.id] or right.id in ancestors[left.id]:
            continue
        problems.append(Problem(
            left.id, "edit/create",
            f"collides with packet {right.id} on {a if a == b else f'{a} / {b}'}; "
            "make one depend on the other or split the files",
        ))
    return problems


def graph_problems(plan: Plan, declared: list[str]) -> list[Problem]:
    problems = _dependency_problems(plan, declared)
    for packet in plan.packets:
        problems.extend(_claim_problems(packet))
    problems.extend(_collision_problems(plan, _ancestors(plan)))
    return problems


def compute_waves(plan: Plan) -> tuple[tuple[str, ...], ...]:
    """Wave n holds the packets whose dependencies are all in earlier waves."""
    placed: set[str] = set()
    remaining = list(plan.packets)
    waves: list[tuple[str, ...]] = []
    while remaining:
        wave = [p for p in remaining if all(d in placed for d in p.depends_on)]
        if not wave:
            break  # what is left depends on a cycle or an unknown packet
        waves.append(tuple(p.id for p in wave))
        placed.update(p.id for p in wave)
        remaining = [p for p in remaining if p.id not in placed]
    return tuple(waves)


# ------------------------------------------------------------ repository


class _Files:
    """A set of files with their git modes, found by any spelling of their name."""

    def __init__(self, modes: Mapping[str, str]) -> None:
        self.modes = modes
        self.spelling = {_path_key(path): path for path in modes}
        self.folders: dict[str, str] = {}
        for path in modes:
            for parent in _parents(path):
                key = _path_key(parent)
                if key in self.folders:
                    break  # its own parents were added with it
                self.folders[key] = parent

    def kind(self, path: str) -> str:
        return _LINK_MODES.get(self.modes[path], "a file")


def _find(layers: tuple[_Files, ...], path: str) -> tuple[str, str] | None:
    """What is at ``path``: its kind and the name it really has, or None."""
    key = _path_key(path)
    for files in layers:
        if path in files.modes:
            return files.kind(path), path
    for files in layers:
        if key in files.folders:
            return "a folder", files.folders[key]
        if key in files.spelling:
            name = files.spelling[key]
            return files.kind(name), name
    return None


def _blocked(layers: tuple[_Files, ...], path: str) -> str | None:
    """A parent of ``path`` that is not a folder: a link there leads out of the tree."""
    for parent in _parents(path):
        found = _find(layers, parent)
        if found and found[0] != "a folder":
            return f"{path} cannot be inside {found[1]}: {found[1]} is {found[0]}"
    return None


def _edit_problem(layers: tuple[_Files, ...], path: str) -> str | None:
    blocked, found = _blocked(layers, path), _find(layers, path)
    if blocked or found is None:
        return blocked or f"{path} does not exist at base and no packet it depends on creates it"
    kind, name = found
    if kind == "a folder":
        return f"{name} is a folder; list the files to change"
    if kind != "a file":
        return f"{name} is {kind}, not a file to edit"
    return None if name == path else f"{path} is spelled {name} in the repository"


def _create_problem(layers: tuple[_Files, ...], path: str) -> str | None:
    blocked, found = _blocked(layers, path), _find(layers, path)
    if blocked or found is None:
        return blocked
    return f"{found[1]} already exists at base or in a packet it depends on"


def _read_problem(layers: tuple[_Files, ...], path: str) -> str | None:
    blocked, found = _blocked(layers, path), _find(layers, path)
    if blocked or found is None:
        return blocked or f"{path} does not exist at base and no packet it depends on creates it"
    return None


def tree_problems(plan: Plan, modes: Mapping[str, str]) -> list[Problem]:
    """Check every claimed and read path against the base tree: ``modes`` is path to git file mode."""
    base = _Files(modes)
    ancestors = _ancestors(plan)
    by_id = {p.id: p for p in plan.packets}
    problems: list[Problem] = []
    for packet in plan.packets:
        made = (path for a in ancestors[packet.id] if a in by_id for path in by_id[a].create)
        layers = (base, _Files(dict.fromkeys(made, "100644")))
        found = [("edit", _edit_problem(layers, e.path)) for e in packet.edit]
        found += [("create", _create_problem(layers, path)) for path in packet.create]
        found += [("read", _read_problem(layers, ref.path)) for ref in packet.read]
        problems.extend(Problem(packet.id, field, message) for field, message in found if message)
    return problems


def _repo_problems(plan: Plan, root: Path) -> list[Problem]:
    sha = work._commit_sha(root, plan.base)
    if sha is None:
        return [Problem("plan", "base", f"{plan.base} is not a commit in this repository")]
    modes: dict[str, str] = {}
    for entry in work._git(root, "ls-tree", "-r", "-z", sha).split("\0"):
        about, tab, path = entry.partition("\t")
        if tab:
            modes[path] = about.split(" ", 1)[0]
    return tree_problems(plan, modes)


# ------------------------------------------------------------- rendering


@dataclass(frozen=True)
class Rendered:
    text: str
    omitted: int  # read entries left out to stay inside the budget


def _bullets(items: Collection[str]) -> list[str]:
    return [f"- {item}" for item in items]


def _files_section(packet: Packet) -> list[str]:
    lines = ["## Files"]
    if packet.edit:
        lines.append("Edit:")
        lines += [f"- `{e.path}`" + (f" (symbol: {e.symbol})" if e.symbol else "") for e in packet.edit]
    if packet.create:
        lines.append("Create:")
        lines += [f"- `{path}`" for path in packet.create]
    return lines


def _read_entry(ref: ReadRef) -> str:
    where = f" lines {ref.lines}" if ref.lines else ""
    return f"- `{ref.path}`{where}" + (f": {ref.why}" if ref.why else "")


def _red_section(packet: Packet) -> list[str]:
    red = packet.red_test
    if red is None:
        return ["## Red test", f"No red test: {packet.no_red_test}"]
    return [
        "## Red test",
        f"Command: `{shlex.join(red.command)}`",
        "Tests: " + ", ".join(f"`{name}`" for name in red.names),
        f"Expected failure: {red.expect}",
    ]


def _render_with(plan: Plan, packet: Packet, kept: int) -> str:
    """The packet with its first ``kept`` read entries; the rest are counted, not listed."""
    lines = [
        f"# {packet.title}",
        "",
        f"Packet `{packet.id}` of plan `{plan.id}`. Work only in the listed files; "
        "if this packet is wrong or cannot be done as written, stop and say so.",
        "",
        f"Goal: {packet.goal}",
        f"Base: `{plan.base}`" + (f" plus the finished work of {', '.join(packet.depends_on)}" if packet.depends_on else ""),
        "",
        *_files_section(packet),
    ]
    if packet.read:
        lines += ["", "## Read", *[_read_entry(ref) for ref in packet.read[:kept]]]
        if kept < len(packet.read):
            lines.append(f"{len(packet.read) - kept} more to read left out for size")
    lines += ["", *_red_section(packet), "", "## Checks"]
    lines += [f"- `{shlex.join(c.command)}`: {c.expect}" for c in packet.checks]
    lines += ["", "## Acceptance", *_bullets(packet.acceptance)]
    if packet.out_of_scope:
        lines += ["", "## Out of scope", *_bullets(packet.out_of_scope)]
    lines += ["", "## Report (fill in when done)"]
    lines += [f"- {label}:" for label in ("Commits", "Red output", "Green output", "Changed assertions", "Deviations")]
    return "\n".join(lines)


def render_packet(plan: Plan, packet: Packet) -> Rendered:
    """The executor's document, with `read` entries dropped from the end until it fits."""
    total = len(packet.read)
    full = _render_with(plan, packet, total)
    if len(full) <= RENDER_BUDGET:
        return Rendered(full, 0)
    kept = 0
    while len(_render_with(plan, packet, kept + 1)) <= RENDER_BUDGET:
        kept += 1
    return Rendered(_render_with(plan, packet, kept), total - kept)


def _size_findings(plan: Plan) -> tuple[list[Problem], list[str]]:
    problems: list[Problem] = []
    warnings: list[str] = []
    for packet in plan.packets:
        rendered = render_packet(plan, packet)
        if len(rendered.text) > RENDER_BUDGET:
            problems.append(Problem(
                packet.id, "size",
                f"the rendering is {len(rendered.text)} characters even without its read list, "
                f"over {RENDER_BUDGET}; split this packet",
            ))
        elif rendered.omitted:
            warnings.append(f"{packet.id}: read: {rendered.omitted} entries left out for size")
    return problems, warnings


# -------------------------------------------------------------- analysis


def analyze(data: object, root: Path | None) -> Analysis:
    """Every check there is. ``root`` is the repository; None skips the checks that need it."""
    plan, declared, problems = parse_plan(data)
    if plan is None:
        return Analysis(None, tuple(problems), (), ())
    problems.extend(graph_problems(plan, declared))
    if root is not None and plan.base:
        problems.extend(_repo_problems(plan, root))
    size_problems, size_warnings = _size_findings(plan)
    problems.extend(size_problems)
    warnings = [f"{p.id}: no_red_test: {p.no_red_test}" for p in plan.packets if p.no_red_test is not None]
    return Analysis(plan, tuple(problems), tuple(warnings + size_warnings), compute_waves(plan))


# -------------------------------------------------------------- commands


def _utf8_stdout() -> None:
    """Plan text is the planner's and may hold any character; a piped stdout
    on Windows defaults to the ANSI code page, where `print` raises on the
    first character outside it."""
    encoding = (getattr(sys.stdout, "encoding", None) or "").lower().replace("-", "")
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if encoding != "utf8" and reconfigure is not None:
        try:
            reconfigure(encoding="utf-8")
        except (ValueError, OSError):
            pass  # a closed or detached stream: print as it is rather than not at all


def _require_id(value: str, what: str = "plan id") -> str:
    reason = _bad_id(value)
    if reason:
        raise WorkError(f"invalid {what} {value!r}: {reason}")
    return value


def _plan_path(repo: work.Repository, plan_id: str) -> Path:
    return work.state_dir(repo) / "plans" / plan_id / "plan.json"


def _skeleton(plan_id: str, title: str, base: str) -> dict[str, Any]:
    """Valid in shape and unfinished on purpose: its paths do not exist, so `check` fails."""
    return {
        "schema": SCHEMA,
        "id": plan_id,
        "title": title,
        "base": base,
        "packets": [{
            "id": "p1-example",
            "title": "TODO: name this packet",
            "goal": "TODO: say what is true afterwards.",
            "depends_on": [],
            "edit": [{"path": "TODO/path-to-edit.py"}],
            "create": ["TODO/path-to-create.py"],
            "read": [],
            "red_test": {
                "path": "TODO/path-to-create.py",
                "names": ["TODO"],
                "command": ["TODO"],
                "expect": "TODO",
            },
            "checks": [{"command": ["TODO"], "expect": "TODO"}],
            "acceptance": ["TODO"],
            "out_of_scope": [],
        }],
    }


def _emit(status: str, summary: str, next_actions: str, artifacts: str, body: list[str] | None = None) -> None:
    lines = [f"status: {status}", f"summary: {summary}", f"next_actions: {next_actions}", f"artifacts: {artifacts}"]
    print("\n".join(lines + (body or [])))


def _exists(plan_id: str, path: Path) -> WorkError:
    return WorkError(f"plan {plan_id} already exists at {path}; edit that file or pick another id")


def command_new(args: argparse.Namespace) -> int:
    plan_id = _require_id(args.plan_id)
    reason = _bad_text(args.title)
    if reason:
        raise WorkError(f"invalid title: {reason}")
    repo = work.repository_for(Path(args.project))
    path = _plan_path(repo, plan_id)
    if path.exists():
        raise _exists(plan_id, path)
    base = work.select_base(repo, args.base).sha
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(_skeleton(plan_id, args.title, base), indent=2, ensure_ascii=False) + "\n"
    try:
        # "x", not a temp-then-replace write: replacing would overwrite a plan
        # another planner created since the check above.
        with path.open("xb") as handle:
            handle.write(body.encode("utf-8"))
    except FileExistsError as exc:
        raise _exists(plan_id, path) from exc
    _emit(
        "success", f"created plan skeleton {plan_id}",
        f"fill in the packet, then run `agent-harness-work packet check {plan_id}`", str(path),
    )
    return 0


def _load(args: argparse.Namespace) -> tuple[Path, Analysis]:
    plan_id = _require_id(args.plan_id)
    repo = work.repository_for(Path(args.project))
    path = Path(args.file) if args.file else _plan_path(repo, plan_id)
    result = analyze(load_plan_file(path), repo.root)
    if result.plan is not None and result.plan.id not in ("", plan_id):
        other = Problem("plan", "id", f"this file holds plan {result.plan.id!r}, not {plan_id!r}")
        result = replace(result, problems=(other, *result.problems))
    return path, result


def _report_problems(name: str, path: Path, result: Analysis) -> int:
    _emit(
        "problems", f"plan {name} has {len(result.problems)} problem(s)",
        "fix the plan file and run check again", str(path),
        ["problems:"] + [f"- {p}" for p in result.problems],
    )
    return 1


def _wave_lines(result: Analysis) -> list[str]:
    return [f"wave {number}: {', '.join(wave)}" for number, wave in enumerate(result.waves, start=1)]


def command_check(args: argparse.Namespace) -> int:
    path, result = _load(args)
    name = args.plan_id
    if result.problems:
        return _report_problems(name, path, result)
    _emit(
        "success", f"plan {name} is ready: {len(result.plan.packets)} packet(s) in {len(result.waves)} wave(s)",  # type: ignore[union-attr]
        f"run `agent-harness-work packet show {name} <packet-id>` for one packet", str(path),
        _wave_lines(result) + (["warnings:"] + [f"- {w}" for w in result.warnings] if result.warnings else []),
    )
    return 0


def command_show(args: argparse.Namespace) -> int:
    path, result = _load(args)
    name = args.plan_id
    if result.problems or result.plan is None:
        return _report_problems(name, path, result)
    if args.packet_id is None:
        by_id = {p.id: p for p in result.plan.packets}
        body = []
        for line, wave in zip(_wave_lines(result), result.waves):
            body.append(line)
            body += [f"  - {pid}: {by_id[pid].title}" for pid in wave]
        _emit(
            "success", f"plan {name}: {len(by_id)} packet(s) in {len(result.waves)} wave(s)",
            f"run `agent-harness-work packet show {name} <packet-id>` for one packet", str(path), body,
        )
        return 0
    packet = next((p for p in result.plan.packets if p.id == args.packet_id), None)
    if packet is None:
        raise WorkError(f"plan {name} has no packet {args.packet_id!r}")
    print(render_packet(result.plan, packet).text)
    return 0


def add_subparser(sub: Any) -> None:
    """Register ``packet`` on the ``work`` command line."""
    packet_p = sub.add_parser("packet", help="check and render task packets from a plan file")
    actions = packet_p.add_subparsers(dest="packet_command", required=True)
    project_help = "repository or directory within it (default: current directory)"
    new_p = actions.add_parser("new", help="write a plan skeleton to fill in")
    new_p.add_argument("plan_id")
    new_p.add_argument("--title", required=True)
    new_p.add_argument("--base", default=None, help="commit or ref the plan starts from (default: as for `start`)")
    new_p.add_argument("--project", default=".", help=project_help)
    check_p = actions.add_parser("check", help="check a plan: exit 0 ready, 1 problems, 2 unreadable")
    check_p.add_argument("plan_id")
    check_p.add_argument("--file", default=None, help="check this plan file instead of the stored one")
    check_p.add_argument("--project", default=".", help=project_help)
    show_p = actions.add_parser("show", help="list packets and waves, or render one packet")
    show_p.add_argument("plan_id")
    show_p.add_argument("packet_id", nargs="?", default=None)
    show_p.add_argument("--file", default=None, help="show this plan file instead of the stored one")
    show_p.add_argument("--project", default=".", help=project_help)


def run(args: argparse.Namespace) -> int:
    _utf8_stdout()
    handlers = {"new": command_new, "check": command_check, "show": command_show}
    return handlers[args.packet_command](args)
