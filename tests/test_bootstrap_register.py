"""Tests for user-scope hook and MCP registration.

The bug these guard against: the registration step used to be inline
PowerShell that only ran on PowerShell 6+, so on stock Windows it aborted
the bootstrap after the install had already succeeded and left a machine
with working commands and no hooks. Nothing tested it because nothing
could -- it was shell. Now it is importable.

`isolated_home` (autouse, in conftest) points `Path.home()` at a tmp dir,
so every write here lands in the sandbox and not in the real `~/.claude`.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
from pathlib import Path

import pytest

from harness import bootstrap_register as br
from harness import pathsafe

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def harness_root() -> Path:
    """The real checkout -- the hook scripts have to exist to be registered."""
    return REPO_ROOT


def _commands(settings: dict, event: str) -> list[str]:
    return [
        hook["command"]
        for entry in settings["hooks"].get(event, [])
        for hook in entry.get("hooks", [])
    ]


def _hook_dicts(settings: dict, event: str) -> list[dict]:
    return [hook for entry in settings["hooks"].get(event, []) for hook in entry.get("hooks", [])]


def _to_exec_form(settings: dict, harness_root: Path) -> dict:
    """Rewrite every harness hook the way claude-profile-kit's hook-exec-form
    does: the interpreter becomes `command`, the script moves into `args`, and
    every other key keeps its place."""
    converted = json.loads(json.dumps(settings))
    for entries in converted["hooks"].values():
        for entry in entries:
            new_hooks = []
            for hook in entry["hooks"]:
                interpreter, _, _ = hook["command"].partition(" ")
                leaf = hook["command"].rsplit("/", 1)[-1].strip("\"'")
                rewritten: dict = {}
                for key, value in hook.items():
                    if key == "command":
                        rewritten["command"] = interpreter
                        rewritten["args"] = [f"{harness_root.as_posix()}/hooks/claude/{leaf}"]
                    else:
                        rewritten[key] = value
                new_hooks.append(rewritten)
            entry["hooks"] = new_hooks
    return converted


class TestIsOurs:
    LEAF = "claim_guard.py"

    def test_matches_the_script_in_a_string_form_command(self) -> None:
        entry = {"hooks": [{"type": "command", "command": "/py 'C:/kit/hooks/claude/claim_guard.py'"}]}
        assert br._is_ours(entry, self.LEAF)

    def test_matches_the_script_in_exec_form_args(self) -> None:
        entry = {
            "hooks": [
                {
                    "type": "command",
                    "command": "C:/venv/Scripts/python.exe",
                    "args": ["C:/kit/hooks/claude/claim_guard.py"],
                }
            ]
        }
        assert br._is_ours(entry, self.LEAF)

    def test_matches_a_backslashed_script_among_other_args(self) -> None:
        entry = {
            "hooks": [
                {
                    "type": "command",
                    "command": "C:\\venv\\Scripts\\python.exe",
                    "args": ["-X", "utf8", "C:\\kit\\hooks\\claude\\claim_guard.py"],
                }
            ]
        }
        assert br._is_ours(entry, self.LEAF)

    def test_ignores_a_foreign_exec_form_hook(self) -> None:
        entry = {
            "hooks": [
                {"type": "command", "command": "C:/node.exe", "args": ["C:/other/claim_guard.py.js"]}
            ]
        }
        assert not br._is_ours(entry, self.LEAF)

    def test_ignores_args_that_are_not_a_list(self) -> None:
        entry = {"hooks": [{"type": "command", "command": "C:/node.exe", "args": {"x": 1}}]}
        assert not br._is_ours(entry, self.LEAF)


class TestMergeHooks:
    def test_registers_every_user_scope_hook_into_empty_settings(
        self, harness_root: Path
    ) -> None:
        merged, actions = br.merge_hooks({}, harness_root, "/py")

        def hook(script: str) -> str:
            # Quoted exactly as registration quotes it, so a checkout path
            # containing spaces does not change what is expected.
            return f"/py {pathsafe.shell_quote(f'{harness_root.as_posix()}/hooks/claude/{script}')}"

        assert _commands(merged, "SessionStart") == [hook("memory_context_hook.py")]
        assert _commands(merged, "PreToolUse") == [
            hook("graph_read_guard.py"),
            hook("claim_guard.py"),
        ]
        # Progress capture is registered on both events deliberately: Stop
        # fires per turn so work survives a crash, SessionEnd sweeps up
        # commits made after the final turn. One idempotent script serves both.
        # Hand-off capture rides the same pair of events for the same reason.
        progress = hook("progress_capture_hook.py")
        handoff = hook("handoff_capture_hook.py")
        assert _commands(merged, "Stop") == [progress, handoff]
        assert _commands(merged, "SessionEnd") == [progress, handoff]
        assert all(action.endswith("registered") for action in actions)

    def test_only_the_deny_capable_guards_pin_a_timeout(self, harness_root: Path) -> None:
        """A hook that can block an edit must not be able to hang it forever."""
        merged, _ = br.merge_hooks({}, harness_root, "/py")

        timeouts = {
            hook["command"].rsplit("/", 1)[-1].strip("\"'"): hook.get("timeout")
            for entries in merged["hooks"].values()
            for entry in entries
            for hook in entry["hooks"]
        }
        assert timeouts["claim_guard.py"] == 10
        assert timeouts["progress_capture_hook.py"] == 15
        assert timeouts["handoff_capture_hook.py"] == 30
        # Unset means "use the client default", and must stay absent rather
        # than being written as an explicit null.
        assert timeouts["memory_context_hook.py"] is None
        assert timeouts["graph_read_guard.py"] is None

    def test_pretooluse_carries_the_read_matcher(self, harness_root: Path) -> None:
        merged, _ = br.merge_hooks({}, harness_root, "/py")

        assert merged["hooks"]["PreToolUse"][0]["matcher"] == "Read"
        # SessionStart fires unconditionally, so it must not carry one.
        assert "matcher" not in merged["hooks"]["SessionStart"][0]

    def test_rerun_is_idempotent(self, harness_root: Path) -> None:
        once, _ = br.merge_hooks({}, harness_root, "/py")
        twice, actions = br.merge_hooks(once, harness_root, "/py")

        assert twice == once
        assert all(action.endswith("already current") for action in actions)

    def test_reinstall_rewrites_a_stale_interpreter_in_place(self, harness_root: Path) -> None:
        """A reinstall moves the venv; the old path must not survive or duplicate."""
        old, _ = br.merge_hooks({}, harness_root, "/old/py")
        new, actions = br.merge_hooks(old, harness_root, "/new/py")

        assert len(new["hooks"]["SessionStart"]) == 1
        assert _commands(new, "SessionStart")[0].startswith("/new/py ")
        assert any(action.endswith("updated") for action in actions)

    def test_rerun_over_exec_form_entries_changes_nothing(self, harness_root: Path) -> None:
        """A profile kit may rewrite our hooks so the interpreter is `command`
        and the script sits in `args` (launched directly, not through a shell).
        A re-run must still see them as ours: no duplicate, no rewrite back."""
        exec_form = _to_exec_form(br.merge_hooks({}, harness_root, "/py")[0], harness_root)

        merged, actions = br.merge_hooks(exec_form, harness_root, "/py")

        assert merged == exec_form
        assert actions and all(action.endswith("already current") for action in actions)

    def test_exec_form_settings_missing_one_hook_only_gain_that_hook(
        self, harness_root: Path
    ) -> None:
        """The live failure: exec-form entries installed before the hand-off
        hook existed. The re-run must add the hand-off hook and nothing else."""
        exec_form = _to_exec_form(br.merge_hooks({}, harness_root, "/py")[0], harness_root)
        for event in ("Stop", "SessionEnd"):
            exec_form["hooks"][event] = [
                entry
                for entry in exec_form["hooks"][event]
                if not entry["hooks"][0]["args"][0].endswith("/handoff_capture_hook.py")
            ]
            assert len(exec_form["hooks"][event]) == 1

        merged, actions = br.merge_hooks(exec_form, harness_root, "/py")

        registered = [action for action in actions if not action.endswith("already current")]
        assert registered == [
            "Stop/handoff_capture_hook.py: registered",
            "SessionEnd/handoff_capture_hook.py: registered",
        ]
        for event in ("Stop", "SessionEnd"):
            assert len(merged["hooks"][event]) == 2
        for event in ("SessionStart", "PreToolUse", "PostToolUse"):
            assert merged["hooks"][event] == exec_form["hooks"][event]

    def test_reinstall_updates_an_exec_form_entry_in_place_and_keeps_its_form(
        self, harness_root: Path
    ) -> None:
        exec_form = _to_exec_form(br.merge_hooks({}, harness_root, "/old/py")[0], harness_root)

        merged, actions = br.merge_hooks(exec_form, harness_root, "/new/py")

        claim = _hook_dicts(merged, "PreToolUse")[1]
        assert claim == {
            "type": "command",
            "command": "/new/py",
            "args": [f"{harness_root.as_posix()}/hooks/claude/claim_guard.py"],
            "timeout": 10,
        }
        for event, entries in exec_form["hooks"].items():
            assert len(merged["hooks"][event]) == len(entries), event
        assert all(action.endswith("updated") for action in actions)

    def test_preserves_unrelated_settings_and_foreign_hooks(self, harness_root: Path) -> None:
        existing = {
            "theme": "dark",
            "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "other.py"}]}]},
        }
        merged, _ = br.merge_hooks(existing, harness_root, "/py")

        assert merged["theme"] == "dark"
        assert "other.py" in _commands(merged, "SessionStart")
        assert len(merged["hooks"]["SessionStart"]) == 2

    def test_does_not_mutate_the_input(self, harness_root: Path) -> None:
        existing: dict = {"hooks": {}}
        br.merge_hooks(existing, harness_root, "/py")

        assert existing == {"hooks": {}}

    def test_skips_a_spec_whose_script_is_missing(self, tmp_path: Path) -> None:
        merged, actions = br.merge_hooks({}, tmp_path, "/py")

        assert merged["hooks"] == {}
        assert all("skipped" in action for action in actions)

    def test_refuses_a_non_object_hooks_key(self, harness_root: Path) -> None:
        with pytest.raises(br.RegistrationError, match="expected an object"):
            br.merge_hooks({"hooks": []}, harness_root, "/py")

    def test_refuses_a_non_array_hook_event(self, harness_root: Path) -> None:
        with pytest.raises(br.RegistrationError, match="expected an array"):
            br.merge_hooks({"hooks": {"SessionStart": "not an array"}}, harness_root, "/py")

    def test_quotes_a_path_containing_spaces(self, tmp_path: Path) -> None:
        spaced = tmp_path / "Mi Carpeta"
        (spaced / "hooks" / "claude").mkdir(parents=True)
        for name in ("memory_context_hook.py", "graph_read_guard.py"):
            (spaced / "hooks" / "claude" / name).touch()

        merged, _ = br.merge_hooks({}, spaced, "/py")

        command = _commands(merged, "SessionStart")[0]
        # The quote character is platform-specific (list2cmdline uses ", shlex
        # uses '), so assert what quoting is for: exactly two argv tokens.
        script = (spaced / "hooks" / "claude" / "memory_context_hook.py").as_posix()
        assert shlex.split(command) == ["/py", script], (
            f"spaced path would split into extra argv: {command}"
        )


class TestMergeMcp:
    def test_registers_the_server(self, harness_root: Path) -> None:
        merged, actions = br.merge_mcp({}, harness_root, "/py")

        entry = merged["mcpServers"][br.MCP_SERVER_NAME]
        assert entry["command"] == "/py"
        assert entry["args"] == ["-P", "-m", "harness.mcp_server"]
        assert entry["env"]["PYTHONPATH"] == harness_root.as_posix()
        assert actions == [f"mcp/{br.MCP_SERVER_NAME}: registered"]

    def test_rerun_is_idempotent(self, harness_root: Path) -> None:
        once, _ = br.merge_mcp({}, harness_root, "/py")
        twice, actions = br.merge_mcp(once, harness_root, "/py")

        assert twice == once
        assert actions == [f"mcp/{br.MCP_SERVER_NAME}: already current"]

    def test_updates_our_own_stale_entry(self, harness_root: Path) -> None:
        old, _ = br.merge_mcp({}, harness_root, "/old/py")
        new, actions = br.merge_mcp(old, harness_root, "/new/py")

        assert new["mcpServers"][br.MCP_SERVER_NAME]["command"] == "/new/py"
        assert actions == [f"mcp/{br.MCP_SERVER_NAME}: updated"]

    def test_refuses_to_overwrite_a_foreign_server_of_the_same_name(
        self, harness_root: Path
    ) -> None:
        existing = {"mcpServers": {br.MCP_SERVER_NAME: {"command": "somebody-else"}}}

        with pytest.raises(br.RegistrationError, match="refusing to overwrite"):
            br.merge_mcp(existing, harness_root, "/py")

    def test_preserves_live_session_state_alongside_the_server(self, harness_root: Path) -> None:
        """`~/.claude.json` is Claude Code's own state file, not ours alone."""
        existing = {"numStartups": 42, "mcpServers": {"other": {"command": "x"}}}
        merged, _ = br.merge_mcp(existing, harness_root, "/py")

        assert merged["numStartups"] == 42
        assert merged["mcpServers"]["other"] == {"command": "x"}

    def test_refuses_a_non_object_mcpservers_key(self, harness_root: Path) -> None:
        with pytest.raises(br.RegistrationError, match="expected an object"):
            br.merge_mcp({"mcpServers": []}, harness_root, "/py")


