"""Antigravity CLI (agy) hook adapters.

The payload shapes here were captured from agy 1.5.31 on 2026-12-15 by a probe
workspace hook that logged its stdin. A PreToolUse payload carries the call as
``toolCall: {name, args, id}``, and identifies the session with
``conversationId`` plus ``rootConversationId`` (the same value for a top-level
conversation, the parent's for a subagent). Current tool names are
``read_file`` / ``write_file`` / ``edit_file`` with a ``Path`` argument; older
builds used ``view_file`` (``AbsolutePath``) and ``write_to_file`` /
``replace_file_content`` / ``multi_replace_file_content`` (``TargetFile``).

The probe also settled the "no opinion" reply. agy's hooks doc says a missing
``decision`` defaults to ``"allow"``, which auto-approves the call; an empty
stdout leaves the user's own permission policy in charge and logs no error.
So a guard with nothing to say writes nothing, and only a deny writes JSON.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from hooks.antigravity import claim_guard, graph_read_guard, memory_context_hook, stop_capture_hook

ROOT_ID = "af1314ff-e065-4637-abfa-4dcdc9d901eb"
SUBAGENT_ID = "0b7d0c1e-1111-4222-8333-944455556666"
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _pre_tool(name: str, args: object, workspace: Path, *, conversation: str = ROOT_ID,
              root: str | None = ROOT_ID) -> dict:
    payload = {
        "conversationId": conversation,
        "cwd": str(workspace),
        "hookEventName": "PreToolUse",
        "modelName": "gemini-4-neon-medium",
        "stepIdx": 4,
        "toolCall": {"args": args, "id": "call_1", "name": name},
        "workspacePaths": [str(workspace)],
    }
    if root is not None:
        payload["rootConversationId"] = root
    return payload


def _run_main(module, payload: object, monkeypatch: pytest.MonkeyPatch, capsys) -> tuple[int, str]:
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    code = module.main()
    return code, capsys.readouterr().out


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    (project / ".git").mkdir(parents=True)
    return project


# --- memory: SessionStart ------------------------------------------------------


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Stub the shared Claude hook's side effects and record their calls."""
    calls: dict = {"emit": [], "session": [], "handoff": [], "telemetry": 0}
    shared = memory_context_hook.memory_context_hook

    def emit(root, session_id=None):
        calls["emit"].append((Path(root), session_id))
        return f"context for {Path(root).name}"

    def telemetry():
        calls["telemetry"] += 1
        return True

    monkeypatch.setattr(shared, "emit", emit)
    monkeypatch.setattr(shared, "navigation_hint", lambda root: "")
    monkeypatch.setattr(shared, "record_session_start",
                        lambda root, sid: calls["session"].append((Path(root), sid)))
    monkeypatch.setattr(shared, "record_handoff_start",
                        lambda root, sid: calls["handoff"].append((Path(root), sid)) or True)
    monkeypatch.setattr(shared, "start_daily_telemetry", telemetry)
    return calls


def test_session_start_injects_a_system_message_step(tmp_path: Path, recorded: dict) -> None:
    project = _project(tmp_path)

    out = memory_context_hook.render({
        "hookEventName": "SessionStart",
        "conversationId": ROOT_ID,
        "workspacePaths": [str(project)],
    })

    assert out == {"injectSteps": [{"systemMessage": {"systemMessage": "context for project"}}]}


def test_session_start_names_the_session_by_its_conversation_id(tmp_path: Path, recorded: dict) -> None:
    project = _project(tmp_path)

    memory_context_hook.render({
        "hookEventName": "SessionStart",
        "conversationId": ROOT_ID,
        "workspacePaths": [str(project)],
    })

    assert recorded["emit"] == [(project.resolve(), ROOT_ID)]
    assert recorded["session"] == [(project.resolve(), ROOT_ID)]
    assert recorded["handoff"] == [(project.resolve(), ROOT_ID)]
    assert recorded["telemetry"] == 1


