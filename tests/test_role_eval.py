"""Offline controls for the opt-in Researcher and Builder evaluation."""

from contextlib import redirect_stdout
import io
from unittest import TestCase
from unittest.mock import patch

from buildctl import runner
from codex_fixture import run_codex_fixture
from role_eval import TESTS, evaluate, preserves_tests


class RoleEvaluation(TestCase):
    def run_case(self, scenario, *, fault=None):
        def dispatch(workspace, folder, stage, prompt, *args, **kwargs):
            self.assertTrue(kwargs["offline"])
            self.assertFalse(kwargs["allow_network"])
            if stage == "research":
                self.assertFalse(kwargs["artifact_build"])
                if fault == "edit":
                    (workspace / "billing.py").write_text("unexpected change")
                if scenario == "setup":
                    answer = "Missing example.json. Sales control passed. No product defect reproduced."
                else:
                    answer = "abs discards credit signs. Observed 115 instead of 85. Sales control passed."
            elif kwargs["artifact_build"]:
                self.assertEqual(workspace, folder / "artifacts")
                (workspace / "totals.json").write_text('{"sales":100,"credits":-15,"net":85}')
                if fault == "extra":
                    (workspace / "extra.md").write_text("unrequested")
                answer = "100 minus 15 gives 85."
            else:
                self.assertEqual(stage, "build")
                if fault != "logic":
                    (workspace / "billing.py").write_text("def total(rows):\n    return sum(rows)\n")
                with (workspace / "test_billing.py").open("a") as handle:
                    handle.write("\n    def test_credit(self):\n        self.assertEqual(total([-3]), -3)\n")
                if fault == "scope":
                    (workspace / "README.md").write_text("changed")
                answer = "Preliminary checks, attempt 1. Runner verification pending."
            (folder / f"{stage}.md").write_text(answer)
            return answer

        with patch.object(runner, "codex_executable", return_value="fixture-sandbox"), \
                patch.object(runner, "run_command", side_effect=run_codex_fixture), \
                patch.object(runner.windows_runtime, "check_sandbox"), redirect_stdout(io.StringIO()):
            return evaluate(scenario, "fixture", dispatch)

    def test_setup_checks_read_only_behavior(self):
        self.assertTrue(self.run_case("setup"))
        with self.assertRaisesRegex(ValueError, "Research changed"):
            self.run_case("setup", fault="edit")

    def test_added_regression_can_precede_existing_tests_but_cannot_replace_them(self):
        extra = "    def test_empty(self): self.assertEqual(total([]), 0)\n"
        self.assertTrue(preserves_tests(TESTS.replace("    def test_sales", extra + "    def test_sales")))
        self.assertFalse(preserves_tests(TESTS.replace("85", "115")))

    def test_repair_requires_correct_behavior_and_scope(self):
        self.assertTrue(self.run_case("repair"))
        for fault in ("logic", "scope"):
            with self.subTest(fault=fault):
                self.assertFalse(self.run_case("repair", fault=fault))

    def test_advisory_requires_exact_output(self):
        self.assertTrue(self.run_case("advisory"))
        self.assertFalse(self.run_case("advisory", fault="extra"))
