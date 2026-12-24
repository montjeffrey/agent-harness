"""Tests for `harness.footprint`, on a fake process table."""

from __future__ import annotations

import json

import pytest

from harness import footprint, procinfo

MB = 1024 * 1024
GB = 1024 * MB
SECRET = "--api-key=sk-test-not-a-real-key"
SERVER = ["python.exe", "-m", "harness.mcp_server"]

# pid: (name, parent, created, private MB or None, argv)
TABLE = {
    # The desktop app: main process, two helpers, one of which hosts a session.
    100: ("claude", 1, 10, 500, ["claude.exe"]),
    101: ("claude", 100, 11, 90, ["claude.exe", "--type=renderer"]),
    102: ("claude", 100, 11, 90, ["claude.exe", "--type=utility"]),
    200: ("claude", 102, 20, 300, ["claude.exe", "--output-format", "stream-json"]),
    201: ("conhost", 200, 21, None, None),
    # A session started from a terminal.
    300: ("pwsh", 1, 5, 80, ["pwsh.exe"]),
    301: ("claude", 300, 30, 400, ["claude", SECRET]),
    302: ("claude", 301, 31, 20, ["claude.exe", "-p", "helper"]),
    303: ("python", 301, 31, 4, SERVER),
    304: ("python", 303, 32, 60, SERVER),
    305: ("python", 301, 31, 30, ["python", "-X", "utf8", "-m", "harness.mcp_gate"]),
    306: ("node", 305, 32, 70, ["node", "downstream.js"]),
    307: ("cmd", 301, 31, 3, ["cmd.exe", "/c", "npx", "chrome-devtools-mcp@latest"]),
    308: ("node", 307, 32, 40, ["node", "C:\\npm\\bin\\npx-cli.js", "chrome-devtools-mcp@latest"]),
    309: ("node", 308, 33, 100, ["node", "C:\\npm\\chrome-devtools-mcp\\index.js"]),
    310: ("bash", 301, 31, 5, ["bash", "-c", "echo python -m harness.mcp_server"]),
    311: ("python", 301, 31, 50, ["python", "-m", "pytest", "tests/test_mcp_stdio.py"]),
    # Names 301 as parent but is older than it: the PID was reused.
    312: ("node", 301, 7, 999, ["node", "stranger.js"]),
    # A session whose own process cannot be read.
    400: ("codex", 1, 40, None, ["codex"]),
}


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> dict:
    rows = dict(TABLE)

    def identity(pid: int):
        row = rows.get(pid)
        return None if row is None else procinfo.ProcessIdentity(pid, row[2], None)

    def children() -> dict[int, list[int]]:
        mapping: dict[int, list[int]] = {}
        for pid, row in rows.items():
            mapping.setdefault(row[1], []).append(pid)
        return mapping

    fakes = {
        "process_table": lambda: ({pid: row[0] for pid, row in rows.items()}, children()),
        "process_identity": identity,
        "command_line": lambda pid: rows[pid][4],
        "private_bytes": lambda pid: None if rows[pid][3] is None else rows[pid][3] * MB,
        "private_bytes_measure": lambda: "private",
        "free_commit_bytes": lambda: 3 * GB,
        "headroom_bytes": lambda: 15 * GB + GB // 5,
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(procinfo, name, fake, raising=False)
    return rows


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = footprint.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def test_json_has_one_row_per_session(table: dict, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "--json")
    data = json.loads(out)
    assert code == 0
    assert (data["schema"], data["measure"]) == (1, "private")
    assert (data["free_commit_bytes"], data["headroom_bytes"]) == (3 * GB, 15 * GB + GB // 5)
    assert [(s["pid"], s["client"], s["processes"], s["unreadable"]) for s in data["sessions"]] == [
        (301, "claude", 11, 0),
        (200, "claude", 2, 1),
    ]
    roles = ("client", "harness_server", "gate", "other_servers", "other", "total")
    sizes = [tuple(s["bytes"][role] / MB for role in roles) for s in data["sessions"]]
    # other = helper claude 20 + cmd 3 + bash 5 + pytest 50
    assert sizes == [(400, 64, 100, 140, 78, 782), (300, 0, 0, 0, 0, 300)]


def test_a_process_that_exits_during_the_scan_is_not_unreadable(
    table: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    read = procinfo.private_bytes

    def launcher_exits(pid: int) -> int | None:
        if pid == 303:
            table.pop(pid, None)
            return None
        return read(pid)

    monkeypatch.setattr(procinfo, "private_bytes", launcher_exits)
    session = json.loads(run(capsys, "--json")[1])["sessions"][0]
    assert (session["processes"], session["unreadable"]) == (10, 0)
    assert session["bytes"]["harness_server"] == 60 * MB  # its child still counts


def test_one_snapshot_of_the_process_table_serves_every_session(
    table: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A snapshot is the slow part of a run, so it must not grow with the sessions.
    taken = []
    snapshot = procinfo.process_table
    monkeypatch.setattr(procinfo, "process_table", lambda: taken.append(1) or snapshot())
    assert len(json.loads(run(capsys, "--json")[1])["sessions"]) == 2
    assert len(taken) == 1


def test_desktop_app_with_macos_helper_names(
    table: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    table[101] = ("claude helper (renderer)", *table[101][1:])
    table[102] = ("claude helper", *table[102][1:])
    sessions = json.loads(run(capsys, "--json")[1])["sessions"]
    assert [s["pid"] for s in sessions] == [301, 200]


def _totals(capsys: pytest.CaptureFixture[str]) -> dict[int, dict[str, float]]:
    sessions = json.loads(run(capsys, "--json")[1])["sessions"]
    return {s["pid"]: {role: size / MB for role, size in s["bytes"].items()} for s in sessions}


@pytest.mark.parametrize("pid, parent, created", [
    (320, 310, 40),
    # Started in the same second as the outer one: macOS gives no finer time.
    (320, 301, 30),
    (319, 301, 30),
])
def test_a_session_inside_another_has_its_own_row(
    table: dict, capsys: pytest.CaptureFixture[str], pid: int, parent: int, created: int
) -> None:
    before = _totals(capsys)
    table[pid] = ("codex", parent, created, 75, ["codex", "exec", "review the diff"])
    table[321] = ("python", pid, created, 80, SERVER)
    after = _totals(capsys)
    inner = after.pop(pid)
    assert (inner["client"], inner["harness_server"], inner["total"]) == (75, 80, 155)
    assert after == before  # nothing is counted twice


@pytest.mark.parametrize("middle, inner", [(320, 330), (330, 320)])
def test_nested_sessions_keep_their_rows_when_processes_exit_during_the_scan(
    table: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    middle: int, inner: int,
) -> None:
    table[middle] = ("codex", 310, 40, 75, ["codex", "exec", "ask claude"])
    table[341] = ("python", middle, 41, 80, SERVER)
    table[342] = ("bash", middle, 41, 5, ["bash"])
    table[inner] = ("claude", 342, 42, 90, ["claude", "-p", "review"])
    table[343] = ("python", inner, 43, 60, SERVER)
    walk = procinfo.process_tree
    # The inner trees were read first. By now most of the outer session has exited.
    monkeypatch.setattr(procinfo, "process_tree", lambda pid, mapping: [
        found for found in walk(pid, mapping) if pid != 301 or found.pid in (301, middle)
    ])
    after = _totals(capsys)
    assert [after[pid]["total"] for pid in (301, middle, inner)] == [400, 160, 150]


def test_an_agent_that_exits_before_its_tree_is_read_is_left_out(
    table: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    read = procinfo.process_identity
    monkeypatch.setattr(procinfo, "process_identity", lambda pid: None if pid == 200 else read(pid))
    assert list(_totals(capsys)) == [301]


def test_an_agent_without_servers_of_its_own_stays_in_the_outer_session(
    table: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _totals(capsys)[301]
    table[320] = ("codex", 310, 40, 75, ["codex", "exec", "ask claude"])
    table[321] = ("claude", 320, 41, 90, ["claude", "-p", "review"])
    table[322] = ("python", 321, 42, 60, SERVER)
    after = _totals(capsys)
    assert 320 not in after
    assert after[301]["other"] - before["other"] == 75
    assert after[321]["total"] == 150


def test_a_service_is_listed_only_while_it_runs_servers(
    table: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    table[500] = ("codex", 1, 50, 80, ["codex", "-c", "x=1", "app-server"])
    assert 500 not in _totals(capsys)
    table[501] = ("python", 500, 51, 60, SERVER)
    assert _totals(capsys)[500]["total"] == 140


def test_a_session_started_by_an_idle_service_is_listed(
    table: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    table[500] = ("codex", 1, 50, 80, ["codex", "app-server"])
    table[501] = ("claude", 500, 51, 300, ["claude"])
    after = _totals(capsys)
    assert 500 not in after
    assert after[501]["total"] == 300


def test_a_harness_server_behind_a_package_runner_keeps_its_role(
    table: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _totals(capsys)[301]
    table[320] = ("uvx", 301, 31, 30, ["uvx", "--from", "agent-harness-kit[mcp]", "agent-harness-mcp"])
    table[321] = ("agent-harness-mcp", 320, 32, 70, ["agent-harness-mcp.exe"])
    after = _totals(capsys)[301]
    assert after["other_servers"] - before["other_servers"] == 30
    assert after["harness_server"] - before["harness_server"] == 70


def test_text_agrees_with_json_and_prints_no_arguments(
    table: dict, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = run(capsys)
    assert code == 0
    lines = out.splitlines()
    assert "private MB" in lines[0]
    assert lines[1].split() == ["claude", "301", "400", "64", "100", "140", "78", "782"]
    assert lines[2].split() == ["claude", "200", "300", "0", "0", "0", "0", "300"]
    assert "free commit 3.0 GB, headroom 15.2 GB" in out
    assert "1 process" in out  # the unreadable one is mentioned
    _, json_out, json_err = run(capsys, "--json")
    for text in (out, err, json_out, json_err):
        for leak in ("sk-test", "api-key", "stream-json", "mcp_server", "chrome-devtools"):
            assert leak not in text


def test_no_sessions_and_unknown_headroom(
    table: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for pid in (100, 101, 102, 200, 301, 302, 400):
        del table[pid]
    monkeypatch.setattr(procinfo, "free_commit_bytes", lambda: None)
    monkeypatch.setattr(procinfo, "headroom_bytes", lambda: None)
    code, out, _ = run(capsys)
    assert code == 0
    assert "No agent sessions" in out
    assert "free commit unknown, headroom unknown" in out
    data = json.loads(run(capsys, "--json")[1])
    assert data["sessions"] == [] and data["headroom_bytes"] is None


def test_low_memory_notice_counts_open_sessions(
    table: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(procinfo, "total_memory_bytes", lambda: 16 * GB)
    monkeypatch.setattr(procinfo, "headroom_bytes", lambda: 2 * GB)
    # 200, 301 and 400, which is open even though its memory cannot be read.
    notice = footprint.low_memory_notice()
    assert "headroom 2.0 GB, open agent sessions: 3" in notice
    monkeypatch.setattr(procinfo, "process_table", lambda: ({}, {}))
    notice = footprint.low_memory_notice()
    assert "headroom 2.0 GB" in notice and "sessions:" not in notice


def test_low_memory_notice_reads_nothing_more_when_headroom_is_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(procinfo, "headroom_bytes", lambda: None)
    # On macOS this starts `sysctl`, and there headroom is never known.
    monkeypatch.setattr(procinfo, "total_memory_bytes", lambda: pytest.fail("not needed"))
    assert footprint.low_memory_notice() == ""


@pytest.mark.parametrize("found", [({}, {1: [2]}), ({1: "claude"}, {})], ids=["no names", "no parents"])
def test_no_process_table_exits_1(
    table: dict, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], found: tuple
) -> None:
    monkeypatch.setattr(procinfo, "process_table", lambda: found)
    code, out, err = run(capsys)
    assert (code, out) == (1, "")
    assert len(err.splitlines()) == 1


@pytest.mark.parametrize(
    ("argv", "role"),
    [
        (["/usr/bin/python3.12", "-um", "harness.mcp_server"], "harness_server"),
        (["python", "/venv/bin/agent-harness-mcp"], "harness_server"),
        (["C:\\x\\agent-harness-gate.exe"], "gate"),
        (["python", "-W", "ignore", "-m", "harness.mcp_gate"], "gate"),
        (["python", "tool.py", "-m", "harness.mcp_server"], None),
        (["python", "-c", "x", "-m", "harness.mcp_server"], None),
        (["python", "-m", "mcp_server_git"], "other_servers"),
        (["uvx", "mcp-server-git"], "other_servers"),
        (["uv", "tool", "run", "--from", "mcp-server-git", "x"], "other_servers"),
        (["uv", "tool", "uvx", "mcp-server-git"], "other_servers"),
        (["uv", "run", "-m", "harness.mcp_server"], "harness_server"),
        (["uv", "run", "--extra", "mcp", "pytest"], None),
        (["uvx", "-p", "3.12", "--index-url", "https://pypi.example", "mcp-server-git"], "other_servers"),
        (["uvx", "-c", "limits.txt", "--cache-dir", "tmp", "mcp-server-git"], "other_servers"),
        (["npx", "-p", "@playwright/mcp", "cli"], "other_servers"),
        (["npx", "-c", "playwright-mcp"], None),
        (["npx", "--registry", "https://mcp.example", "eslint"], None),
        (["npx", "-y", "@modelcontextprotocol/server-filesystem", "."], "other_servers"),
        (["node", "/n/node_modules/@playwright/mcp/cli.js"], "other_servers"),
        (["node", "C:\\n\\node_modules\\.bin\\\\..\\@playwright\\mcp\\cli.js"], "other_servers"),
        (["node", "/n/node_modules/.bin/playwright-mcp"], "other_servers"),
        (["npm", "exec", "@playwright/mcp@latest"], "other_servers"),
        (["npm exec @playwright/mcp@latest --headless", "", ""], "other_servers"),
        (["node", "--env-file", ".env", "mcp-server.js"], "other_servers"),
        (["node", "C:\\n\\node_modules\\npm\\bin\\npx-cli.js", "-y", "@playwright/mcp"], "other_servers"),
        (["npm", "install", "@playwright/mcp"], None),
        (["node", "/home/u/mcp/build.js"], None),
        (["node", "mcp/build.js"], None),
        (["node", "tools\\mcp\\build.js"], None),
        (["bun", "x", "@modelcontextprotocol/server-filesystem"], "other_servers"),
        (["deno", "run", "npm:@playwright/mcp"], "other_servers"),
        (["git", "log", "--", "harness/mcp_server.py"], None),
        (["sh", "-c", "npx chrome-devtools-mcp"], None),
        (["mcpx"], None),
        ([], None),
        (None, None),
    ],
)
def test_role_comes_from_parsed_arguments(argv: list[str] | None, role: str | None) -> None:
    assert footprint._role(argv) == role
