from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from buildctl import attempts, cli, prompts, routing, runner, workflow
from codex_fixture import run_codex_fixture


class Workflow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        for args in (["init", "-q"], ["-c", "user.name=Test", "-c", "user.email=test@example.org",
                                      "commit", "-qm", "base", "--allow-empty"]):
            subprocess.run(["git", *args], cwd=self.source, check=True)
        self.run_dir = self.root / "run/staging"
        manifest = self.root / "project.toml"
        (self.root / "skill.md").write_text("test")
        self.args = cli.argparse.Namespace(workspace=self.source, project=manifest, ref="HEAD",
            goal="inspect", check_mode="live", target="lab", model=None, timeout=10,
            in_place=True, solution_only=False, max_revisions=1)
        self.write_manifest()
        self.roles = []
        self.followups = []
        self.enterContext(patch.object(runner, "codex_executable", return_value="fixture-sandbox"))
        self.enterContext(patch.object(runner, "run_command", side_effect=run_codex_fixture))
        self.enterContext(patch.object(runner.windows_runtime, "check_sandbox"))
        self.enterContext(patch.object(runner.windows_runtime, "check_agent_sandbox"))
        self.enterContext(patch.object(runner.gateway, "require_supported_platform"))

    def write_manifest(self, *, passing=False):
        script = "pass" if passing else "raise SystemExit(1)"
        check = json.dumps([sys.executable, "-c", script])
        self.args.project.write_text(
            f'skill="skill.md"\nlive_targets=["lab"]\n[[checks]]\nname="unit"\nargv={check}\n',
            encoding="utf-8",
        )

    def fake_agent(self, workspace, directory, stage, prompt, *args, **kwargs):
        if stage == "followup":
            self.assertTrue(kwargs["offline"])
            self.assertFalse(kwargs["allow_network"])
            if directory.name.startswith("feedback-"):
                feedback = (directory / "request.md").read_text()
                stage = routing.follow_up(workflow.load_run(self.run_dir), directory.parent, feedback)
                decisions = {"research": "DEEPER_RESEARCH", "plan": "ALTERNATIVE_APPROACH",
                             "build": "REPAIR_IMPLEMENTATION", "validate": "ADDITIONAL_VALIDATION"}
                choice = getattr(self, "feedback_decision", decisions[stage])
                answer = (f"{choice}\nThe user supplied new instructions.\nSee the saved request."
                          "\nNext action: Inspect the requested fixture."
                          "\nExpected outcome: Identify the source of the discrepancy.")
                (directory / "followup.pending.md").write_text(answer)
                return answer
            self.followups.append(prompt)
            answer = next(self.followup_answers) if hasattr(self, "followup_answers") else (
                "GOAL_SATISFIED\nThe goal is addressed.\nreview.md confirms the requested result.")
            (directory / "followup.pending.md").write_text(answer)
            return answer
        if stage == "summary":
            self.assertTrue(kwargs["offline"])
            self.assertFalse(kwargs["allow_network"])
            summary = f"Outcome for attempt {kwargs['attempt']}"
            return json.dumps(dict.fromkeys(prompts.SUMMARY_FIELDS, summary))
        self.roles.append(stage)
        answer = next(self.answers)
        if stage == "plan" and answer == "READY":
            answer += '\n["resource"]'
            if not self.args.solution_only:
                answer += '\n{"resource":{"via":"review","method":"Inspect the patch for the required resource."}}'
        if stage in {"review", "validate"}:
            if answer == "validated":
                answer = "PASS"
            outcome, _, body = answer.partition("\n")
            status = {"PASS": "PASS", "UNVERIFIED": "UNVERIFIED",
                      "VALIDATION_INCOMPLETE": "PASS" if outcome == "VALIDATION_INCOMPLETE" and
                      json.loads((directory / "validate.json").read_text())["outcome"] == "PASS"
                      else "UNVERIFIED"}.get(outcome, "FAIL")
            answer = outcome + "\n" + json.dumps({"resource": {"status": status, "evidence": "test fixture"}})
            if stage == "review" and outcome not in {"PASS", "VALIDATION_INCOMPLETE"}:
                answer += "\nimplementation"
                answer += "\nNext action: Restore the missing resource.\nExpected outcome: The planned resource check passes."
            if outcome == "VALIDATION_INCOMPLETE":
                answer += "\nPrerequisite: authorized fabric\nRetry limitation: no live access"
            answer += "\n" + body
        (directory / ("review.pending.md" if stage == "review" else f"{stage}.md")).write_text(answer)
        (directory / f"{stage}.log").write_text(answer)
        return answer

    def execute(self, *answers, **kwargs):
        self.answers = iter(answers)
        with patch.object(workflow, "agent", self.fake_agent):
            return workflow.execute(self.run_dir, **kwargs)

    def test_interrupted_evidence_index_is_recollected_on_resume(self):
        self.args.check_mode = "read-only"
        with self.args.project.open("a") as manifest:
            probe = json.dumps([sys.executable, "-c", "pass"])
            manifest.write(f'\n[[evidence_sources]]\nname="probe"\nargv={probe}\n')
        cli.initialize(self.args, self.run_dir)
        folder = self.run_dir / "attempts/1/evidence"
        write = Path.write_text

        def interrupt(path, *args, **kwargs):
            if path.parent == folder / "before" and path.name.startswith("index.json"):
                write(path, "[")
                raise OSError("interrupted index")
            return write(path, *args, **kwargs)

        with patch.object(Path, "write_text", interrupt), self.assertRaisesRegex(OSError, "interrupted index"):
            self.execute()
        self.assertEqual(self.roles, [])
        self.assertEqual(self.execute("sources", "BLOCKED"), 1)
        results = json.loads((folder / "before/index.json").read_text())
        self.assertEqual(results[0]["status"], "complete")
        self.assertTrue(any(folder.glob("history/*/before/probe.log")))

    def test_state_file_reopened_after_builder(self):
        cli.initialize(self.args, self.run_dir)
        path = self.run_dir / "state.sqlite"
        def build(*args, **kwargs):
            if args[2] == "build":
                copy = path.with_suffix(".copy")
                copy.write_bytes(path.read_bytes())
                copy.replace(path)
            return self.fake_agent(*args, **kwargs)
        self.answers = iter(["sources", "READY", "built", "BLOCKED"])
        with patch.object(workflow, "agent", build):
            self.assertEqual(workflow.execute(self.run_dir), 1)
        self.assertEqual(self.roles.count("build"), 1)
        self.assertEqual(cli.read_state(path)[:2], ("blocked", 1))

    def test_readonly_state_fails_before_dispatch(self):
        cli.initialize(self.args, self.run_dir)
        path = self.run_dir / "state.sqlite"
        before = cli.read_state(path)
        connect = sqlite3.connect
        def readonly(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.execute("PRAGMA query_only = ON")
            return db
        with patch.object(sqlite3, "connect", readonly), patch.object(workflow, "agent") as agent:
            with self.assertRaisesRegex(sqlite3.Error, "state.sqlite.*SQLITE_READONLY"):
                workflow.execute(self.run_dir)
            agent.assert_not_called()
        self.assertEqual(cli.read_state(path), before)

    def test_collect_interruption(self):
        self.args.check_mode = "read-only"
        cli.initialize(self.args, self.run_dir)
        def interrupt_after(*args, **kwargs):
            if kwargs.get("phase") == "after":
                raise KeyboardInterrupt

        with patch.object(workflow, "collect_evidence", side_effect=interrupt_after), redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(KeyboardInterrupt):
                self.execute("research", "READY", "built")
        self.assertIn("] INTERRUPTED", out.getvalue())
        with closing(sqlite3.connect(self.run_dir / "state.sqlite")) as db:
            self.assertEqual(db.execute("SELECT stage FROM state").fetchone(), ("collect",))
        self.assertEqual(self.execute("BLOCKED"), 1)
        self.assertEqual(self.roles, ["research", "plan", "build", "review"])

    def test_failed_checks_cannot_pass(self):
        cli.initialize(self.args, self.run_dir)
        with redirect_stdout(io.StringIO()) as out, self.assertRaisesRegex(ValueError, "BLOCKED"):
            self.execute("research", "READY", "built", "PASS")
        output = out.getvalue()
        self.assertIn("unit — FAIL (exit 1)", output)
        self.assertLess(output.index("] FAIL"), output.index("reviewer (attempt 1)"))

    def test_local_failure_color(self):
        for tty, no_color in ((True, ""), (True, "1"), (False, "")):
            with self.subTest(tty=tty, no_color=no_color), redirect_stdout(io.StringIO()) as out, \
                    patch.object(out, "isatty", return_value=tty), patch.dict(os.environ, NO_COLOR=no_color):
                runner.local_result("verify", 1, "run", "FAIL")
                runner.local_result("evidence", 1, "run", "probe — FAIL (exit 3)")
                runner.local_result("collect", 1, "run", "Before — FAIL (1 failed)")
                runner.local_result("verify", 1, "run", "FAIL — PASS")
                failure = "\033[31mFAIL\033[0m" if tty and not no_color else "FAIL"
                lines = out.getvalue().splitlines()
                self.assertTrue(lines[0].endswith(" " + failure))
                self.assertIn(f"probe — {failure} (exit 3)", lines[1])
                self.assertIn(f"Before — {failure} (1 failed)", lines[2])
                self.assertTrue(lines[3].endswith("FAIL — PASS"))
                if not tty or no_color:
                    self.assertNotIn("\033", out.getvalue())

    def test_local_results_precede_next_stage(self):
        self.args.check_mode = "read-only"
        self.write_manifest(passing=True)
        with self.args.project.open("a") as manifest:
            probe = json.dumps([sys.executable, "-c", "pass"])
            manifest.write(f'\n[[evidence_sources]]\nname="probe"\nargv={probe}\n')
        cli.initialize(self.args, self.run_dir)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.execute("sources", "READY", "built", "PASS"), 0)
        output = out.getvalue()
        self.assertEqual(output.count("probe — PASS"), 2)
        markers = ("Before — PASS", "collect (attempt 1)\n", "] PASS (1/1 collected)",
                   "verify (attempt 1)\n", "unit — PASS", "] PASS\n", "reviewer (attempt 1)")
        positions = [output.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))

    def test_failure_routes(self):
        cli.initialize(self.args, self.run_dir)
        self.execute("research", "READY", "built", "RESEARCH_REQUIRED", "new", "READY",
                     "rebuilt", "CHANGES_REQUESTED")
        self.assertEqual(self.roles, ["research", "plan", "build", "review"] * 2)
        self.assertTrue((self.run_dir / "attempts/1/plan.md").exists())
        self.assert_report_owner("research", 2)
        self.assert_report_owner("plan", 2)
        self.assertEqual((self.run_dir / "attempts/1/research.md").read_text(), "research")

    def assert_report_owner(self, stage, number):
        layout = workflow.RunLayout(self.run_dir)
        state = workflow.read_checkpoint(layout.state)
        self.assertEqual(getattr(state, f"{stage}_owner"), number)
        for suffix in ("md", "json", "log"):
            name = f"{stage}.{suffix}"
            target = layout.attempt(number) / name
            self.assertTrue(target.is_file(), name)
            self.assertFalse(target.is_symlink(), name)
            self.assertFalse((self.run_dir / name).exists(), name)
            self.assertFalse((self.run_dir / name).is_symlink(), name)

    def test_plan_revision_keeps_research_in_original_attempt(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("sources", "READY", "draft", "FAIL", "PLAN_REQUIRED",
                                      "READY", "fixed", "PASS", "PASS\nRecommendation"), 0)
        self.assert_report_owner("research", 1)
        self.assert_report_owner("plan", 2)
        self.assertFalse(list((self.run_dir / "attempts/2").glob("research.*")))
        self.assertTrue((self.run_dir / "attempts/1/plan.json").is_file())
        self.assertEqual(self.execute(), 0)
        self.assert_report_owner("research", 1)
        self.assert_report_owner("plan", 2)

    def test_loss_of_committed_reports_stops_before_builder(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        with self.assertRaises(StopIteration):
            self.execute("sources", "READY", "draft", "FAIL", "RESEARCH_REQUIRED",
                         "new sources", "READY")
        self.assertEqual(self.roles[-1], "build")
        for role in ("research", "plan"):
            with self.subTest(role=role):
                folder = self.run_dir / "attempts/2"
                saved = {p: p.read_bytes() for p in folder.glob(f"{role}.*")}
                for path in saved:
                    path.unlink()
                self.roles.clear()
                try:
                    with self.assertRaisesRegex(ValueError, f"Incomplete {role} evidence"):
                        self.execute()
                    self.assertEqual(self.roles, [])
                finally:
                    for path, content in saved.items():
                        path.write_bytes(content)

    def test_missing_plan_handoff_does_not_restore_stale_plan(self):
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "prompt_multiline", side_effect=["Revise plan", ""]):
            self.execute("sources", "BLOCKED\nold", "BLOCKED\nnew", interactive=True)
        (self.run_dir / "attempts/2/plan.json").unlink()
        with self.assertRaisesRegex(ValueError, "Incomplete plan evidence"):
            self.execute()
        self.assertEqual(workflow.read_checkpoint(self.run_dir / "state.sqlite").plan_owner, 2)

    def test_replan_prompt_reads_each_committed_attempt_directly(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        original = self.fake_agent
        prompts_seen = {}

        def capture(workspace, evidence, stage, prompt, *args, **kwargs):
            if kwargs["attempt"] == 2:
                prompts_seen[stage] = prompt
            return original(workspace, evidence, stage, prompt, *args, **kwargs)

        with patch.object(self, "fake_agent", capture):
            self.assertEqual(self.execute("sources", "READY", "draft", "FAIL", "PLAN_REQUIRED",
                                          "READY", "fixed", "PASS", "PASS\nRecommendation"), 0)
        first = self.run_dir / "attempts/1"
        second = self.run_dir / "attempts/2"
        self.assertIn(str(first / "research.md"), prompts_seen["build"])
        self.assertIn(str(second / "plan.md"), prompts_seen["build"])
        for role in ("validate", "review"):
            self.assertIn(str(second / "plan.json"), prompts_seen[role])
            self.assertNotIn(str(self.run_dir / "plan.json"), prompts_seen[role])
        self.assertIn(str(first / "research.md"), prompts_seen["summary"])
        self.assertIn(str(second / "plan.md"), prompts_seen["summary"])

    def test_historical_summary_keeps_original_plan(self):
        cli.initialize(self.args, self.run_dir)
        original = self.fake_agent

        def agent(workspace, directory, stage, *args, **kwargs):
            if stage == "summary":
                link = f"[Plan]({directory / 'plan.md'})"
                return json.dumps(dict.fromkeys(prompts.SUMMARY_FIELDS, link))
            return original(workspace, directory, stage, *args, **kwargs)

        with patch.object(self, "fake_agent", agent), patch.object(
                workflow, "prompt_multiline", side_effect=["Revise plan", ""]):
            self.execute("sources", "BLOCKED\nold", "BLOCKED\nnew", interactive=True)
        self.assert_report_owner("plan", 2)
        report = self.run_dir / "attempts/1/summary.md"
        link = report.read_text().split("[Plan](")[1].split(")")[0]
        self.assertTrue((report.parent / link).samefile(report.parent / "plan.md"))

    def test_interrupted_replan_keeps_old_owner_until_checkpoint(self):
        cli.initialize(self.args, self.run_dir)
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            if attempt == 2 and stage == "blocked":
                raise KeyboardInterrupt
            checkpoint(path, stage, attempt, *args, **kwargs)

        with patch.object(workflow, "prompt_multiline", return_value="Revise plan"), \
                patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "BLOCKED\nold", "BLOCKED\ninterrupted", interactive=True)
        self.assert_report_owner("plan", 1)
        self.assertEqual(self.execute("BLOCKED\nnew"), 1)
        self.assert_report_owner("plan", 2)
        self.assertIn("old", (self.run_dir / "attempts/1/plan.md").read_text())
        self.assertIn("new", (self.run_dir / "attempts/2/plan.md").read_text())

    def test_plan_follow_up(self):
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "prompt_multiline", side_effect=["retry", ""]):
            self.execute("research", "BLOCKED\nold", "BLOCKED\nnew", interactive=True)
        for ext in ("log", "md"):
            self.assertIn("old", (self.run_dir / f"attempts/1/plan.{ext}").read_text())

    def test_prohibited_checks_are_excluded_from_validation_scope(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        meta = workflow.load_run(self.run_dir)
        meta["project"]["constraints"] = ["Do not launch an editor.", "Check XML structure."]
        evidence = self.run_dir / "attempts/1"
        evidence.mkdir(parents=True, exist_ok=True)
        for stage in ("plan", "validate", "review"):
            prompt = prompts.prompt_for(stage, self.run_dir, meta, 1, evidence)
            self.assertIn("Do not launch an editor.", prompt)
            self.assertIn("Explicitly prohibited checks are out of scope", prompt)
            self.assertIn("Check XML structure.", prompt)
            self.assertIn("Missing access", prompt)
        summary = prompts.summary_prompt(self.run_dir, meta, evidence, "complete", 1, "PASS", "")
        self.assertIn("Exclude prohibited checks from Outstanding", summary)

    def test_investigation_and_solution_fingerprint_guidance(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        meta = workflow.load_run(self.run_dir)
        evidence = self.run_dir / "attempts/1"
        evidence.mkdir(parents=True, exist_ok=True)
        research = prompts.prompt_for("research", self.run_dir, meta, 1, evidence)
        self.assertIn("Lead the investigation", research)
        self.assertIn("evidence and key findings in the research report", research)
        for stage in ("validate", "review"):
            with self.subTest(stage=stage):
                prompt = prompts.prompt_for(stage, self.run_dir, meta, 1, evidence)
                self.assertIn("build.md and the entire artifacts tree together", prompt)
                self.assertIn("A SHA-256 for one deliverable may legitimately differ", prompt)
                self.assertIn("buildctl.verification.solution_digest", prompt)

    def test_target_and_validator(self):
        self.args.solution_only = True
        for target in (None, "  ", "unknown"):
            self.args.target = target
            with self.assertRaises(ValueError):
                cli.initialize(self.args, self.run_dir)
        self.args.target = "lab"
        cli.initialize(self.args, self.run_dir)
        meta = json.loads((self.run_dir / "run.json").read_text())
        prompt = prompts.prompt_for("validate", self.run_dir, meta, 1, self.run_dir)
        self.assertIn("lab -- COMMAND", prompt)
        self.assertNotIn("unless the goal", prompt)
        self.assertEqual(self.execute("research", "READY", "draft", "validated", "PASS\nsolution"), 0)

    def test_collector_requires_target_from_environment_template(self):
        source = dict(name="probe", argv=[sys.executable, "-c", "import os; print(os.environ['SITE'])"],
                      env={"SITE": "site-{target}"})
        for phase, target in (("before", None), ("after", "lab")):
            runner.collect_evidence(self.source, self.source, self.root, [source], phase=phase,
                                    attempt=1, offline=True, target=target)
        before = self.root / "evidence/before"
        self.assertEqual(json.loads((before / "index.json").read_text())[0]["status"], "skipped")
        self.assertFalse((before / "probe.log").exists())
        self.assertEqual((self.root / "evidence/after/probe.log").read_text().strip(), "site-lab")

    def test_verify_does_not_inherit_ambient_credentials(self):
        check = {
            "name": "environment",
            "argv": [sys.executable, "-c",
                     "import os, sys; "
                     "assert 'LAB_PASSWORD' not in os.environ; "
                     "assert 'BUILDCTL_PRIVATE_VALUE' not in os.environ; "
                     "assert os.environ['CHECK_WORKSPACE'] == sys.argv[1]; "
                     "assert 'PATH' in os.environ",
                     "{workspace}"],
            "env": {"CHECK_WORKSPACE": "{workspace}"},
        }
        with patch.dict(os.environ, LAB_PASSWORD="test-password", BUILDCTL_PRIVATE_VALUE="test-value"):
            self.assertTrue(runner.verify(self.source, self.source, self.root, [check], attempt=1, offline=True))

    def test_source_only_collector_uses_separate_source_and_minimal_environment(self):
        workspace = self.root / "isolated"
        workspace.mkdir()
        collector = {
            "name": "trusted", "source_only": True, "live": True,
            "argv": [sys.executable, "-c", "print('fixture')"],
        }
        with patch.dict(os.environ, {"BUILDCTL_TEST_SECRET": "dummy", "PYTHONPATH": str(workspace)}), \
                patch.object(runner, "run_command", return_value=subprocess.CompletedProcess([], 0)) as launch:
            runner.collect_evidence(workspace, self.source, self.root, [collector], attempt=1, offline=False)
            self.assertEqual(launch.call_args.kwargs["cwd"], self.source)
            env = launch.call_args.kwargs["env"]
            self.assertNotIn("BUILDCTL_TEST_SECRET", env)
            self.assertNotIn("PYTHONPATH", env)
            launch.reset_mock()
            runner.collect_evidence(self.source, self.source, self.root, [collector],
                                    attempt=1, offline=False, phase="after")
            launch.assert_not_called()
        entry, = json.loads((self.root / "evidence/after/index.json").read_text())
        self.assertEqual(entry["status"], "skipped")

    def test_changed_solution_during_validation_cannot_save_pass(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        original = self.fake_agent

        def change(*args, **kwargs):
            report = original(*args, **kwargs)
            if args[2] == "validate":
                (args[1] / "build.md").write_text("changed")
            return report

        with patch.object(self, "fake_agent", change), self.assertRaisesRegex(ValueError, "changed during validation"):
            self.execute("sources", "READY", "draft", "PASS")
        self.assertFalse((self.run_dir / "attempts/1/validate.json").exists())
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("validate", 1))
        self.assertEqual(self.execute("PASS", "PASS\nUpdated"), 0)

    def test_missing_deliverable_on_resume_requires_fresh_validation(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        folder = self.run_dir / "attempts/1"
        artifact = folder / "artifacts/design.txt"
        original = self.fake_agent

        def interrupt(*args, **kwargs):
            if args[2] == "build":
                artifact.write_text("design")
            if args[2] == "review":
                raise KeyboardInterrupt
            return original(*args, **kwargs)

        with patch.object(self, "fake_agent", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "draft", "PASS")
        artifact.unlink()
        with patch.object(runner.gateway, "sandbox_command", return_value=[]), \
                patch.object(runner.gateway, "run", return_value='FAIL\n{"resource":{"status":"FAIL","evidence":"missing"}}'):
            def resume(*args, **kwargs):
                if args[2] == "validate":
                    return runner.agent(*args, **dict(kwargs, backend_gw="fixture"))
                return original(*args, **kwargs)
            with patch.object(self, "fake_agent", resume):
                self.assertEqual(self.execute("BLOCKED"), 1)
        self.assertFalse((self.run_dir.parent / "solution.md").exists())
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("blocked", 1))
        archived, = folder.glob("history/*/validate.json")
        self.assertEqual(json.loads(archived.read_text())["outcome"], "PASS")
        self.assertTrue(archived.with_suffix(".md").is_file())
        self.assertTrue(archived.with_suffix(".log").is_file())
        self.assertEqual(json.loads((folder / "validate.json").read_text())["outcome"], "FAIL")

    def test_targeted_retry_rechecks_original_draft_after_review(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        original = self.fake_agent

        def change(*args, **kwargs):
            answer = original(*args, **kwargs)
            if args[2] == "review" and kwargs["attempt"] == 2 and answer.startswith("VALIDATION_INCOMPLETE"):
                (self.run_dir / "attempts/1/build.md").write_text("revised")
            return answer

        with patch.object(self, "fake_agent", change):
            self.assertEqual(self.execute("sources", "READY", "draft", "UNVERIFIED", "VALIDATION_REQUIRED",
                                          "UNVERIFIED", "VALIDATION_INCOMPLETE\nStale", "PASS", "PASS\nFresh"), 0)
        self.assertEqual(self.roles[-4:], ["validate", "review", "validate", "review"])
        self.assertEqual((self.run_dir.parent / "solution.md").read_text().strip(), "Fresh")
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("complete", 2))

    def test_bad_summary_never_publishes_raw_output(self):
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "summarize"):
            self.assertEqual(self.execute("sources", "BLOCKED"), 1)
        stage, attempt, detail = cli.read_state(self.run_dir / "state.sqlite")
        codex = self.root / "fake-codex"
        codex.write_text("import sys\nfrom pathlib import Path\n"
                         "Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text('{}')\n")
        for backend in (None, "fixture"):
            meta = dict(workflow.load_run(self.run_dir), backend_gw=backend)
            with self.subTest(backend=backend), patch.object(runner, "codex_executable", return_value=str(codex)), \
                    patch.object(runner.gateway, "sandbox_command", return_value=[]), \
                    patch.object(runner.gateway, "run", return_value='{"Completed":"only"}'), \
                    self.assertRaisesRegex(ValueError, "summary requires"):
                workflow.summarize(self.run_dir, meta, self.source, stage, attempt, detail)
            for name in ("summary.md", "attempts/1/summary.md", "attempts/1/summary.json"):
                self.assertFalse((self.run_dir / name).exists())
        self.assertEqual(self.execute(), 1)
        self.assertIn("## Impact", (self.run_dir.parent / "summary.md").read_text())

    def test_snapshots_and_redaction(self):
        fixture = self.root / "collector-output"
        fixture.write_text("example-secret")
        with patch.dict(os.environ, LAB_PASSWORD="example-secret"):
            for phase in ("before", "after"):
                argv = [sys.executable, "-c",
                        "import os,sys; from pathlib import Path; assert 'LAB_PASSWORD' not in os.environ; "
                        "print(Path(sys.argv[1]).read_text())", str(fixture), phase]
                runner.collect_evidence(self.source, self.source, self.root,
                    [dict(name="probe", argv=argv)], attempt=1, offline=True, phase=phase)
        for phase in ("before", "after"):
            folder = self.root / "evidence" / phase
            self.assertEqual((folder / "probe.log").read_text().strip(), "[REDACTED]")
            self.assertEqual(json.loads((folder / "index.json").read_text())[0]["argv"][-1], phase)
        self.assertNotIn("abc", runner.redact_event('{"output":"Authorization: Bearer abc"}'))
        self.assertEqual(runner.redact("check token lifetime"), "check token lifetime")

    def test_known_fix_then_success(self):
        cli.initialize(self.args, self.run_dir)
        real_verify = workflow.verify

        def verify(workspace, source, evidence, checks, **kwargs):
            if kwargs["attempt"] == 2:
                checks = [dict(name="unit", argv=[sys.executable, "-c", "pass"])]
            return real_verify(workspace, source, evidence, checks, **kwargs)

        with patch.object(workflow, "verify", verify):
            self.assertEqual(self.execute("research", "READY", "built", "CHANGES_REQUESTED",
                                          "fixed", "SUCCEEDED", "validated", "PASS"), 0)
        self.assertEqual(self.roles[-4:], ["build", "execute", "validate", "review"])

    def check_review_publication(self, backend):
        self.args.check_mode = "read-only"
        cli.initialize(self.args, self.run_dir)
        folder = self.run_dir / "attempts/1"
        stub = self.root / "reviewer"
        response = self.root / "response"
        stub.write_text(f"""import sys
from pathlib import Path
Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text(Path({str(response)!r}).read_text())
""")
        original = self.fake_agent

        def dispatch(*args, **kwargs):
            if args[2] != "review":
                return original(*args, **kwargs)
            with patch.object(runner, "codex_executable", return_value=str(stub)), \
                    patch.object(runner.gateway, "sandbox_command", return_value=[]), \
                    patch.object(runner.gateway, "run", return_value=response.read_text()):
                return runner.agent(*args, **dict(kwargs, backend_gw=backend))

        with patch.object(self, "fake_agent", dispatch):
            missing = 'BLOCKED\n{"resource":{"status":"FAIL","evidence":"check failed"}}\nenvironment\nNext action: Restore fixture'
            for report, message in [("PASS", "agent report must begin"), ("BLOCKED\n{}", "every planned criterion"),
                                    (missing, "expected outcome.*line 5")]:
                response.write_text(report)
                with self.assertRaisesRegex(ValueError, message):
                    self.execute("sources", "READY", "built")
                self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("review", 1))
                for name in ("review.md", "review.json", "routing.json"):
                    self.assertFalse((folder / name).exists(), name)
                self.assertEqual((folder / "review.pending.md").read_text(), report)
            valid = 'BLOCKED\n{"resource":{"status":"FAIL","evidence":"check failed"}}\nenvironment\nNext action: Restore fixture\nExpected outcome: The fixture loads'
            response.write_text(valid)
            self.assertEqual(self.execute(), 1)
        self.assertEqual((folder / "review.md").read_text(), valid)
        self.assertFalse((folder / "review.pending.md").exists())
        self.assertEqual({p.read_text() for p in folder.glob("history/*/review.pending.md")}, {"PASS", "BLOCKED\n{}", missing})
        self.assertEqual(self.roles.count("build"), 1)

    def test_codex_review_publication(self):
        self.check_review_publication(None)

    def test_gateway_review_publication(self):
        self.check_review_publication("fixture")

    def test_gateway_review_preserves_crlf_during_publication(self):
        report = 'BLOCKED\r\n{"resource":{"status":"FAIL","evidence":"missing"}}\r\nevidence\r\nNext action: Supply data\r\nExpected outcome: Records are readable'
        with patch.object(runner.gateway, "sandbox_command", return_value=[]), \
                patch.object(runner.gateway, "run", return_value=report):
            returned = runner.agent(self.source, self.root, "review", "inspect", "model", 10,
                                    attempt=1, backend_gw="fixture")
        attempts.publish_review(self.root, returned)
        self.assertEqual((self.root / "review.md").read_bytes(), report.encode())

    def test_changed_staged_report_cannot_replace_accepted_verdict(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        original = self.fake_agent

        def change(*args, **kwargs):
            report = original(*args, **kwargs)
            if args[2] == "review":
                (args[1] / "review.pending.md").write_text("PASS")
            return report

        with patch.object(self, "fake_agent", change), self.assertRaisesRegex(ValueError, "Staged review changed"):
            self.execute("sources", "READY", "draft", "FAIL", "BLOCKED")
        folder = self.run_dir / "attempts/1"
        self.assertFalse((folder / "review.md").exists())
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("review", 1))
        self.assertEqual(self.execute("BLOCKED"), 1)
        self.assertEqual((folder / "review.md").read_text().splitlines()[0], "BLOCKED")

    def test_interrupted_review_publication_retries_review_only(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        folder = self.run_dir / "attempts/1"
        replace = Path.replace

        def interrupt(path, destination):
            if destination == folder / "review.md":
                raise KeyboardInterrupt
            return replace(path, destination)

        with patch.object(Path, "replace", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "draft", "PASS", "PASS\nFirst answer")
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("review", 1))
        self.assertFalse((folder / "review.md").exists())
        self.assertFalse((self.run_dir.parent / "solution.md").exists())
        self.assertEqual(self.execute("BLOCKED"), 1)
        self.assertEqual(self.roles[-2:], ["review", "review"])
        self.assertEqual((folder / "review.md").read_text().splitlines()[0], "BLOCKED")
        archived, = folder.glob("history/*/review.pending.md")
        self.assertIn("First answer", archived.read_text())
        self.assertEqual(json.loads((archived.parent / "review.json").read_text())["outcome"], "PASS")
        self.assertFalse((archived.parent / "routing.json").exists())

    def test_agent_log_and_report(self):
        codex = self.root / "fake-codex"
        codex.write_text("""import json, sys
from pathlib import Path
Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text('PASS\\npassword=hidden')
print(json.dumps(dict(type='item.started', item=dict(type='command_execution', command='tool --token hidden'))))
""")
        with patch.object(runner, "codex_executable", return_value=str(codex)):
            for _ in range(2):
                report = runner.agent(self.source, self.root, "review", "inspect", None, 10, attempt=1)
                self.assertNotIn("hidden", report)
                transcript = (self.root / "review.log").read_text()
                records = (self.root / "review.jsonl").read_text()
                self.assertIn("[COMMAND]\ntool --token [REDACTED]", transcript)
                self.assertEqual(json.loads(records)["type"], "item.started")
                self.assertNotIn("hidden", transcript + records)
        archived, = self.root.glob("history/*/review.log")
        self.assertEqual(archived.read_text(), transcript)
        self.assertEqual(archived.with_suffix(".jsonl").read_text(), records)
        self.assertFalse((self.root / "review.md").exists())
        self.assertEqual(len(list(self.root.glob("history/*/review.pending.md"))), 1)

    def test_target_aliases(self):
        self.args.project.write_text('target_aliases={"Test Lab"="test"}\nlive_targets=["test"]')
        project = cli.load_project(self.args.project, solution_only=True)
        target = cli.normalize_target(project, " Test Lab ")
        self.assertEqual(target, "test")
        cli.validate_target(project, target)
        self.assertEqual(cli.normalize_target(project, "other"), "other")
        with self.assertRaises(ValueError):
            cli.validate_target(project, "other")

    def test_new_lab_without_manifest_update(self):
        project = {"target_label_suffix": "lab", "ssh": {}}
        for label, expected in (("prod", "prod"), ("prod lab", "prod"), ("new-site LAB", "new-site")):
            target = cli.normalize_target(project, label)
            self.assertEqual(target, expected)
            cli.validate_target(project, target)

    def test_live_failure_cannot_pass(self):
        self.write_manifest(passing=True)
        cli.initialize(self.args, self.run_dir)
        with self.assertRaisesRegex(ValueError, "BLOCKED"):
            self.execute("research", "READY", "built", "FAILED", "PASS")
        self.assertEqual(self.roles[-2:], ["execute", "review"])

    def test_missing_readback(self):
        self.write_manifest(passing=True)
        cli.initialize(self.args, self.run_dir)
        with self.assertRaisesRegex(ValueError, "BLOCKED"):
            self.execute("research", "READY", "built", "SUCCEEDED", "UNVERIFIED", "PASS")

    def test_recurring_failure(self):
        self.args.max_revisions = 2
        cli.initialize(self.args, self.run_dir)
        self.execute("research", "READY", "built", "CHANGES_REQUESTED", "retry",
                     "CHANGES_REQUESTED", "investigate", "BLOCKED")
        self.assertEqual(self.roles[-2:], ["research", "plan"])

    def test_incomplete_review_routes_actionable_checks_to_validator(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.answers = iter(["research", "READY", "draft", "UNVERIFIED",
                             "VALIDATION_INCOMPLETE\nStale", "PASS", "PASS\nConfirmed"])

        def agent(workspace, directory, stage, prompt, *args, **kwargs):
            report = self.fake_agent(workspace, directory, stage, prompt, *args, **kwargs)
            if stage == "review" and kwargs["attempt"] == 1:
                report = report.replace('"status": "UNVERIFIED"', '"status": "PASS"')
                (directory / "review.pending.md").write_text(report)
            if stage == "validate" and kwargs["attempt"] == 2:
                self.assertIn("routing.json", prompt)
                self.assertIn("expected_outcome", prompt)
            return report

        with patch.object(workflow, "agent", agent):
            self.assertEqual(workflow.execute(self.run_dir), 0)
        self.assertEqual(self.roles, ["research", "plan", "build", "validate", "review", "validate", "review"])
        route = json.loads((self.run_dir / "attempts/1/routing.json").read_text())
        self.assertEqual(route["requested"], "VALIDATION_INCOMPLETE")
        self.assertEqual(route["outcome"], "VALIDATION_REQUIRED")
        self.assertIn("independently", route["expected_outcome"])
        self.assertEqual((self.run_dir.parent / "solution.md").read_text().strip(), "Confirmed")
        final = self.run_dir.parent / "solution.md"
        final.unlink()
        self.assertEqual(self.execute(), 0)
        self.assertEqual(final.read_text().strip(), "Confirmed")

    def test_final_documents_and_links_survive_publication_retry(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        root = self.run_dir.parent
        source = self.run_dir / "attempts/1/artifacts"
        source.mkdir(parents=True)
        (source / "solution.md").write_text("Detailed comparison")
        (source / "diagram.svg").write_text("<svg/>")
        (source / "assets").mkdir()
        (source / "assets/data.json").write_text("{}")
        with patch("buildctl.publication.shutil.copy2", side_effect=OSError("interrupted copy")):
            with self.assertRaisesRegex(OSError, "interrupted copy"):
                self.execute("sources", "READY", "draft", "validated",
                             f"PASS\n[Design]({source / 'solution.md'})")
        self.assertEqual(self.execute(), 0)
        self.assertEqual({p.name for p in root.iterdir()},
                         {"goal.md", "solution.md", "summary.md", "design.md", "diagram.svg", "assets", "staging"})
        self.assertEqual((root / "solution.md").read_text().strip(), f"[Design]({root / 'design.md'})")
        self.assertEqual((root / "design.md").read_text(), "Detailed comparison")
        self.assertEqual((root / "assets/data.json").read_text(), "{}")
        (root / "diagram.svg").write_text("edited")
        with patch.object(workflow, "prompt_multiline", side_effect=["Revise plan", ""]):
            self.assertEqual(self.execute("BLOCKED", interactive=True), 1)
        self.assertEqual({p.name for p in root.iterdir()}, {"goal.md", "summary.md", "staging"})
        self.assertEqual((source.parent / "published/diagram.svg").read_text(), "edited")
        self.assertEqual((source / "diagram.svg").read_text(), "<svg/>")

    def test_publication_preserves_existing_directory(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        folder = self.run_dir.parent / "solution.md"
        folder.mkdir()
        (folder / "notes").write_text("keep")
        with self.assertRaisesRegex(ValueError, "Move the existing"):
            self.execute("research", "READY", "draft", "PASS", "PASS\nSolution")
        self.assertEqual((folder / "notes").read_text(), "keep")
        folder.rename(self.run_dir.parent / "notes-backup")
        self.assertEqual(self.execute(), 0)
        self.assertEqual(folder.read_text().strip(), "Solution")

    def test_recoverable_gap_uses_existing_loop_and_budget(self):
        meta = {"max_revisions": 8, "solution_only": True}
        item = {"status": "UNVERIFIED", "evidence": "pending", "retry_check": "parse XML"}
        data = {"outcome": "VALIDATION_INCOMPLETE", "criteria": {"x": {"status": "UNVERIFIED", "evidence": "pending"}},
                "prerequisite": "lab", "retry_limitation": "no access"}
        for number, expected in enumerate(("VALIDATION_REQUIRED", "RESEARCH_REQUIRED", "BLOCKED"), 1):
            directory = self.root / str(number)
            directory.mkdir()
            (directory / "validate.json").write_text(json.dumps({"outcome": "UNVERIFIED", "criteria": {"x": item}}))
            facts = routing.ReviewEvidence(directory)
            route = routing.decide(meta, facts, data)
            self.assertEqual(route["outcome"], expected)
            if number == 1:
                self.assertIn("parse XML", route["next_action"])
                limited = routing.decide(dict(meta, max_revisions=0), facts, data)
                self.assertTrue(limited["budget_exhausted"])
                self.assertEqual(limited["outcome"], "BLOCKED")
                routing.decide(meta, facts, data)

    def test_advisory_solution_with_missing_access(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "UNVERIFIED",
                                     "VALIDATION_INCOMPLETE\nOption A requires a pilot."), 0)
        solution = (self.run_dir.parent / "solution.md").read_text()
        self.assertIn("Validation incomplete", solution)
        self.assertIn("Option A", solution)
        self.assertEqual(self.roles, ["research", "plan", "build", "validate", "review"])

    def assert_damaged_history_stops_follow_up(self, feedback, *, remove=False):
        first = self.run_dir / "attempts/1"
        route = first / "routing.json"
        if remove:
            route.unlink()
        else:
            data = json.loads(route.read_text())
            del data["route_request"]
            route.write_text(json.dumps(data))
        files = [self.run_dir / "goal.md", self.run_dir.parent / "summary.md",
                 self.run_dir.parent / "solution.md", self.run_dir / "state.sqlite"]
        before = {p: p.read_bytes() for p in files if p.exists()}
        with patch.object(workflow, "prompt_multiline", return_value=feedback), \
                patch.object(workflow, "agent", side_effect=AssertionError("unexpected dispatch")) as agent, self.assertRaisesRegex(ValueError, "routing.json"):
            workflow.execute(self.run_dir, interactive=True)
        agent.assert_not_called()
        self.assertFalse((self.run_dir / "attempts/2").exists())
        self.assertEqual(before, {p: p.read_bytes() for p in files if p.exists()})

    def test_consistent_budget_block_allows_explicit_execution_retry(self):
        self.live_run(limit=0)
        self.assertEqual(self.execute("research", "READY", "built", "RETRYABLE", "EXECUTION_REQUIRED"), 1)
        self.roles.clear()
        with patch.object(workflow, "prompt_multiline", side_effect=["retry execution", ""]):
            self.assertEqual(self.execute("SUCCEEDED", "PASS", "PASS", interactive=True), 0)
        self.assertEqual(self.roles, ["execute", "validate", "review"])
        route = routing.record(self.run_dir / "attempts/2", "routing")
        self.assertEqual(route["manual_followups"], 1)
        self.assertEqual(route["automatic_revisions"], 0)

    def check_bare_live_retry(self, uncertain=False, interrupt=False):
        self.live_run(limit=0)
        operation = (["UNKNOWN", 'FAIL\nReconciliation: {"status":"NO_EFFECT","pending":false,"evidence":"empty queue"}']
                     if uncertain else ["RETRYABLE"])
        self.assertEqual(self.execute("sources", "READY", "built", *operation, "EXECUTION_REQUIRED"), 1)
        self.roles.clear()
        with patch.object(workflow, "prompt_multiline", side_effect=["Please RETRY!", ""]):
            if interrupt:
                with self.assertRaises(StopIteration):
                    self.execute("READY", interactive=True)
                self.roles.clear()
                result = self.execute("built")
            else:
                result = self.execute("READY", "built", interactive=True)
        self.assertEqual(result, 1)
        self.assertNotIn("execute", self.roles)
        self.assertFalse((self.run_dir / "attempts/2/execute.json").exists())
        self.assertEqual(workflow.read_state(self.run_dir / "state.sqlite")[:2], ("blocked", 2))
        self.assertEqual(self.execute(), 1)

    def test_hold_follow_up_can_authorize_fresh_work(self):
        self.check_bare_live_retry()
        with patch.object(workflow, "prompt_multiline", side_effect=["Fix and deploy the change", ""]):
            self.assertEqual(self.execute("built", "SUCCEEDED", "PASS", "PASS", interactive=True), 0)
        self.assertEqual(self.roles.count("execute"), 1)

    def test_bare_live_retry_after_retryable(self):
        self.check_bare_live_retry()

    def test_bare_live_retry_after_no_effect(self):
        self.check_bare_live_retry(uncertain=True)

    def test_bare_live_retry_survives_resume(self):
        self.check_bare_live_retry(interrupt=True)

    def test_restricted_descendant_inherits_no_execution(self):
        self.live_run()
        self.assertEqual(self.execute("sources", "BLOCKED"), 1)
        def checks(workspace, source, evidence, *args, attempt, **kwargs):
            code = int(attempt == 2)
            (evidence / "checks.json").write_text(json.dumps([{"exit_code": code}]))
            return code == 0

        with patch.object(workflow, "prompt_multiline", side_effect=["retry", ""]), \
                patch.object(workflow, "verify", checks):
            result = self.execute("READY", "built", "CHANGES_REQUESTED", "fixed", interactive=True)
        self.assertEqual(result, 1)
        self.assertNotIn("execute", self.roles)
        self.assertEqual(workflow.read_state(self.run_dir / "state.sqlite")[:2], ("blocked", 3))

    def test_historical_identity_must_be_trustworthy(self):
        self.live_run()
        self.assertEqual(self.execute("sources", "READY", "built", "SUCCEEDED", "PASS", "PASS"), 0)
        first = self.run_dir / "attempts/1"
        with patch.object(workflow, "prompt_multiline", return_value="Fix the implementation"), self.assertRaises(StopIteration):
            self.execute(interactive=True)
        self.roles.clear()
        for name, replacement in (
            ("verify.json", None), ("verify.json", "{}"), ("verify.json", "{"),
            ("verify.json", json.dumps(dict(outcome="PASS", checkout_sha256="a" * 64))),
            ("verify.json", json.dumps(dict(outcome="FAIL", checkout_sha256="a" * 64))),
            ("verified-tree", None), ("verified-tree", ""), ("verified-tree", "bad"),
            ("verified-tree", "b" * 40),
        ):
            with self.subTest(name=name, replacement=replacement):
                path = first / name
                original = path.read_bytes()
                try:
                    if replacement is None:
                        path.unlink()
                    else:
                        path.write_text(replacement)
                    with self.assertRaisesRegex(ValueError, "verification"):
                        self.execute("built")
                    self.assertNotIn("execute", self.roles)
                finally:
                    path.write_bytes(original)
        self.assertEqual(self.execute("PASS", "PASS"), 0)
        self.assertNotIn("execute", self.roles)

    def test_identity_extra_fields_do_not_replay(self):
        self.live_run()
        self.execute("sources", "READY", "built", "SUCCEEDED", "PASS", "PASS")
        path = self.run_dir / "attempts/1/verify.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), note="audit")))
        self.roles.clear()
        with patch.object(workflow, "prompt_multiline", side_effect=["Fix the implementation", ""]):
            self.assertEqual(self.execute("built", "PASS", "PASS", interactive=True), 0)
        self.assertEqual(self.roles, ["build", "validate", "review"])

    def test_contradictory_proposal_never_dispatches_executor(self):
        self.live_run(limit=0)
        self.assertEqual(self.execute("research", "READY", "built", "RETRYABLE", "PLAN_REQUIRED"), 1)
        route = self.run_dir / "attempts/1/routing.json"
        data = json.loads(route.read_text())
        data["proposed"] = "EXECUTION_REQUIRED"
        route.write_text(json.dumps(data))
        with patch.object(workflow, "prompt_multiline", return_value="retry execution"), \
                patch.object(workflow, "agent", side_effect=AssertionError("unexpected dispatch")), \
                self.assertRaisesRegex(ValueError, "routing.json"):
            workflow.execute(self.run_dir, interactive=True)
        self.assertFalse((self.run_dir / "attempts/2").exists())

    def test_inconsistent_reviewer_request_stops_resume(self):
        self.live_run(limit=0)
        self.execute("research", "READY", "built", "RETRYABLE", "PLAN_REQUIRED")
        route = self.run_dir / "attempts/1/routing.json"
        data = json.loads(route.read_text())
        for field in ("requested", "route_request", "proposed"):
            data[field] = "EXECUTION_REQUIRED"
        route.write_text(json.dumps(data))
        with self.assertRaisesRegex(ValueError, "routing.json"):
            self.execute()

    def test_lost_manual_marker_does_not_consume_budget(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "prompt_multiline", return_value="Revise plan"), self.assertRaises(StopIteration):
            self.execute("sources", "BLOCKED", interactive=True)
        marker = self.run_dir / "attempts/2/follow-up.json"
        saved = marker.read_bytes()
        marker.unlink()
        self.roles.clear()
        with self.assertRaisesRegex(ValueError, "follow-up.json"):
            self.execute()
        self.assertEqual(self.roles, [])
        marker.write_bytes(saved)
        self.assertEqual(self.execute("READY", "draft", "FAIL", "CHANGES_REQUESTED",
                                      "fixed", "PASS", "PASS\nAdvice"), 0)
        decision = routing.record(marker.parent, "routing")
        self.assertEqual(decision["automatic_revisions"], 0)

    def test_fake_manual_marker_cannot_restore_automatic_budget(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        with self.assertRaises(StopIteration):
            self.execute("sources", "READY", "draft", "FAIL", "CHANGES_REQUESTED")
        marker = self.run_dir / "attempts/2/follow-up.json"
        marker.write_text('{"outcome":"USER_INPUT","source_attempt":1,"next_stage":"build"}')
        with self.assertRaisesRegex(ValueError, "follow-up.json"):
            self.execute()

    def test_invalid_history_blocks_live_execution_follow_up(self):
        self.live_run(limit=0)
        self.assertEqual(self.execute("research", "READY", "built", "RETRYABLE", "EXECUTION_REQUIRED"), 1)
        self.assert_damaged_history_stops_follow_up("retry execution")

    def test_missing_budget_route_cannot_redirect_retry_to_plan(self):
        self.args.solution_only = True
        self.args.max_revisions = 0
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "UNVERIFIED", "VALIDATION_REQUIRED"), 1)
        self.assert_damaged_history_stops_follow_up("retry", remove=True)

    def test_incomplete_history_preserves_published_solution(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "PASS", "PASS\nAdvice"), 0)
        self.assert_damaged_history_stops_follow_up("Revise plan")

    def test_history_rechecked_after_follow_up_prompt(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.execute("research", "READY", "draft", "PASS", "PASS\nAdvice")

        def damage(*args, **kwargs):
            (self.run_dir / "attempts/1/routing.json").unlink()
            return "Revise plan"

        with patch.object(workflow, "prompt_multiline", damage), self.assertRaisesRegex(ValueError, "routing.json"):
            self.execute(interactive=True)
        self.assertFalse((self.run_dir / "attempts/2").exists())

    def test_resume_checks_history_before_publishing_pending_goal(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.execute("research", "READY", "draft", "PASS", "PASS\nAdvice")
        original = attempts.publish_goal

        def interrupt(run, folder):
            if folder.name == "2":
                raise KeyboardInterrupt
            original(run, folder)

        with patch.object(workflow, "prompt_multiline", return_value="Revise plan"), \
                patch.object(attempts, "publish_goal", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute(interactive=True)
        route = self.run_dir / "attempts/1/routing.json"
        saved = route.read_bytes()
        route.unlink()
        with self.assertRaisesRegex(ValueError, "routing.json"):
            self.execute()
        self.assertTrue((self.run_dir / "attempts/2/goal.md.pending").exists())
        self.assertTrue((self.run_dir.parent / "solution.md").is_file())
        route.write_bytes(saved)
        self.assertEqual(self.execute("BLOCKED"), 1)

    def test_offline_review_requires_committed_verification(self):
        self.args.check_mode = "read-only"
        self.live_run()
        commit = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            commit(path, stage, attempt, *args, **kwargs)
            if stage == "review":
                raise KeyboardInterrupt

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built")
        layout = workflow.RunLayout(self.run_dir)
        evidence = layout.attempt(1)
        names = ("verified-tree", "verify.json", "patch.diff", "checks.json")
        original = {name: (evidence / name).read_bytes() for name in names}
        roles = self.roles.copy()
        changed = self.source / "unchecked"
        changed.write_text("replacement implementation")
        tree = workflow.snapshot(self.source, layout.index)
        (evidence / "verified-tree").write_text(tree)
        workflow.save(evidence, "verify", "PASS", checkout_sha256=workflow.checkout_digest(self.source))
        meta = workflow.load_run(self.run_dir)
        (evidence / "patch.diff").write_bytes(
            workflow.git(self.source, "diff", "--binary", "--no-ext-diff", meta["revision"], tree))
        with self.assertRaisesRegex(ValueError, "verification evidence"):
            self.execute("PASS")
        changed.unlink()
        for name, data in original.items():
            (evidence / name).write_bytes(data)
        checks = json.loads(original["checks.json"])
        checks[0]["exit_code"] = 1
        (evidence / "checks.json").write_text(json.dumps(checks))
        with self.assertRaisesRegex(ValueError, "verification evidence"):
            self.execute("PASS")
        self.assertEqual(self.roles, roles)
        self.assertFalse(layout.patch.exists())
        (evidence / "checks.json").write_bytes(original["checks.json"])
        self.assertEqual(self.execute("PASS"), 0)

    def test_build_resume_rejects_replaced_planned_criteria(self):
        self.args.solution_only = True
        self.live_run()
        commit = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            commit(path, stage, attempt, *args, **kwargs)
            if stage == "build":
                raise KeyboardInterrupt

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", 'READY\n["resource"]')
        plan = self.run_dir / "attempts/1/plan.json"
        original = plan.read_bytes()
        plan.write_text(json.dumps(dict(json.loads(original), criteria=["replacement"])))
        roles = self.roles.copy()
        with self.assertRaisesRegex(ValueError, "Planner evidence"):
            self.execute()
        self.assertEqual(self.roles, roles)
        plan.write_bytes(original)
        self.assertEqual(self.execute("built", "PASS", "PASS\nRecommendation"), 0)

    def test_solution_review_rejects_replaced_validator_verdict(self):
        self.args.solution_only = True
        self.live_run()
        commit = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            commit(path, stage, attempt, *args, **kwargs)
            if stage == "collect":
                raise KeyboardInterrupt

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built", "FAIL")
        layout = workflow.RunLayout(self.run_dir)
        verdict = layout.attempt(1) / "validate.json"
        original = verdict.read_bytes()
        changed = json.loads(original)
        changed["outcome"] = "PASS"
        changed["criteria"]["resource"]["status"] = "PASS"
        roles = self.roles.copy()
        for replacement in (None, json.dumps(changed).encode()):
            if replacement is None:
                verdict.unlink()
            else:
                verdict.write_bytes(replacement)
            with self.assertRaisesRegex(ValueError, "Validator evidence"):
                self.execute("PASS\nRecommendation")
            self.assertEqual(self.roles, roles)
            self.assertFalse(layout.solution.exists())
        verdict.write_bytes(original)
        self.assertEqual(self.execute("BLOCKED"), 1)
        self.assertFalse(layout.solution.exists())

    def test_status_rejects_rewritten_terminal_outcome(self):
        self.live_run()
        self.assertEqual(self.execute("sources", "READY", "built", "SUCCEEDED", "PASS", "PASS"), 0)
        state_dir = self.root / "state"
        layout = workflow.RunLayout.for_run(state_dir, "123456789abc")
        layout.root.parent.mkdir(parents=True)
        self.run_dir.parent.rename(layout.root)
        cmd = [sys.executable, "-m", "buildctl.cli", "--state-dir", str(state_dir), "status", layout.run_id]
        route = layout.attempt(1) / "routing.json"
        original = route.read_bytes()
        route.write_text(json.dumps(dict(json.loads(original), outcome="VALIDATION_INCOMPLETE")))
        bad = subprocess.run(cmd, capture_output=True, text=True)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("routing.json", bad.stderr)
        self.assertNotIn("validation incomplete", bad.stdout)
        route.write_bytes(original)
        good = subprocess.run(cmd, capture_output=True, text=True, check=True)
        self.assertIn("complete", good.stdout)

    def test_automatic_successor_rejects_rewritten_route(self):
        self.live_run()
        commit = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            commit(path, stage, attempt, *args, **kwargs)
            if stage == "build" and attempt == 2:
                raise KeyboardInterrupt

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built", "SUCCEEDED", "FAIL", "CHANGES_REQUESTED")
        route = self.run_dir / "attempts/1/routing.json"
        original = route.read_bytes()
        route.write_text(json.dumps(dict(json.loads(original), proposed="RESEARCH_REQUIRED",
                                         outcome="RESEARCH_REQUIRED", next_stage="research")))
        self.roles.clear()
        with self.assertRaisesRegex(ValueError, "routing.json"):
            self.execute()
        self.assertEqual(self.roles, [])
        route.write_bytes(original)
        self.assertEqual(self.execute("built", "PASS", "PASS"), 0)
        self.assertEqual(self.roles, ["build", "validate", "review"])

    def check_accepted_artifact_recovery(self, solution_only):
        self.args.solution_only = solution_only
        self.live_run()
        layout = workflow.RunLayout(self.run_dir)
        commit = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            commit(path, stage, attempt, *args, **kwargs)
            if stage == "complete":
                raise KeyboardInterrupt

        evidence = layout.attempt(1)
        source = layout.recommendation(evidence) if solution_only else evidence / "patch.diff"
        target = layout.solution if solution_only else layout.patch
        answers = ("PASS", "PASS\nRecommendation") if solution_only else ("SUCCEEDED", "PASS", "PASS")
        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built", *answers)
        original = source.read_bytes()
        for replacement in (None, b"replacement artifact"):
            with self.subTest(replacement=replacement):
                if replacement is None:
                    source.unlink()
                else:
                    source.write_bytes(replacement)
                with self.assertRaisesRegex(ValueError, "accepted"):
                    self.execute()
                self.assertFalse(target.exists())
        source.write_bytes(original)
        self.assertEqual(self.execute(), 0)
        self.assertEqual(target.read_bytes(), original)

    def test_patch_publication_requires_accepted_bytes(self):
        self.check_accepted_artifact_recovery(False)

    def test_recommendation_publication_requires_accepted_bytes(self):
        self.check_accepted_artifact_recovery(True)

    def test_terminal_resume_rejects_conflicting_saved_destination(self):
        self.live_run()
        self.assertEqual(self.execute("sources", "READY", "built", "SUCCEEDED", "PASS", "PASS"), 0)
        route = self.run_dir / "attempts/1/routing.json"
        data = json.loads(route.read_text())
        route.write_text(json.dumps(dict(data, next_stage="execute")))
        self.roles.clear()
        with self.assertRaisesRegex(ValueError, "routing.json"):
            self.execute()
        self.assertEqual(self.roles, [])
        route.write_text(json.dumps(data))
        self.assertEqual(self.execute(), 0)
        self.assertEqual(self.roles, [])

    def test_missing_route_prevents_republication_even_with_review(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "PASS", "PASS\nAdvice"), 0)
        evidence = self.run_dir / "attempts/1"
        self.assertTrue((evidence / "review.json").is_file())
        (evidence / "routing.json").unlink()
        published = self.run_dir.parent / "solution.md"
        published.unlink()
        with self.assertRaisesRegex(ValueError, "routing.json"):
            self.execute()
        self.assertFalse(published.exists())

    def test_metadata_stores_only_resolved_role_models(self):
        self.args.gateway_models = {"planner": "private"}
        self.args.agent_model = ["builder=override"]
        cli.initialize(self.args, self.run_dir)
        meta = workflow.load_run(self.run_dir)
        self.assertNotIn("model", meta)
        self.assertEqual(workflow.agent_model(meta, "plan"), "private")
        self.assertEqual(workflow.agent_model(meta, "build"), "override")

    def test_incomplete_status_uses_saved_decision_on_resume(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "UNVERIFIED",
                                      "VALIDATION_INCOMPLETE\nAdvice"), 0)
        evidence = self.run_dir / "attempts/1"
        (evidence / "review.md").unlink()
        stage, attempt, detail = cli.read_state(self.run_dir / "state.sqlite")
        self.assertIn("validation incomplete", workflow.state_detail(self.run_dir, stage, attempt, detail))
        with patch.object(workflow, "agent", side_effect=AssertionError("unexpected dispatch")):
            self.assertEqual(workflow.execute(self.run_dir), 0)
        self.assertIn("VALIDATION_INCOMPLETE", (self.run_dir.parent / "summary.md").read_text())

    def test_uncertain_review_prompt_only_offers_blocked(self):
        self.live_run()
        self.assertEqual(self.execute("sources", "READY", "built", "UNKNOWN", "UNVERIFIED", "BLOCKED"), 1)
        evidence = self.run_dir / "attempts/1"
        prompt = prompts.prompt_for("review", self.run_dir, workflow.load_run(self.run_dir), 1, evidence)
        self.assertIn("only allowed verdicts for this attempt are BLOCKED.", prompt)
        self.assertNotIn("Put PASS,", prompt)
        self.assertNotIn("Additional allowed verdicts", prompt)

    def test_summary_points_to_original_deliverables_on_validation_retry(self):
        original = self.fake_agent
        captured = []
        def capture(*args, **kwargs):
            if args[2] == "summary":
                captured.append(args[3])
            return original(*args, **kwargs)
        with patch.object(self, "fake_agent", capture):
            self.args.solution_only = True
            cli.initialize(self.args, self.run_dir)
            self.assertEqual(self.execute("research", "READY", "draft", "UNVERIFIED", "VALIDATION_REQUIRED",
                                          "validated", "PASS\nAnswer"), 0)
        self.assertIn(str(self.run_dir / "attempts/1/artifacts"), captured[-1])

    def test_failed_solution_prompt_excludes_incomplete_instructions(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "FAIL", "BLOCKED"), 1)
        evidence = self.run_dir / "attempts/1"
        prompt = prompts.prompt_for("review", self.run_dir, workflow.load_run(self.run_dir), 1, evidence)
        self.assertNotIn("VALIDATION_INCOMPLETE", prompt)
        self.assertIn("CHANGES_REQUESTED", prompt)

    def test_failed_solution_cannot_use_incomplete(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        with self.assertRaisesRegex(ValueError, "BLOCKED"):
            self.execute("research", "READY", "draft", "FAIL", "VALIDATION_INCOMPLETE\nOption A")

    def test_reviewer_flags_live_gap_after_research_passes(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "validated",
                                      "VALIDATION_INCOMPLETE\nResearch passed. Pilot pending."), 0)
        self.assertIn("Pilot pending", (self.run_dir.parent / "solution.md").read_text())

    def test_summary_displays_safe_text_on_first_run_and_resume(self):
        cli.initialize(self.args, self.run_dir)
        self.execute("research", "BLOCKED")
        evidence = self.run_dir / "attempts/1"
        (evidence / "summary.json").unlink()
        response = json.dumps(dict.fromkeys(prompts.SUMMARY_FIELDS, "plain\x1btext"))
        with patch.object(workflow, "agent", return_value=response) as agent:
            for _ in range(2):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(workflow.execute(self.run_dir), 1)
                self.assertIn(r"plain\x1btext", output.getvalue())
                self.assertNotIn("plain\x1btext", output.getvalue())
            agent.assert_called_once()

    def test_summary_cached_across_resume(self):
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "BLOCKED"), 1)
        summary = self.run_dir.parent / "summary.md"
        self.assertIn("Status — BLOCKED", summary.read_text())
        with patch.object(workflow, "agent") as agent:
            self.assertEqual(workflow.execute(self.run_dir), 1)
            agent.assert_not_called()

    def test_invalid_manifest_types(self):
        for entry in ('references="file"', 'constraints="rule"', 'required_reading=[1]',
                      'skill=true', 'target_aliases={lab=1}', 'target_label_suffix=1',
                      'target_aliases={Lab="a", lab="b"}', 'ssh="lab"', 'ssh={config=1}',
                      'live_targets="lab"', 'checks="test"', 'evidence_sources=[1]',
                      '[[checks]]\nname="unit"\nargv="true"',
                      '[[checks]]\nname="unit"\nargv=["true"]\ntimeout=true',
                      '[[checks]]\nname="unit"\nargv=["true"]\ntimeout=nan',
                      '[[checks]]\nname="unit"\nargv=["true"]\ntimeout=1e50',
                      '[[evidence_sources]]\nname="unit"\nargv=["true"]\nenv=1'):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                self.args.project.write_text(entry)
                cli.load_project(self.args.project, solution_only=True)

    def test_resume_repairs_summary_without_repeating_work(self):
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "BLOCKED"), 1)
        directory = self.run_dir / "attempts" / "1"
        marker = directory / "summary.json"
        data = json.loads(marker.read_text())
        del data["sections"]["Impact"]
        for broken in ("{", "[]", json.dumps(data)):
            marker.write_text(broken)
            self.assertEqual(self.execute(), 1)
            self.assertIn("Impact", json.loads(marker.read_text())["sections"])
        report = directory / "summary.md"
        report.unlink()
        with patch.object(workflow, "agent") as agent:
            self.assertEqual(workflow.execute(self.run_dir), 1)
            agent.assert_not_called()
        self.assertIn("Status — BLOCKED", report.read_text())

    def test_summary_recovery_leaves_unrelated_temporary_files_alone(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "PASS", "PASS\nAdvice"), 0)
        root = self.run_dir.parent
        sibling = root / "summary.md.tmp"
        sibling.write_text("local notes")
        summary = root / "summary.md"
        expected = summary.read_bytes()
        summary.unlink()
        with patch.object(workflow, "agent", side_effect=AssertionError("unexpected replay")):
            self.assertEqual(self.execute(), 0)
        self.assertEqual(summary.read_bytes(), expected)
        self.assertEqual(sibling.read_text(), "local notes")

    def test_resume_repairs_invalid_utf8_in_both_summary_copies(self):
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("sources", "BLOCKED"), 1)
        files = (self.run_dir.parent / "summary.md", self.run_dir / "attempts/1/summary.md")
        saved = [path.read_bytes() for path in files]
        for path in files:
            path.write_bytes(b"\xff")
        with patch.object(workflow, "agent") as agent:
            self.assertEqual(workflow.execute(self.run_dir), 1)
            agent.assert_not_called()
        self.assertEqual([path.read_bytes() for path in files], saved)

    def test_summary_failure_preserves_result(self):
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "summarize", side_effect=ValueError("empty summary")):
            self.assertEqual(self.execute("research", "BLOCKED"), 1)
        self.assertEqual(self.execute(), 1)
        self.assertTrue((self.run_dir.parent / "summary.md").exists())

    def test_unicode_separator_in_json_does_not_shift_readback(self):
        from buildctl.handoffs import handoff, reconcile_readback
        observation = "first\u2028second"
        criteria = {"diagram": {"status": "PASS", "evidence": observation}}
        handoff("plan", 'READY\r\n["diagram"]', self.root, self.root, "READY")
        report = "PASS\r\n" + json.dumps(criteria, ensure_ascii=False)
        report += '\r\nReconciliation: {"status":"COMPLETED","pending":false,"evidence":"checked"}'
        result = handoff("validate", report, self.root, self.root, "PASS")
        self.assertEqual(result["criteria"], criteria)
        self.assertEqual(reconcile_readback(self.root, report, "PASS")["outcome"], "COMPLETED")

    def test_reviewer_completes_pending_diagram_check(self):
        from buildctl.handoffs import handoff
        run = self.root
        (run / "plan.json").write_text(json.dumps({"criteria": ["diagram"]}))
        validation = handoff("validate", 'UNVERIFIED\n{"diagram":{"status":"UNVERIFIED","evidence":"pending review"}}',
                run, run, "UNVERIFIED")
        result = handoff("review", 'VALIDATION_INCOMPLETE\n{"diagram":{"status":"PASS","evidence":"verified both files"}}\nPrerequisite: lab\nRetry limitation: no lab access\nUse the design.',
                         run, run, "VALIDATION_INCOMPLETE", validation=validation)
        self.assertEqual(result["validator_unverified"]["diagram"], "pending review")
        self.assertEqual(result["criteria"]["diagram"]["status"], "PASS")
        self.assertEqual(result["outcome"], "VALIDATION_INCOMPLETE")

    def test_summary_requires_impact(self):
        sections = dict.fromkeys(prompts.SUMMARY_FIELDS, "observed")
        del sections["Impact"]
        with self.assertRaisesRegex(ValueError, "Impact"):
            workflow.publish_summary(self.run_dir, "complete", 1, "COMPLETE", sections)

    def test_interactive_review_error_retry(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "prompt_multiline", side_effect=["correct verdict", ""]):
            self.assertEqual(self.execute("research", "READY", "draft", "validated", "INVALID",
                                          "PASS\nRecommendation", interactive=True), 0)
        self.assertEqual(self.roles, ["research", "plan", "build", "validate", "review", "review"])
        self.assertIn("correct verdict", (self.run_dir / "goal.md").read_text())

    def test_goal_history(self):
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "prompt_multiline", side_effect=["More detail\nSecond line", ""]):
            self.execute("research", "BLOCKED", "BLOCKED", interactive=True)
        self.execute()
        history = (self.run_dir / "goal.md").read_text()
        self.assertTrue(history.startswith(self.args.goal))
        self.assertIn("More detail\nSecond line", history)

    def live_run(self, limit=5):
        self.write_manifest(passing=True)
        self.args.max_revisions = limit
        cli.initialize(self.args, self.run_dir)

    def test_resume_restores_only_the_accepted_recommendation(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("sources", "READY", "draft", "PASS", "PASS\nReviewed"), 0)
        public = self.run_dir.parent / "solution.md"
        snapshot = self.run_dir / "attempts/1/solution.md"
        shared = self.run_dir / "solution.md"
        with patch.object(workflow, "agent", side_effect=AssertionError("unexpected replay")):
            for contents in ("unreviewed", None):
                with self.subTest(shared=contents):
                    if contents is None:
                        shared.unlink(missing_ok=True)
                    else:
                        shared.write_text(contents)
                    public.unlink()
                    self.assertEqual(workflow.execute(self.run_dir), 0)
                    self.assertEqual(public.read_text(), "Reviewed\n")
                    self.assertEqual(snapshot.read_text(), public.read_text())

    def test_partial_solution_write_never_publishes_truncated_result(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        original = Path.write_text

        def interrupt(path, text, *args, **kwargs):
            if path.name in {"solution.md", "solution.md.tmp"}:
                original(path, text[:3])
                raise OSError("short write")
            return original(path, text, *args, **kwargs)

        with patch.object(Path, "write_text", interrupt), self.assertRaisesRegex(OSError, "short write"):
            self.execute("sources", "READY", "draft", "PASS", "PASS\nAnswer")
        self.assertFalse((self.run_dir.parent / "solution.md").exists())
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("followup", 1))
        self.assertEqual(self.execute(), 0)
        self.assertEqual((self.run_dir.parent / "solution.md").read_text(), "Answer\n")
        partial, = (self.run_dir / "attempts/1/history").glob("*/solution.md.tmp")
        self.assertEqual(partial.read_text(), "Ans")
        self.assertEqual(self.roles.count("review"), 1)
        self.assertEqual(len(self.followups), 2)

    def test_interrupted_publication_does_not_leave_a_blocked_solution(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, *args, **kwargs):
            if stage == "complete":
                raise KeyboardInterrupt
            checkpoint(path, stage, *args, **kwargs)

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "draft", "PASS", "PASS\nOld result")
        self.followup_answers = iter(["EXTERNAL_DEPENDENCY\nMissing source\nSee research.md"
                                      "\nNext action: Supply the input.\nExpected outcome: Confirm the source."])
        self.assertEqual(self.execute(), 1)
        self.assertFalse((self.run_dir.parent / "solution.md").exists())
        self.assertTrue(list((self.run_dir / "attempts/1/history").glob("*/solution.md")))

    def test_repeated_review_discards_uncommitted_validation_route(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            if attempt == 2:
                raise KeyboardInterrupt
            checkpoint(path, stage, attempt, *args, **kwargs)

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "draft", "UNVERIFIED", "VALIDATION_REQUIRED")
        second = self.run_dir / "attempts/2"
        self.assertEqual(attempts.solution_build_dir(second).name, "1")
        self.assertEqual(self.execute("CHANGES_REQUESTED", "new draft", "PASS", "PASS\nDone"), 0)
        self.assertEqual(attempts.solution_build_dir(second), second)
        self.assertTrue(list((self.run_dir / "attempts/1/history").glob("*/2/retry.json")))
        self.assertEqual(routing.record(second, "routing")["targeted_retries"], 0)

    def test_saved_executor_failure_resumes_at_collection(self):
        self.live_run()
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, *args, **kwargs):
            if stage == "collect":
                raise KeyboardInterrupt
            checkpoint(path, stage, *args, **kwargs)

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built", "RETRYABLE")
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[0], "validate")
        with patch.object(workflow, "collect_evidence", wraps=workflow.collect_evidence) as collect:
            self.assertEqual(self.execute("BLOCKED"), 1)
            self.assertEqual(collect.call_args.kwargs["phase"], "after")
        self.assertEqual(self.roles, ["research", "plan", "build", "execute", "review"])

    def test_validator_429_resumes_same_attempt_without_replaying_executor(self):
        self.live_run()
        original = self.fake_agent

        def limited(*args, **kwargs):
            if args[2] == "validate":
                raise cli.gateway.CompletionError("HTTP 429")
            return original(*args, **kwargs)

        with patch.object(self, "fake_agent", limited), self.assertRaisesRegex(ValueError, "429"):
            self.execute("sources", "READY", "built", "SUCCEEDED")
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("validate", 1))
        self.assertEqual(self.execute("PASS", "PASS"), 0)
        self.assertEqual(self.roles, ["research", "plan", "build", "execute", "validate", "review"])
        self.assertFalse((self.run_dir / "attempts/2").exists())

    def test_readback_escalation_retains_successful_execution(self):
        self.live_run()
        self.assertEqual(self.execute("sources", "READY", "built", "SUCCEEDED", "UNVERIFIED",
                                      "VALIDATION_REQUIRED", "UNVERIFIED", "VALIDATION_REQUIRED",
                                      "new sources", "READY", "PASS", "PASS"), 0)
        self.assertEqual(self.roles[-4:], ["research", "plan", "validate", "review"])
        self.assertEqual(self.roles.count("execute"), 1)
        self.assertEqual(self.roles.count("build"), 1)
        third = self.run_dir / "attempts/3"
        self.assertEqual(routing.execution(third), "SUCCEEDED")
        route = routing.record(third, "routing")
        self.assertEqual(route["research_escalations"], 1)
        self.assertEqual(route["automatic_revisions"], 2)

    def test_unchanged_rebuild_reuses_execution_but_validates_again(self):
        self.live_run()
        self.assertEqual(self.execute("sources", "READY", "built", "SUCCEEDED", "FAIL",
                                      "CHANGES_REQUESTED", "same checkout", "PASS", "PASS"), 0)
        self.assertEqual(self.roles.count("execute"), 1)
        self.assertEqual(self.roles.count("validate"), 2)
        self.assertEqual(routing.record(self.run_dir / "attempts/2", "reuse")["source_attempt"], 1)

    def test_changed_after_execute_checkpoint(self):
        self.live_run()
        original = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            original(path, stage, attempt, *args, **kwargs)
            if stage == "build" and attempt == 2:
                (self.source / "code").write_text("new implementation")
            if stage == "execute" and attempt == 2:
                raise KeyboardInterrupt

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built", "SUCCEEDED", "FAIL", "CHANGES_REQUESTED", "updated")
        for number in (1, 2):
            tree = self.run_dir / f"attempts/{number}/verified-tree"
            original_tree = tree.read_bytes()
            tree.write_text("")
            with self.assertRaisesRegex(ValueError, "verification"):
                self.execute()
            tree.write_bytes(original_tree)
            self.assertEqual(self.roles.count("execute"), 1)
        self.assertEqual(self.execute("SUCCEEDED", "PASS", "PASS"), 0)
        self.assertEqual(self.roles.count("execute"), 2)

    def test_replaced_verification_cannot_authorize_resume(self):
        self.live_run()
        original = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            original(path, stage, attempt, *args, **kwargs)
            if stage == "execute":
                raise KeyboardInterrupt

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built")
        layout = workflow.RunLayout(self.run_dir)
        evidence = layout.attempt(1)
        tree = evidence / "verified-tree"
        report = evidence / "verify.json"
        saved = tree.read_bytes(), report.read_bytes()
        changed = self.source / "unchecked"
        changed.write_text("new content after verification")
        tree.write_text(workflow.snapshot(self.source, layout.index))
        workflow.save(evidence, "verify", "PASS", checkout_sha256=workflow.checkout_digest(self.source))
        with self.assertRaisesRegex(ValueError, "verification conflicts with the Execute checkpoint"):
            self.execute("SUCCEEDED", "PASS", "PASS")
        self.assertNotIn("execute", self.roles)
        self.assertIsNone(workflow.storage.latest_execution(layout.state, 1))
        changed.unlink()
        tree.write_bytes(saved[0])
        report.write_bytes(saved[1])
        self.assertEqual(self.execute("SUCCEEDED", "PASS", "PASS"), 0)
        self.assertEqual(self.roles.count("execute"), 1)

    def check_post_execution_identity(self, stop, answers, resume_stage, remaining):
        self.live_run()
        original = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            original(path, stage, attempt, *args, **kwargs)
            if stage == stop and (stop != "validate" or workflow.storage.latest_execution(path, attempt)):
                raise KeyboardInterrupt

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built", *answers)
        layout = workflow.RunLayout(self.run_dir)
        evidence = layout.attempt(1)
        tree = evidence / "verified-tree"
        verify = evidence / "verify.json"
        original_tree, original_verify = tree.read_bytes(), verify.read_bytes()
        changed = self.source / "unchecked"
        changed.write_text("different checkout after execution started")
        tree.write_text(workflow.snapshot(self.source, layout.index))
        workflow.save(evidence, "verify", "PASS", checkout_sha256=workflow.checkout_digest(self.source))
        roles = self.roles.copy()
        with self.assertRaisesRegex(ValueError, "committed execution identity"):
            self.execute()
        self.assertEqual(self.roles, roles)
        self.assertEqual(workflow.read_state(layout.state)[0], resume_stage)
        self.assertFalse(layout.patch.exists())
        changed.unlink()
        tree.write_bytes(original_tree)
        verify.write_bytes(original_verify)
        self.assertEqual(self.execute(*remaining), 0)
        self.assertTrue(layout.patch.is_file())

    def test_validate_resume_requires_executed_identity(self):
        readback = 'PASS\nReconciliation: {"status":"COMPLETED","pending":false,"evidence":"observed"}'
        self.check_post_execution_identity("validate", (), "validate", (readback, "PASS"))

    def test_review_resume_requires_executed_identity(self):
        self.check_post_execution_identity("collect", ("SUCCEEDED", "PASS"), "review", ("PASS",))

    def test_publication_resume_requires_executed_identity(self):
        self.check_post_execution_identity("complete", ("SUCCEEDED", "PASS", "PASS"), "complete", ())

    def test_changed_build_gets_fresh_execution(self):
        self.live_run()
        original = self.fake_agent
        def update(*args, **kwargs):
            if args[2] == "build" and kwargs["attempt"] == 2:
                (self.source / "code").write_text("new implementation")
            return original(*args, **kwargs)
        with patch.object(self, "fake_agent", update):
            self.assertEqual(self.execute("sources", "READY", "built", "SUCCEEDED", "FAIL",
                                          "CHANGES_REQUESTED", "updated", "SUCCEEDED", "PASS", "PASS"), 0)
        self.assertEqual(self.roles.count("execute"), 2)

    def test_unknown_requires_structured_readback(self):
        self.live_run()
        with self.assertRaisesRegex(ValueError, "BLOCKED"):
            self.execute("sources", "READY", "built", "UNKNOWN", "PASS", "PASS")
        self.assertEqual(self.execute("BLOCKED"), 1)
        readback = 'PASS\nReconciliation: {"status":"COMPLETED","pending":false,"evidence":"fresh target state"}'
        with patch.object(workflow, "prompt_multiline", side_effect=["retry execution", ""]):
            self.assertEqual(self.execute(readback, "PASS", interactive=True), 0)
        self.assertEqual(self.roles.count("execute"), 1)
        evidence = self.run_dir / "attempts/2"
        self.assertEqual(routing.record(evidence, "execute")["outcome"], "UNKNOWN")
        self.assertEqual(routing.execution(evidence), "COMPLETED")

    def test_resumed_validation_replaces_stale_no_effect_readback(self):
        self.live_run()
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, *args, **kwargs):
            if stage == "collect":
                raise KeyboardInterrupt
            checkpoint(path, stage, *args, **kwargs)

        first = 'FAIL\nReconciliation: {"status":"NO_EFFECT","pending":false,"evidence":"empty queue"}'
        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built", "UNKNOWN", first)
        evidence = self.run_dir / "attempts/1"
        self.assertEqual(routing.execution(evidence), "NO_EFFECT")
        fresh = 'FAIL\nReconciliation: {"status":"PARTIAL","pending":true,"evidence":"operation in progress"}'
        with self.assertRaisesRegex(ValueError, "agent report must begin with BLOCKED"):
            self.execute(fresh, "EXECUTION_REQUIRED")
        self.assertEqual(routing.execution(evidence), "PARTIAL")
        archived, = (evidence / "history").glob("*/reconciliation.json")
        self.assertEqual(json.loads(archived.read_text())["outcome"], "NO_EFFECT")
        self.assertEqual(self.execute("BLOCKED"), 1)
        self.assertEqual(self.roles.count("execute"), 1)

    def test_reconciliation_requires_no_pending_tasks(self):
        self.live_run()
        pending = 'PASS\nReconciliation: {"status":"COMPLETED","pending":true,"evidence":"target status"}'
        with self.assertRaisesRegex(ValueError, "pending"):
            self.execute("sources", "READY", "built", "UNKNOWN", pending)
        partial = 'FAIL\nReconciliation: {"status":"PARTIAL","pending":false,"evidence":"one step missing"}'
        self.assertEqual(self.execute(partial, "BLOCKED"), 1)
        self.assertEqual(self.roles.count("execute"), 1)
        self.assertEqual(routing.execution(self.run_dir / "attempts/1"), "PARTIAL")

    def check_saved_readback(self, manual):
        self.live_run(limit=0 if manual else 1)
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            checkpoint(path, stage, attempt, *args, **kwargs)
            if stage == "execute" and attempt == 2:
                raise KeyboardInterrupt

        readback = 'FAIL\nReconciliation: {"status":"NO_EFFECT","pending":false,"evidence":"empty queue"}'
        with patch.object(workflow, "checkpoint", interrupt), \
                patch.object(workflow, "prompt_multiline", side_effect=["retry execution"]), \
                self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built", "UNKNOWN", readback, "EXECUTION_REQUIRED",
                         interactive=manual)
        first = self.run_dir / "attempts/1"
        saved = first / "reconciliation.json"
        decision = json.loads(saved.read_text())
        report = first / "validate.md"
        handoff = first / "validate.json"
        self.roles.clear()
        cases = [(saved, json.dumps(dict(decision, evidence=value))) for value in
                 ("", "  ", "Unknown", "n/a", "none", None, 0, "different observation")]
        cases.extend([
            (saved, json.dumps({k: v for k, v in decision.items() if k != "evidence"})),
            (saved, json.dumps(dict(decision, pending=0))),
            (saved, "{"), (saved, "[]"), (saved, None),
            (report, None), (report, report.read_text().replace("empty queue", "unknown")),
            (handoff, None), (handoff, json.dumps(dict(json.loads(handoff.read_text()), outcome="PASS"))),
        ])
        for path, value in cases:
            with self.subTest(file=path.name, value=value):
                original = path.read_bytes()
                try:
                    if value is None:
                        path.unlink()
                    else:
                        path.write_text(value)
                    with self.assertRaisesRegex(ValueError, "independent readback"):
                        self.execute()
                    self.assertEqual(self.roles, [])
                    self.assertFalse((self.run_dir / "attempts/2/execute.json").exists())
                    self.assertEqual(workflow.read_state(self.run_dir / "state.sqlite")[:2], ("execute", 2))
                finally:
                    path.write_bytes(original)
        self.assertEqual(self.execute("SUCCEEDED", "PASS", "PASS"), 0)
        self.assertEqual(self.roles, ["execute", "validate", "review"])

    def test_manual_saved_readback(self):
        self.check_saved_readback(True)

    def test_automatic_saved_readback(self):
        self.check_saved_readback(False)

    def check_execution_loss(self, initial, damaged):
        self.live_run()
        proof = 'PASS\nReconciliation: {"status":"COMPLETED","pending":false,"evidence":"confirmed"}'
        self.assertEqual(self.execute("sources", "READY", "built", initial,
                                      proof if initial == "UNKNOWN" else "PASS", "PASS"), 0)
        first = self.run_dir / "attempts/1/execute.json"
        if damaged is None:
            first.unlink()
        else:
            first.write_text(damaged)
        self.roles.clear()
        with patch.object(workflow, "prompt_multiline", side_effect=["Fix the implementation", ""]):
            self.assertEqual(self.execute(proof, "PASS", interactive=True), 0)
        self.assertEqual(self.roles, ["validate", "review"])
        self.assertEqual(first.read_text() if first.exists() else None, damaged)
        self.assertEqual(routing.execution(self.run_dir / "attempts/2"), "COMPLETED")

    def test_lost_execution_after_success(self):
        self.check_execution_loss("SUCCEEDED", None)

    def test_lost_execution_after_reconciliation(self):
        self.check_execution_loss("UNKNOWN", None)

    def test_empty_execution_after_reconciliation(self):
        self.check_execution_loss("UNKNOWN", "{}")

    def test_empty_execution_after_success(self):
        self.check_execution_loss("SUCCEEDED", "{}")

    def test_inconsistent_execution_after_success(self):
        self.check_execution_loss("SUCCEEDED", '{"stage":"execute","outcome":"RETRYABLE"}')

    def test_undispatched_planner_block_does_not_require_readback(self):
        self.live_run()
        with patch.object(workflow, "prompt_multiline", side_effect=["Revise plan", ""]):
            self.assertEqual(self.execute("sources", "BLOCKED", "READY", "built", "SUCCEEDED",
                                          "PASS", "PASS", interactive=True), 0)
        self.assertEqual(self.roles, ["research", "plan", "plan", "build", "execute", "validate", "review"])

    def test_interrupted_missing_marker_still_requires_readback(self):
        self.live_run()
        with self.assertRaises(StopIteration):
            self.execute("sources", "READY", "built")
        first = self.run_dir / "attempts/1"
        (first / "execute.json").unlink()
        proof = 'PASS\nReconciliation: {"status":"COMPLETED","pending":false,"evidence":"confirmed"}'
        self.assertEqual(self.execute(proof, "PASS"), 0)
        self.assertEqual(self.roles.count("execute"), 1)
        self.assertEqual(routing.execution(first), "COMPLETED")

    def test_lost_execution_before_review_gets_fresh_readback(self):
        self.live_run()
        with self.assertRaises(StopIteration):
            self.execute("sources", "READY", "built", "SUCCEEDED", "PASS")
        self.assertEqual(workflow.read_state(self.run_dir / "state.sqlite")[:2], ("review", 1))
        first = self.run_dir / "attempts/1"
        (first / "execute.json").write_text("{}")
        proof = 'PASS\nReconciliation: {"status":"COMPLETED","pending":false,"evidence":"confirmed"}'
        self.roles.clear()
        self.assertEqual(self.execute(proof, "PASS"), 0)
        self.assertEqual(self.roles, ["validate", "review"])
        self.assertEqual(routing.execution(first), "COMPLETED")
        self.assertTrue(any(p.read_text() == "{}" for p in (first / "history").glob("*/execute.json")))

    def test_lost_execution_after_reverification_prevents_dispatch(self):
        self.live_run()
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            checkpoint(path, stage, attempt, *args, **kwargs)
            if stage == "execute" and attempt == 2:
                raise KeyboardInterrupt

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built", "FAILED", "CHANGES_REQUESTED", "rebuilt")
        (self.run_dir / "attempts/1/execute.json").unlink()
        with self.assertRaisesRegex(ValueError, "readback"):
            self.execute()
        self.assertEqual(self.roles.count("execute"), 1)

    def test_loss_before_reverification_stops_execution(self):
        self.live_run()
        with self.assertRaises(StopIteration):
            self.execute("sources", "READY", "built", "SUCCEEDED", "FAIL", "CHANGES_REQUESTED")
        (self.run_dir / "attempts/1/execute.json").unlink()
        with self.assertRaisesRegex(ValueError, "readback"):
            self.execute("rebuilt")
        self.assertEqual(self.roles.count("execute"), 1)

    def test_damaged_completion_does_not_authorize_another_write(self):
        self.live_run()
        report = 'PASS\nReconciliation: {"status":"COMPLETED","pending":false,"evidence":"observed"}'
        self.assertEqual(self.execute("sources", "READY", "built", "UNKNOWN", report, "PASS"), 0)
        first = self.run_dir / "attempts/1"
        (first / "validate.md").unlink()
        self.assertEqual(routing.execution(first), "UNKNOWN")
        with self.assertRaisesRegex(ValueError, "readback"):
            routing.execution_decision(workflow.load_run(self.run_dir), self.run_dir / "attempts/2",
                                       workflow.read_checkpoint(self.run_dir / "state.sqlite"), {})

    def test_rewritten_readback_cannot_authorize_historical_reexecution(self):
        self.live_run()
        committed_report = 'PASS\nReconciliation: {"status":"COMPLETED","pending":false,"evidence":"observed"}'
        with self.assertRaises(StopIteration):
            self.execute("sources", "READY", "built", "UNKNOWN", committed_report, "CHANGES_REQUESTED")
        first = self.run_dir / "attempts/1"
        files = [first / name for name in ("validate.json", "validate.md", "reconciliation.json")]
        saved = [path.read_bytes() for path in files]
        validation = json.loads(saved[0])
        validation["outcome"] = "FAIL"
        validation["criteria"]["resource"]["status"] = "FAIL"
        files[0].write_text(json.dumps(validation))
        readback = {"status": "NO_EFFECT", "pending": False, "evidence": "rewritten"}
        files[1].write_text("FAIL\n" + json.dumps(validation["criteria"]) + "\nReconciliation: " + json.dumps(readback))
        workflow.save(first, "reconciliation", "NO_EFFECT", pending=False, evidence="rewritten")
        self.assertEqual(routing.execution(first), "NO_EFFECT")
        with self.assertRaisesRegex(ValueError, "independent readback"):
            self.execute("rebuilt")
        self.assertEqual(self.roles.count("execute"), 1)
        for path, content in zip(files, saved):
            path.write_bytes(content)
        self.assertEqual(self.execute(committed_report, "PASS"), 0)
        self.assertEqual(self.roles.count("execute"), 1)

    def test_confirmed_no_effect_needs_reviewer_retry(self):
        self.live_run()
        none = 'FAIL\nReconciliation: {"status":"NO_EFFECT","pending":false,"evidence":"no task or change"}'
        self.assertEqual(self.execute("sources", "READY", "built", "UNKNOWN", none,
                                      "EXECUTION_REQUIRED", "SUCCEEDED", "PASS", "PASS"), 0)
        self.assertEqual(self.roles[-5:], ["validate", "review", "execute", "validate", "review"])

    def test_changed_follow_up_cannot_dispatch_executor(self):
        self.live_run(limit=0)
        self.assertEqual(self.execute("sources", "READY", "built", "RETRYABLE", "EXECUTION_REQUIRED"), 1)
        first = self.run_dir / "attempts/1"
        self.assertEqual(routing.follow_up(vars(self.args), first, "retry execution"), "execute")
        self.assertEqual(routing.follow_up(vars(self.args), first, "retry"), "plan")
        with patch.object(workflow, "prompt_multiline", side_effect=["Change the deployment plan before proceeding", ""]):
            self.assertEqual(self.execute("BLOCKED", interactive=True), 1)
        self.assertEqual(self.roles[-1], "plan")
        self.assertEqual(self.roles.count("execute"), 1)

    def test_follow_up_budget_counts_only_automatic_revisions(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "prompt_multiline", side_effect=["Add a diagram", ""]):
            self.assertEqual(self.execute("sources", "READY", "draft", "PASS", "PASS\nDesign",
                                          "READY", "draft", "FAIL", "CHANGES_REQUESTED",
                                          "fixed", "PASS", "PASS\nUpdated", interactive=True), 0)
        route = routing.record(self.run_dir / "attempts/3", "routing")
        self.assertEqual((route["attempt"], route["manual_followups"], route["automatic_revisions"]), (3, 1, 1))

    def test_alternating_routes_stop_without_progress(self):
        self.args.solution_only = True
        self.args.max_revisions = None
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("sources", "READY", "draft", "FAIL", "CHANGES_REQUESTED",
                                      "draft", "FAIL", "PLAN_REQUIRED", "READY", "draft",
                                      "FAIL", "CHANGES_REQUESTED"), 1)
        route = routing.record(self.run_dir / "attempts/3", "routing")
        self.assertEqual(route["requested"], "CHANGES_REQUESTED")
        self.assertEqual(route["outcome"], "BLOCKED")
        self.assertFalse(route["budget_exhausted"])

    def test_direct_readback_retry(self):
        self.write_manifest(passing=True)
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "verify", wraps=workflow.verify) as checks:
            self.assertEqual(self.execute("research", "READY", "built", "SUCCEEDED",
                                          "UNVERIFIED", "VALIDATION_REQUIRED", "validated", "PASS"), 0)
            checks.assert_called_once()
        self.assertEqual(self.roles.count("execute"), 1)
        self.assertEqual(self.roles.count("validate"), 2)
        self.assertTrue((self.run_dir / "attempts/2/patch.diff").exists())
        self.assertIn("Runner Verify (attempt 1", (self.run_dir.parent / "summary.md").read_text())

    def check_checkpointed_execution(self, manual):
        self.live_run(limit=0 if manual else 1)
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            checkpoint(path, stage, attempt, *args, **kwargs)
            if stage == "execute" and attempt == 2:
                raise KeyboardInterrupt

        with patch.object(workflow, "checkpoint", interrupt), \
                patch.object(workflow, "prompt_multiline", side_effect=["retry execution"]), \
                self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built", "RETRYABLE", "EXECUTION_REQUIRED", interactive=manual)
        first = self.run_dir / "attempts/1"
        second = self.run_dir / "attempts/2"
        self.roles.clear()
        for path, change in (
            (first / "execute.json", {"outcome": "UNKNOWN"}),
            (first / "execute.json", {"outcome": "SUCCEEDED"}),
            (first / "routing.json", {"proposed": "RESEARCH_REQUIRED"} if manual else
             {"proposed": "RESEARCH_REQUIRED", "outcome": "RESEARCH_REQUIRED", "next_stage": "research"}),
            (first / "checks.json", None),
            (second / "retry.json", {"source_attempt": 2}),
            (second / "retry.json", None),
        ):
            with self.subTest(path=path.name, change=change):
                original = path.read_bytes()
                try:
                    if change is None:
                        path.unlink()
                    else:
                        path.write_text(json.dumps(dict(json.loads(original), **change)))
                    with self.assertRaises(ValueError):
                        self.execute()
                    self.assertEqual(self.roles, [])
                    self.assertFalse((second / "execute.json").exists())
                    self.assertEqual(workflow.read_state(self.run_dir / "state.sqlite")[:2], ("execute", 2))
                finally:
                    path.write_bytes(original)
        self.assertEqual(self.execute("SUCCEEDED", "PASS", "PASS"), 0)
        self.assertEqual(self.roles, ["execute", "validate", "review"])

    def test_manual_checkpointed_execution(self):
        self.check_checkpointed_execution(True)

    def test_automatic_checkpointed_execution(self):
        self.check_checkpointed_execution(False)

    def test_transient_execution_retry(self):
        self.write_manifest(passing=True)
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "built", "RETRYABLE",
                                      "EXECUTION_REQUIRED", "SUCCEEDED", "validated", "PASS"), 0)
        self.assertEqual(self.roles.count("build"), 1)
        self.assertEqual(self.roles.count("execute"), 2)

    def test_no_replay_for_ambiguous_failure(self):
        self.write_manifest(passing=True)
        cli.initialize(self.args, self.run_dir)
        with self.assertRaisesRegex(ValueError, "agent report"):
            self.execute("research", "READY", "built", "FAILED", "EXECUTION_REQUIRED")
        self.assertEqual(self.roles.count("execute"), 1)

    def test_solution_retries_validation(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "UNVERIFIED", "VALIDATION_REQUIRED",
                                      "validated", "PASS\nAnswer"), 0)
        self.assertEqual(self.roles, ["research", "plan", "build", "validate", "review", "validate", "review"])

    def test_targeted_retry_budget(self):
        self.args.solution_only = True
        self.args.max_revisions = 0
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "UNVERIFIED", "VALIDATION_REQUIRED"), 1)
        self.assertFalse((self.run_dir / "attempts/2").exists())
        decision = routing.record(self.run_dir / "attempts/1", "routing")
        self.assertEqual(decision["requested"], "VALIDATION_REQUIRED")
        self.assertEqual(decision["outcome"], "BLOCKED")
        self.assertEqual(decision["next_stage"], "blocked")
        self.assertTrue(decision["budget_exhausted"])

    def test_damaged_prior_route_allows_only_pending_readback(self):
        self.live_run()
        with self.assertRaises(StopIteration):
            self.execute("sources", "READY", "built", "RETRYABLE", "EXECUTION_REQUIRED")
        self.assertEqual(self.roles[-1], "execute")
        prior = self.run_dir / "attempts/1/routing.json"
        saved = prior.read_bytes()
        prior.unlink()
        self.roles.clear()
        with self.assertRaisesRegex(ValueError, "routing.json"):
            self.execute("UNVERIFIED")
        self.assertEqual(self.roles, ["validate"])
        prior.write_bytes(saved)
        self.assertEqual(self.execute("BLOCKED"), 1)
        self.assertEqual(self.roles, ["validate", "review"])

    def test_interrupted_execution_resumes_with_readback(self):
        self.write_manifest(passing=True)
        cli.initialize(self.args, self.run_dir)
        def interrupt(*args, **kwargs):
            if args[2] == "execute":
                raise KeyboardInterrupt
            return self.fake_agent(*args, **kwargs)
        self.answers = iter(["research", "READY", "built"])
        with patch.object(workflow, "agent", interrupt), self.assertRaises(KeyboardInterrupt):
            workflow.execute(self.run_dir)
        self.assertEqual(self.execute("UNVERIFIED", "BLOCKED"), 1)
        self.assertEqual(self.roles[-2:], ["validate", "review"])

    def test_new_evidence_restarts_research(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "prompt_multiline", side_effect=["New evidence from the lab", ""]):
            self.execute("research", "BLOCKED", "new sources", "BLOCKED", interactive=True)
        self.assertEqual(self.roles, ["research", "plan", "research", "plan"])

    def test_repeated_validation_escalates_then_stops(self):
        self.args.solution_only = True
        self.args.max_revisions = 5
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "UNVERIFIED", "VALIDATION_REQUIRED",
                                      "UNVERIFIED", "VALIDATION_REQUIRED", "new evidence", "READY",
                                      "draft", "UNVERIFIED", "VALIDATION_REQUIRED"), 1)
        route = json.loads((self.run_dir / "attempts/2/routing.json").read_text())
        self.assertEqual(route["outcome"], "RESEARCH_REQUIRED")
        final = json.loads((self.run_dir / "attempts/3/routing.json").read_text())
        self.assertEqual(final["outcome"], "BLOCKED")
        self.assertEqual(self.roles[-5:], ["research", "plan", "build", "validate", "review"])
        self.assertEqual(route["unresolved"], ["resource"])

    def test_missing_retry_limitation(self):
        from buildctl.handoffs import handoff
        (self.root / "plan.json").write_text('{"criteria":["design"]}')
        report = 'VALIDATION_INCOMPLETE\n{"design":{"status":"UNVERIFIED","evidence":"no lab"}}\nPrerequisite: lab'
        with self.assertRaisesRegex(ValueError, "Retry limitation"):
            handoff("review", report, self.root, self.root, "VALIDATION_INCOMPLETE")

    def test_resume_inherits_and_overrides_run_flags(self):
        self.args.interactive = False
        self.args.debug = True
        run = self.root / "runs/0123456789ab/staging"
        cli.initialize(self.args, run)
        argv = ["buildctl", "--state-dir", str(self.root), "resume", run.parent.name]
        for flags, interactive, debug in [([], False, True), (["--interactive", "--no-debug"], True, False)]:
            with patch.object(sys, "argv", argv + flags), patch.object(sys.stdin, "isatty", return_value=True), \
                    patch.object(sys.stdout, "isatty", return_value=True), patch.object(cli, "execute") as execute, \
                    patch.object(cli.gateway, "configure_debug") as configure:
                cli.main()
                execute.assert_called_once_with(run, interactive=interactive, resume_timeout=None)
                configure.assert_called_with(debug)

    def test_invalid_timeout_minutes(self):
        for value in ("0", "-1", "nan", "inf", "1e20"):
            with self.subTest(value=value), self.assertRaises(cli.argparse.ArgumentTypeError):
                cli.timeout_minutes(value)

    def test_run_timeout_minutes(self):
        for flags, seconds in [([], 1800), (["--timeout", "60"], 3600)]:
            argv = ["buildctl", "run", "--solution-only", "--read-only-check",
                    "--non-interactive", "--goal", "test", *flags]
            with patch.object(sys, "argv", argv), patch.object(cli, "initialize") as init, patch.object(cli, "execute"):
                cli.main()
                self.assertEqual(init.call_args.args[0].timeout, seconds)

    def test_gateway_timeout_minutes(self):
        for flags, seconds in [([], 60), (["--timeout", "1.5"], 90)]:
            argv = ["buildctl", "gateway", "test", "office", "--model", "demo", *flags]
            with patch.object(sys, "argv", argv), patch.object(cli.gateway, "profile", return_value=(None, {})), \
                    patch.object(cli.gateway, "test_model") as probe:
                self.assertEqual(cli.main(), 0)
                probe.assert_called_once_with("office", "demo", seconds)

    def test_resume_timeout_is_temporary(self):
        run = self.root / "runs/0123456789ab/staging"
        cli.initialize(self.args, run)
        argv = ["buildctl", "--state-dir", str(self.root), "resume", run.parent.name, "--timeout"]
        with patch.object(sys, "argv", argv + ["0"]), self.assertRaises(SystemExit):
            cli.main()
        for flags, seconds in [(["--timeout", "60"], 3600), ([], 10)]:
            with patch.object(sys, "argv", argv[:-1] + flags), \
                    patch.object(workflow, "agent", side_effect=TimeoutError("test")) as agent:
                self.assertEqual(cli.main(), 1)
                self.assertEqual(agent.call_args.args[5], seconds)

    def test_solution_artifact_repair_and_readback(self):
        self.args.solution_only = True
        self.args.max_revisions = 2
        cli.initialize(self.args, self.run_dir)
        attempts = self.run_dir / "attempts"
        original_agent = self.fake_agent

        def inspect(workspace, directory, stage, prompt, *args, **kwargs):
            attempt = kwargs["attempt"]
            if stage == "build":
                self.assertEqual(workspace, directory / "artifacts")
                self.assertTrue(kwargs["offline"])
                self.assertTrue(kwargs["artifact_build"])
                (workspace / "diagram.drawio").write_text(f"version {attempt}")
            if stage in {"validate", "review"}:
                source = attempts / str(min(attempt, 2))
                self.assertIn(str(source / "build.md"), prompt)
                self.assertIn(str(source / "artifacts"), prompt)
                if stage == "validate":
                    self.assertEqual(workspace, directory / "scratch")
            return original_agent(workspace, directory, stage, prompt, *args, **kwargs)

        with patch.object(self, "fake_agent", inspect):
            result = self.execute("sources", "READY", "draft", "FAIL", "CHANGES_REQUESTED",
                                  "fixed", "UNVERIFIED", "VALIDATION_REQUIRED", "validated", "PASS\nDesign")
        self.assertEqual(result, 0)
        self.assertEqual(self.roles, ["research", "plan", "build", "validate", "review",
                                      "build", "validate", "review", "validate", "review"])
        self.assertEqual((attempts / "1/artifacts/diagram.drawio").read_text(), "version 1")
        self.assertEqual((attempts / "2/artifacts/diagram.drawio").read_text(), "version 2")
        self.assertFalse((self.source / "diagram.drawio").exists())
        final = self.run_dir.parent / "diagram.drawio"
        self.assertEqual(final.read_text(), "version 2")
        final.write_text("user edit")
        self.assertEqual((attempts / "2/artifacts/diagram.drawio").read_text(), "version 2")
        self.assertEqual(self.execute(), 0)
        self.assertEqual(final.read_text(), "user edit")

    def test_old_layout_rejected_before_reading_state(self):
        run = self.root / "runs/0123456789ab/staging"
        run.mkdir(parents=True)
        (run / "state.sqlite").touch()
        (run / "run.json").write_text('{"workflow_version":3}')
        (run / "plan.md").write_text("previous plan")
        for command in ("status", "diff", "resume"):
            argv = ["buildctl", "--state-dir", str(self.root), command, run.parent.name]
            with self.subTest(command=command), patch.object(sys, "argv", argv), \
                    patch.object(cli, "read_state") as read, patch.object(cli, "execute") as execute, \
                    patch.object(cli, "recovery") as error:
                self.assertEqual(cli.main(), 1)
                self.assertIn("Unsupported run format", error.call_args.args[0])
                read.assert_not_called()
                execute.assert_not_called()
                self.assertEqual((run / "plan.md").read_text(), "previous plan")

    def test_unsupported_workflows_cannot_dispatch_agents(self):
        cli.initialize(self.args, self.run_dir)
        path = self.run_dir / "run.json"
        meta = json.loads(path.read_text())
        del meta["workflow_version"]
        for saved in (meta, dict(meta, workflow_version=2), dict(meta, workflow_version=3), dict(meta, workflow_version=4), dict(meta, workflow_version=5), dict(meta, workflow_version=6), dict(meta, workflow_version=7), dict(meta, workflow_version=8), dict(meta, workflow_version=9), dict(meta, workflow_version=10)):
            path.write_text(json.dumps(saved))
            with patch.object(workflow, "agent") as agent, self.assertRaisesRegex(ValueError, "Unsupported run"):
                workflow.execute(self.run_dir)
            agent.assert_not_called()

    def test_ignored_change_during_verify_stops_dispatch(self):
        cli.initialize(self.args, self.run_dir)
        def changed(workspace, *args, **kwargs):
            (workspace / "generated").write_text("updated")
            return True
        (self.source / ".git/info/exclude").write_text("generated\n")
        (self.source / "generated").write_text("original")
        with patch.object(workflow, "verify", changed), self.assertRaisesRegex(ValueError, "changed the checkout"):
            self.execute("sources", "READY", "built")
        self.assertEqual(self.roles, ["research", "plan", "build"])
        self.assertFalse((self.run_dir / "attempts/1/execute.json").exists())

    def test_offline_canonical_target_reaches_agents(self):
        self.args.check_mode = "read-only"
        self.args.target = "Test lab"
        self.args.project.write_text('target_aliases = {"test lab" = "lab"}\n' + self.args.project.read_text())
        cli.initialize(self.args, self.run_dir)
        meta = json.loads((self.run_dir / "run.json").read_text())
        prompt = prompts.prompt_for("research", self.run_dir, meta, 1, self.run_dir)
        self.assertIn("Offline target context: lab.", prompt)
        self.assertEqual((self.run_dir / "goal.md").read_text().strip(), self.args.goal)

    def test_interrupted_follow_up_keeps_published_result(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.execute("sources", "READY", "draft", "validated", "PASS\nFirst solution")
        with patch.object(workflow, "prompt_multiline", return_value="Revise plan"), \
                patch.object(workflow, "checkpoint", side_effect=OSError("write failed")), \
                self.assertRaisesRegex(OSError, "write failed"):
            self.execute(interactive=True)
        self.assertEqual((self.run_dir.parent / "solution.md").read_text().strip(), "First solution")
        self.assertTrue((self.run_dir.parent / "summary.md").is_file())
        self.assertEqual(self.execute(), 0)
        self.assertNotIn("Revise plan", (self.run_dir / "goal.md").read_text())

    def test_changed_follow_up_does_not_reuse_uncommitted_retry(self):
        self.args.solution_only = True
        self.args.max_revisions = 0
        cli.initialize(self.args, self.run_dir)
        self.execute("sources", "READY", "draft", "UNVERIFIED", "VALIDATION_REQUIRED")
        with patch.object(workflow, "prompt_multiline", return_value="retry"), \
                patch.object(workflow, "checkpoint", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.execute(interactive=True)
        second = self.run_dir / "attempts/2"
        self.assertTrue((second / "retry.json").exists())
        with patch.object(workflow, "prompt_multiline", side_effect=["New evidence", ""]):
            self.assertEqual(self.execute("sources", "READY", "new draft", "validated",
                                          "PASS\nUpdated solution", interactive=True), 0)
        self.assertEqual(attempts.solution_build_dir(second), second)
        self.assertTrue(list((self.run_dir / "attempts/1/history").glob("*/2/retry.json")))

    def test_follow_up_origin_rolls_back_with_checkpoint(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.execute("sources", "BLOCKED")
        state = self.run_dir / "state.sqlite"
        with closing(sqlite3.connect(state)) as db:
            db.execute("""CREATE TRIGGER stop_attempt BEFORE UPDATE OF attempt ON state
                          BEGIN SELECT RAISE(ABORT, 'interrupted checkpoint'); END""")
            with patch.object(workflow, "prompt_multiline", return_value="Revise plan"), \
                    self.assertRaisesRegex(sqlite3.Error, "interrupted checkpoint"):
                self.execute(interactive=True)
            self.assertEqual(db.execute("SELECT attempt FROM origins").fetchall(), [(1,)])
            self.assertEqual(workflow.read_state(state)[:2], ("blocked", 1))
            db.execute("DROP TRIGGER stop_attempt")
        with patch.object(workflow, "prompt_multiline", side_effect=["New evidence", ""]):
            self.assertEqual(self.execute("updated sources", "BLOCKED", interactive=True), 1)
        self.assertEqual(workflow.read_origins(state, 2), {2: "research"})

    def test_follow_up_recovers_after_checkpoint(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        public = self.run_dir.parent / "goal.md"
        original_goal = (self.run_dir / "goal.md").read_bytes()
        self.assertEqual(public.read_bytes(), original_goal)
        self.execute("sources", "READY", "draft", "validated", "PASS\nFirst solution")
        checkpoint = workflow.checkpoint

        def interrupt(*args, **kwargs):
            checkpoint(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(workflow, "prompt_multiline", return_value="Revise plan"), \
                patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute(interactive=True)
        self.assertEqual(public.read_bytes(), original_goal)
        self.assertEqual(self.execute("BLOCKED"), 1)
        self.assertEqual(public.read_bytes(), (self.run_dir / "goal.md").read_bytes())
        public.unlink()
        self.assertEqual(self.execute(), 1)
        self.assertEqual(public.read_bytes(), (self.run_dir / "goal.md").read_bytes())
        self.assertEqual((self.run_dir / "goal.md").read_text().count("Revise plan"), 1)
        self.assertFalse((self.run_dir.parent / "solution.md").exists())
        self.assertIn("Attempt 2", (self.run_dir.parent / "summary.md").read_text())

    def test_reverification_preserves_patch_and_check_history(self):
        self.args.check_mode = "read-only"
        cli.initialize(self.args, self.run_dir)
        with self.assertRaisesRegex(ValueError, "BLOCKED"):
            self.execute("research", "READY", "built", "PASS")
        evidence = self.run_dir / "attempts/1"
        old_patch = (evidence / "patch.diff").read_bytes()
        (self.source / "new.txt").write_text("updated")
        self.assertEqual(self.execute("BLOCKED"), 1)
        archived, = (evidence / "history").glob("*/patch.diff")
        self.assertEqual(archived.read_bytes(), old_patch)
        self.assertIn("new.txt", (evidence / "patch.diff").read_text())
        for name in ("checks", "checks.json", "verified-tree", "verify.json"):
            self.assertTrue((archived.parent / name).exists())

    def test_follow_up_preserves_previous_solution(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "prompt_multiline", side_effect=["Revise plan", ""]):
            self.execute("sources", "READY", "draft", "validated", "PASS\nFirst solution",
                         "BLOCKED", interactive=True)
        self.assertEqual((self.run_dir / "attempts/1/solution.md").read_text().strip(), "First solution")
        self.assertFalse((self.run_dir / "artifacts").is_symlink())
        self.assertTrue((self.run_dir / "attempts/1/artifacts").is_dir())
        self.assertFalse((self.run_dir.parent / "solution.md").exists())

    def test_isolated_solution_checkout_stays_in_staging(self):
        self.args.in_place = False
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("sources", "READY", "draft", "PASS", "PASS\nAdvice"), 0)
        self.assertTrue((self.run_dir / "workspace/.git").is_file())
        self.assertFalse((self.run_dir.parent / "workspace").exists())

    def test_isolated_checks_use_committed_code_and_source_configuration(self):
        self.args.in_place = False
        self.args.check_mode = "read-only"
        code = self.source / "example.py"
        code.write_text("value = 'committed'")
        subprocess.run(["git", "add", "example.py"], cwd=self.source, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                        "commit", "-qm", "add example"], cwd=self.source, check=True)
        code.write_text("value = 'uncommitted'")
        (self.source / "local.txt").write_text("local configuration")
        command = [sys.executable, "-B", "-c", "import example,sys; print(example.value, open(sys.argv[1]).read())",
                   "{source}/local.txt"]
        self.args.project.write_text('required_reading=["example.py"]\n[[checks]]\nname="local"\nargv='
                                     + json.dumps(command))
        cli.initialize(self.args, self.run_dir)
        checkout = self.run_dir.parent / "workspace"
        original = self.fake_agent

        def edit(workspace, directory, stage, prompt, *args, **kwargs):
            if stage == "build":
                self.assertEqual(workspace, checkout)
                self.assertIn(f"Checkout: {checkout}.", prompt)
                (workspace / "result.txt").write_text("isolated edit")
            return original(workspace, directory, stage, prompt, *args, **kwargs)

        with patch.object(self, "fake_agent", edit):
            self.assertEqual(self.execute("sources", "READY", "built", "PASS"), 0)
        self.assertEqual({p.name for p in self.run_dir.parent.iterdir()}, {"goal.md", "staging", "workspace", "patch.diff", "summary.md"})
        self.assertFalse((self.run_dir / "workspace").exists())
        self.assertEqual(Path(runner.git(checkout, "rev-parse", "--show-toplevel").decode().strip()), checkout)
        self.assertEqual((checkout / "example.py").read_text(), "value = 'committed'")
        self.assertEqual(self.execute(), 0)
        self.assertEqual((checkout / "result.txt").read_text(), "isolated edit")
        self.assertFalse((self.source / "result.txt").exists())
        self.assertIn("result.txt", (self.run_dir.parent / "patch.diff").read_text())
        self.assertEqual((self.run_dir.parent / "patch.diff").read_bytes(),
                         (self.run_dir / "attempts/1/patch.diff").read_bytes())
        log = self.run_dir / "attempts/1/checks/local.log"
        self.assertEqual(log.read_text().strip(), "committed local configuration")
        self.assertEqual(code.read_text(), "value = 'uncommitted'")

    def test_stage_retry_keeps_both_goals_unchanged(self):
        cli.initialize(self.args, self.run_dir)
        goals = [self.run_dir / "goal.md", self.run_dir.parent / "goal.md"]
        original = [p.read_bytes() for p in goals]
        with patch.object(workflow, "prompt_multiline", side_effect=[" Retry ", ""]):
            self.assertEqual(self.execute("research", "INVALID", "BLOCKED", interactive=True), 1)
        self.assertEqual(self.roles, ["research", "plan", "plan"])
        self.assertEqual([p.read_bytes() for p in goals], original)

    def test_executor_exception_retained_through_readback(self):
        self.live_run()
        self.answers = iter(["sources", "READY", "built"])

        def fail(*args, **kwargs):
            if args[2] == "execute":
                self.roles.append("execute")
                raise ValueError("dispatch failed password=dummy")
            return self.fake_agent(*args, **kwargs)

        with patch.object(workflow, "agent", fail), self.assertRaises(ValueError):
            workflow.execute(self.run_dir)
        stage, attempt, detail = cli.read_state(self.run_dir / "state.sqlite")
        self.assertEqual((stage, attempt), ("validate", 1))
        self.assertIn("independent readback", detail)
        folder = self.run_dir / "attempts/1"
        self.assertEqual(json.loads((folder / "execute.json").read_text())["outcome"], "UNKNOWN")
        error = folder / "execute-error.json"
        self.assertIn("dispatch failed password=[REDACTED]", error.read_text())
        self.assertIn("dispatch failed", workflow.state_detail(self.run_dir, stage, attempt, detail))
        self.assertEqual(self.execute("UNVERIFIED", "BLOCKED"), 1)
        self.assertEqual(self.roles.count("execute"), 1)
        self.assertEqual(self.roles[-2:], ["validate", "review"])
        self.assertNotIn("dummy", error.read_text())

    def test_summary_error_includes_state_root(self):
        self.run_dir = self.root / "custom state" / "runs" / "run" / "staging"
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "summarize", side_effect=ValueError("summary failed")), \
                patch.object(sys, "stderr", io.StringIO()) as stderr:
            self.assertEqual(self.execute("sources", "BLOCKED"), 1)
        message = stderr.getvalue()
        self.assertIn("buildctl --state-dir", message)
        self.assertIn(str(self.root / "custom state"), message)
        self.assertIn("resume run", message)

    def test_collectors_report_skips_and_failures_without_stopping(self):
        sources = [{"name": "probe", "argv": [sys.executable, "-c", "raise SystemExit(3)"]},
                   {"name": "context", "argv": ["fixture", "{target}"]}]
        with patch.object(sys, "stderr", io.StringIO()) as stderr, redirect_stdout(io.StringIO()) as out:
            result = runner.collect_evidence(self.source, self.source, self.root, sources, attempt=1, offline=True)
        self.assertIn("probe — FAIL (exit 3)", out.getvalue())
        self.assertIn("context — SKIPPED", out.getvalue())
        self.assertEqual(result, "FAIL (0 collected, 1 failed, 1 skipped)")
        index = self.root / "evidence/before/index.json"
        self.assertEqual([r["status"] for r in json.loads(index.read_text())], ["failed", "skipped"])
        for part in ("1 failed", "1 skipped", "probe", "exit 3", "context", "explicit target", str(index)):
            self.assertIn(part, stderr.getvalue())

    def test_cached_collector_failure_is_visible_without_repeating_collection(self):
        self.args.check_mode = "read-only"
        with self.args.project.open("a") as manifest:
            manifest.write('\n[[evidence_sources]]\nname="probe"\nargv=["fixture"]\n')
        cli.initialize(self.args, self.run_dir)
        folder = self.run_dir / "attempts/1/evidence/before"
        folder.mkdir(parents=True)
        index = folder / "index.json"
        index.write_text('[{"name":"probe","status":"failed","exit_code":4}]')
        with patch.object(workflow, "collect_evidence") as collect, patch.object(sys, "stderr", io.StringIO()) as err:
            self.assertEqual(self.execute("sources", "BLOCKED"), 1)
        collect.assert_not_called()
        self.assertIn("exit 4", err.getvalue())
        self.assertIn(str(index), err.getvalue())

    def test_manual_resume_uses_followup_agent_route(self):
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("sources", "BLOCKED"), 1)
        self.feedback_decision = "DEEPER_RESEARCH"
        with patch.object(workflow, "prompt_multiline", side_effect=[
                "Extend the existing plan without changing authentication", ""]):
            self.assertEqual(self.execute("new sources", "BLOCKED", interactive=True), 1)
        following = self.run_dir / "attempts/2"
        marker = routing.record(following, "follow-up")
        self.assertEqual(marker["next_stage"], "research")
        self.assertIn("DEEPER_RESEARCH", (following / "feedback-assessment.md").read_text())
        self.assertEqual(self.roles, ["research", "plan", "research", "plan"])

    def test_manual_resume_rejects_ineligible_agent_route(self):
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("sources", "BLOCKED"), 1)
        self.feedback_decision = "EXECUTION_REQUIRED"
        with patch.object(workflow, "prompt_multiline", return_value="Deploy the revision"):
            with self.assertRaisesRegex(ValueError, "agent report must begin"):
                self.execute(interactive=True)
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("blocked", 1))
        self.assertFalse((self.run_dir / "attempts/2").exists())

    def test_interrupt_at_follow_up_keeps_terminal_checkpoint(self):
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "prompt_multiline", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "BLOCKED", interactive=True)
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("blocked", 1))
        self.assertEqual(self.execute(), 1)
        self.assertEqual(self.roles, ["research", "plan"])

    def test_runner_summary_distinguishes_builder_and_check_counts(self):
        self.args.check_mode = "read-only"
        self.write_manifest(passing=True)
        script = "print('Ran 318 tests in 84.082s\\n\\nOK (skipped=4)')"
        manifest = self.args.project
        manifest.write_text(manifest.read_text().replace('"pass"', json.dumps(script)))
        cli.initialize(self.args, self.run_dir)
        original = self.fake_agent
        seen = {}

        def capture(workspace, directory, stage, prompt, *args, **kwargs):
            seen[stage] = prompt
            return original(workspace, directory, stage, prompt, *args, **kwargs)

        with patch.object(self, "fake_agent", capture):
            self.assertEqual(self.execute("sources", "READY", "157 setup errors in Builder shell", "PASS"), 0)
        self.assertIn("preliminary", seen["build"])
        self.assertIn("Do not add", seen["summary"])
        folder = self.run_dir / "attempts/1"
        verified = json.loads((folder / "summary.json").read_text())["sections"]["Verified"]
        for text in ("Runner Verify", "attempt 1", "Codex", "1/1 manifest check", "318 tests", "314 passed", "4 skipped"):
            self.assertIn(text, verified)
            self.assertIn(text, seen["summary"])
        self.assertNotIn("157", verified)
        self.assertEqual(self.execute(), 0)
        self.assertEqual((self.run_dir.parent / "summary.md").read_text().count("318 tests"), 1)

    def test_sandbox_setup_failure_never_counts_as_check(self):
        error = subprocess.CalledProcessError(71, ["private"], stderr=b"sandbox_apply: denied token=private")
        with patch.object(runner, "run_command", side_effect=error) as command, patch.object(sys, "platform", "darwin"):
            with self.assertRaisesRegex(ValueError, "sandbox preflight.*no manifest checks") as caught:
                runner.verify(self.source, self.source, self.root, [{"name": "unit", "argv": ["never"]}],
                              attempt=3, offline=True)
        self.assertEqual(command.call_count, 1)
        self.assertNotIn("private", str(caught.exception))
        self.assertIn("exit 71", str(caught.exception))
        self.assertFalse((self.root / "checks.json").exists())

    def test_runner_distinguishes_timeout_launch_and_nonzero_exit(self):
        checks = [dict(name=name, argv=["fixture"]) for name in ("launch", "timeout", "exit", "runtime")]
        errors = [FileNotFoundError("fixture"), subprocess.TimeoutExpired(["fixture"], 5),
                  subprocess.CompletedProcess([], 1), OSError("cleanup failed")]
        with patch.object(runner, "run_command", side_effect=errors):
            self.assertFalse(runner.verify(self.source, self.source, self.root, checks, attempt=2))
        results = json.loads((self.root / "checks.json").read_text())
        self.assertEqual([r["status"] for r in results], ["launch_error", "timeout", "nonzero_exit", "runtime_error"])
        self.assertTrue(all(r["attempt"] == 2 for r in results))

    def test_failed_suite_does_not_infer_passes_from_errors(self):
        self.args.check_mode = "read-only"
        script = "print('Ran 10 tests in 0.12s\\n\\nFAILED (failures=1, errors=3, skipped=2)'); raise SystemExit(1)"
        manifest = self.args.project
        manifest.write_text(manifest.read_text().replace('"raise SystemExit(1)"', json.dumps(script)))
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("sources", "READY", "built", "BLOCKED"), 1)
        verified = json.loads((self.run_dir / "attempts/1/summary.json").read_text())["sections"]["Verified"]
        self.assertIn("0/1 manifest check passed", verified)
        self.assertIn("10 tests, 1 failure, 3 errors, 2 skipped", verified)
        self.assertNotIn("4 passed", verified)

    def test_unittest_counts_require_consistent_terminal_footer(self):
        path = self.root / "output.log"
        for status, exit_code in (("OK", 1), ("FAILED (errors=1)", 0), ("OK (skipped=15)", 0),
                                  ("OK\nmore output", 0), ("OK (errors=1)", 0), ("OK (other=1)", 0)):
            with self.subTest(status=status):
                path.write_text(f"Ran 10 tests in 0.12s\n\n{status}\n")
                self.assertIsNone(runner.unittest_footer(path, exit_code))
        path.write_bytes(b"Ran 10 tests in 0.1s\r\n\r\nOK (skipped=2, expected failures=1)\r\n")
        self.assertEqual(runner.unittest_footer(path, 0), {"total": 10, "skipped": 2, "expected failures": 1})

    def test_legacy_verification_has_no_invented_source_attempt(self):
        from buildctl.verification import verification_digest, verification_summary
        (self.root / "verified-tree").write_text("a" * 40)
        (self.root / "verify.json").write_text(json.dumps({"checkout_sha256": "b" * 64, "outcome": "PASS"}))
        checks = self.root / "checks.json"
        checks.write_text('[{"exit_code":0}]')
        digest = verification_digest(self.root)
        self.assertIn("source attempt and launcher unrecorded", verification_summary(self.root, digest))
        self.assertIn("No Runner Verify result", verification_summary(self.root, None))
        checks.write_text('[{"exit_code":0,"attempt":4}]')
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            verification_summary(self.root, digest)

    def test_plan_conflicts_stop_before_builder_and_allow_replanning(self):
        self.args.check_mode = "read-only"
        self.write_manifest(passing=True)
        cli.initialize(self.args, self.run_dir)
        ready = 'READY\n["resource"]'
        for i, mapping in enumerate((None, {}, {"resource": {"via": "validate", "method": "Contact lab"}},
                                     {"resource": {"via": "verify:absent", "method": "Run check"}},
                                     {"resource": {"via": "review", "method": "  "}})):
            with self.subTest(mapping=mapping), self.assertRaisesRegex(ValueError, "verification.*line 3"):
                self.execute(*(["sources"] if i == 0 else []), ready if mapping is None else ready + "\n" + json.dumps(mapping))
            self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("plan", 1))
            self.assertFalse((self.run_dir / "attempts/1/plan.json").exists())
            self.assertNotIn("build", self.roles)
        mapping = {"resource": {"via": "verify:unit", "method": "Run the unit fixture and expect exit zero."}}
        self.assertEqual(self.execute(ready + "\n" + json.dumps(mapping), "built", "PASS"), 0)
        self.assertEqual(json.loads((self.run_dir / "attempts/1/plan.json").read_text())["verification"], mapping)
        self.assertEqual(self.roles.count("research"), 1)

    def test_source_interpreter_checked_before_build_and_on_resume(self):
        self.args.check_mode = "read-only"
        self.write_manifest(passing=True)
        with self.args.project.open("a") as manifest:
            manifest.write('env={RUNTIME="{source_python}"}\n')
        cli.initialize(self.args, self.run_dir)
        with self.assertRaisesRegex(ValueError, "unit.*source virtual environment"):
            self.execute("sources", "READY")
        self.assertEqual(self.roles, ["research", "plan"])
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("build", 1))
        interpreter = self.source / (".venv/Scripts/python.exe" if sys.platform == "win32" else ".venv/bin/python")
        interpreter.parent.mkdir(parents=True)
        interpreter.touch()
        self.assertEqual(self.execute("built", "PASS"), 0)
        self.assertEqual(self.roles, ["research", "plan", "build", "review"])

    def test_phase_two_guidance_respects_mode_and_keeps_environment_private(self):
        with self.args.project.open("a") as manifest:
            manifest.write('env={RUNTIME="{source_python}",DISPLAY_NAME="internal-value"}\n')
        cli.initialize(self.args, self.run_dir)
        meta = workflow.load_run(self.run_dir)
        folder = self.run_dir / "attempts/1"
        for role in ("research", "plan"):
            prompt = prompts.prompt_for(role, self.run_dir, meta, 1, folder)
            self.assertIn("verify:unit", prompt)
            self.assertIn("source interpreter missing", prompt)
            self.assertNotIn("internal-value", prompt)
            self.assertIn("fixture isolation", prompt)
        plan = prompts.prompt_for("plan", self.run_dir, meta, 1, folder)
        self.assertIn("native platform", plan)
        self.assertIn('"validate"', plan)
        meta["solution_only"] = True
        for role in ("research", "plan"):
            prompt = prompts.prompt_for(role, self.run_dir, meta, 1, folder)
            self.assertNotIn("verify:unit", prompt)
            self.assertNotIn("source interpreter missing", prompt)

    def test_live_plan_methods_are_bound_to_the_checkpoint(self):
        self.live_run()
        ready = 'READY\n["resource"]\n'
        duplicate = '{"resource":{"via":"verify:missing","via":"review","method":"Inspect the patch"}}'
        with self.assertRaisesRegex(ValueError, "verification.*line 3"):
            self.execute("sources", ready + duplicate)
        mapping = {"resource": {"via": "validate", "method": "Read back the resource and confirm its ID."}}
        with self.assertRaises(StopIteration):
            self.execute(ready + json.dumps(mapping))
        plan = self.run_dir / "attempts/1/plan.json"
        data = json.loads(plan.read_text())
        self.assertEqual(data["verification"], mapping)
        data["verification"]["resource"]["via"] = "review"
        plan.write_text(json.dumps(data))
        roles = self.roles.copy()
        with self.assertRaisesRegex(ValueError, "Planner evidence"):
            self.execute()
        self.assertEqual(self.roles, roles)

    def check_execution_reservation_interrupt(self, *, committed):
        self.live_run()
        state = self.run_dir / "state.sqlite"
        folder = self.run_dir / "attempts/1"
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, *args, **kwargs):
            if stage == "validate" and kwargs.get("execution"):
                self.assertEqual(routing.record(folder, "execute")["outcome"], "UNKNOWN")
                if committed:
                    checkpoint(path, stage, *args, **kwargs)
                raise KeyboardInterrupt
            return checkpoint(path, stage, *args, **kwargs)

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built")
        self.assertEqual(self.roles, ["research", "plan", "build"])
        self.assertEqual(cli.read_state(state)[:2], ("validate" if committed else "execute", 1))
        reservation = workflow.storage.latest_execution(state, 1)
        if committed:
            self.assertEqual(reservation.outcome, "UNKNOWN")
            readback = 'FAIL\nReconciliation: {"status":"NO_EFFECT","pending":false,"evidence":"No job or change"}'
            self.assertEqual(self.execute(readback, "EXECUTION_REQUIRED", "SUCCEEDED", "PASS", "PASS"), 0)
            self.assertEqual(self.roles[3:], ["validate", "review", "execute", "validate", "review"])
            self.assertEqual(routing.execution(folder), "NO_EFFECT")
            self.assertEqual(routing.record(folder, "execute")["outcome"], "UNKNOWN")
        else:
            self.assertIsNone(reservation)
            self.assertEqual(self.execute("SUCCEEDED", "PASS", "PASS"), 0)
            self.assertEqual(self.roles[3:], ["execute", "validate", "review"])
        self.assertEqual(self.execute(), 0)
        self.assertEqual(self.roles.count("execute"), 1)

    def test_interrupt_before_execution_reservation_commit(self):
        self.check_execution_reservation_interrupt(committed=False)

    def test_interrupt_after_execution_reservation_before_dispatch(self):
        self.check_execution_reservation_interrupt(committed=True)

    def check_execution_result_interrupt(self, *, committed):
        self.live_run()
        state = self.run_dir / "state.sqlite"
        folder = self.run_dir / "attempts/1"
        record_result = workflow.record_execution_result

        def interrupt(path, attempt, outcome):
            self.assertEqual(routing.record(folder, "execute")["outcome"], "SUCCEEDED")
            if committed:
                record_result(path, attempt, outcome)
            raise KeyboardInterrupt

        with patch.object(workflow, "record_execution_result", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "built", "SUCCEEDED")
        self.assertEqual(cli.read_state(state)[:2], ("validate", 1))
        self.assertEqual(workflow.storage.latest_execution(state, 1).outcome, "SUCCEEDED" if committed else "UNKNOWN")
        if committed:
            self.assertEqual(self.execute("PASS", "PASS"), 0)
            self.assertEqual(routing.execution(folder), "SUCCEEDED")
            self.assertFalse((folder / "reconciliation.json").exists())
        else:
            with self.assertRaisesRegex(ValueError, "BLOCKED"):
                self.execute("PASS", "PASS")
            self.assertEqual(routing.execution(folder), "UNKNOWN")
            archived, = (folder / "history").glob("*/execute.json")
            self.assertEqual(json.loads(archived.read_text())["outcome"], "SUCCEEDED")
            self.assertEqual(self.execute("BLOCKED"), 1)
            readback = 'PASS\nReconciliation: {"status":"COMPLETED","pending":false,"evidence":"Job finished and state matches"}'
            with patch.object(workflow, "prompt_multiline", side_effect=["retry execution", ""]):
                self.assertEqual(self.execute(readback, "PASS", interactive=True), 0)
            self.assertEqual(routing.execution(self.run_dir / "attempts/2"), "COMPLETED")
        self.assertEqual(self.execute(), 0)
        self.assertEqual(self.roles[3:5], ["execute", "validate"])
        self.assertEqual(self.roles.count("execute"), 1)

    def test_interrupt_after_executor_report_before_result_commit(self):
        self.check_execution_result_interrupt(committed=False)

    def test_interrupt_after_result_commit_before_validation(self):
        self.check_execution_result_interrupt(committed=True)

    def test_promoted_criterion_keeps_validator_check_through_interruption_and_refutation(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        first = self.run_dir / "attempts/1"
        second = self.run_dir / "attempts/2"
        original = self.fake_agent
        check = "Parse the diagram and compare both endpoint IDs."

        def promote(workspace, directory, stage, prompt, *args, **kwargs):
            report = original(workspace, directory, stage, prompt, *args, **kwargs)
            if stage == "validate":
                report = report.replace('"status": "UNVERIFIED"', '"status": "UNVERIFIED", "retry_check": ' + json.dumps(check))
                (directory / "validate.md").write_text(report)
            if stage == "review":
                report = report.replace('"status": "UNVERIFIED"', '"status": "PASS"')
                (directory / "review.pending.md").write_text(report)
            return report

        checkpoint = workflow.checkpoint

        def interrupt(path, stage, attempt, *args, **kwargs):
            checkpoint(path, stage, attempt, *args, **kwargs)
            if stage == "validate" and attempt == 2:
                raise KeyboardInterrupt

        with patch.object(self, "fake_agent", promote), patch.object(workflow, "checkpoint", interrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "draft", "UNVERIFIED", "VALIDATION_INCOMPLETE\nPremature advice")
        route = routing.record(first, "routing")
        self.assertEqual(route["outcome"], "VALIDATION_REQUIRED")
        self.assertIn("Independently confirm", route["next_action"])
        self.assertIn(check, route["next_action"])
        self.assertEqual(routing.record(second, "retry")["build_attempt"], 1)
        self.assertFalse((self.run_dir.parent / "solution.md").exists())
        with self.assertRaisesRegex(ValueError, "agent report must begin"):
            self.execute("FAIL", "PASS\nPremature approval")
        self.assertEqual(self.execute("BLOCKED"), 1)
        self.assertEqual(self.roles, ["research", "plan", "build", "validate", "review", "validate", "review", "review"])
        self.assertEqual(routing.record(first, "review")["criteria"]["resource"]["status"], "PASS")
        self.assertEqual(routing.record(second, "validate")["outcome"], "FAIL")
        self.assertFalse((self.run_dir.parent / "solution.md").exists())

    def test_invalid_retry_checks_never_become_actionable_evidence(self):
        from buildctl.handoffs import handoff
        (self.root / "plan.json").write_text('{"criteria":["resource"]}')
        for stage, outcome in (("validate", "UNVERIFIED"), ("review", "VALIDATION_REQUIRED")):
            for status, check in (("PASS", "Inspect the record"), ("UNVERIFIED", "  "), ("UNVERIFIED", 1),
                                  ("UNVERIFIED", "TBD"), ("UNVERIFIED", "N/A")):
                with self.subTest(stage=stage, status=status, check=check):
                    item = {"status": status, "evidence": "record absent", "retry_check": check}
                    report = outcome + "\n" + json.dumps({"resource": item})
                    with self.assertRaisesRegex(ValueError, "retry_check"):
                        handoff(stage, report, self.root, self.root, outcome)
                    self.assertFalse((self.root / f"{stage}.json").exists())

    def test_placeholder_readback_cannot_enable_reexecution(self):
        self.live_run()
        with self.assertRaisesRegex(ValueError, "independent target evidence"):
            self.execute("sources", "READY", "built", "UNKNOWN",
                         'FAIL\nReconciliation: {"status":"NO_EFFECT","pending":false,"evidence":"TBD"}')
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("validate", 1))
        self.assertEqual(routing.execution(self.run_dir / "attempts/1"), "UNKNOWN")
        self.assertEqual(self.execute("UNVERIFIED", "BLOCKED"), 1)
        self.assertEqual(self.roles.count("execute"), 1)

    def resume_with_limit(self, flags, *answers):
        self.answers = iter(answers)
        argv = ["buildctl", "--state-dir", str(self.root), "resume", self.run_dir.parent.name,
                "--non-interactive", *flags]
        with patch.object(sys, "argv", argv), patch.object(workflow, "agent", self.fake_agent):
            return cli.main()

    def test_resume_revision_cap_uses_total_and_keeps_automatic_history(self):
        self.run_dir = self.root / "runs/0123456789ab/staging"
        self.args.solution_only = True
        self.args.max_revisions = 0
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("sources", "READY", "draft", "FAIL", "CHANGES_REQUESTED"), 1)
        first = self.run_dir / "attempts/1"
        route = (first / "routing.json").read_bytes()
        goal = (self.run_dir / "goal.md").read_bytes()
        self.assertEqual(self.resume_with_limit([]), 1)
        self.assertEqual(self.resume_with_limit(["--max-revisions", "0"]), 1)
        self.assertEqual(self.resume_with_limit(["--max-revisions", "1"], "fixed", "UNVERIFIED", "VALIDATION_REQUIRED"), 1)
        second = self.run_dir / "attempts/2"
        decision = routing.record(second, "routing")
        self.assertEqual((decision["automatic_revisions"], decision["manual_followups"], decision["max_revisions"]), (1, 0, 1))
        self.assertTrue(decision["budget_exhausted"])
        self.assertEqual(self.resume_with_limit(["--max-revisions", "1"]), 1)
        self.assertEqual(self.resume_with_limit(["--loop-till-cancel"], "PASS", "PASS\nConfirmed"), 0)
        self.assertEqual(self.roles[-5:], ["build", "validate", "review", "validate", "review"])
        self.assertEqual(self.resume_with_limit([]), 0)
        self.assertIsNone(workflow.load_run(self.run_dir)["max_revisions"])
        self.assertEqual((first / "routing.json").read_bytes(), route)
        self.assertEqual((self.run_dir / "goal.md").read_bytes(), goal)
        final = routing.record(self.run_dir / "attempts/3", "routing")
        self.assertIsNone(final["max_revisions"])
        self.assertEqual((final["automatic_revisions"], final["manual_followups"]), (2, 0))

    def test_resume_limit_cannot_authorize_execution_or_override_planner(self):
        self.run_dir = self.root / "runs/0123456789ab/staging"
        self.live_run(limit=0)
        self.assertEqual(self.execute("sources", "READY", "built", "RETRYABLE", "EXECUTION_REQUIRED"), 1)
        self.assertEqual(self.resume_with_limit(["--loop-till-cancel"]), 1)
        self.assertEqual(self.roles.count("execute"), 1)
        self.assertFalse((self.run_dir / "attempts/2").exists())
        self.run_dir = self.root / "runs/0123456789ac/staging"
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("sources", "BLOCKED"), 1)
        self.assertEqual(self.resume_with_limit(["--max-revisions", "10"]), 1)
        self.assertFalse((self.run_dir / "attempts/2").exists())

    def test_resume_limit_validation_and_persistent_active_override(self):
        self.run_dir = self.root / "runs/0123456789ab/staging"
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        for flags in (["--max-revisions", "-1"], ["--max-revisions", "2", "--loop-till-cancel"]):
            with self.subTest(flags=flags), self.assertRaises(SystemExit) as error:
                self.resume_with_limit(flags)
            self.assertEqual(error.exception.code, 2)
        self.assertEqual(self.resume_with_limit(["--max-revisions", "0"], "sources", "READY", "draft",
                                                "FAIL", "CHANGES_REQUESTED"), 1)
        self.assertEqual(workflow.load_run(self.run_dir)["max_revisions"], 0)
        self.assertEqual(self.resume_with_limit(["--max-revisions", "1"], "fixed", "PASS", "PASS\nDone"), 0)

    def test_resume_budget_checkpoint_recovery(self):
        self.args.solution_only = True
        self.args.max_revisions = 0
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("sources", "READY", "draft", "UNVERIFIED", "VALIDATION_REQUIRED"), 1)
        checkpoint = workflow.checkpoint

        def interrupt(*args, **kwargs):
            self.assertEqual(args[1:3], ("validate", 2))
            if committed:
                checkpoint(*args, **kwargs)
            raise KeyboardInterrupt

        original = workflow.load_run(self.run_dir)
        for committed in (False, True):
            with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
                if committed:
                    self.execute()
                else:
                    self.execute(resume_revisions=20, resume_timeout=123)
            self.assertEqual(workflow.load_run(self.run_dir), dict(original, max_revisions=20))
        prompts_seen = []
        original_agent = self.fake_agent

        def capture(workspace, evidence, stage, prompt, *args, **kwargs):
            if stage == "validate":
                prompts_seen.append(prompt)
            return original_agent(workspace, evidence, stage, prompt, *args, **kwargs)

        with patch.object(self, "fake_agent", capture):
            self.assertEqual(self.execute("PASS", "PASS\nDone"), 0)
        self.assertEqual(len(prompts_seen), 1)
        self.assertIn("Use proposed_instructions", prompts_seen[0])
        self.assertNotIn("Read the effective outcome", prompts_seen[0])
        self.assertEqual(self.execute(), 0)
        self.assertEqual(self.roles, ["research", "plan", "build", "validate", "review", "validate", "review"])

    def test_resume_budget_keeps_research_escalation(self):
        self.args.solution_only = True
        self.args.max_revisions = 1
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "UNVERIFIED", "VALIDATION_REQUIRED",
                                      "UNVERIFIED", "VALIDATION_REQUIRED"), 1)
        self.assertEqual(self.execute("new evidence", "READY", "draft", "UNVERIFIED", "VALIDATION_REQUIRED",
                                      resume_revisions=None), 1)
        final = json.loads((self.run_dir / "attempts/3/routing.json").read_text())
        self.assertEqual(final["outcome"], "BLOCKED")
        self.assertFalse(final["budget_exhausted"])
        self.assertEqual(final["research_escalations"], 1)
        self.assertEqual(self.execute(resume_revisions=None), 1)

    def test_resume_limit_replace_failure_preserves_settings(self):
        cli.initialize(self.args, self.run_dir)
        original = (self.run_dir / "run.json").read_bytes()
        with patch.object(Path, "replace", side_effect=OSError("replace failed")):
            with self.assertRaisesRegex(OSError, "replace failed"):
                self.execute(resume_revisions=20)
        self.assertEqual((self.run_dir / "run.json").read_bytes(), original)
        self.assertEqual(self.roles, [])

    def test_diagnosis_follow_up_uses_prior_review_and_research(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        seen = {}

        def agent(workspace, directory, stage, prompt, *args, **kwargs):
            seen[directory.name, stage] = prompt
            return self.fake_agent(workspace, directory, stage, prompt, *args, **kwargs)

        self.answers = iter(["Missing generated section", "READY", "draft", "PASS",
                             "RESEARCH_REQUIRED\nTrace the selected template and compare rendered defaults.",
                             "Template selection confirmed", "READY", "revised", "PASS", "PASS\nDone"])
        with patch.object(workflow, "agent", agent):
            self.assertEqual(workflow.execute(self.run_dir), 0)
        first = self.run_dir / "attempts/1"
        self.assertIn("Trace upstream", seen["1", "research"])
        self.assertIn("causal question", seen["1", "plan"])
        self.assertIn("competing explanation", seen["1", "validate"])
        self.assertIn("investigation brief", seen["1", "review"])
        self.assertIn("Trace the selected template", (first / "review.md").read_text())
        follow = seen["2", "research"]
        self.assertIn(str(first / "review.md"), follow)
        self.assertIn(str(first / "research.md"), follow)
        self.assertIn("Do not repeat", follow)
        self.assertEqual(self.roles.count("research"), 2)

    def followup_case(self, *decisions, limit=2):
        self.args.solution_only = True
        self.args.max_revisions = limit
        self.args.agent_model = ["followup=independent"]
        cli.initialize(self.args, self.run_dir)
        self.followup_answers = iter(
            decision + "\nMissing source comparison\nSee plan.md and research.md" +
            ("" if decision == "GOAL_SATISFIED" else
             "\nNext action: Compare selected templates.\nExpected outcome: The selected input explains the difference."
             "\nSkip the confirmed output comparison.")
            for decision in decisions)
        return ("sources", "READY", "draft", "PASS", "PASS\nApproved recommendation")

    def test_followup_dispatch_matrix(self):
        self.write_manifest(passing=True)
        routes = {
            "GOAL_SATISFIED": ("PASS", "complete"),
            "DEEPER_RESEARCH": ("RESEARCH_REQUIRED", "research"),
            "ALTERNATIVE_APPROACH": ("PLAN_REQUIRED", "plan"),
            "ADDITIONAL_VALIDATION": ("VALIDATION_REQUIRED", "validate"),
            "EXTERNAL_DEPENDENCY": ("BLOCKED", "blocked"),
        }
        for mode, intermediate in (
            ("offline", ()),
            ("live", ("execute", "validate")),
            ("workspace", ("validate",)),
            ("standalone", ("validate",)),
        ):
            self.args.check_mode = "live" if mode == "live" else "read-only"
            self.args.solution_only = mode in {"workspace", "standalone"}
            self.args.workspace = None if mode == "standalone" else self.source
            self.args.in_place = mode != "standalone"
            self.args.target = "lab" if mode == "live" else None
            for decision, (outcome, destination) in routes.items():
                with self.subTest(mode=mode, decision=decision):
                    self.run_dir = self.root / f"{mode}-{decision}" / "staging"
                    cli.initialize(self.args, self.run_dir)
                    self.roles.clear()
                    self.followups.clear()
                    brief = "" if destination == "complete" else (
                        "\nNext action: Compare fixture inputs."
                        "\nExpected outcome: The source of the discrepancy is identified."
                    )
                    self.followup_answers = iter([
                        decision + "\nCompared the result with the goal.\nSee review.md." + brief
                    ])
                    roles = ["research", "plan", "build", *intermediate, "review"]
                    answers = ["sources", "READY", "built"]
                    answers += ["SUCCEEDED" if stage == "execute" else "PASS" for stage in intermediate]
                    answers.append("PASS\nApproved recommendation")
                    first = self.run_dir / "attempts/1"
                    state_path = self.run_dir / "state.sqlite"
                    eligible = mode != "offline" or destination != "validate"
                    if not eligible:
                        with self.assertRaisesRegex(ValueError, "GOAL_SATISFIED"):
                            self.execute(*answers)
                        self.assertEqual(workflow.read_state(state_path)[:2], ("followup", 1))
                        for name in ("followup.md", "followup.json", "routing.json"):
                            self.assertFalse((first / name).exists())
                    elif destination in {"complete", "blocked"}:
                        self.assertEqual(self.execute(*answers), int(destination == "blocked"))
                        self.assertEqual(workflow.read_state(state_path)[:2], (destination, 1))
                        self.assertEqual(routing.record(first, "summary")["status"], destination.upper())
                        if destination == "complete" and self.args.solution_only:
                            self.assertEqual((self.run_dir.parent / "solution.md").read_text().strip(),
                                             "Approved recommendation")
                    else:
                        # Exhaust the scripted responses at the first successor dispatch.
                        with self.assertRaises(StopIteration):
                            self.execute(*answers)
                        roles.append(destination)
                        self.assertEqual(workflow.read_state(state_path)[:2], (destination, 2))
                    self.assertEqual(self.roles, roles)
                    self.assertEqual(len(self.followups), 1)
                    self.assertEqual(routing.record(first, "review")["outcome"], "PASS")
                    self.assertFalse((first / "follow-up.json").exists())
                    if eligible:
                        route = routing.record(first, "routing")
                        self.assertEqual((route["requested"], route["route_request"], route["outcome"]),
                                         ("PASS", outcome, outcome))
                        self.assertEqual(route["followup"], decision)
                        self.assertEqual(route["next_stage"], destination)
                        self.assertEqual(routing.record(first, "followup")["outcome"], decision)
                        if destination == "complete":
                            self.assertIsNone(route["failure"])

    def test_followup_research_preserves_approval_and_budget(self):
        initial = self.followup_case("DEEPER_RESEARCH", "GOAL_SATISFIED", limit=0)
        self.assertEqual(self.execute(*initial), 1)
        first = self.run_dir / "attempts/1"
        self.assertEqual(routing.record(first, "review")["outcome"], "PASS")
        route = routing.record(first, "routing")
        self.assertTrue(route["budget_exhausted"])
        self.assertEqual(route["proposed"], "RESEARCH_REQUIRED")
        self.assertFalse((self.run_dir.parent / "solution.md").exists())
        self.assertEqual(self.execute(*initial, resume_revisions=1), 0)
        self.assertEqual(self.roles.count("research"), 2)
        self.assertEqual(len(self.followups), 2)
        self.assertEqual(workflow.agent_model(workflow.load_run(self.run_dir), "followup"), "independent")
        self.assertEqual(routing.record(self.run_dir / "attempts/2", "routing")["automatic_revisions"], 1)
        self.assertEqual(self.execute(), 0)
        self.assertEqual(len(self.followups), 2)
        (first / "followup.md").write_text("edited")
        with self.assertRaisesRegex(ValueError, "followup"):
            self.execute()

    def test_followup_recovery_rejects_execution_and_changed_approval(self):
        initial = self.followup_case("EXECUTION_REQUIRED", "GOAL_SATISFIED")
        with self.assertRaisesRegex(ValueError, "GOAL_SATISFIED"):
            self.execute(*initial)
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("followup", 1))
        first = self.run_dir / "attempts/1"
        self.assertFalse((first / "followup.md").exists())
        review = first / "review.md"
        saved = review.read_bytes()
        review.write_text("PASS\nchanged")
        with self.assertRaisesRegex(ValueError, "approved Reviewer"):
            self.execute()
        review.write_bytes(saved)
        self.assertEqual(self.execute(), 0)
        self.assertEqual(self.roles.count("review"), 1)
        self.assertEqual((self.run_dir.parent / "solution.md").read_text().strip(), "Approved recommendation")

    def test_followup_replan_validation_and_block(self):
        initial = self.followup_case("ALTERNATIVE_APPROACH", "ADDITIONAL_VALIDATION", "EXTERNAL_DEPENDENCY")
        self.assertEqual(self.execute(*initial, *initial[1:], *initial[-2:]), 1)
        self.assertEqual(self.roles.count("research"), 1)
        self.assertEqual(self.roles.count("plan"), 2)
        self.assertEqual(self.roles.count("build"), 2)
        self.assertEqual(self.roles.count("validate"), 3)
        route = routing.record(self.run_dir / "attempts/3", "routing")
        self.assertEqual(route["outcome"], "BLOCKED")
        self.assertEqual(route["followup"], "EXTERNAL_DEPENDENCY")
        self.assertEqual(self.execute(), 1)
        self.assertEqual(len(self.followups), 3)

    def test_followup_no_progress_stops_even_unlimited(self):
        initial = self.followup_case("DEEPER_RESEARCH", "DEEPER_RESEARCH", limit=None)
        self.assertEqual(self.execute(*initial, *initial), 1)
        route = routing.record(self.run_dir / "attempts/2", "routing")
        self.assertEqual(route["outcome"], "BLOCKED")
        self.assertFalse(route["budget_exhausted"])

    def test_followup_interrupt_after_approval_resumes_only_followup(self):
        initial = self.followup_case("GOAL_SATISFIED")
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, *args, **kwargs):
            checkpoint(path, stage, *args, **kwargs)
            if stage == "followup":
                raise KeyboardInterrupt

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute(*initial)
        self.assertFalse(self.followups)
        self.assertEqual(self.execute(), 0)
        self.assertEqual(len(self.followups), 1)
        self.assertEqual(self.roles.count("review"), 1)

    def test_followup_budget_resume_never_authorizes_new_live_write(self):
        self.live_run(limit=0)
        self.followup_answers = iter(["ALTERNATIVE_APPROACH\nMissing fallback\nSee plan.md"
                                      "\nNext action: Compare fallback inputs.\nExpected outcome: Identify the selected input."])
        self.assertEqual(self.execute("sources", "READY", "built", "SUCCEEDED", "PASS", "PASS"), 1)
        original = self.fake_agent

        def edit(workspace, directory, stage, *args, **kwargs):
            if stage == "build":
                (workspace / "changed").write_text("different implementation")
            return original(workspace, directory, stage, *args, **kwargs)

        with patch.object(self, "fake_agent", edit):
            self.assertEqual(self.execute("READY", "revised", resume_revisions=2), 1)
        self.assertEqual(self.roles.count("execute"), 1)
        self.assertEqual(workflow.read_state(self.run_dir / "state.sqlite"), ("blocked", 2, routing.EXECUTION_HOLD))

    def test_followup_offline_legacy_model_and_ineligible_validation(self):
        self.args.check_mode = "read-only"
        self.write_manifest(passing=True)
        cli.initialize(self.args, self.run_dir)
        metadata = self.run_dir / "run.json"
        saved = json.loads(metadata.read_text())
        del saved["models"]["followup"]
        saved["models"]["reviewer"] = "older-model"
        metadata.write_text(json.dumps(saved))
        self.assertEqual(workflow.agent_model(workflow.load_run(self.run_dir), "followup"), "older-model")
        self.followup_answers = iter(["ADDITIONAL_VALIDATION\nReview missing\nSee plan.md",
                                      "GOAL_SATISFIED\nWork complete\nSee checks.json"])
        with self.assertRaisesRegex(ValueError, "GOAL_SATISFIED"):
            self.execute("sources", "READY", "built", "PASS")
        self.assertNotIn("ADDITIONAL_VALIDATION", self.followups[0])
        self.assertEqual(self.execute(), 0)
        self.assertEqual(self.roles.count("review"), 1)

    def test_followup_skips_incomplete_validation_and_blocked_reviews(self):
        initial = self.followup_case()
        self.assertEqual(self.execute(*initial[:3], "UNVERIFIED", "VALIDATION_INCOMPLETE\nAdvice"), 0)
        with patch.object(workflow, "prompt_multiline", side_effect=["revalidate", ""]):
            self.assertEqual(self.execute("FAIL", "BLOCKED", interactive=True), 1)
        self.assertFalse(self.followups)

    def test_followup_interrupted_before_route_commit_revalidates_brief(self):
        initial = self.followup_case("GOAL_SATISFIED", "GOAL_SATISFIED")
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, *args, **kwargs):
            if stage == "complete":
                raise KeyboardInterrupt
            checkpoint(path, stage, *args, **kwargs)

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute(*initial)
        self.assertFalse((self.run_dir.parent / "solution.md").exists())
        self.assertEqual(self.execute(), 0)
        self.assertEqual(self.roles.count("review"), 1)
        self.assertEqual(len(self.followups), 2)
        self.assertTrue(list((self.run_dir / "attempts/1/history").glob("*/followup.md")))

    def test_followup_interrupted_after_route_commit_publishes_without_dispatch(self):
        initial = self.followup_case("GOAL_SATISFIED")
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, *args, **kwargs):
            checkpoint(path, stage, *args, **kwargs)
            if stage == "complete":
                raise KeyboardInterrupt

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute(*initial)
        state_path = self.run_dir / "state.sqlite"
        self.assertEqual(workflow.read_state(state_path)[:2], ("complete", 1))
        recommendation = self.run_dir.parent / "solution.md"
        self.assertFalse(recommendation.exists())
        self.roles.clear()
        self.followups.clear()
        self.assertEqual(self.execute(), 0)
        self.assertEqual(self.roles, [])
        self.assertEqual(self.followups, [])
        self.assertEqual(recommendation.read_text().strip(), "Approved recommendation")
