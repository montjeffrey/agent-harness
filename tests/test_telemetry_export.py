"""Tests for harness.telemetry_export: cross-machine project keys and the
``export --to DIR`` layout. Everything runs under a tmp home and tmp dirs.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from harness import telemetry, telemetry_export, telemetry_store


def _repo(root: Path, url: str | None) -> Path:
    git = root / ".git"
    git.mkdir(parents=True)
    config = '[core]\n\tbare = false\n[remote "upstream"]\n\turl = https://example.com/other/fork.git\n'
    if url:
        config += f'[remote "origin"]\n\turl = {url}\n\tfetch = +refs/heads/*:refs/remotes/origin/*\n'
    config += '[branch "main"]\n\tremote = origin\n'
    (git / "config").write_text(config, encoding="utf-8")
    return root


# --- project keys -------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "git@github.com:Me/Repo.git",
    "https://github.com/me/repo",
    "https://user:token@github.com/me/repo.git/",
    "ssh://git@github.com:22/me/repo.git",
])
def test_normalize_remote_spellings_agree(url: str) -> None:
    assert telemetry_export.normalize_remote(url) == "github.com/me/repo"


def test_same_remote_gives_same_key_on_two_machines(tmp_path: Path) -> None:
    a = _repo(tmp_path / "machine-a" / "work" / "repo", "git@github.com:me/repo.git")
    b = _repo(tmp_path / "machine-b" / "src" / "renamed-clone", "https://github.com/me/repo")
    key_a = telemetry_export.compute_project_key(str(a))
    assert key_a.startswith("git2:")
    assert key_a == telemetry_export.compute_project_key(str(b))
    # A subdirectory of the checkout is the same project.
    sub = a / "harness" / "collectors"
    sub.mkdir(parents=True)
    assert telemetry_export.compute_project_key(str(sub)) == key_a


def test_key_never_contains_the_path_or_url(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "secret-name", "git@github.com:me/secret-repo.git")
    key = telemetry_export.compute_project_key(str(repo))
    assert "secret" not in key


def test_worktree_resolves_to_the_main_checkout_remote(tmp_path: Path) -> None:
    main = _repo(tmp_path / "repo", "git@github.com:me/repo.git")
    (main / ".git" / "worktrees" / "wt1").mkdir(parents=True)
    (main / ".git" / "worktrees" / "wt1" / "commondir").write_text("../..\n", encoding="utf-8")
    wt = main / ".claude" / "worktrees" / "wt1"
    wt.mkdir(parents=True)
    (wt / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'wt1'}\n", encoding="utf-8")
    assert telemetry_export.compute_project_key(str(wt)) == telemetry_export.compute_project_key(str(main))


def test_no_remote_falls_back_to_basename_hash(tmp_path: Path) -> None:
    one = tmp_path / "a" / "Scratch"
    two = tmp_path / "b" / "scratch"
    one.mkdir(parents=True)
    two.mkdir(parents=True)
    key = telemetry_export.compute_project_key(str(one))
    assert key.startswith("dir2:")
    assert key == telemetry_export.compute_project_key(str(two))
    # A Windows path recorded on another machine keys the same way.
    assert key == telemetry_export.compute_project_key("D:\\Users\\x\\scratch\\")
    # A repo whose only remote is not origin still keys by that remote.
    upstream_only = _repo(tmp_path / "c" / "scratch", None)
    assert telemetry_export.compute_project_key(str(upstream_only)).startswith("git2:")


def test_keys_are_cached_and_survive_a_deleted_checkout(tmp_path: Path) -> None:
    import shutil

    repo = _repo(tmp_path / "repo", "git@github.com:me/repo.git")
    keys = telemetry_export.ProjectKeys.load()
    key = keys.key(str(repo))
    assert keys.labels[key] == "repo"
    keys.save()
    shutil.rmtree(repo)
    assert telemetry_export.compute_project_key(str(repo)).startswith("dir2:")
    assert telemetry_export.ProjectKeys.load().key(str(repo)) == key


def test_existing_key_passes_through_unchanged() -> None:
    keys = telemetry_export.ProjectKeys()
    assert keys.key("git2:0123456789abcdef") == "git2:0123456789abcdef"
    assert keys.key(None) is None


# --- salted keys --------------------------------------------------------------

SALT_A = "0123456789abcdef" * 4
SALT_B = "fedcba9876543210" * 4


def test_key_is_salted_so_a_guessed_name_does_not_match(tmp_path: Path) -> None:
    """A reader of the export who guesses the remote or folder name must not
    be able to confirm the guess by hashing it."""
    import hashlib

    repo = _repo(tmp_path / "repo", "git@github.com:me/repo.git")
    key = telemetry_export.compute_project_key(str(repo))
    assert key.startswith("git2:")
    for guess in ("github.com/me/repo", "git:github.com/me/repo"):
        assert hashlib.sha256(guess.encode("utf-8")).hexdigest()[:16] not in key

    scratch = tmp_path / "scratch"
    scratch.mkdir()
    dir_key = telemetry_export.compute_project_key(str(scratch))
    assert dir_key.startswith("dir2:")
    for guess in ("scratch", "dir:scratch"):
        assert hashlib.sha256(guess.encode("utf-8")).hexdigest()[:16] not in dir_key


def test_key_is_hmac_sha256_of_the_source_under_the_salt() -> None:
    import hashlib
    import hmac

    telemetry_store.set_key_salt(SALT_A)
    expected = hmac.new(bytes.fromhex(SALT_A), b"git:github.com/me/repo", hashlib.sha256).hexdigest()[:16]
    assert telemetry_export.key_for_source("git:github.com/me/repo", bytes.fromhex(SALT_A)) == "git2:" + expected
    expected_dir = hmac.new(bytes.fromhex(SALT_A), b"dir:scratch", hashlib.sha256).hexdigest()[:16]
    assert telemetry_export.key_for_source("dir:scratch", bytes.fromhex(SALT_A)) == "dir2:" + expected_dir


def test_a_new_salt_comes_from_the_secrets_module(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def fake_token_bytes(n: int) -> bytes:
        calls.append(n)
        return bytes(range(1, n + 1))

    monkeypatch.setattr(telemetry_store.secrets, "token_bytes", fake_token_bytes)
    assert telemetry_store.key_salt() == bytes(range(1, 33))
    assert 32 in calls  # the salt itself; the scratch file name also draws a few bytes


def test_salt_is_random_32_bytes_made_once_and_kept_private() -> None:
    salt = telemetry_store.key_salt()
    assert isinstance(salt, bytes) and len(salt) == 32
    assert telemetry_store.key_salt() == salt  # persisted, not re-rolled
    path = telemetry_store.key_salt_path()
    assert path.parent == telemetry_store.machine_path().parent
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    path.unlink()
    telemetry_store.key_salt_marker_path().unlink()
    assert telemetry_store.key_salt() != salt  # a fresh machine gets a fresh one


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_a_salt_set_by_hand_is_owner_only_and_tightens_a_loose_file() -> None:
    path = telemetry_store.key_salt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SALT_B, encoding="utf-8")
    path.chmod(0o644)
    telemetry_store.set_key_salt(SALT_A)
    assert path.stat().st_mode & 0o777 == 0o600
    assert telemetry_store.key_salt() == bytes.fromhex(SALT_A)


def test_key_salt_without_create_does_not_make_one() -> None:
    assert telemetry_store.key_salt(create=False) is None
    assert not telemetry_store.key_salt_path().exists()


def test_the_salt_is_never_written_inside_the_telemetry_folder() -> None:
    telemetry_store.key_salt()
    assert not any(p.name == "project-key-salt" for p in telemetry_store.telemetry_dir().rglob("*"))


def test_machines_agree_only_when_they_share_the_salt(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo", "git@github.com:me/repo.git")
    telemetry_store.set_key_salt(SALT_A)
    shared = telemetry_export.compute_project_key(str(repo))
    assert telemetry_export.compute_project_key(str(repo)) == shared

    telemetry_store.set_key_salt(SALT_B)
    assert telemetry_export.compute_project_key(str(repo)) != shared

    telemetry_store.set_key_salt(SALT_A.upper())  # hex case does not matter
    assert telemetry_export.compute_project_key(str(repo)) == shared


@pytest.mark.parametrize("bad", ["", "ab" * 16, "ab" * 33, "zz" * 32, "ab" * 31 + "a", "00" * 32, "ff" * 32])
def test_set_key_salt_rejects_anything_but_32_random_hex_bytes(bad: str) -> None:
    with pytest.raises(ValueError):
        telemetry_store.set_key_salt(bad)
    assert not telemetry_store.key_salt_path().exists()


def test_a_rejected_salt_leaves_the_current_one_alone() -> None:
    telemetry_store.set_key_salt(SALT_A)
    with pytest.raises(ValueError):
        telemetry_store.set_key_salt("nope")
    assert telemetry_store.key_salt() == bytes.fromhex(SALT_A)


def test_legacy_unsalted_keys_are_never_passed_through(tmp_path: Path) -> None:
    keys = telemetry_export.ProjectKeys()
    assert keys.key("git:0123456789abcdef") is None
    assert keys.key("dir:0123456789abcdef") is None
    assert telemetry_export.compute_project_key("git:0123456789abcdef") is None

    # A cache written by the unsalted version is ignored, not trusted.
    repo = _repo(tmp_path / "repo", "git@github.com:me/repo.git")
    cache = telemetry_store.telemetry_dir() / "project_keys.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"keys": {str(repo): "git:0123456789abcdef"}}), encoding="utf-8")
    assert telemetry_export.ProjectKeys.load().key(str(repo)) == telemetry_export.compute_project_key(str(repo))


def test_cached_project_rekeys_after_a_salt_change_even_once_deleted(tmp_path: Path) -> None:
    import shutil

    repo = _repo(tmp_path / "repo", "git@github.com:me/repo.git")
    keys = telemetry_export.ProjectKeys.load()
    keys.key(str(repo))
    keys.save()
    shutil.rmtree(repo)

    telemetry_store.set_key_salt(SALT_A)
    rekeyed = telemetry_export.ProjectKeys.load().key(str(repo))
    other = _repo(tmp_path / "elsewhere", "https://github.com/me/repo")
    assert rekeyed == telemetry_export.compute_project_key(str(other))
    assert rekeyed.startswith("git2:")


def test_cache_file_holds_no_unsalted_hash(tmp_path: Path) -> None:
    """The cache keeps the project's source, not a digest a reader could
    match against a guess; it never leaves the machine."""
    repo = _repo(tmp_path / "repo", "git@github.com:me/repo.git")
    keys = telemetry_export.ProjectKeys.load()
    keys.key(str(repo))
    keys.save()
    data = json.loads((telemetry_store.telemetry_dir() / "project_keys.json").read_text(encoding="utf-8"))
    assert data["sources"] == {str(repo): "git:github.com/me/repo"}
    assert "keys" not in data


def test_export_never_contains_the_salt(tmp_path: Path) -> None:
    _seed_store(_repo(tmp_path / "repo", "git@github.com:me/repo.git"))
    telemetry_store.set_machine_label("desk")
    out = tmp_path / "export"
    telemetry_export.export_store(out)
    salt = telemetry_store.key_salt()
    files = [p for p in out.rglob("*") if p.is_file()]
    assert files
    for path in files:
        data = path.read_bytes().lower()
        assert salt.hex().encode("ascii") not in data
        assert salt not in data


def test_the_same_project_has_the_same_key_in_every_export_on_one_salt(tmp_path: Path) -> None:
    _seed_store(_repo(tmp_path / "repo", "git@github.com:me/repo.git"))
    first, second = tmp_path / "one", tmp_path / "two"
    telemetry_export.export_store(first)
    telemetry_export.export_store(second)
    assert {r["project"] for r in telemetry_export.iter_export(first)} == {
        r["project"] for r in telemetry_export.iter_export(second)
    }


def test_machine_cli_shows_and_sets_the_salt(capsys: pytest.CaptureFixture) -> None:
    assert telemetry.main(["machine", "--set-salt", SALT_A]) == 0
    captured = capsys.readouterr()
    assert SALT_A not in captured.out + captured.err  # setting it never echoes it
    assert telemetry.main(["machine", "--show-salt"]) == 0
    assert SALT_A in capsys.readouterr().out
    # The plain report never prints it.
    assert telemetry.main(["machine"]) == 0
    captured = capsys.readouterr()
    assert SALT_A not in captured.out + captured.err


def test_machine_cli_rejects_a_bad_salt(capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as exc:
        telemetry.main(["machine", "--set-salt", "not-hex"])
    assert exc.value.code != 0
    assert not telemetry_store.key_salt_path().exists()
    assert "not-hex" not in str(exc.value.code)




# --- export -------------------------------------------------------------------


def _seed_store(project: Path) -> None:
    telemetry_store.append_events([
        {"agent": "claude-code", "event": "usage", "ts": "2026-09-30T23:00:00Z", "project": str(project),
         "session_id": "s-1", "source": "C:\\Users\\me\\.claude\\projects\\x\\s-1.jsonl", "input_tokens": 10},
        {"agent": "claude-code", "event": "usage", "ts": "2026-10-01T01:00:00Z", "project": str(project),
         "session_id": "s-1", "source": "C:\\Users\\me\\.claude\\projects\\x\\s-1.jsonl", "input_tokens": 20},
        {"agent": "codex", "event": "collector_error", "ts": "2026-10-01T02:00:00Z", "source": "boom at C:\\x"},
    ], now=datetime(2026, 10, 1, tzinfo=timezone.utc))


def test_export_layout_drops_source_and_keys_project(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo", "git@github.com:me/repo.git")
    _seed_store(repo)
    out = tmp_path / "OneDrive" / "harness-telemetry"

    summary = telemetry_export.export_store(out)

    machine = telemetry_store.machine_identity()["id"]
    assert summary["machine"] == machine
    assert summary["records"] == 2  # collector_error left out
    assert sorted(p.name for p in (out / machine).iterdir()) == [
        "events-202609.jsonl", "events-202610.jsonl", "machine.json",
    ]
    records = list(telemetry_export.iter_export(out))
    assert len(records) == 2
    for rec in records:
        assert "source" not in rec
        assert rec["machine"] == machine
        assert rec["project"] == telemetry_export.compute_project_key(str(repo))
        assert str(tmp_path) not in json.dumps(rec)
    assert json.loads((out / machine / "machine.json").read_text(encoding="utf-8")) == {"id": machine}


def test_export_is_idempotent_and_leaves_unchanged_files_alone(tmp_path: Path) -> None:
    _seed_store(tmp_path / "proj")
    out = tmp_path / "export"
    telemetry_export.export_store(out)
    shard = next((out / telemetry_store.machine_identity()["id"]).glob("events-202610.jsonl"))
    before = shard.stat().st_mtime_ns

    again = telemetry_export.export_store(out)
    assert again["files_written"] == 0
    assert again["files_unchanged"] == 2
    assert shard.stat().st_mtime_ns == before
    assert len(list(telemetry_export.iter_export(out))) == 2


def test_export_carries_the_machine_label(tmp_path: Path) -> None:
    telemetry_store.set_machine_label("desk")
    _seed_store(tmp_path / "proj")
    out = tmp_path / "export"
    telemetry_export.export_store(out)
    assert telemetry_export.export_machines(out) == {telemetry_store.machine_identity()["id"]: "desk"}


def test_iter_export_merges_machines_and_names_unstamped_records(tmp_path: Path) -> None:
    out = tmp_path / "export"
    (out / "m-other").mkdir(parents=True)
    (out / "m-other" / "events-202610.jsonl").write_text(
        '{"schema": 1, "ts": "2026-10-02T00:00:00Z", "agent": "codex", "event": "usage", "session_id": "c"}\n'
        "not json\n",
        encoding="utf-8",
    )
    _seed_store(tmp_path / "proj")
    telemetry_export.export_store(out)
    machines = {r["machine"] for r in telemetry_export.iter_export(out)}
    assert machines == {"m-other", telemetry_store.machine_identity()["id"]}


def test_export_cli(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _seed_store(tmp_path / "proj")
    rc = telemetry.main(["export", "--to", str(tmp_path / "export")])
    assert rc == 0
    assert "exported 2 record(s)" in capsys.readouterr().out


def test_export_into_a_folder_past_max_path(tmp_path: Path) -> None:
    """A synced folder deep in a profile plus the temp sibling's suffix can
    pass Windows' 260-character limit; export and read-back must still work."""
    _seed_store(tmp_path / "proj")
    out = tmp_path / ("d" * 120) / ("e" * 100)
    summary = telemetry_export.export_store(out)
    assert summary["files_written"] == 2
    assert len(list(telemetry_export.iter_export(out))) == 2
    assert telemetry_export.export_store(out)["files_unchanged"] == 2


