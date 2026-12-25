"""PreToolUse hook: refuse to change a path another session's task has claimed.

Claude Code runs this before the edit tools and before the tools that run a
shell command (`TOOL_MATCHER`), with the tool-call JSON on stdin
(`session_id`, `cwd`, `tool_input`). Path claims recorded by `work_start`
(ADR 0002) were cooperative until now: an agent that never called `work_start`
could edit a claimed file and corrupt another task's work. This hook makes the
claim binding for Claude Code sessions: it exits 2 (deny) with guidance on
stderr when, and only when,

    an ACTIVE task
    owned by a DIFFERENT session
    claims a path that overlaps the file about to be written.

For a shell command the files are the ones its command line names
(`harness.shell_writes`), the ones it picks by a pattern the line gives
(`find src -name '*.py' -delete`, `black src`), and a claimed folder in which
it writes a file whose name it works out. Two more cases are refused only
where the owner works in this same checkout, because only there something could
be lost: a Git command that would drop or put away what the owner has not
committed, and a command that changes files from a list it works out as it
runs (`git ls-files | xargs sed -i ...`), when a claimed file could be on that
list. A list taken from a claimed folder is refused in every checkout but the
owner's private one. A program or script that picks its own output paths is
not seen, nor is a target held by a variable whose value the line does not
say; a private worktree per task is what keeps those apart.

Everything else allows (exit 0, no output): the session's own claims, tasks
already finished, a file outside any repository, a repository with no task
state, malformed input, and any error inside the harness. Denying on an error
would turn a memory-store hiccup into a blocked edit, which is a worse
failure than one unguarded write.

Session identity is the `session_id` Claude Code sends; the SessionStart
packet prints it so an agent can hand exactly that id to `work_start`. A task
started under any other id looks foreign, which is the safe direction: the
deny message says which id this session has and how to proceed. A file
inside a task's own private worktree is always that task's, whatever id the
tool call carries, because the worktree is the isolation boundary. Removing
such a worktree, or any checkout another session's task works in, is refused.

Cost: one repository resolution (a single `git rev-parse`) per repository
written to and one JSON read of its task state. A `git status` comes on top
for each Git command of the kind above, and for a claimed folder in which the
command would find something. Nothing is written, and a machine with no task
state pays for none of it.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

EDIT_TOOLS = ("Edit", "MultiEdit", "Write", "NotebookEdit")
SHELL_TOOLS = ("Bash", "PowerShell", "Monitor")
GUARDED_TOOLS = frozenset({*EDIT_TOOLS, *SHELL_TOOLS})
# The hook only runs for the tools its registration names, so both
# registrations have to say exactly this; tests/test_claim_guard.py compares them.
TOOL_MATCHER = "|".join((*EDIT_TOOLS, *SHELL_TOOLS))
PATH_KEYS = ("file_path", "notebook_path")
_MAX_LOOKS = 20_000  # files looked at for one command, to see which of them it would pick


@dataclass(frozen=True)
class Verdict:
    """The guard's decision, kept separate from I/O so it is testable."""

    allow: bool
    reason: str = ""


ALLOW = Verdict(allow=True)


def _import_work():
    # The harness beside this file (<root>/hooks/claude/ -> <root>), never a
    # stale install found first on sys.path; see memory_context_hook._harness.
    root = str(Path(__file__).resolve().parents[2])
    if sys.path[:1] != [root]:
        sys.path.insert(0, root)
    from harness import work

    return work


def target_path(payload: dict) -> str | None:
    """The file the tool call will write, or None when there is none."""
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    for key in PATH_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def resolve_target(raw: str, cwd: str | None) -> Path:
    """Absolute, normalized target. A relative path is anchored at `cwd`."""
    candidate = Path(raw.strip().rstrip(" ."))
    if not candidate.is_absolute():
        candidate = Path(cwd) / candidate if cwd else Path.cwd() / candidate
    return candidate.resolve()


