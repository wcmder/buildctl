# buildctl

`buildctl` is a Python CLI that coordinates AI agents to research questions, design solutions, and implement and verify changes. You can use it to compare technical options, design a network, troubleshoot a deployment, or update application code and infrastructure as code (IaC).

**Platform support** — macOS supports workflow execution. The Windows preview includes CLI and workflow adapters with a mandatory native Codex preflight at dispatch. Linux is unsupported.

Choose a workflow based on whether you want advice or code changes, then choose which sources the agents can use.

| Goal | Start with | Result |
| --- | --- | --- |
| Research without a checkout · Offline | `buildctl run --solution-only --read-only-check` | A reviewed `solution.md` based on your goal, local references and simulations. |
| Research without a checkout · Live | `buildctl run --solution-only --live-check` or `buildctl run --research-only` | A reviewed `solution.md` with public web sources. No private target access. |
| Design for a project · Offline | `buildctl run --workspace PATH --solution-only --read-only-check` | A `solution.md` based on checkout files, fixtures and local experiments. |
| Design for a project · Live | `buildctl run --workspace PATH --solution-only --live-check --target NAME` | A `solution.md` informed by project files, web research and read-only target checks. |
| Implement a change · Offline | `buildctl run --workspace PATH --read-only-check` | Checkout edits, `patch.diff`, local check results and review findings. |
| Implement a change · Live | `buildctl run --workspace PATH --live-check --target NAME` | Checkout edits, `patch.diff`, local checks, an execution report and independent target validation. |

**Which files can change?** Solution-only runs leave the project checkout unchanged and publish independent copies of final deliverables directly in `.buildctl/runs/RUN_ID/`. The original evidence stays under `staging/`. Implementation runs can edit the checkout even with `--read-only-check`. Workspace runs default to `--isolated`, which creates a separate checkout of a committed revision. Use `--in-place` to work directly in the source checkout.

**Which systems can agents reach?** Offline disables agent web and target access. The selected model backend still receives requests. Live enables web research and, with a workspace, checks against `--target NAME`. Only the Executor can make remote changes, and the goal must explicitly authorize them.

