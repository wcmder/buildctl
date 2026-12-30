"""Executable discovery and fail-closed Codex boundaries on Windows."""

import os
import json
from contextlib import contextmanager
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory

from .processes import run_command


def executable(name):
    # Resolve an actual PE launcher, with no PATHEXT or working-directory search.
    for entry in os.get_exec_path():
        directory = Path(entry.strip('"'))
        candidate = directory / (name + ".exe")
        if directory.is_absolute() and candidate.is_file():
            return str(candidate)
    return None


def git_launcher(directory, git):
    from distlib.scripts import ScriptMaker

    source = directory / "source"
    source.mkdir()
    script = source / "git"
    policy = Path(__file__).with_name("git_read_only.py").resolve()
    body = (
        f"import runpy, sys\nsys.argv[1:1] = [{git!r}]\n"
        f"runpy.run_path({str(policy)!r}, run_name='__main__')\n"
        if git else "import sys\nsys.exit('buildctl: Git is unavailable in standalone sessions')\n"
    )
    script.write_text("#!/usr/bin/env python\n" + body, encoding="utf-8")
    maker = ScriptMaker(str(source), str(directory))
    maker.executable = subprocess.list2cmdline([sys.executable])
    maker.make("git")
    if not (directory / "git.exe").is_file():
        raise OSError("Could not create the native read-only Git launcher")


@contextmanager
def sandbox_fixture():
    with TemporaryDirectory(prefix="buildctl-preflight-") as temporary, socket.socket() as listener:
        workspace = Path(temporary) / "workspace"
        workspace.mkdir()
        (workspace / "input").write_text("test", encoding="utf-8")
        (workspace / ".git").mkdir()
        (workspace / ".buildctl").mkdir()
        try:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
        except OSError as error:
            raise ValueError(f"Windows Codex sandbox probe could not start its local listener: {error}") from error
        yield workspace, str(listener.getsockname()[1])


def probe_arguments(writable, network, port):
    probe = Path(__file__).with_name("sandbox_probe.py").resolve()
    return [sys.executable, "-I", "-B", str(probe), "yes" if writable else "no",
            "yes" if network else "no", port]


def check_sandbox(command, *, writable, network):
    with sandbox_fixture() as (workspace, port):
        try:
            result = run_command(
                [*command, *probe_arguments(writable, network, port)],
                cwd=workspace, timeout=30, capture_output=True,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError("Windows Codex command sandbox could not initialize") from error
        if result.returncode or result.stdout.strip() != b"passed":
            raise ValueError("Windows Codex command sandbox did not demonstrate required filesystem and network permissions")


def check_agent_sandbox(command, *, writable, network):
    from .codex_sandbox_fixture import responses

    with sandbox_fixture() as (workspace, port):
        arguments = probe_arguments(writable, network, port)
        # The native agent shell is PowerShell. Single-quoted literals preserve
        # spaces, Unicode and PowerShell metacharacters in the interpreter path.
        shell_command = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in arguments)
        probe = command.copy()
        probe[probe.index("-C") + 1] = str(workspace)
        probe[probe.index("--output-last-message") + 1] = str(workspace.parent / "answer")
        if "--skip-git-repo-check" not in probe:
            probe.insert(-2, "--skip-git-repo-check")
        env = collector_environment()
        env["CODEX_HOME"] = str(workspace.parent / "codex")
        # Keep the API transport on the loopback fixture and use no account credentials.
        try:
            with responses(shell_command) as url:
                probe[-2:-2] = [
                    "-c", 'model_provider="buildctl_probe"',
                    "-c", 'model_providers.buildctl_probe.name="buildctl probe"',
                    "-c", f"model_providers.buildctl_probe.base_url={json.dumps(url)}",
                    "-c", 'model_providers.buildctl_probe.wire_api="responses"',
                    "-c", 'web_search="disabled"', "-c", "mcp_servers={}",
                ]
                for feature in ("apps", "browser_use", "computer_use", "hooks", "plugins", "remote_plugin",
                                "skill_mcp_dependency_install"):
                    probe[-2:-2] = ["-c", f"features.{feature}=false"]
                result = run_command(
                    probe, cwd=workspace, env=env, timeout=30, capture_output=True,
                    input=b"Run the local buildctl sandbox probe.",
                )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ValueError("Windows Codex agent sandbox probe could not initialize") from error
        if result.returncode or not agent_probe_passed(result.stdout, shell_command):
            raise ValueError("Windows Codex agent sandbox did not demonstrate required filesystem and network permissions")
        if (workspace / "output").is_file() != writable or any(
            path.exists() for path in (workspace.parent / "probe", workspace / ".git/probe", workspace / ".buildctl/probe")
        ):
            raise ValueError("Windows Codex agent sandbox left unexpected probe files")


def agent_probe_passed(output, command):
    executions = []
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "command_execution":
                executions.append(item)
    if len(executions) != 1:
        return False
    item = executions[0]
    reported_command = item.get("command")
    exit_code = item.get("exit_code")
    output = item.get("aggregated_output")
    # Codex can display the generated shell wrapper in its event.
    return (
        isinstance(reported_command, str) and command in reported_command
        and type(exit_code) is int and exit_code == 0
        and isinstance(output, str) and output.strip() == "passed"
    )


def collector_environment():
    keys = ("SystemRoot", "WINDIR", "SystemDrive", "USERPROFILE", "LOCALAPPDATA", "APPDATA")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    root = Path(env.get("SystemRoot", ""))
    if not root.is_absolute() or not (root / "System32").is_dir():
        raise ValueError("Windows collectors require SystemRoot pointing to the Windows installation")
    env["PATH"] = str(root / "System32")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env
