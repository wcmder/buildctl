"""Subprocess boundaries for Git and the Codex agent runner."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from io import StringIO
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from tempfile import NamedTemporaryFile, SpooledTemporaryFile, TemporaryDirectory, TemporaryFile
from threading import Event
from uuid import uuid4

from . import gateway, windows_runtime
from .processes import run_command
from .terminal import visible, warn
from .transcript import render


def sensitive_name(name):
    return bool(re.search(r"(?:^|_)(?:password|passwd|token|secret|api_key|private_key|access_key|authorization)$", name, re.I))


def redact(text):
    """Best-effort filtering for text logs. Collectors must still sanitize at source."""
    for key, value in os.environ.items():
        if value and sensitive_name(key):
            text = text.replace(value, "[REDACTED]")
    text = re.sub(r"(?i)(https?://[^\s/@:]+:)[^@\s]+@", r"\1[REDACTED]@", text)
    key = r"(?:password|passwd|(?:access[_-]?)?token|secret|api[_-]?key|authorization)"
    prefix = rf"""(?:\bbearer\s+|--{key}\s+|\b{key}["']?\s*[:=]\s*(?:(?:bearer|basic)\s+)?)"""
    value = r"""("(?:[^"\\]|\\.)*"|'[^']*'|[^\s,;}"']+)"""
    return re.sub(
        f"({prefix}){value}",
        lambda match: match[1] + ('"[REDACTED]"' if match[2].startswith('"') else '[REDACTED]'),
        text, flags=re.I,
    )


def diagnostic(error):
    """Prefer captured diagnostics over a subprocess exception's full argv."""
    if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        stderr = error.stderr
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        cause = redact((stderr or "").strip())
        if len(cause) > 1024:
            cause = cause[:1021] + "..."
        if isinstance(error, subprocess.TimeoutExpired):
            message = f"Command timed out after {error.timeout} seconds"
        else:
            message = f"Command failed with exit {error.returncode}"
        return f"{message}: {cause}" if cause else message
    return redact(str(error))


def stage_diagnostic(error, stage, attempt, evidence):
    message = diagnostic(error) or "interrupted"
    if isinstance(error, subprocess.SubprocessError):
        message = f"{stage} (attempt {attempt}): {message}"
        log = evidence / f"{stage}.log"
        if log.is_file():
            message += f"\nLog: {log}"
    return message


def redact_event(line):
    try:
        event = json.loads(line)
    except ValueError:
        return json.dumps({"type": "diagnostic", "text": redact(line.rstrip("\r\n"))}) + "\n"

    def clean(value):
        if isinstance(value, dict):
            return {k: "[REDACTED]" if sensitive_name(k) else clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        return redact(value) if isinstance(value, str) else value

    return json.dumps(clean(event)) + "\n"


def archive_existing(directory, paths):
    """Resume a partially moved group under the run lock before publishing it."""
    paths = list(dict.fromkeys(paths))
    if not paths:
        return
    history = directory / "history"
    # Derive the pending name from the full requested group, including paths
    # already moved before an interruption. Each completed group gets a new ID.
    names = sorted(os.path.relpath(path, directory) for path in paths)
    key = hashlib.sha256(json.dumps(names).encode()).hexdigest()
    pending = history / f".pending-{key}"
    existing = [path for path in paths if path.exists() or path.is_symlink()]
    if not existing and not pending.exists():
        return
    if pending.is_symlink() or (pending.exists() and not pending.is_dir()):
        raise ValueError(f"Invalid pending archive at {pending}")
    pending.mkdir(parents=True, exist_ok=True)
    for path in existing:
        target = pending / path.name
        if target.exists() or target.is_symlink():
            raise ValueError(f"Cannot overwrite archived evidence at {target}. Resolve the conflict with {path}.")
        path.rename(target)
    pending.rename(history / uuid4().hex)


@contextmanager
def filtered_log(path):
    with TemporaryFile() as raw, ExitStack() as saves:
        def save_output():
            raw.seek(0)
            with path.open("w", encoding="utf-8") as output:
                for line in raw:
                    output.write(redact(line.decode(errors="replace")))

        finalize_artifact(saves, path, save_output)
        yield raw


def git(cwd, *args, index=None):
    """Run parent Git with a fixed helper policy, independent of agent settings."""
    keys = ("PATH", "SystemRoot", "WINDIR", "SystemDrive", "TEMP", "TMP", "TMPDIR",
            "LANG", "LC_ALL", "LC_CTYPE", "GIT_CEILING_DIRECTORIES")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ATTR_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    command = ["git", "-C", str(cwd), "-c", "core.fsmonitor=false",
               "-c", f"core.hooksPath={os.devnull}"]
    return subprocess.check_output([*command, *args], env=env, stderr=subprocess.PIPE)


def require_filter_free_checkout(workspace):
    """Git has no blanket switch to disable all named clean/process drivers."""
    names = git(workspace, "config", "--includes", "--null", "--name-only", "--list")
    for name in names.lower().split(b"\0"):
        if name.startswith(b"filter.") and name.endswith((b".clean", b".process")):
            raise ValueError("Parent Git cannot inspect a checkout with local clean or process filters. "
                             "Use --isolated with a filter-free checkout.")


def snapshot(workspace, index):
    """Capture the proposed patch without changing the checkout's index."""
    require_filter_free_checkout(workspace)
    index.unlink(missing_ok=True)
    git(workspace, "read-tree", "HEAD", index=index)
    git(workspace, "add", "-A", index=index)
    return git(workspace, "write-tree", index=index).decode().strip()


def codex_executable():
    executable = windows_runtime.executable("codex") if sys.platform == "win32" else shutil.which("codex")
    if executable:
        return executable
    if platform.system() == "Darwin":
        architecture = {"arm64": "aarch64", "x86_64": "x86_64"}.get(platform.machine())
        if architecture:
            extensions = Path.home() / ".vscode" / "extensions"
            candidates = extensions.glob(f"openai.chatgpt-*/bin/macos-{architecture}/codex")
            executable = max(
                (path for path in candidates if path.is_file() and os.access(path, os.X_OK)),
                key=lambda path: path.stat().st_mtime,
                default=None,
            )
            if executable:
                return str(executable)
    raise FileNotFoundError("Codex CLI not found. Install it and make 'codex' available on PATH.")


AGENT_ROLES = {
    "research": "researcher",
    "plan": "planner",
    "build": "builder",
    "execute": "executor",
    "validate": "validator",
    "review": "reviewer",
    "followup": "followup",
    "summary": "summarizer",
}


def stage_label(stage, attempt, *, bracketed=False, run_id=None):
    label = f"{AGENT_ROLES.get(stage, stage)} (attempt {attempt})"
    if bracketed:
        suffix = f" - {run_id}" if run_id else ""
        label = f"[{label}{suffix}]"
    label = visible(label)
    color = 34 if bracketed else 32
    return f"\033[{color}m{label}\033[0m" if sys.stdout.isatty() and not os.environ.get("NO_COLOR") else label


def command_preview(command, limit):
    text = " ".join(visible(redact(command)).split())
    if len(text) <= limit:
        return text
    return text[:max(0, limit - 3)] + "." * min(3, limit)


def print_command(command, label):
    prefix = f"  {label} Running: "
    visible_prefix = re.sub(r"\x1b\[[0-9;]*m", "", prefix)
    columns = shutil.get_terminal_size(fallback=(120, 24)).columns
    budget = max(0, columns - len(visible_prefix) - 1)
    print(prefix + command_preview(command, budget), flush=True)


def show_command_events(events, stage, attempt, run_id, transcript, records, started, *, final=False, failures=None):
    while True:
        offset = events.tell()
        line = events.readline()
        if not line or (not final and not line.endswith(b"\n")):
            events.seek(offset)
            return
        record = redact_event(line.decode("utf-8", errors="replace"))
        records.write(record)
        event = json.loads(record)
        if failures is not None and isinstance(event, dict):
            kind = event.get("type")
            if kind in ("error", "turn.failed", "diagnostic"):
                cause = event.get("error") or event.get("message") or event.get("text")
                if isinstance(cause, dict):
                    cause = cause.get("message")
                if isinstance(cause, str) and cause.strip():
                    failures.append(cause.strip()[:1024])
        render(event, transcript, started)
        item = event.get("item") if isinstance(event, dict) else None
        if not isinstance(item, dict) or item.get("type") != "command_execution":
            continue
        if event.get("type") == "item.started" and isinstance(item.get("command"), str):
            label = stage_label(stage, attempt, bracketed=True, run_id=run_id)
            print_command(item["command"], label)
        elif event.get("type") == "item.completed":
            exit_code = item.get("exit_code")
            if exit_code is not None and not isinstance(exit_code, int):
                exit_code = visible(exit_code)
            if isinstance(exit_code, int) and exit_code != 0 and sys.stdout.isatty() and not os.environ.get("NO_COLOR"):
                exit_code = f"\033[31m{exit_code}\033[0m"
            status = f"exit {exit_code}" if exit_code is not None else visible(item.get("status", "finished"))
            print(f"    Command finished ({status}).", flush=True)


def finalize_artifact(stack, path, action):
    """Run each finalizer even if another save failed. Keep the first failure."""
    def finish(exc_type, exc, traceback):
        try:
            action()
        except Exception as error:
            if exc is None:
                raise
            warn(f"Could not save {path}: {diagnostic(error)}")

    stack.push(finish)


def save_gateway_artifact(path, stream):
    """Retry only local I/O, publishing a complete file after close succeeds."""
    for attempt in range(2):
        temporary = None
        try:
            stream.seek(0)
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                shutil.copyfileobj(stream, output)
            temporary.replace(path)
            temporary = None
            return
        except TimeoutError as error:
            if attempt:
                raise TimeoutError(error.errno, f"timed out saving {path.name}", str(path)) from error
            warn(f"Local timeout saving {path.name}. Retrying file write.")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def agent(workspace, evidence, stage, prompt, model, timeout, *, attempt, run_id=None, standalone=False, allow_network=False, offline=False, backend_gw=None, artifact_build=False, gateway_read_paths=()):
    if backend_gw:
        gateway.require_supported_platform()
    offline = offline or stage not in {"research", "execute", "validate"}
    # Only the workflow can promote a validated Reviewer response to review.md.
    answer = evidence / (f"{stage}.pending.md" if stage in {"review", "followup"} else f"{stage}.md")
    log_path = evidence / f"{stage}.log"
    records_path = evidence / f"{stage}.jsonl"
    previous = [answer, log_path, records_path]
    # Executor already has a newly committed UNKNOWN marker for safe readback.
    if stage != "execute":
        previous.append(evidence / f"{stage}.json")
    if sys.platform != "win32":
        archive_existing(evidence, previous)
    sandbox = "workspace-write" if stage in {"build", "validate", "execute"} or (stage == "research" and allow_network and not offline) else "read-only"
    network_access = "true" if allow_network and not standalone and not offline else "false"
    git_executable = windows_runtime.executable("git") if sys.platform == "win32" else shutil.which("git")
    if not git_executable and not standalone:
        raise FileNotFoundError("Git executable not found on PATH")
    with TemporaryDirectory(prefix="buildctl-agent-") as bin_dir:
        raw_path = Path(bin_dir) / "events"
        raw_answer = Path(bin_dir) / "answer"
        git_wrapper = Path(bin_dir) / "git"
        policy = Path(__file__).with_name("git_read_only.py").resolve()
        if sys.platform == "win32":
            windows_runtime.git_launcher(Path(bin_dir), None if standalone else git_executable)
        else:
            invocation = "false" if standalone else shlex.join([sys.executable, str(policy), str(Path(git_executable).resolve())])
            git_wrapper.write_text(f'#!/bin/sh\nexec {invocation} "$@"\n', encoding="utf-8")
            git_wrapper.chmod(0o500)
        agent_path = os.pathsep.join([bin_dir, os.environ.get("PATH", os.defpath)])
        if backend_gw:
            gateway.logger.debug("Stage=%s attempt=%d sandbox=%s network=%s", stage, attempt, sandbox, network_access)
            network = network_access == "true"
            home = Path(bin_dir) / "home"
            home.mkdir(mode=0o700)
            prefix = gateway.sandbox_command(
                workspace, writable=sandbox == "workspace-write", network=network,
                read_paths=(Path(bin_dir), policy.parent, evidence, *gateway_read_paths),
            )
            label = stage_label(stage, attempt, bracketed=True, run_id=run_id)
            # Keep the run directory's log file closed during the network request.
            with SpooledTemporaryFile(mode="w+", encoding="utf-8", max_size=1024 * 1024) as log:
                try:
                    report = gateway.run(backend_gw, model, redact(prompt), timeout, workspace,
                                         prefix, agent_path, log, redact, lambda cmd: print_command(cmd, label),
                                         network=network, builder=stage == "build", home=home,
                                         web_enabled=stage in {"research", "validate"} and not offline)
                    if stage != "summary":
                        gateway.logger.debug("Writing %s report", stage)
                        save_gateway_artifact(answer, StringIO(report))
                        gateway.logger.debug("Saved %s report", stage)
                finally:
                    try:
                        with SpooledTemporaryFile(mode="w+", encoding="utf-8", max_size=1024 * 1024) as transcript:
                            log.seek(0)
                            started = set()
                            for line in log:
                                render(json.loads(line), transcript, started)
                            save_gateway_artifact(log_path, transcript)
                    except (OSError, ValueError) as error:
                        warn(f"Could not save {log_path}: {diagnostic(error)}")
                    try:
                        save_gateway_artifact(records_path, log)
                    except OSError as error:
                        warn(f"Could not save {records_path}: {diagnostic(error)}")
            return report.strip()
        command = [
            codex_executable(), "--ask-for-approval", "never", "exec", "--ignore-user-config",
            "--ephemeral", "--sandbox", sandbox, "--output-last-message", str(raw_answer),
            "-c", f"sandbox_workspace_write.network_access={network_access}", "-C", str(workspace),
        ]
        if sys.platform == "win32":
            command.extend(["--ignore-rules", "-c", 'windows.sandbox="elevated"'])
        if offline:
            command.extend(["-c", 'web_search="disabled"', "-c", "mcp_servers={}"])
            for feature in ("apps", "browser_use", "computer_use", "hooks", "plugins", "remote_plugin",
                            "skill_mcp_dependency_install"):
                command.extend(["-c", f"features.{feature}=false"])
        if stage in {"research", "validate"} and not offline and (standalone or allow_network):
            command.extend(["-c", 'web_search="live"'])
        if standalone and not offline:
            command.extend(["-c", "mcp_servers={}"])
        if standalone or artifact_build or stage in {"validate", "execute", "research"}:
            command.append("--skip-git-repo-check")
        if stage in {"build", "validate", "execute", "research"}:
            command.extend([
                "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
            ])
        if model:
            command.extend(["--model", model])
        command.extend(["-c", f"shell_environment_policy.set.PATH={json.dumps(agent_path)}", "--json", "-"])
        if sys.platform == "win32":
            windows_runtime.check_agent_sandbox(
                command, writable=sandbox == "workspace-write", network=network_access == "true",
            )
            archive_existing(evidence, previous)
        finished = Event()

        started = set()
        raw_path.touch()
        with raw_path.open("rb") as events, ThreadPoolExecutor(max_workers=1) as pool, ExitStack() as saves:
            transcript = log_path.open("x", encoding="utf-8", buffering=1)
            finalize_artifact(saves, log_path, transcript.close)
            records = records_path.open("x", encoding="utf-8", buffering=1)
            finalize_artifact(saves, records_path, records.close)

            # Codex combines stderr with its JSON event stream. Only retain
            # the latest sanitized diagnostic, never a model reply or tool output.
            failures = deque(maxlen=1)

            def capture_cause(exc_type, error, traceback):
                if (failures and isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired))
                        and not error.stderr):
                    error.stderr = failures[0].encode("utf-8", errors="replace")

            def drain(final=False):
                show_command_events(events, stage, attempt, run_id, transcript, records, started,
                                    final=final, failures=failures)

            def report_progress():
                while not finished.wait(0.25):
                    drain()

            def save_answer():
                if stage != "summary" and raw_answer.exists():
                    answer.write_text(redact(raw_answer.read_text(encoding="utf-8")), encoding="utf-8")

            # ExitStack unwinds in reverse order. Stop the reader before the
            # final drain, then save the report independently of either log.
            progress = pool.submit(report_progress)
            saves.push(capture_cause)
            finalize_artifact(saves, answer, save_answer)
            finalize_artifact(saves, log_path, lambda: drain(final=True))
            finalize_artifact(saves, log_path, progress.result)
            saves.callback(finished.set)
            log = raw_path.open("wb")
            finalize_artifact(saves, raw_path, log.close)
            run_command(
                command, input=redact(prompt).encode(), stdout=log, stderr=subprocess.STDOUT,
                cwd=workspace, check=True, timeout=timeout,
            )
        # Only the temporary final message proves this dispatch produced a report.
        if not raw_answer.is_file():
            raise ValueError(f"{stage} (attempt {attempt}): Codex exited without a final message. See {log_path}")
        report_path = raw_answer if stage == "summary" else answer
        result = report_path.read_text(encoding="utf-8").strip()
        if stage == "summary":
            result = redact(result)
    if not result:
        raise ValueError(f"{stage} (attempt {attempt}): empty final message. See {log_path}")
    return result


def check_environment():
    """Pass only environment variables needed for local command execution."""
    keys = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP")
    if sys.platform == "win32":
        keys += ("SystemRoot", "WINDIR", "SystemDrive", "USERPROFILE", "LOCALAPPDATA", "APPDATA")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.setdefault("PATH", os.defpath)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def source_interpreter(source):
    return Path(source) / (".venv/Scripts/python.exe" if sys.platform == "win32" else ".venv/bin/python")


def interpreter_checks(checks):
    return [check["name"] for check in checks if any(
        "{source_python}" in value for value in (*check["argv"], *check.get("env", {}).values()))]


def require_check_inputs(source, checks):
    names = interpreter_checks(checks)
    interpreter = source_interpreter(source)
    if names and not interpreter.is_file():
        raise ValueError(f"Checks {', '.join(names)} require the source virtual environment. "
                         f"Restore its interpreter at {interpreter} and resume.")
    return interpreter


def verification_sandbox(workspace, backend_gw):
    """Probe the same offline launcher used for manifest checks."""
    sandbox = gateway.sandbox_command(workspace, writable=True, network=False) if backend_gw else [
        codex_executable(), "sandbox", "-P", "buildctl-offline",
        "-c", 'permissions.buildctl-offline.extends=":workspace"',
        "-c", "permissions.buildctl-offline.network.enabled=false", "--",
    ]
    if sys.platform == "win32":
        windows_runtime.check_sandbox(sandbox, writable=True, network=False)
    else:
        run_command([*sandbox, sys.executable, "-c", "pass"], cwd=workspace,
                    capture_output=True, check=True, timeout=30)
    return sandbox


def unittest_footer(path, exit_code):
    """Recognize only a final, consistent unittest summary. Never infer a verdict."""
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - 2048))
        tail = stream.read().decode(errors="replace").replace("\r\n", "\n")
    match = re.search(
        r"(?:^|\n)Ran (\d{1,9}) tests? in [0-9.]+s\n\n(OK|FAILED)"
        r"(?: \(([^()\n]+)\))?\s*\Z", tail)
    if not match or (match[2] == "OK") != (exit_code == 0):
        return None
    stats = {"total": int(match[1])}
    if match[3]:
        for item in match[3].split(", "):
            field = re.fullmatch(r"(skipped|errors|failures|expected failures|unexpected successes)=(\d{1,9})", item)
            if not field or field[1] in stats:
                return None
            stats[field[1]] = int(field[2])
    if exit_code == 0:
        if any(key in stats for key in ("errors", "failures", "unexpected successes")):
            return None
        if stats.get("skipped", 0) + stats.get("expected failures", 0) > stats["total"]:
            return None
    return stats


