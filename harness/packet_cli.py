"""The ``agent-harness-work packet`` commands."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

from harness import packets, work
from harness.packet_checks import Analysis, analyze
from harness.packet_render import render_packet
from harness.packets import Problem
from harness.work import WorkError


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
    reason = packets.bad_id(value)
    if reason:
        raise WorkError(f"invalid {what} {value!r}: {reason}")
    return value


def _plan_path(repo: work.Repository, plan_id: str) -> Path:
    return work.state_dir(repo) / "plans" / plan_id / "plan.json"


def _skeleton(plan_id: str, title: str, base: str) -> dict[str, Any]:
    """Valid in shape and unfinished on purpose: its paths do not exist, so `check` fails."""
    return {
        "schema": packets.SCHEMA,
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
    reason = packets.bad_text(args.title)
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
    result = analyze(packets.load_plan_file(path), repo.root)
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
