# Orchestration architecture and safety review

Workflow format 11 implements the [repository contracts](../structure.md). The [workflow guide](workflow.md) covers agent inputs and outputs. This review covers the decisions that allow a run to advance.

## Responsibility review

| Boundary | Responsibility and review result |
| --- | --- |
| CLI, terminal, layout | Parse project and target settings, initialize metadata, present results and resolve paths. SQLite schema creation moved from CLI to storage. |
| Routing, evidence, handoffs | Routing decides eligibility and transitions. Evidence reads one decision’s observations. Handoffs parse reports and reconcile uncertain execution. Discard observations after agent calls. |
| Locking and Windows adapters | Hold the run lock through checkpoints, pin Windows filesystem traversal and establish Job Object ownership before resuming a child. Platform capability checks precede dispatch. |
| Workflow, storage | Workflow owns the lock, calls agents and requests checkpoints. Storage now owns initialization, state reads, atomic changes and execution history. Connections close before agent calls. |
| Attempts, archival, publication, Markdown links | Stage successor inputs before committing, archive superseded files, repair publication per file and pin historical links. These have distinct recovery requirements. |
| Runner, verification | Runner captures Git state and invokes checks. Verification identifies the physical files including ignored content. The tree and digest together identify the checkout. |
| Prompts, gateway, sandbox probe, rate limiter | Prompts use shared verdict rules. Provider requests, sandbox checks and quota transactions stay outside routing. No database handle crosses a rate-limit wait. |
| Git reader, SSH investigation, web access | Keep read tools and access restrictions separate from orchestration. Project-specific commands, target names and vendor details stay in project configuration. |

## Duplication and conflicts resolved

| Previous behavior | Resolution |
| --- | --- |
| Follow-up classification prevented direct execution, but a rebuild could reach Executor later. | Commit the restriction with the attempt origin and inherit it across automatic attempts. |
| Verify compared whole reports while dispatch used separate retry rules. | Both call `execution_decision`. Compare canonical identities with the execution record. Only direct retries require the additional retry provenance checks. |
| Missing source evidence could look like a different implementation. | Require valid historical verification matching the recorded identity before authorizing a new execution. |
| Schema and checkpoint operations were spread across the CLI and coordinator. | Storage owns SQL. The coordinator requests one transaction for a transition and its associated evidence ownership. |
| Ordinary mode branches, terminal repair and review publication shared the dispatch loop. | A routing table owns ordinary edges. Separate workflow functions verify, commit reviews and repair terminal outputs. |

## State machine

SQLite records the **next stage**. Each run starts at Research, then Plan. A ready plan normally enters Build. A blocked plan stops. An automatic readback escalation may skip Build when criteria and verified content still match.

| Mode | Normal path from Build |
| --- | --- |
| Standalone research or solution | Build → Validate → Review |
| Checkout solution, offline or live | Build → Validate → Collect → Review |
| Offline implementation | Build → Collect → Verify → Review |
| Live implementation with new work | Build → Verify → Execute → Validate → Collect → Review |

| Decision | Next stage |
| --- | --- |
| Failed automated checks | Review, with execution and approval unavailable |
| Live verification matches prior success or confirmed completion | Validate with inherited evidence |
| Missing or contradictory historical identity | Stop with a recoverable error at the current stage |
| Restricted attempt would write | Blocked, with verification evidence and no Reviewer verdict |
| Eligible fresh execution or authorized retry | Execute, recheck eligibility and reserve readback before dispatch |
| Failed or retryable execution | Collect → Review |
| Successful or uncertain execution | Validate → Collect → Review |
| Review accepts a permitted result | Complete, then publish and summarize |
| Review requests revision | Apply evidence, progress and budget rules. Start a successor at Research, Plan, Build, Validate or Execute, or block. |
| Resume terminal state | Repair outputs and accept optional follow-up without redispatching the completed stage |

## Safety invariants

1. Only live implementation can dispatch Executor. A bare follow-up retry cannot authorize it through any later automatic path. A direct retry needs a consistent eligible source, request and budget decision.
2. Check both the Git tree and physical digest. A missing identity cannot prove a change. Ignore descriptive metadata. Require the actual checkout to match the authorized identity immediately before dispatch.
3. Commit the next stage as Validate with an unknown execution result **before** invoking Executor. A crash can therefore require readback even if no request left the machine. Never infer no effect from missing files.
4. Distinguish inherited results from dispatches. Uncertain or partial operations require independent readback. A Reviewer alone cannot establish completion.
5. Advance attempt origin, report ownership and stage atomically. Prepared files alone cannot advance the workflow. Preserve old evidence on retry.
6. A manual follow-up resets the progress comparison window while retaining automatic budget consumption. Unlimited revisions still enforce loop detection.
7. Commit the accepted recommendation before publishing final files. Publication and summary repair must be repeatable without rerunning implementation.

The run lock coordinates buildctl processes. External file edits and remote effects cannot participate in the SQLite transaction. The design relies on trusted local state and independent observation of uncertain operations. It provides no distributed exactly-once guarantee.
