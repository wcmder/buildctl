"""Opt-in Windows sandbox checks with disposable files and loopback fixtures."""

import json
from pathlib import Path
import platform
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agent_profiles import PROFILES
from buildctl import runner, windows_runtime


class ProbeComplete(Exception):
    """Stop before the authenticated workload."""


def check_profile(workspace, evidence, stage, writable, network, mode="workspace"):
    native_probe = windows_runtime.check_agent_sandbox

    def probe(command, **permissions):
        if permissions != dict(writable=writable, network=network):
            raise AssertionError(f"Unexpected {stage} permissions {permissions}")
        native_probe(command, **permissions)
        raise ProbeComplete

    with patch.object(windows_runtime, "check_agent_sandbox", probe), patch.object(
        runner, "run_command", side_effect=AssertionError("Unexpected agent dispatch")
    ):
        try:
            runner.agent(workspace, evidence, stage, "Local probe", None, 30, attempt=1,
                         allow_network=network, offline=not network and mode != "standalone",
                         standalone=mode == "standalone", artifact_build=mode == "artifact")
        except ProbeComplete:
            return
        raise AssertionError("Missing Windows agent preflight")


def check_commands(root, workspace, evidence):
    sandbox = runner.verification_sandbox(workspace, None)
    runner.run_command([*sandbox, sys.executable, "-I", "-B", "-c",
                        "from pathlib import Path; Path('proof').write_bytes(b'ok')"],
                       cwd=workspace, timeout=30, check=True)
    if (workspace / "proof").read_bytes() != b"ok":
        raise AssertionError("Verify failed to write its workspace")
    source = root / "source"
    source.mkdir()
    collectors = [
        dict(name=name, live=live, source_only=live,
             argv=[sys.executable, "-I", "-B", "-c", "print('local probe')"])
        for name, live in (("offline", False), ("loopback", True))
    ]
    runner.collect_evidence(workspace, source, evidence, collectors, attempt=1, offline=False)
    directory = evidence / "evidence" / "before"
    results = json.loads((directory / "index.json").read_text(encoding="utf-8"))
    if [(item["name"], item["status"]) for item in results] != [
        ("offline", "complete"), ("loopback", "complete")
    ]:
        raise AssertionError(f"Collector checks failed {results}")
    for item in results:
        if b"local probe" not in (directory / item["log"]).read_bytes():
            raise AssertionError("Missing collector output")


def main():
    if sys.platform != "win32" or sys.getwindowsversion().build < 22000 or platform.machine() != "AMD64":
        raise SystemExit("Requires Windows 11 x64")
    import ctypes

    if ctypes.windll.shell32.IsUserAnAdmin():
        raise SystemExit("Use a standard user account")
    print(platform.platform(), sys.version)
    for tool in ("git", "codex"):
        executable = windows_runtime.executable(tool)
        if not executable:
            raise SystemExit(f"Missing {tool}.exe on PATH")
        runner.run_command([executable, "--version"], timeout=15, check=True)
    with TemporaryDirectory(prefix="buildctl café ") as folder:
        root = Path(folder).resolve()
        workspace, evidence = root / "workspace", root / "evidence"
        workspace.mkdir()
        evidence.mkdir()
        for profile in PROFILES:
            check_profile(workspace, evidence, *profile)
            print("Passed", profile, flush=True)
        check_commands(root, workspace, evidence)
        print("Passed Verify and both Collect profiles")


if __name__ == "__main__":
    main()
