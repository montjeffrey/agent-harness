"""A project's memory stays out of git wherever the project sits (ADR 0004).

`test_memory_store.py` covers how the exclusion line is written. Here: a
project below the top folder of its repository, in every shape a checkout can
have, and a project enrolled before its repository had the line, which gets it
the next time the harness runs there.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from harness import doctor, enroll, graph_location, handoff, install_cli, mcp_server, memory, memory_store, work
from hooks.antigravity import memory_context_hook as antigravity_hook
from hooks.claude import memory_context_hook as start_hook

IDENTITY = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
SESSION = "aaaa1111-0000-0000-0000-000000000000"
QUIET = ("--no-graph", "--no-index", "--no-docs")


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", check=False, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _clone(tmp_path: Path, name: str = "repo") -> Path:
    root = tmp_path / name
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, *IDENTITY, "commit", "-q", "--allow-empty", "-m", "init")
    return root


def _linked_worktree(tmp_path: Path) -> Path:
    linked = tmp_path / "linked"
    _git(_clone(tmp_path), "worktree", "add", "-q", str(linked))
    return linked


def _submodule(tmp_path: Path) -> Path:
    library, outer = _clone(tmp_path, "library"), _clone(tmp_path, "outer")
    _git(outer, "-c", "protocol.file.allow=always", "submodule", "add", "-q", library.as_posix(), "library")
    return outer / "library"


def _lead_nowhere(linked: Path, tmp_path: Path) -> None:
    """Point the `.git` file of a linked worktree to a folder that is not there."""
    (linked / ".git").unlink()  # git hides it on Windows, where a hidden file cannot be written over
    (linked / ".git").write_text(f"gitdir: {(tmp_path / 'gone').as_posix()}\n", encoding="utf-8")


def _web(checkout: Path) -> Path:
    web = checkout / "apps" / "web"
    web.mkdir(parents=True)
    return web


@pytest.fixture(params=[_clone, _linked_worktree, _submodule], ids=["clone", "worktree", "submodule"])
def web(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """The folder `apps/web` of a checkout. Only in a clone is `.git` a directory."""
    return _web(request.param(tmp_path))


def _exclude_file(folder: Path) -> Path:
    return Path(_git(folder, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude"))


def _listed(folder: Path) -> str:
    """Everything `git add -A` would take in from the checkout around `folder`."""
    return _git(folder, "status", "--porcelain", "--untracked-files=all")


def _enrolled_without_the_line(project: Path) -> Path:
    memory_store.init_project(project)
    _exclude_file(project).write_text("# nothing of ours\n", encoding="utf-8")
    assert ".agent-harness/" in _listed(project)
    return project


def _link(path: Path, target: Path) -> None:
    path.parent.mkdir(exist_ok=True)
    try:
        path.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available here")


def _no_process(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("no process may be started for this")


# --- a project below the top folder ---------------------------------------


def test_memory_in_a_subdirectory_is_excluded_in_its_repository(web: Path) -> None:
    assert memory_store.init_project(web).exclude.status == "added"

    assert _listed(web) == ""
    assert not (web / ".gitignore").exists()


def test_enrolling_a_subdirectory_again_adds_nothing(web: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert enroll.main([str(web), *QUIET]) == 0
    assert "excluded .agent-harness/ via" in capsys.readouterr().out
    written = _exclude_file(web).read_bytes()

    assert enroll.main([str(web), *QUIET]) == 0

    assert "already excluded via" in capsys.readouterr().out
    assert _exclude_file(web).read_bytes() == written


def test_one_line_covers_every_project_in_the_repository(web: Path) -> None:
    api = web.parent / "api"
    api.mkdir()
    memory_store.init_project(web)

    assert memory_store.init_project(api).exclude.status == "present"
    assert _listed(web) == ""


def test_a_line_for_the_top_folder_alone_does_not_cover_a_subdirectory(tmp_path: Path) -> None:
    """With a leading slash git matches the name in the top folder only."""
    repo = _clone(tmp_path)
    web = _web(repo)
    _exclude_file(repo).write_text("/.agent-harness/\n", encoding="utf-8")

    assert memory_store.init_project(repo).exclude.status == "present"
    assert memory_store.init_project(web).exclude.status == "added"
    assert _listed(repo) == ""

    _exclude_file(repo).write_text("/.agent-harness/\n", encoding="utf-8")
    assert memory_store.repair_git_exclude(repo) is False
    assert memory_store.repair_git_exclude(web) is True
    assert _listed(repo) == ""


def test_a_folder_outside_every_repository_starts_no_git_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if graph_location.find_repo_root(tmp_path) is not None:
        pytest.skip("the temporary directory is inside a repository")
    monkeypatch.setattr(subprocess, "run", _no_process)

    assert memory_store.git_common_dir(tmp_path) is None
    assert memory_store.ensure_git_exclude(tmp_path).status == "not-git"


def test_the_search_for_a_repository_ends_where_git_ends_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _clone(tmp_path)
    web = _web(repo)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(repo))

    assert memory_store.init_project(web).exclude.status == "not-git"
    assert memory_store.trust_established(web)
    assert memory_store.init_project(repo).exclude.status == "added"


def test_a_limit_that_git_passes_over_does_not_end_the_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative path is one, and so is a link that leads nowhere."""
    repo = _clone(tmp_path)
    monkeypatch.chdir(repo)
    circle = tmp_path / "circle"
    _link(circle, circle)
    limits = [str(circle), "apps", os.environ["GIT_CEILING_DIRECTORIES"]]
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", os.pathsep.join(limits))

    assert memory_store.init_project(_web(repo)).exclude.status == "added"


