# Plan once, execute small: task packets, collision-free splitting, and recorded verification

*Design draft, 2026-12-14. Status: for review. Nothing here is built.*

## The aim

The most capable model writes one specific plan. Smaller models execute its
tasks exactly. The result is verified against what the plan said, and the
harness carries the context, so each executor starts cheap.

## The constraint our own measurement sets

The 2026-10-16 harness-value report
(`docs/benchmarks/2026-10-16-harness-value.md`) found the harness token-neutral
as installed (A/B 1.09) and about 30% more expensive when agents were told to
use it (A+/B 1.30). The cause was the same in every family: in 261 scored runs
no agent called `memory_remember`, `work_*` or `graph_*` even once.

So this design does not ask an executor to choose to use a harness tool. The
harness compiles the context **before** the executor starts and hands it over
as one document. The executor's only harness interaction is being started on a
packet and being verified against it. Whether that pays off is a measurement
question, and the measurement is part of the design (see "Measuring it").

## What exists today

Checked against the code on `main` at `14e51bc`.

| Piece | Where | What it gives | Gap for this aim |
|---|---|---|---|
| Task workspace | `harness/work.py`, MCP `work_start` | exact path claims, an immutable base commit, a branch, an external worktree, a plan file outside the repository | the plan file has empty `Plan`, `Verification` and `Handoff` headings and nothing fills or reads them |
| Claim enforcement | `hooks/claude/claim_guard.py` | an edit to a path another live session claims is refused | a session may still edit anything nobody else claims, so "out of scope" is advice |
| Task-scoped memory | `mcp_server._task_packet` | 1,500 characters ranked by the task summary | see field note 2 |
| Blueprint | `templates/feature-blueprint.md` | impacted files, blast radius, steps, a PR-slices table, an execution log, a human `Status:` field | prose for a person; no unit a tool can hand to an executor or check |
| Code graph | `harness/graph_query.py` | `find`, `callers`, `callees`, `impact`, node file and line | the planner has to run the queries and retype the results |
| Hand-off and progress capture | `hooks/claude/handoff_capture_hook.py`, `progress_capture_hook.py` | what a session changed and left open, per turn | tied to a session, not to a task, so it cannot be routed to the task that depends on it |
| Selection | `memory_context` `adaptive` | semantic ranking only where it can change the packet | nothing to add |
| Benchmarks | `benchmarks/token-efficiency`, `benchmarks/harness-value` | hidden-test tasks, six-step chains with reference repair, ranged scores, a pass-rate gate | no arm in which one model plans and another executes |

### Field notes from the session that wrote this draft

That session ran as planner and handed slices to smaller executors with
hand-written packets. Four things it hit are inputs to this design:

1. **Claims never expire.** Two tasks whose pull requests have been open since
   2026-11-20 and 2026-12-01 are still `active`. `work_start` refused a new task
   on six files they hold. Only the session that started a task can finish it.
2. **The task packet carried no knowledge.** The 1,500 characters went to the
   scope block and to "N more omitted" lines; no knowledge entry was included.
3. **A session inside a linked worktree gets an empty project.** Its start
   packet said "no project memory recorded yet" while the primary checkout
   holds the store. Executors run in worktrees, so today they start blind.
4. **The planner retyped what the graph knows.** Each hand-written packet
   listed files, line ranges, the tests that reach the code and the test
   command. All but the last are graph facts.

Items 1 and 3 are prerequisites, not part of this design's slices.

## The model

```
blueprint (human approves)
   -> plan: packets + dependency order            planner, strong model, once
   -> packet filled from graph and memory          harness, no model
   -> packet started: claim, branch, worktree      harness
   -> executor works from the packet only          small model
   -> verification record: the harness runs the    harness, then a reviewer
      packet's commands; a reviewer gives a verdict
   -> passed, or returned with the evidence        harness
```

The harness never calls a model and never starts an agent. The client starts
agents; the harness supplies the packet, the claim and the verification record.

## What a packet contains

A packet is one JSON document, the record of truth, plus a Markdown rendering
that is derived from it and is what the executor reads. Both live with the
existing task state under `~/.agent-harness/work/<repository>/plans/<plan-id>/`,
outside the repository, like today's plan files. JSON because the kit is
stdlib-only and must validate the document without a YAML parser.