def _existing_ancestor(path: Path) -> Path:
    """`Write` may create a file in a directory that does not exist yet;
    git needs a directory that does. Walk up to the first one."""
    current = path.parent
    while not os.path.isdir(current):  # `Path.is_dir` raises where a folder may not be read
        if current.parent == current:
            return current
        current = current.parent
    return current


def decide(payload: dict, work=None) -> Verdict:
    """Compute the verdict for one tool-call payload. Never raises."""
    try:
        return _decide(payload, work)
    except Exception:  # noqa: BLE001 -- a harness error must never block an edit
        return ALLOW


def _decide(payload: dict, work=None) -> Verdict:
    if not isinstance(payload, dict):
        return ALLOW
    tool_name = payload.get("tool_name")
    if isinstance(tool_name, str) and tool_name not in GUARDED_TOOLS:
        return ALLOW
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    shell = tool_name in SHELL_TOOLS
    if not (isinstance(command, str) and command.strip()) if shell else target_path(payload) is None:
        return ALLOW

    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        # Without an identity "a different session" cannot be established.
        return ALLOW
    session_id = session_id.strip()

    # A repository with no task state has no claims; skip git entirely. The
    # work directory is created by the first `work_start` on this machine, and
    # holds a `tasks.json` per repository that has ever had a task. Without
    # one anywhere, `active_tasks` would return nothing for every repository.
    # Checked before the harness import: this is the common case, and the
    # import is most of the hook's cost.
    work_root = Path.home() / ".agent-harness" / "work"
    if not work_root.is_dir() or next(work_root.glob("*/tasks.json"), None) is None:
        return ALLOW
    claims = _Claims(work or _import_work(), session_id)

    cwd = payload.get("cwd")
    cwd = cwd if isinstance(cwd, str) and cwd.strip() else None
    if not shell:
        return _judge_paths([resolve_target(str(target_path(payload)), cwd)], claims)
    return _judge_command(str(command), Path(cwd) if cwd else Path.cwd(), tool_name == "PowerShell", claims)


class _Task(NamedTuple):
    """An active task of another session, as far as it matters in one checkout."""

    task: object
    checkout: Path  # where it works
    paths: tuple[str, ...]  # what it claims here, and what the links among that lead to


class _Place(NamedTuple):
    """A checkout, with the tasks of other sessions in its repository."""

    root: Path
    primary: bool
    tasks: list[_Task]

    def name(self, path: Path) -> str | None:
        """`path` as a claim would name it; None when it is outside the checkout."""
        # Not `work.normalize_paths`: that validates a claim a person types
        # and rejects `[`, `]`, `*`, `?` as wildcard ambiguity. This is a
        # real path on disk (`app/[id]/page.tsx`), and rejecting it raised
        # into `decide`'s catch-all, which allowed the edit -- the guard
        # failed open on exactly the files Next.js and similar routers put
        # in brackets.
        return path.relative_to(self.root).as_posix() if path.is_relative_to(self.root) else None