def test_a_tracked_store_is_seen_past_a_limit_to_the_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a repository tracks came with it, wherever a person ends git's search."""
    repo = _clone(tmp_path)
    web = _enrolled_without_the_line(_web(repo))
    _git(web, "add", ".agent-harness")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(repo))

    assert not memory_store.is_trusted_store(web)
    assert not memory_store.trust_established(web)


def test_what_git_tracks_is_asked_across_the_edge_of_a_file_system(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A volume that is mounted into a checkout has one. Git ends its search
    there unless this setting is on, and that would be no answer."""
    web = _enrolled_without_the_line(_web(_clone(tmp_path)))
    seen: list[str | None] = []
    run = subprocess.run

    def noted(*args: object, **kwargs: object) -> object:
        seen.append(kwargs["env"].get("GIT_DISCOVERY_ACROSS_FILESYSTEM"))
        return run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", noted)

    assert memory_store.trust_established(web)
    assert seen == ["1"]


@pytest.mark.parametrize("name", ["GIT_DIR", "GIT_COMMON_DIR"])
def test_the_line_goes_to_the_repository_around_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Git sets these for its hooks, and a hook may use the harness for a
    project elsewhere."""
    other = _exclude_file(_clone(tmp_path, "other"))
    web = _enrolled_without_the_line(_web(_clone(tmp_path)))
    before = other.read_bytes()

    with monkeypatch.context() as patch:
        patch.setenv(name, str(other.parent.parent))
        memory_store.repair_git_exclude(web)

    assert other.read_bytes() == before
    assert _listed(web) == ""


def _worktree_in_a_container(tmp_path: Path) -> tuple[Path, str]:
    """Its `.git` file names a folder of the machine outside."""
    linked = _linked_worktree(tmp_path)
    git_dir = _git(linked, "rev-parse", "--absolute-git-dir")
    _lead_nowhere(linked, tmp_path)
    return linked, git_dir


def _folder_versioned_from_the_side(tmp_path: Path) -> tuple[Path, str]:
    """No `.git` in it, the way tools keep the files of a home folder."""
    files = tmp_path / "files"
    files.mkdir()
    _git(tmp_path, "init", "-q", "--bare", "files.git")
    return files, str(tmp_path / "files.git")


def _clone_with_a_second_repository(tmp_path: Path) -> tuple[Path, str]:
    _, git_dir = _folder_versioned_from_the_side(tmp_path)
    return _clone(tmp_path), git_dir


@pytest.mark.parametrize(
    "build", [_worktree_in_a_container, _folder_versioned_from_the_side, _clone_with_a_second_repository]
)
def test_a_store_tracked_by_the_repository_that_the_environment_names_is_not_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, build: Callable[[Path], tuple[Path, str]]
) -> None:
    """`GIT_DIR` can be what makes git work in a folder, so its repository counts too."""
    top, git_dir = build(tmp_path)
    monkeypatch.setenv("GIT_DIR", git_dir)
    monkeypatch.setenv("GIT_WORK_TREE", str(top))
    web = _web(top)
    memory_store.init_project(web)
    _git(web, "add", "--force", ".agent-harness")

    assert not memory_store.is_trusted_store(web)
    assert not memory_store.trust_established(web)


