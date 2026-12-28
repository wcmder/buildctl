# buildctl

`buildctl` is a Python CLI that coordinates AI agents to research questions, design solutions, and implement and verify changes. You can use it to compare technical options, design a network, troubleshoot a deployment, or update application code and infrastructure as code (IaC).

Choose a workflow based on what you want to produce.

| Goal | Start with | Result |
| --- | --- | --- |
| Research a question without a checkout | `buildctl run --research-only` | A reviewed recommendation with sources and open questions in `solution.md`. |
| Design a solution for an existing project | `buildctl run --workspace PATH --solution-only` | A recommendation based on project files and validation evidence. The agents leave the checkout unchanged. |
| Implement and verify a change | `buildctl run --workspace PATH` | Edits in the checkout, a patch, automated check results, and review findings. |

Use the default Codex backend or connect to a [private LLM gateway](#private-llm-gateway) on macOS. Workspace runs can use local checks or inspect a live target. Only the Executor can make remote changes, and the goal must explicitly authorize them.

## Install the local CLI

From the `buildctl` workspace root on macOS or Linux, use Python 3.11 or newer to create a virtual environment and install the CLI in editable mode.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
buildctl --help
```

In a new shell, run `source .venv/bin/activate` again or invoke `.venv/bin/buildctl` directly. You can also run `python3 -m buildctl.cli` from the workspace root without installing the package.

## Standalone research

Run `buildctl run --solution-only` or `buildctl run --research-only` and enter a goal. The default backend requires an authenticated Codex CLI. On macOS, you can instead use `--backend-gw NAME --model MODEL`. Git, a checkout, project, skill, lab and lab credentials are optional. Researcher and Validator use public web search by default. Shell networking stays disabled. Planner and Reviewer work from collected reports.

```sh
buildctl run --research-only --non-interactive --goal "Compare branch enrollment options"
buildctl run --solution-only --project projects/versa.toml
buildctl run --solution-only --read-only-check --skill path/to/SKILL.md
```

Standalone runs use an empty directory inside the run folder. Optional manifests supply constraints, references and a skill. An explicit skill overrides the manifest skill. Checkout reading, checks, SSH settings and collectors are skipped. Use `--solution-only --read-only-check` to disable web search. The result is `.buildctl/runs/RUN_ID/solution.md`. Follow-ups, status and resume use the same run ID.

### Named runs

```sh
buildctl run --solution-only --name ciscosdwan
buildctl run --workspace ../sdn/versa --name branch-pilot
```

The first command loads `projects/ciscosdwan.toml` for advisory research. The second prefers `projects/versa.toml` over `projects/branch-pilot.toml`. If you supply a name and no manifest matches, `buildctl` prints a `[WARNING]` in red on terminals. Standalone research can continue without a manifest. Workspace runs require a manifest. Use the complete printed identifier, such as `ciscosdwan-a1b2c3d4e5f6`, for status, resume and diff. Without `--name`, the run prefix defaults to the manifest’s `name` or, if missing or unsuitable, its filename without `.toml`. For example, `buildctl run --workspace ../sdn/versa` produces `versa-a1b2c3d4e5f6`. Standalone runs without a name or project keep plain 12-character IDs.

## Private LLM gateway

Use an OpenAI-compatible Chat Completions gateway with function calling. For a workspace profile named `office`, run the following with a model ID available on that gateway.

```sh
buildctl run --solution-only --name ciscosdwan --backend-gw office
```

Save the gateway URL in `.buildctl/gateways/office.json` in the buildctl checkout. This directory is ignored by Git and stays in the checkout even when you specify a different `--state-dir`. In macOS Keychain Access, create a generic password with the service and account specified by `keychain_service` and `username`. Store the gateway token as the password. If omitted, the service defaults to `buildctl.gateway` and the username defaults to the profile name (`office` here).

```json
{
  "base_url": "https://gateway.example.org/v1",
  "model": "PRIVATE_MODEL",
  "models": {
    "researcher": "research-model",
    "planner": "reasoning-model",
    "builder": "coding-model",
    "executor": "coding-model",
    "validator": "reasoning-model",
    "reviewer": "reasoning-model",
    "summarizer": "fast-model"
  },
  "keychain_service": "company.llm",
  "username": "user@example.org"
}
```

You can also save or update the token in macOS Keychain with Python’s [keyring CLI](https://keyring.readthedocs.io/en/latest/). In the activated virtual environment, install `keyring` once, then run `set` with the profile’s `keychain_service` and `username` in that order.

```sh
python -m pip install keyring
python -m keyring set company.llm user@example.org
```

Paste the gateway token at the hidden password prompt and press Enter. If you omitted both fields from `office.json`, use `python -m keyring set buildctl.gateway office`.

Replace the example IDs with models served by your gateway. You can include any subset of roles in `models`. For each role, the first available setting wins.

1. `--agent-model ROLE=MODEL`
2. `--model MODEL`
3. Gateway JSON `models` entry for the role
4. Gateway JSON `model`
5. Project TOML `[models]` entry for the role
6. Built-in default `gpt-6.2-sol`

All requests still go to the selected gateway. Set `model` to a private fallback for omitted roles.

Use the API base URL. The client appends `/chat/completions`. For a private certificate authority, add `ca_pem` containing the PEM certificate. Keep the token in Keychain. Run metadata stores the profile name and model choices. Resume reads credentials from Keychain again. Authentication or gateway errors stop the stage without switching providers.

Every agent, including Summarizer, sends its prompt and any tool results to the selected gateway. Gateway mode runs independently of the Codex CLI and uses macOS Keychain and `/usr/bin/sandbox-exec`. The native sandbox enforces stage-specific workspace writes and network access for shell commands, verification checks and evidence collectors. Before creating or resuming a gateway run, buildctl tests all four combinations of write and network access with temporary files and a localhost listener. It checks workspace reads, allowed and denied writes, protection of Git and state directories, and allowed and denied loopback connections. A failed check stops the run before any model request. Standalone gateway research has no built-in web search tool. Provide references for claims requiring external verification.

### List available gateway models

Use the profile name to query `GET /models` with its Keychain token and TLS settings. This works before you choose a model and does not start a run.

```sh
buildctl gateway models office
buildctl gateway models office --json
buildctl gateway models office --debug
```

The command prints sorted, unique model IDs, one per line. Use `--json` for a JSON array. You can combine it with `--debug` because diagnostics go to stderr.

### Troubleshoot gateway connections

If model listing succeeds but a run times out waiting for response headers, test the exact model shown in the failing stage. By default the probe uses the gateway’s Researcher model, then its default model.

```sh
buildctl gateway test office --debug
buildctl gateway test office --model MODEL_ID --timeout 90 --debug
```

The probe sends two short Chat Completions requests, first plain chat and then the same prompt with the agent shell tool advertised. It stops at the first failure. Both requests can consume model quota. The probe sends no project content and executes no tools. If both succeed, compare the run’s model, request size, round number and elapsed time with the probe. A successful second request confirms the server accepted the tool definition. It does not exercise a complete tool call.

On HTTP 401, buildctl displays the sanitized gateway error message when available, clears the cached credential and stops without retrying. After resolving the authentication issue, use `buildctl resume RUN_ID --debug` to resume the saved run with the current Keychain token.

Add `--debug` to a run or resume command to show timestamped diagnostics on stderr. To save them alongside other errors, redirect stderr to a file.

```sh
buildctl run --solution-only --name ciscosdwan --backend-gw office --debug
buildctl resume RUN_ID --debug 2>gateway-debug.log
```

For a timeout, check the last phase logged. Connection and TLS setup happen before sending the request. A delay waiting for response headers occurs after the request was sent. Diagnostics include the hostname, port, sandbox checks, Keychain lookup status, stage, model, HTTP status and timings. They omit tokens, prompts and response bodies.

## Model setup by role

Use a `[models]` table in the project TOML to assign a model to each agent. This example matches `projects/ciscosdwan.toml`.

```toml
[models]
researcher = "gpt-6.1-sol"
planner = "gpt-6.3-astra"
builder = "gpt-6.2-sol"
executor = "gpt-6.2-sol"
validator = "gpt-6.3-astra"
reviewer = "gpt-6.3-astra"
summarizer = "gpt-6.3-astra"
```

With the default Codex backend, omitted roles use `gpt-6.2-sol`. To change just the Planner for one run, use the role name `planner`.

```sh
buildctl run --solution-only --name ciscosdwan --agent-model planner=gpt-6.2-sol
```

With `--backend-gw`, configure `model` or `models` in the gateway JSON or supply `--model`. In this example, the Planner uses `PRIVATE_PLANNER_MODEL` and all other agents use their assignments configured in `office.json`. Replace the placeholder with a model ID served by that gateway.

```sh
buildctl run --solution-only --name ciscosdwan --backend-gw office \
  --agent-model planner=PRIVATE_PLANNER_MODEL
```

## CLI reference

| Command | What it does |
| --- | --- |
| `buildctl run --workspace PATH` | Start a new run. Interactive setup asks for the goal and check mode when omitted. |
| `buildctl status RUN_ID` | Show the saved stage, attempt number, run directory, and outcome details. For a blocked or completed run it also shows the full path to the relevant artifact. |
| `buildctl resume RUN_ID` | Continue an interrupted run from its saved stage with its existing goal, checkout, model, check mode, and revision limit. |
| `buildctl diff RUN_ID` | Write the current attempt's captured patch to standard output. The patch becomes available after verification captures it. Use `> proposed.patch` to save a copy. |
| `buildctl --help` | List commands and global options. Use `buildctl COMMAND --help` for options on a specific command. |

`--state-dir PATH` is a global option. Put it before the command and reuse it with `status`, `resume`, and `diff` for the same run. The default is `.buildctl` relative to the current directory. Run data goes in `PATH/runs/RUN_ID`. If the state directory is missing, `run` prints a `[WARNING]` in red on terminals and creates it.

### `run` options

| Option | Behavior |
| --- | --- |
| `--workspace PATH` | Optional for solution-only runs. Select the source Git repository. In-place runs require its repository root. |
| `--name NAME` | Prefix the run ID with `NAME-`. Use 1–64 letters, digits, underscores or hyphens, starting with a letter or digit. |
| `--project PATH` | Explicit manifest. Otherwise look for `projects/<workspace-name>.toml`, then `projects/<name>.toml` relative to the current directory. |
| `--goal TEXT` | Provide the work to do. Interactive setup prompts when this is omitted. |
| `--target TEXT` | Set the target context and `{target}` placeholder for evidence collectors. Skips the interactive target prompt. |
| `--research-only` | Standalone solution with public web search. |
| `--skill PATH` | Optional standalone Markdown instructions. |
| `--solution-only` | Research, plan, validate, and review a recommendation without editing the target checkout. |
| `--interactive` | Use terminal prompts. This is the default. |
| `--non-interactive` | Require `--goal` and a check mode on the command line. For a live check, pass `--target` and describe the operation in the goal. |
| `--in-place` | Edit and verify in the source checkout at its current `HEAD`. This is the default and requires a clean working tree and index. |
| `--isolated` | Edit and verify in a separate checkout. |
| `--ref REF` | Select the starting commit. Defaults to `HEAD`. Use `--isolated` to select a different commit. |
| `--read-only-check` | Use local tests and simulated responses with agent web tools and command network access disabled. The builder can still edit project files. |
| `--live-check` | Enable live research and validation, plus authorized execution in implementation runs. Interactive setup prompts for the target. |
| `--backend-gw NAME` | Select a named private gateway for every role. Set `model` or `models` in the gateway JSON or pass `--model MODEL`. |
| `--model MODEL` | Override all manifest models. The fallback is `gpt-6.2-sol`. |
| `--agent-model ROLE=MODEL` | Override one role, even with `--model`. Repeat for multiple roles. |
| `--timeout SECONDS` | Set the timeout for each agent session. Defaults to 1200 seconds. Manifest checks have their own timeouts. |
| `--max-revisions COUNT` | Cap automatic revisions after the initial build. Defaults to 8. Use `0` to disable automatic revisions. |
| `--loop-till-cancel` | Remove the automatic revision cap. A successful run, a planner blocker, a runner error, or Ctrl+C can still end the loop. |

Choose one option from each pair if you specify it explicitly: `--interactive` or `--non-interactive`, `--in-place` or `--isolated`, `--read-only-check` or `--live-check`, and `--max-revisions` or `--loop-till-cancel`.

## Run the Versa project

Workspace runs require Git. The default backend also requires an authenticated Codex CLI. `buildctl` looks for `codex` on `PATH` first. On macOS, it can also use the CLI bundled with the Codex extension in the standard VS Code extensions directory. The example assumes that the Versa Git repository is at `../sdn/versa` and already has an executable `.venv/bin/python`. The manifest uses Versa's virtual environment for validation dependencies and imports Versa source from the run checkout.

From this repository:

```sh
buildctl run --read-only-check \
  --workspace ../sdn/versa \
  --goal 'Describe the Versa change and the behavior it should preserve'
```

By default, `buildctl` looks for `projects/<workspace-name>.toml` relative to the directory where you run it. For `../sdn/versa`, that is `projects/versa.toml`. Use `--project PATH` to select a different manifest.

The CLI prints a run ID during initialization. The project’s `[models]` table maps researcher, planner, builder, executor, validator, reviewer and summarizer to model IDs. Unspecified roles use `gpt-6.2-sol`. Resuming uses the saved assignments. See `projects/ciscosdwan.toml` for an example. Use `--model` to override it and `--timeout` to set the per-agent limit in seconds (the default is 1200). Add draft documents to the manifest's `references` if the agents need to read them.

```sh
buildctl status RUN_ID
buildctl resume RUN_ID
buildctl diff RUN_ID > proposed.patch
```

With the default settings, run these commands from the same directory so they find `.buildctl/runs`. To store runs elsewhere, put `--state-dir PATH` before the subcommand and use the same path for follow-up commands. The CLI stores runs under `PATH/runs`.

## Work directly in the Versa checkout

The example edits and verifies directly in `../sdn/versa`. You can watch the changes from your existing Versa editor as the builder works. Start with a clean working tree and index at the current Versa `HEAD`. Run from the `buildctl` directory, or set `--state-dir` to a path outside Versa. You can spell out the default with `--in-place`.

Builder edits remain in the Versa working tree after completion or interruption. Use `git -C ../sdn/versa status` to see the working tree and `buildctl diff RUN_ID` to export the captured patch after verification. Keep the checkout available to the run until it completes, including when resuming. The Versa manifest still runs the offline test suite in this mode.

Add `--isolated` to build and verify in a separate checkout of a committed revision. It starts at `HEAD` by default, and `--ref` selects a different commit. The separate checkout contains the files tracked at that commit, and the run stores its proposed changes as a patch.

If the source checkout has uncommitted changes, interactive setup offers an isolated checkout before asking for the goal or check mode. Choose it to continue from the committed revision, or decline to exit without creating a run. For a noninteractive run with local changes, specify `--isolated` explicitly.

Each workspace run requires a check mode. Offline mode disables agent shell networking, web search and external integrations. The selected backend still connects to its model service. Live mode enables targeted investigation and validation. Only Executor may make live changes explicitly authorized in the goal. Automated checks always run offline for new runs.

Interactive setup is the default. The CLI shows the workspace, project manifest, checkout mode, and agent model before asking for the goal and check mode. To start a run at the terminal, use:

```sh
buildctl run --workspace ../sdn/versa
```

Edit the goal directly in the terminal. Enter submits, Shift+Enter adds a line, and the arrow keys move between lines. If your terminal sends Shift+Enter as plain Enter, use Ctrl+J for a newline. Press Enter at the check mode prompt to use read-only simulation. For an offline check, you can enter an optional target such as `test` or `dev` to identify the local configuration the agents should consult. In an isolated checkout, that configuration needs to be present at the selected commit or available as a staged reference. For live verification, describe the operation in the goal and enter the required target when prompted. Press Ctrl+C to cancel setup before a run is created. For scripts, pass `--non-interactive`, `--goal`, and a check mode flag. For a noninteractive live check, pass `--target test` or another configured identifier and describe the operation in the goal.

When an interactive run completes or is blocked, it asks for follow-up feedback using the same multiline editor. Type what still needs fixing and press Enter to continue under the same run ID and in the same checkout. The run can return to Research, Plan, or Build depending on the previous outcome. Follow-up attempts are available even after the automatic revision budget is exhausted. Press Enter on a blank follow-up to exit.

## Workflow and agent handoffs

The `goal` field in `run.json` displays a single line. Every run stores the original formatted goal and subsequent instructions in `goal.md`.

At initialization, `buildctl` records the starting Git commit, goal, project settings, model, and check mode in `run.json`. It copies the configured skill and reference files into the run directory and saves the stage and attempt number in `state.sqlite`.

| Workflow | Stage order |
| --- | --- |
| Offline implementation | Research → Plan → Build → Verify → Review |
| Live implementation | Research → Plan → Build → Verify → Execute → Validate → Review |
| Offline solution | Research → Plan → Validate with local evidence → Review |
| Live solution | Research → Plan → Validate with read-only live evidence → Review |

By default, `buildctl` launches a fresh `codex exec` session for each agent stage. With `--backend-gw`, each stage starts a fresh gateway conversation. All agents receive the goal, project constraints, skill, and paths to required reading and staged references. The agents share context through the checkout, written reports, and verification evidence. Each session starts with its own prompt and receives the relevant files from earlier stages instead of the earlier sessions' conversations.

Agent shells get a read-only `git` command. Inspection commands such as `git status`, `git diff`, and `git log` remain available. Staging, commits, checkout changes, and remote operations are outside that command's allowlist. The builder still edits project files directly, and `buildctl` uses Git separately to manage its checkouts and capture patches.

| Stage | Role | What it reads and does | What it hands off |
| --- | --- | --- | --- |
| **Research** | Researcher | Inspects the checkout and references for relevant source files, API versions, and open questions. With `--live-check`, it can gather evidence through authorized read-only API calls, public web sources, SSH, and other available tools. It can save sanitized findings in a local scratch directory. With `--read-only-check`, it works offline. | `research.md` gives the later agents the source evidence and questions to resolve. |
| **Plan** | Planner | Reads the checkout, `research.md`, and staged evidence in a read-only sandbox. Defines requirements, acceptance criteria, and verification steps. | `plan.md` starts with `READY` to proceed to Build or, for a solution-only run, Validate. `BLOCKED` identifies a missing prerequisite. `plan.json` stores the acceptance criteria for a ready plan. |
| **Build** | Builder | Uses workspace-write access to implement and test the accepted plan locally and leaves changes unstaged. On retries, reads prior check logs or review findings. | The modified checkout and `attempts/<number>/build.md` record the implementation. |
| **Collect** | Runner | The runner invokes configured evidence collectors when the workflow calls for a collection step. Collectors have read-only filesystem access, with network access disabled in offline mode. | Collector results and failures are available under the attempt's `evidence/` directory. |
| **Verify** | Runner | The runner captures the implementation patch and runs manifest checks offline. | Records `patch.diff`, `checks.json`, and `verify.json`. Passing live runs proceed to Execute. Offline runs and failed live checks proceed to Review. |
| **Execute** | Executor | In a live implementation run, works from a scratch directory and runs the verified code against the configured target. Checks current state and pending tasks first. Remote changes require explicit authorization in the goal. Stops when an operation's outcome is uncertain. | Records sanitized requests, responses, and task status in `execute.md`. Success proceeds to Validate. Failure proceeds to evidence collection and Review. |
| **Validate** | Validator | Works from a scratch directory and evaluates each acceptance criterion independently. In live implementation runs, obtains fresh target evidence through read-only operations. In solution-only runs, checks the recommendation against available evidence. | Records `PASS`, `FAIL`, or `UNVERIFIED` and the supporting evidence in `validate.md` and `validate.json`. |
| **Review** | Reviewer | Reads the plan and available evidence in a read-only sandbox. Reviews the patch and checks for implementation runs, or the recommendation and validation for solution-only runs. | Records a verdict in `review.md` and `review.json`. Can approve, route a revision, or identify a blocker. A solution-only run can also return a recommendation with incomplete validation. |

Terminal stage headings are green. Blue command prefixes include the role, attempt and run ID, for example `[researcher (attempt 1) - 967efa2dfa2e]`. Evidence collectors and automated checks use the same format. `verify` identifies the automated check stage. The terminal shows commands as single-line previews sized to the current terminal width, including the stage prefix and their exit status when they finish. Full agent commands remain in the stage logs, with credential filtering applied. Full automated check and collector arguments are recorded in their JSON indexes. Command output stays in the stage logs next to the corresponding reports. The verification stage captures the patch using a temporary Git index, so it leaves the checkout's staging area alone. If the patch changes before or during review, the runner sends it back through verification. `buildctl diff RUN_ID` exports the current attempt's captured patch once it exists.

### How check mode affects the handoff

Live Researcher, Executor and Validator sessions work in separate scratch directories and read the selected checkout. For SSH research, select the configured host with `--target` or at the interactive prompt and describe the authorized reads in the goal. Researcher and Validator must use read-only remote operations. Enforce that limit with remote account permissions. The Builder works offline in the checkout. Planner and Reviewer use local evidence.

The Planner records acceptance criteria in `plan.json`. Validator and Reviewer report PASS, FAIL or UNVERIFIED with evidence for each criterion. A failed check, failed execution, missing required validation or unresolved criterion prevents approval. The runner checks the recorded outcomes. Reviewer assesses whether the cited observations actually prove the result.

### Research a solution without implementing it

```sh
buildctl run --workspace ../sdn/versa --solution-only --read-only-check
```

This mode runs Research → Plan → Validate → Review. It can read an in-place checkout with uncommitted changes. Use `--isolated` to base the recommendation on a committed revision instead. In the offline example above, Research, Plan, and Review have read-only access, and Validate uses a separate scratch directory for experiments. It checks the proposed solution against local evidence and any targeted tests it can run from scratch. This mode skips Build, patch capture, and automatic `[[checks]]` execution.

With `--live-check`, Research and Validate get network access for the read-only operation specified in the goal. Its commands and findings go into `attempts/<number>/validate.log` and `validate.md`. Review can request more research or a revised plan. When review passes, `buildctl status` prints the state-relative path to the final `solution.md` in the run folder.

### Targeted retries

Reviewer should request another attempt when a specific check can still resolve a gap. Use the following routes across projects and checkout modes.

| Verdict | Condition | Next stage |
| --- | --- | --- |
| `VALIDATION_REQUIRED` | A solution needs another check, or successful live execution needs independent readback | Validator, then Review |
| `EXECUTION_REQUIRED` | Live checks passed locally and Executor reported `RETRYABLE` for a transient failure with no change applied and no pending operation | Executor, then Validator on success |
| `RESEARCH_REQUIRED` | A specific new source could resolve the issue, or a repeated implementation fix needs root cause analysis | Researcher, then Planner |
| `BLOCKED` | A required prerequisite is unavailable, execution remains uncertain, or the same retry stalls | Await user input |

Each targeted retry consumes one revision and creates a new attempt. `retry.json` identifies the previous attempt. Live retries reuse the verified patch and automated check evidence. Validation retries also retain the successful execution report. A changed checkout stops the retry. Executor must reconcile current state before writing. Its assessment of remote state depends on project evidence. Unknown or partial outcomes cannot request direct execution retries.

For design recommendations, keep future deployment checks separate from acceptance criteria unless explicitly required by the goal. For incomplete validation, Reviewer must provide `Prerequisite:` and `Retry limitation:` on lines 3 and 4 before the recommendation. Explain which external input, permission or resource prevents further progress and why another attempt would not help. For advisory solution-only goals, a supported recommendation can finish with `VALIDATION_INCOMPLETE` when a check remains unverified, including when all research criteria pass but live confirmation is pending. The terminal and `solution.md` flag incomplete validation. This completes the research and exits successfully. The report must identify assumptions, evidence gaps and next checks. If Reviewer completes a pending check, `review.json` records the updated assessment alongside the original `validator_unverified` evidence. The overall outcome stays incomplete. Confirmed failures cannot use this outcome in structured runs. If the goal explicitly requires unavailable proof, Review should return `BLOCKED`. Request more research only when another source could resolve the question. Implementation runs still require full verification.

### Revisions, follow-ups, and resuming

New runs use workflow version 2. Existing runs retain their saved stage sequence and access model. Start a new run to use Executor. Review can return design errors to Plan with `PLAN_REQUIRED`. For vendor or evidence gaps, request Validation when a specific check is available. The runner compares consecutive verdicts, failure classes and unresolved criteria. A repeated implementation failure gets one research escalation. Repeated requests with the same gaps then stop for new input. Each structured review records the requested verdict, effective route, reason, unresolved criteria and next action in `routing.json`.

Before starting Executor, the runner checkpoints Validate. After an interruption, resume performs independent read-only reconciliation. An unknown or partial execution result requires readback and a blocked review. Follow-ups on that attempt repeat readback only.

- **Automatic revision.** After a failed check, Review must choose `CHANGES_REQUESTED` for a known implementation fix, `RESEARCH_REQUIRED` for missing evidence or an invalid assumption, or `BLOCKED` for a confirmed external prerequisite. The runner rejects `PASS` while checks fail. Only `CHANGES_REQUESTED` automatically returns directly to Build. When a review finding needs new evidence or invalidates an assumption, `RESEARCH_REQUIRED` starts another Research → Plan → Build cycle with the prior review, evidence, and checkout edits available. The runner archives the previous research and plan under their attempt number. Either route consumes one automatic revision. The default budget is eight after the initial build. Set `--max-revisions 0` to disable automatic revisions or use `--loop-till-cancel` to remove the revision cap. Without a cap, the run can still finish successfully, stop on a planner blocker or runner error, or be interrupted with Ctrl+C. `resume` keeps the saved revision setting.
- **Interactive follow-up.** After `complete` or `blocked`, the interactive prompt can append your feedback to `goal.md`. Later agents receive the accumulated instructions. A URL or a phrase such as `new evidence`, `new logs`, `research` or `investigate` routes feedback to Research. Otherwise, exhausted targeted retries return to their requested stage, planner blockers and solution-only follow-ups return to Plan, and implementation changes return to Build. Uncertain executions take precedence. The checkout and run ID stay the same, and earlier reports and patches remain available under their attempt numbers.
- **Resume after interruption.** `buildctl resume RUN_ID` retries the saved stage with the original goal and settings. A separate `collect` checkpoint after offline Build, failed Execute or Validate lets interrupted evidence collection resume without repeating the completed agent. An interrupted build starts from the edits already in the checkout. `resume` remembers `--non-interactive` and `--debug` from the original run. Override them for one invocation with `--interactive`, `--non-interactive`, `--debug` or `--no-debug`. Redirected input or output disables prompts by default. Older runs without saved flags default to prompts in a terminal and diagnostics off. After a stage error, type `retry` or enter instructions to retry that stage. Blank input exits with the saved state intact. Ctrl+C still interrupts a running stage.

Older live runs without a recorded target can use `buildctl resume RUN_ID --target NAME` once. A saved target cannot be changed. Keep the state directory outside the source checkout.

### Summarizer

After a run completes or becomes blocked, a read-only Summarizer uses the saved evidence with web search and shell networking disabled. The CLI supplies the run ID, attempt and authoritative status. It requires seven sections before publishing the summary — Completed, Verified, Outstanding, Reason, Impact, Recommendation and Deliverables. Reason explains the verdict. Impact distinguishes what can be used now from what still needs deployment validation. Deliverables links to the available files. Automatic retries skip this step until the run reaches an outcome. The original verdict and result are authoritative.

Terminal output shows run artifacts from `runs/<run-id>/` relative to the state directory. Saved summaries use relative Markdown links. The latest summary is `summary.md` in the run folder. Each terminal attempt retains `summary.md`, `summary.log` and `summary.json` in its attempt folder. `status` shows the latest summary path. `resume` reuses a saved summary or generates a missing one without repeating the completed workflow. Summary failure leaves the original result available.

## Run files and attempt evidence

Runs are stored under `.buildctl/runs/RUN_ID/` by default. Start with the latest attempt's `review.md` to understand its outcome, then read `build.md` or `validate.md` for the supporting evidence. Execution logs contain the commands and responses behind those reports. Available files depend on the workflow and how far the run progressed.

### Shared files in the run folder

| File or folder | Purpose |
| --- | --- |
| `run.json` | Saved goal, source path, starting commit, model, project settings, check mode, workflow, and revision budget. |
| `state.sqlite` | Current stage, attempt number, and status detail used by `status` and `resume`. |
| `research.md` | Latest research findings, sources, and open questions. |
| `plan.md` | Latest plan, including the planner's `READY` or `BLOCKED` verdict. |
| `research.log`, `plan.log` | Execution transcripts for the latest research and planning sessions. |
| `solution.md` | Final recommendation written when review passes in `--solution-only` mode. |
| `goal.md` | Original goal, multiline follow-ups and retry instructions in order by attempt. Older runs import `follow-up.md` once on resume and retain the old file. |
| `skill.md` | Copy of the configured project skill taken during initialization. |
| `references/` | Copies of the manifest's configured references taken during initialization. |
| `attempts/` | Reports and evidence grouped by attempt number. |
| `repository/`, `workspace/` | The clone and detached worktree created by an isolated run. In-place runs use the source checkout. |
| `patch.index` | Temporary Git index the runner uses to capture proposed changes. |
| `lock` | Run execution lock for isolated and solution-only runs. In-place implementation runs use a lock in the source repository's Git directory. |

### Files under `attempts/<number>/`

| File or folder | Purpose |
| --- | --- |
| `execute.md`, `execute.log` | Live operation and transcript. |
| `<stage>.json` | Machine-readable outcomes. Shared research and plan outcomes live in the run folder until archived. Validation and review include per-criterion evidence. |
| `routing.json` | Revision route and failure class. |
| `research-scratch/`, `execute-scratch/`, `scratch/` | Working directories for live Research, Execute, and Validate, respectively. |
| `build.md` | Builder's local implementation report. |
| `build.log` | Builder's execution transcript and command output. |
| `validate.md` | Validator's findings, checks, outcomes, and remaining uncertainties for live implementation or solution-only runs. |
| `validate.log` | Validator's execution transcript and command output. |
| `review.md` | Independent review findings and the verdict that determines completion or revision. |
| `review.log` | Reviewer's execution transcript. |
| `patch.diff` | Proposed changes relative to the run's starting commit, captured during implementation verification. |
| `checks.json` | Automated check arguments, exit codes or execution errors, and log paths. |
| `checks/<name>.log` | Output from a manifest check. |
| `verified-tree` | Git tree identifier used to detect changes to the patch after verification. |
| `research.md`, `plan.md` | Archived shared reports when a revision returns to Research or Plan. |
| `scratch/` | Validator experiments and supporting artifacts, such as scripts, sanitized responses, or local reproduction results. Filenames inside this directory are chosen by the agent. |
| `evidence/{before,after}/index.json` | Collector names, commands, UTC timestamps, outcomes, and output log paths. |
| `evidence/{before,after}/<name>.log` | Output captured from a configured evidence collector. |

Planner follow-ups archive the prior reports and logs under the old attempt and start a new attempt. When a stage repeats in the same directory, previous agent reports and logs, checks, or collector snapshots move into a unique subdirectory of `history/` beside those artifacts.

Keep secrets in credential stores or inherited environment variables. The runner rejects recognized credential arguments and sensitive manifest environment keys. It filters common credential patterns and known secret environment values from displayed agent commands, retained text logs, and agent reports. This is best-effort. Collectors must sanitize output at the source. Git patches, copied references, and agent-created scratch files are outside this filter.

For example, `attempts/9/scratch/validate_local.py` might reproduce a suspected rendering defect, while `attempts/9/validate.md` explains its result. Inspect the report to determine what a scratch artifact establishes.

Implementation runs finish with a path to the successful attempt's `patch.diff`. Solution-only runs finish with a path to the run folder's `solution.md`. A blocked run prints the relevant planner report, check results, or review report. Existing files in a blocked attempt remain available for investigation.

### Where to find the final files

| Run mode | Location of the complete final files |
| --- | --- |
| `--in-place` (default) | In the original target workspace. For example, an edited Versa guide is at `../sdn/versa/docs/tool-flow-guide.md`. |
| `--isolated` | In `.buildctl/runs/RUN_ID/workspace/`. For example, the edited guide is at `.buildctl/runs/RUN_ID/workspace/docs/tool-flow-guide.md`. |
| `--solution-only` | The final recommendation is `.buildctl/runs/RUN_ID/solution.md` after review passes. |

`patch.diff` records the implementation changes relative to the starting commit. The complete edited files remain in the applicable checkout. These example run paths use the default state directory. `--state-dir PATH` places run artifacts under `PATH/runs/RUN_ID/`.

## Add a project

### Collect diagnostic evidence

SSH connection locations belong in each project manifest. For example, Versa uses:

```toml
[ssh]
config = "{source}/env/{target}/versa.json"
section = "director"
```

A Cisco project can supply its own config path and section. The helper accepts `--config PATH` and optional `--section NAME` (including dotted nested sections). The connection can have `host`, `username`, and `port` directly, or an `ssh` mapping containing those fields. It can also derive the host from a connection `url`. Passwords use an environment reference such as `"password": {"env": "LAB_SSH_PASSWORD"}`. SSH askpass reads the variable without placing its value in command arguments or the temporary helper file. The project path supports `{source}`, `{workspace}`, and `{target}`. An omitted SSH configuration uses the alias mapping below.

Live researchers, executors and validators can use a general SSH investigation helper. Configure an existing SSH alias with `export BUILDCTL_SSH_TEST=director-test` or `export BUILDCTL_SSH_DEV=director-dev`. The agent receives the helper's absolute path and selects diagnostic commands according to the failure. For manual use from the buildctl directory, run:

```sh
.venv/bin/python -m buildctl.ssh_investigate test -- ls /opt/versa/vnms/etc/conf/mastertemplates/sdwan/
```

The helper accepts a target and a remote command with arguments. It supports investigating source, logs, generated artifacts, and system status. SSH uses existing keys, strict known-host verification, no agent forwarding, and a 60-second timeout. Arguments are shell-quoted before transmission. The helper executes the supplied command, so use a restricted remote account to enforce read-only access. Validators must always use read-only remote operations. Only an implementation Executor can make changes explicitly authorized in the goal. Commands and output appear in the agent log, and agents save sanitized supporting evidence under the attempt folder. Offline agent shells cannot connect through this helper. A target is mapped through `BUILDCTL_SSH_<TARGET>`, with hyphens converted to underscores.

Both implementation and solution-only runs support optional `[[evidence_sources]]` entries. Collectors run before Research (or before Build or Validate on retries that skip Research) and again after offline Build, failed Execute or Validate. Each attempt keeps separate snapshots under `attempts/<number>/evidence/before/` and `after/`, with command arguments, UTC collection time, exit status, errors, and log paths in `index.json`. Collection failures become evidence for investigation. A sandbox startup failure stops the stage.

The Versa manifest includes `schema-inventory` for local schema versions and `director-health` for the existing read-only doctor report. The health collector uses the selected checkout's code with the original source workspace's lab configuration. Select a lab directory name such as `test`, `dev`, or `prod` through the prompt or `--target`. Live runs require a target. Project manifests can declare a top-level `target_aliases` mapping. The Versa project sets `target_label_suffix = "lab"`, so labels such as `prod lab` resolve to `prod`. It accepts any valid lab identifier and loads `env/<target>/versa.json` from the source workspace. Adding a lab requires its workspace configuration only. The saved target and connection placeholders use the canonical identifier. The optional top-level manifest list `live_targets` restricts valid identifiers before a run starts. Offline mode skips it. These collectors provide schema and connectivity evidence. Deployment errors, generated JSON, and vendor renderer files still require environment-specific collection commands or staged reference files.

```toml
[[evidence_sources]]
name = "deployment-error"
argv = ["{source}/.venv/bin/python", "{source}/scripts/collect_deployment_error.py"]
live = true
timeout = 60
```

This example requires a project-specific collection script. Configure collectors to emit sanitized task errors, generated output, or selected renderer excerpts through read-only operations. Credentials should come from existing credential lookups. Collector output is saved verbatim, so the collector must remove secrets before printing. Arguments support `{source}` and `{workspace}`, and `env` works as it does for checks. Collector names must be unique across checks and evidence sources.

Collectors have read-only local filesystem access. During offline runs, sources marked `live = true` are skipped and other collectors run without network access. During live runs, collectors can use the network and must perform only the authorized read operations. A local read-only sandbox cannot restrict what a remote API account may change, so use read-only remote credentials where available.

Research receives the collected evidence and prior review findings. It traces failures through generated output to source and compares working equivalents. Builder or Validator reproduces suspected corrections in scratch space and records relevant input cases. Review can return unexplained failures to Research. These handoffs support investigating vendor defects in both workflows. Configure the actual Director collection commands for your environment before relying on this evidence path.

Copy `projects/versa.toml` and select a skill, required repository reading, local reference paths, project constraints, and validation commands. Skill and reference paths are relative to the manifest. Required reading is relative to the committed checkout. The engine copies the skill and references into the run at initialization. Stage Versa API references under `docs/versa/reference/`, or point the manifest to a specific draft or reference directory elsewhere.

Declare at least one check with a unique `name` and a nonempty `argv` array. Each check runs from the worktree. Arguments and `env` overrides can use `{workspace}` for the worktree and `{source}` for the original checkout. Each check defaults to a 300-second timeout, configurable with `timeout`.

Manifest checks run in a no-network sandbox for both check modes. The Versa manifest runs the synthetic unit suite. Live Director readback belongs to Validator.
