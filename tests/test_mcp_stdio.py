"""End-to-end latency guard for the stdio MCP transport.

This file exists because of a bug that **cannot** be reproduced in-process.
Inside `harness.mcp_server` running over stdio, every `subprocess.run(["git",
...])` blocked before git even started -- GIT_TRACE wrote nothing -- until the
call's own `timeout` fired, because the git child inherited the server's live
JSON-RPC stdin pipe. `memory_context` reaches two such calls through
`memory_graph.build_annotator` -> `graph_location.report_health`, so it cost a
flat 20 s per call; one live session hung for half an hour on it.

The same git commands took 0.03 s in-process, from the CLI, and from a plain
script launched with the same process-creation flags. Only a real server,
driven over a real stdio pipe, shows the failure -- hence this file. The server
now moves its protocol pipes to private handles before it serves, and reads
them only between calls; the tests below prove that this holds.
`stdin=subprocess.DEVNULL` at every git call site is a second guard, tested in
tests/test_graph_location.py and tests/test_work.py.
"""

from __future__ import annotations

import importlib.util
import json
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

# Launch the server from this checkout so `-m harness.mcp_server` resolves to
# the working tree rather than any installed copy.
CHECKOUT_ROOT = Path(__file__).resolve().parent.parent
SERVER = ["-m", "harness.mcp_server"]

# The budget the tool must meet. With the fix a `memory_context` call over
# stdio lands around 0.1 s; with the bug it is 20 s. Two seconds is far enough
# above the former and far enough below the latter that neither Windows
# process-spawn jitter nor a slow CI box can flip the verdict.
BUDGET_SECONDS = 2.0

# A hard cap so a regression *fails* rather than wedging the suite. Generous
# on purpose: it is a deadlock guard, not a second latency assertion.
HARD_TIMEOUT_SECONDS = 120.0

# Captured at import, before any fixture moves home: only ever read.
REAL_MODEL = Path.home() / ".cache/chroma/onnx_models/all-MiniLM-L6-v2/onnx"
MODEL_FILES = (
    "config.json", "model.onnx", "special_tokens_map.json",
    "tokenizer.json", "tokenizer_config.json", "vocab.txt",
)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture()
def graph_repo(tmp_path: Path) -> Path:
    """A committed, clean git repo holding a `graphify-out/graph.json`.

    Clean and non-stale on purpose: `report_health` short-circuits on a dirty
    tree after a single git call, which would leave the second call site
    (`git rev-parse HEAD`) unexercised. `graphify-out/` is gitignored so the
    graph itself does not dirty the tree.
    """
    repo = tmp_path / "graph-repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text("graphify-out/\n", encoding="utf-8")

    _git(repo.parent, "init", repo.name)
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    head = _git(repo, "rev-parse", "HEAD")

    out = repo / "graphify-out"
    out.mkdir()
    (out / "graph.json").write_text(
        json.dumps(
            {
                "built_at_commit": head,
                "nodes": [
                    {
                        "id": "n1",
                        "label": "main",
                        "source_file": "src/app.py",
                        "source_location": "1-2",
                        "community_name": "app",
                        "metadata": {"kind": "function"},
                    }
                ],
                "links": [],
            }
        ),
        encoding="utf-8",
    )
    return repo


def _timed(client: "_RawClient", tool: str, arguments: dict) -> tuple[float, str]:
    start = time.monotonic()
    text = client.call(tool, arguments, HARD_TIMEOUT_SECONDS)
    return time.monotonic() - start, text


def test_memory_context_over_stdio_returns_promptly(graph_repo: Path, tmp_path: Path) -> None:
    """`memory_context` must not pay a git timeout per call.

    With the inherited-stdin bug this took ~20 s (two 10 s git timeouts). The
    assertion is a latency budget rather than an exact figure because the only
    failure mode being guarded against is off by two orders of magnitude.

    Both calls are timed. The first is the one that catches an inherited-stdin
    regression, since it is the call that actually shells out to git. The
    second catches a regression in the server's health cache, which is what
    keeps a *burst* of tool calls from re-paying for those git subprocesses.
    """
    arguments = {"project": str(graph_repo), "max_chars": 1000}
    with _RawClient(SERVER, tmp_path / "stderr") as client:
        # Warm-up on a tool that touches no git: it pays the one-time lazy
        # import of the harness.memory_* modules so that cost is not charged
        # to the measurement below.
        client.call("memory_status", {"project": str(graph_repo)})
        first, text = _timed(client, "memory_context", arguments)
        second, _ = _timed(client, "memory_context", arguments)

    assert text.strip(), "memory_context returned an empty packet"
    assert first < BUDGET_SECONDS, (
        f"memory_context took {first:.2f}s over stdio (budget {BUDGET_SECONDS}s). "
        "A git subprocess is almost certainly inheriting the server's JSON-RPC "
        "stdin pipe again -- check `_claim_protocol_pipes` in "
        "harness/mcp_server.py, then stdin=subprocess.DEVNULL in "
        "harness/graph_location.py and harness/work.py."
    )
    assert second < BUDGET_SECONDS, (
        f"a repeat memory_context took {second:.2f}s over stdio "
        f"(budget {BUDGET_SECONDS}s); the graph-health cache in "
        "harness/mcp_server.py may have regressed."
    )


