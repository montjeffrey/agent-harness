"""Stop hook: record an agy session's progress and handoff when a turn ends.

agy fires ``Stop`` at the end of every turn; it has no ``SessionEnd``. Each
run does what Claude Code's ``progress_capture_hook`` and
``handoff_capture_hook`` do at the same moment: propose an entry per new
commit and finished task, and refresh this session's handoff group. Both are
idempotent, so a capture after every turn replaces rather than piles up.

A subagent's Stop is skipped: its root conversation captures for it.
``continuationActive`` is deliberately not a reason to skip. agy keeps it true
for every later Stop of a turn some Stop hook continued, including the Stop
that really ends that turn, so skipping on it would drop exactly the final
state.

The handoff reader in ``harness.handoff`` parses Claude Code transcripts, so
agy's ``transcript_full.jsonl`` is never handed to it. The changed files come
from the git tree diff against the SessionStart snapshot; the last planner
reply in agy's transcript stands in for Claude Code's final message. Known
gap: without tool-call counts, a session that changed no files records no
handoff (``handoff.build_entries`` needs three tool calls); an agy transcript
reader in ``harness.handoff`` closes it.

Always prints ``{}``: agy reads only ``"decision": "continue"`` from a Stop
hook, and this hook must never keep an agent running.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parents[2])
if sys.path[:1] != [_ROOT]:  # this checkout, never a stale installed copy
    sys.path.insert(0, _ROOT)

from hooks.antigravity import _payload  # noqa: E402
from hooks.claude import progress_capture_hook  # noqa: E402

# A transcript can run to megabytes; the final reply is near its end.
TAIL_BYTES = 512 * 1024


def _handoff():
    from harness import handoff

    return handoff


def final_reply(transcript_path: object) -> str | None:
    """The text of the last ``PLANNER_RESPONSE`` step that carries any."""
    if not isinstance(transcript_path, str) or not transcript_path.strip():
        return None
    try:
        with Path(transcript_path).open("rb") as handle:
            size = handle.seek(0, 2)
            handle.seek(max(0, size - TAIL_BYTES))
            tail = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return None
    lines = tail.splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]  # the first line is cut mid-record
    for line in reversed(lines):
        try:
            step = json.loads(line)
        except ValueError:
            continue
        if not isinstance(step, dict) or step.get("type") != "PLANNER_RESPONSE":
            continue
        content = step.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
    return None


def render(payload: object) -> dict:
    """Run both captures when this is the end of a root conversation's turn."""
    if not isinstance(payload, dict):
        return {}
    if _payload.is_subagent(payload):
        return {}
    session = _payload.session_id(payload)
    start = _payload.workspace(payload)
    if session is None or start is None:
        return {}
    root = _payload.project_root(start)
    if root is None:
        return {}

    try:
        progress_capture_hook.scan(root, session)
    except Exception:  # noqa: BLE001 -- one capture failing must not skip the other
        pass
    try:
        _handoff().capture(
            root, session, None, last_message=final_reply(payload.get("transcriptPath"))
        )
    except Exception:  # noqa: BLE001
        pass
    return {}


def main() -> int:
    try:
        render(_payload.read_stdin())
    except Exception:  # noqa: BLE001 -- never block the agent from stopping
        pass
    sys.stdout.write("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
