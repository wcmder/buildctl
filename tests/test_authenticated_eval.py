"""Exercise the integration scorer locally without dispatching a model."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from authenticated_eval import check_output, snapshot, verify
from buildctl import prompts
from buildctl.handoffs import save
from buildctl.layout import RunLayout


class IntegrationScorer(unittest.TestCase):
    def setUp(self):
        self.layout = RunLayout.for_run(Path(self.enterContext(TemporaryDirectory())), "sample")
        self.folder = self.layout.attempt(1)
        self.folder.mkdir(parents=True)
        self.data = self.layout.root / "net.json"
        self.data.write_text('{"North":11,"South":-3}')
        self.layout.public_goal.write_text("goal")
        self.layout.metadata.write_text("{}")
        self.layout.solution.write_text("North 18 - 7 = 11, South 12 - 15 = -3")
        self.layout.summary.write_text("summary")
        for name in ("validate", "review", "routing"):
            save(self.folder, name, "PASS")
        save(self.folder, "followup", "GOAL_SATISFIED")
        save(self.folder, "summary", "complete", status="COMPLETE", attempt=1,
             sections=dict.fromkeys(prompts.SUMMARY_FIELDS, "fixture"))

    def test_signed_integers_and_exact_outputs(self):
        check_output(self.layout, 1)
        for raw in ('{"North":11,"South":3}', '{"North":11,"South":-3.0}',
                    '{"North":0,"North":11,"South":-3}', '{"North":11,"South":-3,"Other":0}'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.data.write_text(raw)
                check_output(self.layout, 1)
        self.data.write_text('{"North":11,"South":-3}')
        (self.layout.root / "extra.txt").touch()
        with self.assertRaisesRegex(ValueError, "exactly one"):
            check_output(self.layout, 1)

    def test_wrong_decision_and_stale_summary(self):
        before = snapshot(self.layout)
        save(self.folder, "followup", "DEEPER_RESEARCH")
        self.assertNotEqual(snapshot(self.layout), before)
        with self.assertRaisesRegex(ValueError, "followup"):
            check_output(self.layout, 1)
        save(self.folder, "followup", "GOAL_SATISFIED")
        save(self.folder, "summary", "complete", status="COMPLETE", attempt=2,
             sections=dict.fromkeys(prompts.SUMMARY_FIELDS, "fixture"))
        with self.assertRaisesRegex(ValueError, "stale"):
            check_output(self.layout, 1)

    def test_check_never_resumes_an_unrelated_run(self):
        self.layout.goal.write_text("unrelated")
        with patch("authenticated_eval.read_checkpoint") as state, patch("authenticated_eval.invoke") as invoke:
            state.return_value.stage = "complete"
            with self.assertRaisesRegex(ValueError, "synthetic"):
                verify(self.layout)
            invoke.assert_not_called()
