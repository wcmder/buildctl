"""Subprocess boundaries for Git and the Codex agent runner."""

import json
import os
from pathlib import Path
import platform
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread


def git(cwd, *args, env=None):
    return subprocess.check_output(
        ["git", "-C", str(cwd), *args], env=env, stderr=subprocess.PIPE
    )


def snapshot(workspace, index):
    """Capture the proposed patch without changing the checkout's index."""
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    index.unlink(missing_ok=True)
    git(workspace, "read-tree", "HEAD", env=env)
    git(workspace, "add", "-A", env=env)
    return git(workspace, "write-tree", env=env).decode().strip()


def codex_executable():
    executable = shutil.which("codex")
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


def show_command_events(events, stage, attempt):
    while True:
        offset = events.tell()
        line = events.readline()
        if not line.endswith(b"\n"):
            events.seek(offset)
            return
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") if isinstance(event, dict) else None
        if not isinstance(item, dict) or item.get("type") != "command_execution":
            continue
        if event.get("type") == "item.started" and isinstance(item.get("command"), str):
            print(f"  [{stage} (attempt {attempt})] Running: {json.dumps(item['command'], ensure_ascii=False)}", flush=True)
        elif event.get("type") == "item.completed":
            exit_code = item.get("exit_code")
            status = f"exit {exit_code}" if exit_code is not None else item.get("status", "finished")
            print(f"  Command finished ({status}).", flush=True)


def agent(workspace, evidence, stage, prompt, model, timeout, *, attempt, build_network=False):
    answer = evidence / f"{stage}.md"
    answer.unlink(missing_ok=True)
    sandbox = "workspace-write" if stage == "build" else "read-only"
    network_access = "true" if stage == "build" and build_network else "false"
    command = [
        codex_executable(), "--ask-for-approval", "never", "exec", "--ignore-user-config",
        "--ephemeral", "--sandbox", sandbox, "--output-last-message", str(answer),
        "-c", f"sandbox_workspace_write.network_access={network_access}", "-C", str(workspace),
    ]
    if model:
        command.extend(["--model", model])
    git_executable = shutil.which("git")
    if not git_executable:
        raise FileNotFoundError("Git executable not found on PATH")
    log_path = evidence / f"{stage}.log"
    with TemporaryDirectory(prefix="buildctl-agent-") as bin_dir, log_path.open("wb") as log:
        git_wrapper = Path(bin_dir) / "git"
        policy = Path(__file__).with_name("git_read_only.py").resolve()
        invocation = shlex.join([sys.executable, str(policy), str(Path(git_executable).resolve())])
        git_wrapper.write_text(f'#!/bin/sh\nexec {invocation} "$@"\n')
        git_wrapper.chmod(0o500)
        agent_path = os.pathsep.join([bin_dir, os.environ.get("PATH", os.defpath)])
        command.extend(["-c", f"shell_environment_policy.set.PATH={json.dumps(agent_path)}", "--json", "-"])
        finished = Event()

        def report_progress():
            with log_path.open("rb") as events:
                while not finished.wait(0.25):
                    show_command_events(events, stage, attempt)
                show_command_events(events, stage, attempt)

        progress = Thread(target=report_progress, daemon=True)
        progress.start()
        try:
            subprocess.run(
                command, input=prompt.encode(), stdout=log, stderr=subprocess.STDOUT,
                cwd=workspace, check=True, timeout=timeout,
            )
        finally:
            log.flush()
            finished.set()
            progress.join()
    result = answer.read_text().strip()
    if not result:
        raise ValueError(f"{stage} agent returned an empty report")
    return result


def verify(workspace, source, evidence, checks, *, attempt):
    logs = evidence / "checks"
    logs.mkdir(exist_ok=True)
    results = []
    for check in checks:
        replacements = {"source": str(source), "workspace": str(workspace)}

        def expand(value):
            for key, replacement in replacements.items():
                value = value.replace("{" + key + "}", replacement)
            return value

        argv = [expand(arg) for arg in check["argv"]]
        env = {**os.environ, **{key: expand(value) for key, value in check.get("env", {}).items()}}
        log_path = logs / (check["name"] + ".log")
        result = {"name": check["name"], "argv": argv, "log": str(log_path.relative_to(evidence))}
        with log_path.open("wb") as log:
            try:
                print(f"  [verify (attempt {attempt})] Running: {shlex.join(argv)}", flush=True)
                process = subprocess.run(
                    argv, cwd=workspace, env=env, stdout=log, stderr=subprocess.STDOUT,
                    timeout=check.get("timeout", 300),
                )
                result["exit_code"] = process.returncode
            except (OSError, subprocess.TimeoutExpired) as error:
                result["error"] = str(error)
        results.append(result)
    (evidence / "checks.json").write_text(json.dumps(results, indent=2) + "\n")
    return all(result.get("exit_code") == 0 for result in results)