def test_session_start_prefers_the_root_conversation(tmp_path: Path, recorded: dict) -> None:
    """A subagent's claims and packet belong to the conversation that spawned it."""
    project = _project(tmp_path)

    memory_context_hook.render({
        "hookEventName": "SessionStart",
        "conversationId": SUBAGENT_ID,
        "rootConversationId": ROOT_ID,
        "workspacePaths": [str(project)],
    })

    assert recorded["emit"] == [(project.resolve(), ROOT_ID)]


def test_session_start_finds_the_repository_above_the_workspace(tmp_path: Path, recorded: dict) -> None:
    project = _project(tmp_path)
    workspace = project / "src" / "pkg"
    workspace.mkdir(parents=True)

    memory_context_hook.render({"hookEventName": "SessionStart", "conversationId": ROOT_ID,
                                "workspacePaths": [str(workspace)]})

    assert recorded["emit"][0][0] == project.resolve()


def test_session_start_falls_back_to_the_payload_cwd(tmp_path: Path, recorded: dict) -> None:
    project = _project(tmp_path)

    memory_context_hook.render({"hookEventName": "SessionStart", "conversationId": ROOT_ID,
                                "cwd": str(project)})

    assert recorded["emit"][0][0] == project.resolve()


def test_session_start_never_treats_the_machine_store_as_a_project(
    tmp_path: Path, recorded: dict
) -> None:
    """``~/.agent-harness`` is the machine store; home is not a project."""
    home = Path.home()
    (home / ".agent-harness").mkdir(exist_ok=True)
    scratch = home / "scratch" / "notes"
    scratch.mkdir(parents=True)

    memory_context_hook.render({"hookEventName": "SessionStart", "conversationId": ROOT_ID,
                                "workspacePaths": [str(scratch)]})

    assert recorded["emit"][0][0] == scratch.resolve()


def test_session_start_in_the_home_folder_itself_stays_silent(recorded: dict) -> None:
    """Home's `.agent-harness` is the machine store; home is not an unenrolled project."""
    (Path.home() / ".agent-harness").mkdir(exist_ok=True)

    out = memory_context_hook.render({"hookEventName": "SessionStart", "conversationId": ROOT_ID,
                                      "workspacePaths": [str(Path.home())]})

    assert out == {}
    assert recorded["emit"] == []


def test_payload_is_read_as_utf8_whatever_the_console_code_page(monkeypatch) -> None:
    """agy writes raw UTF-8; Windows Python decodes stdin as cp1252 by default,
    which turned `café.py` into `cafÃ©.py` and let a claimed edit through."""
    from hooks.antigravity import _payload

    raw = json.dumps({"toolCall": {"name": "edit_file", "args": {"Path": "C:/Año/café.py"}}},
                     ensure_ascii=False).encode("utf-8")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="cp1252"))

    payload = _payload.read_stdin()

    assert payload["toolCall"]["args"]["Path"] == "C:/Año/café.py"


def test_claim_guard_denies_a_claimed_non_ascii_path_end_to_end(tmp_path: Path) -> None:
    """The real script, fed UTF-8 bytes with no UTF-8 mode forced in its environment."""
    import os

    from harness import work

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.test")
    _git(repo, "config", "user.name", "t")
    (repo / "café.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")
    work.start(repo, "Other work", "other-session", ["café.py"], now=NOW)
    payload = _pre_tool("edit_file", {"Path": str(repo / "café.py")}, repo)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    script = Path(claim_guard.__file__)

    result = subprocess.run([sys.executable, "-X", "utf8=0", str(script)],
                            input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                            capture_output=True, env=env, check=False)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["decision"] == "deny"


def test_session_start_without_any_workspace_stays_silent(recorded: dict) -> None:
    """agy runs plugin hooks in the plugin folder, so the process cwd is never the project."""
    assert memory_context_hook.render({"hookEventName": "SessionStart", "conversationId": ROOT_ID}) == {}
    assert recorded["emit"] == []


