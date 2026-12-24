"""`agent-harness-footprint`: the private memory each agent session holds, by role.

A session is an agent client process (claude, codex, agy) and everything below
it. Command lines are read to decide roles and are never printed or stored,
because they can hold tokens.
"""

from __future__ import annotations

import argparse
import functools
import json
import ntpath
import re
import sys
from collections.abc import Callable
from typing import Any

from harness import gate_accounting, memory_claims, procinfo

_ROLES = ("client", "harness_server", "gate", "other_servers", "other")
# role -> (module `python -m` runs, console script name)
_OWN_SERVERS = {
    "harness_server": ("harness.mcp_server", "agent-harness-mcp"),
    "gate": ("harness.mcp_gate", "agent-harness-gate"),
}
_PYTHON = re.compile(r"(python(\d+(\.\d+)*)?w?|py)$")
_SCRIPT_RUNTIMES = ("node", "bun", "deno")
_PACKAGE_RUNNERS = ("npx", "npm", "bunx", "uvx", "uv", "pipx")
# Their options whose value is a separate argument, as far as MCP servers use them.
_RUNTIME_OPTIONS = (
    "-r", "--require", "--import", "--loader", "--experimental-loader", "--env-file",
)
_RUNNER_OPTIONS = (
    "-p", "--python", "-w", "--with", "--with-requirements", "--with-editable", "--extra",
    "--group", "--env-file", "--directory", "--project", "--workspace", "--prefix",
    "-c", "--call", "--constraints", "--prerelease", "--cache", "--cache-dir", "--registry",
    "--loglevel", "-i", "--index-url", "--index", "--default-index", "--extra-index-url",
    "--find-links",
)
# Shells are never servers, whatever their command string mentions.
_SHELLS = ("cmd", "powershell", "pwsh", "sh", "bash", "zsh", "dash", "fish")
# `codex` subcommands that wait for work from another program.
_SERVICES = ("app-server", "exec-server", "mcp-server")
_MCP_WORD = re.compile(r"(?<![a-z0-9])mcp(?![a-z0-9])|modelcontextprotocol")


def _basename(path: str) -> str:
    return re.split(r"[\\/]", path)[-1].lower().removesuffix(".exe")


def _program_name(path: str) -> str:
    """What names a script: its installed package if it has one, else its file name."""
    # npm's launchers on Windows run node_modules\.bin\..\<package>\<script>.
    parts = ntpath.normpath(path.lower()).split("\\")
    if "node_modules" in parts:
        after = parts[len(parts) - parts[::-1].index("node_modules") :]
        if after and after[0] != ".bin":
            return "/".join(after[: 2 if after[0].startswith("@") else 1])
    return parts[-1]


def _python_target(args: list[str]) -> tuple[str, str] | None:
    """("module", name) or ("script", path): what these Python arguments run."""
    rest = iter(args)
    for arg in rest:
        if arg == "-":
            return None
        if arg.startswith("--"):
            if arg == "--check-hash-based-pycs":
                next(rest, None)
            continue
        if not arg.startswith("-"):
            return "script", arg
        for at, flag in enumerate(arg[1:], 1):  # flags may be joined: -um mod
            value = arg[at + 1 :]
            if flag == "c":
                return None
            if flag == "m":
                return "module", value or next(rest, "")
            if flag in "WX":
                if not value:
                    next(rest, None)
                break
    return None


def _runtime_script(args: list[str]) -> tuple[str, list[str]] | None:
    """The script node, bun or deno runs, and the arguments after it."""
    rest = iter(args)
    for arg in rest:
        if arg in ("-e", "--eval", "-p", "--print"):
            return None
        if arg in _RUNTIME_OPTIONS:
            next(rest, None)
        elif not arg.startswith("-") and arg not in ("run", "x"):
            return arg, list(rest)
    return None


