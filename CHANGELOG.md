# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

**Release policy**: the version is single-sourced in `pyproject.toml`'s
`[project].version` -- there is no second place a version number lives. A
release is exactly one commit that (a) bumps that version and (b) finalizes
this file's `[Unreleased]` section into a new dated `[X.Y.Z]` section,
followed by an annotated git tag `vX.Y.Z` on that commit. The tag is the
human's release act, never an agent's. The `release.yml` GitHub Actions
workflow enforces tag/version equality at build time (it reads
`[project].version` from `pyproject.toml` via `tomllib` and exits 1 if the
pushed tag `vX.Y.Z` doesn't match) before anything is published.

## [Unreleased]

### Added

- The claim guard covers `Bash`, `PowerShell` and `Monitor`: it reads which
  files a command names as its output (`harness/shell_writes.py`, and
  `harness/code_writes.py` for inline Python, Node, Ruby and PHP) and which it
  picks by a pattern (`harness/found_files.py`). Removing the checkout that
  another session's task works in is refused too. Where the owner of a claim
  works in the same checkout, so are a Git command that would drop or put away
  changes that are not committed, and a command that changes files from a list
  it works out as it runs, when a claimed file could be on that list. A list
  taken from a claimed folder is refused also when the owner works in another
  worktree. A target that the command line does not state is allowed. Re-run
  `agent-harness-setup` to register the wider matcher, or
  `agent-harness-install --hooks` where a project's own settings hold the hooks.
- `bandit` and `zizmor` run on every pull request, and every day on `main` with
  their newest versions.
- CI runs the test files that a pull request changes on the old code too, and
  asks for one that fails there (`ci/failing_first.py`).
- `agent-harness-footprint` (`harness/footprint.py`): the memory each agent
  session holds, by role (client, harness server, gate, other servers, other
  children), then free commit and headroom. `--json` gives the same data.
  Command lines are read to decide roles and are never printed or stored.
- The Claude Code SessionStart hook says when the machine is low on memory: one
  line with the headroom, the number of open agent sessions and the
  `agent-harness-footprint` command. Low means below the gate's low watermark
  for the machine's RAM, 3 GB on a 16 GB machine.
- `harness.procinfo` can also read the name of every process, the private
  memory and the arguments of one process, and headroom: the memory that can
  still be allocated, counting swap or page file growth.
- Acceptance policy for agent-recorded memory (`harness/memory_policy.py`).
  `{"memory_acceptance": "auto"}` in `~/.agent-harness/config.json` lets
  curation accept notes an agent recorded with `remember` in a trusted store
  without a human; the default, and any missing, malformed or unrecognised
  value, is `review` (unchanged behaviour). Auto-accepted entries are marked
  `source.auto`, keep `confidence: inferred`, render as `(auto)` in the
  context packet and session-start list, and are not promoted into
  `durable.md`. Everything else still waits for review: `relationship`
  entries, changed document pointers, progress pointers, hand-off drafts, and
  entries quoting a confirmation. The setting is read only from the home
  directory, so a cloned repository cannot turn it on.
- Review policy in the user-scope memory rules (`templates/MEMORY.protocol.md`,
  written into `~/.claude/CLAUDE.md` by `agent-harness-setup`), so every
  session on the machine gets it: single-purpose PRs under about 500 changed
  lines sliced before code, a `Testing` section in every PR body, a failing
  test before each fix, and no PR stacked on another open PR. Advisory only.
- Review policy in the installed instruction block (`templates/AGENTS.harness.md`):
  plan work as single-purpose PRs under about 500 changed lines (tests and
  fixtures counted), sliced before code; every PR body carries a `Testing`
  section; a fix lands as a failing test, then the fix; no PR stacked on
  another open PR. The feature blueprint gains a `PR Slices` table (change,
  tests, estimated lines). Advisory only -- nothing measures PR size yet.
- One-shot refresh notice (`harness/context_refresh.py`), from the hand-off
  Stop hook after the note is written: once per session, when the latest
  call's context passes this machine's refresh point, the hook prints a
  `systemMessage` (shown to the user, never added to the model's context).
  The point is 2.0 x (median fresh-session start on this machine + 25k
  re-read), clamped to 100k-400k -- 130k until three fresh starts are
  recorded, ~220k on a machine whose sessions start at ~87k. A replay of 66
  real sessions put the cheapest refresh point there, flat either side.
  `AGENT_HARNESS_REFRESH_AT` fixes it (`0`/`off` disables) and
  `AGENT_HARNESS_REFRESH_REREAD` changes the re-read estimate.
- Automatic session hand-off (`harness/handoff.py`). A new Stop/SessionEnd
  hook, `hooks/claude/handoff_capture_hook.py`, writes one proposed entry
  group per session from evidence alone: the files changed since session
  start (a working-tree snapshot taken by the SessionStart hook into a
  throwaway index), the build/test commands and tool calls from the
  transcript, `ANSWER:` lines and ANSWER.md, and decisions and open items
  extracted by fixed rules from the final message. No model call, never the
  user's prompt, secret-shaped lines dropped, and a later turn replaces the
  session's still-unreviewed group instead of piling up. The SessionStart hook
  now pushes the newest hand-offs (up to three sessions, 1,500 chars,
  `AGENT_HARNESS_HANDOFF_MAX_CHARS`, 0 disables) after the table of contents,
  which no longer lists those ids. Registered at user scope and in the
  project settings fragment.
- Automatic code graph refresh, off by default (`harness/graph_auto.py enable`,
  or `AGENT_HARNESS_GRAPH_AUTO=1`). When the SessionStart graph check finds the
  graph stale, corrupt or missing, it starts one detached `graphify update` and
  says so in one line. No hosted model is called, and variables with
  credential-like names are not passed on. Only primary checkouts of enrolled
  repositories are refreshed, one at a time per machine, on half the cores
  unless `GRAPHIFY_MAX_WORKERS` is set; on a large repository an update can
  take as long as a full build. A linked worktree never builds and is pointed
  at the primary checkout's graph. Failed attempts rest for an hour. State,
  lock and log live in `~/.agent-harness/graph-auto/`. With it off, the check
  reports exactly as before.

- Cross-machine usage benchmarking (see
  `docs/benchmarks/2026-10-14-usage-baseline.md`). Telemetry schema 2 adds
  `machine` (a random id in `~/.agent-harness/machine.json`, never the
  hostname), the cache write/read split of `input_tokens`, and tool-call and
  `mcp__agent-harness__*` call counts; schema-1 records are still read.
  `agent-harness-telemetry export --to DIR` writes
  `DIR/<machine>/events-YYYYMM.jsonl` with local paths dropped and projects
  keyed by a hash of their git remote. `agent-harness-telemetry baseline`
  reports per-session rollups and KPIs K1-K6 from the local store or a merged
  export (`--from`), by machine, project or month. `machine --label` names a
  machine. The SessionStart hook runs `collect` in the background at most once
  a day (`AGENT_HARNESS_TELEMETRY_AUTO=0` turns it off).
  `machine --export-to DIR` sets an opt-in export target (kept in
  `machine.json`, never exported); with one set, that daily run is
  `collect --then-export`, which exports under the collect lock and records
  its outcome for `machine` to show, so synced folders fill hands-off.
- Task packets: `agent-harness-work packet new | check | show`. A planner
  splits a large change into packets in one JSON plan file outside the
  repository; each packet names its exact files, the test that must fail
  first, its checks, acceptance and what is out of scope. `check` needs no
  model, graph or memory: it reports incomplete packets, dependency cycles,
  independent packets that share a file, and paths that do not match the base
  commit, then prints which packets may run in parallel. `show` renders one
  packet in at most 6,000 characters. Nothing runs a plan's commands or starts
  a task from it.


- On-demand MCP gate (`agent-harness-gate`, `harness.mcp_gate`): one small
  stdio MCP server that fronts heavy MCP servers configured in
  `~/.agent-harness/gate.json`. Their tools are advertised from a cached
  manifest without starting them; the first `<server>__<tool>` call starts the
  server, and it is stopped again after `idle_timeout_seconds` idle.
  `gate_status` / `gate_open` / `gate_close` give manual control, `warm`
  captures manifests, and a ping before each forwarded call restarts a
  downstream that died. Phase 1 of the usage-aware gate adds:
  - **Pressure-scaled idle.** Keep-warm time follows a memory tier picked from
    total RAM (16 GB / 32 GB / larger). Below the free-RAM low watermark it
    drops to `min_idle_seconds`; below the critical watermark, idle servers
    stop at once. `gate.json` gains `min_idle_seconds`, `low_watermark_mb`,
    `critical_watermark_mb` and `accounting`, and unknown top-level keys are
    now rejected.
  - **Accounting.** Every wake, call and stop is written to
    `gate-YYYYMM.jsonl` with the downstream process tree's memory.
  - **Verified cleanup.** Each stop checks that the whole process tree has
    exited and terminates survivors only by exact PID and creation time.
  - **Crash sweep.** A gate that starts after another one crashed cleans up
    that gate's orphaned processes.
  - **Reporting.** `agent-harness-gate report [--days N] [--json]` gives
    per-server usage and keep/remove advice, and `gate_status` adds a
    tier/pressure summary.
  - New modules: `harness.procinfo`, `harness.gate_accounting`,
    `harness.gate_report`, `harness.gate_config`, `harness.gate_runtime` and
    `harness.gate_cli`.
- Evidence-bounded automatic memory curation: SessionStart and
  `memory_context` now verify and accept unchanged ingested document pointers,
  reject exact duplicate proposals, and expose only the remaining exception
  queue through `agent-harness-memory curate` / `memory_curate`.
- `agent-harness-work` and four MCP work tools (`work_start`, `work_status`,
  `work_diff`, `work_finish`): local-only task records with session-level path
  claims, private plans, immutable diff bases, branches, and conditional
  external worktrees for parallel implementation.
- `harness/install_cli.py`: the installer's implementation, now a proper
  package module (previously only reachable as the repo-root `install.py`
  script, which was excluded from both the wheel and the sdist). Reads its
  packaged resources (`AGENTS.harness.md`, `feature-blueprint.md`,
  `settings-fragment.json`) via `importlib.resources` so it resolves
  correctly both from a source checkout and once installed into
  site-packages.
- `agent-harness-install` console script (`harness.install_cli:main`),
  the pip-installed equivalent of `python install.py`.
- `.github/workflows/release.yml`: tag-triggered release workflow
  (`v*` tags) that builds the wheel/sdist, verifies the tag matches
  `[project].version`, runs the full test suite, and publishes to TestPyPI
  then PyPI via OIDC trusted publishing -- no API-token secrets anywhere in
  the workflow.
- `harness/doctor.py`: the installed-resources check now also verifies
  `harness.install_cli` is importable, FAILing with a "broken wheel build?"
  hint if not.
- `harness/bootstrap_register.py` + tests: user-scope registration of the
  SessionStart/PreToolUse hooks (`~/.claude/settings.json`) and the
  `agent-harness` MCP server (`~/.claude.json`), extracted from
  `bootstrap.ps1`. Idempotent, validates before writing, writes atomically,
  and rewrites a stale harness entry in place instead of skipping it so a
  reinstall cannot leave a hook pointing at a deleted venv. Also usable
  directly on macOS/Linux, where the manual install path previously had no
  registration step at all.
- `graph` optional-dependency group (`graphifyy`), so graph refresh is
  installable in the same step as everything else. Previously the only route
  was a follow-up `pipx inject`, which does not survive the
  `pipx install --force` that re-running bootstrap performs -- a machine set
  up that way silently lost graph refresh on its next bootstrap.
- `harness/memory_ingest.py` + `agent-harness-memory ingest` (also wired into
  `agent-harness-enroll` as step `[2/4] docs`): seeds project memory with
  pointer entries -- never copies -- from the README, ROADMAP, CHANGELOG, and
  ADRs, and seeds `scope.md`'s Purpose from the README's opening paragraph so
  an untouched template doesn't permanently pin the project to deterministic
  (non-semantic) selection. Idempotent via a content digest stored on each
  entry, so a rerun only proposes what actually changed.
- `harness/memory_claims.py` + `agent-harness-memory claim` + MCP
  `memory_claim`/`memory_release` tools: lets an agent program (`claude`,
  `codex`, or `agy`) claim an open task or blocker so parallel sessions don't
  pick up the same work. `memory_tasks` now shows each item's claim status.
  A claim held more than `CLAIM_STALE_HOURS` (4h) is presumed abandoned and
  can be taken over by another owner.
- This changelog.

### Fixed

- `agent-harness-install --hooks` gives an older entry that runs only this
  command the tools it lacks, instead of adding a second one beside it, and
  keeps what a person has set in it.
- Two graph refreshes no longer run at once when one ends just as two others
  begin.
- A note saved after a half-written line is stored on a line of its own, and a
  separator character inside a field no longer splits a record.
- A note that is not stored as UTF-8 no longer stops the memory commands, and
  keeps its bytes when other notes change.
- On Windows, `agent-harness-memory` no longer fails at a character that the
  code page of a pipe lacks. It is written as `?`.
- A tag stays on one line of the file that `triage template` writes.
- Project memory in a subdirectory of a repository now stays out of git too.
  Enrolling `apps/web` looked for `.git` in that folder only, so
  `.agent-harness/` was listed by `git status`. A project enrolled earlier
  gets the missing line at its next session start, memory tool call or memory
  command; memory that git already tracks is reported and left alone, as
  before. For the project's `graphify-out/` run `agent-harness-enroll` again.
- Where git gives no answer about the repository around a project, a plain
  clone still gets the line for the memory. A line that has to be left out for
  that reason, as in a linked worktree or a submodule, is now reported by
  `agent-harness-enroll` and `agent-harness-memory init`; before, it was left
  out without a word. Enroll then exits with 1, as after any other step it
  could not finish. An exclude file that is not UTF-8 no longer stops the two,
  and a line that git does not apply, such as an indented one, no longer counts
  as present. `agent-harness-doctor` names the repository around a
  subdirectory.
- What git tracks is now looked up in the repository around the project even
  where the environment names another one (`GIT_DIR`), ends git's search early
  (`GIT_CEILING_DIRECTORIES`) or changes how it reads paths
  (`GIT_LITERAL_PATHSPECS`). A repository that the environment names is asked
  as well, as before.
- The hand-off no longer calls memory or graph files deleted when they were
  only excluded while the session was open.
- Session start reads its event and prints its messages as UTF-8 whatever a
  pipe's default encoding is (`harness/console.py`), so a project folder or a
  note may hold any character on Windows. This covers the memory packet, the
  hand-off, the graph check, `graph_auto.py` and `graph_query.py`.
- `agent-harness-work` prints UTF-8 for every command, as `packet` already did.
  `diff` and `start` used to stop with an error when a change or a base branch
  held a character outside the console's code page, such as `→` on a piped
  Windows console.
- Curation accepts or rejects an entry only as it read when the decision was
  made. One that was rewritten, reviewed or removed meanwhile is left alone, and
  so is a duplicate whose original was. A document that is ingested again after a
  change gets its new pointer accepted.
- With automatic refresh on, a graph file that is lost, cut short or damaged
  after a good refresh is reported at every session start. It is built again
  once an hour has passed since that refresh.
- `agent-harness-work start` never replaces a file that Git does not track, such
  as an ignored `.env` that the new base has too. The task then gets a separate
  worktree, and the note names the file. This holds for files in the folders of
  submodules as well. With `submodule.recurse`, a task whose base changes a
  submodule always gets one.
- A start that fails or is interrupted with Ctrl-C is undone: the checkout goes
  back to its branch, and the new branch and worktree are removed. Where that is
  not possible or could overwrite a file, for example one that a hook made, the
  error says what stays, and why the start failed also when undoing it fails.
- Curation compares an agent's note with the entries that are already decided,
  not only with other proposals. One that repeats an accepted entry is rejected
  as a duplicate. With `{"memory_acceptance": "auto"}`, one that repeats an entry
  a person rejected or superseded waits for review, after the weekly compaction
  too. A duplicate differs in nothing but spacing, the capital of its first word
  and the full stop at the end; a note that differs from an accepted entry only in
  other marks or capitals, such as `1.5` and `15`, waits as well.
- `memory_context` shows the stored memory also when curation cannot write the
  store, and says that curation was skipped. An entry with a list or an object as
  its type or scope no longer stops curation.
- The weekly archive keeps the note that a review left on an entry.
- Semantic search failed after a new install, with "no attribute
  'enable_truncation'": tokenizers 1.0.0 (2026-12-15) removed a method that
  chromadb calls. The `semantic` extra now asks for `tokenizers<1`. Installing
  the extra again repairs an affected install.
- Graph lookups of SQL tables. A SQL file that uses a table it does not create
  gives graphify a second node for it with no source file, so
  `graph_callers orders` was ambiguous and `graph_find` listed rows without a
  location. Those uses now count for the table itself, in the CLI, the MCP
  tools and the memory packet's graph notes (`harness/graph_sql.py`). Names match by schema;
  where the creating file is not clear, the uses are one row ranked last.
  Graphs without SQL give the same answers as before.
- The MCP server's native imports and child processes could hang a tool call
  on Windows, because they touched the standard-input pipe while it was being
  read. The protocol now runs on private handles, and a stray `print()` in a
  tool goes to standard error.
- The Claude Code telemetry collector counted each API response once per
  transcript line (a response is often written as several lines with one
  `message.id`). It also skipped subagent transcripts and failed to open
  paths past 260 characters on Windows. Usage is now counted once per
  message id, subagent turns are included and marked, and history that a
  resumed session copies from its parent is no longer counted twice.
- `hooks/claude/memory_context_hook.py` returned silently (an empty string)
  when a project's memory store was enrolled but had zero entries, making
  "not wired" and "wired but idle" indistinguishable from the operator's
  seat. It now reports which case applies, and points at `ingest`/`remember`.
  `harness/doctor.py`'s memory-store check gained the same distinction --
  WARN with entry counts instead of a bare INFO for an empty-but-enrolled
  store.

- `bootstrap.ps1` aborted on stock Windows. The step-5 settings merge used
  `ConvertFrom-Json -AsHashtable`, which is PowerShell 6+ only, so under
  Windows PowerShell 5.1 it threw and -- with `$ErrorActionPreference =
  'Stop'` -- killed the run *after* the pipx install had succeeded. The
  machine was left with working `agent-harness-*` commands and no hooks
  registered, with nothing reporting a failure. The merge now runs through
  `harness.bootstrap_register`, so one implementation covers 5.1, 7, and
  POSIX.
- `bootstrap.ps1` never registered the MCP server despite its step heading
  and closing banner both saying it did; `mcpServers` appeared nowhere in
  the script.
- `bootstrap.ps1` installed only the `semantic` extra, so the MCP server it
  advertised could not start -- `agent-harness-mcp` exited immediately on a
  missing `mcp` SDK. The install spec now always includes `mcp` and `graph`,
  leaving `-NoSemantic` as the one opt-out that matters (it is the extra that
  costs hundreds of megabytes).
- `tests/test_semantic_install_guidance.py` pinned one exact extras list in
  the README's pipx line, so adding an extra failed a test whose actual
  subject is "install from the local path, never the unpublished PyPI name".
  It now matches the local path with `semantic` present among the extras.

### Changed

- Session hand-offs and progress notes credit a session only with commits and
  files made in this clone. What a pull, merge or checkout brought is counted
  separately, without its file names or messages. Git's reflog says which
  commits were made here, so with the reflog turned off no commit is credited,
  nor is one that a tool writes without `git commit`. While there is a linked
  worktree, and when a task is finished, the commits made here are listed with
  author and mail address under `~/.agent-harness/work/`. A file that was never
  committed and is still there is no longer called deleted when Git ignores it
  by now or its folder has become a repository.
- Task changes and graph takeover use system locks, which the operating system
  frees when the holder ends. The lock file of an earlier version, another user
  or another machine counts for five minutes, that of a graph takeover for 30
  seconds, and a drive without system locks works as before.
- A memory write on a drive without file locks fails at once and names the lock
  file, instead of after 30 seconds with a message about another writer.
- Notes and their tags keep visible characters only; notes stored earlier are
  cleaned when they are shown. The one joiner or emoji selector that may follow
  a character is kept, and so are signs that are drawn although Unicode calls
  them format characters. The flags of England, Scotland and Wales become
  the plain black flag, and a variant form of a Japanese character its usual
  form. A review note or confirmation with no visible text does not count as
  evidence.
- A note that a code-graph answer links to shows its label there too, such as
  `(proposed)`.
- Text taken from a README or decision record is labelled "document text,
  unreviewed" until it is accepted in review. Until then it stays `inferred`
  and is not copied to `durable.md` or `active.md`. Entries that an earlier
  version accepted show the label until they are accepted once more; lines it
  already copied to `durable.md` stay there without one.
- A repository file is read for memory only when it is a regular file at its
  own path, not through a link. A README or a `docs/` folder that is a link is
  no longer ingested.
- The harness's own MCP server runs without the `mcp` SDK: it speaks the
  protocol with the standard library (`harness/mcp_stdio.py`), so it starts
  faster and holds less memory. Tools, arguments and descriptions are the same.
  Results are plain text only, without `outputSchema` and the
  `{"result": ...}` copy; the empty prompt and resource lists are gone; and the
  server reports the harness version. The `mcp` extra is now only for
  `agent-harness-gate`.
- The MCP server no longer imports chromadb, onnxruntime and numpy at
  start-up. They load on the first call that finds a semantic index and then
  stay loaded, but the embedding model, the largest part, is freed after each
  call. A server that never makes such a call holds none of them.
- The `graph` extra now asks for `graphifyy[sql]`, so the code graph covers
  `.sql` files. Without graphify's SQL parser those files were left out, with
  one line in the build output as the only sign. `agent-harness-doctor` warns
  when the parser is missing, and the install advice names it. An existing
  install gets it on reinstall, or with
  `pipx inject agent-harness-kit tree-sitter-sql`; refresh the graph after.
- `install.py` (repo root) is now a thin shim that re-exports
  `harness.install_cli`'s public names, kept for `./setup.sh` / `.\setup.ps1`
  and any existing `python install.py ...` muscle memory in a source
  checkout.
- `README.md` Quickstart: led with a PyPI install (`pipx install agent-harness`;
  that name, and `agent-harness-kit`, belong to unrelated projects, so it was
  later replaced with install-from-a-clone or from the git URL) +
  `agent-harness-install`; the git-clone + `setup.sh`/`setup.ps1` flow moves
  to an "Install from source" subsection.
- `MANIFEST.in`: `install.py` is no longer excluded from the sdist (it's the
  shim described above, and the sdist should contain full source).
- Telemetry exports key projects with HMAC-SHA256 under a secret per-machine
  salt (`~/.agent-harness/project-key-salt`) instead of a plain hash, so
  someone who can read the synced folder cannot confirm a guessed project name.
  Copy the salt once to each other machine (`agent-harness-telemetry machine
  --show-salt`, then `--set-salt -`) to keep the same key for the same
  repository, and upgrade machines that share a folder together: new keys start
  with `git2:` or `dir2:`, and unsalted keys are dropped from new exports. A
  salt that goes missing is reported, never silently replaced. The README lists
  what to purge from the synced folder after upgrading.

## [0.1.0] - 2026-07-15

Initial tagged release: portable code-relations query, graph refresh, and
advisory blueprint-gate installer for coding agents.