class _Claims:
    """The claims other sessions hold, looked up once per checkout."""

    def __init__(self, work, session_id: str) -> None:
        self.work, self.session_id = work, session_id
        self.looks = iter(range(_MAX_LOOKS))
        self._tops: dict[Path, tuple[Path, ...]] = {}
        self._at: dict[Path, _Place | None] = {}
        self._changes: dict[tuple[Path, str, tuple[str, ...]], tuple[str, ...]] = {}

    def at(self, path: Path) -> _Place | None:
        """The checkout that holds `path`; None outside every repository, or where nobody else has a task."""
        return next(self._around(path), None)

    def around(self, path: Path) -> Iterator[_Place]:
        """The same with those around it, for a claim on a submodule or on a folder that holds another repository."""
        return filter(None, self._around(path))

    def _around(self, path: Path) -> Iterator[_Place | None]:
        directory = path if os.path.isdir(path) else _existing_ancestor(path)
        if directory not in self._tops:
            # `.git` marks a repository, a nested one or a worktree. Looking for
            # it first saves a Git process for each folder outside of any.
            self._tops[directory] = tuple(p for p in (directory, *directory.parents) if os.path.exists(p / ".git"))
        for top in self._tops[directory]:
            if top not in self._at:
                self._at[top] = self._look_up(top)
            yield self._at[top]

    def uncommitted(self, place: _Place, path: str, states: tuple[str, ...]) -> tuple[str, ...]:
        """What `work.uncommitted` finds at a claimed path; nothing where Git cannot say."""
        asked = (place.root, path, states)
        if asked not in self._changes:
            try:
                self._changes[asked] = tuple(self.work.uncommitted(place.root, states, [f":(top,literal){path}"]))
            except self.work.WorkError:
                self._changes[asked] = ()
        return self._changes[asked]

    def _look_up(self, top: Path) -> _Place | None:
        try:
            repo = self.work.repository_root_for(top)
        except self.work.WorkError:
            return None  # not a repository after all
        private = repo.root.is_relative_to((self.work.state_dir(repo) / "worktrees").resolve())
        place = _Place(repo.root, repo.root == self.work.primary_root(repo), [])
        for task in self.work.active_tasks(repo):
            if task.session_id == self.session_id:
                continue
            checkout, paths = Path(task.worktree).resolve(), []
            if not (private and checkout == repo.root):  # in there it is that task's work, whoever runs it
                paths = [*task.paths, *(place.name((repo.root / path).resolve()) for path in task.paths)]
            place.tasks.append(_Task(task, checkout, tuple(dict.fromkeys(filter(None, paths)))))
        return place if place.tasks else None


def _judge_paths(paths: Iterable[Path], claims: _Claims) -> Verdict:
    for path in paths:
        for place in claims.around(path):
            if (relative := place.name(path)) is None:
                continue
            for task in place.tasks:
                if task.checkout.is_relative_to(path):
                    return _refusal(f"`{path.name}` holds the checkout in use", task, claims, place)
                if (relative == "." and place.primary and task.paths) or claims.work.paths_overlap((relative,), task.paths):
                    return _refusal(f"`{relative}` is claimed", task, claims, place)
    return ALLOW


def _judge_command(command: str, cwd: Path, powershell: bool, claims: _Claims) -> Verdict:
    from harness import shell_writes  # path set by `_import_work`

    found = shell_writes.writes(command, cwd, powershell=powershell)
    verdict = _judge_paths(sorted({_real(path) for path in found.paths}), claims)
    for judge, things in ((_judge_folder, found.within), (_judge_found, found.found), (_judge_dropped, found.dropped)):
        for thing in things:
            if verdict.allow:
                verdict = judge(thing, claims)
    return verdict


def _real(path: Path) -> Path:
    """Where a path leads. Unlike `Path.resolve` before Python 3.13 this takes a link that leads to itself."""
    return Path(os.path.realpath(path))


def _judge_folder(folder: Path, claims: _Claims) -> Verdict:
    """A file with a name worked out as the command runs is certain where the folder itself is claimed."""
    folder = _real(folder)
    for place in claims.around(folder):
        if relative := place.name(folder):
            for task in place.tasks:
                if _inside(relative, task.paths):
                    return _refusal(f"`{relative}` is claimed", task, claims, place)
    return ALLOW


def _judge_found(found, claims: _Claims) -> Verdict:
    """Files picked by a pattern or out of a list, looked for among those that are there now."""
    from harness.found_files import PERHAPS, YES

    root = _real(found.root)
    for place in claims.around(root):
        relative = place.name(root) or "."
        for task in place.tasks:
            # What only the running command knows counts where something of the owner's could be lost.
            needed = PERHAPS if task.checkout == place.root or _inside(relative, task.paths) else YES
            for path in task.paths:
                picked = _picked(found, place, path, claims)
                if picked == YES:
                    return _refusal(f"`{path}`, which this command would find (leave it out, or name the others), is claimed",
                                    task, claims, place)
                if picked >= needed:
                    return _refusal(
                        "this command changes files from a list that is only known once it runs (name them, or use the "
                        f"edit tool), and `{path}` is claimed", task, claims, place,
                    )
    return ALLOW


