# buildctl structure and development rules

Use this document as the development standard for changes to buildctl. [AGENTS.md](AGENTS.md) directs coding agents here. The [workflow guide](docs/workflow.md) describes the same behavior for CLI users.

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
7. **Respect access boundaries.** Keep agent Git usage read-only. Offline checks disable agent web tools and command networking, including manifest validation commands. Live access follows the selected target and authorized operation. Gateway agent shell tools use a scratch home and an explicit read scope covering their run inputs and toolchain. The native preflight must reject reads of a fixture outside that scope. Use remote account permissions to enforce remote access limits.
8. **Protect credentials.** Resolve secrets through configured environment references or credential stores. Keep secret values out of prompts, command arguments, reports, and retained artifacts. Evidence collectors must sanitize their output before emitting it.
9. **Retain recoverable state.** Preserve the run ID, settings, stage, attempt number, reports, and checkout edits across interruptions. A retry must leave earlier evidence available for inspection.
10. **Make results discoverable.** Show agent roles and executed commands in the terminal. Print result and blocker paths from `runs/<run-id>/`. Document where complete edited files and final recommendations are stored.

## Repository layout

| Path | Responsibility |
| --- | --- |
| `buildctl/cli.py` | Command-line setup, project loading, user input and run initialization. |
| `buildctl/project.py` | Validate manifest settings at initialization and when loading saved project data. |
| `buildctl/layout.py` | RunLayout resolves run IDs, staging paths, worktrees, state, attempts, terminal paths and public outputs. |
| `buildctl/markdown_links.py` | Resolve local Markdown destinations, map publication and evidence paths, and encode links relative to the destination document. |
| `buildctl/publication.py` | Map accepted files to public names, inventory nested outputs, snapshot the recommendation and recover missing files individually. |
| `buildctl/archival.py` | Archive only recorded deliverables after a committed follow-up, preserving edits and unrelated files. |
| `buildctl/locking.py` | Acquire a nonblocking POSIX or Windows run lock for the dispatch lifetime. |
| `buildctl/workflow.py` | Dispatch stages, manage the run lock, commit checkpoints, resume interrupted runs and publish results. |
| `buildctl/prompts.py` | Assemble agent instructions, report formats and guidance for eligible Reviewer verdicts. |
| `buildctl/evidence.py` | Read saved reports and share them within one decision, including history for budgets and loop detection. |
| `buildctl/storage.py` | Own workflow schema, transactional checkpoint writes, execution history, short-lived SQLite connections and diagnostics. |
| `buildctl/terminal.py` | Handle multiline terminal input, escape untrusted display text and keep terminal formatting separate from raw patch exports. |
| `buildctl/verification.py` | Fingerprint the physical checkout alongside the Git tree and verify solution drafts and deliverables. |
| `buildctl/handoffs.py` | Structured outcomes, acceptance criteria and reconciliation evidence. |
| `buildctl/routing.py` | Stage selection, allowed verdicts, follow-up classification, execution reuse decisions, retry accounting, loop detection and effective routing records. |
| `buildctl/attempts.py` | Prepare attempts, copy verified evidence, publish committed follow-ups and archive incomplete transitions. |
| `buildctl/processes.py` | Own process groups for agent commands, checks and collectors and terminate the group on success, failure or interruption. |
| `buildctl/windows_process.py`, `buildctl/windows_runtime.py`, `buildctl/windows_files.py` | Windows process-tree ownership, runtime capability checks and no-reparse filesystem handles. |
| `buildctl/runner.py` | Agent execution, Codex subprocesses, sandbox configuration, command event display, Git snapshots, automated checks, and evidence collection. |
| `buildctl/transcript.py` | Render sanitized Codex and gateway events as readable agent transcripts. |
| `buildctl/gateway.py` | Private model requests, Keychain lookup, sandbox policy and tool dispatch. |
| `buildctl/sandbox_probe.py` | Preflight checks of filesystem and loopback restrictions. |
| `buildctl/codex_sandbox_fixture.py` | Loopback Responses fixture for exercising the native Windows agent sandbox. |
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

Use `RunLayout` for paths shared by initialization, dispatch, prompts and recovery. Resolve the state directory and run ID once at CLI entry. Keep path calculations free of filesystem mutations. The staging directory is the internal workflow base. Only publication and summary rendering produce final documents. Mirror the committed goal at the run root during initialization and resume, keeping the staging copy authoritative. Create the isolated implementation worktree at its final location before dispatch.

### Research and planning prerequisites

Researcher checks applicable runtime, dependencies, permissions, fixture isolation and sandbox constraints before attributing failures to the product. Record observations, unavailable checks and a control for suspected causes. Supply Researcher and Planner with the Runner host, applicable verification routes and the presence of any required source interpreter. Keep manifest environment values out of this context. Planner reconciles mandatory evidence with constraints, mode and native platform requirements before returning `READY`. Use `BLOCKED` when a mandatory outcome has no permitted verification path. Preserve advisory limitations and the existing live authorization boundaries.

