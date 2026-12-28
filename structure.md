# buildctl structure and development rules

## Purpose

`buildctl` is a goal-driven CLI for research, solution design, software development and Infrastructure as Code across multiple vendors. It coordinates research, planning, implementation, validation, and independent review against a user-defined goal. Projects can target vendors such as Versa or Cisco and can use different repositories, lab layouts, APIs, credentials, and validation tools.

The orchestration engine must remain reusable across those projects. Vendor knowledge belongs in project configuration, skills, references, and project-owned tooling.

## Core rules

1. **Drive work from the goal.** Preserve the requested outcome, scope, target, and acceptance criteria across stages, retries, and follow-ups. A request for a researched recommendation should use the solution-only workflow. Live changes require authorization in the goal.
2. **Keep the engine vendor-neutral.** Avoid vendor names, lab names, API paths, repository layouts, device roles, and vendor-specific credential conventions in shared orchestration logic. Configure those details through project manifests and skills.
3. **Keep targets explicit.** A project can contain multiple labs, devices, or services. Carry the selected target through prompts, connection settings, evidence collection, and reports. Ask for missing information when target selection would otherwise be ambiguous.
4. **Separate checkout and validation choices.** In-place or isolated selects the checkout used for the run. Offline or live selects network behavior. Solution-only selects a recommendation workflow. These choices must compose consistently.
5. **Preserve evidence.** Record commands, results, failures, sources, and relevant versions. Distinguish observed behavior, simulated results, hypotheses, and remaining prerequisites. Claims about a remote deployment require evidence from that deployment.
6. **Investigate failures.** Route evidence gaps and invalid assumptions back to research and planning. Trace failures through generated artifacts to their source, compare working examples, and reproduce suspected corrections with relevant input cases before claiming a root cause.
7. **Respect access boundaries.** Keep agent Git usage read-only. Offline checks disable agent web tools and command networking, including manifest validation commands. Live access follows the selected target and authorized operation. Use remote account permissions to enforce remote access limits.
8. **Protect credentials.** Resolve secrets through configured environment references or credential stores. Keep secret values out of prompts, command arguments, reports, and retained artifacts. Evidence collectors must sanitize their output before emitting it.
9. **Retain recoverable state.** Preserve the run ID, settings, stage, attempt number, reports, and checkout edits across interruptions. A retry must leave earlier evidence available for inspection.
10. **Make results discoverable.** Show agent roles and executed commands in the terminal. Print result and blocker paths from `runs/<run-id>/`. Document where complete edited files and final recommendations are stored.

## Repository layout

| Path | Responsibility |
| --- | --- |
| `buildctl/cli.py` | Command-line setup, project loading, prompts, run initialization, stage dispatch, checkpoint commits and result locations. |
| `buildctl/storage.py` | Short-lived SQLite connections, workflow state reads, write checks and database diagnostics. |
| `buildctl/terminal.py` | Escape untrusted display text and keep terminal formatting separate from raw patch exports. |
| `buildctl/verification.py` | Fingerprint checkout files, including ignored content and internal symlink targets, alongside the Git tree. |
| `buildctl/handoffs.py` | Structured outcomes, acceptance criteria and reconciliation evidence. |
| `buildctl/routing.py` | Stage selection, allowed verdicts, follow-up classification, execution reuse decisions, retry accounting, loop detection and effective routing records. |
| `buildctl/attempts.py` | Prepare attempts, copy verified evidence, publish committed follow-ups and archive incomplete transitions. |
| `buildctl/runner.py` | Agent execution, Codex subprocesses, sandbox configuration, command event display, Git snapshots, automated checks, and evidence collection. |
| `buildctl/gateway.py` | Private model requests, Keychain lookup, sandbox policy and tool dispatch. |
| `buildctl/sandbox_probe.py` | Preflight checks of filesystem and loopback restrictions. |
| `buildctl/web.py` | Public search and document retrieval for live gateway Researcher and Validator sessions. |
| `buildctl/rate_limit.py` | Rolling usage budgets shared by local runs of a gateway profile. |
| `.buildctl/gateways/` | Local gateway profiles and usage counters. Tokens live in Keychain. |
| `buildctl/git_read_only.py` | Inspection-command policy for the Git executable exposed to agent shells. |
| `buildctl/ssh_investigate.py` | Generic SSH investigation transport using configured JSON connections or SSH aliases. |
| `projects/<project>.toml` | Project skill, required reading, references, constraints, validation commands, evidence sources, and connection configuration. |
| `skills/<skill>/SKILL.md` | Vendor or project guidance, API conventions, investigation methods, and evidence expectations. |
| `docs/<project>/` | Optional project-specific reference material. |
| `README.md` | Installation, CLI reference and artifact locations. |
| [docs/workflow.md](docs/workflow.md) | Mode-specific flows, handoffs, revision routing and recovery. |
| `NEW_PROJECT.md` | Instructions for bootstrapping a project's foundation documents and first run. |
| `pyproject.toml` | Package metadata, dependencies, and CLI entry point. |
| `.buildctl/runs/` | Local run state, reports, evidence, scratch experiments, and isolated checkouts. |

