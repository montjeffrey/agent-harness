"""PreToolUse hook: refuse agy reads of ``graphify-out/graph.json``.

The Antigravity counterpart of ``hooks/claude/graph_read_guard.py``, reusing
its path matching. agy's file readers are ``read_file`` (``Path``) and, in
older builds, ``view_file`` (``AbsolutePath``).

Reply contract, from agy's hooks doc and a probe on 2026-12-15:

* Deny: exit 0 with ``{"decision": "deny", "reason": ...}`` on stdout. agy
  ignores exit codes from user and plugin hooks (they fail open), so a deny
  has to be a decision.
* Anything else: exit 0 and write **nothing**. A JSON object without a
  ``decision`` is read as ``"allow"``, which auto-approves the call past the
  user's own permission policy; an empty stdout leaves that policy in charge.

Never raises: malformed input means no opinion.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[2])
if sys.path[:1] != [_ROOT]:  # this checkout, never a stale installed copy
    sys.path.insert(0, _ROOT)

from hooks.antigravity import _payload  # noqa: E402
from hooks.claude import graph_read_guard as claude_graph_guard  # noqa: E402

READ_TOOLS = frozenset({"read_file", "view_file"})


def decide(payload: object) -> dict | None:
    """A deny decision for a ``graph.json`` read, else None (no opinion)."""
    try:
        call = _payload.tool_call(payload)
        if call is None or call[0] not in READ_TOOLS:
            return None
        path = _payload.target_path(call[1])
        if path is None or not claude_graph_guard.is_blocked(path):
            return None
        return {"decision": "deny", "reason": claude_graph_guard.GUIDANCE}
    except Exception:  # noqa: BLE001 -- a guard error must never block a read
        return None


def main() -> int:
    verdict = decide(_payload.read_stdin())
    if verdict is not None:
        _payload.write_json(verdict)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
