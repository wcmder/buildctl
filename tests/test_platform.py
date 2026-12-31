"""Platform boundary tests with local commands and simulated sandbox responses."""

from pathlib import Path
import io
import json
import os
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import windows_native
from agent_profiles import PROFILES
from buildctl import codex_sandbox_fixture, gateway, git_read_only, runner, windows_runtime
from buildctl.locking import run_lock
from buildctl.processes import owned_process, run_command
from buildctl.verification import checkout_digest
from buildctl.windows_files import validate_name, validate_relative


class Platform(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def test_lock_contention_and_release_across_processes(self):
        path = self.root / "run lock"
        script = (
            "from pathlib import Path; import sys; from buildctl.locking import run_lock\n"
            "path = Path(sys.argv[1])\n"
            "try:\n with run_lock(path, path.parent): pass\n"
            "except ValueError as error:\n print(error); sys.exit(1)\n"
        )
        command = [sys.executable, "-c", script, str(path)]
        with run_lock(path, self.root):
            blocked = run_command(command, timeout=10, capture_output=True)
            self.assertEqual(blocked.returncode, 1, blocked.stderr)
            self.assertIn(b"another process is already running", blocked.stdout)
        run_command(command, timeout=10, capture_output=True, check=True)
        with self.assertRaises(KeyboardInterrupt), run_lock(path, self.root):
            raise KeyboardInterrupt
        run_command(command, timeout=10, capture_output=True, check=True)

    def test_native_command_preserves_arguments_and_bytes(self):
        command = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.argv[1].encode())",
                   "déjà vu & literal \"quote\" \\"]
        result = run_command(command, timeout=10, capture_output=True, check=True)
        self.assertEqual(result.stdout, command[-1].encode())

    def test_windows_executable_lookup_skips_script_and_relative_directory(self):
        (self.root / "codex.cmd").touch()
        with patch.dict(os.environ, PATH=os.pathsep.join(["relative", str(self.root)])):
            self.assertIsNone(windows_runtime.executable("codex"))
            expected = self.root / "codex.exe"
            expected.touch()
            self.assertEqual(windows_runtime.executable("codex"), str(expected))

    def test_windows_agent_and_gateway_fail_before_side_effects(self):
        with patch.object(sys, "platform", "win32"), patch.object(runner, "archive_existing") as archive, \
                patch.object(windows_runtime, "git_launcher"), \
                patch.object(runner, "codex_executable", return_value="codex.exe"), \
                patch.object(windows_runtime, "check_agent_sandbox", side_effect=ValueError("probe denied")), \
                patch.object(runner, "run_command") as workload:
            with self.assertRaisesRegex(ValueError, "probe denied"):
                runner.agent(self.root, self.root, "build", "", None, 1, attempt=1, standalone=True)
            archive.assert_not_called()
            workload.assert_not_called()
            with self.assertRaisesRegex(ValueError, "requires macOS Keychain"):
                gateway.profile("fixture")

    def test_windows_agent_uses_the_stage_configuration_that_passed_preflight(self):
        def respond(command, **_):
            Path(command[command.index("--output-last-message") + 1]).write_text("result", encoding="utf-8")

        for stage, writable, network, *variants in PROFILES:
            mode = variants[0] if variants else "workspace"
            with self.subTest(stage=stage, mode=mode, network=network), patch.object(sys, "platform", "win32"), \
                    patch.object(windows_runtime, "executable", return_value="git.exe"), \
                    patch.object(windows_runtime, "git_launcher"), \
                    patch.object(runner, "codex_executable", return_value="codex.exe"), \
                    patch.object(windows_runtime, "check_agent_sandbox") as preflight, \
                    patch.object(runner, "run_command", side_effect=respond) as workload:
                self.assertEqual(runner.agent(
                    self.root, self.root, stage, "", None, 1, attempt=1, allow_network=network,
                    standalone=mode == "standalone", artifact_build=mode == "artifact",
                    offline=not network and mode != "standalone",
                ), "result")
                command = workload.call_args.args[0]
                preflight.assert_called_once_with(command, writable=writable, network=network)
                self.assertIn("workspace-write" if writable else "read-only", command)
                self.assertIn(f"sandbox_workspace_write.network_access={str(network).lower()}", command)
                if not network and mode != "standalone":
                    self.assertIn('web_search="disabled"', command)

    def test_native_harness_stops_after_probe_and_propagates_failure(self):
        with patch.object(sys, "platform", "win32"), \
                patch.object(windows_runtime, "executable", return_value="git.exe"), \
                patch.object(windows_runtime, "git_launcher"), \
                patch.object(runner, "codex_executable", return_value="codex.exe"), \
                patch.object(windows_runtime, "check_agent_sandbox") as probe:
            for profile in PROFILES:
                windows_native.check_profile(self.root, self.root, *profile)
            self.assertEqual(probe.call_count, len(PROFILES))
            probe.side_effect = ValueError("probe failed")
            with self.assertRaisesRegex(ValueError, "probe failed"):
                windows_native.check_profile(self.root, self.root, *PROFILES[0])

    def test_agent_probe_requires_a_successful_command_event(self):
        command = "& 'python.exe' 'sandbox_probe.py'"
        item = {"type": "command_execution", "command": command, "exit_code": 0, "aggregated_output": "passed\n"}
        def event(item):
            return json.dumps({"type": "item.completed", "item": item}).encode()

        self.assertTrue(windows_runtime.agent_probe_passed(event(item), command))
        self.assertFalse(windows_runtime.agent_probe_passed(event({**item, "exit_code": 1}), command))
        self.assertFalse(windows_runtime.agent_probe_passed(event({**item, "type": "agent_message"}), command))
        self.assertFalse(windows_runtime.agent_probe_passed(event({**item, "command": "echo passed"}), command))

    def test_agent_probe_rejects_malformed_command_events(self):
        command = "& 'python.exe' 'sandbox_probe.py'"
        item = {"type": "command_execution", "command": command, "exit_code": 0, "aggregated_output": "passed"}
        for field, invalid in (
            ("exit_code", False), ("exit_code", 0.0), ("command", None),
            ("command", [command]), ("aggregated_output", None),
        ):
            with self.subTest(field=field, value=invalid):
                event = {"type": "item.completed", "item": {**item, field: invalid}}
                self.assertFalse(windows_runtime.agent_probe_passed(json.dumps(event).encode(), command))

    def test_agent_preflight_runs_transcript_against_a_disposable_workspace(self):
        from contextlib import nullcontext

        command = ["codex.exe", "exec", "--sandbox", "workspace-write", "--output-last-message", "report",
                   "-C", str(self.root), "--json", "-"]

        def run(argv, *, cwd, env, **_):
            self.assertNotEqual(cwd, self.root)
            self.assertEqual(argv[argv.index("-C") + 1], str(cwd))
            self.assertNotEqual(argv[argv.index("--output-last-message") + 1], "report")
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertIn('model_providers.buildctl_probe.base_url="http://127.0.0.1:20001/v1"', argv)
            (cwd / "output").touch()
            item = {"type": "command_execution", "command": endpoint.call_args.args[0],
                    "exit_code": 0, "aggregated_output": "passed\n"}
            output = json.dumps({"type": "item.completed", "item": item}).encode()
            return subprocess.CompletedProcess(argv, 0, output, b"")

        with patch.object(windows_runtime.socket, "socket") as listener, \
                patch.object(windows_runtime, "collector_environment", return_value={}), \
                patch.object(codex_sandbox_fixture, "responses",
                             return_value=nullcontext("http://127.0.0.1:20001/v1")) as endpoint, \
                patch.object(windows_runtime, "run_command", side_effect=run):
            listener.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 20000)
            windows_runtime.check_agent_sandbox(command, writable=True, network=False)
        self.assertEqual(command[-4:], ["-C", str(self.root), "--json", "-"])

    def test_agent_fixture_streams_only_the_scripted_probe_and_final_response(self):
        command = "& 'python.exe' 'probe.py'"
        with patch.object(codex_sandbox_fixture, "ThreadingHTTPServer") as server, \
                codex_sandbox_fixture.responses(command):
            handler_class = server.call_args.args[1]

            def post(inputs, tools):
                handler = object.__new__(handler_class)
                body = json.dumps({"input": inputs, "tools": tools, "model": "fixture"}).encode()
                handler.path = "/v1/responses"
                handler.headers = {"Content-Length": str(len(body))}
                handler.rfile = io.BytesIO(body)
                handler.wfile = io.BytesIO()
                with patch.object(handler, "send_response") as status, \
                        patch.object(handler, "send_header"), patch.object(handler, "end_headers"):
                    handler.do_POST()
                status.assert_called_once_with(200)
                events = [json.loads(line[6:]) for line in handler.wfile.getvalue().splitlines()
                          if line.startswith(b"data: ")]
                self.assertEqual(events[-1]["type"], "response.completed")
                return events[-1]["response"]["output"][0]

            tool = post([], [{"name": "shell_command"}])
            self.assertEqual(tool["name"], "shell_command")
            self.assertEqual(json.loads(tool["arguments"]), {"command": command})
            output = post([{"type": "function_call_output", "call_id": tool["call_id"]}], [])
            self.assertEqual(output["type"], "message")

    def test_windows_sandbox_failure_stops_before_manifest_command(self):
        checks = [{"name": "fixture", "argv": ["never-run"]}]
        failed = subprocess.CompletedProcess([], 1, b"", b"fixture sandbox error")
        with patch.object(sys, "platform", "win32"), patch.object(runner, "codex_executable", return_value="codex.exe"), \
                patch.object(windows_runtime.socket, "socket") as listener, \
                patch.object(windows_runtime, "run_command", return_value=failed) as probe, \
                patch.object(runner, "run_command") as command:
            listener.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 20000)
            with self.assertRaisesRegex(ValueError, "did not demonstrate required"):
                runner.verify(self.root, self.root, self.root, checks, attempt=1, offline=True)
            self.assertIn("permissions.buildctl-offline.network.enabled=false", probe.call_args.args[0])
            command.assert_not_called()

    def test_windows_manifest_command_uses_the_profile_that_passed_preflight(self):
        checks = [{"name": "fixture", "argv": [sys.executable, "-c", "pass"]}]
        passed = subprocess.CompletedProcess([], 0, b"passed\n", b"")
        with patch.object(sys, "platform", "win32"), \
                patch.object(runner, "codex_executable", return_value="codex.exe"), \
                patch.object(windows_runtime.socket, "socket") as listener, \
                patch.object(windows_runtime, "run_command", return_value=passed) as probe, \
                patch.object(runner, "run_command", return_value=passed) as command:
            listener.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 20000)
            self.assertTrue(runner.verify(self.root, self.root, self.root, checks, attempt=1, offline=True))
        probe_argv = probe.call_args.args[0]
        workload_argv = command.call_args.args[0]
        self.assertEqual(probe_argv[:probe_argv.index("--") + 1], workload_argv[:-3])
        self.assertEqual(workload_argv[-3:], checks[0]["argv"])
        self.assertEqual(probe_argv[-3:], ["yes", "no", "20000"])

    def test_windows_collector_preflight_controls_dispatch(self):
        sources = [{"name": "fixture", "argv": ["fixture.exe", "café notes"]}]
        failure = ValueError("probe denied")
        with patch.object(sys, "platform", "win32"), \
                patch.object(runner, "codex_executable", return_value="codex.exe"), \
                patch.object(windows_runtime, "check_sandbox", side_effect=failure) as preflight, \
                patch.object(windows_runtime, "collector_environment", return_value={}), \
                patch.object(runner, "run_command", return_value=subprocess.CompletedProcess([], 0)) as command:
            with self.assertRaisesRegex(ValueError, "probe denied"):
                runner.collect_evidence(self.root, self.root, self.root, sources, attempt=1, offline=True)
            command.assert_not_called()
            index = self.root / "evidence/before/index.json"
            self.assertFalse(index.exists())
            preflight.side_effect = None
            preflight.reset_mock()
            runner.collect_evidence(self.root, self.root, self.root, sources, attempt=1, offline=True)
            argv = command.call_args.args[0]
            preflight.assert_called_once_with(argv[:-2], writable=False, network=False)
            self.assertIn("permissions.buildctl-evidence.network.enabled=false", argv)
            self.assertEqual(argv[-2:], sources[0]["argv"])
            self.assertEqual(json.loads(index.read_text(encoding="utf-8"))[0]["status"], "complete")

    @unittest.skipUnless(sys.platform == "win32", "requires a native Windows launcher")
    def test_native_git_launcher_runs_inspection(self):
        git = windows_runtime.executable("git")
        self.assertIsNotNone(git, "Git for Windows is required for workspace regression tests")
        directory = self.root / "café notes"
        directory.mkdir()
        windows_runtime.git_launcher(directory, git)
        actual = run_command([str(directory / "git.exe"), "--version"], timeout=10, capture_output=True, check=True)
        expected = run_command([git, "--version"], timeout=10, capture_output=True, check=True)
        self.assertEqual(actual.stdout, expected.stdout)

    def test_windows_git_policy_preserves_argv_and_blocks_mutations(self):
        stub = str(self.root / "git fixture.exe")
        args = ["-C", str(self.root / "café & notes"), "diff", "--", 'a "quote".txt']
        with patch.object(sys, "platform", "win32"), patch.object(subprocess, "call", return_value=0) as launch:
            with patch.object(sys, "argv", ["git", stub, *args]), self.assertRaises(SystemExit) as allowed:
                git_read_only.main()
            self.assertEqual(allowed.exception.code, 0)
            launch.assert_called_once_with([stub, "--no-pager", "--no-optional-locks",
                                            *args[:3], "--no-ext-diff", "--no-textconv", *args[3:]])
            launch.reset_mock()
            for prohibited in (["add", "file"], ["diff", "--output=x"], ["log", "--ext-diff"]):
                with patch.object(sys, "argv", ["git", stub, *prohibited]), self.assertRaises(SystemExit):
                    git_read_only.main()
            launch.assert_not_called()

    def test_windows_invalid_filenames(self):
        for name in ("NUL.txt", "COM¹", "AUX .txt", "file:stream", "name.", "name "):
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_name(name)
        for path in (r"C:\output", r"C:output", r"..\output"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_relative(path)
        validate_relative(r"folder\café notes.md")

    def test_native_fingerprint_includes_ignored_files(self):
        (self.root / ".git").mkdir()
        metadata = self.root / ".git" / "placeholder"
        before = checkout_digest(self.root)
        metadata.write_text("excluded", encoding="utf-8")
        self.assertEqual(before, checkout_digest(self.root))
        (self.root / ".gitignore").write_text("runtime/\n", encoding="utf-8")
        runtime = self.root / "runtime"
        runtime.mkdir()
        config = runtime / "café notes.txt"
        config.write_text("first", encoding="utf-8")
        before = checkout_digest(self.root)
        config.write_text("other", encoding="utf-8")
        self.assertNotEqual(before, checkout_digest(self.root))

    def test_source_python_expands_for_the_host(self):
        evidence = self.root / "attempt"
        evidence.mkdir()
        for platform, relative in (("darwin", ".venv/bin/python"), ("win32", ".venv/Scripts/python.exe")):
            interpreter = self.root / relative
            interpreter.parent.mkdir(parents=True, exist_ok=True)
            interpreter.touch()
            checks = [{"name": "syntax", "argv": ["{source_python}", "-c", "pass"]}]
            result = subprocess.CompletedProcess([], 0)
            with patch.object(sys, "platform", platform), patch.object(runner, "run_command", return_value=result) as run:
                self.assertTrue(runner.verify(self.root, self.root, evidence, checks, attempt=1))
                self.assertEqual(run.call_args.args[0][0], str(interpreter))

    @unittest.skipUnless(sys.platform == "win32", "requires a native Windows Job Object")
    def test_windows_job_cleans_up_descendant_holding_pipe(self):
        for status in (0, 7):
            with self.subTest(status=status):
                script = (
                    "import subprocess, sys; "
                    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                    f"print('leader finished'); sys.exit({status})"
                )
                result = run_command([sys.executable, "-c", script], timeout=10, capture_output=True)
                self.assertEqual(result.returncode, status)
                self.assertEqual(result.stdout.strip(), b"leader finished")

    @unittest.skipUnless(sys.platform == "win32", "requires a native Windows Job Object")
    def test_windows_job_cleans_up_on_timeout_and_interrupt(self):
        import ctypes
        from ctypes import wintypes
        from time import monotonic, sleep

        from buildctl.windows_process import _function

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = _function(kernel, "OpenProcess", wintypes.HANDLE,
                                 wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        wait = _function(kernel, "WaitForSingleObject", wintypes.DWORD, wintypes.HANDLE, wintypes.DWORD)
        close = _function(kernel, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
        child = (
            "import os, sys, time; from pathlib import Path; "
            "Path(sys.argv[1]).write_text(str(os.getpid()), encoding='ascii'); time.sleep(60)"
        )
        leader = (
            "import subprocess, sys, time; "
            "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]]); "
            "time.sleep(60)"
        )
        for exception in (subprocess.TimeoutExpired, KeyboardInterrupt):
            with self.subTest(exception=exception):
                marker = self.root / exception.__name__
                descendant = None
                try:
                    with self.assertRaises(exception), owned_process(
                        [sys.executable, "-c", leader, child, str(marker)],
                    ) as process:
                        deadline = monotonic() + 10
                        while monotonic() < deadline:
                            if marker.is_file() and (pid := marker.read_text(encoding="ascii")):
                                break
                            sleep(0.02)
                        else:
                            self.fail("The descendant did not report its PID")
                        descendant = open_process(0x00100000, False, int(pid))  # SYNCHRONIZE
                        self.assertTrue(descendant)
                        self.assertEqual(wait(descendant, 0), 258)  # WAIT_TIMEOUT
                        if exception is KeyboardInterrupt:
                            raise KeyboardInterrupt
                        process.communicate(timeout=0.1)
                    self.assertEqual(wait(descendant, 5000), 0)  # WAIT_OBJECT_0
                finally:
                    if descendant:
                        close(descendant)