## Workflow contracts

### Implementation

- Offline runs follow Researcher → Planner → Builder → Collect → Verify → Reviewer.
- Live runs follow Researcher → Planner → Builder → Verify → Executor → Validator → Collect → Reviewer.
- Failed verification goes directly to Reviewer. A saved `FAILED` or `RETRYABLE` execution goes to Collect and Reviewer. An uncertain execution requires independent readback before Review.

Builder edits the checkout offline. Verify always runs offline. Only Executor may make explicitly authorized live changes after checking existing state. Live Researcher and Validator use read-only remote operations. Validator requires independent readback. Automated Verify captures the patch and runs the manifest's checks. Review assesses the implementation and its evidence. Review classifies failed automated checks. A failed check prevents PASS. A confirmed external prerequisite can block the run. Implementation findings return to Build. Findings requiring new evidence return through Research and Plan before another build.

### Solution-only

With a checkout, runs follow Researcher → Planner → Builder → Validator → Collect → Reviewer. Standalone runs skip Collect.

When present, the target checkout supplies evidence. Builder drafts the recommendation and creates deliverables in the attempt’s `artifacts/` directory. Review routes defects back to Builder with `CHANGES_REQUESTED`. The validator uses a separate scratch directory for experiments and any authorized read-only live checks. Review can request further research or a revised plan. A passing review produces `solution.md` in the run folder. This workflow skips implementation patch capture and automatic manifest check execution.

### Targeted retries

Reviewer should request another attempt when a specific check can still resolve a gap. Use the following routes across projects and checkout modes.

| Verdict | Condition | Next stage |
| --- | --- | --- |
| `VALIDATION_REQUIRED` | A solution needs another check, or successful live execution needs independent readback | Validator, then Review |
| `EXECUTION_REQUIRED` | Live checks passed locally and Executor reported `RETRYABLE` or Validator independently established `NO_EFFECT` with nothing pending | Executor, then Validator on success |
| `RESEARCH_REQUIRED` | The cause is unknown or the same targeted retry leaves the same criteria unresolved | Researcher, then Planner |
| `BLOCKED` | A required prerequisite is unavailable | Await user input |

If the same targeted request and unresolved criteria persist without progress after research and replanning, stop for new input. Reuse verified successful execution for unchanged implementations and obtain fresh validation. Resolve uncertain operations only through explicit independent readback recorded separately from the original execution. Each targeted retry consumes one revision and creates a new attempt. `retry.json` identifies the previous attempt. Live retries reuse the verified patch and automated check evidence. Validation retries also retain the successful execution report. A changed checkout stops the retry. Executor must reconcile current state before writing. Its assessment of remote state depends on project evidence. Unknown or partial outcomes cannot request direct execution retries.

For advisory recommendations, exhaust actionable checks first. Explain which external input, permission or resource prevents further progress and why another attempt would not help. For advisory solution-only goals, a supported recommendation can finish with `VALIDATION_INCOMPLETE` when a check remains unverified. The terminal and `solution.md` flag incomplete validation. This completes the research and exits successfully. The report must identify assumptions, evidence gaps and next checks. Confirmed failures cannot use this outcome in structured runs. If the goal explicitly requires unavailable proof, Review should return `BLOCKED`. Request more research only when another source could resolve the question. Implementation runs still require full verification.