For diagnosis, prompt Researcher to trace upstream causes and Planner to define the causal question and stopping evidence. Ask Validator to challenge the leading explanation. Offer Reviewer the investigation brief instructions only when `RESEARCH_REQUIRED` is eligible. For a material, actionable gap within the goal, use the existing verdict and line 4–5 handoff. Put the brief in supporting notes from line 6. Point the next Researcher to the prior review and committed research. Treat these as evidence. Preserve existing verdict eligibility, independent validation, authorization, revision limits and no-progress stops.

For new implementation plans, require one JSON object on line 3 of a `READY` report. Map every line 2 criterion to a `via` route and nonempty `method` describing the check and expected result. Allow `review`, `verify:<declared check name>` and, for live implementations only, `validate`. Reject duplicate keys and invalid mappings before committing Plan. Save the mapping in `plan.json` as `verification` under the existing plan digest. The mapping describes evidence and never changes dispatch or authorizes execution. Retain compatibility with previously committed plans and the solution-only format. Check the source interpreter file before each implementation Build and again at Verify if any check references `{source_python}` in its arguments or environment.

### Implementation

- Offline runs follow Researcher → Planner → Builder → Collect → Verify → Reviewer → Follow-up on approval.
- Live runs follow Researcher → Planner → Builder → Verify → Executor → Validator → Collect → Reviewer → Follow-up on approval.
- Failed verification goes directly to Reviewer. A saved `FAILED` or `RETRYABLE` execution goes to Collect and Reviewer. An uncertain execution requires independent readback before Review.

Builder edits the checkout offline. Verify always runs offline. Only Executor may make explicitly authorized live changes after checking existing state. Live Researcher and Validator use read-only remote operations. Validator requires independent readback. Automated Verify captures the patch and runs the manifest's checks. Review assesses the implementation and its evidence. Review classifies failed automated checks. A failed check prevents PASS. A confirmed external prerequisite can block the run. Implementation findings return to Build. Findings requiring new evidence return through Research and Plan before another build.

Print a result for each local evidence collector and manifest check when it finishes. Highlight the `FAIL` status in red only on interactive terminals with color enabled. Report Collect and Verify separately after their checkpoints, including the attempt and run ID. Verify can fail after individual commands pass if checkout integrity or evidence publication fails. Mark interrupted work explicitly. Collection reports skipped sources, partial coverage and failures without changing warning or routing policy. Identify reused before-collection results on resume.

Builder labels local checks as preliminary and identifies the attempt, command, checkout and launcher. Distinguish fixture and sandbox setup errors from assertion failures. Runner Verify owns the manifest result. A failed sandbox preflight stops before manifest dispatch. Record the source attempt, launcher, status, exit code or sanitized error and log path per check in `checks.json`. A recognized final unittest footer may supply additional counts. Keep check exit codes authoritative and never infer passing test counts from a failed suite.

Parent Git commands use an allowlisted environment, ignore global and system Git configuration, and disable hooks and filesystem monitors. Only the runner selects the temporary snapshot index. Before checking worktree status or staging any snapshot, inspect effective local configuration including included files. Stop on a clean or process filter definition, even when no current file selects it. Use the same snapshot policy for verification, comparison, retry and resume. Disable external diff and text conversion for patch creation and final comparison. Never edit operator Git configuration to enforce this policy.

### Solution-only

With a checkout, runs follow Researcher → Planner → Builder → Validator → Collect → Reviewer → Follow-up on approval. Standalone runs skip Collect.

Keep workflow state, research, plans, logs, references, the backing Git repository and all attempts under `runs/RUN_ID/staging/`. Create the isolated implementation worktree directly at `runs/RUN_ID/workspace/` and use that path for every stage and resume. In-place implementation edits the source checkout. Advisory checkouts stay under `staging/workspace/`. After the completion checkpoint, publish independent files directly in `runs/RUN_ID/`. For advisory runs, check the accepted Builder fingerprint and follow `retry.json` to the source attempt. Save the reviewed recommendation in the accepted attempt before the completion checkpoint. Use that snapshot for initial publication and recovery of the public `solution.md`. Copy solution deliverables into a runner-owned snapshot, verify the copied content against the accepted fingerprint, and publish from that snapshot. Publish the deliverables, naming a Builder deliverable called `architecture-solutions.md` or `solution.md` `design.md` when available. For implementation runs publish `patch.diff`. Before copying, record every relative file and directory and any shared directories in the attempt’s `publication.json`. Resume restores individual missing descendants without overwriting existing edits. A conflicting path type stops publication. A committed follow-up moves owned files into the previous attempt’s `published/` directory before replacing the goal. Keep unrelated files and shared directories in place. Interrupted publication and archival can both be retried. Only the summary is published for blocked runs.

When present, the target checkout supplies evidence. Builder drafts the recommendation and creates deliverables in the attempt’s `artifacts/` directory. Review routes defects back to Builder with `CHANGES_REQUESTED`. Validator uses a separate scratch directory for experiments and any authorized read-only live checks. Review can request further research or a revised plan. After approval and goal confirmation, publish `solution.md` in the run folder. This workflow skips implementation patch capture and automatic manifest check execution.