# --- automatic export target --------------------------------------------------

NOW = datetime(2026, 10, 14, 12, 0, 0, tzinfo=timezone.utc)


def _run_in_process(argv: list[str]) -> None:
    """A fake spawner: run the background command here, synchronously."""
    assert argv[1] == str(Path(telemetry.__file__).resolve())
    telemetry.main(argv[2:])


def test_export_target_is_opt_in_and_stored_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert telemetry_store.export_target() is None
    telemetry_store.set_machine_label("desk")
    monkeypatch.chdir(tmp_path)

    data = telemetry_store.set_export_target("OneDrive/telemetry")

    assert telemetry_store.export_target() == tmp_path / "OneDrive" / "telemetry"
    assert data["label"] == "desk"  # setting the target keeps the rest of the card
    telemetry_store.set_machine_label("desk-2")
    assert telemetry_store.export_target() == tmp_path / "OneDrive" / "telemetry"
    telemetry_store.set_export_target("")
    assert telemetry_store.export_target() is None
    assert telemetry_store.machine_identity()["label"] == "desk-2"


def test_export_target_never_leaves_the_machine(tmp_path: Path) -> None:
    out = tmp_path / "export"
    telemetry_store.set_export_target(str(out))
    _seed_store(tmp_path / "proj")
    telemetry_export.export_store(out)
    card = json.loads((out / telemetry_store.machine_identity()["id"] / "machine.json").read_text(encoding="utf-8"))
    assert set(card) == {"id"}


