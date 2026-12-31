"""Failure paths exercised without live services or user-owned run state."""

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from buildctl import cli, evidence, prompts, routing, runner, storage, workflow
from buildctl.layout import RunLayout


class ErrorHandling(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.layout = RunLayout.for_run(self.root, "123456abcdef")
        self.run = self.layout.staging
        self.run.mkdir(parents=True)
        self.layout.goal.write_text("fixture")
        storage.initialize_state(self.layout.state)
        self.meta = dict(workflow_version=workflow.WORKFLOW_VERSION, interactive=False, debug=False,
                         source=str(self.root), standalone=True, solution_only=True, in_place=False,
                         check_mode="read-only", project={}, goal="fixture", target=None,
                         timeout=30, max_revisions=1, models=cli.resolve_models({}))
        self.layout.metadata.write_text(json.dumps(self.meta))
        self.folder = self.layout.attempt(1)
        self.folder.mkdir(parents=True)

    def test_live_prompt_helper_from_scratch(self):
        scratch = self.folder / "scratch with spaces"
        scratch.mkdir()
        meta = dict(self.meta, standalone=False, check_mode="live", target="lab")
        prompt = prompts.prompt_for("research", self.run, meta, 1, self.folder)
        command = prompt.split("For authorized remote investigation, use ")[1].split(" -- COMMAND")[0]
        argv = shlex.split(command)
        self.assertEqual(argv[-1], "lab")
        probe = subprocess.run([sys.executable, *argv[1:-1], "--help"], cwd=scratch,
                               capture_output=True, text=True, timeout=15)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertIn("--config", probe.stdout)

    def test_redact_both_git_failure_paths(self):
        error = subprocess.CalledProcessError(128, ["git", "private-argument"], stderr=b"fatal: password=dummy")
        for interactive in (True, False):
            argv = ["buildctl", "--state-dir", str(self.root), "run", "--workspace", ".",
                    "--project", "projects/buildctl.toml", "--goal", "fixture", "--read-only-check",
                    "--in-place", "--interactive" if interactive else "--non-interactive"]
            with patch.object(sys, "argv", argv), patch.object(cli, "workspace_has_changes", side_effect=error), \
                    patch.object(cli, "initialize", side_effect=error), redirect_stderr(io.StringIO()) as stderr:
                if interactive:
                    with self.assertRaises(SystemExit):
                        cli.main()
                else:
                    self.assertEqual(cli.main(), 1)
            self.assertIn("fatal: password=[REDACTED]", stderr.getvalue())
            self.assertNotIn("dummy", stderr.getvalue())
            self.assertNotIn("private-argument", stderr.getvalue())

    def test_saved_inputs_fail_before_dispatch(self):
        for field, value in (("timeout", None), ("timeout", True), ("max_revisions", -1), ("models", None),
                             ("models", {}), ("project", {"checks": [None]}), ("standalone", "false")):
            with self.subTest(field=field, value=value), patch.object(workflow, "agent") as agent:
                self.layout.metadata.write_text(json.dumps({**self.meta, field: value}))
                with self.assertRaisesRegex(ValueError, "run.json"):
                    workflow.execute(self.run)
                agent.assert_not_called()

    def test_invalid_checkpoint_rejected_by_status_and_resume(self):
        for sql in ("UPDATE state SET stage='bad'", "INSERT INTO state SELECT * FROM state",
                    "UPDATE state SET attempt=0", "DELETE FROM origins"):
            with self.subTest(sql=sql), closing(sqlite3.connect(self.layout.state)) as db:
                db.execute(sql)
                db.commit()
                for command in ("status", "resume"):
                    argv = ["buildctl", "--state-dir", str(self.root), command, self.layout.run_id]
                    with patch.object(sys, "argv", argv), patch.object(workflow, "agent") as agent, \
                            redirect_stderr(io.StringIO()) as stderr:
                        self.assertEqual(cli.main(), 1)
                        self.assertIn("state.sqlite", stderr.getvalue())
                        agent.assert_not_called()
            self.layout.state.unlink()
            storage.initialize_state(self.layout.state)

    def test_status_resolves_legacy_and_current_execution_holds(self):
        meta = dict(self.meta, standalone=False, solution_only=False, in_place=True,
                    check_mode="live", target="fixture", revision="0" * 40,
                    project={"checks": [{"name": "fixture", "argv": [sys.executable, "-V"]}]})
        self.layout.metadata.write_text(json.dumps(meta))
        verify = self.folder / "verify.json"
        verify.write_text('{"stage":"verify","outcome":"PASS"}')
        storage.checkpoint(self.layout.state, "verify", 1)
        storage.checkpoint(self.layout.state, "blocked", 1, routing.EXECUTION_HOLD)
        argv = ["buildctl", "--state-dir", str(self.root), "status", self.layout.run_id]
        for detail in ("Bare retry does not authorize live execution. Provide explicit instructions.",
                       routing.EXECUTION_HOLD):
            with self.subTest(detail=detail):
                with closing(sqlite3.connect(self.layout.state)) as db, db:
                    db.execute("UPDATE state SET detail = ?", (detail,))
                before = self.layout.state.read_bytes()
                with patch.object(sys, "argv", argv), patch.object(workflow, "agent") as agent, \
                        redirect_stdout(io.StringIO()) as stdout:
                    self.assertEqual(cli.main(), 0)
                agent.assert_not_called()
                self.assertIn("attempts/1/verify.json", stdout.getvalue().replace("\\", "/"))
                self.assertNotIn("review.md", stdout.getvalue())
                self.assertEqual(self.layout.state.read_bytes(), before)

    def test_blocker_details_point_to_the_producing_report(self):
        for detail, followup, artifact in (
            ("planner reported a blocker in plan.md", False, "plan.md"),
            ("reviewer reported a blocker", False, "review.md"),
            ("follow-up reported a blocker", True, "followup.md"),
        ):
            with self.subTest(artifact=artifact):
                (self.folder / "routing.json").write_text(json.dumps({"followup": followup}))
                result = workflow.state_detail(self.run, "blocked", 1, detail)
                self.assertEqual(result.splitlines()[-1].strip(), str(self.folder / artifact))

    def test_invalid_evidence_identifies_file(self):
        for name, raw in (("publication", "[]"), ("publication", "{"), ("publication", '{"entries":[]}'),
                          ("publication", '{"entries":{},"shared":[{}]}'), ("retry", '{"build_attempt":false}'),
                          ("checks", "[null]"), ("review", "null")):
            path = self.folder / f"{name}.json"
            path.write_text(raw)
            with self.subTest(name=name, raw=raw), self.assertRaisesRegex(ValueError, path.name):
                evidence.record(self.folder, name)
            self.assertEqual(path.read_text(), raw)

    def test_command_failure_survives_log_failure(self):
        def fail(argv, *, stdout, **kwargs):
            Path(argv[argv.index("--output-last-message") + 1]).write_text("partial report")
            stdout.write(b'{"type":"turn.started"}\n')
            raise subprocess.CalledProcessError(7, argv)

        with patch.object(runner, "codex_executable", return_value="fixture"), \
                patch.object(runner.windows_runtime, "check_agent_sandbox"), \
                patch.object(runner, "run_command", fail), patch.object(runner, "render", side_effect=OSError("disk full")), \
                redirect_stderr(io.StringIO()) as stderr, self.assertRaises(subprocess.CalledProcessError) as caught:
            runner.agent(self.root, self.folder, "plan", "fixture", None, 10, attempt=1, standalone=True)
        self.assertEqual(caught.exception.returncode, 7)
        self.assertIn("disk full", stderr.getvalue())
        self.assertEqual((self.folder / "plan.md").read_text(), "partial report")
        self.assertEqual(json.loads((self.folder / "plan.jsonl").read_text())["type"], "turn.started")

    def test_accounting_error_replaces_stale_detail_without_retry(self):
        storage.record_error(self.layout.state, "research", 1, "old failure")
        with patch.object(workflow, "agent", side_effect=sqlite3.OperationalError("ledger password=dummy")) as agent, \
                patch.object(workflow, "prompt_multiline") as prompt, self.assertRaises(sqlite3.OperationalError):
            workflow.execute(self.run, interactive=True)
        agent.assert_called_once()
        prompt.assert_not_called()
        self.assertEqual(storage.read_state(self.layout.state), ("research", 1, "ledger password=[REDACTED]"))

    def test_missing_final_message_points_to_retained_stage_log(self):
        for stage in ("summary", "plan"):
            with self.subTest(stage=stage), patch.object(runner, "codex_executable", return_value="fixture"), \
                    patch.object(runner.windows_runtime, "check_agent_sandbox"), patch.object(runner, "run_command"), \
                    self.assertRaisesRegex(ValueError, "final message") as caught:
                runner.agent(self.root, self.folder, stage, "fixture", None, 10, attempt=1, standalone=True)
            log = self.folder / f"{stage}.log"
            self.assertTrue(log.exists())
            self.assertIn(str(log), str(caught.exception))
            self.assertNotIn("buildctl-agent-", str(caught.exception))
            self.assertFalse((self.folder / f"{stage}.md").exists())

    def test_subprocess_failure_detail_matches_interactive_recovery(self):
        log = self.folder / "research.log"
        log.write_text("fixture")
        for error in (subprocess.CalledProcessError(7, ["private-argument"], stderr=b"bad password=dummy " + b"x"*4096),
                      subprocess.TimeoutExpired(["private-argument"], 10, stderr=b"bad password=dummy")):
            with self.subTest(error=type(error)), patch.object(workflow, "agent", side_effect=error), \
                    patch.object(workflow, "prompt_multiline", return_value=""), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(workflow.execute(self.run, interactive=True), 1)
            detail = storage.read_state(self.layout.state)[2]
            self.assertIn("research (attempt 1)", detail)
            self.assertIn(str(log), detail)
            self.assertIn("bad password=[REDACTED]", detail)
            self.assertNotIn("dummy", detail)
            self.assertNotIn("private-argument", detail)
            self.assertLess(len(detail), 1500)
            self.assertIn(detail, err.getvalue())

    def test_codex_combined_stream_retains_failure_without_agent_content(self):
        def fail(argv, *, stdout, **kwargs):
            stdout.write(b'{"type":"agent_message","text":"private text"}\n')
            stdout.write(b'{"type":"turn.failed","error":{"message":"unavailable token=dummy"}}\n')
            raise subprocess.CalledProcessError(7, argv)

        with patch.object(runner, "codex_executable", return_value="fixture"), \
                patch.object(runner.windows_runtime, "check_agent_sandbox"), patch.object(runner, "run_command", fail), \
                self.assertRaises(subprocess.CalledProcessError):
            workflow.execute(self.run)
        detail = storage.read_state(self.layout.state)[2]
        self.assertIn("unavailable token=[REDACTED]", detail)
        self.assertIn("research.log", detail)
        self.assertNotIn("private text", detail)
        self.assertNotIn("dummy", detail)

    def test_early_interrupt_returns_130_without_run_id(self):
        for argv, method in ((["gateway", "models", "fixture"], "list_models"),
                             (["gateway", "test", "fixture"], "profile"),
                             (["run", "--solution-only", "--backend-gw", "fixture"], "profile")):
            with self.subTest(argv=argv), patch.object(sys, "argv", ["buildctl", *argv]), \
                    patch.object(cli.gateway, method, side_effect=KeyboardInterrupt), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(cli.main(), 130)
                self.assertIn("interrupted", err.getvalue())
                self.assertNotIn("resume", err.getvalue())

    def test_missing_state_reports_resolved_path(self):
        argv = ["buildctl", "--state-dir", str(self.root / "wrong"), "resume", self.layout.run_id]
        with patch.object(sys, "argv", argv), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(), 1)
        self.assertIn(str(RunLayout.for_run(self.root / "wrong", self.layout.run_id).state), err.getvalue())

    def test_retry_prompt_interrupt_returns_130(self):
        argv = ["buildctl", "--state-dir", str(self.root), "resume", self.layout.run_id, "--interactive"]
        with patch.object(sys, "argv", argv), patch.object(workflow, "agent", side_effect=ValueError("fixture")), \
                patch.object(workflow, "prompt_multiline", side_effect=KeyboardInterrupt), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(), 130)
            self.assertIn("resume " + self.layout.run_id, err.getvalue())