Fingerprint the original Builder draft and the entire deliverable tree before and after validation. Save the matching fingerprint as `solution_sha256` in `validate.json`. Check it before and after Review and Follow-up, including on resume and targeted retries. A missing or stale fingerprint requires fresh validation in the same attempt before either completion verdict can be accepted.

### Review decision order

1. **Determine eligibility.** `routing.allowed_verdicts` supplies the list for the Reviewer prompt. When the report returns, `workflow.review_decision` reads fresh evidence and checks the verdict against the list again. Stage the response in `review.pending.md`. Reject an ineligible verdict before publishing `review.md`, saving a structured review or advancing the attempt.
2. **Validate the report.** `handoffs.py` checks every planned criterion and its supporting evidence. A passing report must mark every criterion `PASS`. A completed solution must include a recommendation. For every new revision verdict and `BLOCKED`, require a failure class on line 3, `Next action:` with a specific step on line 4 and `Expected outcome:` with a distinct observable result on line 5. Reject missing, blank, duplicate or placeholder instructions before saving the review or route. Save each field separately in `review.json`. Supporting prose begins on line 6 and stays in the Markdown report. For `PASS`, prose starts on line 3. For `VALIDATION_INCOMPLETE`, reserve lines 3 and 4 for the prerequisite and retry limitation and start the recommendation on line 5.
3. **Check the goal after approval.** Every new Reviewer `PASS` must promote the accepted review and checkpoint its digest at `followup`. Keep historical terminal decisions valid. Use the saved Reviewer model for older format-11 runs missing the Follow-up model. Run Follow-up offline and read-only. Recheck approval, plan, validation, checkout and current eligibility before accepting its report. Require the decision, reason and evidence on lines 1–3 and concrete next action and expected outcome on lines 4–5 for unresolved goals. Preserve the approved recommendation. For a satisfied goal, leave the routing failure class null. Preserve the historical decision digest on resume. Keep agent evidence in `followup.md` and `followup.json`, separate from manual `follow-up.json`.
4. **Resolve the route.** `routing.decide` records the Reviewer's `requested` verdict, the `proposed` route after loop detection, and the effective `outcome` and `next_stage` after the revision budget is applied. Use the recorded `route_request` for loop detection and the effective `outcome` for completion. Stop on missing required routing evidence. Dispatch the effective route. Preserve the reason for any override in `routing.json`. Store the effective `next_action` and `expected_outcome` there, keeping both aligned with readback, loop and budget decisions. Prior instructions are evidence and cannot grant authorization. Retain previously committed routes without rewriting them.
5. **Commit the transition.** Promote each accepted response from its pending file. Bind both reports to the effective route when Follow-up runs. Map goal satisfaction to completion, deeper research to Researcher, alternative approach to Planner, additional validation to eligible Validator retries and external dependencies to a blocker. Apply normal budget and loop checks. Restrict automatic successors of Follow-up from new live execution, including budget continuations. Prepare artifacts under the run lock, then checkpoint the destination in SQLite. Resume from the committed stage and attempt. The summary must preserve the effective verdict, including incomplete validation.

| Mode | Minimum evidence for an eligible `PASS` |
| --- | --- |
| Offline implementation | A nonempty set of automated checks with every exit code zero |
| Live implementation | Passing automated checks, execution marked `SUCCEEDED` or independently reconciled as `COMPLETED`, and a passing Validator report |
| Solution-only, including standalone research | A passing Validator report on the current Builder deliverables |

### Targeted retries

Reviewer should request another attempt when a specific check can still resolve a gap. Use the following routes across projects and checkout modes.

| Verdict | Condition | Next stage |
| --- | --- | --- |
| `VALIDATION_REQUIRED` | A solution needs another check, or successful live execution needs independent readback | Validator, then Collect when using a checkout, then Review |
| `EXECUTION_REQUIRED` | Live checks passed locally and Executor reported `RETRYABLE` or Validator independently established `NO_EFFECT` with nothing pending | Executor, then Validator on success |
| `RESEARCH_REQUIRED` | The cause is unknown or the same targeted retry leaves the same criteria unresolved | Researcher, then Planner |
| `BLOCKED` | A required prerequisite is unavailable | Await user input |

If the same targeted request and unresolved criteria persist without progress after research and replanning, stop for new input. Reuse verified successful execution for unchanged implementations and obtain fresh validation. Resolve uncertain operations only through explicit independent readback recorded separately from the original execution. Each automatic targeted retry consumes one revision and creates a new attempt. `retry.json` identifies the previous attempt. Live retries reuse the verified patch and automated check evidence. Validation retries also retain the successful execution report. A changed checkout stops the retry. Executor must reconcile current state before writing. Its assessment of remote state depends on project evidence. Unknown or partial outcomes cannot request direct execution retries.

