"""The session-start programs read and write UTF-8, whatever a pipe's default encoding is."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness import console, memory_store

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "hooks" / "claude" / "memory_context_hook.py"
CAPTURE = ROOT / "hooks" / "claude" / "handoff_capture_hook.py"
CHECK = ROOT / "harness" / "graph_check.py"
AUTO = ROOT / "harness" / "graph_auto.py"
QUERY = ROOT / "harness" / "graph_query.py"

# An arrow, an em dash, Japanese and an accent: cp1252 cannot write the first
# or the third, and writes the other two as bytes that are not UTF-8.
AWKWARD = "\u2192 \u2014 \u65e5\u672c caf\u00e9"
ENCODINGS = ("cp1252", "utf-8")


def _run(
    home: Path, script: Path, *args: str, encoding: str = "", stdin: bytes = b"", **more: str
) -> subprocess.CompletedProcess[bytes]:
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "PYTHONIOENCODING": encoding,
        "PYTHONPATH": str(ROOT),
        "AGENT_HARNESS_TELEMETRY_AUTO": "0",
        **more,
    }
    env.pop("AGENT_HARNESS_GRAPH_AUTO", None)
    return subprocess.run(
        [sys.executable, str(script), *args],
        cwd=home, env=env, input=stdin, capture_output=True, check=False, timeout=60,
    )


def _event(cwd: Path, **more: str) -> bytes:
    """The event as a client sends it: UTF-8, with nothing escaped."""
    return json.dumps({"cwd": str(cwd), **more}, ensure_ascii=False).encode("utf-8")


@pytest.fixture
def home(tmp_path: Path) -> Path:
    path = Path.home()  # the isolated one, so enrolment here and in the child agree
    path.mkdir(parents=True, exist_ok=True)
    return path


def _project(root: Path, summary: str) -> Path:
    root.mkdir()
    memory_store.init_project(root)
    entry = {
        "type": "decision", "scope": "project", "status": "accepted", "confidence": "confirmed",
        "source": {"manual": True}, "summary": summary,
    }
    memory_store.append_entries([entry], directory=memory_store.project_memory_dir(root))
    return root


def test_the_memory_packet_is_the_same_utf8_under_any_pipe_encoding(tmp_path: Path, home: Path) -> None:
    project = _project(tmp_path / "proj", f"Order {AWKWARD}.")

    runs = [_run(home, HOOK, encoding=encoding, stdin=_event(project)) for encoding in ENCODINGS]

    assert [run.returncode for run in runs] == [0, 0]
    assert f"Order {AWKWARD}." in runs[1].stdout.decode("utf-8")
    # The header carries the second it was generated in; the rest is compared byte for byte.
    first, second = (re.sub(rb"Generated \S+Z", b"Generated", run.stdout) for run in runs)
    assert first == second


@pytest.mark.parametrize("name", ["caf\u00e9", "\u65e5\u672c"])
@pytest.mark.parametrize("script", [HOOK, CHECK], ids=["memory", "graph"])
def test_the_event_is_read_as_utf8_under_any_pipe_encoding(
    tmp_path: Path, home: Path, script: Path, name: str
) -> None:
    project = _project(tmp_path / name, "Found by the event.")
    (project / ".git").mkdir()
    (project / "graphify-out").mkdir()
    (project / "graphify-out" / "graph.json").write_text("not a graph", encoding="utf-8")
    expected = "Found by the event." if script == HOOK else name

    for encoding in ENCODINGS:
        run = _run(home, script, encoding=encoding, stdin=_event(project))
        assert run.returncode == 0, run.stderr
        assert expected in run.stdout.decode("utf-8")


def test_the_last_reply_reaches_the_next_session_whole(tmp_path: Path, home: Path) -> None:
    project = _project(tmp_path / "proj", "Unrelated.")
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    for command in (("init", "-q"), (*who, "commit", "-q", "--allow-empty", "-m", "start")):
        subprocess.run(["git", "-C", str(project), *command], check=True, timeout=30)

    for encoding in ENCODINGS:
        reply, session = f"Fixed under {encoding}: {AWKWARD}.", f"from-{encoding}"
        assert _run(home, HOOK, encoding=encoding, stdin=_event(project, session_id=session)).returncode == 0
        (project / f"{session}.py").write_text("changed = 1\n", encoding="utf-8")
        event = _event(project, session_id=session, hook_event_name="SessionEnd", last_assistant_message=reply)
        assert _run(home, CAPTURE, encoding=encoding, stdin=event).returncode == 0
        packet = _run(home, HOOK, encoding=encoding, stdin=_event(project, session_id="next"))
        assert reply in packet.stdout.decode("utf-8")


def test_an_event_with_a_byte_order_mark_is_read(tmp_path: Path, home: Path) -> None:
    project = _project(tmp_path / "proj", "Found by the event.")

    run = _run(home, HOOK, encoding="cp1252", stdin=b"\xef\xbb\xbf" + _event(project))

    assert "Found by the event." in run.stdout.decode("utf-8")


def test_errors_are_the_same_utf8_under_any_pipe_encoding(tmp_path: Path, home: Path) -> None:
    graph = tmp_path / "graph.json"
    node = {"label": "caf\u00e9", "source_file": "\u65e5\u672c.py", "source_location": "L1"}
    graph.write_text(json.dumps({"nodes": [{"id": i, **node} for i in "ab"], "links": []}), encoding="utf-8")
    failing = tmp_path / "failing.py"
    failing.write_text(
        "from harness import graph_check\n"
        f"def check(*_args, **_more):\n    raise OSError({AWKWARD!r})\n"
        "graph_check.check = check\ngraph_check.main([])\n",
        encoding="utf-8",
    )

    for script, args, expected in (
        (QUERY, ("--graph", str(graph), "callers", "caf\u00e9"), "\u65e5\u672c.py"),
        (failing, (), AWKWARD),
    ):
        runs = [_run(home, script, *args, encoding=encoding) for encoding in ENCODINGS]
        assert expected in runs[1].stderr.decode("utf-8")
        assert runs[0].stderr == runs[1].stderr


@pytest.mark.parametrize("stdin", [b"", b"\xff\xfe bad", b"not json", b"[1]", b'{"cwd": 12}'])
@pytest.mark.parametrize("script", [HOOK, CHECK], ids=["memory", "graph"])
def test_unusable_input_counts_as_no_event(home: Path, script: Path, stdin: bytes) -> None:
    for encoding in ENCODINGS:
        run = _run(home, script, encoding=encoding, stdin=stdin)
        assert run.returncode == 0, run.stderr
        assert run.stderr == b""


@pytest.mark.parametrize(
    "args",
    [("status",), ("enable",), ("disable",), ("request",)],
    ids=["status", "enable", "disable", "request"],
)
def test_graph_auto_prints_the_same_utf8_under_any_pipe_encoding(tmp_path: Path, args: tuple[str, ...]) -> None:
    # The home holds the awkward characters, so every action prints a path with them.
    home = tmp_path / AWKWARD
    repo = home / "repo"
    repo.mkdir(parents=True)
    if args == ("request",):
        args = ("request", str(repo))

    runs = [_run(home, AUTO, *args, encoding=encoding) for encoding in ENCODINGS]

    assert [run.returncode for run in runs] == [0, 0]
    assert runs[0].stdout == runs[1].stdout
    assert runs[0].stdout.decode("utf-8")


def test_graph_check_names_a_repository_the_code_page_cannot_show(tmp_path: Path, home: Path) -> None:
    repo = tmp_path / AWKWARD
    repo.mkdir()

    runs = [_run(home, CHECK, encoding=encoding, stdin=_event(repo)) for encoding in ENCODINGS]

    assert [run.returncode for run in runs] == [0, 0]
    assert AWKWARD in runs[1].stdout.decode("utf-8")
    assert runs[0].stdout == runs[1].stdout


def test_a_lone_surrogate_in_an_entry_is_written_as_a_replacement_character(tmp_path: Path, home: Path) -> None:
    project = _project(tmp_path / "proj", "Half PAIR a pair.")
    inbox = memory_store.project_memory_dir(project) / "inbox.jsonl"
    inbox.write_text(inbox.read_text(encoding="utf-8").replace("PAIR", "\\ud800"), encoding="utf-8")

    for encoding in ENCODINGS:
        run = _run(home, HOOK, encoding=encoding, stdin=_event(project))
        assert run.returncode == 0, run.stderr
        assert re.search("Half ?\ufffd? ?a pair", run.stdout.decode("utf-8")), run.stdout


def test_a_lone_surrogate_in_a_path_is_written_as_a_replacement_character(tmp_path: Path, home: Path) -> None:
    repo = tmp_path / "half\udcff"
    try:
        repo.mkdir()
    except (OSError, UnicodeError):
        pytest.skip("this file system takes no such name")
    event = json.dumps({"cwd": str(repo)}).encode("ascii")  # escaped, as JSON carries it

    for encoding in ENCODINGS:
        run = _run(home, CHECK, encoding=encoding, stdin=event)
        assert run.returncode == 0, run.stderr
        assert "half\ufffd" in run.stdout.decode("utf-8")


def test_the_c_locale_keeps_the_bytes_of_a_path_that_is_not_text(tmp_path: Path) -> None:
    home = tmp_path / "half\udcff"
    try:
        home.mkdir()
    except (OSError, UnicodeError):
        pytest.skip("this file system takes no such name")

    run = _run(home, AUTO, "status", LC_ALL="C")

    # A path on Windows is not made of bytes, so there is nothing to keep.
    expected = str(home).replace("\udcff", "\ufffd").encode() if os.name == "nt" else os.fsencode(home)
    assert b"state folder: " + expected in run.stdout, (run.stdout, run.stderr)


def test_the_default_error_handler_of_a_windows_pipe_writes_valid_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="surrogateescape")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(console, "os", SimpleNamespace(name="nt"))

    console.utf8_output()
    print("half\udcff", end="", flush=True)

    assert out.buffer.getvalue().decode("utf-8") == "half\ufffd"


def test_a_repository_named_with_a_lone_surrogate_keeps_its_graph_line(tmp_path: Path, home: Path) -> None:
    project = tmp_path / "half\udcff"
    try:
        project.mkdir()
    except (OSError, UnicodeError):
        pytest.skip("this file system takes no such name")
    subprocess.run(["git", "init", "-q", str(project)], check=True, timeout=30)
    (project / "graphify-out").mkdir()
    (project / "graphify-out" / "graph.json").write_text('{"nodes": [], "links": []}', encoding="utf-8")
    (home / ".agent-harness").mkdir(exist_ok=True)
    event = json.dumps({"cwd": str(project)}).encode("ascii")
    assert _run(home, AUTO, "enable", encoding="utf-8").returncode == 0

    line = _run(home, CHECK, encoding="cp1252", stdin=event)

    assert line.stdout.decode("utf-8").startswith("[agent-harness] "), line.stderr


@pytest.mark.parametrize(
    ("script", "args"),
    [("graph_check.py", ()), ("graph_auto.py", ("status",)), ("graph_query.py", ("--help",))],
    ids=["check", "auto", "query"],
)
def test_a_script_uses_the_harness_it_ships_in_over_an_older_installed_one(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch, script: str, args: tuple[str, ...]
) -> None:
    installed = tmp_path / "site"
    shutil.copytree(
        ROOT / "harness", installed / "harness", ignore=shutil.ignore_patterns("__pycache__", "console.py")
    )
    monkeypatch.setattr(sys.modules[__name__], "ROOT", installed)  # what the child finds on its import path
    source = Path(__file__).resolve().parents[1] / "harness" / script

    run = _run(home, source, *args, encoding="cp1252", stdin=b"{}")

    assert run.returncode == 0, run.stderr


def _closed() -> io.TextIOWrapper:
    stream = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    stream.close()
    return stream


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.mark.parametrize("make", [lambda: None, _closed, _Terminal, io.StringIO], ids=["none", "closed", "tty", "text"])
def test_any_stream_is_accepted(monkeypatch: pytest.MonkeyPatch, make) -> None:
    monkeypatch.setattr(sys, "stdin", make())
    monkeypatch.setattr(sys, "stdout", make())

    console.utf8_output()

    assert console.read_event() == {}