@pytest.mark.parametrize("git_dir", ["../files.git", "gone.git"], ids=["relative", "not there"])
def test_a_named_repository_that_gives_no_answer_leaves_the_question_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_dir: str
) -> None:
    """A relative `GIT_DIR` counts from where its user runs git, so it leads nowhere from the project."""
    top, _ = _clone_with_a_second_repository(tmp_path)
    web = _graph(_enrolled_without_the_line(_web(top)))
    _git(top, "--git-dir=../files.git", "--work-tree=.", "add", "--force", "apps/web/.agent-harness")

    with monkeypatch.context() as patch:
        patch.setenv("GIT_DIR", git_dir)
        assert not memory_store.trust_established(web)
        # The lines go to the repository around the project, and that one does answer.
        assert memory_store.ensure_graph_git_exclude(web).status == "added"
        assert memory_store.ensure_git_exclude(web).status == "added"

    assert _listed(web) == ""


@pytest.mark.parametrize("name", ["GIT_DIR", "GIT_INDEX_FILE"])
def test_a_project_outside_every_repository_is_trusted_whatever_the_environment_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Git hands its variables to a hook, and the hook may use the harness for a project elsewhere."""
    if graph_location.find_repo_root(tmp_path) is not None:
        pytest.skip("the temporary directory is inside a repository")
    memory_store.init_project(tmp_path)
    monkeypatch.setenv(name, "gone")

    assert memory_store.trust_established(tmp_path)


def test_the_line_reaches_a_repository_that_only_the_environment_leads_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    top, git_dir = _worktree_in_a_container(tmp_path)
    monkeypatch.setenv("GIT_DIR", git_dir)
    monkeypatch.setenv("GIT_WORK_TREE", str(top))
    web = _graph(_enrolled_without_the_line(_web(top)))

    assert memory_store.repair_git_exclude(web) is True
    assert memory_store.ensure_graph_git_exclude(web).status == "added"
    assert _listed(web) == ""


def test_a_clone_gets_the_line_without_an_answer_from_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Git may be missing, or refuse a repository that belongs to another user."""
    web = _web(_clone(tmp_path))

    with monkeypatch.context() as patch:
        patch.setattr(memory_store, "_git_stdout", lambda *_args, **_kwargs: None)
        assert enroll.main([str(web), *QUIET]) == 0
        assert "excluded .agent-harness/ via" in capsys.readouterr().out
        assert enroll.main([str(_graph(web)), "--no-index", "--no-docs"]) == 1
        assert "git does not say whether it tracks graphify-out/" in capsys.readouterr().err

    assert _listed(web) == "?? apps/web/graphify-out/graph.json"
    assert "graphify-out" not in _exclude_file(web).read_text(encoding="utf-8")


@pytest.mark.parametrize("rest", [[], ["HEAD"]], ids=["empty", "with a HEAD"])
def test_a_git_folder_that_holds_no_repository_is_passed_over(tmp_path: Path, rest: list[str]) -> None:
    """Git looks for the next one further up, and so does the harness."""
    repo = _clone(tmp_path)
    web = _graph(_enrolled_without_the_line(_web(repo)))
    left = repo / "apps" / ".git"
    left.mkdir()
    for name in rest:
        (left / name).write_text("ref: refs/heads/main\n", encoding="utf-8")

    assert memory_store.repair_git_exclude(web) is True
    assert memory_store.ensure_graph_git_exclude(web).status == "added"
    assert _listed(repo) == ""
    assert [entry.name for entry in left.iterdir()] == rest


def test_a_git_folder_that_holds_no_repository_is_none(tmp_path: Path) -> None:
    web = _graph(_web(tmp_path))
    (web / ".git").mkdir()

    assert memory_store.init_project(web).exclude.status == "not-git"
    assert memory_store.ensure_graph_git_exclude(web).status == "not-git"
    assert list((web / ".git").iterdir()) == []