For each recoverable advisory gap, Validator or Reviewer includes a concrete `retry_check` string on the `UNVERIFIED` criterion describing a permitted check available now. Omit the field when no check is available. Blank values and placeholders such as `TBD` and `N/A` are rejected. Preserve distinct checks from both reports for each criterion. If Reviewer promotes the criterion to `PASS`, Validator must independently confirm the finding and still perform the original applicable check. Reviewer requests `VALIDATION_REQUIRED` for these gaps and for any criterion it changes from Validator’s `UNVERIFIED` to `PASS`. If Reviewer submits `VALIDATION_INCOMPLETE` with either signal, routing automatically sends the existing deliverables back to Validator for independent confirmation. The original verdict stays in `requested`. Loop detection uses `route_request` so automatic and explicit retries share the same history and revision budget.

When no actionable check remains, document unavailable capabilities and their impact. Useful advisory work can finish with limitations. Explicitly prohibited checks are outside the validation scope. Planner excludes them from acceptance criteria. Validator and Reviewer still verify required outcomes using permitted methods. Skipping a prohibited check alone never warrants a retry or incomplete validation. Missing access alone does not waive required evidence. If an accepted plan requires a prohibited action, request a revised plan. Preserve all mandatory evidence and execution recovery gates.

For advisory recommendations, exhaust actionable checks first. Explain which external input, permission or resource prevents further progress and why another attempt would not help. For advisory solution-only goals, a supported recommendation can finish with `VALIDATION_INCOMPLETE` when a check remains unverified. The terminal and `solution.md` flag incomplete validation. This completes the research and exits successfully. The report must identify assumptions, evidence gaps and next checks. Confirmed failures cannot use this outcome in structured runs. If the goal explicitly requires unavailable proof, Review should return `BLOCKED`. Request more research only when another source could resolve the question. Implementation runs still require full verification.

Offline disables web tools and shell networking. Live enables public research and, with a workspace, authorized checks against the explicitly selected target. Standalone solution runs use a run-local directory without Git. The optional manifest supplies context only. Researcher and Validator may search public sources unless offline mode is selected. Standalone runs skip collectors and target access.

### Retry limits and manual follow-ups

- Commit each attempt’s initial stage and manual or automatic origin with its SQLite checkpoint. Use SQLite for budget accounting, loop boundaries and manual replanning. Check follow-up markers against committed origins before dispatch. Reject missing or contradictory evidence.
- Validate requested verdicts against the saved review and allow only supported route conversions, escalations and stops. For an execution retry the Reviewer verdict, requested action, route and proposal must agree before a budget-blocked retry can dispatch.
- Count automatic revisions as `attempt - 1 - manual_followups`. A manual follow-up starts a new comparison history while retaining the budget already spent. Unlimited revisions disable the numeric budget only.
- Under the run lock, atomically save `resume --max-revisions N` or `resume --loop-till-cancel` in `run.json` before dispatch. Preserve other settings and committed routes. Save the proposed action and expected outcome separately from the budget blocker instructions. Later resumes inherit the cap until changed. With available capacity, even a plain resume after interruption may continue a budget-blocked review at its verified proposed stage except direct execution. Commit the successor as automatic, preserve restrictions and count resumed research escalations in loop detection. Require explicit eligible feedback for direct execution retries.
- Compare the requested route, unresolved criteria and, for non-targeted routes, the failure class. Use validation observations, checkout or validated solution digest and execution outcome to detect progress. A repeated targeted retry or implementation correction without progress escalates to research and planning. If the same evidence recurs after escalation or through another route, block for input.
- Block on the fourth matching request with the same checkout or validated solution digest, even if the wording changes. Check this limit before accepting an escalation. For example, observations A, B, C, C must stop on request four.
- Resolve uncertain or partial live execution through read-only validation first. A bare `retry` never dispatches Executor. A manual follow-up can go straight to Executor only with an explicit execution retry, an eligible no-effect outcome and a previous execution retry stopped by the budget. For new terminal feedback other than exact retry commands and mandatory readback, ask the offline Follow-up Agent to propose an eligible successor. Route ambiguous feedback to Planner. Validate the decision before committing the manual attempt and carry its assessment into the successor. The model cannot select Executor.

### Summarizer

After a run completes or becomes blocked, a read-only Summarizer uses the saved evidence with web search and shell networking disabled. The CLI supplies the run ID, attempt and authoritative status. It requires seven sections before publishing the summary — Completed, Verified, Outstanding, Reason, Impact, Recommendation and Deliverables. Reason explains the verdict. Impact distinguishes what can be used now from what still needs deployment validation. Deliverables links to the available files. Automatic retries skip this step until the run reaches an outcome. For reviewed attempts, the committed effective outcome in `routing.json` determines the terminal result. The original Reviewer verdict remains recorded as `requested`.

For new implementation summaries, prepend the Runner verification record to Verified before saving the seven sections. Use only check results matching the committed verification digest. Show the original attempt and launcher on reuse, identify missing context on older evidence and report when no verification was committed. Summarizer attributes additional counts to their role, attempt and environment, explains discrepancies and keeps overlapping suites separate. Preserve existing saved summaries on resume.