def test_pre_invocation_still_injects_once_for_an_old_plugin_file(tmp_path: Path, recorded: dict) -> None:
    """A checkout updated without re-running setup still has the PreInvocation entry."""
    project = _project(tmp_path)
    base = {"hookEventName": "PreInvocation", "conversationId": ROOT_ID,
            "workspacePaths": [str(project)]}

    later = memory_context_hook.render({**base, "invocationNum": 1})
    first = memory_context_hook.render({**base, "invocationNum": 0})

    assert later == {}
    assert first == {"injectSteps": [{"systemMessage": {"systemMessage": "context for project"}}]}
    assert "ephemeralMessage" not in json.dumps(first)


def test_memory_hook_main_writes_valid_json_on_garbage(monkeypatch, capsys) -> None:
    code, out = _run_main(memory_context_hook, "not json", monkeypatch, capsys)

    assert code == 0
    assert json.loads(out) == {}


# --- graph.json read guard --------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("read_file", {"Path": "C:\\repo\\graphify-out\\graph.json", "StartLine": 1}),
        ("view_file", {"AbsolutePath": "/repo/graphify-out/GRAPH.JSON"}),
    ],
)
def test_graph_guard_denies_reading_graph_json(tmp_path: Path, name: str, args: dict) -> None:
    verdict = graph_read_guard.decide(_pre_tool(name, args, tmp_path))

    assert verdict is not None
    assert verdict["decision"] == "deny"
    assert "graph_query" in verdict["reason"]


@pytest.mark.parametrize(
    "payload",
    [
        {"toolCall": {"name": "read_file", "args": {"Path": "C:/repo/graphify-out/graph.json.bak"}}},
        {"toolCall": {"name": "read_file", "args": {"Path": "C:/repo/README.md"}}},
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "type graphify-out\\graph.json"}}},
        {"toolCall": {"name": "read_file"}},
        {"toolCall": "read_file"},
        {},
        [],
        None,
    ],
)
def test_graph_guard_has_no_opinion_otherwise(payload: object) -> None:
    assert graph_read_guard.decide(payload) is None


def test_graph_guard_main_writes_nothing_when_it_allows(tmp_path, monkeypatch, capsys) -> None:
    payload = _pre_tool("read_file", {"Path": str(tmp_path / "README.md")}, tmp_path)

    assert _run_main(graph_read_guard, payload, monkeypatch, capsys) == (0, "")


def test_graph_guard_main_denies_with_exit_zero(tmp_path, monkeypatch, capsys) -> None:
    payload = _pre_tool("read_file", {"Path": "C:/x/graphify-out/graph.json"}, tmp_path)

    code, out = _run_main(graph_read_guard, payload, monkeypatch, capsys)

    assert code == 0
    assert json.loads(out)["decision"] == "deny"


def test_graph_guard_main_survives_garbage(monkeypatch, capsys) -> None:
    assert _run_main(graph_read_guard, "{not json", monkeypatch, capsys) == (0, "")


# --- work-claim guard -------------------------------------------------------------


