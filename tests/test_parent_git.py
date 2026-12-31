"""Parent snapshot policy with inert configuration and disposable repositories."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from buildctl import runner, workflow


class ParentGit(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        runner.git(self.repo, "init", "-q")
        (self.repo / "file.txt").write_text("base\n")
        runner.git(self.repo, "add", "file.txt")
        runner.git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=test@example.org",
                   "commit", "-qm", "base")

    def test_inherited_filters_do_not_affect_either_checkout_or_rechecks(self):
        config = self.root / "global"
        config.write_text('[filter "fixture"]\n clean = false\n required = true\n')
        with patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config), "GIT_CONFIG_COUNT": "1",
                                     "GIT_CONFIG_KEY_0": "filter.fixture.required", "GIT_CONFIG_VALUE_0": "true"}):
            backing = self.root / "backing"
            checkout = self.root / "checkout"
            runner.git(self.root, "clone", "--quiet", "--no-checkout", "--no-local", "--", str(self.repo), str(backing))
            runner.git(backing, "worktree", "add", "--quiet", "--detach", str(checkout), "HEAD")
            for folder in (self.repo, checkout):
                with self.subTest(folder=folder):
                    (folder / ".gitattributes").write_text("file.txt filter=fixture\n")
                    (folder / "file.txt").write_bytes(b"changed\n")
                    index = self.root / "scratch-index"
                    tree = runner.snapshot(folder, index)
                    self.assertEqual(runner.snapshot(folder, index), tree)
                    self.assertEqual(runner.git(folder, "show", tree + ":file.txt"), b"changed\n")
                    self.assertEqual(runner.git(folder, "show", ":file.txt"), b"base\n")

    def test_local_monitor_and_hooks_overridden_without_config_edits(self):
        runner.git(self.repo, "config", "core.fsmonitor", "./unused-monitor")
        runner.git(self.repo, "config", "core.hooksPath", "./unused-hooks")
        config = self.repo / ".git/config"
        original = config.read_bytes()
        with patch.dict(os.environ, {"PRIVATE_FIXTURE": "hidden"}), \
                patch.object(subprocess, "check_output", wraps=subprocess.check_output) as calls:
            runner.snapshot(self.repo, self.root / "index")
            self.assertFalse(workflow.workspace_has_changes(self.repo))
        for call in calls.call_args_list:
            self.assertIn("core.fsmonitor=false", call.args[0])
            self.assertIn("core.hooksPath=" + os.devnull, call.args[0])
            self.assertNotIn("PRIVATE_FIXTURE", call.kwargs["env"])
        self.assertEqual(config.read_bytes(), original)

    def test_included_local_drivers_stop_before_index_or_status(self):
        config = self.root / "included"
        runner.git(self.repo, "config", "include.path", str(config))
        for driver in ("clean", "process"):
            with self.subTest(driver=driver):
                config.write_text(f'[filter "any.name"]\n {driver} = false\n')
                index = self.root / "index"
                with self.assertRaisesRegex(ValueError, "local clean or process filters"):
                    runner.snapshot(self.repo, index)
                self.assertFalse(index.exists())
                with self.assertRaisesRegex(ValueError, "local clean or process filters"):
                    workflow.workspace_has_changes(self.repo)
