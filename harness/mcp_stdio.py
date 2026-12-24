"""MCP over stdio with the standard library alone: read a line, answer it, repeat.

Every client session starts its own server, so what the server holds while idle
is paid once per session. This loop replaces the `mcp` SDK there: no threads, no
event loop, and only the methods `harness.mcp_server` needs (`initialize`,
`ping`, `tools/list`, `tools/call`). A tool is a plain function with `str`,
`int` and `bool` parameters that returns text.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import re
from collections.abc import Callable
from typing import Any, BinaryIO

# Oldest first. A client that asks for any other version is offered the newest.
PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602

_JSON_TYPES = {str: "string", int: "integer", bool: "boolean"}
_WHOLE_NUMBER = re.compile(r"\s*([+-]?\d+(?:_\d+)*)(?:\.0+)?\s*", re.ASCII)
_TRUE = frozenset({"true", "yes", "on", "t", "y", "1"})
_FALSE = frozenset({"false", "no", "off", "f", "n", "0"})


def _convert(kind: type, value: Any) -> Any:
    """`value` as `kind`, or ValueError. Clients may send numbers and flags as text."""
    if kind is str and isinstance(value, str):
        value.encode("utf-8")  # half of a surrogate pair fails here, not in a file write
        return value
    if kind is int:
        if isinstance(value, str) and (match := _WHOLE_NUMBER.fullmatch(value)):
            return int(match[1])
        if isinstance(value, int) or (isinstance(value, float) and value.is_integer()):
            return int(value)
    if kind is bool:
        if isinstance(value, str) and value.lower() in _TRUE | _FALSE:
            return value.lower() in _TRUE
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
    raise ValueError(f"must be of type {_JSON_TYPES[kind]}, not {json.dumps(value)[:80]}")


class _Tool:
    def __init__(self, function: Callable[..., str], listing: dict) -> None:
        self.function = function
        self.parameters = inspect.signature(function, eval_str=True).parameters
        properties = {}
        for name, parameter in self.parameters.items():
            properties[name] = {
                "title": name.replace("_", " ").title(),
                "type": _JSON_TYPES[parameter.annotation],
            }
            if parameter.default is not parameter.empty:
                properties[name]["default"] = parameter.default
        schema = {
            "type": "object",
            "title": f"{listing['name']}Arguments",
            "properties": properties,
        }
        required = [name for name in properties if "default" not in properties[name]]
        if required:
            schema["required"] = required
        self.listing = {**listing, "inputSchema": schema}

    def call(self, arguments: dict) -> str:
        converted, problems = {}, []
        for name, parameter in self.parameters.items():
            if name in arguments:
                try:
                    converted[name] = _convert(parameter.annotation, arguments[name])
                except ValueError as exc:
                    problems.append(f"argument `{name}` {exc}")
            elif parameter.default is parameter.empty:
                problems.append(f"argument `{name}` is required")
        if problems:
            raise ValueError("; ".join(problems))
        return self.function(**converted)


class Server:
    def __init__(self, name: str, version: str) -> None:
        self.info = {"name": name, "version": version}
        self.tools: dict[str, _Tool] = {}

    def tool(self, name: str, description: str, meta: dict | None = None) -> Callable:
        """Decorator that registers a function; its signature becomes the schema."""
        listing = {"name": name, "description": description}
        if meta:
            listing["_meta"] = meta

        def register(function: Callable[..., str]) -> Callable[..., str]:
            self.tools[name] = _Tool(function, listing)
            return function

        return register

    def serve(self, reader: BinaryIO, writer: BinaryIO) -> None:
        """Answer requests until the client closes its end."""
        for line in iter(reader.readline, b""):
            answer = self._answer(line)
            if answer is None:
                continue
            text = json.dumps({"jsonrpc": "2.0", **answer}, ensure_ascii=False)
            try:
                writer.write(text.encode("utf-8", "replace") + b"\n")
                writer.flush()
            except OSError:  # the client has gone without closing its end first
                with contextlib.suppress(OSError):
                    writer.close()  # or Python reports the unsent rest at exit
                return

    def _answer(self, line: bytes) -> dict | None:
        try:
            # A bad byte spoils its own character, not the answer to the request.
            message = json.loads(line.decode("utf-8", "replace"))
        except (ValueError, RecursionError) as exc:
            return _error(None, _PARSE_ERROR, f"Parse error: {exc}")
        if not isinstance(message, dict) or "method" not in message:
            return _error(None, _INVALID_REQUEST, "Invalid request")
        request_id, method, params = (message.get(k) for k in ("id", "method", "params"))
        if request_id is None:  # a notification
            return None
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _error(request_id, _INVALID_PARAMS, "`params` must be an object")
        if method == "initialize":
            return {"id": request_id, "result": self._initialize(params)}
        if method == "ping":
            return {"id": request_id, "result": {}}
        if method == "tools/list":
            tools = [tool.listing for tool in self.tools.values()]
            return {"id": request_id, "result": {"tools": tools}}
        if method == "tools/call":
            return self._call(request_id, params)
        return _error(request_id, _METHOD_NOT_FOUND, f"Method not found: {method}")

    def _initialize(self, params: dict) -> dict:
        asked = params.get("protocolVersion")
        return {
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": self.info,
        }

    def _call(self, request_id: Any, params: dict) -> dict:
        name, arguments = params.get("name"), params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return _error(
                request_id, _INVALID_PARAMS, "`name` must be text and `arguments` an object"
            )
        failed = True
        if name not in self.tools:
            text = f"Unknown tool: {name}"
        else:
            try:
                text, failed = self.tools[name].call(arguments), False
            except Exception as exc:  # noqa: BLE001 -- the caller reads it; the server goes on
                text = f"Error executing tool {name}: {str(exc) or type(exc).__name__}"
        content = [{"type": "text", "text": text}]
        return {"id": request_id, "result": {"content": content, "isError": failed}}


def _error(request_id: Any, code: int, message: str) -> dict:
    return {"id": request_id, "error": {"code": code, "message": message}}