def test_daily_run_adds_export_only_when_a_target_is_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(telemetry.AUTO_ENV, raising=False)
    started: list[list[str]] = []
    assert telemetry.maybe_start_daily_collect(now=NOW, spawn=started.append) is True
    assert started[-1][2:] == ["collect", "--quiet"]

    telemetry_store.set_export_target(str(tmp_path / "export"))
    assert telemetry.maybe_start_daily_collect(now=NOW + timedelta(hours=21), spawn=started.append) is True
    assert started[-1][2:] == ["collect", "--quiet", "--then-export"]


def test_daily_run_collects_then_exports_to_the_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(telemetry.AUTO_ENV, raising=False)
    _seed_store(tmp_path / "proj")
    out = tmp_path / "OneDrive" / "harness-telemetry"
    assert telemetry.main(["machine", "--label", "desk", "--export-to", str(out)]) == 0

    assert telemetry.maybe_start_daily_collect(now=NOW, spawn=_run_in_process) is True

    machine = telemetry_store.machine_identity()["id"]
    assert sorted(p.name for p in (out / machine).glob("events-*.jsonl")) == [
        "events-202609.jsonl", "events-202610.jsonl",
    ]
    assert telemetry_export.export_machines(out) == {machine: "desk"}
    assert not (telemetry_store.telemetry_dir() / ".collect.lock").exists()


