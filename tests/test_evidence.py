from collections import Counter
from itertools import product
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from buildctl import evidence, prompts, routing, workflow
from buildctl.handoffs import save


class ReviewEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.run = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.run / "attempts/9"
        self.folder.mkdir(parents=True)
        self.live = dict(solution_only=False, check_mode="live", max_revisions=8)
        save(self.run, "plan", "READY", criteria=["x"])
        save(self.folder, "verify", "PASS", checkout_sha256="current")
        save(self.folder, "execute", "SUCCEEDED")
        save(self.folder, "validate", "PASS")
        (self.folder / "checks.json").write_text('[{"exit_code":0}]')

    def test_history_requires_route_request_for_reviewed_attempt(self):
        previous = self.folder.parent / "8"
        previous.mkdir()
        save(previous, "routing", "BLOCKED", requested="VALIDATION_REQUIRED")
        data = dict(outcome="VALIDATION_REQUIRED",
                    criteria={"x": {"status": "UNVERIFIED", "evidence": "new"}})
        with self.assertRaisesRegex(ValueError, "route_request"):
            routing.decide(self.live, evidence.ReviewEvidence(self.folder), data)

    def test_decision_reads_each_report_once(self):
        for n in range(1, 9):
            folder = self.folder.parent / str(n)
            folder.mkdir()
            save(folder, "routing", "CHANGES_REQUESTED", requested="CHANGES_REQUESTED", route_request="CHANGES_REQUESTED",
                 failure="implementation", unresolved=["x"], checkout_sha256=str(n))
        report = 'CHANGES_REQUESTED\n{"x":{"status":"FAIL","evidence":"missing"}}\nimplementation\nNext action: Repair the fixture\nExpected outcome: The fixture loads'
        with patch.object(evidence, "record", wraps=evidence.record) as reader:
            workflow.review_decision(self.live, self.run, self.folder, report)
        reads = Counter(call.args for call in reader.call_args_list)
        self.assertEqual(set(reads.values()), {1})
        self.assertEqual(Counter(name for _, name in reads),
                         dict(routing=8, verify=1, execute=1, validate=1, checks=1))

    def test_follow_up_resets_comparisons_but_retains_older_counts(self):
        for number in range(1, 9):
            folder = self.folder.parent / str(number)
            folder.mkdir()
            save(folder, "routing", "RESEARCH_REQUIRED", requested="VALIDATION_REQUIRED", route_request="VALIDATION_REQUIRED",
                 unresolved=["x"], checkout_sha256="current")
            save(folder, "retry", "VALIDATION_REQUIRED")
        save(self.folder.parent / "8", "follow-up", "USER_INPUT")
        data = dict(outcome="VALIDATION_REQUIRED", failure="evidence",
                    criteria={"x": {"status": "UNVERIFIED", "evidence": "new"}})
        decision = routing.decide(self.live, evidence.ReviewEvidence(self.folder, manual_attempts={8}), data)
        self.assertEqual(decision["outcome"], "VALIDATION_REQUIRED")
        self.assertEqual(decision["automatic_revisions"], 7)
        self.assertEqual(decision["targeted_retries"], 8)
        self.assertEqual(decision["research_escalations"], 8)

    def test_decision_refreshes_evidence_after_prompt(self):
        prompt = prompts.review_instructions(self.live, self.folder)
        self.assertIn("PASS", prompt[-1])
        save(self.folder, "execute", "UNKNOWN")
        with self.assertRaisesRegex(ValueError, "BLOCKED"):
            workflow.review_decision(self.live, self.run, self.folder, "PASS")
        self.assertFalse((self.folder / "routing.json").exists())

    def test_prompt_describes_only_eligible_routes(self):
        for solution, mode, outcome, validation in product(
                (False, True), ("live", "read-only"), ("UNKNOWN", "RETRYABLE", "SUCCEEDED", "FAILED"),
                ("PASS", "FAIL", "UNVERIFIED")):
            meta = dict(solution_only=solution, check_mode=mode)
            save(self.folder, "execute", outcome)
            save(self.folder, "validate", validation)
            with self.subTest(meta=meta, execution=outcome, validation=validation):
                allowed = routing.allowed_verdicts(meta, evidence.ReviewEvidence(self.folder))
                lines = prompts.review_instructions(meta, self.folder)
                self.assertTrue(lines[-1].endswith(", ".join(allowed) + "."))
                for route, guidance in prompts.REVIEW_GUIDANCE.items():
                    self.assertEqual(guidance in lines, route in allowed)

    def test_revision_and_blocker_require_action_before_routing(self):
        for verdict in ("BLOCKED", *routing.REVISIONS):
            save(self.folder, "execute", "RETRYABLE" if verdict == "EXECUTION_REQUIRED" else "SUCCEEDED")
            report = verdict + '\r\n{"x":{"status":"FAIL","evidence":"missing"}}\r\nimplementation'
            for suffix in ("", "\r\n", "\r\n \t\r\nLater explanation", "\r\nN/A"):
                with self.subTest(verdict=verdict, suffix=suffix):
                    with self.assertRaisesRegex(ValueError, "next action.*line 4"):
                        workflow.review_decision(self.live, self.run, self.folder, report + suffix)
                    for name in ("review.json", "routing.json"):
                        self.assertFalse((self.folder / name).exists())

    def test_review_format_depends_on_verdict(self):
        self.assertNotIn("Continue with Markdown on line 3", " ".join(prompts.instructions("review", self.run)))
        self.assertIn("Continue with Markdown on line 3", " ".join(prompts.instructions("validate", self.run)))
        lines = prompts.review_instructions(dict(self.live, solution_only=True), self.folder)
        self.assertTrue(any("For PASS" in line and "line 3" in line for line in lines))
        self.assertTrue(any("line 4" in line and "next action" in line for line in lines))
        self.assertTrue(any("Next action:" in line and "Expected outcome:" in line for line in lines))
        self.assertTrue(any("Retry limitation:" in line and "line 5" in line for line in lines))

    def test_structured_instructions_are_separate_from_supporting_notes(self):
        for verdict in ("BLOCKED", *routing.REVISIONS):
            with self.subTest(verdict=verdict):
                save(self.folder, "execute", "RETRYABLE" if verdict == "EXECUTION_REQUIRED" else "SUCCEEDED")
                report = (verdict + '\r\n{"x":{"status":"FAIL","evidence":"missing"}}\r\nevidence'
                          '\r\nNext action: Inspect the saved record.\r\nExpected outcome: The record includes an ID.'
                          '\r\nNotes about historical checks.')
                route = workflow.review_decision(dict(self.live, max_revisions=None), self.run, self.folder, report)
                review = evidence.record(self.folder, "review")
                for result in (review, route):
                    self.assertEqual(result["next_action"], "Inspect the saved record.")
                    self.assertEqual(result["expected_outcome"], "The record includes an ID.")

    def test_missing_ambiguous_or_placeholder_review_instructions_stop_dispatch(self):
        header = 'CHANGES_REQUESTED\n{"x":{"status":"FAIL","evidence":"missing"}}\nimplementation\n'
        for suffix in ("Repair the path", "Next action: Repair the path",
                       "Next action: TBD\nExpected outcome: The path exists",
                       "Next action: Repair the path\nExpected outcome: N/A",
                       "Next action: Repair the path\n\nExpected outcome: The path exists",
                       "Next action: Repair the path\nExpected outcome: Repair the path.",
                       "Next action: Repair the path\nExpected outcome: The path exists\nNext action: Delete it"):
            with self.subTest(suffix=suffix):
                with self.assertRaises(ValueError):
                    workflow.review_decision(self.live, self.run, self.folder, header + suffix)
                for name in ("review.json", "routing.json"):
                    self.assertFalse((self.folder / name).exists())

    def test_budget_override_preserves_original_review_instructions(self):
        report = ('CHANGES_REQUESTED\n{"x":{"status":"FAIL","evidence":"missing"}}\nimplementation'
                  '\nNext action: Repair the path.\nExpected outcome: The file opens.')
        route = workflow.review_decision(dict(self.live, max_revisions=0), self.run, self.folder, report)
        self.assertEqual(route["outcome"], "BLOCKED")
        self.assertEqual(route["next_action"], "Await user input.")
        self.assertNotEqual(route["expected_outcome"], "The file opens.")
        self.assertEqual(route["proposed_instructions"], {
            "next_action": "Repair the path.", "expected_outcome": "The file opens.",
        })
        self.assertEqual(evidence.record(self.folder, "review")["expected_outcome"], "The file opens.")

    def test_uncertain_execution_overrides_both_reviewer_fields(self):
        save(self.folder, "execute", "UNKNOWN")
        report = ('BLOCKED\n{"x":{"status":"UNVERIFIED","evidence":"no readback"}}\nevidence'
                  '\nNext action: Repeat the operation.\nExpected outcome: The operation succeeds.')
        route = workflow.review_decision(self.live, self.run, self.folder, report)
        self.assertEqual(route["outcome"], "BLOCKED")
        self.assertIn("read-only", route["next_action"])
        self.assertIn("readback", route["expected_outcome"])
        self.assertNotIn("Repeat", route["next_action"])

    def test_targeted_validation_keeps_check_and_expected_outcome(self):
        save(self.folder, "validate", "UNVERIFIED", criteria={"x": {
            "status": "UNVERIFIED", "evidence": "missing", "retry_check": "Inspect the saved ID"}})
        report = ('VALIDATION_REQUIRED\n{"x":{"status":"UNVERIFIED","evidence":"missing"}}\nevidence'
                  '\nNext action: Compare the target record.\nExpected outcome: Both IDs match.\nAdditional notes')
        route = workflow.review_decision(dict(self.live, max_revisions=None), self.run, self.folder, report)
        self.assertEqual(route["next_action"], "x: Inspect the saved ID\nCompare the target record.")
        self.assertEqual(route["expected_outcome"], "Both IDs match.")

    def test_saved_placeholder_readback_cannot_authorize_completion_or_retry(self):
        save(self.folder, "execute", "UNKNOWN")
        for status, outcome in (("COMPLETED", "PASS"), ("NO_EFFECT", "FAIL")):
            for placeholder in ("TBD", " n/a. ", "TODO", "...", "<observation>"):
                with self.subTest(status=status, placeholder=placeholder):
                    criteria = {"x": {"status": outcome, "evidence": "fixture"}}
                    readback = {"status": status, "pending": False, "evidence": placeholder}
                    save(self.folder, "validate", outcome, criteria=criteria)
                    save(self.folder, "reconciliation", status, pending=False, evidence=placeholder)
                    report = f"{outcome}\n{json.dumps(criteria)}\nReconciliation: {json.dumps(readback)}"
                    (self.folder / "validate.md").write_text(report)
                    facts = evidence.ReviewEvidence(self.folder)
                    self.assertEqual(facts.execution, "UNKNOWN")
                    self.assertEqual(routing.allowed_verdicts(self.live, facts), ["BLOCKED"])

    def test_distinct_retry_checks_are_retained_once_per_criterion(self):
        item = {"status": "UNVERIFIED", "evidence": "missing"}
        save(self.folder, "validate", "UNVERIFIED", criteria={"x": dict(item, retry_check="Inspect the draft")})
        for check in ("Inspect the draft", "Compare the source"):
            with self.subTest(check=check):
                actions = routing.validation_actions(evidence.ReviewEvidence(self.folder),
                                                     {"criteria": {"x": dict(item, retry_check=check)}})
                self.assertEqual(actions["x"].count("Inspect the draft"), 1)
                self.assertEqual(actions["x"].count(check), 1)