Offline disables web tools and shell networking. Live enables public research and, with a workspace, authorized checks against the explicitly selected target. Standalone solution runs use a run-local directory without Git. The optional manifest supplies context only. Researcher and Validator may search public sources unless offline mode is selected. Standalone runs skip collectors and target access.

### Summarizer

After a run completes or becomes blocked, a read-only Summarizer uses the saved evidence with web search and shell networking disabled. The CLI supplies the run ID, attempt and authoritative status. It requires seven sections before publishing the summary — Completed, Verified, Outstanding, Reason, Impact, Recommendation and Deliverables. Reason explains the verdict. Impact distinguishes what can be used now from what still needs deployment validation. Deliverables links to the available files. Automatic retries skip this step until the run reaches an outcome. The original verdict and result are authoritative.

Terminal output shows run artifacts from `runs/<run-id>/` relative to the state directory. Saved summaries use relative Markdown links. The latest summary is `summary.md` in the run folder. Each terminal attempt retains `summary.md`, `summary.log` and `summary.json` in its attempt folder. `status` shows the latest summary path. `resume` reuses a saved summary or generates a missing one without repeating the completed workflow. Summary failure leaves the original result available.

### Transition and recovery rules

- Keep stage selection in `routing.py`. Apply the same execution outcome rules on dispatch and resume. Keep agent calls, terminal messages and checkpoint commits in the orchestrator.
- Prepare successor evidence under the run lock through `attempts.py`. Stage feedback before committing the next attempt in SQLite. Publish the updated goal only after that commit. A directory alone never establishes the active attempt.
- Before repeating a stage, archive incomplete outputs under `history/` and preserve its inputs. Repeated cleanup must be safe even when the previous copy stopped before writing `retry.json`. Reverification keeps Builder output.
- Checkpoint read-only validation before dispatching Executor. An interruption must never automatically replay a potentially completed write.
- Test new routes across applicable workflow modes. Exercise interruptions before and after checkpoint commits, assert which roles run, and verify which evidence survives. Use disposable repositories and simulated remote operations.

### Handoffs and retries

Every agent stage starts a fresh Codex session or private gateway conversation. Reports, evidence, feedback, and the checkout carry context between sessions. Store shared research and planning in the run folder and attempt-specific implementation, validation, and review evidence under `attempts/<number>/`. Archive shared reports and logs when revision routing replaces them. Keep before and after evidence separate. Checkpoint collection after offline Build, failed Execute or Validate so a collection retry leaves the completed agent alone.

Revision limits apply to automatic attempts. Manual follow-ups neither consume nor reset the revision budget. Record effective blockers separately from the requested verdict. An explicit unlimited-revision option removes that cap. Planner blockers and execution errors retain their own stop and resume behavior. Describe actual behavior in the README whenever these contracts change.

## Project integration rules

- Put vendor-specific commands in the project manifest or project-owned scripts. Generic collectors execute declared argument arrays with explicit timeouts and record outcomes.
- Configure connection file locations and JSON sections per project. Shared SSH code must support vendor-neutral host, username, port, and credential references.
- Prefer existing vendor tooling and established configuration loaders when they preserve the requested checkout's code and the selected target.
- In isolated mode, identify which configuration comes from the source repository and which implementation comes from the isolated checkout. Ensure tests exercise the intended code.
- Allow collectors to gather source, logs, generated output, and runtime evidence according to the available account permissions. Keep vendor-file installation within explicitly authorized implementation scope.
- Keep project manifests usable for both implementation and solution-only runs. Required-reading paths must exist before initialization completes.

## Making changes to buildctl

Only the current workflow format may dispatch agents. Reject incompatible saved runs before dispatch and preserve their evidence for inspection. Keep normal CLI entry points working and preserve explicit overrides for documented defaults. Validate changes at the relevant boundary, such as argument parsing, stage transitions, command construction, sandbox behavior, or artifact handling. Use disposable repositories and mocked remote commands where they can verify behavior without touching a lab.

Update the README when commands, prompts, defaults, workflows, or artifact locations change. Keep this document aligned with the engine's responsibilities and the multi-vendor design rules.
