"""The short Markdown document an executor works from, rendered from one packet."""

from __future__ import annotations

import shlex
from collections.abc import Collection
from dataclasses import dataclass

from harness.packets import Packet, Plan, ReadRef

RENDER_BUDGET = 6000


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
        lines += [f"- `{e.path}`" + (f" (symbol: `{e.symbol}`)" if e.symbol else "") for e in packet.edit]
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