Use the default Codex backend or connect to a [private LLM gateway](#private-llm-gateway) on macOS. For interactive mode selection, omit the check flag from `--solution-only` or a workspace command. The `--research-only` shortcut always selects standalone Live and skips that prompt.

See [Workflow and agent handoffs](docs/workflow.md) for the stage sequence in each mode, what each agent produces, and how validation findings trigger retries. The [architecture review](docs/architecture.md) describes the state machine and safety rules.

To test the configured backend without a project or lab, use the [authenticated workflow check](docs/workflow.md#authenticated-workflow-check). It makes real model requests with synthetic inputs and verifies publication and terminal resume.

## Install the local CLI

Install **Python 3.11 or newer** with `venv` and `pip` on macOS. The editable install below installs `prompt-toolkit>=3.0.43,<4` automatically.

Choose one backend before running agents.

| Backend | Required software and setup |
| --- | --- |
| Default Codex | An authenticated Codex CLI. Make `codex` available on `PATH`. `buildctl` can also detect the CLI bundled with the Codex VS Code extension. |
| [Private LLM gateway](#private-llm-gateway) | macOS with Keychain, `/usr/bin/security`, `/usr/bin/sandbox-exec` and `/bin/sh`. Configure a gateway profile and store its token in Keychain. This backend runs without Codex CLI. The Python `keyring` package is optional for saving the token. |

Additional tools depend on the workflow.

- **Workspace runs** require Git on `PATH` and any tools used by the project's checks and evidence collectors. Standalone research and solution runs work without Git.
- **SSH checks** require the OpenSSH client (`ssh`) and a trusted host key for the target.

From the `buildctl` workspace root, create a virtual environment and install the CLI in editable mode.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
buildctl --help
```

In a new shell, run `source .venv/bin/activate` again or invoke `.venv/bin/buildctl` directly. To run from source without installing the package, install `prompt-toolkit` in the virtual environment and run `python -m buildctl.cli` from the workspace root.

### Windows preview

The initial validation target is Windows 11 x64 with a standard user account and a local NTFS checkout. Use PowerShell and Python 3.11 or newer. The Windows package also requires `distlib` for the native Git launcher.

```powershell
py -3 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -e .
& .\.venv\Scripts\buildctl.exe --version
& .\.venv\Scripts\buildctl.exe --help
```

Use locally available Python packages when installing offline. Windows discovery expects `codex.exe` and, for a workspace agent, `git.exe` in absolute directories on `PATH`. Agent dispatch uses Codex’s elevated Windows sandbox mode and runs a scripted `codex exec` preflight for the stage’s permissions. The preflight uses a disposable checkout and a loopback Responses fixture without account credentials. Checks and collectors use their own direct-command preflights. A missing dependency, unavailable loopback listener, denied Job Object assignment or failed sandbox probe stops the affected operation. On lock contention, wait for the process that owns the run lock to exit before resuming.

Windows checkout verification rejects reparse points such as junctions and symbolic links, special files and case-insensitive filename collisions. Keep the state directory and checkout on local, drive-qualified paths and resume saved runs on the platform that created them. The private gateway uses macOS Keychain and `sandbox-exec`. The Windows SSH adapter is limited to OpenSSH aliases, keys and an SSH agent with a trusted host key. Password askpass requires POSIX.

Native Windows installation, interactive PowerShell, Job Object cleanup, filesystem handling and Codex sandbox enforcement still require verification. A minimum supported Codex version has yet to be established. See the [Windows CI checklist](docs/windows-preview.md) and [compliance records](docs/compliance/) for local and simulated evidence.

## Standalone research

Run `buildctl run --solution-only` to choose a check mode.

1. **Offline** uses local files, staged references and simulated checks.
2. **Live** enables public web research for Researcher and Validator. Without `--workspace`, Live uses the web only and skips workspace and target prompts.

Standalone runs default to Live. Workspace runs default to Offline and ask for a target in Live mode. Use `--read-only-check` or `--live-check` to skip mode selection. For an explicit live target, supply `--workspace PATH --live-check --target NAME`. The `--research-only` shortcut runs standalone Live web research.

The default backend requires an authenticated Codex CLI. On macOS, you can instead use `--backend-gw NAME --model MODEL`. Git, a checkout, project, skill, lab and lab credentials are optional. Researcher and Validator use public web search by default. Shell networking stays disabled. Planner and Reviewer work from collected reports.

```sh
buildctl run --research-only --non-interactive --goal "Compare branch enrollment options"
buildctl run --solution-only --project projects/versa.toml
buildctl run --solution-only --read-only-check --skill path/to/SKILL.md
```

Standalone runs use an empty workspace under `staging/`. Builder prepares the draft and files inside the current attempt. Validator independently checks them and reports defects for Builder to correct. Optional manifests supply constraints, references and a skill. An explicit skill overrides the manifest skill. Checkout reading, checks, SSH settings and collectors are skipped. Use `--solution-only --read-only-check` to disable web search. The result is `.buildctl/runs/RUN_ID/solution.md`. Follow-ups, status and resume use the same run ID.

### Named runs

```sh
buildctl run --solution-only --name ciscosdwan
buildctl run --workspace ../sdn/versa --name branch-pilot
```

The first command loads `projects/ciscosdwan.toml` for advisory research. Both `ciscosdwan.toml` and `aws-vpngw.toml` require `--solution-only` because they declare no implementation checks. The second prefers `projects/versa.toml` over `projects/branch-pilot.toml`. If you supply a name and no manifest matches, `buildctl` prints a `[WARNING]` in red on terminals. Standalone research can continue without a manifest. Workspace runs require a manifest. Use the complete printed identifier, such as `ciscosdwan-a1b2c3d4e5f6`, for status, resume and diff. Without `--name`, the run prefix defaults to the manifest’s `name` or, if missing or unsuitable, its filename without `.toml`. For example, `buildctl run --workspace ../sdn/versa` produces `versa-a1b2c3d4e5f6`. Standalone runs without a name or project keep plain 12-character IDs.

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
  "requests_per_minute": 120,
  "tokens_per_minute": 500000,
  "models": {
    "researcher": "research-model",
    "planner": "reasoning-model",
    "builder": "coding-model",
    "executor": "coding-model",
    "validator": "reasoning-model",
    "reviewer": "reasoning-model",
    "followup": "reasoning-model",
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

Every agent, including Summarizer, sends its prompt and any tool results to the selected gateway. Gateway mode runs independently of the Codex CLI and uses macOS Keychain and `/usr/bin/sandbox-exec`. The native sandbox enforces stage-specific workspace writes and network access for shell commands, verification checks and evidence collectors. Before creating or resuming a gateway run, buildctl tests all four combinations of write and network access with temporary files and a localhost listener. It checks workspace reads, rejects reads outside the approved paths, and verifies write and loopback restrictions. Gateway agent shell tools read only the run files, selected checkout, source virtual environment, and required system tools. They use a scratch home, so they cannot use the operator’s ambient SSH configuration or credential files. Trusted manifest commands retain their separate sandbox policy. A failed check stops the run before any model request.

### Gateway rate limits

Set `requests_per_minute` and `tokens_per_minute` to positive integers in the profile JSON. The defaults are 120 requests and 500,000 tokens per rolling 60 seconds. All local runs using the same profile share a ledger in `.buildctl/gateways/NAME.usage.sqlite`. It stores request IDs, times and token counts. Model listing consumes a request. Chat and diagnostic calls consume both budgets.

Before sending a chat request, buildctl encodes the JSON payload once, estimates one input token per three UTF-8 bytes of that request body and reserves up to 8,192 additional tokens (10% of the minute budget at most). It replaces the estimate with `usage.total_tokens` when available. Actual usage can differ from the estimate. Other clients, machines and profiles have separate counters even if they share a gateway key.

When capacity runs low, the rate limiter closes the SQLite connection before waiting. It reopens the database and checks shared usage again after each wait. Waiting counts toward the existing timeout. A single oversized request or a wait longer than the remaining timeout stops with an explanation. Use `--debug` to see reservations, waits and reported usage.

### Public web tools

In standalone research and live workspace runs, gateway Researcher and Validator can call two tools through the Python runner. Standalone shell networking stays disabled. Use `--solution-only --read-only-check` for offline research with local references.

| Tool | Behavior |
| --- | --- |
| `web_search` | Sends a search query to DuckDuckGo’s HTML endpoint or, when `BUILDCTL_BRAVE_API_KEY` is set, the [Brave Search API](https://api-dashboard.search.brave.com/documentation/services/web-search). Returns up to eight titles and URLs. |
| `fetch_url` | Retrieves public HTTPS text or HTML on port 443. Checks destinations on each redirect, limits downloads to 4 MiB and returns up to 24,000 characters of text. The remaining stage budget caps the HTTP exchange after connecting across redirects, including a trickling response. |

These tools make requests from the machine running buildctl. The search provider receives query terms and the destination site receives the requested URL. The model receives the resulting evidence. The gateway token stays with the configured model endpoint. Search providers may return challenges or limit requests. Supply primary documentation URLs in the goal for direct retrieval, or stage local references for offline use.

Validator independently checks material claims against primary sources and direct observations. Reviewer assesses those checks before approval. The runner lists the verdicts permitted by the saved evidence and checks the evidence again when Reviewer responds. Missing evidence should be marked `UNVERIFIED` and contradictions should be documented.

### List available gateway models

Use the profile name to query `GET /models` with its Keychain token and TLS settings. This works before you choose a model and does not start a run.

```sh
buildctl gateway models office
buildctl gateway models office --json
buildctl gateway models office --debug
```

The command prints sorted, unique model IDs, one per line. Use `--json` for a JSON array. You can combine it with `--debug` because diagnostics go to stderr.

### Troubleshoot startup

If buildctl reports that no run directory was created, correct the input and repeat `run`. Check the workspace path and whether `--ref` resolves to a commit there. For manifest errors, check the indicated field. Quote TOML dates and times if they should be saved as strings.

A failure during checkout or initialization can leave a partial run. Buildctl preserves these files and prints the directory. If there is no checkpoint, correct the problem and start a new run. After an interruption, buildctl checks the saved settings and checkpoint before printing a resume command with the original `--state-dir`.

### Troubleshoot saved runs

If `status`, `resume` or `diff` reports invalid saved settings or a damaged checkpoint, preserve the run directory. Restore the original files from a consistent backup before resuming. A malformed evidence message identifies the affected file. Avoid editing checkpoint values or deleting execution records. A potentially completed live operation still requires independent readback.

If Codex exits successfully without a final message, buildctl identifies the stage, attempt and retained log. For a subprocess failure, `status` and interactive recovery include the stage, attempt, exit code or timeout, up to 1,024 characters of sanitized diagnostic text and the stage log path when available. Codex combines standard error with its event stream, so buildctl uses the latest failure or diagnostic event when separate stderr is unavailable.

When a command and a log write both fail, buildctl reports the command failure and warns about the affected files. Diagnostics filter recognized credential values. Keep credentials out of command arguments and sanitize tool output at its source.

### Troubleshoot SQLite errors

A database error during a stage stops the run. If the workflow database remains writable and the stage has not advanced, `status` shows the latest error. A failure to record that detail produces a separate warning.

If you see `attempt to write a readonly database`, check the operation, SQLite error code and file path in the message. The run checkpoint is `PATH/runs/RUN_ID/staging/state.sqlite` under the selected state directory. Gateway accounting uses `.buildctl/gateways/NAME.usage.sqlite` in the buildctl checkout even when `--state-dir` points elsewhere.

The user running buildctl needs write access to the database and its parent directory for SQLite journal files. Keep both on writable local storage. Avoid moving or syncing active database files. After correcting access, use `buildctl status RUN_ID` and `buildctl resume RUN_ID --debug` with the original state directory. Preserve both databases.

### Troubleshoot gateway connections

If model listing succeeds but a run times out waiting for response headers, test the exact model shown in the failing stage. By default the probe uses the gateway’s Researcher model, then its default model.

```sh
buildctl gateway test office --debug
buildctl gateway test office --model MODEL_ID --timeout 1.5 --debug
```

The default timeout is 1 minute per probe. The probe sends two short Chat Completions requests, first plain chat and then the same prompt with the agent shell tool advertised. It stops at the first failure. Both requests can consume model quota. The probe sends no project content and executes no tools. It uses the same response checks as a stage. Blank replies, malformed tool arguments and calls to tools that were not advertised fail the probe. If both succeed, compare the run’s model, request size, round number and elapsed time with the probe. A successful second request confirms the server accepted the tool definition. It does not exercise a complete tool call.

Recovery messages and retry prompts appear in red on terminals. Set `NO_COLOR=1` to disable highlighting. Redirected diagnostics and saved stage logs stay plain text.

If the gateway returns `finish_reason=length`, Builder discards the truncated response and asks for smaller tool calls and a shorter report. It allows two recovery requests per Builder session within the same timeout and rate limits. Completed tool results stay in the conversation. Truncated commands never run. If the limit persists, check the model’s output and context limits before using `buildctl resume RUN_ID --debug`. Increasing the timeout does not increase the token limit.

On HTTP 429 (Too Many Requests), buildctl shows the model or endpoint, the sanitized gateway error and the `Retry-After` delay or date when supplied. The agent log records the failed round. A 429 alone does not identify whether requests, tokens, concurrency or another quota caused the rejection. The stage stops without an automatic retry. Wait for capacity, then run `buildctl resume RUN_ID --debug`.

On HTTP 401, buildctl displays the sanitized gateway error message when available, clears the cached credential and stops without retrying. After resolving the authentication issue, use `buildctl resume RUN_ID --debug` to resume the saved run with the current Keychain token.

For other HTTP failures, buildctl reports the status and any valid `Retry-After` hint. It extracts only recognized error fields from a JSON object. Network and response parsing failures identify the request phase. The agent’s `.log` and `.jsonl` files record the failed round, phase and error category. A retry hint does not trigger a new request.

Public web tools distinguish DNS, TLS, timeout, connection, HTTP and parsing failures. HTTP failures include the status and any valid retry hint. Error results omit response bodies.

Add `--debug` to a run or resume command to show timestamped diagnostics on stderr. To save them alongside other errors, redirect stderr to a file.

```sh
buildctl run --solution-only --name ciscosdwan --backend-gw office --debug
buildctl resume RUN_ID --debug 2>gateway-debug.log
```

On macOS, buildctl starts agent commands, gateway shell commands, checks and collectors in their own process groups. Cleanup stops the group after success, failure, timeout or interruption. A worker that starts a separate session can outlive that cleanup. Keep background work in the owned group or use a supervisor that owns its lifecycle. Check remote state independently if a command might have changed a target. See [native macOS verification](docs/workflow.md#native-macos-verification).

To retry an interrupted Builder with an hour per agent, use `buildctl resume RUN_ID --timeout 60 --debug`. The override applies only to this invocation. Each agent gets a fresh budget covering all model requests, rate-limit waits and tools. The gateway recalculates the remaining time before sending the request, waiting for headers and reading the response body. A deadline also interrupts a slow response even when the server keeps sending chunks. Builder restarts from its saved stage with existing files and a fresh conversation.

For a timeout, check the last phase logged. Connection and TLS setup happen before sending the request. A delay waiting for response headers occurs after the request was sent. Diagnostics include the hostname, port, sandbox checks, Keychain lookup status, stage, model, HTTP status and timings. They omit tokens, prompts and response bodies.

## Timeouts, size limits, and quotas

CLI timeout values are in **minutes**. Project manifest command timeouts are in **seconds**. KiB and MiB use binary units. The tables distinguish configurable defaults, fixed limits, and values that come from the provider or operating system.

### Timeouts and timing

| Operation | Default or fixed limit | How it applies |
| --- | --- | --- |
| Agent stage | **30 minutes** by default | `buildctl run --timeout MINUTES` sets the per-agent budget. Resume uses the saved budget unless given `--timeout MINUTES` for that invocation. Gateway model requests, tools, and quota waits share the stage budget. |
| Automated manifest check | **300 seconds** per command by default | Set `timeout` in each `[[checks]]` entry. |
| Evidence collector | **60 seconds** per command by default | Set `timeout` in each `[[evidence_sources]]` entry. |
| Gateway model list | **30 seconds** fixed | The `gateway models` request uses this budget and has no timeout override. |
| Gateway test | **1 minute per probe** by default | Set `gateway test NAME --timeout MINUTES`. The plain chat and tool-advertising probes have separate budgets. |
| Keychain credential lookup | **30 seconds** fixed | Applies to the Keychain subprocess when the gateway token is loaded. |
| Gateway HTTP error body | **3 seconds** maximum | Error details also share the remaining request budget. |
| Public HTTPS fetch or search fetch | **15 seconds** maximum socket idle timeout | The connection timeout is capped by the remaining budget. After connecting, an absolute deadline covers request, headers, and body across redirects. DNS and TLS setup follow the connection behavior described above. |
| SQLite quota transaction | **5 seconds** maximum busy timeout per SQLite lock wait | The request's remaining budget can shorten each wait. Rate-limit sleeps close the database connection and also count toward the budget. |
| Gateway sandbox preflight | **10 seconds** per probe, **2 seconds** for its loopback connection | It tests four write and network combinations. |
| Check or collector sandbox startup probe | **30 seconds** fixed | Separate from the configured command timeout. |
| SSH investigation | **10 seconds** for connection setup and **60 seconds** for the local SSH subprocess | Password-based authentication allows one prompt through the configured helper. |
| Codex command progress | **0.25 seconds** polling interval | This controls progress display frequency. |

CLI and manifest timeouts must be positive and cannot exceed Python’s platform-dependent `threading.TIMEOUT_MAX`. CLI overrides accept fractional minutes.

### Downloads, tool output, and files

| Item | Fixed limit | Behavior |
| --- | --- | --- |
| Public web response body | **4 MiB** | Larger bodies are rejected. The tool accepts public HTTPS on port 443 and allows up to five HTTP requests in a redirect chain, including the first request. |
| Public URL and search query | **8,192 characters** per URL and **400 characters** per search query after trimming | Each redirect URL goes through the URL checks again. Search queries must contain at least one character. |
| Public web result sent to the model | **24,000 characters** of extracted text or **8 search results** | Extracted text beyond the cap is marked truncated. Returned web tool error text is capped at **200 characters**. |
| Successful gateway response body | **8 MiB** | Applies to the response read by the gateway client, including model listing. |
| Gateway error diagnostics | **16 KiB** response body and **512 characters** of displayed message | An oversized error body is omitted. The optional 429 error code has an **80-character** cap. |
| Gateway shell output retained per tool call | **64 KiB** | The runner keeps the first 65,536 bytes for the model and stage tool log and marks longer output truncated. This is a retained-output limit. The subprocess output is collected before truncation. |
| Gateway credential and custom CA | **16 KiB** for the Keychain token and **32,768 characters** for inline `ca_pem` | The token must be nonempty printable ASCII without spaces. |
| Gateway log buffering | **1 MiB** in-memory spool threshold | Larger logs spill to disk. This is a buffering threshold rather than a log size cap. |
| Local deliverables, patches, and full check or collector logs | No global buildctl file-size cap | Filesystem, operating-system, and invoked-tool limits still apply. |

### Quotas, revisions, and other fixed limits

| Item | Limit | Configuration or behavior |
| --- | --- | --- |
| Gateway request and token budgets | **120 requests** and **500,000 tokens** per rolling **60 seconds** by default | Override `requests_per_minute` and `tokens_per_minute` in the gateway profile. All local runs using that profile share the ledger. Provider quotas still apply. |
| Gateway token reservation | Roughly **one token per 3 UTF-8 request bytes**, rounded up, plus the smaller of **8,192 tokens** or **10% of the configured per-minute token budget**, rounded down | This is a quota estimate. The ledger updates the estimate when the gateway reports actual usage. |
| Gateway conversation rounds | **100 per agent session** | Model requests that produce tool calls or a final answer count toward the cap. One round can return several tools. |
| Builder generation-limit recovery | **2 recovery requests** | Counts against the same round and time budgets. The retry prompts ask for roughly **1,000**, then **500** tokens. The model provider controls actual generation and context limits. |
| Gateway local artifact save | **1 retry** after a local timeout | This retries the write only. HTTP 401 and 429 stop the stage and leave it available to resume. |
| Automatic workflow revisions | **8** by default | Override with `--max-revisions N`, or use `--loop-till-cancel` to remove the numerical budget. Manual follow-ups have separate accounting. |
| Repeated-work detection | Stops by the **fourth matching request** for unchanged checkout and unresolved criteria | A repeat with unchanged evidence can stop sooner. This applies even when automatic revisions are unlimited. |
| Run label and gateway profile name | **1–64 characters** | Start with an ASCII letter or digit. Later characters may also include underscores or hyphens. Generated run IDs have a **12-hex-character** suffix. |
| SSH profile port | **1–65,535** | The configured port must be an integer. |
| Summarizer result | **7 required sections** | The section names and meanings are documented in the [workflow guide](docs/workflow.md#summarizer). |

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
followup = "gpt-6.3-astra"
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

Interactive runs ask for offline or live checks first. Workspace runs then ask for a target before the goal. You can include additional lab context in the goal. Set `--read-only-check` or `--live-check` to skip the mode choice, and `--target` to skip the target prompt. `--research-only` selects live public web research automatically.

| Command | What it does |
| --- | --- |
| `buildctl run --workspace PATH` | Start a new run. Interactive setup asks for the goal and check mode when omitted. |
| `buildctl status RUN_ID` | Show the saved stage, attempt number, run directory, and outcome details. For a blocked or completed run it also shows the full path to the relevant artifact. |
| `buildctl resume RUN_ID` | Continue an interrupted run from its saved stage with its existing goal, checkout, model, check mode, and revision limit. |
| `buildctl diff RUN_ID` | Write the current attempt's captured patch to standard output. The patch becomes available after verification captures it. Use `> proposed.patch` to save a copy. |
| `buildctl --version` | Print the CLI release and workflow format. Source runs use the checkout’s buildctl manifest. Packaged runs use installed metadata. |
| `buildctl --help` | List commands and global options. Use `buildctl COMMAND --help` for options on a specific command. |

SQLite records how each attempt started in the same transaction as its checkpoint. Manual follow-ups reset loop comparisons and preserve the remaining automatic revision budget. If a `follow-up.json` marker is missing or conflicts with SQLite, buildctl stops before dispatch. Restore the original evidence before resuming.

When a live operation has an uncertain outcome, buildctl accepts saved readback only when `reconciliation.json`, `validate.json` and `validate.md` agree. Missing or contradictory evidence leaves the result unknown and blocks execution retries. Restore the original evidence or obtain fresh independent readback before proceeding.

SQLite records possible execution before Executor starts and distinguishes it from evidence copied for validation. A missing, empty or contradictory `execute.json` on a previously executed attempt requires fresh read-only validation. A follow-up on that attempt goes to Validator first. If an earlier attempt loses its evidence during a rebuild, buildctl stops before another write. Restore the original evidence or reconcile the target independently before proceeding.

A bare `retry` at the follow-up prompt cannot authorize a live write. This restriction survives resume, replanning, rebuilding and automatic revisions. If the work would require Executor, the run stops at `blocked` before Review. Give a new instruction describing the work to perform. Use `retry execution` for a direct retry of an eligible budget-blocked execution request.

Workflow format 11 saves the verified Git tree and physical checkout digest when entering Execute and again when reserving the write. Resume must match the checked identity before dispatch. A matching successful operation returns to Validator. Additional report fields do not change that decision. If the original verification is missing, invalid or conflicts with the checkpoint, restore the original `verify.json` and `verified-tree` before resuming. Inspect the target independently if the evidence cannot be recovered.

Immediately before a direct execution retry, buildctl rechecks the source attempt, Reviewer decision, budget, execution outcome and verification evidence. If the prior operation is uncertain, the retry stops before Executor runs. Obtain independent readback before retrying.

Before resuming or committing a follow-up, buildctl checks the routing decisions against the saved Reviewer verdicts. An explicit execution retry requires a matching execution request, route and proposal stopped by the revision budget. If a decision is missing or invalid, buildctl stops and identifies the affected `routing.json`. Restore the original file before resuming. Planner blockers and execution holds stop before Review. If a live operation may have completed, Validator performs read-only checks first.

**Run format change.** Only workflow version 11 runs support `resume`, `status` and `diff`. Earlier runs stay on disk for inspection. Before starting a replacement live run, check the target for completed or pending operations. The live target is fixed when the run starts.

Terminal summaries, command previews, diagnostics and interactive diffs show control characters as escaped text. Redirecting `buildctl diff RUN_ID > proposed.patch` preserves the exact patch bytes.

After every Reviewer `PASS`, a separate **Follow-up Agent** compares the approved work with the original goal and later user instructions. It runs offline with read-only access. A satisfied goal proceeds to publication and summary. A material gap can trigger research, replanning or eligible independent validation. A required external dependency blocks completion. Follow-up cannot authorize a live operation. Other Reviewer verdicts bypass this stage.

Each approval adds one agent call. New instructions entered after completion or a blocker also go to the Follow-up Agent, subject to mandatory readback and exact retry rules. A plain resume continues from its saved checkpoint. Use `--agent-model followup=MODEL` on `run` to select its model. The decision itself costs no revision. Each automatic continuation uses one revision. See [Follow-up decisions](docs/workflow.md#follow-up-agent) and the [optional five-case model evaluation](docs/workflow.md#evaluating-follow-up-decisions).

For diagnostic goals, Researcher traces the failure upstream and tests competing explanations. If a new source or comparison could change the answer, Reviewer can send a focused investigation brief back to Researcher even after validation passes. This uses the existing revision budget and permissions. A completed run stays complete until you supply follow-up feedback.

Researcher checks setup and fixture prerequisites before diagnosing failures. The optional [Researcher and Builder evaluation](docs/workflow.md#evaluating-researcher-and-builder) exercises diagnosis, implementation and advisory work in disposable repositories. New implementation plans map every acceptance criterion to a permitted verification method. A missing or incompatible mapping keeps the run at Plan. If a check requires `{source_python}`, a missing source interpreter stops the run before Builder starts. See [Verification before implementation](docs/workflow.md#verification-before-implementation) for the report format and recovery steps.

For implementation runs, **Verified** in new summaries starts with Runner’s committed manifest results. It names the attempt and launcher, including when a later retry reuses the checks. Builder’s local checks are preliminary. Manifest checks and individual tests are counted separately. Runner extracts test counts only from a recognized final Python unittest summary consistent with the command exit status. See [Interpreting verification results](docs/workflow.md#interpreting-verification-results).

For every new revision or `BLOCKED` verdict, Reviewer gives a failure class on line 3, `Next action:` on line 4 and `Expected outcome:` on line 5. Missing, repeated or placeholder instructions stop Review before routing. See the [Reviewer report formats](docs/workflow.md#reviewer-report-formats).

Recoverable validation gaps and Reviewer findings that resolve previously unverified criteria go back to Validator for independent confirmation. Each retry retains distinct checks from Validator and Reviewer, including the original check for a promoted criterion. Placeholder checks and readback observations such as `TBD` are rejected. Retries share the revision budget and loop detection. Advisory work can finish with documented limitations when a capability is unavailable.

Checks explicitly prohibited by the goal or project are excluded from validation. Required outcomes still need evidence from permitted checks. See the [workflow guide](docs/workflow.md).

For completed or blocked runs, `resume` restores missing or damaged summary Markdown from valid `summary.json`. If the saved data is missing, incomplete or inconsistent with the verdict, only the Summarizer runs again. Both summary Markdown files are published only after all seven sections pass validation.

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
| `--non-interactive` | Supply `--goal`. Workspace runs also require a check mode and, for live checks, `--target`. |
| `--in-place` | Edit and verify in the source checkout at its current `HEAD`. Requires a clean working tree and index for implementation. |
| `--isolated` | Edit and verify in a separate checkout. This is the default. |
| `--ref REF` | Select the starting commit. Defaults to `HEAD`. Use `--isolated` to select a different commit. |
| `--read-only-check` | Use local tests and simulated responses with agent web tools and command network access disabled. The builder can still edit project files. |
| `--live-check` | Enable public web research. Workspace runs also include target checks and, for implementation runs, authorized execution. |
| `--backend-gw NAME` | Select a named private gateway for every role. Set `model` or `models` in the gateway JSON or pass `--model MODEL`. |
| `--model MODEL` | Override all manifest models. The fallback is `gpt-6.2-sol`. |
| `--agent-model ROLE=MODEL` | Override one role, even with `--model`. Repeat for multiple roles. |
| `--timeout MINUTES` | Set the timeout for each agent session. Defaults to 30 minutes. Fractional minutes are supported. Manifest timeouts remain in seconds. |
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

The CLI prints a run ID during initialization. The project’s `[models]` table maps researcher, planner, builder, executor, validator, reviewer, followup and summarizer to model IDs. Unspecified roles use `gpt-6.2-sol`. Resuming uses the saved assignments. See `projects/ciscosdwan.toml` for an example. Use `--model` to override it and `--timeout` to set the per-agent limit in minutes (the default is 30). Add draft documents to the manifest's `references` if the agents need to read them.

```sh
buildctl status RUN_ID
buildctl resume RUN_ID
buildctl diff RUN_ID > proposed.patch
```

With the default settings, run these commands from the same directory so they find `.buildctl/runs`. To store runs elsewhere, put `--state-dir PATH` before the subcommand and use the same path for follow-up commands. The CLI stores runs under `PATH/runs`.

### Change the revision limit on resume

```sh
buildctl resume RUN_ID --max-revisions 12
buildctl resume RUN_ID --loop-till-cancel
```

Choose one override per invocation. The limit counts automatic revisions across the run ID. If eight have been used, a cap of 12 allows four more. Use zero to prevent further automatic revisions or `--loop-till-cancel` to remove the numeric cap. Both flags save the new setting for this run ID. Later resumes inherit it until you change it again. To restore the default cap, use `buildctl resume RUN_ID --max-revisions 8`. Changing the cap never resets the count.

A higher limit can continue a review stopped solely by the budget. Repeated failures and other blockers still stop the run. A direct live execution retry still requires `--interactive` and eligible `retry execution` feedback.

### Solution deliverable verification

For solution-only runs, `validate.json` records a fingerprint of the Builder draft and deliverables. Changes during validation stop the stage. Resume to check the current files. If the fingerprint is missing or the files change before or during review, validation repeats in the same attempt. Restore a missing `build.md` or `artifacts/` directory before resuming. Publication verifies a private copy of the accepted files before copying them into the run folder. Use relative symlinks for internal links so they can be verified after copying.

### Implementation checkout requirements

Verification fingerprints the checkout, including ignored files, file modes and internal symlink targets. It excludes the root Git metadata. Interpreter links in `.venv/bin` can point to the external executable declared in `.venv/pyvenv.cfg`, and verification fingerprints that executable too. Other external links require an isolated checkout or removal. Keep generated logs and mutable caches outside the checkout during verification. Checks and collectors default to `PYTHONDONTWRITEBYTECODE=1`. Verify inherits only local runtime settings such as PATH, home, locale, temporary directories, and required Windows variables. Declare additional non-secret settings in the check’s `env` table. Ambient credentials are excluded. If a check needs `PYTHONPATH`, set it explicitly in the manifest.

Broken links, links outside the checkout, links into Git metadata and special files stop verification. If an ignored virtual environment links to an external interpreter, use `--isolated` or move the environment outside the checkout. A separate source configuration directory, system tools and remote state are outside the checkout fingerprint.

## Work directly in the Versa checkout

Parent Git operations ignore global and system Git settings and disable hooks and filesystem monitors. A local clean or process filter, including one in an included config file, stops in-place status checks and snapshots. Use `--isolated` with a checkout that works without those filters. Repositories that depend on conversions such as Git LFS may contain pointer files in the isolated checkout. Check the resulting patch before applying it. buildctl leaves your Git settings unchanged.

Use `buildctl run --workspace ../sdn/versa --in-place` to edit and verify directly in the Versa checkout. You can watch the changes from your existing Versa editor as the builder works. Start with a clean working tree and index at the current Versa `HEAD`. Run from the `buildctl` directory, or set `--state-dir` to a path outside Versa.

Builder edits remain in the Versa working tree after completion or interruption. Use `git -C ../sdn/versa status` to see the working tree and `buildctl diff RUN_ID` to export the captured patch after verification. Keep the checkout available to the run until it completes, including when resuming. The Versa manifest still runs the offline test suite in this mode.

By default, buildctl builds and verifies in a separate checkout of a committed revision. It starts at `HEAD` by default, and `--ref` selects a different commit. The separate checkout contains the files tracked at that commit, and the run stores its proposed changes as a patch.

If you explicitly request `--in-place` for implementation and the source checkout has uncommitted changes, interactive setup offers to switch to an isolated checkout.

Each workspace run requires a check mode. Offline mode disables agent shell networking, web search and external integrations. The selected backend still connects to its model service. Live mode enables targeted investigation and validation. Only Executor may make live changes explicitly authorized in the goal. Automated checks always run offline for new runs.

Interactive setup is the default. The CLI shows the workspace, project manifest, checkout mode, and agent model during setup and asks for the mode and target before the goal. To start a run at the terminal, use:

```sh
buildctl run --workspace ../sdn/versa --in-place
```

Edit the goal directly in the terminal. Enter submits, Shift+Enter adds a line, and the arrow keys move between lines. If your terminal sends Shift+Enter as plain Enter, use Ctrl+J for a newline. Press Enter at the check mode prompt to use read-only simulation. For an offline check, you can enter an optional target such as `test` or `dev` to identify the local configuration the agents should consult. In an isolated checkout, that configuration needs to be present at the selected commit or available as a staged reference. For live verification, describe the operation in the goal and enter the required target when prompted. Press Ctrl+C to cancel setup before a run is created. For scripts, pass `--non-interactive`, `--goal`, and a check mode flag. For a noninteractive live check, pass `--target test` or another configured identifier and describe the operation in the goal.

At a stage error prompt, enter `retry` to keep the goal unchanged. Other instructions are appended to the goal. Ctrl-C exits with code 130. If a run can resume, use the printed command with its selected `--state-dir`. When state is missing, check the reported path before starting another run.

When an interactive run completes or is blocked, it asks for follow-up feedback using the same multiline editor. Type what still needs fixing and press Enter to continue under the same run ID and in the same checkout. The [follow-up rules](docs/workflow.md#follow-ups-and-resume) determine which stage runs next. Manual follow-ups neither consume nor reset the automatic revision budget. New evidence goes to Researcher, scope changes and ambiguous requests go to Planner, and specific repairs or checks can go directly to Builder or Validator. Only an explicit `retry execution` can resume a budget-blocked execution retry with evidence of no effect and no pending operation. Press Enter on a blank follow-up to exit.

## Run files and attempt evidence

Runs are stored under `.buildctl/runs/RUN_ID/` by default. Use `buildctl status RUN_ID` for the committed state. In the latest attempt, read `routing.json` for the effective decision and `review.md` for the accepted Reviewer report. See `build.md` and `validate.md` for supporting evidence. Execution logs contain the commands and responses behind those reports. Available files depend on the workflow and how far the run progressed.

### Final files in the run folder

| File or folder | Purpose |
| --- | --- |
| `goal.md` | Copy of the original goal and committed follow-ups. Buildctl refreshes it from `staging/goal.md` on resume. |
| `summary.md` | Latest completion or blocker summary. |
| `solution.md` | Reviewed recommendation for a completed advisory run. |
| Diagrams, documents and supporting files | Published from the accepted Builder attempt. Nested folders stay together. Builder deliverables named `architecture-solutions.md` or `solution.md` are published as `design.md` when available. |
| `workspace/` | Complete edited Git worktree for isolated implementation runs. Keep `staging/repository/` with it so Git continues to work. |
| `patch.diff` | Final patch for a completed implementation run. |
| `staging/` | Working files, original evidence and recovery state. |

Resume restores missing published files, including individual files inside existing folders. It preserves edits to existing deliverables. If a file blocks an expected directory or a directory blocks an expected file, move the conflicting item aside and resume.

A committed follow-up archives prior deliverables under `staging/attempts/<number>/published/`, including edits to those copies. Unrelated files stay in place. The run-level summary links to current results. Links to local files with spaces or special characters use URL encoding. Query strings and fragments are preserved. An earlier attempt’s summary links to its original evidence even if the next attempt publishes the same filenames. The staging layout applies to new runs. Earlier folders are not migrated.

### Working files under `staging/`

SQLite records which attempt produced the current research and plan. Later agents read those attempt files directly. A plan-only revision can use the research from attempt 1 and the plan from attempt 2.

| File or folder | Purpose |
| --- | --- |
| `run.json` | Saved goal, source path, starting commit, resolved per-role models, project settings, check mode, workflow, and revision budget. |
| `state.sqlite` | Current stage, attempt origins, report owners and status detail used by `status` and `resume`. |
| `goal.md` | Authoritative goal and committed follow-ups. The run-root copy is for reference. |
| `skill.md` | Copy of the configured project skill taken during initialization. |
| `references/` | Copies of the manifest's configured references taken during initialization. |
| `attempts/` | Reports and evidence grouped by attempt number. |
| `repository/` | Backing Git clone for an isolated worktree. |
| `workspace/` | Temporary workspace for standalone research or an isolated advisory checkout. |
| `patch.index` | Temporary Git index the runner uses to capture proposed changes. |
| `lock` | Run execution lock for isolated and solution-only runs. In-place implementation runs use a lock in the source repository's Git directory. |

### Files under `staging/attempts/<number>/`

Open `<stage>.log` to read agent messages, commands, multiline output, exit codes and file changes.
Use `<stage>.jsonl` for the corresponding redacted events, one JSON value per line.
These pairs cover research, plan, build, execute, validate, review and summary.
From the attempt directory, use `tail -f build.log` to follow a running Codex build.
Private gateway logs are saved when the stage ends. Repeated stages move both files together
under `history/`. Older logs keep their original format. Check and collector logs remain plain text.

| File or folder | Purpose |
| --- | --- |
| `research.md`, `research.log`, `research.json` | Research findings, transcript and outcome for the producing attempt. |
| `plan.md`, `plan.log`, `plan.json` | Planner report, transcript and acceptance criteria for the producing attempt. |
| `execute.md`, `execute.log` | Live operation and transcript. |
| `<stage>.json` | Machine-readable outcomes. Research and plan outcomes stay in the attempt that produced them. Validation and review include per-criterion evidence. |
| `routing.json` | Requested verdict, effective outcome, next stage, reason, outstanding criteria, retry counts and effective instructions in `next_action` and `expected_outcome` when applicable. |
| `execute-error.json` | Redacted Executor failure after the readback checkpoint. Resume continues with Validator. |
| `reconciliation.json` | Validator’s independent readback for an uncertain operation. The original `execute.json` remains intact. |
| `reuse.json` | Source attempt of an earlier successful execution reused after matching verification. |
| `solution.md` | Reviewed recommendation for this attempt. Resume restores a missing public copy from this snapshot. |
| `publication.json` | Inventory of published files, directories and shared folders for recovery. |
| `published/` | Prior published copies, including local edits, saved when a follow-up begins. |
| `research-scratch/`, `execute-scratch/`, `scratch/` | Working directories for live Research, Execute, and Validate, respectively. |
| `build.md` | Builder’s solution draft and deliverable paths or local implementation report. |
| `artifacts/` | Solution Builder’s deliverables, including diagrams and previews. Validator checks these files from a separate scratch directory. |
| `build.log` | Builder's execution transcript and command output. |
| `validate.md` | Validator's findings, checks, outcomes, and remaining uncertainties for live implementation or solution-only runs. |
| `validate.log` | Validator's execution transcript and command output. |
| `review.pending.md` | Unpublished Reviewer response. A rejected or interrupted response stays here until the next review archives it under `history/`. |
| `review.md` | Reviewer findings published after eligibility, evidence, report structure and routing checks succeed. |
| `followup.md`, `followup.json` | Goal assessment and structured decision after approval. The separate `follow-up.json` marker identifies manual user input. |
| `followup.pending.md`, `followup.log` | Unaccepted response and stage transcript. |
| `review.log` | Reviewer's execution transcript. |
| `patch.diff` | Proposed changes relative to the run's starting commit, captured during implementation verification. |
| `checks.json` | Runner source attempt, launcher, arguments, status, exit code or error, log path and any recognized unittest counts. |
| `checks/<name>.log` | Output from a manifest check. |
| `verified-tree` | Git tree identifier used to detect changes to the patch after verification. |
| `verify.json` | Check outcome and the physical checkout fingerprint in `checkout_sha256`. |
| `research.{md,log,json}`, `plan.{md,log,json}` | Original report, transcript and structured handoff for each role that ran in this attempt. |
| `scratch/` | Validator experiments and supporting artifacts, such as scripts, sanitized responses, or local reproduction results. Filenames inside this directory are chosen by the agent. |
| `evidence/{before,after}/index.json` | Collector names, commands, UTC timestamps, outcomes, and output log paths. |
| `evidence/{before,after}/<name>.log` | Output captured from a configured evidence collector. |

If a targeted retry makes no progress, the runner escalates to Researcher and Planner. With an unchanged live checkout and the same criteria, a readback escalation returns directly to Validator. A verified rebuild matching a prior successful execution also gets fresh validation without another execution. Repeated gaps and alternating routes without progress can block even with `--loop-till-cancel`. See [retry limits](docs/workflow.md#retry-limits-and-evidence-reuse).

If Executor saved `FAILED` or `RETRYABLE` before an interruption, resume continues with Collect and Review. If the execution outcome is uncertain, Validator must independently establish completion or confirm that nothing changed and no operation is pending. Partial or uncertain results stay blocked for read-only follow-up. A plain Validator `PASS` cannot resolve an unknown operation.

Planner follow-ups start a new attempt and leave earlier reports and logs in their original attempts. When a stage repeats in the same directory, previous agent reports, structured JSON handoffs and logs, patches and their verification records, or collector snapshots move into a unique subdirectory of `history/` beside those artifacts.

Keep secrets in credential stores or inherited environment variables. The runner rejects recognized credential arguments and sensitive manifest environment keys. It filters common credential patterns and known secret environment values from displayed agent commands, retained text logs, and agent reports. This is best-effort. Collectors must sanitize output at the source. Git patches, copied references, and agent-created scratch files are outside this filter.

For example, `staging/attempts/9/scratch/validate_local.py` might reproduce a suspected rendering defect, while `staging/attempts/9/validate.md` explains its result. Inspect the report to determine what a scratch artifact establishes.

Implementation runs finish with a path to the run folder's `patch.diff`. Solution-only runs finish with a path to the run folder's `solution.md`. A blocked run prints the relevant planner report, check results, or review report. Existing files in a blocked attempt remain available for investigation.

### Where to find the final files

| Run mode | Location of the complete final files |
| --- | --- |
| `--in-place` | In the original target workspace. For example, an edited Versa guide is at `../sdn/versa/docs/tool-flow-guide.md`. |
| `--isolated` implementation (default) | In `.buildctl/runs/RUN_ID/workspace/`. For example, the edited guide is at `.buildctl/runs/RUN_ID/workspace/docs/tool-flow-guide.md`. |
| `--solution-only` | The final recommendation is `.buildctl/runs/RUN_ID/solution.md` after review passes. |

`patch.diff` records the implementation changes relative to the starting commit. The complete edited files remain in the applicable checkout. These example run paths use the default state directory. `--state-dir PATH` places run artifacts under `PATH/runs/RUN_ID/`.

## Work on buildctl with buildctl

Use the included `projects/buildctl.toml` manifest to edit this project in an isolated run. Install buildctl in the source checkout's `.venv` first. The checks use that interpreter and run against the isolated checkout. The manifest runs the unit tests, checks Python syntax without writing bytecode, and checks the Git diff for whitespace errors.

```sh
buildctl --state-dir ../buildctl-runs run --workspace . --isolated --read-only-check
buildctl --state-dir ../buildctl-runs resume RUN_ID
```

Keep the state directory outside the source checkout. An isolated run starts from committed source, so commit any changes you want the run to start with.

## Bring isolated changes into the source checkout

After an isolated implementation run completes, review and apply its `patch.diff` from the original source checkout. Start with a clean working tree and index. Choose a branch name for your change and replace `RUN_ID` with the printed run ID. The commands below use the state directory from the buildctl example above.

```sh
git switch -c my-change
git apply --check ../buildctl-runs/runs/RUN_ID/patch.diff
git apply ../buildctl-runs/runs/RUN_ID/patch.diff
git status --short
git diff
```

Use the state directory from the original run. With the default state directory, the patch is at `.buildctl/runs/RUN_ID/patch.diff`. If `git apply --check` fails, stop and compare your current checkout with the starting revision recorded in `staging/run.json`. The edited files remain in the run’s `workspace/` for comparison. After applying the patch, run the project’s checks and commit the changes.

## Add a project

### Collect diagnostic evidence

SSH connection locations belong in each project manifest. For example, Versa uses:

```toml
[ssh]
config = "{source}/env/{target}/versa.json"
section = "director"
```

A Cisco project can supply its own config path and section. The helper accepts `--config PATH` and optional `--section NAME` (including dotted nested sections). The root, each selected section and any nested `ssh` value must be JSON objects. The helper reports the invalid field before attempting a connection. The connection can have `host`, `username`, and `port` directly, or an `ssh` mapping containing those fields. It can also derive the host from a connection `url`. Passwords use an environment reference such as `"password": {"env": "LAB_SSH_PASSWORD"}`. SSH askpass reads the variable without placing its value in command arguments or the temporary helper file. The project path supports `{source}`, `{workspace}`, and `{target}`. An omitted SSH configuration uses the alias mapping below.

Live researchers, executors and validators can use a general SSH investigation helper. Configure an existing SSH alias with `export BUILDCTL_SSH_TEST=director-test` or `export BUILDCTL_SSH_DEV=director-dev`. The agent runs the helper by absolute path with isolated Python imports from its scratch directory. For manual use from the buildctl directory, run:

```sh
.venv/bin/python -m buildctl.ssh_investigate test -- ls /opt/versa/vnms/etc/conf/mastertemplates/sdwan/
```

The helper accepts a target and a remote command with arguments. It supports investigating source, logs, generated artifacts, and system status. SSH uses existing keys, strict known-host verification, no agent forwarding, and a 60-second timeout. Arguments are shell-quoted before transmission. The helper executes the supplied command, so use a restricted remote account to enforce read-only access. Validators must always use read-only remote operations. Only an implementation Executor can make changes explicitly authorized in the goal. Commands and output appear in the agent log, and agents save sanitized supporting evidence under the attempt folder. Offline agent shells cannot connect through this helper. A target is mapped through `BUILDCTL_SSH_<TARGET>`, with hyphens converted to underscores.

When collectors fail or skip work, buildctl prints counts, reasons and the index path. Resume reports saved before-collection issues once per attempt without repeating the commands. An unreadable saved index produces a warning and remains available for inspection.

Both implementation and solution-only runs support optional `[[evidence_sources]]` entries. Collectors run before Research (or before Build or Validate on retries that skip Research) and again after offline Build, failed Execute or Validate. Each attempt keeps separate snapshots under `staging/attempts/<number>/evidence/before/` and `after/`, with command arguments, UTC collection time, exit status, errors, and log paths in `index.json`. If a collector uses `{target}` in an argument or environment value without a selected target, its index entry records the skip. Collection failures become evidence for investigation. A sandbox startup failure stops the stage.

The Versa manifest includes `schema-inventory` for local schema versions and `director-health` for the existing read-only doctor report. The health collector loads code and lab configuration from the trusted source checkout. It skips in-place runs because they share the Builder’s writable checkout. Select a lab directory name such as `test`, `dev`, or `prod` through the prompt or `--target`. Live workspace runs require a target. Project manifests can declare a top-level `target_aliases` mapping. Alias names are case-insensitive and must be unique after trimming whitespace and ignoring case. The Versa project sets `target_label_suffix = "lab"`, so labels such as `prod lab` resolve to `prod`. It accepts any valid lab identifier and loads `env/<target>/versa.json` from the source workspace. Adding a lab requires its workspace configuration only. The saved target and connection placeholders use the canonical identifier. The optional top-level manifest list `live_targets` restricts valid identifiers before a run starts. Offline mode skips it. These collectors provide schema and connectivity evidence. Deployment errors, generated JSON, and vendor renderer files still require environment-specific collection commands or staged reference files.

```toml
[[evidence_sources]]
name = "deployment-error"
argv = ["{source}/.venv/bin/python", "{source}/scripts/collect_deployment_error.py"]
live = true
timeout = 60
```

This example requires a project-specific collection script. Configure collectors to emit sanitized task errors, generated output, or selected renderer excerpts through read-only operations. Credentials should come from existing credential lookups. Collector output is saved verbatim, so the collector must remove secrets before printing. Arguments support `{source}` and `{workspace}`, and collector `env` supplies explicit overrides. Collectors inherit only HOME and locale settings, with a fixed system PATH. Set `source_only = true` for collectors that depend on a trusted source checkout. Those collectors cannot reference `{workspace}` and require disjoint source and Builder checkouts. Collector names must be unique across checks and evidence sources.

Collectors have read-only local filesystem access. During offline runs, sources marked `live = true` are skipped and other collectors run without network access. Network access requires an explicitly live, source-only collector on a live run. Saved profiles without the source-only setting skip live collection. Use only authorized read operations. A local read-only sandbox cannot restrict what a remote API account may change, so use read-only remote credentials where available.

Research receives the collected evidence and prior review findings. It traces failures through generated output to source and compares working equivalents. Builder or Validator reproduces suspected corrections in scratch space and records relevant input cases. Review can return unexplained failures to Research. These handoffs support investigating vendor defects in both workflows. Configure the actual Director collection commands for your environment before relying on this evidence path.

Copy `projects/versa.toml` and select a skill, required repository reading, local reference paths, project constraints, and validation commands. Skill and reference paths are relative to the manifest. Required reading is relative to the committed checkout. The engine copies the skill and references into the run at initialization. Stage Versa API references under `docs/versa/reference/`, or point the manifest to a specific draft or reference directory elsewhere.

Declare at least one check with a unique `name` and a nonempty `argv` array. Each check runs from the worktree. Arguments and `env` overrides can use `{workspace}` for the worktree and `{source}` for the original checkout. Each check defaults to a 300-second timeout, configurable with `timeout`.

Manifest checks run in a no-network sandbox for both check modes. The Versa manifest runs the synthetic unit suite. Live Director readback belongs to Validator.
