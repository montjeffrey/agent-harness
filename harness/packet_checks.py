"""Checks across a whole plan: dependencies, shared files, the base tree and size."""

from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from harness import packets, work
from harness.packet_render import RENDER_BUDGET, render_packet
from harness.packets import Packet, Plan, Problem

_LINK_MODES = {"120000": "a symbolic link", "160000": "a submodule"}


@dataclass(frozen=True)
class Analysis:
    plan: Plan | None
    problems: tuple[Problem, ...]
    warnings: tuple[str, ...]
    waves: tuple[tuple[str, ...], ...]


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
    edits = {packets.path_key(e.path) for e in packet.edit}
    created: set[str] = set()
    for path in packet.create:
        key = packets.path_key(path)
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
    keyed = [[(packets.path_key(path), path) for path in packet.claims] for packet in plan.packets]
    for n, claims in enumerate(keyed):
        for key, path in claims:
            owners.setdefault(key, {}).setdefault(n, path)
    shared: dict[tuple[int, int], tuple[str, str]] = {}
    for n, claims in enumerate(keyed):
        for key, path in claims:
            for place in (key, *packets.parents(key)):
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
        self.spelling = {packets.path_key(path): path for path in modes}
        self.folder_names: set[str] = set()
        self.folders: dict[str, str] = {}
        for path in modes:
            for parent in packets.parents(path):
                if parent in self.folder_names:
                    break  # its own parents were added with it
                self.folder_names.add(parent)
                self.folders.setdefault(packets.path_key(parent), parent)

    def kind(self, path: str) -> str:
        return _LINK_MODES.get(self.modes[path], "a file")


def _find(layers: tuple[_Files, ...], path: str) -> tuple[str, str] | None:
    """What is at ``path``: its kind and the name it really has, or None."""
    key = packets.path_key(path)
    for files in layers:
        if path in files.modes:
            return files.kind(path), path
        if path in files.folder_names:
            return "a folder", path
    for files in layers:
        if key in files.folders:
            return "a folder", files.folders[key]
        if key in files.spelling:
            name = files.spelling[key]
            return files.kind(name), name
    return None


def _respelled(path: str, name: str) -> str | None:
    if path == name:
        return None
    same = unicodedata.normalize("NFC", path) == unicodedata.normalize("NFC", name)
    return f"{path} is spelled {name} in the repository" + (" (another Unicode form)" if same else "")


def _blocked(layers: tuple[_Files, ...], path: str) -> str | None:
    """A parent of ``path`` that is not a folder of that name: a link there leads
    out of the tree, and another spelling is a second folder on some systems."""
    for parent in packets.parents(path):
        found = _find(layers, parent)
        if found is None:
            continue
        kind, name = found
        if kind != "a folder":
            hint = "; list the files a packet creates, not their folder" if kind == "a file" else ""
            return f"{path} cannot be inside {name}: {name} is {kind}{hint}"
        if _respelled(parent, name):
            return _respelled(parent, name)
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
    return _respelled(path, name)


def _create_problem(layers: tuple[_Files, ...], path: str) -> str | None:
    blocked, found = _blocked(layers, path), _find(layers, path)
    if blocked or found is None:
        return blocked
    return f"{found[1]} already exists at base or in a packet it depends on"


def _read_problem(layers: tuple[_Files, ...], path: str) -> str | None:
    blocked, found = _blocked(layers, path), _find(layers, path)
    if blocked or found is None:
        return blocked or f"{path} does not exist at base and no packet it depends on creates it"
    kind, name = found
    if kind not in ("a file", "a folder"):
        return f"{name} is {kind}; name the file it leads to"
    return _respelled(path, name)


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


# ------------------------------------------------------- size and analysis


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


def analyze(data: object, root: Path | None) -> Analysis:
    """Every check there is. ``root`` is the repository; None skips the checks that need it."""
    plan, declared, problems = packets.parse_plan(data)
    if plan is None:
        return Analysis(None, tuple(problems), (), ())
    problems.extend(graph_problems(plan, declared))
    if root is not None and plan.base:
        problems.extend(_repo_problems(plan, root))
    size_problems, size_warnings = _size_findings(plan)
    problems.extend(size_problems)
    warnings = [f"{p.id}: no_red_test: {p.no_red_test}" for p in plan.packets if p.no_red_test is not None]
    return Analysis(plan, tuple(problems), tuple(warnings + size_warnings), compute_waves(plan))