Terminal output shows run artifacts from `runs/<run-id>/` relative to the state directory. Saved summaries use relative Markdown links. The latest summary is `summary.md` in the run folder. Root summary links refer to the current published files. Historical summary links refer to the accepted Builder originals, the attempt’s recommendation snapshot or its captured patch. A later publication with identical filenames must not change those links. Interpret relative summary destinations from the run root. Decode local path components before mapping and encode the resulting relative paths once. Preserve query strings, fragments, external URLs, code examples and surrounding prose. Each terminal attempt retains `summary.md`, `summary.log`, `summary.jsonl` and `summary.json` in its attempt folder. `status` shows the latest summary path. `resume` reuses a saved summary or generates a missing one without repeating the completed workflow. Summary failure leaves the original result available. Publish summary Markdown only after validating the seven sections. Never write raw model output to either summary Markdown path.

### Failure reporting and cleanup

Treat a bare stage-error `retry` as control input. Preserve the goal and append only new instructions. Return 130 for Ctrl-C across CLI entry points. Include the selected state directory in resume commands and identify missing state by path. Save Executor failures after the readback reservation separately in `execute-error.json`. Keep the committed Validator checkpoint and execution evidence authoritative.

Resume interrupted archive groups under a stable pending directory and publish each group together. Never overwrite conflicting evidence. Report failed and skipped collectors with counts, reasons and index location. Surface saved before-collection issues once per attempt on resume without rerunning published collection. Warn on unreadable indexes. Preserve primary errors during POSIX process cleanup and HTTP close. Report cleanup failures without disclosing response data or repeating requests.

### Transition and recovery rules

Check workspace paths before prompting or invoking Git. Resolve the selected revision, validate settings for JSON storage, read the skill and check reference paths before creating a run directory. Check required reading in the selected checkout, including the actual isolated worktree after creation. Preserve any partial run after a late failure. Only point to evidence that exists. Offer a resume command after interruption only when the run metadata and checkpoint are readable, using the original state directory.

Validate the saved workflow settings, model choices, limits and project before dispatch. Require one checkpoint row with a recognized stage, a positive attempt and a matching origin. Report the path of malformed evidence and preserve it for inspection. Keep the independent readback path for uncertain live execution.

Sanitize subprocess diagnostics before display and persistence. Keep the original command failure when saving logs or reports also fails. Attempt the remaining saves independently and warn about secondary failures. Record stage database failures only against the unchanged stage and attempt. Stop on a database failure without prompting for a stage retry or rewinding a committed transition.

See the [architecture review and transition table](docs/architecture.md) for the component boundaries and failure cases.

- Exercise interruptions on both sides of the execution reservation and result commits. Before reservation, resume may dispatch the authorized Executor. After reservation, require independent validation even if dispatch never started. If the reported result conflicts with SQLite, preserve the report in history and require fresh readback. Reject placeholder observations in new and saved reconciliation evidence. Only an explicit observation with no pending operations can establish completion or no effect.
- Carry a bare retry’s execution restriction through resume and every automatic successor. Only a new manual instruction can replace it. Check the restriction again when reserving a possible write in SQLite.
- Use one live execution decision after verification and at dispatch. Commit the checked identity when entering Execute and require the reservation to match it. Bind every dispatch and inherited result to the verified Git tree and physical checkout SHA-256. Require a passing verification and successful checks. Reject missing, malformed or conflicting identities. Extra report fields confer no execution authority. Match the committed execution identity before and after post-execution Validator and Reviewer dispatch and before publishing a completed live run.
- Reuse the latest successful or independently confirmed operation on identical content. Route it to Validator. Only an independently verified change can justify executing a changed implementation.

- Keep stage selection in `routing.py`. Apply the same execution outcome rules on dispatch and resume. Keep agent calls, terminal messages and checkpoint commits in `workflow.py`.
- Build Reviewer guidance from `routing.allowed_verdicts`. Use the outcome definitions in `handoffs.py` for both role instructions and report parsing.
- Scope each `ReviewEvidence` instance to one prompt or decision. Read fresh evidence after each agent call and on resume. Always check the physical checkout and Git tree at verification boundaries.
- Before resuming or committing a follow-up, check the routing decisions for all reviewed attempts, including whether the saved destination agrees with the effective outcome. If a decision is missing or invalid, restore the identified routing.json from the original evidence. Planner blockers and execution holds have no review decision. Confirm the originating stage in SQLite. Pending independent readback of an uncertain live operation runs first.
- Prepare successor evidence under the run lock through `attempts.py`. Stage feedback before committing the next attempt in SQLite. Publish the updated staging goal and refresh its public copy only after that commit. A directory alone never establishes the active attempt.
- Before repeating a stage, archive incomplete outputs under `history/` and preserve its inputs. Keep superseded structured reports alongside their Markdown and logs. Preserve Executor’s provisional `UNKNOWN` marker during dispatch. Repeated cleanup must be safe even when the previous copy stopped before writing `retry.json`. Reverification keeps Builder output.
- Apply the same readback validation on receipt and recovery. Verify saved reconciliation against the original Validator report and structured handoff. Missing or inconsistent observations leave the operation uncertain and must never authorize execution or completion.
- Record possible Executor dispatch in SQLite atomically with the pre-write validation checkpoint. Distinguish direct dispatch from inherited execution results. Never infer that an operation did not run from a missing file. Require independent readback on missing or contradictory execution evidence before allowing a write.
- Immediately before a direct execution retry, buildctl rechecks the source attempt, Reviewer decision, budget, execution outcome and verification evidence. If the prior operation is uncertain, the retry stops before Executor runs. Obtain independent readback before retrying.
- Checkpoint read-only validation before dispatching Executor. An interruption must never automatically replay a potentially completed write.
- Test new routes across applicable workflow modes. Exercise interruptions before and after checkpoint commits, assert which roles run, and verify which evidence survives. Use disposable repositories and simulated remote operations.

