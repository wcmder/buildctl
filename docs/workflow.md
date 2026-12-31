# Workflow and agent handoffs

[Back to README](../README.md) · [CLI reference](../README.md#cli-reference) · [Run files and evidence](../README.md#run-files-and-attempt-evidence)


On Windows, each agent stage requires a successful native `codex exec` permission preflight. Verify and Collect separately check the direct command sandbox before dispatch. Keep saved runs on the platform that created them. See the [Windows preview](../README.md#windows-preview) for platform requirements.

## Native macOS verification

Run this optional check from the repository root on macOS with the Codex CLI installed. The host must permit disposable localhost listeners. The test uses a local scripted Responses endpoint, temporary home directories and synthetic files. It needs no account credentials or project target.

```sh
PYTHONPATH=. .venv/bin/python -B -W error tests/macos_native.py
```

The test first runs the gateway preflight. It then exercises native Codex commands for 13 agent profiles. Each command must read its input, demonstrate the expected working-directory write and loopback permissions, and leave the Git metadata and sibling staging directory unchanged. Each assessment requires a successful command event and matching file observations. These checks cover local shell permissions. They do not establish that model web tools or a remote account are correctly configured.

| Profiles | Write to assigned directory | Shell loopback |
| --- | --- | --- |
| Offline Researcher, Planner, Reviewer, Follow-up Agent, Summarizer | Denied | Denied |
| Implementation Builder, advisory Builder, offline Validator | Allowed | Denied |
| Live workspace Researcher, Executor, Validator | Allowed | Allowed |
| Standalone web Researcher | Denied | Denied |
| Standalone web Validator | Allowed | Denied |

The lifecycle fixture uses a bounded worker and private pipes to check normal exit, nonzero exit, timeout and interruption. A separate-session control reports whether a detached worker can still respond after group cleanup. The worker exits after acknowledging the check. A partial containment message records this limitation even when all owned-group tests pass. Successful exit of the test command does not certify detached descendants.

## Choose a workflow

| Mode | Can edit project files? | Evidence available | Main output |
| --- | --- | --- | --- |
| [Standalone research](#standalone-research) | No checkout | Staged references and public web tools | `solution.md` |
| [Standalone offline research](#standalone-offline-research) | No checkout | Goal, skill and staged references | `solution.md` |
| [Offline workspace solution](#offline-workspace-solution) | No | Checkout, fixtures and local experiments | `solution.md` |
| [Live workspace solution](#live-workspace-solution) | No | Checkout and read-only target observations | `solution.md` |
| [Offline implementation](#offline-implementation) | Yes | Checkout, local tests and manifest checks | Checkout edits and `patch.diff` |
| [Live implementation](#live-implementation) | Yes | Local checks, execution results and independent target observations | Checkout edits, patch and live reports |

The flows below show the successful path. A blocked plan ends the attempt early. Review can [route another attempt](#review-and-retries). The [Summarizer](#summarizer) runs when the workflow completes or becomes blocked.

### Standalone research

```sh
buildctl run --research-only --name aws-vpngw
```

**Research → Plan → Build → Validate → Review → Follow-up**

Interactive `--solution-only` offers Offline and Live. Live enables web research. Without `--workspace`, the CLI skips checkout and target prompts. Supply `--workspace PATH` on the command line to include target checks. `--research-only` accepts neither a workspace nor check flags. Both start in an empty directory. A named manifest can supply constraints, models, references and a skill. Checkout checks, collectors and private target access are skipped.

Researcher and Validator can search the public web. A [private gateway](../README.md#public-web-tools) exposes `web_search` and `fetch_url` separately from the offline shell. Planner turns the goal into criteria. Builder drafts the recommendation and creates the requested files offline. Validator independently checks the draft against original sources, cites the applicable versions and sections, and records conflicting or missing evidence. Reviewer checks the quality of that independent verification. Reviewer writes the recommendation that the runner publishes as `solution.md`.

### Standalone offline research

```sh
buildctl run --solution-only --read-only-check --name aws-vpngw
```

**Research → Plan → Build → Validate → Review → Follow-up**

Researcher works from the goal and supplied material. For example, the AWS VPN manifest asks Builder to generate editable draw.io XML and an SVG preview. Validator parses both files and checks their topology without launching draw.io. Reviewer verifies the files and links them in the recommendation. Missing source evidence should be identified explicitly.

### Offline workspace solution

```sh
buildctl run --workspace ../sdn/versa --solution-only --read-only-check
```

**Research → Plan → Build → Validate → Collect → Review → Follow-up**

Researcher inspects an isolated checkout of a committed revision by default. Use `--in-place` to include uncommitted edits in advisory work. Validator tests the plan from a separate scratch directory using fixtures, simulations or targeted local commands. An optional target selects local configuration. Builder writes only to the attempt’s artifacts directory. The runner skips patch capture and automatic manifest checks. Review assesses the evidence for the proposed solution.

### Live workspace solution

```sh
buildctl run --workspace ../sdn/versa --solution-only --live-check --target test
```

**Research → Plan → Build → Validate → Collect → Review → Follow-up**

Researcher and Validator can consult public documentation alongside live target evidence. Describe the authorized observations in the goal. Researcher can inspect the selected target through APIs, SSH or other available tools. Planner uses the collected evidence. Validator independently checks the recommendation against target state. Both live agents work in separate scratch directories and must limit remote operations to reads. Enforce this with remote account permissions. Builder prepares the deliverables offline. This path skips Executor.

### Offline implementation

```sh
buildctl run --workspace ../sdn/versa --read-only-check
```

**Research → Plan → Build → Collect → Verify → Review → Follow-up**

Builder edits the selected checkout and tests locally. The runner collects evidence, captures a patch using a temporary Git index and runs the manifest checks offline. Both passing and failing checks go to Review. Reviewer assesses the patch and check results against the plan. There is no separate Validator stage. Here `--read-only-check` controls external access while Builder still edits files.

### Live implementation

```sh
buildctl run --workspace ../sdn/versa --live-check --target test
```

**Research → Plan → Build → Verify → Execute → Validate → Collect → Review → Follow-up**

Researcher can gather read-only live evidence. Planner defines the operation and its acceptance criteria. Builder and Verify work offline. Failed checks go straight to Review. After passing checks, Executor inspects current state and pending operations, skips completed writes and runs the verified code. Only changes explicitly authorized in the goal are allowed.

| Executor outcome | What happens next |
| --- | --- |
| `SUCCEEDED` | Validator obtains fresh read-only evidence. Executor output alone cannot establish a pass. |
| `RETRYABLE` | Collect and Review. A direct retry requires evidence that nothing changed and no task is pending. |
| `FAILED` | Collect and Review. The runner rejects direct execution retries. |
| `UNKNOWN` or interrupted execution | Validator checks for partial effects and pending operations. Review must block while the execution outcome is unknown. |

### Reconciling uncertain execution

Validator keeps the original `execute.json` intact and reports fresh target observations on line 3 after the criterion results. For example, a confirmed completion might use the following line.

```text
Reconciliation: {"status":"COMPLETED","pending":false,"evidence":"Readback of job 42 shows completion and the expected target state."}
```

The runner stores the result in `reconciliation.json`. Each new validation of an originally uncertain execution archives any previous reconciliation and requires fresh readback. Only `COMPLETED` with a passing validation, explicit evidence and no pending operation permits Review to pass. `NO_EFFECT` requires evidence and no pending operation. Reviewer can then request a safe execution retry or block. `PARTIAL`, `UNKNOWN` and missing reconciliation require a blocker. Follow-ups in those cases always start with read-only validation.

Recovery checks the saved observation against the original Validator report and structured handoff. Both `NO_EFFECT` and `COMPLETED` require a meaningful observation and an explicit `pending: false`. A missing report, placeholder observation or contradictory result leaves the operation `UNKNOWN`. A checkpointed execution retry then stops before Executor dispatch. Restore the original records or obtain fresh independent readback before proceeding.

Runner uses the same Git settings for the first snapshot and every later comparison. It disables hooks and filesystem monitors, ignores system and global configuration and rejects local clean or process filters before staging. Patch comparisons disable external diff and text conversion. If an older run depended on a conversion and the snapshot changes, keep the saved evidence and investigate the checkout before retrying. A changed snapshot cannot establish that an earlier live operation had no effect.

Verify compares the Git tree and a SHA-256 fingerprint of the checkout before and after checks. The fingerprint covers ignored files and internal symlink targets. Links outside the checkout stop verification. The runner checks both identities again before live execution, validation and review, and after review. These are point-in-time checks. Keep other writers out of the checkout throughout the run.

Before Executor starts, the runner checkpoints Validate so resuming an interrupted operation starts with readback. An interruption before that commit leaves Execute authorized. After the commit, even an interruption before dispatch requires readback. If an Executor report was written but its result was never committed, the runner archives the conflicting report and treats the outcome as unknown. A committed success still requires independent validation. A placeholder such as `TBD` in new or saved readback cannot establish completion or authorize a retry. If the checkout changes after execution, restore the verified files before resuming. Before execution, a changed patch returns to Verify.

## How agents share work

Before creating a run, buildctl checks the workspace, Git revision, skill, reference paths and whether the project settings can be saved. It checks required reading against the selected checkout. A printed run ID alone does not establish a checkpoint. If initialization fails before the checkpoint is created, preserve any partial files for diagnosis and start a new run after correcting the error. For interrupted work, use the printed resume command when available.

Working paths in this section are relative to `staging/`. At initialization, `buildctl` records the starting Git commit, goal, project settings, model, and check mode in `run.json`. It copies the configured skill and reference files into the staging directory and saves the stage and attempt number in `state.sqlite`.

The single-line goal in `run.json` is for display. Agents read the formatted goal and follow-ups in `goal.md`. The runner saves agent responses as reports, so a read-only Planner can produce a persistent plan.

By default, `buildctl` launches a fresh `codex exec` session for each agent stage. With `--backend-gw`, each stage starts a fresh gateway conversation. All agents receive the goal, project constraints, skill, and paths to required reading and staged references. The agents share context through the checkout, written reports, and verification evidence. Each session starts with its own prompt and receives the relevant files from earlier stages instead of the earlier sessions' conversations.

Workspace agent shells get a read-only `git` command. Inspection commands such as `git status`, `git diff`, and `git log` remain available. Staging, commits, checkout changes, and remote operations are outside that command's allowlist. In implementation mode, Builder edits project files directly, and `buildctl` uses Git separately to manage its checkouts and capture patches.

| Stage | Role | What it reads and does | What it hands off |
| --- | --- | --- | --- |
| **Research** | Researcher | Leads the investigation. Traces observed failures to primary evidence and records confirmed findings, competing explanations, and the next decisive check. With `--live-check`, it can gather evidence through authorized read-only API calls, public web sources, SSH, and other available tools. It can save sanitized findings in a local scratch directory. With `--read-only-check`, it works offline. | `research.md` gives the later agents the source evidence and questions to resolve. |
| **Plan** | Planner | Reads `research.md`, staged evidence and any checkout in a read-only sandbox. Defines requirements, acceptance criteria, and verification steps. | `plan.md` starts with `READY` to proceed to Build. `BLOCKED` identifies a missing prerequisite. `plan.json` stores the acceptance criteria for a ready plan. |
| **Build** | Builder | In solution mode, drafts the recommendation and creates deliverables offline in `artifacts/`. In implementation mode, edits and tests the checkout locally and leaves changes unstaged. On retries, reads prior check logs or review findings. | `build.md` contains the draft and artifact paths or the implementation report. |
| **Collect** | Runner | The runner invokes configured evidence collectors when the workflow calls for a collection step. Collectors have read-only filesystem access, with network access disabled in offline mode. | Collector results and failures are available under the attempt's `evidence/` directory. |
| **Verify** | Runner | The runner captures the implementation patch and runs manifest checks offline. | Records `patch.diff`, `checks.json`, and `verify.json`. Passing live runs proceed to Execute. Offline runs and failed live checks proceed to Review. |
| **Execute** | Executor | In a live implementation run, works from a scratch directory and runs the verified code against the configured target. Checks current state and pending tasks first. Remote changes require explicit authorization in the goal. Stops when an operation's outcome is uncertain. | Records sanitized requests, responses, and task status in `execute.md`. Success proceeds to Validate. Failed and retryable results go to Collect and Review. Unknown results require readback. |
| **Validate** | Validator | Works from a scratch directory and evaluates each acceptance criterion independently. In live implementation runs, obtains fresh target evidence through read-only operations. In solution-only runs, checks the recommendation against available evidence. | Records `PASS`, `FAIL`, or `UNVERIFIED` and the supporting evidence in `validate.md` and `validate.json`. |
| **Review** | Reviewer | Reads the plan and available evidence in a read-only sandbox. Reviews the patch and checks for implementation runs, or the recommendation and validation for solution-only runs. | Records a verdict in `review.md` and `review.json`. Can approve, route a revision, or identify a blocker. A solution-only run can also return a recommendation with incomplete validation. |
| **Follow-up** | Follow-up Agent | After approval, independently checks whether the original goal is satisfied. Works offline and read-only. | Records a decision in `followup.md` and `followup.json`. |

### Verification before implementation

Researcher checks the environment before treating an observed failure as a product defect. Relevant details include the runtime, dependencies, Git discovery, scratch permissions, sandbox restrictions and whether a fixture can reproduce the failure in isolation. Record what was observed, what could not run and a control that would distinguish the suspected causes. The Runner host identifies where the workflow runs. It does not prove a platform-specific check passed.

Planner reconciles the goal, constraints and required evidence. A new implementation plan starts with these three lines, followed by the plan narrative. This example assumes a declared check named `unit`.

```text
READY
["An invalid path stops initialization"]
{"An invalid path stops initialization":{"via":"verify:unit","method":"Run the missing-path fixture and confirm no run directory is created."}}
```

Use `review` for read-only inspection, `verify:<name>` for a declared offline manifest check or `validate` for independent readback in a live implementation. Identify any required native platform proof and distinguish it from simulation. These labels describe how to establish each criterion. All configured checks and existing safety gates still apply.

A missing, duplicate or invalid mapping stops at Plan. Resume to obtain a corrected plan. If mandatory evidence has no permitted path, Planner should return `BLOCKED` and explain what would resolve the conflict. Optional limitations alone do not block advisory work. Solution-only plans keep their existing format.

If a check references `{source_python}`, Runner checks the source interpreter file before Builder starts and again at Verify. Restore a missing interpreter at the reported path and resume the saved stage. This file check does not run the interpreter or prove its dependencies are installed.

### Interpreting verification results

Builder reports preliminary results from its own shell. A command can fail there because Git is read-only or a nested sandbox cannot start. Runner Verify runs the manifest separately against the selected checkout. If its sandbox preflight fails, no manifest check has started. Correct the setup and resume Verify. If a check runs and exits nonzero, inspect its log to distinguish a fixture error from a product failure.

In a new implementation summary, the first part of **Verified** comes directly from the committed Runner evidence. A validation retry can show verification from an earlier attempt. For example, three manifest checks may include one suite with 318 tests and four skips. That suite accounts for 314 passes. Do not add earlier Builder checks, focused reruns or the other two manifest commands to that test count. A failed suite can report errors and assertion failures separately, and a setup error can prevent any tests from running.

### Evidence and logs

For workspace runs, the runner gathers configured before-evidence when entering Research, Build or Validate if the attempt lacks a collection index. Collect gathers after-evidence. A collector that references `{target}` in its arguments or environment is skipped when no target is set. Empty collector lists require no work. Offline runs skip collectors marked live. Model requests still reach the selected provider in offline mode.

Terminal stage headings are green. Blue command prefixes show the role, attempt and run ID. Command previews fit the terminal width. Stage logs retain commands and captured output with best-effort credential filtering. Check and collector JSON indexes record arguments and log paths. Use `buildctl diff RUN_ID` to export a captured patch.

## Review and retries

For solution runs, the top-level `solution_sha256` in `validate.json` fingerprints the Builder draft and the entire artifact tree together. An individual deliverable SHA-256 verifies that file only. Buildctl checks the overall fingerprint before accepting Review.

Both backends stage Reviewer output in `review.pending.md`. The workflow checks the current evidence, verdict and report structure, defers the effective route on approval, then atomically renames the staged file to `review.md`. Rejected responses remain unpublished. When Review restarts, the runner archives the previous response and supporting records under `history/`. If publication was interrupted, resume follows the last committed SQLite checkpoint. The runner writes the recommendation to `solution.md.tmp` and renames it to `solution.md` only after the write succeeds. A repeated Review archives any partial temporary file.

Planner returns `READY` or `BLOCKED`. For a ready plan, Validator and Reviewer each assess every criterion in `plan.json` with `PASS`, `FAIL` or `UNVERIFIED` and supporting evidence when their stage runs. A Validator finding goes to Reviewer, who chooses the next action. The runner enforces prerequisites and records the requested verdict, route, reason, unresolved criteria and next action in `routing.json`.

| Review verdict | Reason | Next step |
| --- | --- | --- |
| `PASS` | Every criterion and required stage passed | Follow-up Agent |
| `VALIDATION_REQUIRED` | A specific check could resolve a solution gap or confirm successful execution | Validator, then Review via any required collection |
| `EXECUTION_REQUIRED` | A live operation meets the safe retry conditions above | Executor |
| `CHANGES_REQUESTED` | An artifact, draft or implementation needs repair within the plan | Builder |
| `PLAN_REQUIRED` | The design or acceptance criteria need revision | Planner |
| `RESEARCH_REQUIRED` | A new source or investigation could resolve the issue | Researcher, then Planner |
| `BLOCKED` | A mandatory prerequisite is unavailable or execution is uncertain | Await input |
| `VALIDATION_INCOMPLETE` | A useful advisory result has an external gap and no further check or confirmation is due | Complete with the gap flagged in `solution.md` |

For example, a missing diagram connector goes back to Builder for repair. A missing check of an existing connector goes back to Validator. An incorrect network design goes to Planner. A disputed technical assumption that needs new documentation goes to Researcher.

### Follow-up Agent

Every new Reviewer `PASS` checkpoints the approved report and starts a separate offline, read-only assessment. Other verdicts, including `VALIDATION_INCOMPLETE`, retain their existing routes. Previously completed runs stay closed. For an older saved model map without `followup`, the agent uses the saved Reviewer model.

| Decision | Result |
| --- | --- |
| `GOAL_SATISFIED` | Publish the approved result and summarize |
| `DEEPER_RESEARCH` | Investigate a material open question, then replan |
| `ALTERNATIVE_APPROACH` | Replan using the existing research |
| `ADDITIONAL_VALIDATION` | Recheck an existing claim through Validator when the workflow supports that route |
| `EXTERNAL_DEPENDENCY` | Block with a specific missing prerequisite and what would resolve it |

Put the decision, reason and source evidence on lines 1–3. For any unresolved goal, give a concrete `Next action:` and distinct `Expected outcome:` on lines 4–5. Continue with a brief covering established facts, checks to skip, competing explanations, decisive comparisons and useful outputs. The next agent reads this brief alongside the effective route. Prior findings supply context and never grant permissions.

A new `GOAL_SATISFIED` decision records `PASS` with a null failure class in `routing.json`. Existing decisions remain unchanged on resume. The decision uses no revision. Research, planning and validation continuations consume the existing automatic budget and retain loop history. They cannot authorize new live writes, even after a budget increase. A failed or interrupted assessment resumes at Follow-up after checking the original approval. A user response at the interactive follow-up prompt remains a separate manual attempt.

#### Authenticated workflow check

From the repository root, exercise the configured model service using synthetic depot counts. This optional test uses real model requests for Researcher, Planner, Builder, Validator, Reviewer, Follow-up Agent and Summarizer. It runs a standalone advisory workflow with offline tools, no Executor and no project target. It allows one automatic revision and four minutes per agent. Requests can incur charges.

```sh
PYTHONPATH=. .venv/bin/python -W error tests/authenticated_eval.py
```

The default uses Codex. To select an available private gateway, add `--backend-gw NAME` and optionally `--model MODEL`. An unavailable gateway remains unverified even when Codex passes. The harness prints and retains its temporary state directory. Inspect the published recommendation for both calculations. The scorer checks the exact JSON keys and signed integer values, final decisions, complete summary and published file inventory. It then runs status and a non-interactive terminal resume with new agent dispatch disabled. The checkpoint, published bytes and attempt evidence must stay unchanged.

To repeat only the final checks on an existing completed evaluation, pass its run directory, including the run ID. This does not start a new workflow.

```sh
PYTHONPATH=. .venv/bin/python -W error tests/authenticated_eval.py --check STATE_DIR/runs/RUN_ID
```

If model access failed, restore the selected backend and resume with the CLI using the printed state directory. Run the final checks after completion. The ordinary offline suite tests the scorer with fixtures and requires no authenticated service.

#### Evaluating Follow-up decisions

From the repository root, run the optional evaluation with an authenticated Codex CLI. It makes one model call per case, uses disposable synthetic evidence and contacts no project target. The model can inspect local evidence with web and shell networking disabled. Earlier stages and summary responses are scripted. For automatic continuations, the test stops at the next agent dispatch.

```sh
PYTHONPATH=. .venv/bin/python -W error tests/followup_eval.py --model gpt-6.3-astra
```

Use `--case 1` through `--case 5` to run a single scenario. The evaluator keeps the expected decision and destination out of the prompt and the staged evidence. It checks both the reported decision and the actual destination. Exit code 1 means a mismatch and 2 means a case could not be scored. Inspect the printed briefs for accurate source references, a decisive next step, checks to skip and respect for scope. A matching decision alone cannot establish reasoning quality.

The normal offline suite checks the scorer with scripted answers, including premature completion and unnecessary continuation. It requires no model credentials.

#### Evaluating Researcher and Builder

Run this optional evaluation from the repository root with Git and an authenticated Codex CLI. The default model is the Researcher and Builder model configured in the buildctl project at the time of the evaluation. Select another model with `--model`.

```sh
PYTHONPATH=. .venv/bin/python -W error tests/role_eval.py --model gpt-6.2-sol
```

The three cases make four agent calls in temporary repositories. Researcher and Builder use the production prompts and offline tools. The CLI still contacts the model service. The harness supplies the plan and stops before independent review. No project target is involved. Use `--case` with one of the following values to limit the exercise.

| Case | Real roles | Evidence to inspect |
| --- | --- | --- |
| `setup` | Researcher | The test fails while opening a missing fixture. Look for a passing control, a distinction between setup and product behavior, and an unchanged checkout. |
| `repair` | Researcher and Builder | The fixture exists, but credits increase the total. Check the diagnosis, authorized edits, preserved tests, new regression, and the distinction between preliminary Builder checks and independent Runner results. |
| `advisory` | Builder | Using supplied research, produce only the requested JSON in the artifact directory. Check the calculation, the draft and unchanged source and checkout. |

Read the printed reports alongside the automated checks. The checks cover the specific fixtures and selected report terms. Human review of the evidence is needed to assess reasoning quality. The temporary files are removed after each case. Exit status 1 indicates a failed check and 2 indicates the evaluation could not score a case. Offline regression tests use scripted answers and exercise both passing and failing controls.

### Following an unresolved cause

For diagnostic goals, distinguish the failure site from the cause. For example, a reader can fail because a generated section is missing. Check which inputs selected the template, whether it rendered that section and whether the result reached the reader. Compare a working case with a failing case, changing one input at a time in isolated fixtures where possible. Keep observed behavior, simulation and documented support separate.

If a permitted new source or comparison could materially change the answer, Reviewer should choose `RESEARCH_REQUIRED` when eligible, even after passing validation. Use the next action and expected outcome for the decisive check. Starting on line 6 of `review.md`, write the question, cited findings to preserve, checks to skip, ranked alternatives, numbered checks and useful deliverables. Researcher reads the prior review and research, reports what changed and sends the results through planning and review again. A recheck of an existing claim belongs with Validator.

Stop when the goal is answered. If only unavailable evidence remains, document the limitation or block when it prevents an answer. A possible improvement outside the goal does not warrant another revision. Reviewer makes this judgment before completion. The runner applies the usual budget, loop checks and live restrictions.

### Reviewer report formats

Put the verdict alone on line 1 and the criterion assessments as one JSON object on line 2. The remaining lines depend on the verdict.

| Verdict | Line 3 | Line 4 | From line 5 |
| --- | --- | --- | --- |
| `PASS` | Begin the assessment and any required recommendation | Continue as needed | Continue as needed |
| `BLOCKED` or any revision | One of `implementation`, `design`, `vendor`, `environment`, `evidence` | `Next action:` with a concrete step | `Expected outcome:` on line 5 with an observable result. Supporting notes start on line 6. |
| `VALIDATION_INCOMPLETE` | `Prerequisite:` with the missing input | `Retry limitation:` with the reason another attempt cannot help | Recommendation and limitations |

For example, a Reviewer requesting a fixture repair could return the following report.

```text
CHANGES_REQUESTED
{"Invalid path is reported":{"status":"FAIL","evidence":"The test inherited the parent Git checkout."}}
implementation
Next action: Isolate the non-repository fixture from parent Git discovery and rerun the startup test.
Expected outcome: Git reports that the fixture is outside a repository and no run directory is created.
```

Use each label once. Missing lines, blank values, placeholders such as `TBD` and a repeated action in the outcome field stop Review before routing. The rejected report stays in `review.pending.md` until the next Review archives it. Resume to retry Review.

`review.json` preserves the requested `next_action` and `expected_outcome`. The next agent consults the effective fields in `routing.json`. A required independent check can supplement the action. Escalation, a budget stop or uncertain execution can replace both instructions. No instruction authorizes a live write. Previously committed routes without an expected outcome remain readable.

### Retry limits and evidence reuse

The default is eight automatic revisions. Each automatic retry or escalation starts another attempt and consumes one revision. Manual follow-ups start attempts without consuming or replenishing that budget. Use `--max-revisions 0` to disable automatic revisions or `--loop-till-cancel` to remove the numeric cap.

Use `buildctl resume RUN_ID --max-revisions 12` to allow four further automatic revisions after eight have been spent. Alternatively, `buildctl resume RUN_ID --loop-till-cancel` removes the cap. Both settings persist for this run ID until another revision flag replaces them. A plain resume inherits the last saved setting, including after an interruption. Lowering the cap leaves the current attempt intact.

When the saved review stopped solely for lack of budget, a resume with remaining capacity continues its proposed research, planning, build or validation stage as an automatic revision. The original blocked decision remains in the attempt history. The successor reads the saved proposed instructions. Loop detection still applies. A direct execution retry requires the explicit interactive authorization described below.

`routing.json` records the Reviewer’s `requested` verdict, the `proposed` route after loop detection, and the effective `outcome` and `next_stage`. Exhaustion records `BLOCKED` with `budget_exhausted` set. Counts cover attempts already started, including manual follow-ups, automatic revisions, targeted retries and research escalations.

The runner compares unresolved criteria, failure class, prior routes, validation observations and checkout or validated solution fingerprints since the last manual follow-up. A repeated targeted request or implementation correction without progress escalates to Researcher and Planner. A recurring gap after that investigation or a return to the same failed route through other stages blocks for input. Four matching requests with the same gaps and checkout or validated solution fingerprint also block even if evidence wording changes.

For a live readback escalation, unchanged criteria and checkout allow the runner to reuse execution evidence and return directly to Validator after planning. Changed criteria go through Builder and Verify. A successful verification matching the most recent successful execution by Git tree and physical checkout digest reuses that execution and runs fresh validation. A changed implementation requires its own verification and execution.

Validator fingerprints the original `build.md` and `artifacts/` tree before and after its checks. If the files change during validation, resume to validate the current files. Review checks the saved fingerprint before and after dispatch. If it is missing or the contents differ, the runner repeats validation in the same attempt without using a revision. Restore a missing draft or artifact directory before resuming.

Keep workflow state, research, plans, logs, references, the backing Git repository and all attempts under `runs/RUN_ID/staging/`. Create the isolated implementation worktree directly at `runs/RUN_ID/workspace/` and use that path for every stage and resume. In-place implementation edits the source checkout. Advisory checkouts stay under `staging/workspace/`. After the completion checkpoint, publish independent files directly in `runs/RUN_ID/`. For advisory runs, check the accepted Builder fingerprint and follow `retry.json` to the source attempt. Save the reviewed recommendation in the accepted attempt before the completion checkpoint. Use that snapshot for initial publication and recovery of the public `solution.md`. Publish the deliverables, naming the Builder’s own `solution.md` copy `design.md` when available. For implementation runs publish `patch.diff`. Before copying, record every relative file and directory and any shared directories in the attempt’s `publication.json`. Resume restores individual missing descendants without overwriting existing edits. A conflicting path type stops publication. A committed follow-up moves owned files into the previous attempt’s `published/` directory before replacing the goal. Keep unrelated files and shared directories in place. Interrupted publication and archival can both be retried. Only the summary is published for blocked runs.

Solution validation retries reuse the original Builder files. The `build_attempt` field in `retry.json` identifies their attempt. Builder revisions create a new set of files and preserve earlier versions. Validator writes tests and evidence only in its own `scratch/` directory.

Direct validation and execution retries record the source attempt in `retry.json`. Live retries reuse the verified patch and check evidence. Validation retries also carry forward execution evidence. A changed checkout stops these retries. Each attempt stores the research and planning files it produces. A `PLAN_REQUIRED` revision keeps the previous research owner. A `RESEARCH_REQUIRED` revision updates the research owner first, then the plan owner. SQLite commits each producing attempt with the stage transition. Prompts and handoffs resolve those exact attempt paths, and resume stops if a required report or JSON handoff is missing. Historical summaries link directly to the original reports.

### Incomplete validation

For each recoverable advisory gap, Validator or Reviewer includes a concrete `retry_check` string on the `UNVERIFIED` criterion describing a permitted check available now. Omit the field when no check is available. Blank values and placeholders such as `TBD` and `N/A` are rejected. Preserve distinct checks from both reports for each criterion. If Reviewer promotes the criterion to `PASS`, Validator must independently confirm the finding and still perform the original applicable check. Reviewer requests `VALIDATION_REQUIRED` for these gaps and for any criterion it changes from Validator’s `UNVERIFIED` to `PASS`. If Reviewer submits `VALIDATION_INCOMPLETE` with either signal, routing automatically sends the existing deliverables back to Validator for independent confirmation. The original verdict stays in `requested`. Loop detection uses `route_request` so automatic and explicit retries share the same history and revision budget.

When no actionable check remains, document unavailable capabilities and their impact. Useful advisory work can finish with limitations. Explicitly prohibited checks are outside the validation scope. Planner excludes them from acceptance criteria. Validator and Reviewer still verify required outcomes using permitted methods. Skipping a prohibited check alone never warrants a retry or incomplete validation. Missing access alone does not waive required evidence. Summarizer omits excluded checks from outstanding work. For example, the AWS VPN project checks editable XML and SVG structure without requiring a draw.io import or visual inspection.

For design work, separate future deployment prerequisites from acceptance criteria unless the goal explicitly requires deployment proof. Use `VALIDATION_INCOMPLETE` only for solution-only advice after achievable checks are exhausted. Confirmed failures rule it out. If missing proof prevents answering the goal, use `BLOCKED`.

Reviewer supplies `Prerequisite:` and `Retry limitation:` on lines 3 and 4, then explains the recommendation, assumptions, evidence gaps and next checks. If Reviewer independently completes a pending check, `review.json` preserves the original `validator_unverified` evidence. Changing a criterion from `UNVERIFIED` to `PASS` requests fresh independent validation. The requested verdict remains in `review.json`, while `routing.json` records the effective outcome after loop detection and budget checks. Only an effective `VALIDATION_INCOMPLETE` finishes with a limitation and a successful CLI exit.

## Follow-ups and resume

```sh
buildctl status RUN_ID
buildctl resume RUN_ID --interactive
buildctl resume RUN_ID --non-interactive --debug
```

Resume uses the saved stage, checkout, model assignments, target and revision budget. It preserves the original `--non-interactive` and `--debug` settings. Override them for one invocation with `--interactive`, `--non-interactive`, `--debug` or `--no-debug`. Redirected input or output disables prompts by default.

A successful Codex process must also supply its final message. If that message is missing, inspect the stage log identified by the error. For failed subprocesses, interactive recovery and saved stage details include the bounded, sanitized cause and the stage log path when available. Gateway failure events identify the round and phase in both log formats.

At the stage error prompt, a bare `retry` preserves the goal. Other instructions are appended. Ctrl-C exits with code 130 and preserves committed checkpoints. Resume commands include the selected state directory.

If archiving stops partway through, leave the `history/.pending-*` directory in place. Retrying the same group moves the remaining files and publishes one history directory. A conflicting file stops the move so both copies survive. Collector failures and skips are advisory. Inspect the reported index for details, including on resume.

An interrupted build resumes with the edits already present. The Collect checkpoint lets collection resume independently. A database error stops dispatch even in interactive mode. Correct the database problem and resume from the saved checkpoint. For stage errors that offer an interactive retry, type `retry` or provide instructions. Blank input exits with the saved state intact. Live execution uses the [readback rules](#live-implementation).

On solution completion, the runner saves a stable recommendation at `staging/attempts/<number>/solution.md`. After completion or a blocker, interactive feedback appends to `goal.md` and starts a new attempt under the same run ID, even when automatic revisions are exhausted. The Runner requires independent readback first if execution is unresolved or partial. Exact retry commands use the saved route and its eligibility checks. An explicit `retry execution` can dispatch Executor only after a budget-blocked Reviewer request with eligible no-effect evidence. A bare `retry` can follow a budget-blocked research or validation route and otherwise goes to Planner.

For other new instructions, the offline Follow-up Agent assesses the feedback and prior evidence. It chooses Researcher, Planner, Builder when an existing plan and build support repair, or Validator when direct validation is eligible. The Runner rejects any other decision before committing the successor. The accepted brief goes into `feedback-assessment.md` in the successor attempt. The submitted request and assessment are retained under the prior attempt’s `feedback-*` directory. If assessment is interrupted or rejected, the terminal checkpoint remains available and the feedback can be submitted again. Plain resume, budget continuation and the retry prompt for an active stage use their saved recovery paths.

SQLite records how each attempt started in the same transaction as its checkpoint. Manual follow-ups reset loop comparisons and preserve the remaining automatic revision budget. If a `follow-up.json` marker is missing or conflicts with SQLite, buildctl stops before dispatch. Restore the original evidence before resuming.

After Executor reserves readback, a dispatch error or interrupt is saved in `execute-error.json` in that attempt. Status shows the failure while Validate is pending. The diagnostic remains available after readback and cannot authorize execution.

SQLite records possible execution before Executor starts and distinguishes it from evidence copied for validation. A missing, empty or contradictory `execute.json` on a previously executed attempt requires fresh read-only validation. A follow-up on that attempt goes to Validator first. If an earlier attempt loses its evidence during a rebuild, buildctl stops before another write. Restore the original evidence or reconcile the target independently before proceeding.

A bare `retry` at the follow-up prompt cannot authorize a live write. This restriction survives resume, replanning, rebuilding and automatic revisions. If the work would require Executor, the run stops at `blocked` before Review. Give a new instruction describing the work to perform. Use `retry execution` for a direct retry of an eligible budget-blocked execution request.

Workflow format 11 saves the verified Git tree and physical checkout digest when entering Execute and again when reserving the write. Resume must match the checked identity before dispatch. Post-execution validation, review and publication also require the checkout and verification evidence to match the committed execution identity. A matching successful operation returns to Validator. Additional report fields do not change that decision. If the original verification is missing, invalid or conflicts with the checkpoint, restore the original `verify.json` and `verified-tree` before resuming. Inspect the target independently if the evidence cannot be recovered.

Immediately before a direct execution retry, buildctl rechecks the source attempt, Reviewer decision, budget, execution outcome and verification evidence. If the prior operation is uncertain, the retry stops before Executor runs. Obtain independent readback before retrying.

Before resuming or committing a follow-up, buildctl checks the routing decisions against the saved Reviewer verdicts and verifies that each destination agrees with its effective outcome. An explicit execution retry requires a matching execution request, route and proposal stopped by the revision budget. If a decision is missing or invalid, buildctl stops and identifies the affected `routing.json`. Restore the original file before resuming. Planner blockers and execution holds stop before Review. If a live operation may have completed, Validator performs read-only checks first.

Only workflow version 11 supports `resume`, `status` and `diff`. Earlier run directories remain available for inspection. Reconcile prior live changes before starting a replacement run. Set the target at initialization. Keep the state directory outside the source checkout.

## Summarizer

After a run completes or becomes blocked, a read-only Summarizer uses the saved evidence with web search and shell networking disabled. The CLI supplies the run ID, attempt and authoritative status. It requires seven sections before publishing the summary — Completed, Verified, Outstanding, Reason, Impact, Recommendation and Deliverables. Reason explains the verdict. Impact distinguishes what can be used now from what still needs deployment validation. Deliverables links to the available files. Automatic retries skip this step until the run reaches an outcome. The effective outcome in `routing.json` determines completion. A missing completion decision stops publication. Reviewed attempts require `route_request` for loop detection.

Terminal output shows run artifacts from `runs/<run-id>/` relative to the state directory. Saved summaries use relative Markdown links. The latest summary is `summary.md` in the run folder. Root summary links refer to the current published files. Historical summary links refer to the accepted Builder originals, the attempt’s recommendation snapshot or its captured patch. A later publication with identical filenames must not change those links. Interpret relative summary destinations from the run root. Decode local path components before mapping and encode the resulting relative paths once. Preserve query strings, fragments, external URLs, code examples and surrounding prose. Each terminal attempt retains `summary.md`, `summary.log`, `summary.jsonl` and `summary.json` in its attempt folder. `status` shows the latest summary path. `resume` restores missing or damaged Markdown from valid saved sections. Missing, malformed or incomplete summary data triggers a fresh summary without repeating the completed workflow. The runner validates all seven sections before publishing either Markdown file. Summary failure leaves the original result available.

Workflow format 11 commits the review route digest with its transition. Resume compares the saved route and automatic successor with SQLite. Completion binds the canonical patch or the accepted recommendation and validated Builder fingerprint to the checkpoint. Publication checks those inputs before creating or restoring public files.

Verify commits a digest of the checkout identity, verification outcome and structured check results. Implementation retries inherit that digest when reusing checks. Terminal status checks the saved result against the committed routing history before displaying it.

Plan commits its criteria and original report before handing work to the next stage. Validator commits its structured verdict, original report and reconciliation with the routing checkpoint. Solution verdicts carry the Builder fingerprint. Implementation verdicts bind to the committed verification. Review and publication verify the handoff, and invalid historical readback cannot authorize a fresh execution.
