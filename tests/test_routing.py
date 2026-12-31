from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from buildctl import routing
from buildctl.evidence import ReviewEvidence
from buildctl.handoffs import save


class Routing(unittest.TestCase):
    def setUp(self):
        self.run = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.first = self.run / "attempts/1"
        self.first.mkdir(parents=True)
        self.second = self.run / "attempts/2"
        self.second.mkdir()
        self.live = dict(solution_only=False, check_mode="live", max_revisions=None)

    def test_followup_success_has_no_failure_class(self):
        review = save(self.first, "review", "PASS", criteria={"result": {"status": "PASS", "evidence": "checked"}})
        (self.first / "review.md").write_text("PASS")
        for decision, failure in (("GOAL_SATISFIED", None), ("DEEPER_RESEARCH", "evidence")):
            with self.subTest(decision=decision):
                result = save(self.first, "followup", decision, reason="Checked goal against the result")
                (self.first / "followup.md").write_text(decision)
                route = routing.decide(self.live, ReviewEvidence(self.first), review, followup=result)
                self.assertEqual(route["failure"], failure)

    def test_replanning_requires_unchanged_checkout_and_criteria(self):
        save(self.first, "execute", "SUCCEEDED")
        save(self.first, "routing", "RESEARCH_REQUIRED", requested="VALIDATION_REQUIRED")
        save(self.first, "plan", "READY", criteria=["original"])
        save(self.second, "plan", "READY", criteria=["new"])
        with patch.object(routing, "matches_verification", return_value=True) as matches:
            self.assertEqual(routing.after_plan(self.live, self.second, self.run, str, previous_plan=self.first), "build")
            matches.return_value = False
            with self.assertRaisesRegex(ValueError, "Restore"):
                routing.after_plan(self.live, self.second, self.run, str, previous_plan=self.first)

    def test_follow_up_intents(self):
        solution = dict(self.live, solution_only=True)
        save(self.first, "build", "DONE")
        save(self.first, "validate", "PASS")
        for text, stage in [("new logs", "research"), ("See https://example.org", "research"),
                            ("Change the architecture", "plan"), ("Please fix diagram labels", "build"),
                            ("Validate the connectors", "validate"), ("retry execution", "plan"),
                            ("please continue", "plan")]:
            with self.subTest(text=text):
                self.assertEqual(routing.follow_up(solution, self.first, text), stage)
        save(self.first, "execute", "UNKNOWN")
        for text in ("new evidence", "change the plan", "retry execution"):
            self.assertEqual(routing.follow_up(self.live, self.first, text), "validate")

    def test_changes_in_evidence_and_checkout_affect_loop_guard(self):
        data = dict(outcome="CHANGES_REQUESTED", failure="implementation",
                    criteria={"a": {"status": "FAIL", "evidence": "observed"}})
        for n in range(1, 5):
            folder = self.run / "attempts" / str(n)
            folder.mkdir(exist_ok=True)
            save(folder, "verify", "PASS", checkout_sha256=str(n))
            result = routing.decide(self.live, ReviewEvidence(folder), data)
            self.assertEqual(result["outcome"], "CHANGES_REQUESTED")

    def test_retry_instructions_are_not_new_validation_observations(self):
        meta = dict(self.live, solution_only=True)
        item = {"status": "UNVERIFIED", "evidence": "same file, missing result"}
        for folder, check, verdict, expected in (
            (self.first, "parse the file", "VALIDATION_INCOMPLETE", "VALIDATION_REQUIRED"),
            (self.second, "inspect the same file", "VALIDATION_REQUIRED", "RESEARCH_REQUIRED"),
        ):
            save(folder, "validate", "UNVERIFIED", criteria={"x": dict(item, retry_check=check)})
            data = dict(outcome=verdict, criteria={"x": item}, failure="evidence")
            result = routing.decide(meta, ReviewEvidence(folder), data)
            self.assertEqual(result["outcome"], expected)

    def test_rewording_alone_does_not_allow_unbounded_retries(self):
        for n in range(1, 5):
            folder = self.run / "attempts" / str(n)
            folder.mkdir(exist_ok=True)
            data = dict(outcome="VALIDATION_REQUIRED", failure="evidence",
                        criteria={"a": {"status": "UNVERIFIED", "evidence": f"check {n}"}})
            result = routing.decide(self.live, ReviewEvidence(folder), data)
            self.assertEqual(result["outcome"], "BLOCKED" if n == 4 else "VALIDATION_REQUIRED")

    def test_fourth_request_blocks_even_when_latest_observation_repeats(self):
        for n, observation in enumerate(("a", "b", "c", "c"), 1):
            folder = self.run / "attempts" / str(n)
            folder.mkdir(exist_ok=True)
            data = dict(outcome="VALIDATION_REQUIRED", failure="evidence",
                        criteria={"a": {"status": "UNVERIFIED", "evidence": observation}})
            result = routing.decide(self.live, ReviewEvidence(folder), data)
            self.assertEqual(result["outcome"], "BLOCKED" if n == 4 else "VALIDATION_REQUIRED")

    def test_exhausted_research_escalation_cannot_shortcut_to_execution(self):
        (self.first / "checks.json").write_text('[{"exit_code":0}]')
        save(self.first, "execute", "RETRYABLE")
        save(self.first, "routing", "BLOCKED", requested="EXECUTION_REQUIRED",
             proposed="RESEARCH_REQUIRED", budget_exhausted=True)
        self.assertEqual(routing.follow_up(self.live, self.first, "retry execution"), "plan")

    def test_bare_retry_respects_escalation_and_loop_block(self):
        solution = dict(self.live, solution_only=True)
        save(self.first, "validate", "UNVERIFIED")
        for proposed, exhausted, expected in [("RESEARCH_REQUIRED", True, "research"),
                                              ("VALIDATION_REQUIRED", True, "validate"),
                                              ("BLOCKED", False, "plan")]:
            save(self.first, "routing", "BLOCKED", requested="VALIDATION_REQUIRED",
                 proposed=proposed, budget_exhausted=exhausted)
            self.assertEqual(routing.follow_up(solution, self.first, "retry"), expected)

    def test_negated_follow_up_does_not_request_research(self):
        for text in ("Do not research, change the plan", "Don’t investigate this",
                     "Skip research", "Do not investigate the documentation",
                     "No new evidence, revise the design"):
            with self.subTest(text=text):
                self.assertEqual(routing.follow_up(self.live, self.first, text), "plan")

    def test_research_with_negative_constraints(self):
        for text in ("Investigate why there are no logs",
                     "Investigate provider PKI without changing authentication",
                     "Do not repeat the previous work. Investigate staging."):
            with self.subTest(text=text):
                self.assertEqual(routing.follow_up(self.live, self.first, text), "research")

    def test_solution_progress_uses_validated_draft_fingerprint(self):
        meta = dict(self.live, solution_only=True)
        item = {"status": "FAIL", "evidence": "The draft needs correction"}
        data = dict(outcome="CHANGES_REQUESTED", failure="implementation", criteria={"x": item})
        for number, fingerprint in enumerate(("a", "b", "c", "d", "d"), 1):
            folder = self.run / "attempts" / str(number)
            folder.mkdir(exist_ok=True)
            save(folder, "validate", "FAIL", solution_sha256=fingerprint * 64, criteria={"x": item})
            route = routing.decide(meta, ReviewEvidence(folder), data)
            self.assertEqual(route["outcome"], "CHANGES_REQUESTED" if number < 5 else "RESEARCH_REQUIRED")

    def test_repair_after_validation_retry_recognizes_original_draft(self):
        save(self.second, "retry", "VALIDATION_REQUIRED", build_attempt=1)
        solution = dict(self.live, solution_only=True)
        self.assertEqual(routing.follow_up(solution, self.second, "Repair the diagram"), "build")

    def test_all_exhausted_routes_record_effective_block(self):
        for requested in routing.REVISIONS:
            with self.subTest(requested=requested):
                data = dict(outcome=requested, failure="implementation",
                            criteria={"a": {"status": "FAIL", "evidence": "observed"}})
                result = routing.decide(dict(self.live, max_revisions=0), ReviewEvidence(self.first), data)
                self.assertEqual(result["requested"], requested)
                self.assertEqual(result["outcome"], "BLOCKED")
                self.assertTrue(result["budget_exhausted"])
                self.assertEqual(result["next_stage"], "blocked")
                self.assertEqual(result["next_action"], "Await user input.")