class TestMain:
    def test_writes_both_user_config_files(self, harness_root: Path) -> None:
        assert br.main(["--harness-root", str(harness_root), "--python", "/py"]) == 0

        settings = json.loads(br.user_settings_path().read_text(encoding="utf-8"))
        mcp = json.loads(br.user_mcp_config_path().read_text(encoding="utf-8"))
        assert "SessionStart" in settings["hooks"]
        assert br.MCP_SERVER_NAME in mcp["mcpServers"]

    def test_a_missing_hook_script_is_reported_and_exits_nonzero(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import shutil

        root = tmp_path / "harness"
        shutil.copytree(REPO_ROOT / "hooks", root / "hooks")
        (root / "hooks" / "claude" / "claim_guard.py").unlink()

        assert br.main(["--harness-root", str(root), "--python", "/py"]) == 1

        err = capsys.readouterr().err
        assert "partial setup" in err
        # The hooks that do exist were still registered.
        settings = json.loads(br.user_settings_path().read_text(encoding="utf-8"))
        assert "SessionStart" in settings["hooks"]

    def test_rewriting_an_existing_config_keeps_a_backup(self, harness_root: Path) -> None:
        settings_path = br.user_settings_path()
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        original = json.dumps({"theme": "dark"})
        settings_path.write_text(original, encoding="utf-8")

        assert br.main(["--harness-root", str(harness_root), "--python", "/py"]) == 0

        backups = list(br.backup_dir().glob("settings.json.bak-*"))
        assert len(backups) == 1
        assert not list(settings_path.parent.glob("*.bak-*"))
        assert backups[0].read_text(encoding="utf-8") == original
        assert json.loads(settings_path.read_text(encoding="utf-8"))["theme"] == "dark"

    def test_backups_are_pruned_to_the_last_five(self, harness_root: Path) -> None:
        settings_path = br.user_settings_path()
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        for i in range(8):
            settings_path.write_text(json.dumps({"n": i}), encoding="utf-8")
            br._backup_config(settings_path)

        kept = br.backup_dir().glob("settings.json.bak-*")
        assert sorted(json.loads(p.read_text(encoding="utf-8"))["n"] for p in kept) == [3, 4, 5, 6, 7]

    def test_pruning_keeps_the_newest_when_timestamps_tie(
        self, harness_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A coarse clock (Windows) can give several backups the same mtime."""
        real_copy = shutil.copyfile
        one_time = 1_700_000_000_000_000_000

        def copy_with_one_mtime(src: Path, dst: Path) -> None:
            real_copy(src, dst)
            os.utime(dst, ns=(one_time, one_time))

        monkeypatch.setattr(br.shutil, "copyfile", copy_with_one_mtime)
        settings_path = br.user_settings_path()
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        for i in range(14):
            settings_path.write_text(json.dumps({"n": i}), encoding="utf-8")
            br._backup_config(settings_path)

        kept = br.backup_dir().glob("settings.json.bak-*")
        assert sorted(json.loads(p.read_text(encoding="utf-8"))["n"] for p in kept) == [9, 10, 11, 12, 13]

    def test_a_symlinked_config_stays_a_symlink(self, harness_root: Path, tmp_path: Path) -> None:
        settings_path = br.user_settings_path()
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        real = tmp_path / "kit" / "settings.json"
        real.parent.mkdir()
        real.write_text("{}", encoding="utf-8")
        try:
            settings_path.symlink_to(real)
        except (OSError, NotImplementedError):
            pytest.skip("cannot create symlinks here")

        assert br.main(["--harness-root", str(harness_root), "--python", "/py"]) == 0

        assert settings_path.is_symlink()
        assert not list(real.parent.glob("*.bak-*"))  # nothing dropped into the dotfiles repo
        assert "SessionStart" in json.loads(real.read_text(encoding="utf-8"))["hooks"]

    def test_skip_mcp_leaves_the_mcp_config_alone(self, harness_root: Path) -> None:
        assert (
            br.main(["--harness-root", str(harness_root), "--python", "/py", "--skip-mcp"]) == 0
        )

        assert br.user_settings_path().exists()
        assert not br.user_mcp_config_path().exists()

    def test_dry_run_writes_nothing(self, harness_root: Path) -> None:
        assert (
            br.main(["--harness-root", str(harness_root), "--python", "/py", "--dry-run"]) == 0
        )

        assert not br.user_settings_path().exists()

    def test_invalid_existing_settings_fails_without_writing(self, harness_root: Path) -> None:
        settings_path = br.user_settings_path()
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text("{ not json", encoding="utf-8")

        assert br.main(["--harness-root", str(harness_root), "--python", "/py"]) == 1
        assert settings_path.read_text(encoding="utf-8") == "{ not json"

    def test_a_bad_mcp_config_does_not_half_apply_the_hooks(self, harness_root: Path) -> None:
        """Both merges are computed before either is written."""
        mcp_path = br.user_mcp_config_path()
        mcp_path.write_text(json.dumps({"mcpServers": {br.MCP_SERVER_NAME: {"command": "x"}}}))

        assert br.main(["--harness-root", str(harness_root), "--python", "/py"]) == 1
        assert not br.user_settings_path().exists()
