"""Check the scorer and isolation without requiring model access in the offline suite."""

from contextlib import redirect_stdout
from dataclasses import replace
import io
import unittest

from followup_eval import CASES, evaluate


class FollowupEvaluation(unittest.TestCase):
    def assess(self, case, decision, snapshots=None):
        def dispatch(workspace, evidence, stage, prompt, model, timeout, **kwargs):
            self.assertEqual(stage, "followup")
            self.assertTrue(kwargs["offline"])
            self.assertFalse(kwargs["allow_network"])
            self.assertIn(case.goal, prompt)
            if snapshots is not None:
                root = workspace.parent
                snapshots.append((prompt.replace(str(root), "STAGING"), {
                    str(path.relative_to(root)): path.read_text(encoding="utf-8").replace(str(root), "STAGING")
                    for path in root.rglob("*") if path.is_file() and path.suffix in {".md", ".json", ".py"}
                }))
            for name, content in case.sources.items():
                self.assertEqual((workspace.parent / "references" / name).read_text(), content)
            report = decision + "\nThe report covers the stated task.\nSee review.md."
            if decision != "GOAL_SATISFIED":
                report += "\nNext action: Compare inputs.\nExpected outcome: The selected column list is explained."
            (evidence / "followup.pending.md").write_text(report)
            return report

        with redirect_stdout(io.StringIO()):
            return evaluate(case, "fixture", dispatch)

    def test_each_expected_route_reaches_its_destination(self):
        for case in CASES:
            with self.subTest(decision=case.expected):
                self.assertTrue(self.assess(case, case.expected)[0])

    def test_identical_evidence_different_scope_rejects_premature_stop_and_overreach(self):
        broad, narrow = CASES[:2]
        self.assertEqual(broad.finding, narrow.finding)
        self.assertEqual(broad.sources, narrow.sources)
        self.assertFalse(self.assess(broad, narrow.expected)[0])
        self.assertFalse(self.assess(narrow, broad.expected)[0])

    def test_expected_route_is_hidden_until_scoring(self):
        snapshots = []
        case = CASES[0]
        changed = replace(case, expected="GOAL_SATISFIED", destination="complete")
        self.assertFalse(self.assess(case, "GOAL_SATISFIED", snapshots)[0])
        self.assertTrue(self.assess(changed, "GOAL_SATISFIED", snapshots)[0])
        self.assertEqual(snapshots[0], snapshots[1])
