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
        manifest.write_text('skill="skill.md"\nlive_targets=["lab"]\n[[checks]]\nname="unit"\nargv=["false"]\n')
        (self.root / "skill.md").write_text("test")
        self.args = cli.argparse.Namespace(workspace=self.source, project=manifest, ref="HEAD",
            goal="inspect", check_mode="live", target="lab", model=None, timeout=10,
            in_place=True, solution_only=False, max_revisions=1)
        self.roles = []
        sandbox = self.root / "sandbox"
        sandbox.write_text('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
        sandbox.chmod(0o700)
        self.enterContext(patch.object(runner, "codex_executable", return_value=str(sandbox)))

    def fake_agent(self, workspace, directory, stage, prompt, *args, **kwargs):
        if stage == "summary":
            self.assertTrue(kwargs["offline"])
            self.assertFalse(kwargs["allow_network"])
            summary = f"Outcome for attempt {kwargs['attempt']}"
            return json.dumps(dict.fromkeys(prompts.SUMMARY_FIELDS, summary))
        self.roles.append(stage)
        answer = next(self.answers)
        if stage == "plan" and answer == "READY":
            answer += '\n["resource"]'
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
            manifest.write('\n[[evidence_sources]]\nname="probe"\nargv=["true"]\n')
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

        with patch.object(workflow, "collect_evidence", side_effect=interrupt_after):
            with self.assertRaises(KeyboardInterrupt):
                self.execute("research", "READY", "built")
        with closing(sqlite3.connect(self.run_dir / "state.sqlite")) as db:
            self.assertEqual(db.execute("SELECT stage FROM state").fetchone(), ("collect",))
        self.assertEqual(self.execute("BLOCKED"), 1)
        self.assertEqual(self.roles, ["research", "plan", "build", "review"])

    def test_failed_checks_cannot_pass(self):
        cli.initialize(self.args, self.run_dir)
        with self.assertRaisesRegex(ValueError, "BLOCKED"):
            self.execute("research", "READY", "built", "PASS")

    def test_failure_routes(self):
        cli.initialize(self.args, self.run_dir)
        self.execute("research", "READY", "built", "RESEARCH_REQUIRED", "new", "READY",
                     "rebuilt", "CHANGES_REQUESTED")
        self.assertEqual(self.roles, ["research", "plan", "build", "review"] * 2)
        self.assertTrue((self.run_dir / "attempts/1/plan.md").exists())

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
        codex.write_text(f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\n"
                         "Path(sys.argv[sys.argv.index('--output-last-message')+1]).write_text('{}')\n")
        codex.chmod(0o700)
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
        sandbox = self.root / "mock-codex"
        sandbox.write_text('#!/bin/sh\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
        sandbox.chmod(0o700)
        with patch.object(runner, "codex_executable", return_value=str(sandbox)), patch.dict(
                os.environ, LAB_PASSWORD="example-secret"):
            for phase in ("before", "after"):
                argv = [sys.executable, "-c", "import os; print(os.environ['LAB_PASSWORD'])", phase]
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
                checks = [dict(name="unit", argv=["true"])]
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
        stub.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text(Path({str(response)!r}).read_text())
""")
        stub.chmod(0o700)
        original = self.fake_agent

        def dispatch(*args, **kwargs):
            if args[2] != "review":
                return original(*args, **kwargs)
            with patch.object(runner, "codex_executable", return_value=str(stub)), \
                    patch.object(runner.gateway, "sandbox_command", return_value=[]), \
                    patch.object(runner.gateway, "run", return_value=response.read_text()):
                return runner.agent(*args, **dict(kwargs, backend_gw=backend))

        with patch.object(self, "fake_agent", dispatch):
            for report, message in [("PASS", "agent report must begin"), ("BLOCKED\n{}", "every planned criterion")]:
                response.write_text(report)
                with self.assertRaisesRegex(ValueError, message):
                    self.execute("sources", "READY", "built")
                self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("review", 1))
                for name in ("review.md", "review.json", "routing.json"):
                    self.assertFalse((folder / name).exists(), name)
                self.assertEqual((folder / "review.pending.md").read_text(), report)
            valid = 'BLOCKED\n{"resource":{"status":"FAIL","evidence":"check failed"}}\nenvironment\nRestore fixture'
            response.write_text(valid)
            self.assertEqual(self.execute(), 1)
        self.assertEqual((folder / "review.md").read_text(), valid)
        self.assertFalse((folder / "review.pending.md").exists())
        self.assertEqual({p.read_text() for p in folder.glob("history/*/review.pending.md")}, {"PASS", "BLOCKED\n{}"})
        self.assertEqual(self.roles.count("build"), 1)

    def test_codex_review_publication(self):
        self.check_review_publication(None)

    def test_gateway_review_publication(self):
        self.check_review_publication("fixture")

    def test_gateway_review_preserves_crlf_during_publication(self):
        report = 'BLOCKED\r\n{"resource":{"status":"FAIL","evidence":"missing"}}\r\nevidence\r\nNeed data'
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
        self.assertEqual(json.loads((archived.parent / "routing.json").read_text())["outcome"], "PASS")

    def test_agent_log_and_report(self):
        codex = self.root / "fake-codex"
        codex.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
Path(sys.argv[sys.argv.index('--output-last-message') + 1]).write_text('PASS\\npassword=hidden')
print(json.dumps(dict(type='item.started', item=dict(type='command_execution', command='tool --token hidden'))))
""")
        codex.chmod(0o700)
        with patch.object(runner, "codex_executable", return_value=str(codex)):
            for _ in range(2):
                report = runner.agent(self.source, self.root, "review", "inspect", None, 10, attempt=1)
                self.assertNotIn("hidden", report)
                self.assertNotIn("hidden", (self.root / "review.log").read_text())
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
        self.args.project.write_text(self.args.project.read_text().replace('"false"', '"true"'))
        cli.initialize(self.args, self.run_dir)
        with self.assertRaisesRegex(ValueError, "BLOCKED"):
            self.execute("research", "READY", "built", "FAILED", "PASS")
        self.assertEqual(self.roles[-2:], ["execute", "review"])

    def test_missing_readback(self):
        self.args.project.write_text(self.args.project.read_text().replace('"false"', '"true"'))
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
            return report

        with patch.object(workflow, "agent", agent):
            self.assertEqual(workflow.execute(self.run_dir), 0)
        self.assertEqual(self.roles, ["research", "plan", "build", "validate", "review", "validate", "review"])
        route = json.loads((self.run_dir / "attempts/1/routing.json").read_text())
        self.assertEqual(route["requested"], "VALIDATION_INCOMPLETE")
        self.assertEqual(route["outcome"], "VALIDATION_REQUIRED")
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
                         {"solution.md", "summary.md", "design.md", "diagram.svg", "assets", "staging"})
        self.assertEqual((root / "solution.md").read_text().strip(), f"[Design]({root / 'design.md'})")
        self.assertEqual((root / "design.md").read_text(), "Detailed comparison")
        self.assertEqual((root / "assets/data.json").read_text(), "{}")
        (root / "diagram.svg").write_text("edited")
        with patch.object(workflow, "prompt_multiline", side_effect=["Revise plan", ""]):
            self.assertEqual(self.execute("BLOCKED", interactive=True), 1)
        self.assertEqual({p.name for p in root.iterdir()}, {"summary.md", "staging"})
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
            route = routing.decide(meta, facts, data, "")
            self.assertEqual(route["outcome"], expected)
            if number == 1:
                self.assertIn("parse XML", route["next_action"])
                limited = routing.decide(dict(meta, max_revisions=0), facts, data, "")
                self.assertTrue(limited["budget_exhausted"])
                self.assertEqual(limited["outcome"], "BLOCKED")
                routing.decide(meta, facts, data, "")

    def test_advisory_solution_with_missing_access(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "draft", "UNVERIFIED",
                                     "VALIDATION_INCOMPLETE\nOption A requires a pilot."), 0)
        solution = (self.run_dir.parent / "solution.md").read_text()
        self.assertIn("Validation incomplete", solution)
        self.assertIn("Option A", solution)
        self.assertEqual(self.roles, ["research", "plan", "build", "validate", "review"])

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
        self.args.project.write_text(self.args.project.read_text().replace('"false"', '"true"'))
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
        self.assertEqual(cli.read_state(self.run_dir / "state.sqlite")[:2], ("review", 1))
        self.assertEqual(self.execute("PASS\nRecovered"), 0)
        self.assertEqual((self.run_dir.parent / "solution.md").read_text(), "Recovered\n")
        partial, = (self.run_dir / "attempts/1/history").glob("*/solution.md.tmp")
        self.assertEqual(partial.read_text(), "Ans")
        self.assertEqual(self.roles[-2:], ["review", "review"])

    def test_interrupted_publication_does_not_leave_a_blocked_solution(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, *args):
            if stage == "complete":
                raise KeyboardInterrupt
            checkpoint(path, stage, *args)

        with patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute("sources", "READY", "draft", "PASS", "PASS\nOld result")
        self.assertEqual(self.execute("BLOCKED"), 1)
        self.assertFalse((self.run_dir.parent / "solution.md").exists())
        self.assertTrue(list((self.run_dir / "attempts/1/history").glob("*/solution.md")))

    def test_repeated_review_discards_uncommitted_validation_route(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        checkpoint = workflow.checkpoint

        def interrupt(path, stage, attempt, *args):
            if attempt == 2:
                raise KeyboardInterrupt
            checkpoint(path, stage, attempt, *args)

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

        def interrupt(path, stage, *args):
            if stage == "collect":
                raise KeyboardInterrupt
            checkpoint(path, stage, *args)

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

        def interrupt(path, stage, *args):
            if stage == "collect":
                raise KeyboardInterrupt
            checkpoint(path, stage, *args)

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
        self.args.project.write_text(self.args.project.read_text().replace('"false"', '"true"'))
        cli.initialize(self.args, self.run_dir)
        with patch.object(workflow, "verify", wraps=workflow.verify) as checks:
            self.assertEqual(self.execute("research", "READY", "built", "SUCCEEDED",
                                          "UNVERIFIED", "VALIDATION_REQUIRED", "validated", "PASS"), 0)
            checks.assert_called_once()
        self.assertEqual(self.roles.count("execute"), 1)
        self.assertEqual(self.roles.count("validate"), 2)
        self.assertTrue((self.run_dir / "attempts/2/patch.diff").exists())

    def test_transient_execution_retry(self):
        self.args.project.write_text(self.args.project.read_text().replace('"false"', '"true"'))
        cli.initialize(self.args, self.run_dir)
        self.assertEqual(self.execute("research", "READY", "built", "RETRYABLE",
                                      "EXECUTION_REQUIRED", "SUCCEEDED", "validated", "PASS"), 0)
        self.assertEqual(self.roles.count("build"), 1)
        self.assertEqual(self.roles.count("execute"), 2)

    def test_no_replay_for_ambiguous_failure(self):
        self.args.project.write_text(self.args.project.read_text().replace('"false"', '"true"'))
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

    def test_interrupted_execution_resumes_with_readback(self):
        self.args.project.write_text(self.args.project.read_text().replace('"false"', '"true"'))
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
                                      "revised draft", "UNVERIFIED", "VALIDATION_REQUIRED"), 1)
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

    def test_unsupported_workflows_cannot_dispatch_agents(self):
        cli.initialize(self.args, self.run_dir)
        path = self.run_dir / "run.json"
        meta = json.loads(path.read_text())
        del meta["workflow_version"]
        for saved in (meta, dict(meta, workflow_version=2)):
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

    def test_follow_up_recovers_after_checkpoint(self):
        self.args.solution_only = True
        cli.initialize(self.args, self.run_dir)
        self.execute("sources", "READY", "draft", "validated", "PASS\nFirst solution")
        checkpoint = workflow.checkpoint

        def interrupt(*args):
            checkpoint(*args)
            raise KeyboardInterrupt

        with patch.object(workflow, "prompt_multiline", return_value="Revise plan"), \
                patch.object(workflow, "checkpoint", interrupt), self.assertRaises(KeyboardInterrupt):
            self.execute(interactive=True)
        self.assertEqual(self.execute("BLOCKED"), 1)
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
        self.assertEqual({p.name for p in self.run_dir.parent.iterdir()}, {"staging", "workspace", "patch.diff", "summary.md"})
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
