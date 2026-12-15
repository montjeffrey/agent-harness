"""Task packets: the plan format, its checks, and the `packet` commands."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from harness import packets, work

SHA = "a" * 40


def _packet(pid: str = "p1", **over: Any) -> dict[str, Any]:
    packet: dict[str, Any] = {
        "id": pid,
        "title": f"Packet {pid}",
        "goal": "Something is true afterwards.",
        "depends_on": [],
        "edit": [{"path": f"src/{pid}.py", "symbol": "run"}],
        "create": [f"tests/test_{pid}.py"],
        "read": [{"path": "src/limits.py", "lines": "10-48", "why": "the limit values"}],
        "red_test": {
            "path": f"tests/test_{pid}.py",
            "names": ["test_it"],
            "command": ["python", "-m", "pytest", f"tests/test_{pid}.py", "-q"],
            "expect": "fails: module does not exist",
        },
        "checks": [{"command": ["python", "-m", "pytest", "-q"], "expect": "all pass"}],
        "acceptance": ["It works"],
        "out_of_scope": ["Everything else"],
    }
    packet.update(over)
    return packet


def _plan(*pkts: dict[str, Any], base: str = SHA) -> dict[str, Any]:
    return {
        "schema": 1,
        "id": "demo-plan",
        "title": "A demo plan",
        "base": base,
        "packets": list(pkts) or [_packet()],
    }


def _problems(data: Any) -> list[str]:
    return [str(p) for p in packets.analyze(data, None).problems]


def _has(problems: list[str], *needles: str) -> bool:
    return any(all(n in p for n in needles) for p in problems)


# ---------------------------------------------------------------- format


def test_a_complete_plan_has_no_problems() -> None:
    assert _problems(_plan(_packet("p1"), _packet("p2", depends_on=["p1"]))) == []


@pytest.mark.parametrize(
    "mutate, needle",
    [
        (lambda d: d.update(extra=1), "extra"),
        (lambda d: d["packets"][0].update(extra=1), "extra"),
        (lambda d: d["packets"][0]["edit"][0].update(extra=1), "extra"),
        (lambda d: d["packets"][0]["read"][0].update(extra=1), "extra"),
        (lambda d: d["packets"][0]["red_test"].update(extra=1), "extra"),
        (lambda d: d["packets"][0]["checks"][0].update(extra=1), "extra"),
    ],
)
def test_unknown_keys_are_errors_at_every_level(mutate: Any, needle: str) -> None:
    data = _plan()
    mutate(data)

    assert _has(_problems(data), "unknown key", needle)


@pytest.mark.parametrize("key", ["schema", "id", "title", "base", "packets"])
def test_plan_keys_are_required(key: str) -> None:
    data = _plan()
    del data[key]

    assert _has(_problems(data), key, "missing")


@pytest.mark.parametrize("key", ["title", "goal", "checks", "acceptance"])
def test_packet_keys_are_required_and_named(key: str) -> None:
    packet = _packet("p9")
    del packet[key]

    assert _has(_problems(_plan(packet)), "p9", key, "missing")


def test_a_packet_without_an_id_is_named_by_its_position() -> None:
    packet = _packet("p9")
    del packet["id"]

    assert _has(_problems(_plan(packet)), "packets[0]", "id", "missing")


def test_a_packet_must_claim_a_path() -> None:
    packet = _packet("p9", edit=[], create=[], red_test=None)
    del packet["red_test"]
    packet["no_red_test"] = "docs only"

    assert _has(_problems(_plan(packet)), "p9", "edit or create")


def test_checks_and_acceptance_need_at_least_one_entry() -> None:
    problems = _problems(_plan(_packet("p9", checks=[], acceptance=[])))

    assert _has(problems, "p9", "checks")
    assert _has(problems, "p9", "acceptance")


def test_red_test_and_no_red_test_are_exclusive_and_one_is_required() -> None:
    both = _packet("p8", no_red_test="because")
    neither = _packet("p9")
    del neither["red_test"]

    assert _has(_problems(_plan(both)), "p8", "red_test", "no_red_test")
    assert _has(_problems(_plan(neither)), "p9", "red_test", "no_red_test")


def test_a_packet_with_only_a_reason_for_no_red_test_is_valid() -> None:
    packet = _packet("p1")
    del packet["red_test"]
    packet["no_red_test"] = "documentation only"

    assert _problems(_plan(packet)) == []


@pytest.mark.parametrize("value", [True, 2, 0, "1", None])
def test_schema_must_be_the_integer_one(value: Any) -> None:
    data = _plan()
    data["schema"] = value

    assert _has(_problems(data), "schema")


@pytest.mark.parametrize("good", ["a", "p1", "rate-limit-headers", "0a", "a" * 64])
def test_well_formed_ids_are_accepted(good: str) -> None:
    data = _plan()
    data["id"] = good

    assert _problems(data) == []


@pytest.mark.parametrize(
    "bad",
    ["", "A", "-a", "a_b", "a b", "a.b", "a/b", "a" * 65, "con", "nul", "aux", "prn", "com1", "lpt9", "é"],
)
def test_ids_that_are_unsafe_as_a_folder_name_are_refused(bad: str) -> None:
    data = _plan()
    data["id"] = bad
    packet_data = _plan(_packet("p1"))
    packet_data["packets"][0]["id"] = bad

    assert _has(_problems(data), "id")
    assert _has(_problems(packet_data), "id")


@pytest.mark.parametrize("bad", ["", "   ", "a\nb", "a\tb", "a\x00b", "a\u2028b", 5, None, ["x"]])
def test_text_must_be_a_single_line_of_real_text(bad: Any) -> None:
    for place in ("title", "goal"):
        packet = _packet("p9", **{place: bad})
        assert _has(_problems(_plan(packet)), "p9", place), place


def test_list_items_and_reasons_may_not_hold_newlines() -> None:
    packet = _packet("p9", acceptance=["a\nb"], out_of_scope=["c\nd"])
    packet["read"][0]["why"] = "e\nf"
    packet["red_test"]["expect"] = "g\nh"

    problems = _problems(_plan(packet))

    for field in ("acceptance", "out_of_scope", "why", "expect"):
        assert _has(problems, "p9", field), field


@pytest.mark.parametrize(
    "bad", ["", "/etc/passwd", "../x", "a/../b", "C:/x", "C:\\x", "a:b", "src/*.py", "a?b", "a[1]", ".", "a\nb", 3]
)
def test_paths_must_be_exact_repository_relative_paths(bad: Any) -> None:
    for place in ("edit", "create", "read"):
        packet = _packet("p9")
        packet[place] = [{"path": bad}] if place != "create" else [bad]
        assert _has(_problems(_plan(packet)), "p9", place), (place, bad)


def test_paths_are_normalised_so_comparisons_use_one_form() -> None:
    parsed = packets.analyze(_plan(_packet("p1", edit=[{"path": "src\\a.py"}], create=["./tests/t.py"])), None)

    assert parsed.plan is not None
    assert parsed.plan.packets[0].edit[0].path == "src/a.py"
    assert parsed.plan.packets[0].create == ("tests/t.py",)


@pytest.mark.parametrize("lines", ["7", "10-48", "1-1"])
def test_line_ranges_in_the_accepted_forms_pass(lines: str) -> None:
    packet = _packet("p1")
    packet["read"][0]["lines"] = lines

    assert _problems(_plan(packet)) == []


@pytest.mark.parametrize("lines", ["0", "0-3", "5-3", "a", "1-", "-3", "1-2-3", "1 - 2", "", 7])
def test_malformed_line_ranges_are_refused(lines: Any) -> None:
    packet = _packet("p9")
    packet["read"][0]["lines"] = lines

    assert _has(_problems(_plan(packet)), "p9", "lines")


@pytest.mark.parametrize("command", ["python -m pytest", [], ["python", ""], ["python", 3], None])
def test_commands_are_lists_of_non_empty_strings(command: Any) -> None:
    packet = _packet("p9")
    packet["checks"][0]["command"] = command
    red = _packet("p8")
    red["red_test"]["command"] = command

    assert _has(_problems(_plan(packet)), "p9", "command")
    assert _has(_problems(_plan(red)), "p8", "command")


def test_every_problem_is_reported_not_only_the_first() -> None:
    packet = _packet("p9", goal="", acceptance=[])
    data = _plan(packet)
    data["title"] = ""

    problems = _problems(data)

    assert _has(problems, "title") and _has(problems, "p9", "goal") and _has(problems, "p9", "acceptance")


def test_problem_order_is_stable() -> None:
    data = _plan(_packet("p1", goal=""), _packet("p2", goal=""))

    assert _problems(data) == _problems(copy.deepcopy(data))
    assert [p for p in _problems(data) if "goal" in p][0].startswith("p1")


def test_a_non_object_plan_is_a_problem_not_a_crash() -> None:
    assert _problems([1, 2]) and _problems("x") and _problems(None)


# ----------------------------------------------------------------- graph


def test_duplicate_packet_ids_are_reported() -> None:
    assert _has(_problems(_plan(_packet("p1"), _packet("p1", edit=[{"path": "x.py"}], create=[]))), "p1", "duplicate")


def test_unknown_and_self_dependencies_are_reported() -> None:
    problems = _problems(_plan(_packet("p1", depends_on=["ghost", "p1"])))

    assert _has(problems, "p1", "depends_on", "ghost")
    assert _has(problems, "p1", "depends_on", "itself")


def test_a_cycle_is_printed_as_a_path() -> None:
    data = _plan(_packet("a", depends_on=["c"]), _packet("b", depends_on=["a"]), _packet("c", depends_on=["b"]))

    assert _has(_problems(data), "cycle", "a -> c -> b -> a")


def test_a_path_in_edit_and_create_of_one_packet_is_reported() -> None:
    packet = _packet("p9", edit=[{"path": "src/x.py"}], create=["src/x.py"])
    packet["red_test"]["path"] = "src/x.py"

    assert _has(_problems(_plan(packet)), "p9", "src/x.py", "edit", "create")


def test_the_red_test_path_must_be_claimed_by_the_packet() -> None:
    packet = _packet("p9")
    packet["red_test"]["path"] = "tests/other.py"

    assert _has(_problems(_plan(packet)), "p9", "red_test", "tests/other.py")


def test_independent_packets_that_share_a_path_collide() -> None:
    data = _plan(
        _packet("p1", edit=[{"path": "src/shared.py"}]),
        _packet("p2", edit=[{"path": "src/shared.py"}]),
    )

    assert _has(_problems(data), "p1", "p2", "src/shared.py")


def test_a_directory_claim_collides_with_a_file_inside_it() -> None:
    data = _plan(
        _packet("p1", edit=[{"path": "src"}], create=[]),
        _packet("p2", edit=[{"path": "src/a.py"}], create=[]),
    )
    for p in data["packets"]:
        p["red_test"]["path"] = p["edit"][0]["path"]

    assert _has(_problems(data), "p1", "p2", "src")


def test_collisions_ignore_letter_case() -> None:
    data = _plan(
        _packet("p1", edit=[{"path": "src/App.py"}], create=[]),
        _packet("p2", edit=[{"path": "src/app.py"}], create=[]),
    )
    for p in data["packets"]:
        p["red_test"]["path"] = p["edit"][0]["path"]

    assert _has(_problems(data), "p1", "p2", "src/")


def test_a_dependency_directly_or_through_others_removes_the_collision() -> None:
    shared = [{"path": "src/shared.py"}]
    direct = _plan(_packet("p1", edit=shared, create=[]), _packet("p2", edit=shared, create=[], depends_on=["p1"]))
    chain = _plan(
        _packet("p1", edit=shared, create=[]),
        _packet("p2", edit=[{"path": "src/mid.py"}], create=[], depends_on=["p1"]),
        _packet("p3", edit=shared, create=[], depends_on=["p2"]),
    )
    for data in (direct, chain):
        for p in data["packets"]:
            p["red_test"]["path"] = p["edit"][0]["path"]

    assert not _has(_problems(direct), "collid")
    assert not _has(_problems(chain), "collid")


def test_waves_hold_packets_whose_dependencies_are_all_earlier() -> None:
    data = _plan(
        _packet("a"),
        _packet("b", depends_on=["a"]),
        _packet("c"),
        _packet("d", depends_on=["b", "c"]),
    )

    result = packets.analyze(data, None)

    assert result.waves == (("a", "c"), ("b",), ("d",))


def test_packets_in_one_wave_never_share_a_path() -> None:
    data = _plan(
        _packet("a"),
        _packet("b", depends_on=["a"], edit=[{"path": "src/a.py"}], create=["tests/test_b.py"]),
        _packet("c"),
        _packet("d", depends_on=["b"]),
    )
    result = packets.analyze(data, None)
    assert result.problems == ()
    by_id = {p.id: p for p in result.plan.packets}  # type: ignore[union-attr]

    for wave in result.waves:
        claims = [set(map(str.lower, [e.path for e in by_id[i].edit] + list(by_id[i].create))) for i in wave]
        for n, left in enumerate(claims):
            for right in claims[n + 1:]:
                assert not left & right


# ------------------------------------------------------------ the tree


def test_edit_paths_must_exist_at_base_or_be_created_upstream() -> None:
    files = {"src/p1.py", "src/p2.py"}
    plan = packets.analyze(
        _plan(
            _packet("p1", edit=[{"path": "src/missing.py"}], create=[]),
            _packet("p2", edit=[{"path": "src/made.py"}], create=[], depends_on=["p3"]),
            _packet("p3", edit=[{"path": "src/p2.py"}], create=["src/made.py"]),
        ),
        None,
    ).plan
    assert plan is not None

    problems = [str(p) for p in packets.tree_problems(plan, files)]

    assert _has(problems, "p1", "edit", "src/missing.py")
    assert not _has(problems, "p2", "src/made.py")


def test_create_paths_must_not_exist_at_base_or_upstream() -> None:
    files = {"src/old.py", "src/dir/inner.py"}
    plan = packets.analyze(
        _plan(
            _packet("p1", edit=[{"path": "src/old.py"}], create=["src/old.py", "src/dir", "src/fresh.py"]),
            _packet("p2", edit=[{"path": "src/fresh.py"}], create=["src/fresh.py"], depends_on=["p1"]),
        ),
        None,
    ).plan
    assert plan is not None

    problems = [str(p) for p in packets.tree_problems(plan, files)]

    assert _has(problems, "p1", "create", "src/old.py", "exists")
    assert _has(problems, "p1", "create", "src/dir", "exists")
    assert _has(problems, "p2", "create", "src/fresh.py")
    assert not _has(problems, "p1", "src/fresh.py")


def test_read_paths_may_be_files_directories_or_created_upstream() -> None:
    files = {"api/limits.py"}
    reads = [
        {"path": "api/limits.py"},
        {"path": "api"},
        {"path": "api/nope.py"},
        {"path": "api/new.py"},
    ]
    plan = packets.analyze(
        _plan(
            _packet("p1", edit=[{"path": "api/limits.py"}], create=["api/new.py"], read=[]),
            _packet("p2", edit=[{"path": "api/limits.py"}], create=[], depends_on=["p1"], read=reads),
        ),
        None,
    ).plan
    assert plan is not None

    problems = [str(p) for p in packets.tree_problems(plan, files)]

    assert _has(problems, "p2", "read", "api/nope.py")
    assert sum("read" in p for p in problems) == 1


# ------------------------------------------------------------------ files


def test_load_refuses_a_file_over_one_mebibyte(tmp_path: Path) -> None:
    path = tmp_path / "plan.json"
    path.write_text('{"x": "' + "a" * (1024 * 1024) + '"}', encoding="utf-8")

    with pytest.raises(work.WorkError, match="1 MiB"):
        packets.load_plan_file(path)


def test_load_refuses_duplicate_keys_bad_utf8_bad_json_and_non_objects(tmp_path: Path) -> None:
    cases = {
        "dup.json": b'{"a": 1, "a": 2}',
        "utf8.json": b'{"a": "\xff"}',
        "json.json": b"{not json",
        "list.json": b"[1]",
        "empty.json": b"",
    }
    for name, body in cases.items():
        path = tmp_path / name
        path.write_bytes(body)
        with pytest.raises(work.WorkError):
            packets.load_plan_file(path)


def test_load_refuses_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(work.WorkError, match="could not read"):
        packets.load_plan_file(tmp_path / "absent.json")


# ----------------------------------------------------------- commands


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("packets-repo")
    _git(root, "init")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.test")
    (root / "src").mkdir()
    for name in ("p1.py", "p2.py", "limits.py"):
        (root / "src" / name).write_text("value = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial")
    return root


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = work.main(["packet", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def _stored(repo_path: Path, plan_id: str) -> Path:
    return work.state_dir(work.repository_for(repo_path)) / "plans" / plan_id / "plan.json"


def test_new_writes_a_skeleton_that_check_rejects(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = _run(capsys, "new", "demo", "--title", "Demo plan", "--project", str(repo))

    stored = _stored(repo, "demo")
    assert code == 0 and str(stored) in out and out.startswith("status: success")
    data = json.loads(stored.read_text(encoding="utf-8"))
    assert data["base"] == _git(repo, "rev-parse", "HEAD")
    assert data["title"] == "Demo plan" and len(data["packets"]) == 1
    assert not stored.is_relative_to(repo)

    code, out, _ = _run(capsys, "check", "demo", "--project", str(repo))
    assert code == 1 and out.startswith("status: problems")


def test_new_never_overwrites_an_existing_plan(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _run(capsys, "new", "keep", "--title", "First", "--project", str(repo))
    stored = _stored(repo, "keep")
    stored.write_text(stored.read_text(encoding="utf-8").replace("First", "Edited"), encoding="utf-8")

    code, _, err = _run(capsys, "new", "keep", "--title", "Second", "--project", str(repo))

    assert code == 2 and "already exists" in err
    assert "Edited" in stored.read_text(encoding="utf-8")


def test_new_refuses_an_unsafe_plan_id_and_leaves_nothing_behind(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _run(capsys, "new", "../escape", "--title", "x", "--project", str(repo))

    assert code == 2 and "status: error" in err
    assert not (_stored(repo, "x").parent.parent).exists()


def test_new_honours_an_explicit_base(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _run(capsys, "new", "based", "--title", "T", "--base", "HEAD", "--project", str(repo))

    assert json.loads(_stored(repo, "based").read_text(encoding="utf-8"))["base"] == _git(repo, "rev-parse", "HEAD")


def _ready_plan(repo_path: Path) -> dict[str, Any]:
    head = _git(repo_path, "rev-parse", "HEAD")
    return _plan(
        _packet("p1", edit=[{"path": "src/p1.py"}], create=["tests/test_p1.py"]),
        _packet("p2", edit=[{"path": "src/p2.py"}], create=["tests/test_p2.py"], depends_on=["p1"]),
        base=head,
    )


def test_check_passes_a_ready_stored_plan_with_warnings_allowed(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _ready_plan(repo)
    data["packets"][1].pop("red_test")
    data["packets"][1]["no_red_test"] = "configuration only"
    data["id"] = "ready"
    stored = _stored(repo, "ready")
    stored.parent.mkdir(parents=True)
    stored.write_text(json.dumps(data), encoding="utf-8")

    code, out, _ = _run(capsys, "check", "ready", "--project", str(repo))

    assert code == 0 and out.startswith("status: success")
    assert "warnings:" in out and "p2" in out and "configuration only" in out


def test_check_against_the_repository_reports_missing_and_existing_paths(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    data = _ready_plan(repo)
    data["packets"][0]["edit"] = [{"path": "src/absent.py"}]
    data["packets"][0]["create"] = ["src/limits.py"]
    data["packets"][0]["red_test"]["path"] = "src/limits.py"
    file = tmp_path / "unstored.json"
    file.write_text(json.dumps(data), encoding="utf-8")

    code, out, _ = _run(capsys, "check", "unstored", "--file", str(file), "--project", str(repo))

    assert code == 1
    assert "p1" in out and "src/absent.py" in out and "src/limits.py" in out


def test_check_reports_a_base_that_is_not_a_commit(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    data = _ready_plan(repo)
    data["base"] = "b" * 40
    file = tmp_path / "plan.json"
    file.write_text(json.dumps(data), encoding="utf-8")

    code, out, _ = _run(capsys, "check", "x", "--file", str(file), "--project", str(repo))

    assert code == 1 and "base" in out and "not a commit" in out


def test_check_exits_two_when_the_plan_cannot_be_read(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, _, err = _run(capsys, "check", "nothing-here", "--project", str(repo))
    assert code == 2 and "status: error" in err

    bad = tmp_path / "bad.json"
    bad.write_text("{oops", encoding="utf-8")
    code, _, err = _run(capsys, "check", "x", "--file", str(bad), "--project", str(repo))
    assert code == 2 and "status: error" in err


def test_check_with_a_wrong_command_line_exits_two(repo: Path) -> None:
    with pytest.raises(SystemExit) as stopped:
        work.main(["packet", "check"])

    assert stopped.value.code == 2


def test_existing_work_commands_still_parse() -> None:
    args = work.parse_args(["list", "--active"])

    assert args.command == "list" and args.active


# -------------------------------------------------------------- rendering


def _render(plan_data: dict[str, Any], pid: str = "p1") -> packets.Rendered:
    result = packets.analyze(plan_data, None)
    assert result.plan is not None
    packet = next(p for p in result.plan.packets if p.id == pid)
    return packets.render_packet(result.plan, packet)


def test_a_packet_renders_every_part_of_the_brief() -> None:
    packet = _packet("p2", depends_on=["p1"])
    packet["red_test"]["command"] = ["python", "-m", "pytest", "tests/a b.py", "-q"]
    data = _plan(_packet("p1"), packet)

    text = _render(data, "p2").text

    for expected in (
        "# Packet p2",
        "Something is true afterwards.",
        SHA,
        "p1",
        "`src/p2.py`",
        "run",
        "`tests/test_p2.py`",
        "`src/limits.py`",
        "10-48",
        "the limit values",
        "test_it",
        "fails: module does not exist",
        "all pass",
        "It works",
        "Everything else",
        "Commits",
        "Red output",
        "Green output",
        "Changed assertions",
        "Deviations",
    ):
        assert expected in text, expected
    assert "python -m pytest 'tests/a b.py' -q" in text  # shlex.join, not a shell string of the planner's


def test_the_work_only_in_these_files_line_is_near_the_top() -> None:
    top = _render(_plan()).text.splitlines()[:6]

    assert any("only in the listed files" in line and "stop" in line for line in top)


def test_a_packet_without_a_red_test_shows_its_reason() -> None:
    packet = _packet("p1")
    del packet["red_test"]
    packet["no_red_test"] = "documentation only"

    text = _render(_plan(packet)).text

    assert "documentation only" in text and "Red test" in text


def test_planner_text_cannot_start_a_heading_or_a_list_item_line() -> None:
    packet = _packet("p1", goal="# Fake heading", acceptance=["- fake item"], out_of_scope=["## Other"])
    packet["title"] = "## Title"

    lines = _render(_plan(packet)).text.splitlines()

    assert not [l for l in lines if l.startswith("# Fake") or l.startswith("## Other")]
    assert not [l for l in lines if l.startswith("- fake")]


def test_reads_are_dropped_from_the_end_and_the_count_is_always_printed() -> None:
    reads = [{"path": f"src/read{n:03}.py", "why": "w" * 60} for n in range(200)]

    rendered = _render(_plan(_packet("p1", read=reads)))

    assert len(rendered.text) <= packets.RENDER_BUDGET
    assert rendered.omitted > 0
    assert f"{rendered.omitted} more to read left out for size" in rendered.text
    kept = [n for n in range(200) if f"src/read{n:03}.py" in rendered.text]
    assert kept == list(range(len(kept))) and len(kept) + rendered.omitted == 200
    assert f"src/read{len(kept):03}.py" not in rendered.text


def test_no_left_out_line_when_every_read_fits() -> None:
    rendered = _render(_plan())

    assert rendered.omitted == 0 and "left out for size" not in rendered.text


def test_a_packet_whose_fixed_part_is_too_big_is_a_problem_that_says_split() -> None:
    big = _packet("p9", acceptance=[f"criterion {n} " + "x" * 80 for n in range(80)])

    problems = _problems(_plan(big))

    assert _has(problems, "p9", "6000", "split")


def test_a_packet_that_fits_with_reads_left_out_gets_a_warning_not_a_problem() -> None:
    reads = [{"path": f"src/read{n:03}.py", "why": "w" * 60} for n in range(200)]

    result = packets.analyze(_plan(_packet("p1", read=reads)), None)

    assert result.problems == ()
    assert any("p1" in w and "left out for size" in w for w in result.warnings)


def test_the_rendering_of_every_accepted_packet_fits_the_budget() -> None:
    for count in (0, 5, 40, 120):
        reads = [{"path": f"src/r{n}.py", "lines": "1-9", "why": "why " * 10} for n in range(count)]
        assert len(_render(_plan(_packet("p1", read=reads))).text) <= packets.RENDER_BUDGET


# ------------------------------------------------------------------- show


def _store(repo_path: Path, plan_id: str, data: dict[str, Any]) -> None:
    stored = _stored(repo_path, plan_id)
    stored.parent.mkdir(parents=True, exist_ok=True)
    stored.write_text(json.dumps({**data, "id": plan_id}, ensure_ascii=False), encoding="utf-8")


def test_show_without_a_packet_lists_packets_and_waves(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = _ready_plan(repo)
    data["packets"].append(_packet("p3", edit=[{"path": "src/limits.py"}], create=["tests/test_p3.py"]))
    _store(repo, "waves", data)

    code, out, _ = _run(capsys, "show", "waves", "--project", str(repo))

    assert code == 0 and out.startswith("status: success")
    assert "wave 1: p1, p3" in out and "wave 2: p2" in out
    assert "Packet p1" in out


def test_show_with_a_packet_prints_the_markdown_alone(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = _ready_plan(repo)
    data["id"] = "render"
    _store(repo, "render", data)

    code, out, _ = _run(capsys, "show", "render", "p2", "--project", str(repo))

    expected = _render(data, "p2").text
    assert code == 0 and out == expected + "\n"
    assert "status:" not in out


def test_show_refuses_a_plan_with_problems(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    data = _ready_plan(repo)
    data["packets"][0]["edit"] = [{"path": "src/absent.py"}]
    _store(repo, "broken", data)

    code, out, _ = _run(capsys, "show", "broken", "p1", "--project", str(repo))

    assert code == 1 and out.startswith("status: problems") and "src/absent.py" in out


def test_show_an_unknown_packet_is_a_usage_error(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _store(repo, "known", _ready_plan(repo))

    code, _, err = _run(capsys, "show", "known", "nope", "--project", str(repo))

    assert code == 2 and "nope" in err


def test_show_reads_a_file_that_is_not_stored(repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    file = tmp_path / "loose.json"
    file.write_text(json.dumps(_ready_plan(repo)), encoding="utf-8")

    code, out, _ = _run(capsys, "show", "demo-plan", "p1", "--file", str(file), "--project", str(repo))

    assert code == 0 and out.startswith("# Packet p1")


def test_output_survives_a_console_that_cannot_encode_the_text(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import io
    import sys

    data = _ready_plan(repo)
    data["packets"][0]["title"] = "Arrow \u2192 and \u0142"
    file = tmp_path / "unicode.json"
    file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    raw = io.BytesIO()
    console = io.TextIOWrapper(raw, encoding="cp1252", errors="strict", newline="")
    monkeypatch.setattr(sys, "stdout", console)

    code = work.main(["packet", "show", "demo-plan", "p1", "--file", str(file), "--project", str(repo)])
    console.flush()

    assert code == 0 and "Arrow \u2192 and \u0142" in raw.getvalue().decode("utf-8")


# ------------------------------------------------- found by planning with it


@pytest.mark.parametrize("field, value", [
    ("title", "TODO: name this packet"), ("acceptance", ["TODO"]), ("no_red_test", "TODO"),
])
def test_skeleton_text_left_in_a_packet_is_a_problem(field: str, value: Any) -> None:
    packet = _packet("p9", **{field: value})
    if field == "no_red_test":
        del packet["red_test"]

    assert _has(_problems(_plan(packet)), "p9", field, "TODO")


def test_a_command_still_holding_skeleton_text_is_a_problem() -> None:
    packet = _packet("p9", checks=[{"command": ["TODO"], "expect": "all pass"}])

    assert _has(_problems(_plan(packet)), "p9", "checks[0].command", "TODO")


def test_text_that_only_mentions_a_todo_is_fine() -> None:
    assert _problems(_plan(_packet("p1", title="List every TODO comment"))) == []


def test_editing_a_folder_is_refused_because_a_packet_names_its_files() -> None:
    plan, _, _ = packets.parse_plan(_plan(_packet("p1", edit=[{"path": "src"}])))
    assert plan is not None

    problems = [str(p) for p in packets.tree_problems(plan, ["src/limits.py"])]

    assert _has(problems, "p1", "edit", "src is a folder")


@pytest.mark.parametrize("field, value", [
    ("create", ["src/a`b.py", "tests/test_p1.py"]),
    ("checks", [{"command": ["echo", "a`b"], "expect": "prints"}]),
    ("edit", [{"path": "src/p1.py", "symbol": "a`b"}]),
])
def test_a_backtick_is_refused_where_the_rendering_puts_code(field: str, value: Any) -> None:
    assert _has(_problems(_plan(_packet("p1", **{field: value}))), "p1", field, "backtick")


def test_a_collision_names_one_shared_path_once() -> None:
    problems = _problems(_plan(
        _packet("p1", edit=[{"path": "src/app.py"}]), _packet("p2", edit=[{"path": "src/app.py"}]),
    ))

    (collision,) = [p for p in problems if "collides" in p]
    assert collision.count("src/app.py") == 1


def test_check_prints_the_waves(repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    data = _ready_plan(repo)
    (tmp_path / "p.json").write_text(json.dumps(data), encoding="utf-8")

    code, out, _ = _run(capsys, "check", data["id"], "--file", str(tmp_path / "p.json"), "--project", str(repo))

    assert code == 0
    assert "wave 1: " in out


def test_a_plan_file_for_another_plan_id_is_a_problem(
    repo: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    data = _ready_plan(repo)
    (tmp_path / "p.json").write_text(json.dumps(data), encoding="utf-8")

    code, out, _ = _run(capsys, "check", "another-plan", "--file", str(tmp_path / "p.json"), "--project", str(repo))

    assert code == 1
    assert f"holds plan '{data['id']}'" in out


def test_new_does_not_replace_a_plan_that_appears_meanwhile(
    repo: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _stored(repo, "raced")
    real = work.select_base

    def other_planner_wins(*args: Any, **kwargs: Any) -> Any:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("theirs", encoding="utf-8")
        return real(*args, **kwargs)

    monkeypatch.setattr(work, "select_base", other_planner_wins)

    code, _, err = _run(capsys, "new", "raced", "--title", "Mine", "--project", str(repo))

    assert code == 2 and "already exists" in err
    assert path.read_text(encoding="utf-8") == "theirs"