def test_a_repository_whose_head_is_a_link_gets_the_line(tmp_path: Path) -> None:
    """Git reads one. Once the branch is packed, the link leads to no file."""
    repo = _enrolled_without_the_line(_clone(tmp_path))
    head = repo / ".git" / "HEAD"
    branch = _git(repo, "symbolic-ref", "HEAD")
    head.unlink()
    _link(head, Path(branch))
    if subprocess.run(["git", "-C", str(repo), "pack-refs", "--all"], capture_output=True, check=False).returncode:
        pytest.skip("this git does not read it")

    assert memory_store.repair_git_exclude(repo) is True
    assert _listed(repo) == ""


def test_no_folder_is_made_where_git_names_one_that_is_not_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _clone(tmp_path)
    monkeypatch.setattr(memory_store, "_git_stdout", lambda *_args, **_kwargs: "elsewhere/.git")

    assert memory_store.ensure_git_exclude(repo).status == "failed"
    assert not (repo / "elsewhere").exists()


def _graph(project: Path, name: str = "graph.json") -> Path:
    folder = project / "graphify-out"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("{}\n", encoding="utf-8")
    return project


def test_a_graph_that_is_committed_stays_visible(tmp_path: Path) -> None:
    web = _graph(_web(_clone(tmp_path)))
    _git(web, "add", "graphify-out")

    assert memory_store.ensure_graph_git_exclude(web).status == "tracked"
    assert "graphify-out/new.json" in _listed(_graph(web, "new.json"))


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GIT_DIR", ".git"),
        ("GIT_WORK_TREE", "{other}"),
        ("GIT_INDEX_FILE", "{other}/.git/index"),
        ("GIT_LITERAL_PATHSPECS", "1"),
    ],
)
def test_what_git_tracks_is_asked_of_the_repository_around_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    web = _graph(_enrolled_without_the_line(_web(_clone(tmp_path))))
    _git(web, "add", ".")
    monkeypatch.setenv(name, value.format(other=_clone(tmp_path, "other")))

    assert memory_store.ensure_graph_git_exclude(web).status == "tracked"
    assert not memory_store.is_trusted_store(web)


def test_a_graph_is_judged_by_the_repository_that_gets_the_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git sets `GIT_DIR` for its hooks in a linked worktree, and then takes any folder it is asked in for the top."""
    linked = _linked_worktree(tmp_path)
    _git(_graph(linked), "add", "graphify-out")
    web = _graph(_web(linked))

    with monkeypatch.context() as patch:
        patch.setenv("GIT_DIR", _git(linked, "rev-parse", "--absolute-git-dir"))
        assert memory_store.ensure_graph_git_exclude(web).status == "added"

    assert _listed(web) == "A  graphify-out/graph.json"


def test_a_graph_in_a_subdirectory_is_excluded_too(web: Path) -> None:
    _graph(web)

    assert memory_store.ensure_graph_git_exclude(web).status == "added"
    assert memory_store.ensure_graph_git_exclude(web).status == "present"
    assert _listed(web) == ""


def test_the_line_for_a_graph_counts_from_the_top_folder_that_git_names(tmp_path: Path) -> None:
    """`core.worktree` can make it another one than the folder that holds `.git`."""
    repo = _clone(tmp_path)
    web = _graph(_web(repo))
    _git(repo, "config", "core.worktree", "../apps")

    assert memory_store.ensure_graph_git_exclude(web).line == "/web/graphify-out/"
    assert _listed(web) == ""


def test_the_line_for_a_graph_beside_the_worktrees_names_that_graph_alone(tmp_path: Path) -> None:
    """The folder that holds a bare repository and its worktrees is in none of them."""
    _git(tmp_path, "init", "-q", "--bare", ".git")
    web = _graph(_web(tmp_path))

    assert memory_store.ensure_graph_git_exclude(web).line == "/apps/web/graphify-out/"


def test_enroll_and_install_name_the_line_that_they_wrote(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The graph of the top folder is in sight here too, and it is not excluded."""
    repo = _graph(_clone(tmp_path))
    web, api = _graph(_web(repo)), repo / "apps" / "api"
    api.mkdir()

    assert enroll.main([str(web), "--no-index", "--no-docs"]) == 0
    assert "excluded /apps/web/graphify-out/ via" in capsys.readouterr().out
    summary = install_cli.run_install(api, ["claude"], install_hooks_flag=False)
    assert ".git/info/exclude: added /apps/api/graphify-out/" in summary