# --- the topic-scoped tools over the same transport -----------------------


def test_filtered_context_and_cross_project_search_over_stdio(
    graph_repo: Path, tmp_path: Path
) -> None:
    """`memory_search` with `projects="all"` is the call that reads the registry
    and, for each registered project, resolves a selector -- the path most
    likely to grow a lazy native import or a per-project subprocess. The
    isolated home has no registry, so the expected answer is the current
    project alone plus a note saying why.
    """
    from harness import memory_store

    memory_store.init_project(graph_repo)
    memory_store.append_entries(
        [
            {"type": "decision", "scope": "project", "status": "accepted",
             "confidence": "confirmed", "source": {"manual": True},
             "summary": "Retry policy uses exponential backoff", "tags": ["retry"]},
            {"type": "lesson", "scope": "project", "status": "accepted",
             "confidence": "confirmed", "source": {"manual": True},
             "summary": "Logging is local JSONL", "tags": ["logging"]},
        ],
        directory=memory_store.project_memory_dir(graph_repo),
    )

    project = str(graph_repo)
    with _RawClient(SERVER, tmp_path / "stderr") as client:
        client.call("memory_status", {"project": project})
        context_seconds, context = _timed(client, "memory_context", {
            "project": project, "max_chars": 1000, "query": "retry",
            "tags": "retry", "types": "decision",
        })
        search_seconds, search = _timed(client, "memory_search", {
            "project": project, "query": "retry backoff", "projects": "all",
        })

    assert "exponential backoff" in context and "local JSONL" not in context
    assert "filters applied (tags: retry; types: decision); 1 entry excluded" in context
    assert context_seconds < BUDGET_SECONDS, f"filtered memory_context took {context_seconds:.2f}s"

    assert search.startswith("# Memory search: retry backoff")
    assert "exponential backoff" in search
    # `init_project` registered this repo alone in the isolated registry, so
    # "all" resolves to the current project with a note saying so.
    assert "no other projects registered on this machine" in search
    assert search_seconds < BUDGET_SECONDS, f"memory_search took {search_seconds:.2f}s"


# --- the protocol pipes and the semantic stack ----------------------------

# The real start-up path, with test tools registered on the server it builds.
PROBE = r"""
import ctypes, os, subprocess
from harness import mcp_server

build = mcp_server._build_server


def build_with_probes():
    server = build()

    @server.tool("git_reads_stdin", "")
    def git_reads_stdin() -> str:
        # No `stdin` argument on purpose: the child inherits the server's.
        return subprocess.run(
            ["git", "hash-object", "--stdin"], capture_output=True, text=True, timeout=20
        ).stdout.strip()

    @server.tool("stray_print", "")
    def stray_print() -> str:
        print("STRAY-PRINT")
        os.write(1, b"STRAY-FD")
        return "h\u00e9llo \u65e5\u672c \u03a9"

    @server.tool("private_bytes", "")
    def private_bytes() -> str:
        class Counters(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_uint32), ("faults", ctypes.c_uint32)]
            _fields_ += [(f"f{i}", ctypes.c_size_t) for i in range(9)]

        kernel32, psapi = ctypes.WinDLL("kernel32"), ctypes.WinDLL("psapi")
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32
        ]
        counters = Counters(cb=ctypes.sizeof(Counters))
        assert psapi.GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb
        )
        return str(counters.f8)  # PrivateUsage

    return server


mcp_server._build_server = build_with_probes
raise SystemExit(mcp_server.main([]))
"""


