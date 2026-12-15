"""Inject one bounded project-memory packet when an Antigravity session starts.

Registered on agy's ``SessionStart`` event, which fires once per
conversation, so the packet costs one Python process per session instead of
one per model call. The packet goes in as a ``systemMessage`` step: agy's
hooks doc deprecates ``ephemeralMessage``, and a system message persists in
the conversation across turns.

The session is named by agy's ``rootConversationId`` (``conversationId`` when
that is absent). Like Claude Code's hook, this one prints that id for
``work_start``, records the session-start and handoff markers the Stop hook
diffs against, and starts the daily telemetry collection.

A plugin ``hooks.json`` written by an older setup still points
``PreInvocation`` at this script; that event is still honoured on invocation
zero only, so updating a checkout without re-running setup does not silently
drop the packet.

The hook is fail-open: malformed input or unreadable memory yields ``{}``.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[2])
if sys.path[:1] != [_ROOT]:  # this checkout, never a stale installed copy
    sys.path.insert(0, _ROOT)

from hooks.antigravity import _payload  # noqa: E402
from hooks.claude import memory_context_hook  # noqa: E402

DEFAULT_MAX_CHARS = 2000


def _event(payload: dict) -> str | None:
    event = payload.get("hookEventName")
    if event is None and "invocationNum" in payload:
        return "PreInvocation"  # older agy builds sent no event name
    return event if isinstance(event, str) else None


def _start_session(root: Path, session: str | None) -> None:
    """Markers and telemetry, as Claude Code's SessionStart hook does them."""
    if session:
        try:
            memory_context_hook.record_session_start(root, session)
        except Exception:  # noqa: BLE001 -- a marker is a nicety; the packet is the job
            pass
        try:
            memory_context_hook.record_handoff_start(root, session)
        except Exception:  # noqa: BLE001
            pass
    try:
        memory_context_hook.start_daily_telemetry()
    except Exception:  # noqa: BLE001
        pass


def render(payload: object) -> dict:
    """The hook output for one agy event: a system-message step, or ``{}``."""
    if not isinstance(payload, dict):
        return {}
    event = _event(payload)
    if event == "PreInvocation":
        if payload.get("invocationNum") != 0:
            return {}
    elif event != "SessionStart":
        return {}

    start = _payload.workspace(payload)
    if start is None:
        return {}
    root = _payload.project_root(start)
    if root is None:
        return {}
    session = _payload.session_id(payload)

    # A tighter startup budget than Claude Code's, local to this process; a
    # user-set budget stays authoritative.
    os.environ.setdefault(memory_context_hook.MAX_CHARS_ENV, str(DEFAULT_MAX_CHARS))
    if event == "SessionStart":
        _start_session(root, session)
    text = memory_context_hook.emit(root, session) + memory_context_hook.navigation_hint(root)
    if not text:
        return {}
    return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}


def main() -> int:
    """Always print one valid JSON object and exit 0."""
    try:
        output = render(_payload.read_stdin())
    except Exception:  # noqa: BLE001 - a memory adapter must fail open
        output = {}
    sys.stdout.write(json.dumps(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