def test_collect_then_export_reports_through_machine(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _seed_store(tmp_path / "proj")
    out = tmp_path / "export"
    telemetry.main(["machine", "--export-to", str(out)])
    assert "not exported there yet" in capsys.readouterr().out

    assert telemetry.main(["collect", "--quiet", "--then-export"]) == 0
    assert capsys.readouterr().out == ""

    telemetry.main(["machine"])
    text = capsys.readouterr().out
    assert f"daily export: {out}" in text
    assert "last export" in text and "2 record(s)" in text


def test_then_export_without_a_target_does_nothing(capsys: pytest.CaptureFixture) -> None:
    assert telemetry.main(["collect", "--then-export"]) == 0
    assert "no export target set" in capsys.readouterr().out
    assert not (telemetry_store.telemetry_dir() / ".auto_export.json").exists()


def test_a_failed_export_stays_silent_and_is_recorded(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    _seed_store(tmp_path / "proj")
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("a file where the synced folder should be", encoding="utf-8")
    telemetry_store.set_export_target(str(blocker / "telemetry"))

    assert telemetry.main(["collect", "--quiet", "--then-export"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert not (telemetry_store.telemetry_dir() / ".collect.lock").exists()

    telemetry.main(["machine"])
    assert "failed:" in capsys.readouterr().out


def test_then_export_waits_for_the_collect_lock(tmp_path: Path) -> None:
    _seed_store(tmp_path / "proj")
    out = tmp_path / "export"
    telemetry_store.set_export_target(str(out))
    lock = telemetry_store.telemetry_dir() / ".collect.lock"
    lock.write_text("123", encoding="utf-8")

    assert telemetry.main(["collect", "--quiet", "--then-export"]) == 0
    assert not out.exists()  # the run holding the lock owns the store; this one does nothing


def test_auto_export_into_a_folder_past_max_path(tmp_path: Path) -> None:
    _seed_store(tmp_path / "proj")
    out = tmp_path / ("d" * 120) / ("e" * 100)
    telemetry_store.set_export_target(str(out))
    assert telemetry.main(["collect", "--quiet", "--then-export"]) == 0
    assert len(list(telemetry_export.iter_export(out))) == 2


# --- salt hardening -----------------------------------------------------------


@pytest.mark.parametrize("value", [
    "git2:github.com/acme/secret",
    "dir2:/home/me/client-x",
    "git2:0123456789ABCDEF",
    "git2:0123456789abcdef0",
])
def test_a_malformed_salted_key_is_never_passed_through(value: str) -> None:
    key = telemetry_export.ProjectKeys().key(value)
    assert key != value
    assert telemetry_export.compute_project_key(value) != value
    assert "secret" not in str(key) and "client" not in str(key)


def test_export_writes_null_for_legacy_or_plaintext_project_values(tmp_path: Path) -> None:
    telemetry_store.append_events([
        {"agent": "codex", "event": "usage", "ts": "2026-10-01T01:00:00Z", "project": "git:0123456789abcdef",
         "session_id": "s-1"},
        {"agent": "codex", "event": "usage", "ts": "2026-10-01T02:00:00Z", "project": "git2:github.com/acme/secret",
         "session_id": "s-2"},
    ], now=datetime(2026, 10, 1, tzinfo=timezone.utc))
    out = tmp_path / "export"
    telemetry_export.export_store(out)
    records = {r["session_id"]: r for r in telemetry_export.iter_export(out)}
    assert records["s-1"]["project"] is None
    assert telemetry_export.is_project_key(records["s-2"]["project"])
    for path in out.rglob("*.jsonl"):
        text = path.read_text(encoding="utf-8")
        assert "0123456789abcdef" not in text and "secret" not in text


def test_a_salt_file_with_a_bom_is_read_not_replaced() -> None:
    path = telemetry_store.key_salt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\ufeff" + SALT_A + "\r\n", encoding="utf-8")
    assert telemetry_store.key_salt() == bytes.fromhex(SALT_A)


@pytest.mark.parametrize("content", [
    b"",                                           # emptied
    b"\n",                                         # blank
    ("ab" * 20).encode("ascii"),                   # truncated copy
    ("zz" * 32).encode("ascii"),                   # not hex
    SALT_A.encode("utf-16"),                       # PowerShell 5.1 `>` / Out-File
    b"\xff\xfe\x00garbage",                        # not text at all
])
def test_an_unreadable_salt_file_raises_and_is_never_replaced(content: bytes) -> None:
    path = telemetry_store.key_salt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    with pytest.raises(telemetry_store.KeySaltError, match="--set-salt"):
        telemetry_store.key_salt()
    with pytest.raises(telemetry_store.KeySaltError):
        telemetry_store.key_salt(create=False)
    assert path.read_bytes() == content


def test_a_damaged_salt_error_does_not_quote_the_file() -> None:
    path = telemetry_store.key_salt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(SALT_A.encode("utf-16"))
    with pytest.raises(telemetry_store.KeySaltError) as exc:
        telemetry_store.key_salt()
    assert SALT_A not in str(exc.value)


def test_a_salt_file_that_is_a_directory_raises_instead_of_rerolling() -> None:
    path = telemetry_store.key_salt_path()
    path.mkdir(parents=True)
    with pytest.raises(telemetry_store.KeySaltError):
        telemetry_store.key_salt()
    assert path.is_dir()


def test_a_locked_salt_file_raises_instead_of_rerolling(monkeypatch: pytest.MonkeyPatch) -> None:
    telemetry_store.set_key_salt(SALT_A)
    real = Path.read_bytes

    def locked(self: Path) -> bytes:
        if self == telemetry_store.key_salt_path():
            raise PermissionError("in use")
        return real(self)

    # A nested context undoes only this patch; `monkeypatch.undo()` would
    # also undo the isolated home and point the next call at the real one.
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", locked)
        with pytest.raises(telemetry_store.KeySaltError):
            telemetry_store.key_salt()
    assert telemetry_store.key_salt() == bytes.fromhex(SALT_A)


def test_first_salt_never_overwrites_one_made_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    """Another process creates the salt between our check and our write."""
    real = telemetry_store._read_key_salt
    calls = {"n": 0}

    def racing(path: Path) -> bytes | None:
        calls["n"] += 1
        if calls["n"] == 1:
            telemetry_store.set_key_salt(SALT_B)  # the other process wins
            return None
        return real(path)

    monkeypatch.setattr(telemetry_store, "_read_key_salt", racing)
    assert telemetry_store.key_salt() == bytes.fromhex(SALT_B)
    assert telemetry_store.key_salt_path().read_text(encoding="utf-8").strip() == SALT_B


def test_concurrent_first_uses_all_end_up_with_one_salt() -> None:
    import threading

    workers = 8
    barrier = threading.Barrier(workers)
    results: list[bytes] = []
    errors: list[BaseException] = []

    def first_use() -> None:
        try:
            barrier.wait(timeout=10)
            results.append(telemetry_store.key_salt())
        except BaseException as exc:  # noqa: BLE001 -- surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=first_use) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert len(results) == workers
    assert len(set(results)) == 1
    assert telemetry_store.key_salt() == results[0]
    leftovers = [p.name for p in telemetry_store.key_salt_path().parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_set_key_salt_rejects_a_single_repeated_byte() -> None:
    with pytest.raises(ValueError):
        telemetry_store.set_key_salt("00" * 32)


def test_legacy_cache_is_rewritten_even_with_no_new_lookups() -> None:
    cache = telemetry_store.telemetry_dir() / "project_keys.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"keys": {"/x/repo": "git:0123456789abcdef"}}), encoding="utf-8")
    telemetry_export.ProjectKeys.load().save()
    assert "0123456789abcdef" not in cache.read_text(encoding="utf-8")


def test_loading_the_cache_does_not_create_a_salt() -> None:
    cache = telemetry_store.telemetry_dir() / "project_keys.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"sources": {"/x/repo": "git:github.com/me/repo"}}), encoding="utf-8")
    telemetry_export.ProjectKeys.load()
    assert not telemetry_store.key_salt_path().exists()


def test_machine_cli_bad_salt_changes_nothing_else() -> None:
    with pytest.raises(SystemExit):
        telemetry.main(["machine", "--label", "desk", "--set-salt", "nope"])
    assert "label" not in (telemetry_store.machine_identity(create=False) or {})


def test_machine_cli_reads_the_salt_from_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(SALT_A + "\n"))
    assert telemetry.main(["machine", "--set-salt", "-"]) == 0
    captured = capsys.readouterr()
    assert SALT_A not in captured.out + captured.err
    assert telemetry_store.key_salt() == bytes.fromhex(SALT_A)


@pytest.mark.parametrize("stdin_text", ["", "\n", "00" * 32 + "\n", "short\n"])
def test_machine_cli_rejects_a_weak_or_empty_salt_from_stdin(
    monkeypatch: pytest.MonkeyPatch, stdin_text: str
) -> None:
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(stdin_text))
    with pytest.raises(SystemExit) as exc:
        telemetry.main(["machine", "--set-salt", "-"])
    assert exc.value.code != 0
    assert not telemetry_store.key_salt_path().exists()


def test_only_show_salt_prints_the_salt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, caplog: pytest.LogCaptureFixture
) -> None:
    import io

    caplog.set_level("DEBUG")
    _seed_store(_repo(tmp_path / "repo", "git@github.com:me/repo.git"))
    monkeypatch.setattr("sys.stdin", io.StringIO(SALT_A + "\n"))
    assert telemetry.main(["machine", "--label", "desk", "--set-salt", "-"]) == 0
    assert telemetry.main(["export", "--to", str(tmp_path / "export")]) == 0
    assert telemetry.main(["machine"]) == 0
    assert telemetry.main(["baseline", "--from", str(tmp_path / "export")]) == 0
    captured = capsys.readouterr()
    assert SALT_A not in captured.out + captured.err
    assert SALT_A not in caplog.text

    assert telemetry.main(["machine", "--show-salt"]) == 0
    assert SALT_A in capsys.readouterr().out


def test_cli_reports_a_corrupt_salt_without_a_traceback_or_an_export(tmp_path: Path) -> None:
    path = telemetry_store.key_salt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ab" * 20, encoding="utf-8")
    _seed_store(tmp_path / "proj")
    out = tmp_path / "export"
    with pytest.raises(SystemExit) as exc:
        telemetry.main(["export", "--to", str(out)])
    assert "--set-salt" in str(exc.value.code)
    assert path.read_text(encoding="utf-8") == "ab" * 20
    assert not any(p.is_file() and p.suffix == ".jsonl" for p in out.rglob("*"))


def test_cli_show_salt_with_a_corrupt_file_does_not_replace_it() -> None:
    path = telemetry_store.key_salt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("ab" * 20, encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        telemetry.main(["machine", "--show-salt"])
    assert "--set-salt" in str(exc.value.code)
    assert path.read_text(encoding="utf-8") == "ab" * 20


def test_cached_projects_are_labelled_for_keys_read_back_from_an_export() -> None:
    """`baseline --from` sees this machine's keys, not its paths."""
    telemetry_store.set_key_salt(SALT_A)
    cache = telemetry_store.telemetry_dir() / "project_keys.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"sources": {"/x/repo": "git:github.com/me/repo"}}), encoding="utf-8")
    key = telemetry_export.key_for_source("git:github.com/me/repo", bytes.fromhex(SALT_A))
    keys = telemetry_export.ProjectKeys.load()
    assert keys.key(key) == key
    assert keys.labels[key] == "repo"


# --- a salt lost after use is not replaced -------------------------------------


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def _lose_the_salt(tmp_path: Path) -> tuple[Path, bytes, dict[str, bytes]]:
    """A used machine whose salt file then vanished. Returns the export
    folder, the lost salt, and the export's files as they were."""
    _seed_store(_repo(tmp_path / "repo", "git@github.com:me/repo.git"))
    out = tmp_path / "export"
    telemetry_export.export_store(out)
    salt = telemetry_store.key_salt()
    telemetry_store.key_salt_path().unlink()
    return out, salt, _snapshot(out)


def test_a_salt_lost_after_use_is_not_recreated_and_nothing_is_rewritten(tmp_path: Path) -> None:
    out, salt, before = _lose_the_salt(tmp_path)
    with pytest.raises(telemetry_store.KeySaltError) as exc:
        telemetry_export.export_store(out)
    message = str(exc.value)
    assert not telemetry_store.key_salt_path().exists()
    assert _snapshot(out) == before
    assert "--set-salt" in message
    assert str(telemetry_export._key_cache_path()) in message
    assert salt.hex() not in message


def test_a_lost_salt_refuses_every_creating_path(tmp_path: Path) -> None:
    _lose_the_salt(tmp_path)
    with pytest.raises(telemetry_store.KeySaltError):
        telemetry_store.key_salt()
    with pytest.raises(telemetry_store.KeySaltError):
        telemetry_export.compute_project_key(str(tmp_path / "repo"))
    with pytest.raises(telemetry_store.KeySaltError):
        telemetry_store.key_salt(create=False)  # a reader stops too, it does not go on without labels
    with pytest.raises(telemetry_store.KeySaltError):
        _ = telemetry_export.ProjectKeys.load().labels  # what `baseline --from` reads
    assert not telemetry_store.key_salt_path().exists()


def test_the_cli_reports_a_lost_salt_without_a_traceback_and_show_salt_does_not_create_one(
    tmp_path: Path,
) -> None:
    out, _salt, before = _lose_the_salt(tmp_path)
    for argv in (["export", "--to", str(out)], ["machine", "--show-salt"]):
        with pytest.raises(SystemExit) as exc:
            telemetry.main(argv)
        assert "--set-salt" in str(exc.value.code)
        assert str(telemetry_export._key_cache_path()) in str(exc.value.code)
    assert not telemetry_store.key_salt_path().exists()
    assert _snapshot(out) == before


def test_setting_the_salt_again_lets_the_export_run(tmp_path: Path) -> None:
    out, _salt, _before = _lose_the_salt(tmp_path)
    telemetry_store.set_key_salt(SALT_A)
    telemetry_export.export_store(out)
    assert all(telemetry_export.is_project_key(r["project"]) for r in telemetry_export.iter_export(out))


def test_removing_the_evidence_accepts_new_keys_knowingly(tmp_path: Path) -> None:
    out, _salt, _before = _lose_the_salt(tmp_path)
    with pytest.raises(telemetry_store.KeySaltError) as exc:
        telemetry_export.export_store(out)
    marker = telemetry_store.key_salt_marker_path()
    assert str(marker) in str(exc.value)  # the message names both files to delete
    telemetry_export._key_cache_path().unlink()
    marker.unlink()
    telemetry_export.export_store(out)
    assert telemetry_store.key_salt_path().exists()


def test_a_salt_that_was_only_shown_is_not_recreated_after_it_is_lost() -> None:
    """`machine --show-salt` makes the salt so it can be copied to another
    machine. No project has been keyed yet, so the key cache holds nothing:
    the salt itself must leave the evidence."""
    first = telemetry_store.key_salt()
    telemetry_store.key_salt_path().unlink()
    with pytest.raises(telemetry_store.KeySaltError) as exc:
        telemetry_store.key_salt()
    assert not telemetry_store.key_salt_path().exists()
    assert first.hex() not in str(exc.value)


def test_a_salt_that_was_set_is_not_recreated_after_it_is_lost() -> None:
    telemetry_store.set_key_salt(SALT_A)
    telemetry_store.key_salt_path().unlink()
    with pytest.raises(telemetry_store.KeySaltError):
        telemetry_store.key_salt()
    assert not telemetry_store.key_salt_path().exists()


def test_a_salt_placed_by_hand_leaves_evidence_once_it_is_read() -> None:
    path = telemetry_store.key_salt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SALT_A + "\n", encoding="utf-8")
    assert telemetry_store.key_salt() == bytes.fromhex(SALT_A)
    path.unlink()
    with pytest.raises(telemetry_store.KeySaltError):
        telemetry_store.key_salt()


def test_a_key_cache_that_cannot_be_opened_stops_instead_of_making_a_new_salt() -> None:
    """A cache that is locked or otherwise unreadable right now may well list
    salted projects. Not being able to tell is not a first use."""
    cache = telemetry_export._key_cache_path()
    cache.mkdir(parents=True)  # opening it fails with an OS error on every platform
    with pytest.raises(telemetry_store.KeySaltError) as exc:
        telemetry_store.key_salt()
    assert not telemetry_store.key_salt_path().exists()
    # Not knowing is no reason to delete the cache: it may list real sources.
    message = str(exc.value)
    assert "delete" not in message
    assert "run the command again" in message and "--set-salt" in message


def test_a_salt_that_is_set_without_its_marker_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Without the marker a later loss would go unnoticed, so say so now."""
    blocker = tmp_path / "a-file"
    blocker.write_text("", encoding="utf-8")
    monkeypatch.setattr(telemetry_store, "key_salt_marker_path", lambda: blocker / "marker")
    with pytest.raises(telemetry_store.KeySaltError, match="create it as an empty file") as exc:
        telemetry_store.set_key_salt(SALT_A)
    assert str(blocker / "marker") in str(exc.value)
    assert "again" not in str(exc.value)  # a second run reads the salt and would not say that this is still wrong
    assert SALT_A not in str(exc.value)
    assert telemetry_store.key_salt_path().read_text(encoding="utf-8").strip() == SALT_A  # the salt itself is set


def test_reading_a_salt_never_fails_because_of_the_marker(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    telemetry_store.set_key_salt(SALT_A)
    blocker = tmp_path / "a-file"
    blocker.write_text("", encoding="utf-8")
    monkeypatch.setattr(telemetry_store, "key_salt_marker_path", lambda: blocker / "marker")
    assert telemetry_store.key_salt() == bytes.fromhex(SALT_A)


def test_an_empty_salt_file_is_reported_as_a_possibly_interrupted_first_use() -> None:
    path = telemetry_store.key_salt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    with pytest.raises(telemetry_store.KeySaltError, match="salt file is empty") as exc:
        telemetry_store.key_salt()
    assert "--set-salt" in str(exc.value) and "interrupted" in str(exc.value)
    assert str(telemetry_store.key_salt_marker_path()) in str(exc.value)  # both files to delete are named
    assert path.read_bytes() == b""


# --- write failures and the terminal prompt -----------------------------------


def test_a_salt_that_cannot_be_written_stops_without_a_traceback_and_changes_nothing(
    capsys: pytest.CaptureFixture,
) -> None:
    """The salt path is a directory, so the write fails with an OS error. The
    user gets one line, and the label given in the same command is not saved."""
    telemetry_store.key_salt_path().mkdir(parents=True)
    with pytest.raises(SystemExit) as exc:
        telemetry.main(["machine", "--label", "new-label", "--set-salt", SALT_A])
    message = str(exc.value.code)
    assert "could not write the project-key salt" in message
    assert SALT_A not in message
    assert (telemetry_store.machine_identity(create=False) or {}).get("label") != "new-label"


def test_a_first_salt_that_cannot_be_written_raises_the_salt_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(_salt: bytes) -> None:
        raise PermissionError("the folder is read-only")

    monkeypatch.setattr(telemetry_store, "_create_key_salt", denied)
    with pytest.raises(telemetry_store.KeySaltError, match="could not write"):
        telemetry_store.key_salt()


def test_set_salt_from_a_terminal_prompts_and_hides_the_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    import getpass
    import io

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    prompts: list[str] = []

    def hidden(prompt: str = "") -> str:
        prompts.append(prompt)
        return SALT_A

    monkeypatch.setattr("sys.stdin", Terminal(""))
    monkeypatch.setattr(getpass, "getpass", hidden)
    assert telemetry.main(["machine", "--set-salt", "-"]) == 0
    assert len(prompts) == 1 and prompts[0].strip()
    captured = capsys.readouterr()
    assert SALT_A not in captured.out + captured.err
    assert telemetry_store.key_salt() == bytes.fromhex(SALT_A)


@pytest.mark.parametrize("cache", [
    {"keys": {"/x/repo": "git:0123456789abcdef"}},  # unsalted, never had a salt
    {"sources": {}},                                  # rewritten empty, no key was ever made
])
def test_a_cache_that_never_held_salted_keys_is_a_first_use(cache: dict) -> None:
    path = telemetry_export._key_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cache), encoding="utf-8")
    assert len(telemetry_store.key_salt()) == 32
    assert telemetry_store.key_salt_path().exists()


def test_an_unreadable_key_cache_is_a_first_use() -> None:
    path = telemetry_export._key_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert len(telemetry_store.key_salt()) == 32


# --- creating the salt without hard links -------------------------------------


def _no_hard_links(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError("hard links are not supported here")

    monkeypatch.setattr(telemetry_store.os, "link", refuse)


def _scratch_files() -> list[str]:
    return [p.name for p in telemetry_store.key_salt_path().parent.iterdir() if p.name.endswith(".tmp")]


def test_without_hard_links_the_salt_is_still_whole_and_leaves_no_scratch_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_hard_links(monkeypatch)
    salt = telemetry_store.key_salt()
    assert len(salt) == 32
    assert telemetry_store.key_salt() == salt
    assert telemetry_store.key_salt_path().read_bytes() == (salt.hex() + "\n").encode("ascii")
    assert _scratch_files() == []
    if os.name != "nt":
        assert telemetry_store.key_salt_path().stat().st_mode & 0o777 == 0o600


def test_without_hard_links_an_existing_salt_is_not_overwritten(monkeypatch: pytest.MonkeyPatch) -> None:
    telemetry_store.set_key_salt(SALT_A)
    _no_hard_links(monkeypatch)
    telemetry_store._create_key_salt(bytes.fromhex(SALT_B))
    assert telemetry_store.key_salt() == bytes.fromhex(SALT_A)
    assert _scratch_files() == []


def test_a_failed_write_without_hard_links_leaves_no_invalid_salt(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_hard_links(monkeypatch)

    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("disk full")

    # POSIX places the salt with an exclusive create and a write; Windows
    # with a rename that refuses to replace. Break whichever step is used.
    with monkeypatch.context() as patch:
        patch.setattr(telemetry_store.os, "rename" if os.name == "nt" else "fdopen", fail)
        with pytest.raises(telemetry_store.KeySaltError, match="could not write"):
            telemetry_store.key_salt()
    assert not telemetry_store.key_salt_path().exists()
    assert _scratch_files() == []
    assert len(telemetry_store.key_salt()) == 32  # and the next use starts clean


# --- the argv form of --set-salt ----------------------------------------------


def test_set_salt_on_the_command_line_warns_without_echoing_it(capsys: pytest.CaptureFixture) -> None:
    assert telemetry.main(["machine", "--set-salt", SALT_A]) == 0
    captured = capsys.readouterr()
    assert "--set-salt -" in captured.err
    assert SALT_A not in captured.out + captured.err
    assert telemetry_store.key_salt() == bytes.fromhex(SALT_A)


def test_set_salt_from_stdin_does_not_warn(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture) -> None:
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(SALT_A + "\n"))
    assert telemetry.main(["machine", "--set-salt", "-"]) == 0
    assert "warning" not in capsys.readouterr().err.lower()


def test_the_repair_hint_for_a_damaged_salt_keeps_it_off_the_command_line() -> None:
    path = telemetry_store.key_salt_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("not a salt", encoding="utf-8")
    with pytest.raises(telemetry_store.KeySaltError) as exc:
        telemetry_store.key_salt()
    assert "--set-salt -`" in str(exc.value)
