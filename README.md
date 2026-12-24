# buildctl

`buildctl` runs a goal-driven IaC development workflow in your existing Git checkout by default. The Python CLI orchestrates individual Codex sessions for research, planning, building, and review. The verification stage runs the project's declared commands and records their results.

## Install the local CLI

From the `buildctl` workspace root on macOS or Linux, use Python 3.11 or newer to create a virtual environment and install the CLI in editable mode.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
buildctl --help
```

In a new shell, run `source .venv/bin/activate` again or invoke `.venv/bin/buildctl` directly. You can also run `python3 -m buildctl.cli` from the workspace root without installing the package.

## CLI reference

| Command | What it does |
| --- | --- |
| `buildctl run --workspace PATH` | Start a new run. Interactive setup asks for the goal and check mode when omitted. |
| `buildctl status RUN_ID` | Show the saved stage, attempt number, run directory, and outcome details. For a blocked or completed run it also shows the full path to the relevant artifact. |
| `buildctl resume RUN_ID` | Continue an interrupted run from its saved stage with its existing goal, checkout, model, check mode, and revision limit. |
| `buildctl diff RUN_ID` | Write the current attempt's captured patch to standard output. The patch becomes available after verification captures it. Use `> proposed.patch` to save a copy. |
| `buildctl --help` | List commands and global options. Use `buildctl COMMAND --help` for options on a specific command. |

`--state-dir PATH` is a global option. Put it before the command and reuse it with `status`, `resume`, and `diff` for the same run. The default is `.buildctl` relative to the current directory. Run data goes in `PATH/runs/RUN_ID`.

### `run` options

| Option | Behavior |
| --- | --- |
| `--workspace PATH` | Required. Select the source Git repository. In-place runs require its repository root. |
| `--project PATH` | Select a manifest. The default is `projects/<workspace-name>.toml` relative to the current directory. |
| `--goal TEXT` | Provide the work to do. Interactive setup prompts when this is omitted. |
| `--target TEXT` | Set the target context and `{target}` placeholder for evidence collectors. Skips the interactive target prompt. |
| `--solution-only` | Research, plan, validate, and review a recommendation without editing the target checkout. |
| `--interactive` | Use terminal prompts. This is the default. |
| `--non-interactive` | Require `--goal` and a check mode on the command line. For a live check, pass `--target` and describe the operation in the goal. |
| `--in-place` | Edit and verify in the source checkout at its current `HEAD`. This is the default and requires a clean working tree and index. |
| `--isolated` | Edit and verify in a separate checkout. |
| `--ref REF` | Select the starting commit. Defaults to `HEAD`. Use `--isolated` to select a different commit. |
| `--read-only-check` | Use local tests and simulated responses with agent web tools and command network access disabled. The builder can still edit project files. |
| `--live-check` | Enable builder network access and run the live operation described in the goal. Interactive setup prompts for the target. |
| `--model MODEL` | Select the Codex model for all agent stages. Defaults to `gpt-6.2-sol`. |
| `--timeout SECONDS` | Set the timeout for each agent session. Defaults to 1200 seconds. Manifest checks have their own timeouts. |
| `--max-revisions COUNT` | Cap automatic revisions after the initial build. Defaults to 8. Use `0` to disable automatic revisions. |
| `--loop-till-cancel` | Remove the automatic revision cap. A successful run, a planner blocker, a runner error, or Ctrl+C can still end the loop. |

Choose one option from each pair if you specify it explicitly: `--interactive` or `--non-interactive`, `--in-place` or `--isolated`, `--read-only-check` or `--live-check`, and `--max-revisions` or `--loop-till-cancel`.

## Run the Versa project

You need Git and an authenticated Codex CLI. `buildctl` looks for `codex` on `PATH` first. On macOS, it can also use the CLI bundled with the Codex extension in the standard VS Code extensions directory. The example assumes that the Versa Git repository is at `../sdn/versa` and already has an executable `.venv/bin/python`. The manifest uses Versa's virtual environment for validation dependencies and imports Versa source from the run checkout.

From this repository:

```sh
buildctl run --read-only-check \
  --workspace ../sdn/versa \
  --goal 'Describe the Versa change and the behavior it should preserve'
