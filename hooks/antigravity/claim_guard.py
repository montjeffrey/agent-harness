"""PreToolUse hook: refuse an agy edit to a path another session has claimed.

The Antigravity counterpart of ``hooks/claude/claim_guard.py``. The decision
itself is that module's: the agy tool call is translated into the Claude Code
shape it already understands (a ``Write`` of ``file_path`` by
``session_id``) and handed over unchanged, so both agents enforce the same
``work_start`` claims with one implementation.

agy's file writers: ``write_file`` and ``edit_file`` (``Path``) in current
builds; ``write_to_file``, ``replace_file_content`` and
``multi_replace_file_content`` (``TargetFile``) in older ones. The session is
agy's ``rootConversationId``, the id the SessionStart packet prints for
``work_start``; a subagent therefore edits as the conversation that spawned
it.

Shell commands (``run_command``) are not guarded, exactly as Claude Code's
guard does not inspect ``Bash``: a command line has no reliable target path.

Reply contract: see ``graph_read_guard``. A deny is exit 0 with a decision
on stdout; everything else, every error included, writes nothing.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[2])
if sys.path[:1] != [_ROOT]:  # this checkout, never a stale installed copy
    sys.path.insert(0, _ROOT)

from hooks.antigravity import _payload  # noqa: E402
from hooks.claude import claim_guard as claude_claim_guard  # noqa: E402

EDIT_TOOLS = frozenset({
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
})


def _claude_event(payload: dict, path: str) -> dict:
    """The Claude Code PreToolUse payload for the same edit."""
    event: dict = {"tool_name": "Write"}
    session = _payload.session_id(payload)
    if session:
        event["session_id"] = session
    cwd = payload.get("cwd")
    if not (isinstance(cwd, str) and cwd.strip()):
        start = _payload.workspace(payload)
        cwd = str(start) if start is not None else None
    if cwd:
        event["cwd"] = cwd
    event["tool_input"] = {"file_path": path}
    return event


def decide(payload: object) -> dict | None:
    """A deny decision for a claimed path, else None (no opinion)."""
    try:
        call = _payload.tool_call(payload)
        if call is None or call[0] not in EDIT_TOOLS:
            return None
        path = _payload.target_path(call[1])
        if path is None:
            return None
        verdict = claude_claim_guard.decide(_claude_event(payload, path))
        if verdict.allow:
            return None
        return {"decision": "deny", "reason": verdict.reason}
    except Exception:  # noqa: BLE001 -- a harness error must never block an edit
        return None


def main() -> int:
    verdict = decide(_payload.read_stdin())
    if verdict is not None:
        _payload.write_json(verdict)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