def _runner_package(runner: str, args: list[str]) -> str | None:
    """The package (or command) a package runner was asked to run."""
    # npm and uv do other things too: only skip the words that mean "run a package".
    # `uvx` runs again as `uv tool uvx`.
    skip = {"npm": ("exec", "x"), "uv": ("tool", "run", "uvx"), "pipx": ("run",)}.get(runner, ())
    rest = iter(args)
    for arg in rest:
        # For uv, -p is --python.
        if arg in ("--package", "--from") or (arg == "-p" and runner not in ("uv", "uvx")):
            return next(rest, None)
        if arg.startswith(("--package=", "--from=")):
            return arg.partition("=")[2]
        if arg in _RUNNER_OPTIONS:
            next(rest, None)
        elif not arg.startswith("-") and arg not in skip:
            return arg
    return None


def _target_name(target: str) -> str:
    is_path = target.startswith((".", "/", "\\")) or target[1:2] == ":"
    return _program_name(target) if is_path else target.lower()


def _role(argv: list[str] | None) -> str | None:
    """The server role these arguments give a process, or None."""
    if not argv:
        return None
    if argv[0].startswith("npm exec "):  # npx outside Windows: npm rewrites its arguments
        argv = argv[0].split()
    program, args = _basename(argv[0]), argv[1:]
    if program in _SHELLS:
        return None
    name = program  # what identifies the program that is being run
    if _PYTHON.match(program):
        target = _python_target(args)
        if target is None:
            return None
        name = target[1] if target[0] == "module" else _program_name(target[1])
    elif program in _SCRIPT_RUNTIMES:
        found = _runtime_script(args)
        if found is None:
            return None
        # A script is a path, so only its own name counts. "npm:x" and "@scope/x"
        # are package names.
        target = found[0]
        if target.startswith(("npm:", "@")):
            name = target.removeprefix("npm:").lower()
        else:
            name = _program_name(target)
        runner = name.removesuffix(".js").removesuffix("-cli")
        if runner in ("npx", "npm"):
            name = _target_name(_runner_package(runner, found[1]) or "")
    elif program in _PACKAGE_RUNNERS:
        name = _target_name(_runner_package(program, args) or "")
    for role, own_names in _OWN_SERVERS.items():
        # A pip console script on Linux runs as `python .../agent-harness-mcp`.
        if name.removesuffix(".exe") in own_names:
            return role
    return "other_servers" if _MCP_WORD.search(name.lower()) else None


def _session_trees(
    names: dict[int, str],
    children: dict[int, list[int]],
    argv: Callable[[int], list[str] | None],
) -> dict[int, list[int]]:
    """Client PID -> the processes of that session, parents first."""
    candidates = {pid for pid, name in names.items() if name in memory_claims.KNOWN_AGENTS}
    # The Claude desktop app is also claude.exe. It is an Electron app: its
    # helpers carry --type=, and their parent is the app's main process. On
    # macOS they have their own names: "Claude Helper", "Claude Helper (Renderer)".
    def typed(pid: int) -> bool:
        return any(arg.startswith("--type=") for arg in argv(pid) or [])

    helpers = {pid for pid in candidates if typed(pid)}
    mains = set()
    for parent in candidates:
        for child in children.get(parent, []):
            name, own = names.get(child, ""), names[parent]
            if (name == own or name.startswith(own + " helper")) and typed(child):
                older, younger = map(procinfo.process_identity, (parent, child))
                if older and younger and older.create_time <= younger.create_time:
                    mains.add(parent)  # not merely a reused parent PID
    # Only the helpers themselves are dropped: one can be a real session's parent.
    found = [procinfo.process_tree(pid, children) for pid in candidates - helpers - mains]
    # Outer agents come first, so an inner one takes over the processes it started.
    # They are older. macOS only tells the second, so on a tie the larger tree is outer.
    found = sorted(filter(None, found), key=lambda tree: (tree[0].create_time, -len(tree)))
    trees = {tree[0].pid: [identity.pid for identity in tree] for tree in found}
    agent_of = {pid: root for root, tree in trees.items() for pid in tree}
    session_of: dict[int, int] = {}
    for root, tree in trees.items():
        # An agent below a session may be a mere helper, and a service may be
        # idle. Each is a session once it has started MCP servers of its own.
        if root in session_of or any(arg in _SERVICES for arg in argv(root) or []):
            if not any(agent_of[pid] == root and _role(argv(pid)) for pid in tree):
                continue
        session_of.update(dict.fromkeys(tree, root))
    return {
        root: [pid for pid in tree if session_of[pid] == root]
        for root, tree in trees.items()
        if session_of.get(root) == root
    }