```

By default, `buildctl` looks for `projects/<workspace-name>.toml` relative to the directory where you run it. For `../sdn/versa`, that is `projects/versa.toml`. Use `--project PATH` to select a different manifest.

The CLI prints a run ID during initialization. New runs use `gpt-6.2-sol` for agent stages by default. Use `--model` to override it and `--timeout` to set the per-agent limit in seconds (the default is 1200). Add draft documents to the manifest's `references` if the agents need to read them.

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

Each new run requires one check mode. Use `--read-only-check` for local tests and simulations. This disables shell networking, web search, browser tools, and external integrations for agents. The verification commands also run in a no-network sandbox. Codex still connects to its service to run the agents. The builder can still edit project files. Use `--live-check` to enable builder network access and have it run a live test. Describe the operation to validate in the goal. A live Versa test requires a reachable Director, a configuration, and access to credentials from the builder's runtime. The reviewer checks the builder's live evidence, and automated verification runs the commands in `[[checks]]` in either mode. `resume` uses the mode saved with the run.

Interactive setup is the default. The CLI shows the workspace, project manifest, checkout mode, and agent model before asking for the goal and check mode. To start a run at the terminal, use:

```sh
buildctl run --workspace ../sdn/versa
```

Edit the goal directly in the terminal. Enter submits, Shift+Enter adds a line, and the arrow keys move between lines. If your terminal sends Shift+Enter as plain Enter, use Ctrl+J for a newline. Press Enter at the check mode prompt to use read-only simulation. For an offline check, you can enter an optional target such as `test` or `dev` to identify the local configuration the agents should consult. In an isolated checkout, that configuration needs to be present at the selected commit or available as a staged reference. For live verification, describe the operation in the goal and enter the required target when prompted. Press Ctrl+C to cancel setup before a run is created. For scripts, pass `--non-interactive`, `--goal`, and a check mode flag. For a noninteractive live check, pass `--target test` or another configured identifier and describe the operation in the goal.

When an interactive run completes or is blocked, it asks for follow-up feedback using the same multiline editor. Type what still needs fixing and press Enter to continue under the same run ID and in the same checkout. The run can return to Research, Plan, or Build depending on the previous outcome. Follow-up attempts are available even after the automatic revision budget is exhausted. Press Enter on a blank follow-up to exit.

## Workflow and agent handoffs

At initialization, `buildctl` records the starting Git commit, goal, project settings, model, and check mode in `run.json`. It copies the configured skill and reference files into the run directory and saves the stage and attempt number in `state.sqlite`.

Research → Plan → Build → Verify → Review

`buildctl` launches a fresh `codex exec` session for each agent stage. All agents receive the goal, project constraints, skill, and paths to required reading and staged references. The agents share context through the checkout, written reports, and verification evidence. Each session starts with its own prompt and receives the relevant files from earlier stages instead of the earlier sessions' conversations.

Agent shells get a read-only `git` command. Inspection commands such as `git status`, `git diff`, and `git log` remain available. Staging, commits, checkout changes, and remote operations are outside that command's allowlist. The builder still edits project files directly, and `buildctl` uses Git separately to manage its checkouts and capture patches.

| Stage | What it reads and does | What it hands off |
| --- | --- | --- |
| **Research** | A read-only agent inspects the checkout and references for relevant source files, API versions, and open questions. | `research.md` gives the later agents the source evidence and questions to resolve. |
| **Plan** | A read-only agent reads `research.md` and defines the requirements, affected files, acceptance criteria, and verification steps. | `plan.md` begins with `READY` to start the build or `BLOCKED` to record a prerequisite the user needs to resolve. |
| **Build** | A workspace-write agent reads `research.md` and the accepted `plan.md`, then edits the checkout without committing. On a later attempt it receives a pointer to the previous attempt's check logs or review findings. | The modified checkout and `attempts/<number>/build.md` record the implementation. In live mode the builder also records the live command, result, and any blocker there. |
| **Verify** | The Python runner captures the proposed patch relative to the starting commit and executes the manifest's `[[checks]]` in the checkout. | `attempts/<number>/patch.diff`, `checks.json`, and individual check logs record what was tested. Review receives both passing and failing results. |
| **Review** | A separate read-only agent reads the research, plan, captured patch, check results, and relevant logs. In live mode it also reads the builder's live evidence. | `attempts/<number>/review.md` begins with `PASS` to complete the run, `CHANGES_REQUESTED` to fix the implementation, or `RESEARCH_REQUIRED` to investigate a finding and revise the plan. |

Terminal headings and command prefixes show agent roles such as `planner`, `builder`, and `validator`. `verify` identifies the automated check stage. The terminal shows commands as single-line previews capped at 180 characters and their exit status when they finish. Full agent commands remain in the stage logs, with credential filtering applied. Full automated check and collector arguments are recorded in their JSON indexes. Command output stays in the stage logs next to the corresponding reports. The verification stage captures the patch using a temporary Git index, so it leaves the checkout's staging area alone. If the patch changes before or during review, the runner sends it back through verification. `buildctl diff RUN_ID` exports the current attempt's captured patch once it exists.

### How check mode affects the handoff

With `--read-only-check`, agents use local tests and simulations. The builder can still edit files. With `--live-check`, research and planning use local evidence to prepare the live check. The builder gets network access and tests the target and credentials when it runs the requested operation against the proposed code. The reviewer evaluates the builder's recorded result. Automated verification runs the manifest's commands in both modes. For Versa, the configured command runs the synthetic unit suite, so the builder's live result appears in `build.md` and its log unless the manifest also declares a live check.

### Research a solution without implementing it

```sh
buildctl run --workspace ../sdn/versa --solution-only --read-only-check
```

This mode runs Research → Plan → Validate → Review. It can read an in-place checkout with uncommitted changes. Use `--isolated` to base the recommendation on a committed revision instead. Research, Plan, and Review have read-only access, and Validate uses a separate scratch directory for experiments. It checks the proposed solution against local evidence and any targeted tests it can run from scratch. This mode skips Build, patch capture, and automatic `[[checks]]` execution.

With `--live-check`, Validate gets network access for the read-only operation specified in the goal. Its commands and findings go into `attempts/<number>/validate.log` and `validate.md`. Review can request more research or a revised plan. When review passes, `buildctl status` prints the absolute path to the final `solution.md` in the run folder.

### Revisions, follow-ups, and resuming

- **Automatic revision.** After a failed check, Review must choose `CHANGES_REQUESTED` for a known implementation fix, `RESEARCH_REQUIRED` for missing evidence or an invalid assumption, or `BLOCKED` for a confirmed external prerequisite. The runner rejects `PASS` while checks fail. Only `CHANGES_REQUESTED` automatically returns directly to Build. When a review finding needs new evidence or invalidates an assumption, `RESEARCH_REQUIRED` starts another Research → Plan → Build cycle with the prior review, evidence, and checkout edits available. The runner archives the previous research and plan under their attempt number. Either route consumes one automatic revision. The default budget is eight after the initial build. Set `--max-revisions 0` to disable automatic revisions or use `--loop-till-cancel` to remove the revision cap. Without a cap, the run can still finish successfully, stop on a planner blocker or runner error, or be interrupted with Ctrl+C. `resume` keeps the saved revision setting.
- **Interactive follow-up.** After `complete` or `blocked`, the interactive prompt can append your feedback to `follow-up.md`. Later agents receive a pointer to that file. The run returns to Plan after a planner blocker, to Research after an exhausted research request, or to Build after other outcomes. The checkout and run ID stay the same, and earlier reports and patches remain available under their attempt numbers.
- **Resume after interruption.** `buildctl resume RUN_ID` retries the saved stage with the original goal and settings. A separate `collect` checkpoint after Build or Validate lets interrupted evidence collection resume without repeating the completed agent. An interrupted build starts from the edits already in the checkout. `resume` runs without the interactive follow-up prompt. A run already marked `complete` or `blocked` reports that state and exits on resume.

Older live runs without a recorded target can use `buildctl resume RUN_ID --target NAME` once. A saved target cannot be changed. Keep the state directory outside the source checkout.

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
| `follow-up.md` | Accumulated user feedback from the interactive follow-up prompt. |
| `skill.md` | Copy of the configured project skill taken during initialization. |
| `references/` | Copies of the manifest's configured references taken during initialization. |
| `attempts/` | Reports and evidence grouped by attempt number. |
| `repository/`, `workspace/` | The clone and detached worktree created by an isolated run. In-place runs use the source checkout. |
| `patch.index` | Temporary Git index the runner uses to capture proposed changes. |
| `lock` | Run execution lock for isolated and solution-only runs. In-place implementation runs use a lock in the source repository's Git directory. |

### Files under `attempts/<number>/`

| File or folder | Purpose |
| --- | --- |
| `build.md` | Builder's implementation report, including live check results when requested. |
| `build.log` | Builder's execution transcript and command output. |
| `validate.md` | Solution-only validator's findings, checks, outcomes, and remaining uncertainties. |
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

Live builders and validators can use a general SSH investigation helper. Configure an existing SSH alias with `export BUILDCTL_SSH_TEST=director-test` or `export BUILDCTL_SSH_DEV=director-dev`. The agent receives the helper's absolute path and selects diagnostic commands according to the failure. For manual use from the buildctl directory, run:

```sh
.venv/bin/python -m buildctl.ssh_investigate test -- ls /opt/versa/vnms/etc/conf/mastertemplates/sdwan/
```

The helper accepts a target and a remote command with arguments. It supports investigating source, logs, generated artifacts, and system status. SSH uses existing keys, strict known-host verification, no agent forwarding, and a 60-second timeout. Arguments are shell-quoted before transmission. The helper executes the supplied command, so use a restricted remote account to enforce read-only access. Validators must always use read-only remote operations. Only an implementation Builder can make changes explicitly authorized in the goal. Commands and output appear in the agent log, and agents save sanitized supporting evidence under the attempt folder. Offline agent shells cannot connect through this helper. A target is mapped through `BUILDCTL_SSH_<TARGET>`, with hyphens converted to underscores.

Both implementation and solution-only runs support optional `[[evidence_sources]]` entries. Collectors run before Research (or before Build or Validate on retries that skip Research) and again after Build or Validate. Each attempt keeps separate snapshots under `attempts/<number>/evidence/before/` and `after/`, with command arguments, UTC collection time, exit status, errors, and log paths in `index.json`. Collection failures become evidence for investigation. A sandbox startup failure stops the stage.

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

Codex agents use read-only mode for research, planning, and review, and workspace-write mode for building. Project constraints guide agents. During `--read-only-check`, validation commands run in the no-network sandbox. During `--live-check`, manifest checks run as local subprocesses with the invoking user's permissions. The current Versa manifest configures one validation command, the synthetic unit suite. To verify live Director readback, configure an explicit live check or run one separately.
