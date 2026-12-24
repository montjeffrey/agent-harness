"""The JSON-RPC layer of the MCP server, driven in-process.

The expected answers were recorded from this server while it still ran on the
`mcp` SDK (1.30.0), so clients keep seeing what they saw. What changed on
purpose: no `outputSchema`, no `structuredContent`, no empty prompt and
resource lists, and unknown methods get "method not found".
"""

from __future__ import annotations

import io
import json
import tomllib
from pathlib import Path

import pytest

from harness import mcp_server

ROOT = Path(__file__).resolve().parent.parent
# One tool per line. After a deliberate change to a tool, update its line.
RECORDED_TOOLS = ROOT / "tests" / "fixtures" / "mcp_tools_list.jsonl"


@pytest.fixture()
def server(monkeypatch: pytest.MonkeyPatch):
    """The real tools on dispatchers that echo what reached them."""

    def echo(tool: str, arguments: dict) -> str:
        if "boom" in arguments.values():
            raise RuntimeError("the tool failed: \u65e5\u672c")
        if "silent" in arguments.values():
            raise TimeoutError
        return json.dumps([tool, arguments])

    for name in ("dispatch", "dispatch_memory", "dispatch_work"):
        monkeypatch.setattr(mcp_server, name, echo)
    return mcp_server._build_server()


def talk(server, *messages: dict | bytes) -> list[dict]:
    lines = [
        message if isinstance(message, bytes)
        else json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False).encode("utf-8")
        for message in messages
    ]
    sent = io.BytesIO()
    server.serve(io.BytesIO(b"\n".join(lines) + b"\n"), sent)
    return [json.loads(line) for line in sent.getvalue().splitlines()]


def call(server, tool: str, arguments: object) -> dict:
    params = {"name": tool, "arguments": arguments}
    [answer] = talk(server, {"id": 1, "method": "tools/call", "params": params})
    return answer


def received(server, tool: str, arguments: object) -> dict:
    result = call(server, tool, arguments)["result"]
    [block] = result["content"]
    assert result["isError"] is False, block
    name, values = json.loads(block["text"])
    assert name == tool
    return values


def error_text(server, tool: str, arguments: object) -> str:
    result = call(server, tool, arguments)["result"]
    [block] = result["content"]
    assert result["isError"] is True, block
    return block["text"]


def test_tools_list_is_what_the_sdk_served(server) -> None:
    recorded = [json.loads(line) for line in RECORDED_TOOLS.read_text("utf-8").splitlines()]
    [answer] = talk(server, {"id": 1, "method": "tools/list"})
    assert len(recorded) == 21
    assert answer["result"] == {"tools": recorded}


@pytest.mark.parametrize(
    ("asked", "offered"),
    [
        *[(v, v) for v in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")],
        *[(v, "2025-11-25") for v in ("2026-06-18", "1999-01-01", None, ["2025-06-18"])],
    ],
)
def test_handshake_version(server, asked, offered) -> None:
    [answer] = talk(
        server, {"id": "a", "method": "initialize", "params": {"protocolVersion": asked}}
    )
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    assert answer == {
        "jsonrpc": "2.0",
        "id": "a",
        "result": {
            "protocolVersion": offered,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "agent-harness", "version": project["version"]},
        },
    }