def _picked(found, place: _Place, path: str, claims: _Claims) -> int:
    """How sure it is that the command changes something at a claimed path, among what is there now."""
    target = place.root / path
    if not os.path.exists(target):
        return 0
    if found.states:
        names = claims.uncommitted(place, path, found.states)
        return max((found.picks_in(target if path.startswith(name) else place.root / name, claims.looks) for name in names),
                   default=0)
    picked = found.picks_in(target, claims.looks)
    if picked and os.path.isdir(target):
        # What Git ignores in a claimed folder is mostly build output, so it counts by its own name only.
        ignored = {place.root / name for name in claims.uncommitted(place, path, ("ignored", "folders"))
                   if name.startswith(path + "/")} - {target}
        return found.picks_in(target, claims.looks, ignored) if ignored else picked
    return picked


def _judge_dropped(dropped, claims: _Claims) -> Verdict:
    """A Git command that drops or puts away work, where the owner of a claim works in this same checkout."""
    place = claims.at(_real(dropped.cwd))
    sharing = [task for task in place.tasks if task.paths and task.checkout == place.root] if place else []
    if not sharing:
        return ALLOW
    asked = dropped.paths or [f":(top,literal){path}" for task in sharing for path in task.paths]
    try:
        taken = claims.work.uncommitted(dropped.cwd, dropped.lost, asked)
    except claims.work.WorkError:
        return ALLOW  # a checkout that this same command makes, or paths with which it fails
    for task in sharing:
        lost = [path for path in task.paths if any(
            name.rstrip("/") == path
            or (name.endswith("/") and path.startswith(name) and os.path.exists(place.root / path))
            or (name.startswith(path + "/") and not ignored)  # as in `_picked`
            for name, ignored in taken.items()
        )]
        if lost:
            names = ", ".join(f"`{path}`" for path in lost)
            return _refusal(
                f"this Git command would drop or put away what is not committed yet in {names}, claimed", task, claims, place)
    return ALLOW


def _inside(name: str, claimed: Iterable[str]) -> bool:
    """Whether this is one of the claimed paths, or in one of them."""
    return any(name == path or name.startswith(path + "/") for path in claimed)


def _refusal(what: str, held: _Task, claims: _Claims, place: _Place) -> Verdict:
    from harness import memory_store  # path set by `_import_work`

    task, session_id = held.task, claims.session_id
    release = ["agent-harness-work", "finish", task.id, "--session", task.session_id, "--project", place.root.as_posix()]
    return Verdict(
        allow=False,
        reason=(
            f"agent-harness: {what} by active task {task.id} "
            f"(session {task.session_id}, branch {task.branch}): {memory_store.one_line(task.summary)}\n"
            f"This session ({session_id}) does not own that task, so this was "
            "refused to prevent two agents changing the same file. Choose a path "
            "outside that claim, or wait until the owner calls work_finish; "
            "`work_status` lists active claims. If the task is really yours, "
            f"start tasks with session id `{session_id}` so the guard can "
            "recognise them. If the owner's session has ended without finishing "
            f"it, tell the person: with their agreement `{shlex.join(release)}` releases the claim."
        ),
    )


def main() -> int:
    try:
        # The bytes, which are UTF-8: on Windows the text of a pipe is read in the code page of the system.
        payload = json.load(getattr(sys.stdin, "buffer", sys.stdin))
    except Exception:  # noqa: BLE001 -- a hook must never crash and block an unrelated tool call
        return 0
    verdict = decide(payload)
    if verdict.allow:
        return 0
    print(verdict.reason, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
