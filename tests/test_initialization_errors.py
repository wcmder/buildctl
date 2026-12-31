"""CLI startup and interruption tests using only disposable state and local Git."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from buildctl import cli, ssh_investigate


class InitializationErrors(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.root / "custom state"
        self.source = self.root / "source"
        self.source.mkdir()
        self.manifest = self.root / "fixture.toml"
        self.manifest.write_text('name="fixture"\n')
        self.execute = self.enterContext(patch.object(cli, "execute", return_value=0))

    def invoke(self, *args, code=1):
        argv = ["buildctl", "--state-dir", str(self.state), "run", "--non-interactive",
                "--goal", "fixture", "--solution-only", "--read-only-check",
                "--project", str(self.manifest), *args]
        with patch.object(sys, "argv", argv), redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(), code)
        return err.getvalue()

    def test_workspace_precedes_git_and_interactive_prompts(self):
        for path in (self.root / "missing", self.manifest):
            with self.subTest(path=path), patch.object(cli, "git") as git:
                message = self.invoke("--workspace", str(path))
                git.assert_not_called()
                self.assertIn(str(path), message)
                self.assertIn("--workspace", message)
                self.assertIn("No run directory", message)
                self.assertNotIn("staging", message)
        with patch.object(sys, "argv", ["buildctl", "run", "--workspace", str(self.root / "missing")]), \
                patch("builtins.input") as prompt, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(cli.main(), 1)
            prompt.assert_not_called()
            self.assertIn("--workspace", err.getvalue())

    def test_git_ref_and_non_repository(self):
        non_repository = self.root / "non-repository"
        non_repository.mkdir()
        with patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.root)}):
            message = self.invoke("--workspace", str(non_repository), "--ref", "HEAD")
        self.assertIn("not a git repository", message.lower())
        self.assertIn(str(non_repository), message)
        self.assertIn("HEAD", message)
        self.assertNotIn("for evidence", message)
        self.assertFalse(self.state.exists())

        ref = "fixture-missing-ref"
        error = subprocess.CalledProcessError(128, ["git"], stderr=b"fatal: Needed a single revision")
        with patch.object(cli, "git", side_effect=error) as git:
            message = self.invoke("--workspace", str(self.source), "--ref", ref)
            git.assert_called_once_with(self.source, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
            self.assertIn(str(self.source), message)
            self.assertIn(ref, message)
            self.assertIn("Needed a single revision", message)
            self.assertNotIn("for evidence", message)
            self.assertFalse(self.state.exists())

    def test_missing_inputs_leave_no_run(self):
        for manifest, flags in (("", ["--skill", str(self.root / "absent")]),
                                ('references=["absent"]', []),
                                ('required_reading=["absent"]', ["--workspace", str(self.source), "--in-place"])):
            self.manifest.write_text(manifest)
            with patch.object(cli, "git", side_effect=[b"abc", os.fsencode(self.source), b"abc"]):
                self.assertIn("absent", self.invoke(*flags))
            self.assertFalse(self.state.exists())
        self.execute.assert_not_called()

    def test_state_inside_source_is_rejected_before_run_creation(self):
        self.state = self.source / "custom state"
        with patch.object(cli, "git", return_value=b"abc"):
            message = self.invoke("--workspace", str(self.source))
        self.assertIn("use a state directory outside the source checkout", message)
        self.assertIn("No run directory was created", message)
        self.assertFalse(self.state.exists())
        self.execute.assert_not_called()

    def test_late_failure_preserves_partial_run(self):
        with patch.object(cli, "initialize_state", side_effect=OSError("disk full")):
            message = self.invoke()
        folder, = (self.state / "runs").iterdir()
        self.assertTrue((folder / "staging/goal.md").is_file())
        self.assertIn(str(folder), message)
        self.assertIn("disk full", message)
        self.assertIn("cannot be resumed", message)
        self.execute.assert_not_called()

    def test_interrupt_before_during_and_after_initialization(self):
        with patch.object(cli, "initialize", side_effect=KeyboardInterrupt):
            self.assertIn("No run directory", self.invoke(code=130))
        with patch.object(cli, "initialize_state", side_effect=KeyboardInterrupt):
            self.assertIn("cannot be resumed", self.invoke(code=130))
        self.execute.side_effect = KeyboardInterrupt
        message = self.invoke(code=130)
        self.assertIn("--state-dir", message)
        self.assertIn(str(self.state), message)
        self.assertIn("resume fixture-", message)

    def test_unreadable_checkpoint_never_offers_resume(self):
        def corrupt(path):
            path.write_bytes(b"invalid database")
            raise KeyboardInterrupt
        with patch.object(cli, "initialize_state", side_effect=corrupt):
            message = self.invoke(code=130)
        self.assertNotIn(" resume ", message)
        self.assertIn("state.sqlite", message)

    def test_interruption_after_checkpoint_before_public_goal(self):
        with patch.object(cli.attempts, "sync_public_goal", side_effect=KeyboardInterrupt):
            message = self.invoke(code=130)
        self.assertIn("resume fixture-", message)
        self.execute.assert_not_called()

    def test_clone_failure_does_not_advertise_resume(self):
        error = subprocess.CalledProcessError(128, ["git"], stderr=b"fatal: clone failed")
        with patch.object(cli, "git", side_effect=[b"abc", error]):
            message = self.invoke("--workspace", str(self.source))
        self.assertIn("clone failed", message)
        self.assertIn("cannot be resumed", message)
        self.assertNotIn("for evidence", message)
        self.execute.assert_not_called()

    def test_toml_dates_identify_nested_field_before_creation(self):
        self.manifest.write_text('[[extra]]\nupdated = 2026-01-01\n')
        message = self.invoke("--workspace", str(self.source), "--in-place")
        self.assertIn("extra[0].updated", message)
        self.assertIn(str(self.manifest), message)
        self.assertFalse(self.state.exists())

    def test_ssh_invalid_fields_stop_before_connection(self):
        path = self.root / "config.json"
        for data, field in ((None, "root"), ({"lab": []}, "lab"), ({"lab": {"ssh": None}}, "ssh"),
                            ({"lab": {"host": 123}}, "host"), ({"lab": {"url": []}}, "url"),
                            ({"lab": {"host": "example", "username": " "}}, "username")):
            path.write_text(json.dumps(data))
            argv = ["ssh_investigate", "--config", str(path), "--section", "lab", "test", "--", "true"]
            with self.subTest(field=field), patch.object(sys, "argv", argv), \
                    patch.object(ssh_investigate, "run_command") as run, redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit) as caught:
                    ssh_investigate.main()
                self.assertEqual(caught.exception.code, 2)
                self.assertIn(field, err.getvalue())
                run.assert_not_called()

    def test_ssh_nested_url_fallback(self):
        path = self.root / "config.json"
        path.write_text('{"lab":{"device":{"url":"https://example.invalid","ssh":{"username":"reader"}}}}')
        argv = ["ssh_investigate", "--config", str(path), "--section", "lab.device", "test", "--", "true"]
        with patch.object(sys, "argv", argv), patch.object(ssh_investigate, "run_command") as run:
            run.return_value = subprocess.CompletedProcess([], 0)
            self.assertEqual(ssh_investigate.main(), 0)
            self.assertIn("example.invalid", run.call_args.args[0])