class _RawClient:
    """Newline-delimited JSON-RPC on real pipes; keeps any junk on the stream."""

    def __init__(self, args: list[str], stderr_path: Path) -> None:
        self.stderr_path = stderr_path
        # A file, not a pipe: a full pipe would block the server.
        self.errors = stderr_path.open("wb")
        self.proc = subprocess.Popen(
            [sys.executable, *args], cwd=str(CHECKOUT_ROOT),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.errors,
        )
        self.answers: queue.Queue = queue.Queue()
        self.junk: list[bytes] = []
        self.sent = 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        for line in self.proc.stdout:
            try:
                self.answers.put(json.loads(line.decode("utf-8")))
            except ValueError:
                self.junk.append(line)

    def _send(self, message: dict) -> None:
        line = json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False)
        self.proc.stdin.write(line.encode("utf-8") + b"\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict, timeout: float = 30.0) -> dict:
        self.sent += 1
        self._send({"id": self.sent, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            try:
                answer = self.answers.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                raise AssertionError(f"no answer to {method} within {timeout}s") from None
            if answer.get("id") == self.sent:
                return answer["result"]

    def call(self, tool: str, arguments: dict | None = None, timeout: float = 10.0) -> str:
        result = self.request(
            "tools/call", {"name": tool, "arguments": arguments or {}}, timeout
        )
        assert not result.get("isError"), result
        return "\n".join(block.get("text", "") for block in result["content"])

    def __enter__(self) -> "_RawClient":
        try:
            self.request("initialize", {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "raw", "version": "0"},
            })
            self._send({"method": "notifications/initialized"})
        except BaseException:  # `with` calls __exit__ only once this returned
            self.proc.kill()
            self.proc.wait()
            self.reader.join(5)
            self.errors.close()
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        self.proc.stdin.close()
        try:
            code = self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
            raise AssertionError("the server did not exit when its input closed") from None
        finally:
            self.reader.join(5)
            self.errors.close()
        assert code == 0, self.stderr_path.read_text(encoding="utf-8", errors="replace")


def _installed(*modules: str) -> None:
    missing = [m for m in modules if importlib.util.find_spec(m) is None]
    if missing:
        pytest.skip(f"not installed: {', '.join(missing)}")


def _memory_project(root: Path) -> Path:
    from harness import memory_store

    root.mkdir()
    memory_store.init_project(root)
    topics = ("retry backoff", "login flow", "log rotation", "cache expiry",
              "schema migration", "release tags", "timezone bug", "font loading")
    memory_store.append_entries(
        [
            {"type": "decision", "scope": "project", "status": "accepted",
             "confidence": "confirmed", "source": {"manual": True},
             "summary": f"Decided how to handle {topic}"}
            for topic in topics
        ],
        directory=memory_store.project_memory_dir(root),
    )
    return root


def test_a_child_with_inherited_stdin_returns_promptly(tmp_path: Path) -> None:
    with _RawClient(["-c", PROBE], tmp_path / "stderr") as client:
        seconds, digest = _timed(client, "git_reads_stdin", {})
    assert digest == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"  # of no bytes at all
    assert seconds < 2.0


def test_a_stray_print_never_reaches_the_client(tmp_path: Path) -> None:
    with _RawClient(["-c", PROBE], tmp_path / "stderr") as client:
        assert client.call("stray_print") == "h\u00e9llo \u65e5\u672c \u03a9"
        errors = client.stderr_path.read_bytes()  # there at once, not only at exit
        assert b"STRAY-PRINT" in errors and b"STRAY-FD" in errors
    # Checked after exit, when anything still buffered has been flushed.
    assert client.junk == []


def test_exits_on_eof_within_a_second(tmp_path: Path) -> None:
    with _RawClient(SERVER, tmp_path / "stderr") as client:
        start = time.monotonic()
        client.proc.stdin.close()
        assert client.proc.wait(timeout=5) == 0
        assert time.monotonic() - start < 1.0


def test_idle_imports_neither_the_sdk_nor_anything_semantic(tmp_path: Path) -> None:
    with _RawClient(["-X", "importtime", *SERVER], tmp_path / "stderr") as client:
        client.request("tools/list", {})
    log = client.stderr_path.read_text(encoding="utf-8", errors="replace")
    imported = {
        line.rsplit("|", 1)[1].strip().split(".")[0]
        for line in log.splitlines()
        if line.startswith("import time:")
    }
    assert "harness" in imported
    assert not imported & {"mcp", "pydantic", "chromadb", "numpy", "onnxruntime"}


def test_native_import_inside_a_tool_call(tmp_path: Path) -> None:
    """An empty index folder reaches the chromadb import and needs no model."""
    _installed("chromadb")
    from harness import memory_index, memory_store

    project = _memory_project(tmp_path / "proj")
    memory_index.index_dir_for(memory_store.project_id_for(project)).mkdir(parents=True)
    with _RawClient(SERVER, tmp_path / "stderr") as client:
        packet = client.call(
            "memory_context", {"project": str(project), "query": "retry backoff"}
        )
    assert "not query-ready" in packet and "chroma.sqlite3" in packet


def test_semantic_query_keeps_its_ranking_with_model_released(
    tmp_path: Path, isolated_home: Path
) -> None:
    _installed("chromadb")
    if not all((REAL_MODEL / name).is_file() for name in MODEL_FILES):
        pytest.skip(f"the embedding model is not cached at {REAL_MODEL}")
    model = isolated_home / ".cache/chroma/onnx_models/all-MiniLM-L6-v2/onnx"
    model.mkdir(parents=True)
    for name in MODEL_FILES:
        shutil.copyfile(REAL_MODEL / name, model / name)
    project = _memory_project(tmp_path / "proj")
    built = subprocess.run(
        [sys.executable, "-m", "harness.memory", "index", "--project", str(project)],
        cwd=str(CHECKOUT_ROOT), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=HARD_TIMEOUT_SECONDS,
    )
    assert built.returncode == 0, built.stderr

    arguments = {"project": str(project), "query": "how do we retry a failed request"}
    with _RawClient(["-c", PROBE], tmp_path / "stderr") as client:
        packets = [client.call("memory_context", arguments) for _ in range(10)]
        memory = int(client.call("private_bytes")) if sys.platform == "win32" else None
    assert all("selection: semantic" in packet for packet in packets)
    rankings = [re.findall(r"mem-\d{4}-\d{2}-\d{2}-\d+", p) for p in packets]
    assert rankings[0] and rankings[-1] == rankings[0]
    if memory is not None:
        assert memory < 110 * 2**20, f"{memory / 2**20:.0f} MB after ten queries"