def test_handshake_version_of_an_installed_copy(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(mcp_server, "__file__", str(tmp_path / "harness" / "mcp_server.py"))
    assert mcp_server._version() == "unknown"
    # Another package may leave its own `pyproject.toml` in site-packages.
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n', "utf-8")
    (tmp_path / "agent_harness_kit-9.8.7.dist-info").mkdir()
    assert mcp_server._version() == "9.8.7"


def test_handshake_after_a_probe_and_ping_at_any_time(server) -> None:
    """Claude Code asks for `server/discover` first and falls back on an error."""
    answers = talk(
        server,
        {"id": 0, "method": "server/discover"},
        {"id": 1, "method": "ping"},
        {"id": 2, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"id": 3, "method": "ping"},
    )
    assert answers[0]["error"]["code"] == -32601
    assert answers[1]["result"] == answers[3]["result"] == {}
    assert answers[2]["result"]["protocolVersion"] == "2025-06-18"


@pytest.mark.parametrize(
    ("line", "code"),
    [
        pytest.param(b"{not json", -32700, id="not json"),
        pytest.param(b"", -32700, id="empty"),
        pytest.param(b"\xff\xfe\xfd", -32700, id="not utf-8"),
        pytest.param(b"[" * 100_000, -32700, id="nested too deep"),
        pytest.param(b"[]", -32600, id="a list"),
        pytest.param(b'"text"', -32600, id="a string"),
        pytest.param(b'{"jsonrpc": "2.0", "id": 1}', -32600, id="no method"),
    ],
)
def test_malformed_line_gets_an_error_and_the_loop_goes_on(server, line, code) -> None:
    error, pong = talk(server, line, {"id": 2, "method": "ping"})
    assert (error["id"], error["error"]["code"]) == (None, code)
    assert pong == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_notification_gets_no_reply(server) -> None:
    answers = talk(
        server,
        {"method": "notifications/initialized"},
        {"method": "notifications/cancelled", "params": {"requestId": 1}},
        {"method": "notifications/unheard-of"},
        {"id": None, "method": "ping"},
        {"id": 7, "method": "ping"},
    )
    assert [answer["id"] for answer in answers] == [7]


@pytest.mark.parametrize(
    ("sent", "got"),
    [
        (3, 3), ("3", 3), (" 3 ", 3), ("+3", 3), ("-3", -3), ("1_000", 1000), ("007", 7),
        ("3.0", 3), (3.0, 3), (True, 1), (10**30, 10**30),
        *[(bad, None) for bad in (
            "3.5", "3.", "3e2", "", "three", "true", "null", "[3]", "\u0663", 3.5, None, [3]
        )],
    ],
)
def test_arguments_that_are_numbers(server, sent, got) -> None:
    arguments = {"term": "x", "depth": sent}
    if got is None:
        assert "`depth`" in error_text(server, "graph_find", arguments)
    else:
        depth = received(server, "graph_find", arguments)["depth"]
        assert (depth, type(depth)) == (got, int)


@pytest.mark.parametrize(
    ("sent", "got"),
    [
        *[(v, True) for v in (True, "true", "True", "TRUE", "yes", "on", "t", "y", "1", 1, 1.0)],
        *[(v, False) for v in (False, "false", "no", "off", "f", "n", "0", 0, 0.0)],
        *[(v, None) for v in ("", " true ", "maybe", "2", "null", "[]", 2, 0.5, None, [])],
    ],
)
def test_arguments_that_are_flags(server, sent, got) -> None:
    arguments = {"cross_check": sent}
    if got is None:
        assert "`cross_check`" in error_text(server, "memory_context", arguments)
    else:
        assert received(server, "memory_context", arguments)["cross_check"] is got


@pytest.mark.parametrize("sent", [None, 5, True, ["x"], {"a": 1}])
def test_arguments_that_should_be_text(server, sent) -> None:
    assert "`term`" in error_text(server, "graph_find", {"term": sent})


def test_arguments_with_half_an_emoji_never_reach_the_tool(server) -> None:
    """No file can store one, so a tool would fail with its work half written."""
    params = {"name": "graph_find", "arguments": {"term": "cut \ud83d"}}
    line = json.dumps({"id": 1, "method": "tools/call", "params": params}).encode("ascii")
    [answer] = talk(server, line)
    assert answer["result"]["isError"] is True
    assert "`term`" in answer["result"]["content"][0]["text"]


def test_arguments_missing_extra_or_absent(server) -> None:
    assert received(server, "graph_find", {"term": "x", "bogus": 1}) == {
        "term": "x", "depth": 1, "memory": "auto"
    }
    assert "`term`" in error_text(server, "graph_find", {})
    assert "`summary`" in error_text(server, "memory_remember", {"type": "decision"})
    both = error_text(server, "memory_remember", {})
    assert "`type`" in both and "`summary`" in both
    assert received(server, "memory_tasks", None) == {"project": ""}
    for params in ({"arguments": {}}, {"name": "memory_tasks", "arguments": [1]}, [1]):
        [answer] = talk(server, {"id": 1, "method": "tools/call", "params": params})
        assert answer["error"]["code"] == -32602


def test_arguments_reach_a_failing_or_unknown_tool_as_an_error_result(server) -> None:
    failed = error_text(server, "graph_find", {"term": "boom"})
    assert failed == "Error executing tool graph_find: the tool failed: \u65e5\u672c"
    unnamed = error_text(server, "graph_find", {"term": "silent"})
    assert unnamed == "Error executing tool graph_find: TimeoutError"
    assert error_text(server, "nope", {"a": 1}) == "Unknown tool: nope"


@pytest.mark.parametrize(
    "text", ["", "123", '{"a": 1}', "caf\u00e9 \u65e5\u672c \U0001f680 \u03a9", "a\nb\r\nc\u2028d"]
)
def test_non_ascii_and_odd_text_arrives_and_returns_unchanged(server, text) -> None:
    assert received(server, "graph_find", {"term": text})["term"] == text


def test_non_ascii_byte_that_is_not_utf_8_spoils_only_itself(server) -> None:
    params = {"name": "graph_find", "arguments": {"term": "caf\u00e9"}}
    request = {"id": 5, "method": "tools/call", "params": params}
    [answer] = talk(server, json.dumps(request, ensure_ascii=False).encode("latin-1"))
    assert answer["id"] == 5
    [block] = answer["result"]["content"]
    assert json.loads(block["text"])[1]["term"] == "caf\ufffd"


def test_non_ascii_result_is_readable_for_a_strict_client(server, monkeypatch) -> None:
    """Some parsers refuse the whole answer for half of a surrogate pair."""
    monkeypatch.setattr(mcp_server, "dispatch", lambda *_: "cut \ud83d \u65e5\u672c")
    [block] = call(server, "graph_find", {"term": "x"})["result"]["content"]
    assert block["text"] == "cut ? \u65e5\u672c"


def test_a_client_that_vanished_ends_the_loop(server) -> None:
    class Gone(io.RawIOBase):
        def writable(self) -> bool:
            return True

        def write(self, _data) -> int:
            raise BrokenPipeError

    ping = b'{"id": 1, "method": "ping"}\n'
    requests, answers = io.BytesIO(ping * 2), io.BufferedWriter(Gone())
    server.serve(requests, answers)
    assert requests.read() == ping  # it stopped at the first
    assert answers.closed  # an open one with unsent data prints a traceback at exit
