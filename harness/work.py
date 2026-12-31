"""Local-only task workspaces for safe parallel agent implementation.

This module deliberately keeps transient implementation state outside the
repository.  A task records the exact commit it began from, the agent session
that owns it, its claimed repository-relative paths, and (when needed) an
isolated Git worktree.  Plans and state live under ``~/.agent-harness/work``;
neither enters ``git status`` or a branch diff.

The command does not rebase, merge, delete branches, or delete worktrees.
Those are integration decisions, not safe setup side effects.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import hashlib
import itertools
import json
import os
import shutil
import stat
import subprocess
import sys
import uuid
from collections.abc import Callable, Collection, Iterable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Iterator, NamedTuple, NoReturn

from harness import console, local_commits, memory_claims, memory_store

SCHEMA_VERSION = 1
TASK_PREFIX = "work"
ACTIVE = "active"
DONE = "done"
WORKTREE_MODES = ("auto", "always", "never")
MAX_COMMIT_IDS = 10_000
MAX_NOTED_COMMITS = 2000


class WorkError(ValueError):
    """An invalid or unsafe task-workspace transition."""


@dataclass(frozen=True)
class Repository:
    root: Path
    common_git_dir: Path
    head: str
    current_branch: str | None

    @property
    def id(self) -> str:
        # ``root`` is the current worktree and therefore differs per task.
        # The common Git directory identifies the repository shared by every
        # linked worktree, so state remains discoverable after an agent moves
        # into the external workspace returned by ``start``.
        repository_name = (
            self.common_git_dir.parent.name
            if self.common_git_dir.name.lower() == ".git"
            else self.common_git_dir.stem
        )
        slug = "".join(ch if ch.isalnum() else "-" for ch in repository_name.lower()).strip("-")
        digest = hashlib.sha256(str(self.common_git_dir).encode("utf-8")).hexdigest()[:10]
        return f"{slug or 'repository'}-{digest}"


@dataclass(frozen=True)
class Task:
    id: str
    summary: str
    agent: str
    session_id: str
    paths: tuple[str, ...]
    base_sha: str
    branch: str
    worktree: str
    plan_path: str
    status: str
    created_at: str
    finished_at: str | None = None
    # Git evidence recorded by ``finish``: the tip of the task branch at the
    # moment the claim was released. ``base_sha`` is the immutable start, so
    # ``base_sha..final_sha`` is exactly the task's committed work. ``None``
    # on records written before this field existed, and when the branch had
    # already been deleted by the time the task was finished.
    final_sha: str | None = None


def _git(
    directory: Path, *args: str, stdin: str | None = None, env: dict[str, str] | None = None, timeout: float = 30,
    errors: str = "replace",
) -> str:
    """Run a fixed-shape Git command and return stdout, never through a shell.

    ``stdin=DEVNULL``, unless there is text to send, is a second guard. These
    commands also run inside the long-lived stdio MCP server (the ``work_*`` tools), which keeps its JSON-RPC
    pipe on a private handle (``mcp_server._claim_protocol_pipes``). A git child
    that inherited that pipe would block before git starts -- GIT_TRACE never
    emits a line -- until the timeout below fires.

    ``encoding="utf-8"`` is required too. ``text=True`` alone decodes with the
    locale encoding (cp1252 on Windows). A diff holding a UTF-8 byte cp1252
    leaves undefined, such as the 0x9d in U+201D, kills subprocess's reader
    thread. The exception is swallowed and ``stdout`` comes back None. Git
    emits UTF-8 paths and content. ``errors="replace"`` keeps a non-UTF-8
    file's diff readable instead of failing it; that output is lossy, which
    is acceptable for review. ``_listed`` asks for names as they are. With
    ``-z`` a name can hold a line break, which text mode would change.
    """
    names = "-z" in args
    try:
        result = subprocess.run(
            ["git", "-C", str(directory), *args],
            **({"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin.encode() if names else stdin}),
            capture_output=True,
            text=not names,
            encoding=None if names else "utf-8",
            errors=None if names else errors,
            env={**os.environ, **(env or {})},
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkError(f"could not run git: {exc}") from exc
    stdout, stderr = result.stdout, result.stderr
    if names:
        stdout, stderr = stdout.decode("utf-8", errors), stderr.decode("utf-8", "replace")
    if result.returncode != 0:
        detail = stderr.strip() or stdout.strip() or f"exit {result.returncode}"
        killed = subprocess.CalledProcessError(result.returncode, result.args) if result.returncode < 0 else None
        raise WorkError(f"git {' '.join(args)} failed: {detail}") from killed
    return stdout if names else stdout.strip()


def _identity(start: Path) -> tuple[Path, Path, str]:
    """Worktree root, common Git directory and HEAD, in one Git process.

    ``rev-parse`` answers all three in one call (``--show-toplevel`` is always
    absolute; ``--path-format`` applies to the arguments after it). It fails
    exactly where the separate calls did: outside a worktree, and on an unborn
    HEAD, which prints ``HEAD`` and exits 128.

    Git prints a newline inside a path unescaped, so a repository under such a
    directory gives more than three lines and the answers cannot be told
    apart. That case asks one question per call instead, as the code before
    the combined call did. Raising would be wrong: the claim guard treats a
    ``WorkError`` here as "not a repository" and allows the edit.
    """
    # Split on "\n" only: ``str.splitlines`` also breaks on U+2028, U+0085 and
    # other characters that are legal in a directory name.
    lines = _git(
        start, "rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir", "HEAD"
    ).split("\n")
    if len(lines) == 3:
        root, common, head = (line.strip() for line in lines)
        return Path(root).resolve(), Path(common).resolve(), head
    top = Path(_git(start, "rev-parse", "--show-toplevel")).resolve()
    common_dir = Path(_git(top, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    return top, common_dir, _git(top, "rev-parse", "HEAD")


def repository_root_for(directory: Path) -> Repository:
    """``repository_for`` without the branch lookup: ``current_branch`` is None.

    For a hot path that needs only the root and the repository identity (the
    claim guard), one Git process instead of two.
    """
    root, common, head = _identity(Path(directory).expanduser().resolve())
    return Repository(root=root, common_git_dir=common, head=head, current_branch=None)


def repository_for(directory: Path) -> Repository:
    """Resolve the Git repository and common Git directory for ``directory``."""
    root, common, head = _identity(Path(directory).expanduser().resolve())
    # ``symbolic-ref`` exits 1 on a detached HEAD, which is valid task input.
    # Its ``--short`` name is not the branch's where a tag has the same name.
    try:
        branch_result = subprocess.run(
            ["git", "-C", str(root), "symbolic-ref", "--quiet", "HEAD"],
            # Same reason as `_git`: under the stdio MCP server an inherited
            # JSON-RPC stdin pipe makes git hang until the timeout. UTF-8 for
            # the same reason too: a non-ASCII branch name must not decode as
            # cp1252.
            stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            check=False, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorkError(f"could not determine current branch: {exc}") from exc
    ref = branch_result.stdout.strip() if branch_result.returncode == 0 else None
    current_branch = ref.removeprefix("refs/heads/") if ref is not None else None
    return Repository(root=root, common_git_dir=common, head=head, current_branch=current_branch)


def state_dir(repo: Repository) -> Path:
    return Path.home() / ".agent-harness" / "work" / repo.id


def state_path(repo: Repository) -> Path:
    return state_dir(repo) / "tasks.json"


def _now(now: datetime | None = None) -> str:
    return memory_store.format_ts(now or datetime.now(timezone.utc))


def _load_tasks(repo: Repository) -> list[Task]:
    path = state_path(repo)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkError(f"task state is unreadable at {path}: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA_VERSION:
        raise WorkError(f"task state at {path} has an unsupported schema")
    raw_tasks = payload.get("tasks")
    if not isinstance(raw_tasks, list):
        raise WorkError(f"task state at {path} has no task list")
    try:
        return [Task(**{**item, "paths": tuple(item["paths"])}) for item in raw_tasks]
    except (KeyError, TypeError) as exc:
        raise WorkError(f"task state at {path} contains an invalid task") from exc


def _save_tasks(repo: Repository, tasks: list[Task]) -> None:
    directory = state_dir(repo)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    path = state_path(repo)
    payload = {"schema": SCHEMA_VERSION, "tasks": [asdict(task) for task in tasks]}
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


@contextlib.contextmanager
def _state_lock(repo: Repository) -> Iterator[None]:
    """Serialize read-check-write task transitions for one repository.

    The lock is deliberately narrow and short-lived. The system frees it when
    its holder ends, so a killed process leaves nothing to recover; an active
    lock is an explicit retry condition rather than an unsafe concurrent write.
    """
    lock = state_dir(repo) / "tasks.lock"
    with contextlib.ExitStack() as stack:
        # Only taking the lock is wrapped: an error of the task change is its own.
        try:
            lock.parent.mkdir(parents=True, exist_ok=True)
            held = stack.enter_context(memory_store.held_file(lock))
        except OSError as exc:
            raise WorkError(f"cannot use the task lock at {lock}: {exc.strerror or exc}") from exc
        if not held:
            raise WorkError("another task transition is in progress; retry in a moment")
        yield


def normalize_paths(paths: list[str]) -> tuple[str, ...]:
    """Validate exact repository-relative path claims without wildcard ambiguity."""
    normalized: list[str] = []
    for raw in paths:
        candidate = raw.replace("\\", "/").strip()
        path = PurePosixPath(candidate)
        if not candidate or path.is_absolute() or ".." in path.parts or any(ch in candidate for ch in "*?[]"):
            raise WorkError(f"invalid claimed path {raw!r}; use an exact repository-relative path")
        clean = str(path)
        if clean in (".", ""):
            raise WorkError("a task must claim a file or directory, not the repository root")
        if clean not in normalized:
            normalized.append(clean)
    if not normalized:
        raise WorkError("at least one --path is required before implementation begins")
    return tuple(normalized)


def paths_overlap(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
    """Whether exact paths or directory claims overlap."""
    for left in first:
        for right in second:
            if left == right or left.startswith(right + "/") or right.startswith(left + "/"):
                return True
    return False


def _branch_name(agent: str, task_id: str) -> str:
    return f"{agent}/{task_id}"


def _worktree_path(repo: Repository, task_id: str) -> Path:
    return state_dir(repo) / "worktrees" / task_id


# Remotes whose default branch is a candidate base, in preference order. A
# fork checkout usually has both; whichever is further ahead wins when one
# contains the other (see `select_base`).
BASE_REMOTES = ("origin", "upstream")


@dataclass(frozen=True)
class BaseChoice:
    """The commit a task starts from, and why.

    ``source`` is ``"HEAD"``, a remote default branch such as ``origin/main``,
    or the caller's explicit ref. ``note`` explains a choice the caller should
    know about. Neither is persisted: the task record keeps only ``base_sha``,
    so records stay readable by servers running older code.
    """

    sha: str
    source: str
    note: str | None = None


def _commit_sha(root: Path, ref: str) -> str | None:
    with contextlib.suppress(WorkError):
        return _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}") or None
    return None


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    """Whether ``ancestor`` is reachable from ``descendant`` (or equal to it).

    Any git failure reads as False, which keeps the caller on HEAD: the
    conservative choice.
    """
    with contextlib.suppress(WorkError):
        _git(root, "merge-base", "--is-ancestor", ancestor, descendant)
        return True
    return False


def _remote_default(root: Path, remote: str) -> str | None:
    """``<remote>/HEAD``'s target, else ``<remote>/main`` or ``<remote>/master``.

    ``refs/remotes/<remote>/HEAD`` exists after a clone or
    ``git remote set-head``. A remote that was added and fetched by hand
    lacks it, so the conventional names are tried next.
    """
    with contextlib.suppress(WorkError):
        target = _git(root, "symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD")
        if target.startswith("refs/remotes/"):
            return target.removeprefix("refs/remotes/")
    for name in ("main", "master"):
        if _commit_sha(root, f"refs/remotes/{remote}/{name}"):
            return f"{remote}/{name}"
    return None


def select_base(repo: Repository, base: str | None = None) -> BaseChoice:
    """Choose the commit a new task starts from.

    An explicit ``base`` is used as given. Otherwise the remote default
    branch is used when HEAD is strictly behind it: HEAD then holds nothing
    the remote lacks, so nothing is lost. When HEAD has commits of its own it
    stays the base, because moving would silently drop them. If it has also
    fallen behind, the note says so. Remote-tracking refs are as of the last
    fetch; this never fetches.
    """
    if base and base.strip():
        sha = _commit_sha(repo.root, base.strip())
        if sha is None:
            raise WorkError(f"base {base.strip()!r} is not a commit in {repo.root}")
        return BaseChoice(sha=sha, source=base.strip())

    best: tuple[str, str] | None = None
    for remote in BASE_REMOTES:
        ref = _remote_default(repo.root, remote)
        sha = _commit_sha(repo.root, f"refs/remotes/{ref}") if ref else None
        if ref is None or sha is None:
            continue
        if best is None or (sha != best[1] and _is_ancestor(repo.root, best[1], sha)):
            best = (ref, sha)
    if best is None or best[1] == repo.head:
        return BaseChoice(sha=repo.head, source="HEAD")

    ref, sha = best
    behind = commit_count(repo.root, repo.head, sha)
    behind_text = f"{behind} commit(s)" if behind is not None else "commits"
    if _is_ancestor(repo.root, repo.head, sha):
        return BaseChoice(
            sha=sha,
            source=ref,
            note=(
                f"local HEAD {repo.head[:12]} is {behind_text} behind {ref}; "
                f"based the task on {ref} {sha[:12]} instead (as of the last fetch)"
            ),
        )
    if _is_ancestor(repo.root, sha, repo.head):
        return BaseChoice(sha=repo.head, source="HEAD")
    return BaseChoice(
        sha=repo.head,
        source="HEAD",
        note=(
            f"warning: local HEAD {repo.head[:12]} has diverged from {ref}: it lacks "
            f"{behind_text} of {ref} and has commits {ref} does not; based the task "
            f"on HEAD to keep them -- pass base to choose another commit"
        ),
    )


def _write_plan(task: Task, base_note: str | None = None) -> None:
    path = Path(task.plan_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return
    path.write_text(
        f"# {task.summary}\n\n"
        f"- Task: `{task.id}`\n"
        f"- Session: `{task.session_id}`\n"
        f"- Base: `{task.base_sha}`\n"
        + (f"  - {base_note}\n" if base_note else "")
        + f"- Branch: `{task.branch}`\n"
        f"- Claimed paths: {', '.join(f'`{path}`' for path in task.paths)}\n\n"
        "## Plan\n\n"
        "## Verification\n\n"
        "## Handoff\n",
        encoding="utf-8",
    )


def _working_tree_dirty(repo: Repository) -> bool:
    # Without the optional lock it needs no space on a full disk, and no other Git program waits for it.
    return bool(_git(repo.root, "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all"))


def uncommitted(folder: Path, lost: Collection[str], pathspecs: Iterable[str] = ()) -> dict[str, bool]:
    """What a Git command that drops or puts away such changes would take here, named from the top of the checkout,
    and whether Git ignores it.

    ``lost`` holds the kinds that are lost: ``staged`` and ``unstaged`` changes to tracked files, ``new`` files and
    ``ignored`` ones, and with ``folders`` also those in a folder that holds nothing else (it is named with a ``/``).
    """
    listed = "normal" if {"new", "ignored"} & set(lost) else "no"
    ignored = ["--ignored"] if "ignored" in lost else []
    # The line about the branch comes first and keeps the blank that the first entry may start with.
    entries = _git(folder, "--no-optional-locks", "status", "--porcelain=v1", "--branch", "-z", "--no-renames",
                   f"--untracked-files={listed}", *ignored, "--", *pathspecs).split("\0")[1:]
    taken = {}
    for entry in entries:
        states, name = entry[:2], entry[3:]
        if states in ("??", "!!"):
            fits = ("new" if states == "??" else "ignored") in lost and ("folders" in lost or not name.endswith("/"))
        else:
            fits = ("staged" in lost and states[:1] != " ") or ("unstaged" in lost and states[1:] != " ")
        if name and fits:
            taken[name] = states == "!!"
    return taken


_ABSENT, _GITLINK = "000000", "160000"  # modes in a Git tree: no such path, and a submodule


class _Change(NamedTuple):
    old_mode: str
    new_mode: str
    path: str


def _listed(folder: Path, *args: str) -> list[str]:
    """What Git prints with ``-z``; a name of any bytes comes back so that it can be looked up."""
    return [field for field in _git(folder, *args, errors="surrogateescape").split("\0") if field]


def _changes(folder: Path, old: str, new: str) -> list[_Change]:
    """The paths that differ between two commits; a submodule's own settings never hide one."""
    fields = _listed(folder, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--ignore-submodules=none", old, new)
    return [_Change(*meta.lstrip(":").split()[:2], path) for meta, path in zip(fields[::2], fields[1::2])]


def _holds_more(folder: Path, leaves: Callable[[str], bool]) -> bool:
    """Whether a folder holds a file or link that does not leave, or a folder that cannot be read."""
    folders = [os.fspath(folder)]
    try:
        while folders:
            with os.scandir(folders.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(entry.path)
                    elif not leaves(entry.path):
                        return True
    except OSError:
        return True
    return False


def _files_in_the_way(root: Path, changes: list[_Change], recurse: bool) -> list[str]:
    """Where a switch to the new commit could replace something that is in no commit.

    The checkout has no changes, so whatever stands where the new commit adds
    a path is in no commit, except a tracked file that leaves. The disk is
    asked, because many disks take names that differ in capitals for one.
    A folder in the place of a file goes with all that is in it, a repository
    or submodule too. Under ``submodule.recurse`` Git also changes the files of
    a submodule that differs, and resets those inside it without looking for
    changes: such a submodule always counts. So does a file that Git was told not
    to look at, because it cannot say whether that changed.
    """

    def on_disk(name: str) -> Path:
        """The path of a name from Git, which is UTF-8, as Python writes it in this locale."""
        return root / name.encode("utf-8", "surrogateescape").decode(sys.getfilesystemencoding(), "surrogateescape")

    flags = (line.partition(" ") for line in _listed(root, "ls-files", "-z", "-v")) if changes else ()
    unseen = {path for tag, _, path in flags if tag == "S" or tag.islower()}
    leaving = {
        on_disk(change.path)
        for change in changes
        if change.new_mode == _ABSENT and change.old_mode != _GITLINK and change.path not in unseen
    }
    tracked = set()
    for path in leaving:
        with contextlib.suppress(OSError):
            info = path.lstat()
            tracked.add((info.st_dev, info.st_ino))

    def leaves(path: str) -> bool:
        if Path(path) in leaving:
            return True
        info = os.lstat(path)  # the disk can spell the name in another way
        return bool(info.st_ino) and (info.st_dev, info.st_ino) in tracked

    @functools.cache
    def standing(at: str) -> str:
        try:
            info = on_disk(at).lstat()
        except (FileNotFoundError, NotADirectoryError):
            return ""
        except OSError:  # it cannot be looked at
            return "file"
        if stat.S_ISDIR(info.st_mode):
            return "folder"
        return "" if info.st_ino and (info.st_dev, info.st_ino) in tracked else "file"

    found: dict[str, None] = {}
    for change in changes:
        if recurse and _GITLINK in (change.old_mode, change.new_mode):
            found[change.path] = None
        added = change.old_mode in (_ABSENT, _GITLINK) and change.new_mode != _ABSENT
        if not added and change.path not in unseen:
            continue
        for at in itertools.accumulate(change.path.split("/"), "{}/{}".format):
            if standing(at) != "folder":
                break
        else:  # Git leaves the folder where a submodule goes as it is
            if change.new_mode == _GITLINK or not _holds_more(on_disk(at), leaves):
                continue
        if standing(at):
            found[at] = None
    return list(found)


def _replaced(repo: Repository, changes: list[_Change]) -> list[str]:
    """Where a switch that makes these changes could replace something that is in no commit."""
    recurse = any(_GITLINK in (change.old_mode, change.new_mode) for change in changes) and (
        _git(repo.root, "config", "--type=bool", "--default=false", "--get", "submodule.recurse") == "true"
    )
    return _files_in_the_way(repo.root, changes, recurse)


def _in_short(paths: list[str]) -> str:
    first = paths[0] if paths[0].isprintable() else repr(paths[0])
    return first + (f" (and {len(paths) - 1} more)" if len(paths) > 1 else "")


def _is_on(repo: Repository, branch: str) -> bool:
    with contextlib.suppress(WorkError):
        return _git(repo.root, "branch", "--show-current") == branch
    return False


def _remove_worktree(repo: Repository, worktree: Path) -> None:
    """Remove a worktree that Git may not have completed, or whose files it is still writing."""
    for _ in range(100):  # `worktree add` leaves the files to a second process, which outlives it
        with contextlib.suppress(WorkError):  # forced twice, because it is locked until it is complete
            _git(repo.root, "worktree", "remove", "--force", "--force", str(worktree))
        if not worktree.exists():
            break
        shutil.rmtree(worktree, ignore_errors=True)  # Git refuses a folder that is not complete


def _was_stopped(exc: BaseException) -> bool:
    """Whether Git ran out of time or was killed, and only Git: a hook that it ran goes on."""
    return isinstance(exc.__cause__, subprocess.SubprocessError)


_HOOK_LEFT = "a hook that Git ran may still be running"


def _may_have_changes(repo: Repository) -> bool:
    try:
        return _working_tree_dirty(repo)
    except WorkError:  # it cannot be looked at
        return True


def _left_behind(repo: Repository, added: set[str]) -> list[str]:
    """The files of the new commit that are still there, also those that the checkout ignores."""
    with contextlib.suppress(WorkError):
        return [path for path in _listed(repo.root, "ls-files", "-z", "--others") if path in added]
    return []


# No submodule changes in a switch. Without the second option Git empties one that a sparse checkout leaves out.
_KEEPING = ("--no-overwrite-ignore", "--no-recurse-submodules")


def _undo(repo: Repository, branch: str, worktree: Path | None) -> list[str]:
    """Remove the new ``worktree``, or take the checkout back from the new ``branch``, and remove that.

    Both are unique to one start and have not been handed to an agent, so this
    removes nothing else. Returns what stays.
    """
    if any(task.branch == branch for task in _load_tasks(repo)):  # interrupted after that: the task has started
        return []
    hook_left = False
    in_the_way: list[str] = []
    added: set[str] = set()  # nothing stood there before the switch
    if worktree is not None:
        _remove_worktree(repo, worktree)
    elif tip := _commit_sha(repo.root, f"refs/heads/{branch}"):
        with contextlib.suppress(WorkError):
            added = {change.path for change in _changes(repo.root, repo.head, tip) if change.old_mode == _ABSENT}
        if _is_on(repo, branch):
            try:
                in_the_way = _replaced(repo, _changes(repo.root, tip, repo.head))  # a hook can have made files
                if not in_the_way:
                    _git(repo.root, "switch", *_KEEPING, repo.current_branch)
            except WorkError as exc:  # a hook can fail after this switch as well
                hook_left = _was_stopped(exc)
    with contextlib.suppress(WorkError):
        _git(repo.root, "branch", "-D", branch)
    stays = [f"{worktree} could not be removed"] if worktree is not None and worktree.exists() else []
    if _is_on(repo, branch):
        stays.append(f"the checkout is still on {branch}, which has no task, instead of {repo.current_branch}")
        if in_the_way:
            stays.append(f"going back could overwrite files that Git does not track: {_in_short(in_the_way)}")
    elif _commit_sha(repo.root, f"refs/heads/{branch}"):
        stays.append(f"the branch {branch}, which has no task, could not be removed")
    if worktree is None and _may_have_changes(repo):  # it had none before, but someone can have changed a file since
        stays.append("it may have stopped half-way: `git status` shows changes in the checkout")
    elif added and not _is_on(repo, branch) and (left := _left_behind(repo, added)):
        stays.append(f"it may have stopped half-way: this was not in the checkout before: {_in_short(left)}")
    return [*stays, _HOOK_LEFT] if hook_left else stays


def _lock_left(repo: Repository) -> list[str]:
    """The lock of a Git that was stopped, or of one that is still running."""
    with contextlib.suppress(WorkError):
        lock = _git(repo.root, "rev-parse", "--path-format=absolute", "--git-path", "index.lock")
        if os.path.exists(lock):
            return [f"{lock} is there: remove it if no other Git program is running"]
    return []


def _abandon(repo: Repository, branch: str, worktree: Path | None, exc: BaseException) -> NoReturn:
    """Undo the start that ``exc`` ended, and raise that again together with what stays."""
    stays = [f"undoing it was interrupted: the branch {branch} and files in {worktree or repo.root} may stay"]
    for _ in range(3):
        with contextlib.suppress(KeyboardInterrupt):  # pressed again: the undoing goes on
            try:
                stays = _undo(repo, branch, worktree)
            except Exception as failed:  # noqa: BLE001 -- such as a record that is not text: the task may be in it
                stays = [f"it could not be undone: the branch {branch} and files in {worktree or repo.root} may stay: {failed}"]
            if worktree is None:
                stays = [*stays, *_lock_left(repo)]
            break
    if _was_stopped(exc) and _HOOK_LEFT not in stays:
        stays.append(_HOOK_LEFT)
    if stays and isinstance(exc, Exception):
        raise WorkError("; ".join([str(exc), *stays])) from exc
    for text in stays:  # of an interrupt
        exc.add_note(text)
    raise exc


def _switch(repo: Repository, branch: str, sha: str) -> list[str]:
    """Create ``branch`` at ``sha`` and switch the checkout to it, or return what forbids it.

    Git refuses, as a whole, a switch that would replace files that it does not
    track, here the ignored ones too. It does not see all of them, so the disk
    is asked first. A switch that fails is for the caller to undo.
    """
    changes = _changes(repo.root, repo.head, sha) if sha != repo.head else []
    in_the_way = _replaced(repo, changes)
    if not in_the_way:
        _git(repo.root, "branch", branch, sha)  # `switch -c` would create it after it changed the files
        _git(repo.root, "switch", *_KEEPING, branch)
    return in_the_way


def start(
    directory: Path,
    summary: str,
    session_id: str,
    paths: list[str],
    agent: str = "codex",
    worktree_mode: str = "auto",
    now: datetime | None = None,
    base: str | None = None,
) -> Task:
    """Start an isolated implementation task and return its complete record."""
    return start_with_base(directory, summary, session_id, paths, agent, worktree_mode, now, base)[0]


def start_with_base(
    directory: Path,
    summary: str,
    session_id: str,
    paths: list[str],
    agent: str = "codex",
    worktree_mode: str = "auto",
    now: datetime | None = None,
    base: str | None = None,
) -> tuple[Task, BaseChoice]:
    """``start``, also returning how the base commit was chosen (``select_base``)."""
    if agent not in memory_claims.KNOWN_AGENTS:
        raise WorkError(f"unknown agent {agent!r} (expected one of {memory_claims.KNOWN_AGENTS})")
    if worktree_mode not in WORKTREE_MODES:
        raise WorkError(f"unknown worktree mode {worktree_mode!r} (expected one of {WORKTREE_MODES})")
    if not summary.strip():
        raise WorkError("summary is required")
    if not session_id.strip():
        raise WorkError("session_id is required; use a unique chat/session identifier")

    repo = repository_for(directory)
    claimed_paths = normalize_paths(paths)
    choice = select_base(repo, base)
    task_now = now or datetime.now(timezone.utc)
    stamp = _now(task_now)
    task_id = f"{TASK_PREFIX}-{task_now.strftime('%Y%m%d')}-{uuid.uuid4().hex[:8]}"
    branch = _branch_name(agent, task_id)

    with _state_lock(repo):
        tasks = _load_tasks(repo)
        conflicts = [task for task in tasks if task.status == ACTIVE and paths_overlap(claimed_paths, task.paths)]
        if conflicts:
            detail = ", ".join(f"{task.id} ({task.session_id}: {', '.join(task.paths)})" for task in conflicts)
            raise WorkError(f"claimed paths overlap active task(s): {detail}; choose non-overlapping paths or finish that task")

        concurrent = any(task.status == ACTIVE and task.session_id != session_id for task in tasks)
        must_isolate = concurrent or _working_tree_dirty(repo)
        use_worktree = worktree_mode == "always" or (worktree_mode == "auto" and must_isolate)
        if worktree_mode == "never" and must_isolate:
            reason = "another session is active" if concurrent else "the primary checkout has uncommitted changes"
            raise WorkError(f"cannot use the primary checkout: {reason}; retry with --worktree auto or always")

        if not use_worktree and repo.current_branch is None:
            raise WorkError("cannot switch the primary checkout from a detached HEAD; use --worktree always")

        worktree: Path | None = None  # a separate one
        try:
            if not use_worktree:
                in_the_way = _switch(repo, branch, choice.sha)
                if in_the_way:
                    reason = f"switching it could overwrite files that Git does not track: {_in_short(in_the_way)}"
                    if worktree_mode == "never":
                        raise WorkError(f"cannot use the primary checkout: {reason}; retry with --worktree auto or always")
                    use_worktree = True
                    added = f"used a separate worktree because {reason}"
                    choice = replace(choice, note=f"{choice.note}; {added}" if choice.note else added)

            if use_worktree:
                worktree = _worktree_path(repo, task_id)
                worktree.parent.mkdir(parents=True, exist_ok=True)
                # Always a SHA, never a remote ref: `-b <branch> origin/main`
                # would make the task branch track origin/main.
                _git(repo.root, "worktree", "add", "-b", branch, str(worktree), choice.sha)

            task = Task(
                id=task_id,
                summary=summary.strip(),
                agent=agent,
                session_id=session_id.strip(),
                paths=claimed_paths,
                base_sha=choice.sha,
                branch=branch,
                worktree=str(worktree or repo.root),
                plan_path=str(state_dir(repo) / "plans" / f"{task_id}.md"),
                status=ACTIVE,
                created_at=stamp,
            )
            _write_plan(task, choice.note)
            _save_tasks(repo, [*tasks, task])
        except BaseException as exc:
            # Nothing in Git may look coordinated when no task record exists.
            _abandon(repo, branch, worktree, exc)
    return task, choice


def recorded_tasks(repo: Repository) -> list[Task]:
    """Every task ever recorded for ``repo``, for a caller that already
    resolved the repository (see ``active_tasks``)."""
    return _load_tasks(repo)


def active_tasks(repo: Repository) -> list[Task]:
    """Every task still holding path claims in ``repo``.

    Takes an already-resolved ``Repository`` rather than a directory so a
    caller on a hot path -- the PreToolUse claim guard runs before every
    edit and shell command -- resolves the repository once and reads state once.
    """
    return [task for task in _load_tasks(repo) if task.status == ACTIVE]


def list_tasks(directory: Path, active_only: bool = False) -> list[Task]:
    repo = repository_for(directory)
    return active_tasks(repo) if active_only else _load_tasks(repo)


def primary_root(repo: Repository) -> Path | None:
    """The primary checkout of ``repo``, or None for a bare/unusual layout.

    Linked worktrees share the primary checkout's ``.git`` directory, so the
    directory that *contains* the common git dir is the primary checkout.
    """
    if repo.common_git_dir.name.lower() == ".git":
        return repo.common_git_dir.parent
    return None


def find_task(directory: Path, task_id: str) -> tuple[Repository, Task]:
    repo = repository_for(directory)
    for task in _load_tasks(repo):
        if task.id == task_id:
            return repo, task
    raise WorkError(f"no task {task_id!r} is recorded for {repo.root}")


def diff(directory: Path, task_id: str) -> str:
    """Return the task's complete tracked diff against its immutable base."""
    _repo, task = find_task(directory, task_id)
    worktree = Path(task.worktree)
    if not worktree.is_dir():
        raise WorkError(f"task worktree no longer exists: {worktree}; do not delete it before handoff")
    return _git(worktree, "diff", task.base_sha, "--")


def _final_sha(repo: Repository, task: Task) -> str | None:
    """The task branch's tip, read-only, or None when it cannot be resolved.

    The branch ref is asked first because it is the task's work by
    definition. The worktree's HEAD is a fallback only for a *private*
    external worktree whose branch was renamed or detached: the primary
    checkout is shared, so its HEAD after the branch is gone is whatever a
    human switched to, which is not evidence of anything. Neither lookup may
    fail the finish: releasing the claim is the contract, evidence is a
    bonus, and a task whose branch is already gone still needs releasing.
    """
    with contextlib.suppress(WorkError):
        return _git(repo.root, "rev-parse", "--verify", "--quiet", f"refs/heads/{task.branch}^{{commit}}")
    worktree = Path(task.worktree)
    if worktree.is_dir() and worktree.resolve() != primary_root(repo):
        with contextlib.suppress(WorkError):
            return _git(worktree, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    return None


def _noted_path(repo: Repository) -> Path:
    return state_dir(repo) / "commits.json"


def noted_commits(repo: Repository) -> dict[str, local_commits.Made]:
    """The commits written in this clone that `note_commits` wrote down."""
    try:
        data = json.loads(_noted_path(repo).read_text(encoding="utf-8"))
        return {
            sha: local_commits.Made(int(at), str(kind), str(before), tuple(author), str(subject), str(replaced))
            for sha, (at, kind, before, author, subject, replaced) in data.items()
        }
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def note_commits(repo: Repository, made: dict[str, local_commits.Made]) -> None:
    """Write down which commits were written in this clone, the newest of them.

    Git says so only in its reflogs, and deletes those of a task's worktree
    and branch with them.
    """
    noted = noted_commits(repo)
    newest = dict(sorted((noted | made).items(), key=lambda item: item[1].at)[-MAX_NOTED_COMMITS:])
    if newest == noted:
        return
    path = _noted_path(repo)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(newest) + "\n", encoding="utf-8")
    tmp.replace(path)


def finish(directory: Path, task_id: str, session_id: str, now: datetime | None = None) -> Task:
    """Mark an active task complete and release its path claims; retain Git artifacts.

    Records git evidence on the task -- ``final_sha``, the tip of the task
    branch at this moment, next to the ``branch`` and immutable ``base_sha``
    recorded at start -- and writes down which commits were made in this clone
    (`note_commits`). It never rebases, merges, checks out, or removes a branch
    or worktree: those remain explicit human integration steps (ADR 0002).
    """
    if not session_id.strip():
        raise WorkError("session_id is required to finish a task")
    repo = repository_for(directory)
    # Before the lock: a long reflog takes a while to read, and others may wait for it.
    with contextlib.suppress(WorkError, OSError):  # evidence, like the tip: never worth a claim
        note_commits(repo, local_commits.written_here(functools.partial(_git, repo.root), noted_commits(repo))[0])
    with _state_lock(repo):
        tasks = _load_tasks(repo)
        for index, task in enumerate(tasks):
            if task.id != task_id:
                continue
            if task.status != ACTIVE:
                raise WorkError(f"{task_id} is already {task.status}")
            if task.session_id != session_id.strip():
                raise WorkError(f"{task_id} belongs to session {task.session_id!r}, not {session_id!r}")
            final_sha = _final_sha(repo, task)
            finished = Task(
                **{
                    **asdict(task),
                    "status": DONE,
                    "finished_at": _now(now),
                    "final_sha": final_sha,
                }
            )
            tasks[index] = finished
            _save_tasks(repo, tasks)
            return finished
    raise WorkError(f"no task {task_id!r} is recorded for {repo.root}")


# --- git evidence for progress capture ------------------------------------
#
# The Claude Code hooks (`hooks/claude/`) turn commits and finished tasks into
# proposed memory entries. They need two things this module already knows how
# to get safely -- where per-repository state lives and how to run git with
# stdin closed -- so the helpers live here rather than being reimplemented in
# a hook with its own subprocess conventions.


@dataclass(frozen=True)
class Commit:
    sha: str
    subject: str
    files: tuple[str, ...]


def commit_ids(directory: Path, base_sha: str, head: str = "HEAD", limit: int = MAX_COMMIT_IDS) -> list[str]:
    """Ids of the commits reachable from ``head`` but not ``base_sha``, newest first.

    Bounded by ``limit`` so a base that turns out to be unrelated (a branch
    switch since it was recorded) cannot turn one hook run into a walk of
    the whole history.
    """
    if not base_sha.strip():
        return []
    return _git(directory, "rev-list", f"-n{int(limit)}", f"{base_sha.strip()}..{head}", "--").split()


def commit_count(directory: Path, base_sha: str, head: str) -> int | None:
    """How many commits ``base_sha..head`` spans, or None when git cannot say."""
    if not base_sha or not head:
        return None
    try:
        return int(_git(directory, "rev-list", "--count", f"{base_sha}..{head}", "--"))
    except (WorkError, ValueError):
        return None


def session_marker_path(repo: Repository, session_id: str) -> Path:
    """Where a client session's progress marker lives for ``repo``.

    A marker is written at session start (HEAD then) and advanced by every
    progress scan, so "new since the session started" is a git range rather
    than a guess. It sits with the task state, outside the repository, and
    is keyed by a digest of the session id so any client's id shape is a
    safe file name.
    """
    digest = hashlib.sha256(session_id.strip().encode("utf-8")).hexdigest()[:16]
    return state_dir(repo) / "sessions" / f"{digest}.json"


def load_session_marker(repo: Repository, session_id: str) -> dict | None:
    path = session_marker_path(repo, session_id)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def save_session_marker(repo: Repository, session_id: str, marker: dict) -> Path:
    path = session_marker_path(repo, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def _render_task(task: Task) -> str:
    return (
        f"{task.id} [{task.status}]\n"
        f"  summary: {task.summary}\n"
        f"  session: {task.session_id} ({task.agent})\n"
        f"  branch: {task.branch}\n"
        f"  base: {task.base_sha}\n"
        + (f"  final: {task.final_sha}\n" if task.final_sha else "")
        + f"  worktree: {task.worktree}\n"
        f"  plan: {task.plan_path}\n"
        f"  paths: {', '.join(task.paths)}"
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    start_p = sub.add_parser("start", help="claim paths and create a task branch/worktree")
    start_p.add_argument("--summary", required=True, help="one concise implementation objective")
    start_p.add_argument("--session", required=True, help="unique client chat/session identifier")
    start_p.add_argument("--path", action="append", default=[], help="exact repository-relative claimed path (repeatable)")
    start_p.add_argument("--agent", choices=memory_claims.KNOWN_AGENTS, default="codex")
    start_p.add_argument("--worktree", choices=WORKTREE_MODES, default="auto")
    start_p.add_argument(
        "--base",
        default=None,
        help="commit or ref to start from (default: the remote default branch when HEAD is strictly behind it, else HEAD)",
    )
    start_p.add_argument("--project", default=".", help="repository or directory within it (default: current directory)")

    list_p = sub.add_parser("list", help="show recorded tasks for the repository")
    list_p.add_argument("--active", action="store_true", help="show only active tasks")
    list_p.add_argument("--project", default=".", help="repository or directory within it (default: current directory)")

    diff_p = sub.add_parser("diff", help="show complete tracked task diff against its recorded base")
    diff_p.add_argument("task_id")
    diff_p.add_argument("--project", default=".", help="repository or directory within it (default: current directory)")

    finish_p = sub.add_parser("finish", help="mark a task complete and release its path claims")
    finish_p.add_argument("task_id")
    finish_p.add_argument("--session", required=True, help="the session that started the task")
    finish_p.add_argument("--project", default=".", help="repository or directory within it (default: current directory)")
    from harness import packet_cli  # imported here: packet_cli imports this module

    packet_cli.add_subparser(sub)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    console.utf8_output()  # plans, changes and branch names may hold any character
    args = parse_args(sys.argv[1:] if argv is None else argv)
    project = Path(args.project)
    try:
        if args.command == "start":
            task, choice = start_with_base(
                project, args.summary, args.session, args.path, args.agent, args.worktree, base=args.base
            )
            print(f"status: success\nsummary: started {task.id}\nnext_actions: work only in {task.worktree}; run `agent-harness-work diff {task.id}` before handoff\nartifacts: {task.plan_path}\n{_render_task(task)}")
            print(f"  base_source: {choice.source}" + (f"\n  base_note: {choice.note}" if choice.note else ""))
        elif args.command == "list":
            tasks = list_tasks(project, args.active)
            if not tasks:
                print("status: success\nsummary: no recorded tasks\nnext_actions: start a task before implementation\nartifacts:")
            else:
                print("status: success\nsummary: recorded tasks\nnext_actions: finish completed tasks to release path claims\nartifacts:\n" + "\n\n".join(_render_task(task) for task in tasks))
        elif args.command == "packet":
            from harness import packet_cli

            return packet_cli.run(args)
        elif args.command == "diff":
            print(diff(project, args.task_id))
        else:
            task = finish(project, args.task_id, args.session)
            print(f"status: success\nsummary: finished {task.id} and released path claims\nnext_actions: hand off the branch for integration\nartifacts: {task.plan_path}\n{_render_task(task)}")
    except WorkError as exc:
        print(f"status: error\nsummary: {exc}\nnext_actions: correct the reported condition and retry\nartifacts:", file=sys.stderr)
        return 2
    except KeyboardInterrupt as exc:
        if not hasattr(exc, "__notes__"):
            raise
        print("\n".join(exc.__notes__), file=sys.stderr)  # at once: a second one can end the traceback before them
        raise KeyboardInterrupt from None
    return 0


if __name__ == "__main__":
    # `python -m` loads this file as `__main__`, while the packet modules import it as
    # `harness.work`: two copies, and `main` would not catch the other's WorkError.
    from harness.work import main as packaged_main

    raise SystemExit(packaged_main())
