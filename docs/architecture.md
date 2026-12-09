# Architecture and mechanism mapping

## Data flow

Plan -> exact-spec approval -> prepare -> (train -> independent verify) × matrix
-> report -> independent GoalGate -> completed / bounded repair / failed.

SQLite stores run/task lifecycle, journal, events, artifact checksums, mailboxes,
model usage reservations, memories, imported datasets and durable schedules.
Each worker uses its own database connection and an atomic BEGIN IMMEDIATE claim.
Dependencies must complete before a task is claimable.

## Porting learn-claude-code mechanisms

The tutorial's design is the source, including its existing recovery and task ideas.
This is a portable implementation with a domain model, not a claim that all underlying
mechanisms were invented here. The original lessons remain intact. The fcntl-based
host is not imported on Windows. No original license attribution is removed.

| Lesson | Implementation | Domain behavior |
|---|---|---|
| s01 Agent Loop | agent.Agent | Real Messages API -> tool_use -> tool_result -> next turn |
| s02 Tools | Agent.definitions/call_tool | Evidence inspection and pending-plan proposal |
| s03 Permission | app.approve, hooks, API auth | Exact-spec approval; model cannot approve |
| s04 Hooks | context.Hooks, Executor | Approval gate before task, audit after |
| s05 Todo | agent.todo_write, app.get | Session todo and pending workflow view |
| s06 Subagent | agent.delegate_analysis | Fresh model context; isolated evidence-verifier task |
| s07 Skills | skills/*.md | Catalog then load-on-demand methodology |
| s08 Compact | context.compact | Full tool-output archival + bounded previews, pairing preserved |
| s09 Memory | Store.remember/recall | Completed-run summaries with provenance, on-demand recall |
| s10 Task graph | Store.claim, app._create_in | Persisted dependencies and atomic claims |
| s11 Background | Runtime, Executor.train | Independent child process, completion events |
| s12 Scheduler | app.fire_schedules | Durable intervals, atomic scheduled run creation, catch-up coalescing |
| s13 Teams | Runtime workers, mailboxes, Workspaces | Persistent execution teammates, messages, task-bound Git worktrees |
| s14 MCP | mcp.StdioClient/MCPPool | Real stdio negotiation, discovery, host-authorized calls |
| s15 Integrated host | app.LabPilot + Runtime | Shared storage, hooks, notifications, tools, permissions |
| s16 Workflow | task DAG + journal table | Fixed experiment pipeline and persisted result reuse |
| s17 Goal | runtime.GoalGate + Runtime.tick | Independent recomputation, bounded repair feedback, explicit terminal result |

Execution teammates are persistent workflow workers, not a claim that each has a
separate always-running LLM conversation. The optional Agent has a real tool loop
and isolated model delegation; the default benchmark is a deterministic workflow.

## Recovery

Three distinct recovery layers:
1. Workflow: preserve completed task results and artifact checksums.
2. Task: expired leases are reclaimed; stale owner/attempt cannot submit completion.
3. Training: an attempt can load a matching checkpoint with the same code/data/params signature.

Manual resume preserves model costs and execution-attempt numbers. Invalid task outputs
invalidate downstream dependencies; historical attempt directories remain.
Completed runs can be re-verified without another training call.
Transient process interruption before a durable completion may cause repeated execution.

Heartbeat runs during tasks. On graceful host shutdown, owned training process groups
are stopped. On Windows taskkill /T /F targets the specific owned child process tree;
on POSIX a new session/process group is used. This is cleanup, not a security sandbox.

## Consistency and evidence

- An approval is bound to the normalized spec hash.
- One transaction claims a task only if dependencies and approval permit it.
- A lease identifies a worker; each attempt is a separate fencing generation.
- Every experiment has code/data/config hashes and held-out predictions.
- Metric workers and the final gate independently recompute accuracy and log loss.
- Artifacts are checked by SHA-256 before download or model inspection.
- Dataset import validates finite numeric features and binary labels.
- Training standardization sees training data only.
- Model reservation/settlement is atomic and settlement is idempotent.
- Schedule firing and new-run creation share one transaction; a due slot fires once.

## Extension points

To support a different paper/task, add a trusted adapter with:
prepare_dataset(spec), executable snapshot, command builder, checkpoint contract,
artifact collector and independent verifier. Register a bounded task schema and
require approval before executing it. Add regression cases before enabling it.
Arbitrary shell commands and arbitrary uploaded executable repositories are deliberately
outside the current HTTP API.

Modules:
- domain.py: bounded config, hashes, identifiers and path boundary.
- store.py: persistence, atomic claims, leases, mailbox and costs.
- app.py: lifecycle, approval, datasets, recovery, schedules, artifacts.
- runtime.py: teammates, process management, workflow, reports and Goal.
- trainer.py: standalone actual CPU experiment.
- workspace.py: data split, frozen source, Git worktrees and independent metrics.
- agent.py/context.py: real optional model, tools, fresh subagents, skills and compact.
- mcp.py: actual client transport and record server.
- api.py/static/: local API, SSE and browser console.
- cli.py: reproducible entry points.
