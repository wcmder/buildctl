import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from buildctl import gateway, runner, terminal
from buildctl.verification import checkout_digest, matches_verification


class Presentation(unittest.TestCase):
    def test_terminal_preserves_unicode_and_escapes_controls(self):
        text = "✓\tresult\nA\x1bB\rC\x9bD\u202e"
        expected = "✓\tresult\nA\\x1bB\\rC\\x9bD\\u202e"
        self.assertEqual(terminal.visible(text), expected)
        self.assertNotIn("\x1b", runner.command_preview(text, 100))
        output = io.StringIO()
        output.isatty = lambda: True
        with patch.object(sys, "stdout", output):
            terminal.display_patch(text.encode())
        self.assertEqual(output.getvalue(), expected)

    def test_exported_patch_exact_bytes(self):
        raw = b"patch\x00\x1b\xff\n"
        with patch.object(sys, "stdout") as output:
            output.isatty.return_value = False
            terminal.display_patch(raw)
            output.buffer.write.assert_called_once_with(raw)

    def test_warning_only_styles_trusted_wrapper(self):
        output = io.StringIO()
        output.isatty = lambda: True
        with patch.object(sys, "stderr", output), patch.dict(os.environ, NO_COLOR=""):
            terminal.warn("test\x1b")
        self.assertEqual(output.getvalue(), "\033[31m[WARNING] test\\x1b\033[0m\n")


class ShellLifecycle(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, "killpg"), "requires POSIX process groups")
    def test_interrupt_cleans_up_group_and_reaps_leader(self):
        for error in (subprocess.TimeoutExpired("test", 1), KeyboardInterrupt()):
            with self.subTest(error=type(error)), patch.object(subprocess, "Popen") as launch, \
                    patch.object(os, "killpg") as kill_group:
                process = launch.return_value.__enter__.return_value
                process.communicate.side_effect = error
                with self.assertRaises(type(error)):
                    gateway.run_shell(["test"], cwd=".", env={}, timeout=1)
                self.assertTrue(launch.call_args.kwargs["start_new_session"])
                kill_group.assert_called_once_with(process.pid, signal.SIGKILL)
                process.wait.assert_called_once()

    @unittest.skipUnless(hasattr(os, "killpg"), "requires POSIX process groups")
    def test_success_also_cleans_up_its_group(self):
        with patch.object(subprocess, "Popen") as launch, patch.object(os, "killpg") as kill_group:
            process = launch.return_value.__enter__.return_value
            process.communicate.return_value = (b"done", None)
            process.returncode = 0
            result = gateway.run_shell(["test"], cwd=".", env={}, timeout=1)
            self.assertEqual(result.stdout, b"done")
            kill_group.assert_called_once_with(process.pid, signal.SIGKILL)
            process.wait.assert_called_once()

    @unittest.skipUnless(hasattr(os, "killpg"), "requires POSIX process groups")
    def test_cleanup_failure_preserves_command_error_and_reaps(self):
        with patch.object(subprocess, "Popen") as launch, patch.object(os, "killpg", side_effect=PermissionError(1, "private")), \
                patch.object(sys, "stderr", io.StringIO()) as stderr:
            process = launch.return_value.__enter__.return_value
            process.communicate.side_effect = subprocess.TimeoutExpired("fixture", 1)
            with self.assertRaises(subprocess.TimeoutExpired):
                gateway.run_shell(["fixture"], cwd=".", env={}, timeout=1)
            process.wait.assert_called_once()
            self.assertIn("cleanup", stderr.getvalue())
            self.assertNotIn("private", stderr.getvalue())

    def test_normal_exit_and_timeout(self):
        result = gateway.run_shell([sys.executable, "-c", "print(123)"], cwd=".", env=os.environ.copy(), timeout=5)
        self.assertEqual(result.stdout.splitlines(), [b"123"])
        self.assertEqual(result.returncode, 0)
        with self.assertRaises(subprocess.TimeoutExpired):
            gateway.run_shell([sys.executable, "-c", "import time; time.sleep(5)"],
                              cwd=".", env=os.environ.copy(), timeout=0.1)


