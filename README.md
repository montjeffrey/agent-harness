# agent-harness

A portable, stdlib-only toolkit that gives any coding agent -- Claude Code,
Codex CLI, Antigravity/Gemini CLI, or others that read `AGENTS.md` -- the same
portable capabilities inside any project:

1. **Queryable code relations** -- search, inspect, and traverse a
   [graphify](https://pypi.org/project/graphifyy/) `graph.json` without ever
   reading the whole file into context.
2. **An advisory, human-in-the-loop blueprint gate** -- feature-scale changes
   get a Markdown blueprint (viewable natively in Obsidian if the project
   root is a vault) that a human is expected to approve before an agent
   writes code. This is a convention, not a technical control -- the harness
   does not stop an agent from writing code without approval.
3. **Agent catch-up** -- a compact, marker-delimited instruction block dropped
   into `AGENTS.md` / `CLAUDE.md` / `GEMINI.md` so any agent picks up the
   conventions on its first read of the project.
4. **Bounded project memory** -- reviewed Markdown/JSONL facts, compact
   context packets, and optional local semantic ranking; no hosted memory
   service or automatic durable promotion is required.
5. **Token-efficiency conventions** -- a PreToolUse hook (Claude Code) that
   blocks direct reads of `graph.json` and redirects to the query CLI, plus
   guidance baked into the instruction block.
6. **Self-healing graph checks** -- a SessionStart hook (Claude Code) that
   detects a stale graph at the start of every session and reports the manual
   command. Once you switch automatic refresh on for the machine, repositories
   enrolled on it get a local background refresh instead, and the session is
   told in one line.

This project only *generalizes* tooling -- it does not replace project-specific
CI, git hooks, or CRM/business logic. Install it into any repo with one
command; nothing here is specific to any one company, user, or codebase.

## Quickstart

Two steps: set up the machine once, then enroll each project you work in.

> [!IMPORTANT]
> **Do not run `pipx install agent-harness`.** The name `agent-harness` on
> PyPI belongs to an unrelated project, so that command installs a stranger's
> package, and `agent-harness-kit` is likewise taken by a different author.
> This project is not published on PyPI; install it from a clone or from its
> git URL (see Requirements) until it ships under a name it owns.

**Once per machine** — clone, then run the bootstrapper. It checks your
Python, installs [pipx](https://pypa.github.io/pipx/) if missing, and
installs this checkout as an isolated pipx app so the `agent-harness-*`
commands work from any directory:

```powershell
.\bootstrap.ps1
```

Pass `-NoSemantic` to skip chromadb + onnxruntime (a few hundred MB);
everything still works, with deterministic context selection. Windows
PowerShell 5.1 is enough — `pwsh` is not required.

Bootstrap registers the selected agents at **user** scope, so they apply to
every project you open. The default configures Claude Code, Codex, and
Antigravity; pass `-Agents claude`, `-Agents codex`, or
`-Agents antigravity` when a machine hosts only one client. This keeps one
memory store and MCP server rather than three incompatible agent memories.
Restart installed agent CLIs afterwards so they pick up their configuration.

On macOS or Linux, do the same two steps by hand:

```bash
python -m pip install --user pipx && python -m pipx ensurepath
python -m pipx install --force "/path/to/agent-harness-kit[mcp,graph,semantic]"

# same user-scope registration bootstrap.ps1 performs, and equally idempotent
"$(python -m pipx environment --value PIPX_LOCAL_VENVS)/agent-harness-kit/bin/python" \
    -m harness.agent_setup --agents claude,codex,antigravity \
    --harness-root /path/to/agent-harness-kit
```

Add `--dry-run` to `agent-harness-setup` to see adapter changes first.

**Once per project** — one idempotent command, re-runnable any time:

```bash
agent-harness-enroll /path/to/your/project
```

That creates `.agent-harness/` (memory), builds the code graph if graphify
is available, and builds the semantic index. It **writes no instruction
files** — no AGENTS.md, no CLAUDE.md, no project-local settings. Memory is
set up first and independently, so a project without a graph still gets
working memory.

Memory **never enters git.** Enroll lists `.agent-harness/` in the
repository's private `.git/info/exclude` — not in `.gitignore`, which would
itself show up as a diff in other people's work. The project can be any folder
of the repository. One that was enrolled before this rule covered it gets the
exclusion at its next session start or memory command. If git already
tracks the directory, enroll prints the `git rm -r --cached .agent-harness`
command and leaves that history change to you (ADR 0004).

**Or never run it at all.** Set these two once and any project under your
workspace gets its memory created the first time you open a session in it:

```powershell
setx AGENT_HARNESS_AUTO_ENROLL 1
setx AGENT_HARNESS_WORKSPACE "C:\path\to\your\workspace"
```

Both are required. The flag is the intent; the workspace is the blast
radius. Without the workspace check, opening a repo you cloned to read for
five minutes would scaffold committed files into it.

If you want a project-local instruction block anyway, that is still its own
command:

```bash
agent-harness-install /path/to/your/project --hooks --mcp
agent-harness-memory init /path/to/your/project
```

The installer runs the preflight **doctor** first (which tells you exactly
what is missing) and installs only if nothing FAILs. `--agents
claude,codex,gemini` (default: all three) limits which pointer files get
written; see `agent-harness-install --help` for the full list.

### Agent setup: one client or all clients on one machine

`agent-harness-setup` is the once-per-machine adapter command. It never
creates project memory; it only configures the installed client to use the
same local server and memory contract. Re-run it after moving the harness or
reinstalling Python so adapter paths stay current.

```powershell
# Inspect all planned changes without modifying client configuration.
agent-harness-setup --dry-run

# Configure every supported client on a shared workstation.
agent-harness-setup --agents claude,codex,antigravity

# Configure only the client installed on a focused machine.
agent-harness-setup --agents codex
```

| Client | What setup installs | Retrieval policy |
|---|---|---|
| Claude Code | User-scope SessionStart memory hook, graph-read guard, and MCP server. | An adaptively-selected, bounded packet is injected once at session start -- semantic ranking only when it could change the packet, deterministic otherwise, always stated; MCP provides focused follow-up reads and proposed writes. |
| Codex | User-scope stdio MCP registration using `codex mcp add`. | MCP is on-demand. The managed `AGENTS.md` block asks for one `memory_context` call only for resumed or non-trivial work. |
| Antigravity | Global `agent-harness` plugin containing `mcp_config.json` and a `PreInvocation` hook. | The hook injects a packet only at `invocationNum == 0`; later invocations return no context. MCP handles focused reads and proposed writes. |

The Antigravity plugin is placed under
`~/.gemini/config/plugins/agent-harness/`, its documented global plugin
location. Its CLI need not be installed for the plugin files to be prepared;
after installing Antigravity, rerun setup and restart the client. Setup leaves
an existing Codex MCP server named `agent-harness` unchanged rather than
replacing a configuration it cannot prove it owns.

### Install from source

Prefer a git checkout (e.g. to track `main`, or to hack on the harness
itself)? Both setup scripts locate a Python 3 interpreter, run the preflight
**doctor**, and install only if nothing FAILs:

```bash
# bash / sh (macOS, Linux, Git Bash)
git clone https://github.com/montjeffrey/agent-harness.git
./agent-harness/setup.sh /path/to/your/project
```

```powershell
# Windows PowerShell / pwsh
git clone https://github.com/montjeffrey/agent-harness.git
.\agent-harness\setup.ps1 C:\path\to\your\project
```

Useful flags (both scripts): `--check` / `-Check` reports the environment and
installs nothing; `--no-hooks` / `-NoHooks` skips the Claude Code hook merge;
`--build-graph` / `-BuildGraph` builds the code graph immediately after
install if none exists; `--agents claude,codex` / `-Agents claude,codex`
limits the pointer files.

Prefer plain Python? The setup scripts are thin wrappers around:

```bash
python install.py /path/to/your/project --agents claude,codex,gemini --hooks
python install.py /path/to/your/project --check          # preflight report only
python harness/doctor.py /path/to/your/project            # same report, standalone
```

### What the doctor checks

| Check | Level if bad | Meaning |
|---|---|---|
| Python >= 3.11 | FAIL | harness code won't run |
| Harness files complete | FAIL | incomplete clone |
| Target `.claude/settings.json` valid JSON | FAIL | `--hooks` merge would corrupt it |
| Target dir writable / is a dir | FAIL | install can't proceed |
| Broken `key_command` in `~/.agent-harness/config.json` | FAIL | graph refresh would fail |
| graphify importable | WARN | queries work; refresh needs `pip install "graphifyy[sql]"` |
| graphify's SQL parser importable | WARN | `.sql` files are left out of the graph; `pip install tree-sitter-sql`, then refresh |
| LLM backend configured (`HARNESS_GRAPH_BACKEND`) | WARN | community names silently degrade without it |
| git on PATH | WARN | no graph staleness detection |
| Any agent CLI detected | WARN | harness installs, but nobody's reading it yet |
| Existing graph / git repo / AGENTS.md state | INFO | facts, never blocking |

`install.py` runs these automatically and refuses to install on any FAIL
(`--skip-checks` overrides). Exit codes: 0 = ok, 1 = failures found.

The install writes/updates, inside the target project:

- `docs/vault/blueprints/` and `docs/vault/templates/feature-blueprint.md`
- `docs/vault/README.md`
- `.git/info/exclude` of the repository it is in (adds the project's
  `graphify-out/` once; `.gitignore` is never touched)
- `AGENTS.md` (full harness instruction block, marker-delimited)
- `CLAUDE.md` / `GEMINI.md` (3-line pointer to the AGENTS.md block, if selected)
- `.claude/settings.json` (PreToolUse hook, only with `--hooks`)
- `.mcp.json` (agent-harness MCP server registration, only with `--mcp`)

Re-running `install.py` is idempotent: content outside the
`<!-- agent-harness:start -->` / `<!-- agent-harness:end -->` markers is never
touched, and unchanged content is left alone.

## Using the query CLI directly

```bash
agent-harness-query find <term>
agent-harness-query node <id>
agent-harness-query callers <id> [depth]
agent-harness-query callees <id> [depth]
agent-harness-query impact <id>
agent-harness-query file <path-fragment>
agent-harness-query community <name-fragment>
```

From a source checkout, the equivalent is:

```bash
python harness/graph_query.py find <term>
python harness/graph_query.py node <id>
python harness/graph_query.py callers <id> [depth]
python harness/graph_query.py callees <id> [depth]
python harness/graph_query.py impact <id>
python harness/graph_query.py file <path-fragment>
python harness/graph_query.py community <name-fragment>
python harness/graph_query.py search <text>            # requires the [semantic] extra
```

By default the query CLI walks up from the current working directory looking
for `graphify-out/graph.json`. Pass `--graph PATH` to point at a specific
file instead.

**SQL tables.** When the graph covers `.sql` files, a table answers to its
name with or without schema and quotes (`orders`, `public.orders`), and
`callers` and `impact` count every SQL file the graph links to it. Tables of
one name in two schemas stay apart. A table created again in a test gives way
to the real one, and among migrations the newest file that creates it stands
for the table, also when that is a later `IF NOT EXISTS`; `find` still lists
the earlier ones. Where it is not clear which file creates a name, the graph does
not guess: its uses are one row, after every result that has a place. The graph
does not hold everything SQL says: row-level security policies are not in it,
it misses some uses inside function bodies, and it has no links from
application code to tables. Search the text as well before you change a table.

### Semantic search (`[semantic]` extra)

`search` adds a ChromaDB-backed semantic query over node text (label,
metadata summary/docstring, community name) on top of the exact/substring
matching the other subcommands do. It's an opt-in extra so the core harness
stays stdlib-only:

```bash
python -m pip install -e ".[semantic]"   # run from this checkout
python harness/graph_refresh.py <repo-root>       # builds/updates the semantic index too
python harness/graph_query.py search "sends a welcome email"
```

Notes:

- The index lives at `graphify-out/semantic-index/`, a sibling of
  `graph.json` inside the directory enroll and install exclude from git.
- `search` never builds the index implicitly. If it's missing, the error
  message points you at `graph_refresh.py`; a normal graph refresh keeps the
  semantic index in sync as a best-effort last step (it never fails the
  refresh if the index update itself fails).
- Without the extra installed, `search` fails fast with an actionable
  `python -m pip install -e ".[semantic]"` message instead of a traceback.
- Embedding uses Chroma's default local model (ONNX all-MiniLM-L6-v2) --
  fully local, no API key required. The first time it runs, Chroma downloads
  that model (~80MB) to a local cache; after that, embedding is offline.
- Output mirrors `find`: a count header plus one row per match, each row
  prefixed with a 2-decimal relevance score (higher is more relevant).

## Refreshing the graph

```bash
agent-harness-refresh <repo-root>          # fast: AST update + community re-naming
agent-harness-refresh <repo-root> --full   # full LLM re-documentation
```

From a source checkout, the equivalent is:

```bash
python harness/graph_refresh.py <repo-root>          # fast: AST update + community re-naming
python harness/graph_refresh.py <repo-root> --full   # full LLM re-documentation
```

**Automatic refresh (off by default).** The SessionStart graph check only
reports a stale, corrupt or missing graph, with the manual command, until you
switch automatic refresh on for this machine:

```bash
python harness/graph_auto.py enable     # or set AGENT_HARNESS_GRAPH_AUTO=1
python harness/graph_auto.py status     # on or off, why, and the state folder
python harness/graph_auto.py disable    # or set AGENT_HARNESS_GRAPH_AUTO=0
```

The environment variable wins over the switch file
(`~/.agent-harness/graph-auto/enabled`): `0`, `off`, `false` or `no` forces it
off, `1`, `on`, `true` or `yes` forces it on. With it off, the check does one
environment read and one file check, no more than it did before.

With it on, the graph is refreshed only in primary checkouts of repositories
enrolled on this machine (a cloned repository cannot grant itself that
consent), and only when `graphify-out/` is git-ignored (enrolment lists it in
`.git/info/exclude`), holds no file git tracks, and is not a symbolic link.
A linked git worktree never builds a graph of its own: the session is pointed
at the primary checkout's graph, and a stale or missing one is refreshed for
the primary. That graph describes the primary checkout's commit, not the
worktree's branch. Only one refresh runs on the machine at a time; if another
repository's refresh is running, the session is told and this repository is
requested again at its next session start, so a repository whose sessions only
ever start during another's long refresh keeps waiting.

A refresh starts when the graph was built at a different commit than HEAD, is
corrupt, or is missing; uncommitted edits neither trigger nor suppress it. It
starts one detached background `graphify update` and tells the session in one
line. That is an AST pass with no hosted model, but it is not always cheap: on
a large repository it can take as long as a full build (several minutes), so
it runs on half the machine's cores unless you set `GRAPHIFY_MAX_WORKERS`.
Variables whose names look like credentials (key, token, secret, password,
auth, service addresses) are removed from the worker's environment, even when
a backend is configured; the filter works on names, so a secret under an
unrelated name is still passed on. If a semantic index already exists, its
update may load or download a local embedding model. Community names from an
earlier model-backed `label` pass may revert to placeholders until the next
manual refresh.

After a refresh that failed or did not finish, the session is told and nothing
retries for that commit for an hour. After one that succeeded but left the
graph behind, the session is told once and nothing retries for that commit at
all. If the graph file is lost or damaged after a good refresh, every session is
told, and it is built again once an hour has passed since that refresh. A
request that never produced a worker is made again after a minute, and
after three in a row the session is told and it rests for an hour. In every
case you can run `python harness/graph_auto.py run <repo-root>` by hand. The
lock, state and log are kept outside your repositories, in
`~/.agent-harness/graph-auto/` (`refresh.lock`, and per repository
`<project-id>/state.json`, `<project-id>/readable.json` and
`<project-id>/refresh.log`). Inside a repository
only `graphify-out/` is written: by graphify, by the update of a semantic
index that already exists there, and by a small `harness-verified.json` when a
refresh finds nothing to change. graphify then keeps the older commit in
`graph.json`, and that file says which commit the graph was checked at.

For a new project, use the repairable one-command route instead of running
individual graphify steps yourself:

```bash
agent-harness-enroll /path/to/project
```

It initializes memory first, then attempts a local AST graph build, then
builds the local semantic index when available. A missing graphify
(`pip install "graphifyy[sql]"`) or unavailable semantic dependency makes the
command return `1` with an actionable diagnostic, but leaves memory usable.
After installing the missing dependency, rerun the exact same command; it is
idempotent.

The default graph build does not call an LLM. Opt into Graphify's more
expensive semantic extraction only after explicitly configuring a backend:

```powershell
$env:HARNESS_GRAPH_BACKEND = "openai"
$env:OPENAI_API_KEY = "<read from your secret manager>"
agent-harness-enroll C:\path\to\project --semantic-graph
```

On macOS/Linux, export the same two variables in the shell before running the
enrollment command.

### Large-project operating mode

The graph is an infrastructure index, not text sent wholesale to an agent.
Agents query a bounded neighborhood (`find`, `node`, `impact`, or `file`), and
memory packets annotate only remembered symbols that resolve unambiguously.
This keeps prompt growth bounded as a repository grows.

For a very large repository, build the graph once outside an interactive
session, keep the startup packet at 1.5–2k characters, and turn off startup
graph annotation while retaining on-demand MCP queries:

```powershell
setx AGENT_HARNESS_HOOK_GRAPH 0
agent-harness-enroll C:\path\to\large-project
agent-harness-memory context --project C:\path\to\large-project --max-chars 2000
```

Measure graph-build duration, graph size, context length, and task completion
quality before increasing budgets or adding a hosted retrieval system. The
local semantic index ranks remembered facts; it is not a source-code dump or
a replacement for structural graph queries.

Backend resolution: `--backend` flag, then `HARNESS_GRAPH_BACKEND` env var,
then `"auto"`. With `"auto"` no model is ever called: a provider key that happens
to be in your environment (for example `OPENAI_API_KEY` exported for another tool)
does not select a backend. API keys are read from the environment; if a backend's key
isn't set, `graph_refresh.py` will look for `~/.agent-harness/config.json`:

```json
{
  "key_command": "op read op://vault/nvidia/api_key",
  "key_env": "NVIDIA_API_KEY"
}
```

The command's stdout is sourced into the named env var for the duration of
the refresh. The key value is never printed or logged.

## MCP server (optional)

The same 7 query-CLI commands are also available as typed MCP tools over
stdio, so Claude Code (and, with manual setup, other MCP-capable clients)
can call them directly instead of shelling out.

```bash
pip install -e .                              # the server needs no extra packages
python install.py /path/to/your/project --mcp # registers .mcp.json (Claude Code)
```

`--mcp` writes/merges a top-level `.mcp.json` in the target project (Claude
Code's project-scoped MCP server config -- **not** `.claude/settings.json`,
which stays hooks/permissions only) with an `"agent-harness"` entry that runs
`python -m harness.mcp_server`. It is idempotent (unchanged/created/updated,
same as `--hooks`) and refuses to overwrite an existing `"agent-harness"`
entry that doesn't match, or a `.mcp.json` that isn't valid JSON. It does
**not** set `enableAllProjectMcpServers` -- Claude Code will still prompt to
approve the project's MCP servers on first use.

For user-scope setup across Claude, Codex, and Antigravity, prefer
`agent-harness-setup`; it uses each client's configuration surface rather
than copying Claude's `.mcp.json` format into another client.

Run the server directly with the console script or as a module:

```bash
agent-harness-mcp [--graph PATH]
python -m harness.mcp_server [--graph PATH]
```

Without `--graph`, the server does the same repo-bound discovery as the CLI
(walks up from the working directory to `graphify-out/graph.json`, bounded
to the nearest `.git` repo root).

The 7 tools, each a thin wrapper over `harness/graph_query.py`'s CLI
commands and capped at the same `MAX_ROWS` the CLI already enforces:

| Tool | Maps to CLI command |
|---|---|
| `graph_find` | `find` |
| `graph_node` | `node` |
| `graph_callers` | `callers` |
| `graph_callees` | `callees` |
| `graph_impact` | `impact` |
| `graph_file` | `file` |
| `graph_community` | `community` |

**Codex / Antigravity**: use `agent-harness-setup`, not the project-local
`.mcp.json`. Codex is registered with its own `codex mcp add` command.
Antigravity receives a standards-shaped `mcp_config.json` inside its global
plugin together with the guarded context hook. Gemini CLI is not configured
by this release; use `GEMINI.md` / `AGENTS.md` as its portable fallback.

## MCP gate: heavy servers on demand (optional)

Every agent session starts its own copy of every MCP server registered for
it, and keeps it running whether or not a tool is ever called. With many
sessions open, browser and file-system servers (and their `npx` wrappers)
hold gigabytes of RAM while idle. `agent-harness-gate` is one small stdio MCP
server that stands in for them. It needs the `mcp` SDK, which the `[mcp]` extra
installs; the harness's own server does not.

- **asleep by default** -- tools are advertised from a cached manifest, so
  listing them starts nothing;
- **wakes on first use** -- the first call to `<server>__<tool>` starts that
  server and forwards the call unchanged;
- **back to sleep when idle** -- after `idle_timeout_seconds` without a call
  the server's process tree is stopped; the next call starts it again;
- **manual control** -- `gate_status`, `gate_open`, and `gate_close` tools.

Move a server out of the agent's own MCP config and into
`~/.agent-harness/gate.json` (or the file named by
`AGENT_HARNESS_GATE_CONFIG`). Entries use the same `command`/`args`/`env`
an agent config holds:

```json
{
  "idle_timeout_seconds": 600,
  "servers": {
    "playwright": {
      "command": "npx",
      "args": ["@playwright/mcp@latest"],
      "description": "browser automation",
      "idle_timeout_seconds": 300
    }
  }
}
```

Server names are lowercase words joined by single hyphens. Capture each
server's tool list once, then register the gate with your clients in place
of the servers it now fronts:

```bash
agent-harness-gate warm              # wake each server once, cache its tools
agent-harness-gate status            # what is configured and cached
claude mcp add --scope user gate -- agent-harness-gate serve
codex mcp add gate -- agent-harness-gate serve
```

A server with no cached manifest is still reachable: `gate_open` wakes it,
caches its tools, and the gate sends `tools/list_changed` so the client
re-lists. The gate is still one process per session, but it replaces every
server it fronts with a single lightweight Python process until a tool is
actually used.

### Memory pressure, accounting, and cleanup

The keep-warm time follows the machine. Without an `idle_timeout_seconds`
(per server or top level), the default comes from total RAM: 300 s on a
16 GB machine, 600 s on 32 GB, 900 s above that. Explicit config always
wins. The gate checks free RAM each time its reaper runs:

| Total RAM | low watermark (free) | critical watermark (free) | default idle |
|---|---|---|---|
| up to 16 GB | 3 GB | 1.5 GB | 300 s |
| up to 32 GB | 5 GB | 2.5 GB | 600 s |
| more | 8 GB | 4 GB | 900 s |

Below the low watermark, servers are kept warm for at most
`min_idle_seconds` (default 60). Below the critical watermark, every server
with no call in flight is stopped at once. Override the watermarks with
`low_watermark_mb` and `critical_watermark_mb`. Unknown top-level keys are
rejected, the same way unknown server keys are.

Every wake, call, and stop is recorded in
`~/.agent-harness/telemetry/gate-YYYYMM.jsonl`, together with the downstream
process tree's memory. Set `"accounting": false` to turn that off. Every stop
is verified: the gate waits up to 3 s for each process in the tree to exit,
then terminates any survivor. It only terminates a process whose PID *and*
creation time match what it recorded, so a reused PID is never killed. Any
process still running after that is reported as leaked.

The gate records what it has running in `~/.agent-harness/gate-state/`. A
gate that starts after another one crashed terminates that gate's leftover
processes, again only by exact identity.

```bash
agent-harness-gate report            # last 7 days: wakes, calls, MB-hours, advice
agent-harness-gate report --days 30 --json
```

The report suggests removing unused servers, raising the idle timeout of
servers that are woken again soon after they stop, and pinning `npx` packages
that start slowly. It also flags servers that leak processes and servers that
are mostly stopped for memory pressure. `gate_status` shows the memory tier,
the pressure level, free MB, and, for each server, its effective idle time and
tree MB.

### What each agent session holds

`agent-harness-footprint` lists every running agent session (`claude`, `codex`,
`agy`) with the memory it holds, split by role: the client itself, the harness
server, the gate (with the servers it started), other MCP servers, and other
child processes. An MCP server is recognised by the name of its package or
script; one without `mcp` in that name counts as other. The command works
without the gate.

An agent started by another session gets its own row once it runs MCP servers;
until then it counts as `other` in the outer session. Codex services that wait
for work from an app, such as `codex app-server`, are listed only while they run
MCP servers. Sample output, made-up numbers:

```
client       pid   client  harness     gate  servers    other    total  (private MB)
claude      4120      390       80       45      160       25      700
codex       5288       75        0        0        0        2       77
free commit 3.2 GB, headroom 14.6 GB
```

Headroom is the memory that can still be allocated. On Windows it is free commit
plus what each page file may still grow, limited by free disk space. It is
`unknown` if Windows does not report the page file maximum. On Linux it is
`MemAvailable` plus `SwapFree`. On macOS it is unknown, the sizes are resident
memory, not private memory, and a run is slower, because each reading starts
`ps`.

When a Claude Code session starts with headroom below the low watermark for the
machine's RAM (3 GB on a 16 GB machine, see the table above), the SessionStart
hook adds one line to its context: the headroom, how many agent sessions are
open, and this command. It asks the agent to tell you. The line appears in every
project, enrolled or not, but never where headroom is unknown.

Command lines are read to decide the roles. They are never printed or stored,
because they can hold tokens. `--json` prints the same data.

## The blueprint gate

This is an **advisory convention**, not a technical control -- nothing in
the harness prevents an agent from writing code before a blueprint is
approved; the gate only works if the agent chooses to honor it. Before
feature-scale work (3+ files, migrations, cross-module changes), an agent
should:

1. Copy `docs/vault/templates/feature-blueprint.md` into
   `docs/vault/blueprints/<date>-<slug>.md` and fill it out, using
   `graph_query.py impact <id>` to populate Impacted Files / Blast Radius.
2. Stop and wait. A human reviews the blueprint (in Obsidian, or any Markdown
   editor) and sets its `Status:` field to `Approved`.
3. The agent re-reads the blueprint before executing -- never trusts a stale
   in-context copy -- and checks off steps as they land.

## Per-agent support matrix

| Agent | Reads `AGENTS.md`? | Adapter | MCP tools |
|---|---|---|---|
| Claude Code | Yes | `CLAUDE.md` pointer plus SessionStart / PreToolUse hooks | Yes |
| Codex CLI | Yes | Native `AGENTS.md` plus on-demand MCP | Yes |
| Antigravity CLI | Yes through project rules/instructions | First-invocation plugin hook plus MCP | Yes |
| Gemini CLI | Varies by version | `GEMINI.md` pointer | Manual only |

`AGENTS.md` is written unconditionally -- it is the common-denominator file
most agent runtimes already read. `CLAUDE.md` and `GEMINI.md` only get the
short pointer so the harness content lives in one place.

## Requirements

- Python 3.11+
- Standard library only for `harness/` and `install.py`
- Install from a clone, or straight from git, for example
  `pipx install "agent-harness-kit[mcp,graph,semantic] @ git+https://github.com/montjeffrey/agent-harness.git"`.
  Do not `pip`/`pipx install` the names `agent-harness` or `agent-harness-kit`
  from PyPI: both belong to unrelated projects (see the note in the Quickstart)
- `pytest` for running the test suite (`pip install pytest`, or
  `pip install -e ".[dev]"`)
- [graphify](https://pypi.org/project/graphifyy/), available as
  `python -m graphify ...`, if you want to build/refresh graphs. The `[graph]`
  extra installs it with its SQL parser; by hand that is
  `pip install "graphifyy[sql]"`
- `chromadb>=0.5` (`python -m pip install -e ".[semantic]"` from this checkout) only if you want
  the `search` subcommand -- everything else works without it

## Tests

```bash
python -m pytest tests/ -q
```

## Telemetry

An entirely local usage log for Claude Code, Codex CLI, and Gemini CLI /
Antigravity session history. It never opens a network socket. Events are
appended as JSONL to `~/.agent-harness/telemetry/events-YYYYMM.jsonl`
(month-sharded, never auto-deleted in this phase).

`collect` runs when you invoke it, and the Claude Code SessionStart hook
also starts it in the background at most once a day (detached, so session
start does not wait for it). Set `AGENT_HARNESS_TELEMETRY_AUTO=0` to turn
the daily run off. Once `machine --export-to DIR` names a synced folder,
that same daily run exports there after it collects (see below), so no
machine needs anyone to remember `export`.

| Field | Type | Notes |
|---|---|---|
| `schema` | int | `2` for new records; `1` records are still read |
| `ts` | string | ISO 8601 UTC, `Z` suffix |
| `agent` | string | `claude-code` \| `codex` \| `gemini` |
| `event` | string | `session_start` \| `session_end` \| `usage` \| `rate_limit` \| `collector_error` |
| `project` | string \| null | optional |
| `session_id` | string \| null | optional |
| `input_tokens` / `output_tokens` | int | optional, omitted (not `0`) when unknown |
| `cost_usd` | float | optional, only when the source reports it directly -- no price-estimation table |
| `model` | string | optional |
| `limit_remaining` / `limit_kind` | int/float / string | optional pair (`requests`\|`tokens`\|`percent`); `limit_kind` required whenever `limit_remaining` is present |
| `source` | string | optional, local file path |
| `machine` | string | schema 2: random id from `~/.agent-harness/machine.json`, never the hostname |
| `cache_write_tokens` / `cache_read_tokens` | int | schema 2: the cached parts *of* `input_tokens`, which keeps its schema-1 meaning (all input) |
| `tool_calls` / `harness_tool_calls` | int | schema 2: tool_use blocks in the response, and the `mcp__agent-harness__*` subset |
| `harness_tools` | object | schema 2: that subset by short name, e.g. `{"memory_remember": 1}` |
| `subagent` | bool | schema 2: `true` on a subagent turn, absent otherwise |

```bash
python harness/telemetry.py collect [--agent claude-code|codex|gemini] [--quiet] [--then-export]
python harness/telemetry.py tail [-n N] [--agent AGENT] [--project P]
python harness/telemetry.py aggregate [--by agent|project] [--since ISO8601]
python harness/telemetry.py export --to DIR
python harness/telemetry.py baseline [--from DIR] [--days N] [--min-turns 3] [--by machine|project|month] [--json OUT]
python harness/telemetry.py machine [--label TEXT] [--export-to DIR] [--show-salt] [--set-salt HEX|-]
```

`baseline` rolls usage up per session and reports the efficiency KPIs
K1-K6 (context per turn, top-20 token share, harness retrieval use,
retrieval-to-remember ratio, first-turn context, cache-hit ratio). See
[the usage baseline](docs/benchmarks/2026-10-14-usage-baseline.md) for what
they mean and the targets. To compare machines, point `export --to` at the
same synced folder (OneDrive, Dropbox) on each one, then run
`baseline --from` on that folder. The export drops local file paths and
replaces each project path with a keyed hash (HMAC-SHA256) of its git remote
(or of its directory name). The key is a secret salt of 32 random bytes in
`~/.agent-harness/project-key-salt`, made on first use (owner-only on POSIX)
and never written into an export, so someone who can read the synced folder
cannot confirm a guessed project name by hashing it. For the same repository
to get the same key on every machine, copy the salt once from your first
machine to each of the others:

```bash
agent-harness-telemetry machine --show-salt    # on the first machine: the only command that prints it
agent-harness-telemetry machine --set-salt -   # on each other machine; paste it, then Enter
```

`--set-salt -` reads the salt from stdin so it stays out of shell history: at
a terminal it prompts with the input hidden, and it also accepts a pipe. A
terminal that Python does not see as one (Git Bash without `winpty`, for
example) gets no prompt and shows what you paste.
`--set-salt HEX` also works but prints a warning, because the value then sits
in shell history and the process list. A salt is exactly 64 hex characters and
not one repeated byte. Use the value `--show-salt` printed and do not invent
one: a salt someone can guess protects nothing. Treat it like a password and
keep it out of the synced folder. A machine without the shared salt makes its
own, and its projects then get keys that do not group with the other
machines'.

If the salt file is missing on first use, it is created. A salt that goes
missing after it was made or set on this machine is not re-created: every
command that needs it, `baseline` included, stops and says to restore
it with `--set-salt -`, or which two files to delete if you accept new keys
(the marker `~/.agent-harness/project-key-salt.made` and the key cache
`~/.agent-harness/telemetry/project_keys.json`). When the marker or the cache
cannot be opened at that moment, the command stops as well and asks you to
run it again rather than delete anything. If the file is empty,
damaged, unreadable or locked, or cannot be written, commands stop with a
one-line error instead of making a new one, because a new salt would silently
re-key every project. Run `--set-salt -` to repair a damaged one.

Upgrading from unsalted keys. Upgrade every machine that shares the folder
together: an older version does not understand the new `git2:` and `dir2:`
keys, and this version reads an older machine's `git:` and `dir:` keys as "no
project". Unsalted keys are dropped (written as null) rather than copied into
a new export, and the next export on each upgraded machine rewrites that
machine's own month files from its local store. Three things are left to you:

- **Purge the old versions.** Empty the synced folder's version history and
  the provider's recycle bin. An old file and its rewritten copy hold the same
  records (same session id and time), so anyone who can read both can pair
  each new salted key with its old unsalted one, and an unsalted key can be
  confirmed by hashing a guessed project name. Until the old versions are
  gone, the salt does not protect projects exported before the upgrade.
- **Delete folders no machine will rewrite.** The folder of a retired or
  reinstalled machine, or of one not upgraded yet, keeps its unsalted keys in
  the live folder.
- **Expect one split.** A project whose checkout was deleted before the
  upgrade loses its remote-based key, because the old cache held only the
  hash. It is exported under its directory name from then on, so it can show
  as a separate project from the same repository on another machine.

To keep that folder current without running `export` by hand, set it once
per machine:

```bash
agent-harness-telemetry machine --label laptop --export-to "$HOME/OneDrive/agent-harness-telemetry"
```

The target is stored, as an absolute path, in `~/.agent-harness/machine.json`
next to the machine id and label: it is a fact about this machine (each
machine's synced folder sits at its own path), and the export's own
`machine.json` card carries only the id and label, so the path never leaves
the machine. From then on the daily background run is
`collect --quiet --then-export`: it collects, then, still holding the collect
lock, rewrites `DIR/<machine>/events-YYYYMM.jsonl`. It stays silent; if the
folder is missing or unwritable, the error is kept in
`~/.agent-harness/telemetry/.auto_export.json`, and `machine` (with no
arguments) shows the target and the last export or failure.
`machine --export-to ""` turns the automatic export off.

Collectors are best-effort: a missing or unrecognized log format degrades
to zero events (or a single `collector_error` record) rather than crashing
`collect`. See `harness/collectors/*.py` for what each collector actually
reads on-disk (module docstrings document exact discovery findings).

## Memory

A portable, local-first project memory: short-term working context plus
durable knowledge, in ordinary Markdown and JSONL. Nothing here calls an AI
model or opens a network socket, and capture stays a decision rather than a
side effect -- every entry is something you, or an agent acting on the
protocol installed into your user-scope rules, chose to record. Curation is
the narrow automatic exception: a hook or context request can promote an
ingested document pointer only after its source file still matches the digest
recorded at ingestion; it cannot promote an agent conclusion.

Two things do run on their own once configured. `agent-harness-setup
--workspace <dir>` creates a memory store for any project under `<dir>` on
first sight, so a new repository is enrolled without being asked; and that
same setup installs the memory protocol into `~/.claude/CLAUDE.md`, which is
what tells an agent to retrieve before planning and to record what a later
session would otherwise rediscover. Without `--workspace` a project never
gets a store, the SessionStart hook adds no memory, and every packet comes
back empty -- the usual reason this harness looks like it is doing nothing.
Everything an agent records is still `proposed` until a human accepts it.

```bash
agent-harness-setup --agents claude --workspace ~/code   # enable automation
agent-harness-memory init [PATH]
agent-harness-memory remember --type decision --summary "Chose X over Y."
agent-harness-memory status
agent-harness-memory curate                    # deterministic review pipeline

agent-harness-memory review list                  # what is awaiting review
agent-harness-memory review accept mem-2026-08-07-001
agent-harness-memory review resolve mem-2026-08-07-002 --commit a5f6f70
agent-harness-memory review supersede mem-2026-08-07-001 --summary "Chose Z."

agent-harness-memory context                      # budgeted packet, Markdown
agent-harness-memory context --json --query "rate limiting"
agent-harness-memory index                        # build the semantic index
agent-harness-memory compact                      # archive closed work
agent-harness-memory eval                         # score retrieval on a case set
agent-harness-memory eval --strategy deterministic --strategy semantic --save

# Source-checkout/module fallback
python -m harness.memory init
```

Project storage is created beside the code, on this machine only. It is kept
out of git through `.git/info/exclude` and never appears in anyone's status,
diff, or commit (ADR 0004):

```text
.agent-harness/
  scope.md                  purpose, boundaries, exclusions, acceptance criteria
  memory/active.md          bounded working context
  memory/durable.md         stable project knowledge
  memory/inbox.jsonl        proposed entries awaiting review
  memory/archive/           immutable weekly records
```

Machine-scope memory (`~/.agent-harness/memory/`) holds the project registry
and reusable cross-project knowledge. It is local and is never committed into
a project. The registry, not git, is what links projects to each other; a
second machine starts with blank memory for both scopes.

### Parallel task workspaces

For a user-authorized implementation task, start it before editing. This
records a unique chat/session owner, exact repository-relative path claims,
the immutable base SHA, a branch, and a private plan outside the repository.
It refuses active path overlap. When another task is active, the primary
checkout is dirty, or switching it could replace a file that Git does not
track, such as an ignored `.env`, it creates an external worktree
automatically; otherwise it switches a clean primary checkout to the task
branch.

```bash
agent-harness-work list
agent-harness-work start --summary "Add rate-limit headers" --session codex-<chat-id> \
  --path src/api/headers.py --path tests/test_headers.py
agent-harness-work diff work-YYYYMMDD-XXXXXXXX
agent-harness-work finish work-YYYYMMDD-XXXXXXXX --session codex-<chat-id>
```

Plans, task state and external worktrees live under
`~/.agent-harness/work/<repository-id>/`, and so does what the session
hand-off keeps: a list of the commits made in this clone (author, mail address
and subject), and for each session what it started from and which files came
from elsewhere. The project `.gitignore` is never modified. Finishing releases
path claims but deliberately does not rebase, merge, delete branches, or
delete worktrees. Use the matching MCP tools (`work_start`, `work_status`,
`work_diff`, `work_finish`) when the client has the harness server registered.

In Claude Code a hook holds other sessions to these claims: it refuses an
edit, or a shell command, that would change a claimed path or remove the
checkout its task works in. In a checkout that two sessions share it also
refuses a Git command that would drop or put away changes to a claimed path
that are not committed, and a command that changes files from a list it works
out as it runs, when a claimed file could be on that list. A list taken from a
claimed folder is refused also when the owner works in another worktree. The
hook goes by what the command line says and by the programs it knows, so what a
script or another program writes on its own is not seen; a worktree per task
covers that.

#### Task packets

A planner can split a large change into packets and write them as one JSON
plan file. `packet check` verifies the plan without a model, the graph or
memory: every packet is complete, dependencies exist and do not cycle, no two
independent packets claim overlapping paths (letter case and Unicode spelling
ignored), and the paths agree with the files at the plan's base commit: an
edited path is a file there, a created one is new, and none goes through a
symbolic link or into `.git`. It also prints which
packets may run in parallel (waves). `packet show` renders one packet as the
short Markdown document an executor works from.

```bash
agent-harness-work packet new rate-limit-headers --title "Rate-limit headers"
agent-harness-work packet check rate-limit-headers   # exit 0 ready, 1 problems, 2 unreadable
agent-harness-work packet show rate-limit-headers    # packets and waves
agent-harness-work packet show rate-limit-headers p1-header-helper
```

`new` writes an unfinished skeleton (so `check` fails on it until it is filled
in) and never overwrites an existing plan. The plan lives at
`~/.agent-harness/work/<repository-id>/plans/<plan-id>/plan.json`, outside the
repository; the planner owns the file and the harness only reads it. Pass
`--file PATH` to `check` or `show` to use a plan that is not stored yet.

A plan is `{"schema": 1, "id", "title", "base", "packets": [...]}` with `base`
a full commit sha. A packet has `id`, `title`, `goal`, `checks`
(`{"command": [...], "expect"}`), `acceptance`, at least one path in `edit`
(`{"path", "symbol"?}`) or `create`, and either `red_test` (`path`, `names`,
`command`, `expect`) or `no_red_test` with a one-line reason; `depends_on`,
`read` (`{"path", "lines"?, "why"?}`) and `out_of_scope` are optional.
Unknown keys are errors. Commands are lists of strings, not shell lines, and
nothing here runs them; write them to be started from the top of the checkout,
with exit code 0 as success. `expect` is for the reader.
A rendered packet is limited to 6,000 characters: `read` entries are dropped
from the end first and the count is printed; a packet too large without them
must be split. A plan holds at most 200 packets.

| Entry field | Notes |
|---|---|
| `id` | `mem-YYYY-MM-DD-NNN`, unique per store |
| `type` | `decision` \| `discovery` \| `task` \| `blocker` \| `lesson` \| `relationship` |
| `status` | `proposed` \| `accepted` \| `rejected` \| `superseded` \| `resolved` |
| `confidence` | `confirmed` \| `inferred` |
| `source` | `{commit, file, project, manual}` |

Two trust rules are enforced in the store, so every writer inherits them: an
**inferred** entry cannot be recorded as accepted (review is what promotes
it), and an **accepted** entry needs real evidence -- a commit, a file, or an
explicit `--manual` attestation. The project id attached to every entry is
attribution, not evidence, and does not satisfy that rule. The one exception
is the curation described below: it can accept an inferred entry, which is
then marked `source.auto`, stays `inferred` and is shown with a label.
Anything that looks like a credential is rejected before it can reach an
inbox.

Routine review is automated: SessionStart and `memory_context` run the same
deterministic curation pass. It accepts only unchanged document pointers with
a matching source digest and rejects exact duplicates: a repeat of an earlier
proposal, and an agent's note that repeats an accepted entry. An accepted
pointer stays `inferred` and is shown as `(document text, unreviewed)`: the
digest proves the document says it, not that it is right. `review accept`
removes the label. A Purpose copied from the README carries the same kind of
label until you delete the `Seeded from README.md` line in `scope.md`. Use
`agent-harness-memory curate` or MCP `memory_curate` to inspect the bounded
exception queue; that is the only memory review that needs human judgment.

### Approving work in-session

You do not have to open a file to approve a plan. An agent presents it in
chat; you agree (or object) in chat; the agent calls `memory_confirm`, which
records the plan as a `proposed` `decision` plus one tracked `task` per step
— and stores **your actual words** as `source.confirmation`. An agent can
never mint accepted memory, so you make the plan authoritative with
`agent-harness-memory review accept <id>`, and that quote is what you read to
decide. The tasks count as open work straight away.

```bash
agent-harness-memory review list         # what an agent proposed on its own
```

Tasks are closed with evidence (`memory_task_done`, or `review resolve`),
never silently. `memory_tasks` lists open work in priority order along with
**bottlenecks** — topics that work keeps piling up on, scored by how many
items are open, how many are blocking, and how long they have sat. Those
surface automatically in the context packet's *Priorities and bottlenecks*
section, so the next session opens already knowing what keeps stalling.

An agent that called `memory_confirm` without you having agreed leaves only a
proposal, not an accepted fact. `review accept`, `remember --accept` and
`triage apply` with accept/supersede decisions refuse to run without an
interactive terminal; pass `--i-am-human` from a script you run yourself.
This stops accidental and injection-driven promotion. It cannot stop an agent
with shell access from editing the JSONL directly.

`review` remains the path from `proposed` to `accepted` for anything an
agent recorded on its own initiative via `memory_remember`. Accepting stamps
`confidence: confirmed` and, with no commit or file supplied, records
`source.manual` as your attestation. `supersede` never rewrites an accepted
entry: the original is kept with a `superseded_by` pointer and a replacement
is appended, so what was believed and when survives. Writes splice one line
and replace the file atomically, carrying any unparseable line across
untouched.

### Context packets and selection

`context` emits one budget-bounded packet -- the same contract for every
agent -- in Markdown or JSON:

| Section | Contents |
|---|---|
| `scope` | purpose, boundaries, exclusions, acceptance criteria |
| `active` | current phase, plus unresolved tasks and blockers |
| `project_durable` | live project-scope entries, relevance-ranked |
| `machine_durable` | live machine-scope entries |
| `relationships` | accepted cross-project links |
| warnings | staleness, unreviewed proposals, untouched scope |

Each section has its own character budget and the packet has a hard ceiling
(`--max-chars`, default 8000). Entries are included whole or omitted whole
with a reported count -- a record is never cut in half, because a truncated
record reads to a model as a complete one. `--query` sets what to select for
and defaults to the active objective in `scope.md`; `--id` pins specific
entries to the front of their section.

**Selection is ChromaDB-backed by default.** `--strategy auto` (the CLI
default) uses semantic ranking whenever `chromadb` is installed *and* an index
exists, and otherwise falls back to deterministic tag/keyword/recency ranking
with a note printed on the packet, so a fallback is never silent. Pass
`--strategy semantic` to make an unavailable index a hard error (exit 1)
rather than a fallback, and `--strategy deterministic` to force the baseline
-- that pairing is what makes the two comparable on your own models.

`--strategy adaptive` adds a cheap gate in front of `auto`, and is what the
SessionStart hook and the MCP server use. Before importing chromadb at all, it
asks whether semantic ranking could change *this* packet: it cannot when there
is no active objective to rank against (the semantic selector is defined to
return deterministic order without a query), and effectively cannot when the
store is small enough that every section already fits its budget. Either way
it declines, costs nothing, and says so on the packet. A project with a real
objective and a real store gets semantic ranking without opting in.
`AGENT_HARNESS_ADAPTIVE_MIN_ENTRIES` moves the size threshold;
`AGENT_HARNESS_HOOK_STRATEGY` overrides the hook's choice entirely.
The MCP server loads chromadb on the first call that passes this check and
finds an index (the project's or the shared machine one), not at start-up, and
frees the embedding model when the call is done.

```bash
python -m pip install -e ".[semantic]"   # run from this checkout
agent-harness-memory index
```

The index is built only by that explicit command, never by `context`:
Chroma's first embedding call downloads an ~80MB local model, and the agent
hot path must stay free of network access. (Running `index` first is what
makes that true in practice -- it warms the model cache, so the later
`context` query embedding is purely local.) It lives machine-side under
`~/.agent-harness/memory/index/<project-id>/` rather than in the repo, since
project memory is committed and a binary index should not be. Embedding is
local (all-MiniLM-L6-v2, ONNX) -- no API key, and summaries never leave the
machine. Without the extra, everything above still works deterministically.

### Blast radius: memory joined to the code graph

Memory answers *what we decided*. The code graph answers *what calls this*.
On their own those are two unrelated replies to the same question. `context`
joins them: an entry that names a symbol the graph knows gets that symbol's
blast radius attached to it.

```text
- `mem-2026-08-10-002` [decision] Context packets are assembled by build_packet;
  a new section has to be added to SECTION_ORDER as well.
    graph: `build_packet` -- 4 dependents in 3 files
    (harness/mcp_server.py, harness/memory.py, hooks/claude/memory_context_hook.py)
```

The count is the same transitive closure `graph_query.py impact` reports, from
the same traversal, so the packet and the query CLI can never disagree. Files
are listed nearest-first -- fewest hops to a dependent -- so the direct call
sites are the ones that make the line and the transitive tail collapses into
`+N more`.

Resolution is deliberately conservative, because a wrong blast radius is worse
than none:

- A name is looked up only if it is **symbol-shaped**: backticked,
  `snake_case`, `camelCase`, `call()`, or a filename. Ordinary prose is never
  matched, so an entry mentioning "the auth flow" does not light up every node
  labelled `auth`.
- It must resolve to **exactly one** node. An ambiguous label -- `page.tsx` is
  shared by dozens of nodes in any sizeable Next.js app -- is dropped, never
  guessed at.
- Backticks override the shape rule: writing `` `auth` `` is an explicit
  statement that you meant the symbol.

Annotation is on by default and degrades to silence: a project with no graph
gets exactly the packet it got before this existed, with no error and no note.
An unreadable graph, or one git reports as stale or dirty, says so as a packet
note rather than being quietly trusted. `--no-graph` turns the join off;
`--graph PATH` points at a specific `graph.json` instead of discovering one.
In the SessionStart hook the same join runs unless
`AGENT_HARNESS_HOOK_GRAPH=0`. **It is not free:** on a 6,300-node graph it
adds roughly a second to session start (~2.1s with it, ~1.0s without), almost
all of it importing the module and parsing `graph.json`. Annotation itself is
under a millisecond, because blast radii are memoized per symbol. Cost scales
with graph size, so a smaller project pays far less; there is no model, no
`chromadb`, and no network in that path. If you want the packet without the
wait, set the variable -- the CLI and MCP tools still do the join on demand.

The hook deliberately skips the git freshness check that the CLI and MCP
paths run. Those are two `git` calls, ~880ms on a large repo on network-backed
storage -- more than everything else in the hook combined -- and they buy
nothing here, because `graph_check.py` runs as a SessionStart hook alongside
this one and already reports a stale or dirty graph.

### Compaction: keeping retrieval fresh

Every other memory command adds. `remember` appends, `review` transitions a
status, `index` mirrors whatever is there -- so an inbox in long-term use grows
without bound, and a growing inbox degrades the very thing memory is for: the
selector ranks over more candidates, the context packet spends its budget on
settled work, and the semantic index carries entries nobody needs again.

```bash
agent-harness-memory compact
```

Compaction is the only operation that removes entries, so its rules are narrow:

- **Only closed work leaves.** Entries in a `rejected`, `superseded`, or
  `resolved` status, plus duplicate *proposals* (same type, scope, and summary
  after normalizing case, spacing, and punctuation). An unreviewed proposal is
  never discarded -- that decision belongs to a human. Accepted entries are
  never deduplicated either, because two similar ones may cite different
  commits, and collapsing them would destroy the audit trail.
- **Everything removed is archived first**, into
  `.agent-harness/memory/archive/YYYY-Www.md`. The file is appended to, never
  replaced, so a second run in the same ISO week cannot erase the first.
- **Promotion is a copy, not a move.** Decisions, discoveries, and lessons
  that a person accepted are written into `durable.md` for human and Git review
  but *stay* in the inbox, because retrieval reads durable knowledge out of it.
  Moving them would delete them from the context packet and the index.
  Promotion is idempotent by entry id.
- **`active.md` is rewritten** with open work and recent decisions, bounded by
  entry and character budgets. Omission is unit-atomic and counted, matching
  the context packet's own rule. The two budgets are deliberately independent
  -- compaction's is the larger -- because the packet re-splits the file one
  entry per unit when it reads it back. A file that overruns the packet's
  smaller allowance loses its last few entries, never the whole section.
- **The inbox is spliced last** -- archive, then durable, then active, then
  inbox. The inbox is the store of record and everything else derives from it,
  so a crash partway through loses only derived work the next run redoes.
  Lines this schema version cannot parse are carried across untouched.

A project-scoped lockfile stops two compactions running at once; a stale or
corrupt lock is broken rather than wedging the command forever.

Because removals only reach ChromaDB when the index is rebuilt, compaction
tells you when to do it:

```text
entries were removed -- the semantic index still serves them.
run `agent-harness-memory index` to drop them from retrieval.
```

`compact` is **project scope only.** The machine inbox that
`remember --scope machine` feeds has no compaction pass yet, so that half of
the store still grows without bound. It needs its own rules rather than these
pointed at another directory -- machine memory has no repository to be
reviewed in and no per-project week to archive against.

#### Nothing runs `compact` for you

Compaction is explicit: no hook and no scheduler invokes it, because removing
entries from the store of record without a human in the loop would mean
discovering the removal by reading an archive rather than by deciding. What
the context packet does instead is tell you when running it would be worth
something:

```text
[memory] 12 closed, 3 duplicate proposals -- run `agent-harness-memory compact`
[memory] 6 proposals unreviewed, oldest 23d -- run `agent-harness-memory review`
```

Both lines are derived from the entries themselves -- the first counts exactly
what a compaction pass would remove, the second what nobody has looked at --
so a clean store prints neither. That silence is the point: a nudge that fires
on a store with nothing to clear teaches you to ignore it.

They stay two sentences because they ask for different things, and only one is
mechanical. Compaction cannot remove a proposal, so a merged line reading
"6 entries, run compact" would send you to a command that clears nothing. For
the same reason machine pressure only ever produces the review line, and names
the scope the flag does not default to:

```text
[memory] 6 machine proposals unreviewed, oldest 23d -- run `agent-harness-memory review --scope machine`
```

Also not yet included: scope-drift detection, cross-project relationship
proposals, contradiction detection, and the optional AI summarization pass.
Task and blocker state needs no reconciliation here -- `review` and the task
tools already enforce those transitions at write time.

Exit codes: `0` success, `1` nothing to do (e.g. `status` before `init`),
`2` input rejected.

## Security model

The only command this toolkit executes from *your* configuration is the
`key_command` you write into your own `~/.agent-harness/config.json` -- it is
run as your user, its output is exported into the named env var for the
duration of a graph refresh, and it is never printed or logged. Beyond that it
runs `git` (local operations only), `python -m graphify` for graph builds,
`codex mcp add` during `agent-harness-setup`, and, once a day, a detached local
telemetry collector. Nothing else reads credentials, and no telemetry leaves your machine on its own -- the
telemetry store above is written, read, and aggregated entirely locally,
and `export` writes only to a directory you name.

The optional `[semantic]` extra follows the same rule: it uses ChromaDB's
default **local** embedding model (ONNX all-MiniLM-L6-v2), so node text
(labels, metadata summaries/docstrings, community names) is embedded and
indexed entirely on your machine -- no API key, no per-query network call,
nothing sent anywhere. The only network activity is a one-time ~80MB
download of the local model itself the first time Chroma needs it, cached
locally afterward. `harness/graph_index.py`, `harness/memory_index.py`, and
`harness/embedding.py` never import `chromadb` at module scope, so the core
package -- and every other subcommand -- keeps working with zero dependencies
even if the extra is never installed.

## License

[MIT](LICENSE)
