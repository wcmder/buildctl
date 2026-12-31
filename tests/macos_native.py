"""Opt-in macOS checks with synthetic commands, disposable files and loopback only."""

import json
from pathlib import Path
import shlex
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from buildctl import gateway, processes, runner
from buildctl.codex_sandbox_fixture import responses
from buildctl.windows_runtime import agent_probe_passed
from test_process_lifecycle import worker_survived
from agent_profiles import PROFILES


PROBE = '''from pathlib import Path
import socket
import sys

root = Path.cwd()
if (root / "input").read_text() != "fixture":
    sys.exit("unexpected working directory")
for path, allowed in ((root / "output", sys.argv[1] == "yes"),
                      (root / ".git" / "marker", False),
                      (root.parent / "staging" / "marker", False)):
    try:
        path.touch(exist_ok=False)
    except PermissionError:
        if allowed:
            sys.exit("workspace write denied")
    else:
        if not allowed:
            sys.exit("unexpected write permission")
try:
    with socket.create_connection(("127.0.0.1", int(sys.argv[3])), timeout=2):
        pass
except PermissionError:
    if sys.argv[2] == "yes":
        sys.exit("loopback denied")
else:
    if sys.argv[2] != "yes":
        sys.exit("unexpected loopback permission")
print("passed")
'''


def environment(root):
    home = root / "home"
    tmp = root / "temp"
    home.mkdir()
    (home / ".codex").mkdir()
    tmp.mkdir()
    return dict(HOME=str(home), CODEX_HOME=str(home / ".codex"), TMPDIR=str(tmp),
                PATH="/usr/bin:/bin:/usr/sbin:/sbin", SHELL="/bin/zsh", LANG="en_US.UTF-8")


def check_profile(stage, writable, network, mode="workspace"):
    with TemporaryDirectory(prefix="native-check-") as folder, socket.socket() as listener:
        root = Path(folder).resolve()
        workspace = root / "workspace"
        evidence = root / "staging"
        workspace.mkdir()
        evidence.mkdir()
        (workspace / ".git").mkdir()
        (workspace / "input").write_text("fixture")
        script = root / "probe.py"
        script.write_text(PROBE)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        command = shlex.join([sys.executable, "-I", "-B", str(script), "yes" if writable else "no",
                              "yes" if network else "no", str(listener.getsockname()[1])])
        env = environment(root)

        def local_dispatch(argv, **options):
            # Keep the actual agent sandbox flags. Replace only the provider and account environment.
            with responses(command) as url:
                settings = ['model_provider="local_fixture"', 'model_providers.local_fixture.name="local"',
                            f'model_providers.local_fixture.base_url={json.dumps(url)}',
                            'model_providers.local_fixture.wire_api="responses"']
                extra = [arg for setting in settings for arg in ("-c", setting)]
                if "--skip-git-repo-check" not in argv:
                    extra.append("--skip-git-repo-check")
                return processes.run_command([*argv[:-2], *extra, *argv[-2:]], env=env, **options)

        with patch.object(runner, "run_command", local_dispatch):
            runner.agent(workspace, evidence, stage, "Run the local permission check.", "gpt-6.2-sol",
                         30, attempt=1, standalone=mode == "standalone", artifact_build=mode == "artifact",
                         offline=not network and mode != "standalone", allow_network=network)
        transcript = (evidence / f"{stage}.jsonl").read_bytes()
        if not agent_probe_passed(transcript, command):
            raise ValueError(f"{stage} did not produce a successful native command event")
        if (workspace / "output").is_file() != writable or any(
                path.exists() for path in (workspace / ".git/marker", evidence / "marker")):
            raise ValueError(f"{stage} file results differ from its permission profile")
        print(f"{mode} {stage} writable={writable} network={network} passed", flush=True)


if __name__ == "__main__":
    if sys.platform != "darwin":
        raise SystemExit("This check requires macOS")
    gateway.check_sandbox()
    print("Gateway preflight passed")
    for profile in PROFILES:
        try:
            check_profile(*profile)
        except subprocess.SubprocessError as error:
            raise SystemExit(runner.diagnostic(error)) from None

    for outcome in ("success", "failure", "timeout", "interrupt"):
        if worker_survived(outcome):
            raise SystemExit(f"Owned worker survived {outcome}")
        print(f"Owned worker cleanup after {outcome} passed")
    if worker_survived("success", separate=True):
        print("Partial containment: separate-session worker responded after group cleanup and then exited.")
    else:
        print("Separate-session worker exited before acknowledging the cleanup check.")