class CheckoutVerification(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.root / "checkout"
        self.workspace.mkdir()
        (self.workspace / ".gitignore").write_text("runtime/\n")
        (self.workspace / "runtime").mkdir()
        self.file = self.workspace / "runtime/config"
        self.file.write_text("initial")

    def test_digest_covers_partial_last_chunk_and_empty_files(self):
        prefix = b"x" * (512 * 1024)
        self.file.write_bytes(prefix + b"A")
        empty = self.workspace / "runtime/empty"
        empty.touch()
        original = checkout_digest(self.workspace)
        self.file.write_bytes(prefix + b"B")
        self.assertNotEqual(checkout_digest(self.workspace), original)
        self.file.write_bytes(prefix + b"A")
        self.assertEqual(checkout_digest(self.workspace), original)
        empty.unlink()
        self.assertNotEqual(checkout_digest(self.workspace), original)

    def test_ignored_file_is_part_of_verification(self):
        tree = "a" * 40
        (self.root / "verified-tree").write_text(tree)
        (self.root / "verify.json").write_text(json.dumps({"checkout_sha256": checkout_digest(self.workspace)}))
        self.assertTrue(matches_verification(self.workspace, self.root, tree))
        self.file.write_text("updated")
        self.assertFalse(matches_verification(self.workspace, self.root, tree))
        self.file.write_text("initial")
        self.assertTrue(matches_verification(self.workspace, self.root, tree))
        # The read-only bit affects verification on both platforms.
        self.addCleanup(self.file.chmod, 0o600)
        self.file.chmod(0o400)
        self.assertFalse(matches_verification(self.workspace, self.root, tree))

    @unittest.skipIf(os.name == "nt", "POSIX fingerprint follows contained symlinks")
    def test_ignored_symlink_referent_is_part_of_verification(self):
        (self.workspace / "current").symlink_to("runtime/config")
        original = checkout_digest(self.workspace)
        self.file.write_text("updated")
        self.assertNotEqual(checkout_digest(self.workspace), original)

    @unittest.skipUnless(os.name == "nt", "requires native Windows reparse points")
    def test_windows_verification_rejects_symlinks(self):
        link = self.workspace / "current"
        try:
            link.symlink_to("runtime/config")
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                self.skipTest("creating a symlink requires Developer Mode or symlink privileges")
            raise
        with self.assertRaisesRegex(ValueError, "Windows reparse point"):
            checkout_digest(self.workspace)

    @unittest.skipIf(os.name == "nt", "requires POSIX virtualenv symlinks")
    def test_checkout_fingerprints_declared_virtualenv_interpreter(self):
        interpreter = self.root / "python3.14"
        interpreter.write_bytes(b"first")
        interpreter.chmod(0o755)
        virtualenv = self.workspace / ".venv"
        bin_dir = virtualenv / "bin"
        bin_dir.mkdir(parents=True)
        (virtualenv / "pyvenv.cfg").write_text(f"executable = {interpreter}\n")
        (bin_dir / "python3.14").symlink_to(interpreter)
        (bin_dir / "python").symlink_to("python3.14")
        first = checkout_digest(self.workspace)
        interpreter.write_bytes(b"second")
        self.assertNotEqual(checkout_digest(self.workspace), first)
        (self.workspace / "unrelated").symlink_to(interpreter)
        with self.assertRaisesRegex(ValueError, "outside verified checkout"):
            checkout_digest(self.workspace)

    @unittest.skipIf(os.name == "nt", "requires POSIX symlink traversal")
    def test_external_and_missing_links_stop_verification(self):
        link = self.workspace / "link"
        link.symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "outside verified checkout"):
            checkout_digest(self.workspace)
        link.unlink()
        link.symlink_to("missing")
        with self.assertRaisesRegex(ValueError, "Cannot verify link"):
            checkout_digest(self.workspace)