| Field | Content | Filled by |
|---|---|---|
| `id`, `plan_id`, `title` | stable identifiers | planner |
| `goal` | one or two sentences: what is true afterwards | planner |
| `base`, `branch` | commit the packet was planned against; branch to work on | harness |
| `depends_on` | packet ids that must be `passed` first | planner |
| `edit` | files to change, each with the symbol, its line range and a hash of that range | planner names the symbol, harness fills range and hash |
| `create` | files to add | planner |
| `read` | files and ranges worth reading and why (call sites, the helper to reuse, the fixture) | harness, planner may add |
| `red_test` | test file, test names, the command, the failure expected on `base` | planner; harness proposes the test files that already reach the code |
| `checks` | commands that prove the packet, each with what counts as success | planner |
| `acceptance` | observable statements a reviewer can tick | planner |
| `out_of_scope` | what must not be touched or attempted | planner |
| `context.graph` | callers with `path:line`, dependents count, tests that reach the symbol, the graph's build commit | harness |
| `context.memory` | accepted entries ranked by the goal and symbols, with ids | harness |
| `context.upstream` | for each `depends_on` packet: what it changed and what the next packet needs to know | harness, at start time |
| `report` | the fixed fields the executor must return: commits, red output, green output, changed assertions, deviations | fixed template |
| `tier`, `attempt`, `status` | which model class should run it; attempt number; `draft`, `ready`, `running`, `verifying`, `passed`, `failed`, `escalated` | planner, then harness |

Two rules keep a packet honest:

- **A size budget with counted omissions.** The rendering is capped (proposed
  6,000 characters). Anything dropped is counted in the rendering, never
  silently removed. This is the rule `memory_context` already follows.
- **A completeness check with no model.** `packet check` fails a packet that
  has no red test, no check command, an edit target the graph cannot resolve,
  or a goal with no acceptance statement. A packet that fails it is not
  `ready`.

## Splitting a plan so packets do not collide

A packet's claim set is `edit` plus `create`. Three checks, all static:

1. **Overlap.** Two packets that share a path cannot run at the same time. If
   neither depends on the other, the check fails and asks for an order.
2. **Order.** `depends_on` must form a graph with no cycle. The check prints
   the waves: each wave is a set of packets whose dependencies are all in
   earlier waves and whose claim sets are pairwise disjoint. A wave is what may
   run in parallel.
3. **Hidden coupling.** For each symbol a packet edits, the graph's callers
   are looked up. If a caller lives in a file another packet edits and no
   dependency joins the two, the check warns: one packet changes what the
   other calls. This is a warning because the graph misses instance calls.

Starting a packet is `work_start` with the packet's claim set, so the existing
refusal of overlapping claims applies unchanged. One addition makes
`out_of_scope` real: when a session is bound to a packet, the claim guard also
refuses an edit **outside** that packet's claim set. Today the guard only
refuses paths another session holds.

## How the graph and memory fill a packet

`packet fill` runs with no model:

- **Ranges.** For each edit target the graph node gives the file and line
  range. The range's content hash is stored beside it.
- **Call sites.** `callers` at depth 1 gives `path:line` rows, written under
  `read` with the relation.
- **Tests that already reach the code.** Graph edges from test files to the
  symbol, proposed as the place for the red test, so the planner extends an
  existing file before adding one.
- **Risk line.** The transitive dependents count from `impact`.
- **Memory.** Accepted entries ranked by the goal plus the symbol names. Entry
  ids are kept so a reviewer can trace a claim to its source.
- **Upstream hand-off.** Filled when the packet starts, because it does not
  exist at planning time: the verification record and "what the next packet
  needs to know" of each dependency.

Staleness is handled where it bites:

- The fill records the graph's build commit. `packet start` refuses to start
  from a fill whose graph is older than `base` and re-fills first. This relies
  on the graph refreshing itself, which is a separate change.
- At start the stored range hash is compared with the file. If it differs, a
  dependency moved the code: the range is resolved again by symbol and the
  packet says so. If the symbol is gone, the packet goes back to the planner.

## How verification is recorded

`packet verify` is run by the harness, not asserted by the executor:

1. It runs each command in `checks` in the packet's worktree and records the
   command, exit code, duration and the last lines of output (bounded).
2. It records the head commit, the diff stat against `base`, and the paths
   touched. A touched path outside the claim set fails the packet.
3. **Red evidence.** It runs the `red_test` command at the commit before the
   fix and at the head. The named tests must fail first and pass after. A
   packet whose red test passed on `base` fails verification.
4. It writes `verification-<attempt>.json` next to the packet. The machine
   verdict is `pass` or `fail`; nothing else.

