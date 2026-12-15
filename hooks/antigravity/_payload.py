"""Read the parts of an Antigravity CLI (agy) hook payload the adapters need.

agy sends one JSON object on stdin, camelCase. The fields read here were
captured from agy 1.5.31 on 2026-12-15 by a probe hook that logged its input:

* ``conversationId`` and ``rootConversationId``. They are equal for a
  top-level conversation; a subagent has its own ``conversationId`` and its
  parent's ``rootConversationId``. The root id is the session's identity, so a
  subagent's edits count as the conversation that spawned it.
* ``workspacePaths`` (list) and ``cwd``. agy runs a plugin's hooks with the
  plugin folder as the process working directory, so ``Path.cwd()`` is never
  the project and nothing here falls back to it.
* ``toolCall: {name, args, id}`` on tool events. Current tool names
  (``read_file``, ``write_file``, ``edit_file``) take ``Path``; older builds
  used ``view_file`` (``AbsolutePath``) and ``write_to_file`` /
  ``replace_file_content`` / ``multi_replace_file_content`` (``TargetFile``).
  agy's own swarm board reads the path the same way, in the same order.

Every function returns None for a shape it does not recognise rather than
raising: a hook must never fail because agy added or renamed a field.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

PATH_KEYS = ("Path", "AbsolutePath", "TargetFile")


def read_stdin() -> object:
    """The decoded payload, or None when stdin is empty or not JSON.

    agy (a Go program) writes raw UTF-8. Python on Windows decodes a piped
    stdin with the ANSI code page (cp1252) unless UTF-8 mode is on, which
    turns ``café.py`` into ``cafÃ©.py``: a path that matches no claim, so a
    claimed edit was allowed. The bytes are therefore decoded as UTF-8 here,
    whatever the interpreter's default.
    """
    try:
        stream = getattr(sys.stdin, "buffer", None)
        raw = stream.read().decode("utf-8-sig") if stream is not None else sys.stdin.read()
        return json.loads(raw or "null")
    except Exception:  # noqa: BLE001 -- any unreadable input means "no payload"
        return None


def _text(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def session_id(payload: object) -> str | None:
    """The conversation that owns this event: the root one, when agy sends it."""
    if not isinstance(payload, dict):
        return None
    return _text(payload.get("rootConversationId")) or _text(payload.get("conversationId"))


def is_subagent(payload: object) -> bool:
    """True when agy names a root conversation other than this one."""
    if not isinstance(payload, dict):
        return False
    own = _text(payload.get("conversationId"))
    root = _text(payload.get("rootConversationId"))
    return own is not None and root is not None and own != root


def workspace(payload: object) -> Path | None:
    """The first workspace agy names, else the payload's ``cwd``."""
    if not isinstance(payload, dict):
        return None
    paths = payload.get("workspacePaths")
    if isinstance(paths, list):
        for path in paths:
            if _text(path):
                return Path(path)
    cwd = _text(payload.get("cwd"))
    return Path(cwd) if cwd else None


def project_root(start: Path) -> Path | None:
    """The nearest directory at or above ``start`` holding a memory store or git.

    The walk stops at the home directory. ``~/.agent-harness`` is the machine
    store, not a project's, so a folder under home would otherwise resolve to
    home and be told home is an unenrolled project. Home itself is a project
    only when it is a git repository; otherwise there is no project (None).
    """
    try:
        current = start.resolve()
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        return start
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
        if candidate == home:
            break
        if (candidate / ".agent-harness").is_dir():
            return candidate
    return None if current == home else current


def tool_call(payload: object) -> tuple[str, dict] | None:
    """``(name, args)`` of a tool event, or None when either is missing."""
    if not isinstance(payload, dict):
        return None
    call = payload.get("toolCall")
    if not isinstance(call, dict):
        return None
    name = _text(call.get("name"))
    args = call.get("args")
    if name is None or not isinstance(args, dict):
        return None
    return name, args


def target_path(args: dict) -> str | None:
    """The file a tool call reads or writes, from whichever key this build uses."""
    for key in PATH_KEYS:
        value = _text(args.get(key))
        if value:
            return value
    return None


def write_json(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj))