def local_result(stage, attempt, run_id, result):
    label = stage_label(stage, attempt, bracketed=True, run_id=run_id)
    message = " ".join(visible(redact(result)).splitlines())
    prefix, separator, outcome = message.rpartition(" — ")
    if (outcome == "FAIL" or outcome.startswith("FAIL (")) and sys.stdout.isatty() and not os.environ.get("NO_COLOR"):
        message = f"{prefix}{separator}\033[31mFAIL\033[0m{outcome[4:]}"
    print(f"  {label} {message}", flush=True)


def command_result(item):
    status = item["status"]
    if status in ("passed", "complete"):
        outcome = "PASS"
    elif status == "skipped":
        outcome = "SKIPPED"
    else:
        cause = f"exit {item['exit_code']}" if "exit_code" in item else status.replace("_", " ")
        outcome = f"FAIL ({cause})" if cause != "failed" else "FAIL"
    return f"{item['name']} — {outcome}"


def verify(workspace, source, evidence, checks, *, attempt, run_id=None, offline=False, backend_gw=None):
    if backend_gw:
        gateway.require_supported_platform()
    logs = evidence / "checks"
    archive_existing(evidence, [logs, evidence / "checks.json"])
    logs.mkdir(exist_ok=True)
    launcher = "direct"
    sandbox = []
    if offline:
        launcher = "gateway" if backend_gw else "Codex"
        try:
            sandbox = verification_sandbox(workspace, backend_gw)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise ValueError(f"Runner Verify (attempt {attempt}) {launcher} sandbox preflight failed, "
                             f"no manifest checks started. {diagnostic(error)}") from error
    source_python = require_check_inputs(source, checks)
    replacements = {"source": str(source), "workspace": str(workspace), "source_python": str(source_python)}

    def expand(value):
        for key, replacement in replacements.items():
            value = value.replace("{" + key + "}", replacement)
        return value

    results = []
    for check in checks:
        argv = [expand(arg) for arg in check["argv"]]
        if redact(shlex.join(argv)) != shlex.join(argv):
            raise ValueError("remove credentials from command arguments")
        env = check_environment()
        env.update({key: expand(value) for key, value in check.get("env", {}).items()})
        log_path = logs / (check["name"] + ".log")
        result = {"name": check["name"], "argv": argv, "log": str(log_path.relative_to(evidence)),
                  "attempt": attempt, "launcher": launcher}
        with filtered_log(log_path) as log:
            try:
                label = stage_label("verify", attempt, bracketed=True, run_id=run_id)
                print_command(shlex.join(argv), label)
                process = run_command(
                    [*sandbox, *argv], cwd=workspace, env=env, stdout=log, stderr=subprocess.STDOUT,
                    timeout=check.get("timeout", 300),
                )
                result["exit_code"] = process.returncode
                result["status"] = "passed" if process.returncode == 0 else "nonzero_exit"
            except (OSError, subprocess.TimeoutExpired) as error:
                if isinstance(error, subprocess.TimeoutExpired):
                    result["status"] = "timeout"
                elif isinstance(error, (FileNotFoundError, PermissionError, NotADirectoryError)):
                    result["status"] = "launch_error"
                else:
                    result["status"] = "runtime_error"
                result["error"] = diagnostic(error)
        if "exit_code" in result:
            try:
                stats = unittest_footer(log_path, result["exit_code"])
            except OSError as error:
                warn(f"Could not read test counts from {log_path}: {diagnostic(error)}")
                stats = None
            if stats is not None:
                result["unittest"] = stats
        local_result("verify", attempt, run_id, command_result(result))
        if result["status"] != "passed":
            cause = result.get("error") or f"exit {result['exit_code']}"
            status = result["status"].replace("_", " ")
            warn(f"Runner Verify (attempt {attempt}) {check['name']} {status} ({cause}). Log: {log_path}")
        results.append(result)
    (evidence / "checks.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return all(result.get("exit_code") == 0 for result in results)


def collect_evidence(workspace, source, evidence, sources, *, attempt, run_id=None, offline, target=None, phase="before", backend_gw=None):
    """Run declared collectors with read-only local access and retain their outcomes."""
    if not sources:
        return "SKIPPED (no evidence sources configured)"
    if backend_gw:
        gateway.require_supported_platform()
    destination = evidence / "evidence" / phase
    archive_existing(destination.parent, [destination])
    destination.mkdir(parents=True, exist_ok=True)
    results = []
    sandboxes = {}

    def finish(item):
        results.append(item)
        local_result("evidence", attempt, run_id, command_result(item))

    def collector_sandbox(network):
        if network not in sandboxes:
            command = gateway.sandbox_command(workspace, writable=False, network=network) if backend_gw else [
                codex_executable(), "sandbox", "-P", "buildctl-evidence",
                "-c", 'permissions.buildctl-evidence.filesystem= { ":root" = "read" }',
                "-c", f"permissions.buildctl-evidence.network.enabled={str(network).lower()}", "--",
            ]
            if sys.platform == "win32":
                windows_runtime.check_sandbox(command, writable=False, network=network)
            else:
                run_command([*command, sys.executable, "-c", "pass"], cwd=workspace,
                            capture_output=True, check=True, timeout=30)
            sandboxes[network] = command
        return sandboxes[network]

    for collector in sources:
        result = {"name": collector["name"], "collected_at": datetime.now(timezone.utc).isoformat()}
        live = collector.get("live", False)
        if offline and live:
            result["status"] = "skipped"
            result["reason"] = "live evidence unavailable in offline mode"
            finish(result)
            continue
        if live and not collector.get("source_only"):
            result.update(status="skipped", reason="live evidence requires a trusted source-only collector")
            finish(result)
            continue
        collector_cwd = workspace
        if collector.get("source_only"):
            original, writable = source.resolve(), workspace.resolve()
            if original.is_relative_to(writable) or writable.is_relative_to(original):
                result.update(status="skipped", reason="trusted collector requires a separate checkout")
                finish(result)
                continue
            collector_cwd = source
        inputs = [*collector["argv"], *collector.get("env", {}).values()]
        if not target and any("{target}" in value for value in inputs):
            result.update(status="skipped", reason="collector requires an explicit target")
            finish(result)
            continue
        replacements = {"{workspace}": str(workspace), "{source}": str(source),
                        "{buildctl}": str(Path(__file__).resolve().parent)}
        if target:
            replacements["{target}"] = target

        def expand(value):
            for key, replacement in replacements.items():
                value = value.replace(key, replacement)
            return value

        argv = [expand(arg) for arg in collector["argv"]]
        if redact(shlex.join(argv)) != shlex.join(argv):
            raise ValueError("remove credentials from command arguments")
        sandbox = collector_sandbox(live)
        if sys.platform == "win32":
            env = windows_runtime.collector_environment()
        else:
            env = {key: os.environ[key] for key in ("HOME", "LANG", "LC_ALL") if key in os.environ}
            env.update(PATH=os.defpath, PYTHONDONTWRITEBYTECODE="1")
        env.update({key: expand(value) for key, value in collector.get("env", {}).items()})
        result.update(argv=argv, log=f"{collector['name']}.log")
        print_command(shlex.join(argv), stage_label("evidence", attempt, bracketed=True, run_id=run_id))
        with filtered_log(destination / result["log"]) as log:
            try:
                process = run_command([*sandbox, *argv], cwd=collector_cwd, env=env,
                                         stdout=log, stderr=subprocess.STDOUT,
                                         timeout=collector.get("timeout", 60))
                result.update(exit_code=process.returncode, status="complete" if process.returncode == 0 else "failed")
            except (OSError, subprocess.TimeoutExpired) as error:
                result.update(status="failed", error=diagnostic(error))
        finish(result)
    # Resume uses the published index as the completion marker for collection.
    temporary = destination / "index.json.tmp"
    temporary.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    index = destination / "index.json"
    temporary.replace(index)
    return report_collection(index, results, phase, attempt)


def report_saved_collection(index, attempt):
    try:
        results = json.loads(index.read_text(encoding="utf-8"))
        if not isinstance(results, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("name"), str)
            or item.get("status") not in ("complete", "failed", "skipped") for item in results
        ):
            raise ValueError
    except (OSError, ValueError, RecursionError) as error:
        warn(f"Cannot verify saved collection ({type(error).__name__}). Inspect {index}")
        return "FAIL (invalid saved index)"
    return report_collection(index, results, "before", attempt)


def report_collection(index, results, phase, attempt):
    problems = [item for item in results if item["status"] in ("failed", "skipped")]
    failed = sum(item["status"] == "failed" for item in problems)
    if problems:
        lines = [f"Evidence collection ({phase}, attempt {attempt}): {failed} failed, {len(problems) - failed} skipped."]
        for item in problems:
            reason = item.get("reason") or item.get("error") or f"exit {item.get('exit_code')}"
            lines.append(f"  {item['name']} {item['status']}: {reason}")
        lines.append(f"  Index: {index}")
        warn(redact("\n".join(lines)))
    complete = len(results) - len(problems)
    if not results:
        return "SKIPPED (empty collection)"
    if not problems:
        return f"PASS ({complete}/{len(results)} collected)"
    status = "FAIL" if failed else "PARTIAL" if complete else "SKIPPED"
    return f"{status} ({complete} collected, {failed} failed, {len(problems) - failed} skipped)"