### Handoffs and retries

Every agent stage starts a fresh Codex session or private gateway conversation. Reports, evidence, feedback, and the checkout carry context between sessions. Store research, planning, implementation, validation and review evidence in the producing attempt under `staging/attempts/<number>/`. Commit the producing attempt for each role with its stage transition in SQLite. Resolve current research and planning reports, logs and JSON handoffs directly from those recorded attempt owners. Stop if a required report or handoff is missing. Never infer ownership from surviving files. Pin historical summary links to the original attempt. Keep before and after evidence separate. Checkpoint collection after offline Build, failed Execute or Validate so a collection retry leaves the completed agent alone.

Revision limits apply to automatic attempts. Manual follow-ups neither consume nor reset the revision budget. Record effective blockers separately from the requested verdict. An explicit unlimited-revision option removes that cap. Planner blockers and execution errors retain their own stop and resume behavior. Describe actual behavior in the README whenever these contracts change.

### Evidence and efficiency

- Require a nonempty Codex final message from the current dispatch. Identify the retained stage log when it is missing. Include the stage, attempt, exit code or timeout, up to 1,024 characters of sanitized cause and any available stage log path in saved subprocess errors. Use the same detail for interactive recovery.
- Validate gateway messages and every requested tool call against the advertised tools before executing a batch. Apply the same checks to diagnostic probes without executing tools. Log failed gateway requests, response validation and tool dispatch with the round, phase, category and bounded sanitized reason. Preserve existing generation-limit recovery. HTTP errors may provide bounded service diagnostics and validated retry hints without triggering additional requests. Never include raw public error bodies or URL parser input in tool errors.
- Save each agent stage’s readable `<stage>.log` and redacted `<stage>.jsonl` together in its producing attempt and archive both on repetition. Stream complete Codex events, wrapping non-JSON diagnostics as events. Buffer gateway logs until dispatch ends and retry local saves independently of model requests. Leave check and collector output in plain text.

- Read each relevant report at most once within a review decision. Stream history newest first in one pass for revision accounting and loop detection. At a manual follow-up, stop comparing earlier failures and continue counting older attempts. Keep caches local to that decision.
- Encode each gateway request once. Estimate quota from the same UTF-8 bytes sent to the gateway. Query aggregate usage first and read individual expirations only when the request must wait.
- Reuse the file read buffer within a checkout scan. Recompute the Git tree and the physical digest at each integrity boundary. Keep saved fingerprints compatible across performance changes.
- Keep database transactions short. Release SQLite connections before agent calls, network waits and rate-limit sleeps. Reopen the existing database after waiting.
- Measure changes with equivalent workloads. Count report reads separately from elapsed time and model token usage. Preserve the run lock, verification checks and independent readback when optimizing.

## Platform boundaries

Use the same run and in-place lock locations on both platforms. On Windows, start native subprocesses suspended and assign them to a kill-on-close Job Object before resuming. Reject unsafe process ownership and reparse points. Keep Windows filesystem traversal beside the POSIX implementation and preserve the existing POSIX fingerprint format.

Before each Windows agent dispatch, use the same Codex agent sandbox options with a disposable workspace and a credential-free loopback Responses fixture. Require a successful shell probe that demonstrates the stage-specific write permissions, protected paths and network policy. Accept only one completed command event with command text containing the probe, an integer exit code of zero and the expected text output. Check and collector preflights must demonstrate their permissions through the direct command sandbox. A failed preflight stops the affected workload. The private gateway requires macOS. Saved runs use same-platform paths and identities.

