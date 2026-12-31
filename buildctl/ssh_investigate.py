"""Run an investigation command through an explicitly configured SSH alias."""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

if __package__:
    from .processes import run_command
else:
    # Live prompts invoke this file by absolute path from a stage scratch directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from buildctl.processes import run_command


def connection_settings(connection, section):
    """Validate the selected connection before building SSH arguments."""
    if not isinstance(connection, dict):
        raise ValueError("configuration root must be a JSON object")
    for key in section.split(".") if section else ():
        if not key or not isinstance(connection.get(key), dict):
            raise ValueError(f"section {section!r} must identify a JSON object")
        connection = connection[key]
    ssh = connection.get("ssh", connection)
    if not isinstance(ssh, dict):
        raise ValueError("ssh must be a JSON object")
    host = ssh.get("host", connection.get("host"))
    if host is None and "host" not in ssh and "host" not in connection:
        url = connection.get("url", "")
        if not isinstance(url, str):
            raise ValueError("url must be a string")
        try:
            host = urlsplit(url).hostname
        except ValueError:
            raise ValueError("invalid connection url") from None
    if (not isinstance(host, str) or not host or host.startswith("-")
            or not host.isprintable() or any(c.isspace() for c in host)):
        raise ValueError("invalid SSH host or missing url hostname")
    username = ssh.get("username")
    if not isinstance(username, str) or not username.strip() or not username.isprintable():
        raise ValueError("invalid SSH username")
    port = ssh.get("port", 22)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid SSH port")
    return ssh, host, username, port


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="JSON connection configuration")
    parser.add_argument("--section", default="", help="optional dotted connection section in the JSON config")
    parser.add_argument("target", help="target name mapped by BUILDCTL_SSH_<TARGET>")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.target):
        parser.error("target must contain letters, numbers, underscores, or hyphens")
    variable = "BUILDCTL_SSH_" + args.target.upper().replace("-", "_")
    host = os.environ.get(variable, "")
    password_variable = None
    options = []
    if args.config:
        try:
            connection = json.loads(args.config.read_text(encoding="utf-8"))
            ssh, host, username, port = connection_settings(connection, args.section)
            options = ["-l", username, "-p", str(port)]
            if "password" in ssh:
                if sys.platform == "win32":
                    raise ValueError("Windows SSH requires an OpenSSH key or agent; password askpass requires POSIX")
                reference = ssh["password"]
                if not isinstance(reference, dict) or set(reference) != {"env"}:
                    raise ValueError("SSH password requires an environment variable reference")
                password_variable = reference["env"]
                if not isinstance(password_variable, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", password_variable):
                    raise ValueError("invalid password environment variable name")
                if not os.environ.get(password_variable):
                    raise ValueError(f"set the password environment variable {password_variable}")
        except (OSError, ValueError) as error:
            parser.error(f"could not load SSH configuration {args.config}: {error}")
    elif not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@-]*", host):
        parser.error(f"set {variable} to an SSH config alias or user@host")
    command = args.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("provide a remote command after the target")
    try:
        with TemporaryDirectory(prefix=".buildctl-askpass-", dir=Path.cwd()) as temporary:
            environment = os.environ.copy()
            if password_variable:
                askpass = Path(temporary) / "askpass"
                code = f"import os,sys; sys.stdout.write(os.environ[{password_variable!r}] + chr(10))"
                askpass.write_text(f"#!/bin/sh\nexec {shlex.join([sys.executable, '-c', code])}\n", encoding="utf-8")
                askpass.chmod(0o700)
                environment.update(SSH_ASKPASS=str(askpass), SSH_ASKPASS_REQUIRE="force", DISPLAY=environment.get("DISPLAY") or ":0")
                options.extend(["-o", "PreferredAuthentications=password,keyboard-interactive", "-o", "NumberOfPasswordPrompts=1"])
            result = run_command([
                "ssh", "-T", "-o", f"BatchMode={'no' if password_variable else 'yes'}", "-o", "StrictHostKeyChecking=yes",
                "-o", "ClearAllForwardings=yes", "-o", "ForwardAgent=no",
                "-o", "ConnectTimeout=10", *options, host, shlex.join(command),
            ], timeout=60, env=environment, stdin=subprocess.DEVNULL)
        return result.returncode
    except subprocess.TimeoutExpired:
        print("SSH investigation timed out after 60 seconds", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"SSH investigation failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