def _sessions() -> list[dict[str, Any]] | None:
    """One row per agent session; None when the process table cannot be read."""
    names, children = procinfo.process_table()
    if not names or not children:
        return None
    parents = {child: pid for pid, kids in children.items() for child in kids}
    argv = functools.lru_cache(maxsize=None)(procinfo.command_line)

    rows = []
    for root, tree in _session_trees(names, children, argv).items():
        size = procinfo.private_bytes(root)
        if size is None:
            continue
        sizes = dict.fromkeys(_ROLES, 0)
        sizes["client"] = size
        roles = {root: "client"}
        processes, unreadable = 1, 0
        for pid in tree[1:]:  # breadth first, so a parent comes before its child
            # What a server starts belongs to it. Only the harness's own servers
            # are told apart from the package runner that started them.
            role = roles.get(parents.get(pid, 0))
            if role not in _OWN_SERVERS:
                role = _role(argv(pid)) or ("other_servers" if role == "other_servers" else "other")
            roles[pid] = role
            size = procinfo.private_bytes(pid)
            if size is None and procinfo.process_identity(pid) is None:
                continue  # it exited during the scan
            processes += 1
            unreadable += size is None
            sizes[role] += size or 0
        sizes["total"] = sum(sizes.values())
        rows.append({
            "client": names[root], "pid": root, "processes": processes,
            "unreadable": unreadable, "bytes": sizes,
        })
    return sorted(rows, key=lambda row: -row["bytes"]["total"])


def _gigabytes(value: int | None) -> str:
    return "unknown" if value is None else f"{value / 1024**3:.1f} GB"


def low_memory_notice() -> str:
    """One line for an agent when this machine is low on memory, else ""."""
    headroom = procinfo.headroom_bytes()
    if headroom is None:
        return ""
    if headroom >= gate_accounting.tier_for(procinfo.total_memory_bytes()).low_watermark_bytes:
        return ""
    count = ""
    names, children = procinfo.process_table()
    if names and children:
        argv = functools.lru_cache(maxsize=None)(procinfo.command_line)
        count = f", open agent sessions: {len(_session_trees(names, children, argv))}"
    return (
        f"_agent-harness: memory is low on this machine (headroom {_gigabytes(headroom)}{count}). "
        "Tell the user; `agent-harness-footprint` shows what each session holds._\n"
    )


def _text(report: dict[str, Any]) -> str:
    line = "{:<8}{:>8}" + "{:>9}" * 6
    lines = []
    if report["sessions"]:
        header = line.format("client", "pid", "client", "harness", "gate", "servers", "other", "total")
        lines.append(f"{header}  ({report['measure']} MB)")
        for row in report["sessions"]:
            sizes = (round(row["bytes"][role] / 1024**2) for role in (*_ROLES, "total"))
            lines.append(line.format(row["client"], row["pid"], *sizes))
    else:
        lines.append("No agent sessions found.")
    missing = sum(row["unreadable"] for row in report["sessions"])
    if missing:
        lines.append(f"{missing} process(es) could not be read and count as 0.")
    lines.append(
        f"free commit {_gigabytes(report['free_commit_bytes'])}, "
        f"headroom {_gigabytes(report['headroom_bytes'])}"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-harness-footprint",
        description="Memory held by each agent session, by role, and the memory headroom.",
    )
    parser.add_argument("--json", action="store_true", help="print the same data as JSON")
    options = parser.parse_args(argv)
    sessions = _sessions()
    if sessions is None:
        print("agent-harness-footprint: cannot read the process table", file=sys.stderr)
        return 1
    report = {
        "schema": 1,
        "measure": procinfo.private_bytes_measure(),
        "sessions": sessions,
        "free_commit_bytes": procinfo.free_commit_bytes(),
        "headroom_bytes": procinfo.headroom_bytes(),
    }
    print(json.dumps(report, indent=2) if options.json else _text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