A reviewer verdict is a second, separate record: who reviewed (model class or
person), `approve`, `changes` or `reject`, and findings each tied to a file and
line. The reviewer receives the packet, the diff and the verification record,
not the executor's conversation.

**When a packet fails** it is returned, not patched in place. `packet return`
opens attempt N+1 whose rendering starts with the previous attempt: the
failing command, its output, the reviewer findings and the branch holding the
attempt's diff. After two failed attempts the packet becomes `escalated`: it
goes to a stronger tier or back to the planner, on the view that the packet
was wrong, not the executor.

Human gates do not move: a person approves the blueprint before any packet is
`ready`, and a person merges.

## Measuring it

The claim "plan once, execute small" is a cost claim with a quality condition.
It is tested by extending `benchmarks/harness-value`, which already has what
is needed: chains of dependent steps on a pinned repository, a hidden check per
step, reference repair so failures do not cascade, ranged scores and a
pass-rate gate.

**New family P.** The two six-step chains of family H and the eight single
tasks of family C, run in four arms:

| Arm | Who plans | Who executes | Harness |
|---|---|---|---|
| S0 | nobody | small model, raw step prompt | none |
| L0 | nobody | strong model, raw step prompt | none |
| PH | strong model, once per chain, writing packets by hand | small model, packet only | none |
| PF | strong model, once per chain, naming goals and symbols | small model, packet only | packets filled, started and verified by the harness |

`PF` against `L0` is the claim. `PF` against `PH` is what the harness adds
beyond planning alone, which is the honest "with and without the harness".
`S0` shows what the small model does unaided.

**Per task, recorded:** input, cached-input and output tokens; cost at list
price; wall time; pass on the hidden check; attempts and returns; the number of
Read, Grep and Glob calls before the first edit (the direct measure of "needs
no further exploration"); edits outside the claim set.

**Planning is charged.** Planner tokens and time are recorded per chain and
reported two ways: amortised over the chain's packets, and as a break-even
count, the number of packets at which a plan pays for itself.

**Decision rule, fixed before the run.** The claim holds for a family only if
the cost ratio `PF / L0`, planning included, has a 95% interval at or below
0.90 **and** the `PF` pass rate is not below `L0`'s. The existing verdict bands
and the invalid-on-lower-pass-rate rule apply unchanged. At least five
repetitions; the existing spend cap stays.

**Before any spend,** a static proxy: run `packet check` and the exploration
count on a recorded pilot of three packets. If executors still explore widely
from a filled packet, the packet format is fixed first.

## Slices

Each is one pull request of roughly 500 changed lines or fewer, tests first.

1. **Packet record and static checks (first slice).** The JSON schema and its
   validation, the Markdown rendering with the size budget,
   `agent-harness-work packet new | show | check`, and the overlap, order and
   wave checks. No graph, no memory, no model. Proves the format on paper
   plans.
2. **Fill from graph and memory.** Ranges and hashes, call sites, tests that
   reach the code, risk line, ranked memory, the staleness rules.
3. **Start.** `packet start` over `work_start`, the dependency gate, upstream
   hand-off injection, and the guard refusing edits outside the packet.
4. **Verify and return.** The verification record, red evidence, the reviewer
   record, return with evidence, the attempt counter and escalation.
5. **Benchmark family P** and its report.
6. **Blueprint link.** The template's PR-slices table becomes the packet list,
   and an approved blueprint is the only way a packet becomes `ready`.

Prerequisites outside these slices: claims that can be released when their
owner is gone, a worktree resolving to its repository's memory, and a graph
that keeps itself fresh.

## Not in this design

- No orchestration engine. The harness does not start, schedule or stop agents.
- No model call from the harness, at any step.
- No automatic merge and no automatic acceptance of a packet's result.
- No change to how memory entries are accepted.

## Decisions needed

1. **Where packets live.** Proposed: outside the repository with the task
   state, so nothing transient enters a branch. The alternative is beside the
   blueprint in the repository, which makes them reviewable in a pull request
   but adds churn.
2. **Guard strictness.** Proposed: refuse edits outside the packet's claim
   set. The softer option is to allow them and fail verification.
3. **Escalation after two failed attempts.** Proposed: back to the planner by
   default, stronger tier only when the reviewer says the packet was sound.
4. **Which models stand for "small" and "strong" in family P,** and the spend
   cap for the run.
5. **Where this document belongs.** Design drafts were removed from the source
   tree on 2026-12-01. This file is on a branch for review only; once decided,
   the decisions can be recorded as an ADR and the draft dropped.