@pytest.fixture
def shared_decide(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Replace the shared Claude check; files named claimed.py are claimed elsewhere."""
    seen: list[dict] = []
    shared = claim_guard.claude_claim_guard

    def decide(payload, work=None):
        seen.append(payload)
        if payload["tool_input"]["file_path"].endswith("claimed.py"):
            return shared.Verdict(allow=False, reason="claimed by task t-1")
        return shared.ALLOW

    monkeypatch.setattr(shared, "decide", decide)
    return seen


@pytest.mark.parametrize(
    ("name", "args", "path_key"),
    [
        ("write_file", {"Content": "x", "Overwrite": True}, "Path"),
        ("edit_file", {"Target": "a", "Replacement": "b"}, "Path"),
        ("write_to_file", {"CodeContent": "x"}, "TargetFile"),
        ("replace_file_content", {"TargetContent": "a"}, "TargetFile"),
        ("multi_replace_file_content", {"ReplacementChunks": []}, "TargetFile"),
    ],
)
def test_claim_guard_maps_every_edit_tool_onto_the_shared_check(
    tmp_path: Path, shared_decide: list[dict], name: str, args: dict, path_key: str
) -> None:
    target = str(tmp_path / "free.py")

    verdict = claim_guard.decide(_pre_tool(name, {**args, path_key: target}, tmp_path))

    assert verdict is None
    assert shared_decide == [{
        "tool_name": "Write",
        "session_id": ROOT_ID,
        "cwd": str(tmp_path),
        "tool_input": {"file_path": target},
    }]


def test_claim_guard_denies_a_path_another_session_claims(tmp_path: Path, shared_decide) -> None:
    verdict = claim_guard.decide(_pre_tool("edit_file", {"Path": str(tmp_path / "claimed.py")}, tmp_path))

    assert verdict == {"decision": "deny", "reason": "claimed by task t-1"}


def test_claim_guard_checks_as_the_root_conversation(tmp_path: Path, shared_decide) -> None:
    payload = _pre_tool("write_file", {"Path": str(tmp_path / "a.py")}, tmp_path,
                        conversation=SUBAGENT_ID, root=ROOT_ID)

    claim_guard.decide(payload)

    assert shared_decide[0]["session_id"] == ROOT_ID


def test_claim_guard_falls_back_to_the_conversation_id(tmp_path: Path, shared_decide) -> None:
    payload = _pre_tool("write_file", {"Path": str(tmp_path / "a.py")}, tmp_path, root=None)

    claim_guard.decide(payload)

    assert shared_decide[0]["session_id"] == ROOT_ID


@pytest.mark.parametrize(
    "payload",
    [
        {"toolCall": {"name": "read_file", "args": {"Path": "C:/repo/claimed.py"}}},
        {"toolCall": {"name": "run_command", "args": {"CommandLine": "echo > claimed.py"}}},
        {"toolCall": {"name": "write_file", "args": {}}},
        {"toolCall": {"name": "write_file", "args": {"Path": 7}}},
        {"toolCall": {"name": "write_file", "args": "C:/repo/claimed.py"}},
        {"toolCall": None},
        "write_file",
        None,
    ],
)
def test_claim_guard_has_no_opinion_on_anything_else(payload: object, shared_decide) -> None:
    assert claim_guard.decide(payload) is None
    assert shared_decide == []


def test_claim_guard_never_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def boom(payload, work=None):
        raise RuntimeError("store exploded")

    monkeypatch.setattr(claim_guard.claude_claim_guard, "decide", boom)

    assert claim_guard.decide(_pre_tool("write_file", {"Path": str(tmp_path / "a")}, tmp_path)) is None


def test_claim_guard_main_writes_nothing_when_it_allows(tmp_path, monkeypatch, capsys, shared_decide) -> None:
    payload = _pre_tool("write_file", {"Path": str(tmp_path / "free.py")}, tmp_path)

    assert _run_main(claim_guard, payload, monkeypatch, capsys) == (0, "")


def test_claim_guard_main_denies_with_exit_zero(tmp_path, monkeypatch, capsys, shared_decide) -> None:
    payload = _pre_tool("write_file", {"Path": str(tmp_path / "claimed.py")}, tmp_path)

    code, out = _run_main(claim_guard, payload, monkeypatch, capsys)

    assert code == 0
    assert json.loads(out) == {"decision": "deny", "reason": "claimed by task t-1"}


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def test_claim_guard_enforces_a_real_work_start_claim(tmp_path: Path) -> None:
    """End to end through harness.work: another session's claim is refused, our own is not."""
    from harness import work

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.test")
    _git(repo, "config", "user.name", "t")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-q", "-m", "init")
    work.start(repo, "Other work", "other-session", ["a.py"], now=NOW)

    foreign = claim_guard.decide(_pre_tool("edit_file", {"Path": str(repo / "a.py")}, repo))
    own = claim_guard.decide(_pre_tool("edit_file", {"Path": str(repo / "a.py")}, repo,
                                       conversation="other-session", root="other-session"))

    assert foreign is not None and foreign["decision"] == "deny"
    assert own is None


# --- Stop: progress and handoff capture ---------------------------------------------


@pytest.fixture
def captures(monkeypatch: pytest.MonkeyPatch) -> dict:
    calls: dict = {"scan": [], "handoff": []}
    monkeypatch.setattr(stop_capture_hook.progress_capture_hook, "scan",
                        lambda root, sid: calls["scan"].append((Path(root), sid)))

    class _Handoff:
        @staticmethod
        def capture(root, sid, transcript_path, last_message=None):
            calls["handoff"].append((Path(root), sid, transcript_path, last_message))

    monkeypatch.setattr(stop_capture_hook, "_handoff", lambda: _Handoff)
    return calls


def _stop(workspace: Path, **extra) -> dict:
    return {"hookEventName": "Stop", "conversationId": ROOT_ID, "rootConversationId": ROOT_ID,
            "workspacePaths": [str(workspace)], "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False, "executionNum": 0, **extra}


def test_stop_runs_progress_and_handoff_capture(tmp_path: Path, captures: dict) -> None:
    project = _project(tmp_path)

    assert stop_capture_hook.render(_stop(project)) == {}

    assert captures["scan"] == [(project.resolve(), ROOT_ID)]
    assert [(root, sid) for root, sid, _, _ in captures["handoff"]] == [(project.resolve(), ROOT_ID)]


def test_stop_never_passes_agy_transcripts_to_the_claude_parser(tmp_path: Path, captures: dict) -> None:
    project = _project(tmp_path)

    stop_capture_hook.render(_stop(project, transcriptPath=str(tmp_path / "transcript_full.jsonl")))

    assert captures["handoff"][0][2] is None


def test_stop_hands_off_the_final_planner_reply(tmp_path: Path, captures: dict) -> None:
    project = _project(tmp_path)
    transcript = tmp_path / "transcript_full.jsonl"
    steps = [
        {"step_index": 2, "type": "PLANNER_RESPONSE", "content": "first draft",
         "tool_calls": [{"name": "write_file", "args": {}}]},
        {"step_index": 3, "type": "TOOL_RESULT", "content": "ok"},
        {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "Both steps are complete."},
        {"step_index": 6, "type": "PLANNER_RESPONSE", "tool_calls": []},
        "not an object",
    ]
    transcript.write_text("\n".join(json.dumps(s) for s in steps) + "\n{broken\n", encoding="utf-8")

    stop_capture_hook.render(_stop(project, transcriptPath=str(transcript)))

    assert captures["handoff"][0][3] == "Both steps are complete."


def test_stop_skips_subagents(tmp_path: Path, captures: dict) -> None:
    project = _project(tmp_path)

    assert stop_capture_hook.render(_stop(project, conversationId=SUBAGENT_ID)) == {}

    assert captures == {"scan": [], "handoff": []}


def test_stop_captures_the_stop_that_ends_a_continued_turn(tmp_path: Path, captures: dict) -> None:
    """continuationActive stays true for every later Stop of a continued turn,
    including the one that really ends it, so it is no reason to skip."""
    project = _project(tmp_path)

    stop_capture_hook.render(_stop(project, continuationActive=True, executionNum=1))

    assert captures["scan"] == [(project.resolve(), ROOT_ID)]
    assert len(captures["handoff"]) == 1


def test_stop_without_a_workspace_does_nothing(captures: dict) -> None:
    assert stop_capture_hook.render({"hookEventName": "Stop", "conversationId": ROOT_ID}) == {}
    assert captures == {"scan": [], "handoff": []}


def test_stop_never_asks_to_continue(tmp_path, monkeypatch, capsys, captures) -> None:
    project = _project(tmp_path)

    code, out = _run_main(stop_capture_hook, _stop(project), monkeypatch, capsys)

    assert code == 0
    assert json.loads(out) == {}


def test_stop_main_survives_a_capture_crash(tmp_path, monkeypatch, capsys) -> None:
    project = _project(tmp_path)

    def boom(root, sid):
        raise RuntimeError("disk full")

    monkeypatch.setattr(stop_capture_hook.progress_capture_hook, "scan", boom)

    code, out = _run_main(stop_capture_hook, _stop(project), monkeypatch, capsys)

    assert (code, json.loads(out)) == (0, {})