@pytest.mark.parametrize("line", ["graphify-out/", "apps/web/graphify-out"])
def test_a_line_that_covers_the_graph_of_a_subdirectory_is_respected(tmp_path: Path, line: str) -> None:
    web = _graph(_web(_clone(tmp_path)))
    _exclude_file(web).write_text(f"{line}\n", encoding="utf-8")

    assert memory_store.ensure_graph_git_exclude(web).status == "present"
    assert _listed(web) == ""


@pytest.mark.parametrize("place", [".", "apps/web"])
def test_a_graph_committed_elsewhere_does_not_keep_a_project_from_excluding_its_own(
    tmp_path: Path, place: str
) -> None:
    repo = _clone(tmp_path)
    _git(_graph(repo / "examples" / "demo"), "add", "graphify-out")

    assert memory_store.ensure_graph_git_exclude(_graph(repo / place)).status == "added"

    assert _listed(repo) == "A  examples/demo/graphify-out/graph.json"


NAMES = ["api", "w\u00e9b", "we[b]"]
if os.name == "posix":
    NAMES += ["w?b", "w*b", "we\\b", "we\nb"]
if sys.platform == "linux":
    NAMES += [os.fsdecode(b"w\xe9b")]


@pytest.mark.parametrize("name", NAMES)
def test_only_the_graph_of_the_project_itself_is_excluded(tmp_path: Path, name: str) -> None:
    """Most of these names, taken for a pattern, would match `web` as well."""
    repo = _clone(tmp_path)
    _graph(repo / "apps" / "web")
    project = _graph(repo / "apps" / name)

    assert memory_store.ensure_graph_git_exclude(project).status == "added"
    assert memory_store.ensure_graph_git_exclude(project).status == "present"

    assert _listed(repo) == "?? apps/web/graphify-out/graph.json"