class StageTransitions(unittest.TestCase):
    def test_workflow_modes(self):
        for solution, standalone, mode, build, validate, collect in [
            (False, False, "read-only", "collect", None, "verify"),
            (False, False, "live", "verify", "collect", "review"),
            (True, False, "read-only", "validate", "collect", "review"),
            (True, False, "live", "validate", "collect", "review"),
            (True, True, "read-only", "validate", "review", None),
            (True, True, "live", "validate", "review", None),
        ]:
            meta = dict(solution_only=solution, standalone=standalone, check_mode=mode)
            with self.subTest(**meta):
                self.assertEqual(routing.next_stage(meta, "build"), build)
                if validate:
                    self.assertEqual(routing.next_stage(meta, "validate"), validate)
                if collect:
                    self.assertEqual(routing.next_stage(meta, "collect"), collect)

    def test_decision_stages_and_unreachable_edges_have_no_default(self):
        for solution, standalone, mode, excluded in (
            (True, True, "live", ("collect",)),
            (False, False, "read-only", ("validate",)),
            (True, False, "live", ()),
            (False, False, "live", ()),
        ):
            meta = dict(solution_only=solution, standalone=standalone, check_mode=mode)
            for stage in ("plan", "verify", "review", "blocked", "complete", *excluded):
                with self.subTest(stage=stage, **meta), self.assertRaises(ValueError):
                    routing.next_stage(meta, stage)
            if solution or mode == "read-only":
                with self.assertRaisesRegex(ValueError, "Live implementation"):
                    routing.execution_decision(meta, None, None, {})

    def test_execution_recovery_matches_normal_dispatch(self):
        for outcome in ("SUCCEEDED", "UNKNOWN", "RETRYABLE", "FAILED"):
            expected = "collect" if outcome in {"RETRYABLE", "FAILED"} else "validate"
            self.assertEqual(routing.after_execution(outcome), expected)
            self.assertEqual(routing.next_stage({}, "execute", outcome), expected)