Use the [native macOS verification](docs/workflow.md#native-macos-verification) fixture to check Codex agent permissions with a local provider and synthetic files. Record observed agent and gateway permissions separately. Distinguish operating-system group cleanup from containment of detached workers. The ordinary suite exercises owned-group cleanup on macOS. The opt-in fixture also checks a separate-session control and waits for it to exit.

Use owned subprocesses for direct sandbox preflights. Portable Codex regression fixtures simulate reports and direct command dispatch with Python. Their results establish orchestration behavior. Record sandbox enforcement separately using the native mechanism for each workload.

## Project integration rules

- The SSH helper must start from an agent scratch directory with isolated Python imports, and also support package invocation. Validate the connection object, dotted sections, SSH settings, host or URL, username and port before launching SSH. Test argument parsing without contacting a remote host.
- Put vendor-specific commands in the project manifest or project-owned scripts. Verify checks receive only allowlisted local runtime settings and explicit non-secret manifest overrides. Generic collectors execute declared argument arrays with explicit timeouts and record outcomes. Give collectors a minimal environment. Only explicitly live, source-only collectors receive network access. Source-only collectors use a trusted checkout disjoint from Builder’s workspace. Skip a collector if its arguments or environment templates require `{target}` and no target is selected.
- Configure connection file locations and JSON sections per project. Shared SSH code must support vendor-neutral host, username, port, and credential references.
- Prefer existing vendor tooling and established configuration loaders when they preserve the requested checkout's code and the selected target.
- In isolated mode, identify which configuration comes from the source repository and which implementation comes from the isolated checkout. Ensure tests exercise the intended code.
- Allow collectors to gather source, logs, generated output, and runtime evidence according to the available account permissions. Keep vendor-file installation within explicitly authorized implementation scope.
- Implementation manifests must declare at least one automated check and support solution-only runs. Advisory-only manifests may omit checks. Reject implementation runs for those manifests. Validate required-reading paths in the selected checkout before initialization completes. Standalone research uses manifest context only.

## Compliance records

For each compliance check, including a recheck after fixes, create a new Markdown matrix under `docs/compliance/`. Use the UTC completion time in `YYYY-MM-DDTHHMMSSZ.md`. Create the file exclusively and append a numeric suffix if that name already exists.

Place a two-column `Area` and `Status` summary immediately after the overall result. Use ✅ Pass, ⚠️ Partial, ❌ Fail or ⚪ Unverified based on the current evidence. List the following standard areas in order, then add rows for any distinct failures or unverified checks that would otherwise be hidden. Include the detailed evidence matrix below the summary and label its counts separately. When a review covers macOS and Windows, replace the aggregate Agent role separation row with separate macOS and Windows rows. Assign each status from evidence for that platform. Report macOS and Windows process containment separately as well. Distinguish cleanup of the owned process group or Job Object from containment of descendants that detach.

1. Repository layout and responsibilities
2. Vendor-neutral orchestration
3. Agent role separation
4. Workflow mode selection
5. Target propagation
6. Routing and revision budgets
7. Loop detection
8. Independent validation
9. Evidence preservation
10. Checkpoint and execution recovery
11. Summary publication
12. Gateway serialization
13. SQLite connection lifecycle
14. Checkout verification
15. macOS gateway sandbox preflight
16. Project integration rules
17. Documentation consistency
18. Error handling
19. Researcher
20. Planner
21. Builder
22. Executor
23. Validator
24. Reviewer
25. Follow-up Agent
26. Summarizer
27. Runner (automation)

For Error handling, include evidence for invalid startup inputs and saved state, command and gateway failures, collector warnings, interrupted retries, and failures during evidence publication or cleanup. Check exit codes, redaction, preservation of the original cause and evidence, and recovery instructions that point to the correct state directory and existing artifacts. Verify that resuming an uncertain live operation requires readback before another write. Record any gaps separately in the detailed matrix. See [Failure reporting and cleanup](#failure-reporting-and-cleanup) and [Transition and recovery rules](#transition-and-recovery-rules).

Record the Git revision, whether the working tree includes uncommitted changes, the scope and environment, and the evidence for each result. Distinguish passed, failed, partial and unverified checks. Include commands, test counts, reproducible findings, recommended corrections and any limits on live verification. Omit credentials, private target details and raw logs. Link the saved matrix in the response.

### Role evidence

Keep all nine role rows in every summary, including focused reviews. Agent role separation covers permissions and isolation. The individual rows assess responsibilities and handoffs. Runner is the automation that coordinates the eight agents.

Give each role a matching row in the detailed matrix. Record the responsibility checked, the test or attempt and artifact inspected, the observed result and any gap or correction. Identify simulated, native and live evidence explicitly. A prompt establishes what was requested. To claim behavior passed, cite a test or observation of that behavior. Use ⚪ Unverified when a role was neither exercised nor independently checked, and explain why. Use ⚠️ Partial when only some required behavior was demonstrated. Include any role subtotal within the detailed counts without counting the same rows twice.

| Role | Responsibility and verification required | Evidence to inspect |
| --- | --- | --- |
| Researcher | Check prerequisites and fixture isolation before diagnosing a failure. Distinguish setup problems from reproduced defects and identify the control or source supporting the conclusion. | Research prompt, `research.md`, collected evidence and reproduction fixtures |
| Planner | Resolve conflicts between required proof, available checks, mode and platform. Verify that invalid implementation plans stop before Build and that advisory plans identify limitations. | `plan.md`, `plan.json`, available routes and Plan checkpoint tests |
| Builder | Verify authorized edits or advisory deliverables in the correct checkout. Separate preliminary shell results and setup errors from committed Runner verification. | `build.md`, checkout diff or `artifacts/`, local logs and Runner results |
| Executor | Verify target, authorization and checkout identity. Interrupt before and after reservation and result commits. Confirm readback prevents duplicate writes. | `execute.json`, execution checkpoints, dispatch counts and recovery tests |
| Validator | Verify independent observations, pending-operation checks, actionable retries and fresh confirmation or refutation of promoted criteria. | `validate.md`, `validate.json`, `reconciliation.json` and retry fixtures |
| Reviewer | Check verdict eligibility, criterion coverage, distinct next action and expected outcome, rejection before publication and any routing override. | `review.pending.md`, `review.json`, `routing.json` and verdict tests |
| Follow-up Agent | Check mandatory dispatch after approval, goal assessment, eligible routes, evidence preservation, revision accounting and interruption recovery. | `followup.md`, `followup.json`, `routing.json`, prior review and SQLite checkpoint tests |
| Summarizer | Verify the committed verdict, source attempt, verification environment, non-overlapping counts, limitations and durable deliverable links after resume. | `summary.json`, published and historical `summary.md`, check evidence and recovery tests |
| Runner (automation) | Verify locks, sandbox preflight, collection, authoritative manifest results, setup diagnostics, routing budgets, atomic checkpoints and recovery. | `checks.json`, `verify.json`, collector indexes, `routing.json`, SQLite and interruption tests |

## Making changes to buildctl

Only the current workflow format may dispatch agents. Reject incompatible saved runs before dispatch and preserve their evidence for inspection. Keep normal CLI entry points working and preserve explicit overrides for documented defaults. Validate changes at the relevant boundary, such as argument parsing, stage transitions, command construction, sandbox behavior, or artifact handling. Use disposable repositories and mocked remote commands where they can verify behavior without touching a lab.

For code changes, use the project virtual environment and run the full suite with warnings treated as errors.

```sh
.venv/bin/python -W error -m unittest discover -s tests
.venv/bin/python -m compileall -q buildctl tests
git diff --check
```

The self-project manifest uses `{source_python}` to resolve the source checkout’s virtual environment interpreter and runs checks in the selected checkout. Disposable test storage sets `TMPDIR`, `TEMP` and `TMP`.

Use PowerShell for equivalent Windows checks in a disposable local workspace.

```powershell
& .\.venv\Scripts\python.exe -W error -m unittest discover -s tests
& .\.venv\Scripts\python.exe -m compileall -q buildctl tests
git diff --check
```

Reproduce each confirmed defect, add a regression test and rerun the checks after each fix. Repeat the review until a fresh pass finds no new issues. Report any remaining gaps and distinguish simulated checks from live observations.

Keep the [authenticated workflow check](docs/workflow.md#authenticated-workflow-check) opt-in. Use synthetic input and separate model-service verification from project-target access. Distinguish real Codex calls, private gateway calls and simulated transports in compliance records. A completed synthetic run must preserve its outputs and evidence on terminal resume without another agent dispatch.

Keep behavioral evaluation separate from offline regression tests. For explicit model judgment checks, use the [Follow-up evaluation](docs/workflow.md#evaluating-follow-up-decisions) or the [Researcher and Builder evaluation](docs/workflow.md#evaluating-researcher-and-builder). Record the model, the number of cases, the observed decisions and destinations, and an assessment of the reasoning in the dated matrix. Distinguish scripted evidence from actual agent responses.

For changes to core logic, use the relevant tests as a starting point.

| Change | Required coverage |
| --- | --- |
| Verdict or prompt | Compare permitted verdicts with prompt guidance and reject stale evidence after dispatch in `tests/test_evidence.py`. |
| Routing or retries | Check workflow modes, repeated observations, escalation, budget exhaustion and manual follow-ups in `tests/test_routing.py` and `tests/test_workflow.py`. |
| Checkpoints or artifacts | Exercise nested recovery and historical links in `tests/test_publication.py`. Interrupt before and after commits. Verify resume, evidence preservation and absence of duplicate execution in `tests/test_attempts.py` and `tests/test_workflow.py`. |

Update the README when commands, prompts, defaults, workflows, or artifact locations change. Keep this document aligned with the engine's responsibilities and the multi-vendor design rules.

Workflow format 11 commits the review route digest with its transition. Resume compares the saved route and automatic successor with SQLite. Completion binds the canonical patch or the accepted recommendation and validated Builder fingerprint to the checkpoint. Publication checks those inputs before creating or restoring public files.

Verify commits a digest of the checkout identity, verification outcome and structured check results. Implementation retries inherit that digest when reusing checks. Terminal status checks the saved result against the committed routing history before displaying it.

Plan commits its criteria and original report before handing work to the next stage. Validator commits its structured verdict, original report and reconciliation with the routing checkpoint. Solution verdicts carry the Builder fingerprint. Implementation verdicts bind to the committed verification. Review and publication verify the handoff, and invalid historical readback cannot authorize a fresh execution.