def test_a_folder_name_that_cannot_be_written_down_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows has such names. Elsewhere none can be made, so this stands in for one."""
    web = _web(_clone(tmp_path))
    monkeypatch.setattr(memory_store, "_place", lambda *_args: "\ud800/")

    assert memory_store.ensure_graph_git_exclude(web).status == "failed"


def test_an_exclude_file_that_is_not_utf8_is_extended_and_otherwise_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _clone(tmp_path)
    own = "# für mich\nbuild/\n".encode("latin-1")
    _exclude_file(repo).write_bytes(own)

    assert memory_store.init_project(repo).exclude.status == "added"
    assert _exclude_file(repo).read_bytes().startswith(own)
    assert _listed(repo) == ""

    _exclude_file(repo).write_bytes(own)
    _start_claude_session(repo)
    assert "enrolled but empty" in capsys.readouterr().out
    assert _exclude_file(repo).read_bytes().startswith(own)
    assert _listed(repo) == ""


def test_doctor_names_the_repository_around_a_subdirectory(tmp_path: Path) -> None:
    repo = _clone(tmp_path)

    def project_git(folder: Path) -> str:
        [check] = [result for result in doctor.check_project(folder) if result.name == "project git"]
        return check.detail

    assert project_git(repo) == "is a git repository"
    assert project_git(_web(repo)) == f"is inside the git repository {repo.resolve()}"


# --- a project enrolled before its repository had the line ----------------


def _start_claude_session(project: Path) -> None:
    event = {"session_id": SESSION, "cwd": str(project), "hook_event_name": "SessionStart"}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("sys.stdin", io.StringIO(json.dumps(event)))
        assert start_hook.main([]) == 0


def _start_antigravity_session(project: Path) -> None:
    antigravity_hook.render({"invocationNum": 0, "workspacePaths": [str(project)]})


def _call_a_memory_tool(project: Path) -> None:
    mcp_server.dispatch_memory("memory_status", {"project": str(project)})


def _run_a_memory_command(project: Path) -> None:
    memory.main(["status", "--project", str(project)])


USES = [_start_claude_session, _start_antigravity_session, _call_a_memory_tool, _run_a_memory_command]
each_use = pytest.mark.parametrize("use", USES, ids=["claude", "antigravity", "tool", "command"])


@each_use
def test_a_project_enrolled_earlier_gets_the_line_the_next_time_it_is_used(
    tmp_path: Path, use: Callable[[Path], None]
) -> None:
    web = _enrolled_without_the_line(_web(_clone(tmp_path)))

    use(web)
    assert _listed(web) == ""

    written = _exclude_file(web).read_bytes()
    use(web)
    assert _exclude_file(web).read_bytes() == written


def test_the_line_is_added_in_every_shape_of_checkout(web: Path) -> None:
    _enrolled_without_the_line(web)

    assert memory_store.repair_git_exclude(web) is True
    assert _listed(web) == ""
    assert memory_store.repair_git_exclude(web) is False


def test_a_repository_created_after_enrolling_gets_the_line(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    memory_store.init_project(project)
    _git(project, "init", "-q")

    _start_claude_session(project)

    assert _listed(project) == ""


def test_the_snapshot_at_session_start_leaves_the_store_out(tmp_path: Path) -> None:
    """The snapshot takes in what git lists, so the line has to come first."""
    web = _enrolled_without_the_line(_web(_clone(tmp_path)))

    _start_claude_session(web)

    tree = handoff.load_state(work.repository_for(web), SESSION)["start_tree"]
    assert _git(web, "ls-tree", "-r", "--name-only", "--full-tree", tree) == ""


def test_a_session_open_while_the_lines_are_added_names_only_its_own_changes(tmp_path: Path) -> None:
    """Its first snapshot still holds the store and the graph, its last one does not."""
    web = _graph(_graph(_enrolled_without_the_line(_web(_clone(tmp_path))), "\u00fcber.json"), "old.json")
    (web / "old.txt").write_text("x\n", encoding="utf-8")
    handoff.record_start(web, SESSION)
    memory_store.repair_git_exclude(web)
    memory_store.ensure_graph_git_exclude(web)
    (web / "page.txt").write_text("x\n", encoding="utf-8")
    (web / "old.txt").unlink()
    (web / "graphify-out" / "old.json").unlink()

    [summary, *_] = handoff.capture(web, SESSION, None, "The page is there.").proposed

    assert "changed 3 file(s): " in summary["summary"]
    for change in ("graphify-out/old.json (deleted)", "old.txt (deleted)", "page.txt (new, +1)"):
        assert f"apps/web/{change}" in summary["summary"]


@pytest.mark.parametrize("folder", [".agent-harness", "graphify-out"])
def test_a_session_names_its_changes_to_files_that_a_repository_commits_there(
    tmp_path: Path, folder: str
) -> None:
    root = _clone(tmp_path)
    kept = root / "templates" / folder / "scope.md"
    kept.parent.mkdir(parents=True)
    kept.write_text("x\n", encoding="utf-8")
    _git(root, "add", ".")
    first = handoff.snapshot_tree(root)
    kept.write_text("changed\n", encoding="utf-8")

    changes = handoff.tree_changes(root, first, handoff.snapshot_tree(root))

    assert [change.path for change in changes] == [f"templates/{folder}/scope.md"]


def test_a_file_that_a_session_takes_out_of_the_repository_is_named(tmp_path: Path) -> None:
    """Of what is still on disk, only the harness's own files are passed over."""
    root = _clone(tmp_path)
    (root / "local.txt").write_text("x\n", encoding="utf-8")
    _git(root, "add", ".")
    first = handoff.snapshot_tree(root)
    _git(root, "rm", "-q", "--cached", "local.txt")
    _exclude_file(root).write_text("local.txt\n", encoding="utf-8")

    changes = handoff.tree_changes(root, first, handoff.snapshot_tree(root))

    assert [change.path for change in changes] == ["local.txt"]


def test_a_graph_that_a_session_takes_out_of_git_is_handed_on(tmp_path: Path) -> None:
    """It is still on disk and excluded by then, but the start commit held it."""
    repo = _graph(_clone(tmp_path), "\u00fcber.json")
    memory_store.init_project(repo)
    _git(repo, "add", ".")
    _git(repo, *IDENTITY, "commit", "-q", "-m", "graph")
    _graph(repo, "local.json")
    handoff.record_start(repo, SESSION)
    _git(repo, "rm", "-q", "-r", "--cached", "graphify-out")
    assert memory_store.ensure_graph_git_exclude(repo).status == "added"

    [summary, *_] = handoff.capture(repo, SESSION, None, "The graph is no longer committed.").proposed

    assert "changed 1 file(s)" in summary["summary"]
    assert "ber.json" in summary["summary"] and "(deleted)" in summary["summary"]


def test_a_line_that_is_there_is_found_without_a_git_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    web = _web(_clone(tmp_path))
    memory_store.init_project(web)
    monkeypatch.setattr(subprocess, "run", _no_process)

    assert memory_store.repair_git_exclude(web) is False


