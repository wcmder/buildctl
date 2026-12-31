from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from buildctl import attempts, routing


class AttemptRecovery(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.old = root / "attempts/1"
        self.current = root / "attempts/2"
        self.old.mkdir(parents=True)
        self.current.mkdir()
        self.live = dict(solution_only=False, check_mode="live")

    def test_replan_recovers_from_partial_retry_copy(self):
        for name in ("execute.md", "execute.json", "build.md", "build.json", "verify.json",
                     "checks.json", "verified-tree", "patch.diff"):
            (self.old / name).write_text("previous")
        (self.old / "checks").mkdir()
        (self.current / "research.md").write_text("keep")
        with patch.object(attempts, "save", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            attempts.stage_retry(self.live, self.old, self.current, "validate")
        self.assertTrue((self.current / "build.md").exists())
        self.assertFalse((self.current / "retry.json").exists())
        for _ in range(2):
            attempts.prepare_stage(self.live, self.current, "plan")
        self.assertEqual({p.name for p in self.current.iterdir()}, {"history", "research.md"})
        self.assertEqual(len(list(self.current.glob("history/*/checks"))), 1)
        attempts.stage_retry(self.live, self.old, self.current, "validate")
        self.assertEqual(routing.record(self.current, "retry")["source_attempt"], 1)

    def test_reverification_preserves_build_and_discards_uncommitted_reuse(self):
        for name in ("build.md", "build.json", "verify.json", "execute.json", "reuse.json", "checks.json"):
            (self.current / name).touch()
        attempts.prepare_stage(self.live, self.current, "verify")
        self.assertEqual({p.name for p in self.current.iterdir()}, {"history", "build.md", "build.json"})

    def test_interrupted_history_moves_resume_as_one_group(self):
        files = [self.current / name for name in ("review.md", "review.log", "review.jsonl")]
        for path in files:
            path.write_text(path.name)
        rename = Path.rename

        def interrupt(path, destination):
            rename(path, destination)
            raise KeyboardInterrupt

        with patch.object(Path, "rename", interrupt), self.assertRaises(KeyboardInterrupt):
            attempts.prepare_stage(self.live, self.current, "review")
        attempts.prepare_stage(self.live, self.current, "review")
        attempts.prepare_stage(self.live, self.current, "review")
        group, = (self.current / "history").iterdir()
        self.assertEqual({p.read_text() for p in group.iterdir()}, {p.name for p in files})
        self.assertFalse(group.name.startswith("."))
        files[1].write_text("another attempt")
        attempts.prepare_stage(self.live, self.current, "review")
        self.assertEqual(len(list((self.current / "history").iterdir())), 2)
        self.assertEqual((group / "review.log").read_text(), "review.log")
