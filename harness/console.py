"""UTF-8 on the standard streams, whatever a pipe's default encoding is.

A piped stream on Windows takes the locale's code page. Clients send and read
UTF-8, so programs that talk to them say so themselves.
"""

from __future__ import annotations

import codecs
import json
import os
import sys

_REPLACE = "agent-harness-replacement"
_KEEP_BYTES = "agent-harness-surrogateescape"


def _replacement(error: UnicodeError) -> tuple[bytes, int]:
    # Bytes, because the UTF-8 encoder takes only ASCII as replacement text.
    return "\ufffd".encode() * (error.end - error.start), error.end


def _escaped_bytes(error: UnicodeError) -> tuple[bytes, int]:
    lost = error.object[error.start:error.end]
    kept = (bytes([ord(c) - 0xDC00]) if "\udc80" <= c <= "\udcff" else "\ufffd".encode() for c in lost)
    return b"".join(kept), error.end


codecs.register_error(_REPLACE, _replacement)
codecs.register_error(_KEEP_BYTES, _escaped_bytes)


def utf8_output() -> None:
    """Make stdout and stderr write UTF-8, a lone surrogate as a replacement character.

    Where Python writes the bytes of a path that is not valid text back as they
    were (its default under the C locale), it still does. On Windows that
    handler is the default of every pipe, but a path there is not made of bytes.
    A stream that cannot be reconfigured (None, closed, detached, a plain
    `io.StringIO`) is left as it is.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        kept = os.name != "nt" and getattr(stream, "errors", None) in ("surrogateescape", _KEEP_BYTES)
        try:
            reconfigure(encoding="utf-8", errors=_KEEP_BYTES if kept else _REPLACE)
        except (ValueError, OSError):
            pass  # print as it is rather than not at all


def read_event() -> dict:
    """The hook event on stdin, decoded as UTF-8, or {} when there is none.

    A terminal, a missing or unreadable stream, and input that is empty, not
    UTF-8, not JSON or not an object all count as no event.
    """
    try:
        stream = sys.stdin
        if stream is None or stream.isatty():
            return {}
        buffer = getattr(stream, "buffer", None)
        text = stream.read() if buffer is None else buffer.read().decode("utf-8-sig")
        event = json.loads(text or "{}")
        return event if isinstance(event, dict) else {}
    except Exception:  # noqa: BLE001 -- a hook must never fail on its input
        return {}