@each_use
def test_a_tracked_store_is_left_as_it_is(tmp_path: Path, use: Callable[[Path], None]) -> None:
    web = _enrolled_without_the_line(_web(_clone(tmp_path)))
    _git(web, "add", ".agent-harness")
    _git(web, *IDENTITY, "commit", "-q", "-m", "memory")
    tracked, excluded = _git(web, "ls-files"), _exclude_file(web).read_bytes()

    use(web)

    assert _git(web, "ls-files") == tracked
    assert _exclude_file(web).read_bytes() == excluded


def test_a_tracked_store_in_a_subdirectory_is_still_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    web = _enrolled_without_the_line(_web(_clone(tmp_path)))
    _git(web, "add", ".agent-harness")

    _start_claude_session(web)
    assert capsys.readouterr().out == start_hook.TRACKED_NOTICE

    assert enroll.main([str(web), *QUIET]) == 1
    assert enroll.UNTRACK_COMMAND in capsys.readouterr().err


@each_use
def test_a_store_that_was_never_enrolled_here_changes_nothing(
    tmp_path: Path, use: Callable[[Path], None]
) -> None:
    web = _web(_clone(tmp_path))
    (web / ".agent-harness" / "memory").mkdir(parents=True)
    (web / ".agent-harness" / "scope.md").write_text("# Project scope\n", encoding="utf-8")
    excluded = _exclude_file(web).read_bytes()

    use(web)

    assert _exclude_file(web).read_bytes() == excluded


def test_a_repository_that_git_cannot_find_is_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A linked worktree whose repository is out of reach."""
    linked = _linked_worktree(tmp_path)
    web = _web(linked)
    _lead_nowhere(linked, tmp_path)

    for run, arguments, status in (enroll.main, [str(web), *QUIET], 1), (memory.main, ["init", str(web)], 0):
        assert run(arguments) == status
        said = capsys.readouterr().err
        assert "git gives no answer about the repository" in said
        assert "git will list .agent-harness/" in said

    _start_claude_session(web)
    assert "enrolled but empty" in capsys.readouterr().out


@pytest.mark.parametrize("linked", ["info/exclude", "info"])
def test_only_enrolling_writes_to_a_file_of_the_checkout_through_a_link(tmp_path: Path, linked: str) -> None:
    """The repository may track it."""
    repo = _enrolled_without_the_line(_clone(tmp_path))
    own = repo / "shared" / "exclude"
    own.parent.mkdir()
    own.write_text("build/\n", encoding="utf-8")
    (repo / ".git" / "info").rename(tmp_path / "info")
    _link(repo / ".git" / linked, own if linked == "info/exclude" else own.parent)

    assert memory_store.repair_git_exclude(repo) is False
    assert own.read_text(encoding="utf-8") == "build/\n"

    assert memory_store.init_project(repo).exclude.status == "added"


def test_a_checkout_that_links_to_the_info_folder_of_another_gets_the_line(tmp_path: Path) -> None:
    """The way git's own `git-new-workdir` shares one."""
    main, repo = _clone(tmp_path, "main"), _enrolled_without_the_line(_clone(tmp_path))
    (repo / ".git" / "info").rename(tmp_path / "info")
    _link(repo / ".git" / "info", main / ".git" / "info")

    assert memory_store.repair_git_exclude(repo) is True
    assert _listed(repo) == ""


def test_an_exclude_file_that_may_not_be_read_does_not_cost_a_session_its_memory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    web = _enrolled_without_the_line(_web(_clone(tmp_path)))

    def refused(_path: Path) -> str:
        raise PermissionError("not yours")

    monkeypatch.setattr(memory_store, "_read_patterns", refused)

    _start_claude_session(web)

    assert "enrolled but empty" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["info", "info/exclude"])
def test_an_exclude_file_that_cannot_be_used_does_not_cost_a_session_its_memory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    """A file where the folder belongs, and a folder where the file belongs,
    fail on every platform; permissions do not."""
    repo = _clone(tmp_path)
    web = _enrolled_without_the_line(_web(repo))
    _exclude_file(repo).unlink()
    if name == "info":
        (repo / ".git" / "info").rmdir()
        (repo / ".git" / "info").write_text("", encoding="utf-8")
    else:
        (repo / ".git" / "info" / "exclude").mkdir()

    _start_claude_session(web)

    assert "enrolled but empty" in capsys.readouterr().out
