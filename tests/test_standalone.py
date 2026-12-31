from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import tomllib
from unittest.mock import patch

from buildctl import cli, runner
from codex_fixture import run_codex_fixture


class Standalone(unittest.TestCase):
    def test_version(self):
        from buildctl.workflow import WORKFLOW_VERSION

        root = Path(__file__).resolve().parents[1]
        release = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
        result = subprocess.run([sys.executable, "-m", "buildctl.cli", "--version"],
                                cwd=root, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, f"buildctl {release} (workflow format {WORKFLOW_VERSION})\n")
        self.assertEqual(result.stderr, "")

    def test_source_version_without_installation(self):
        from unittest.mock import patch
        from buildctl import cli

        root = Path(__file__).resolve().parents[1]
        release = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
        with patch.object(cli, "version", side_effect=AssertionError("unexpected metadata lookup")):
            self.assertEqual(cli.cli_version(), release)

    def test_source_release_wins_over_unrelated_install(self):
        from unittest.mock import patch
        from buildctl import cli

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "pyproject.toml").write_text('[project]\nname="buildctl"\nversion="0.2.0"\n')
            with patch.object(cli, "__file__", str(root / "buildctl/cli.py")), \
                    patch.object(cli, "version", return_value="0.1.0"):
                self.assertEqual(cli.cli_version(), "0.2.0")

    def test_packaged_release_ignores_unrelated_manifest(self):
        from unittest.mock import patch
        from buildctl import cli

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.object(cli, "__file__", str(root / "buildctl/cli.py")), \
                    patch.object(cli, "version", return_value="0.1.0"):
                self.assertEqual(cli.cli_version(), "0.1.0")
                (root / "pyproject.toml").write_text('[project]\nname="other"\nversion="9.9.9"\n')
                self.assertEqual(cli.cli_version(), "0.1.0")

    def test_without_git(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            codex = root / "codex"
            codex.write_text(r'''
import sys
from pathlib import Path
prompt = sys.stdin.read()
stage = prompt.splitlines()[0].split()[-1]
if "ciscosdwan-" in str(Path.cwd()):
    import os, json
    role = {"research":"researcher", "plan":"planner", "build":"builder", "validate":"validator", "review":"reviewer"}.get(stage, stage)
    expected = json.loads(os.environ["TEST_PROJECT_MODELS"])[role]
    assert sys.argv[sys.argv.index("--model")+1] == expected
assert "--skip-git-repo-check" in sys.argv
assert "sandbox_workspace_write.network_access=false" in sys.argv
web = "offline case" not in prompt and stage in ("research", "validate")
assert ('web_search="live"' if web else 'web_search="disabled"') in sys.argv
if "offline case" in prompt and stage != "summarizer":
    assert "sample guidance" in prompt
result = 'PASS\n{"options":{"status":"PASS","evidence":"fixture"}}\nRecommendation'
Path(sys.argv[sys.argv.index("--output-last-message")+1]).write_text(
    {"followup":"GOAL_SATISFIED\nGoal covered\nreview.md","summarizer":__import__("json").dumps(dict.fromkeys("Completed Verified Outstanding Reason Impact Recommendation Deliverables".split(), "Research summary")),"research":"sources","plan":'READY\n["options"]'}.get(stage,result))
''', encoding="utf-8")
            (root / "skill.md").write_text("sample guidance")
            (root / "context.toml").write_text('name="advisory"\nrequired_reading=["missing"]\n[[evidence_sources]]\nname="never"\nargv=["false"]')
            for flags in (["--solution-only"], ["--research-only", "--name", "ciscosdwan"],
                          ["--solution-only", "--read-only-check", "--skill", str(root / "skill.md"),
                           "--project", str(root / "context.toml")]):
                goal = "offline case" if "--read-only-check" in flags else "compare options"
                argv = ["buildctl", "--state-dir", temp, "run", *flags, "--non-interactive", "--goal", goal]
                models = tomllib.loads(Path("projects/ciscosdwan.toml").read_text())["models"]
                output = io.StringIO()
                with patch.object(sys, "argv", argv), redirect_stdout(output), \
                        patch.dict(os.environ, PATH=temp, TEST_PROJECT_MODELS=json.dumps(models)), \
                        patch.object(runner, "codex_executable", return_value=str(codex)), \
                        patch.object(runner, "run_command", side_effect=run_codex_fixture), \
                        patch.object(runner.windows_runtime, "check_agent_sandbox"):
                    self.assertEqual(cli.main(), 0, output.getvalue())
                run = root / Path(output.getvalue().split("complete: ")[-1].strip()).parent
                self.assertIn(f"Final files: runs/{run.name}/", output.getvalue())
                self.assertEqual({p.name for p in run.iterdir()}, {"goal.md", "staging", "solution.md", "summary.md"})
                self.assertEqual((run / "solution.md").read_text().strip(), "Recommendation")
                self.assertIn("## Verified", (run / "summary.md").read_text())
                self.assertTrue(json.loads((run / "staging/run.json").read_text())["standalone"])
                self.assertFalse((run / "staging/workspace/.git").exists())
                if "--project" in flags:
                    self.assertRegex(run.name, r"^advisory-[0-9a-f]{12}$")
                elif "--name" not in flags:
                    self.assertRegex(run.name, r"^[0-9a-f]{12}$")
                if "--name" in flags:
                    self.assertRegex(run.name, r"^ciscosdwan-[0-9a-f]{12}$")
                    self.assertEqual(json.loads((run / "staging/run.json").read_text())["project"]["name"], "ciscosdwan")
                    for command in ("status", "resume"):
                        subprocess.run([sys.executable, "-m", "buildctl.cli", "--state-dir", temp,
                                        command, run.name], check=True, capture_output=True)

    def test_named_manifest_priority(self):
        from buildctl.cli import infer_project
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch("pathlib.Path.is_file", lambda path: (root / path).exists()):
                (root / "projects").mkdir()
                named = Path("projects/pilot.toml")
                folder = Path("projects/branch.toml")
                self.assertIsNone(infer_project(None, "pilot"))
                (root / named).touch()
                self.assertEqual(infer_project(None, "pilot"), named)
                self.assertEqual(infer_project("branch", "pilot"), named)
                (root / folder).touch()
                self.assertEqual(infer_project("branch", "pilot"), folder)

    def test_model_priority(self):
        from buildctl.cli import resolve_models
        models = resolve_models({"models": {"planner": "project"}}, "global", ["reviewer=custom"])
        self.assertEqual(models["planner"], "global")
        self.assertEqual(models["reviewer"], "custom")
        with self.assertRaises(ValueError):
            resolve_models({"models": {"verify": "invalid"}})

    def test_interactive_check_mode_and_target_precede_goal(self):
        from buildctl import cli
        from unittest.mock import patch

        cases = (
            (["--workspace", "."], ["1", ""], ["check mode", "target", "goal"]),
            (["--solution-only", "--workspace", "."], ["2", "lab"], ["check mode", "target", "goal"]),
            (["--solution-only"], ["1"], ["check mode", "goal"]),
            (["--solution-only", "--live-check"], [], ["goal"]),
            (["--research-only"], [], ["goal"]),
        )
        for flags, inputs, expected in cases:
            argv = ["buildctl", "run", "--interactive", *flags]
            if "--workspace" in flags:
                argv.extend(["--isolated", "--project", "projects/versa.toml"])
            order = []
            answers = iter(inputs)

            def input_value(prompt):
                order.append("check mode" if prompt.startswith("Check mode") else "target")
                return next(answers)

            def goal_value(prompt):
                order.append("goal")
                return "inspect"

            with self.subTest(flags=flags), patch.object(sys, "argv", argv), \
                    patch("builtins.input", side_effect=input_value), \
                    patch.object(cli, "prompt_multiline", side_effect=goal_value), \
                    patch.object(cli, "initialize"), patch.object(cli, "execute", return_value=0):
                self.assertEqual(cli.main(), 0)
                self.assertEqual(order, expected)

    def test_interactive_solution_mode_selection(self):
        from buildctl import cli
        from unittest.mock import patch

        cases = [
            (["--solution-only"], ["1"], "read-only"),
            (["--solution-only"], [""], "live"),
            (["--solution-only"], ["2"], "live"),
            (["--solution-only", "--live-check"], [], "live"),
            (["--solution-only", "--workspace", "."], ["2", "lab"], "live"),
            (["--solution-only", "--read-only-check"], [], "read-only"),
            (["--research-only"], [], "live"),
        ]
        for flags, answers, mode in cases:
            argv = ["buildctl", "run", "--interactive", "--goal", "inspect", "--name", "awsvpngw", *flags]
            with self.subTest(flags=flags, mode=mode), patch.object(sys, "argv", argv), \
                    patch("builtins.input", side_effect=answers) as prompt, \
                    patch.object(cli, "initialize") as initialize, patch.object(cli, "execute", return_value=0):
                self.assertEqual(cli.main(), 0)
                args = initialize.call_args.args[0]
                self.assertEqual(args.check_mode, mode)
                self.assertEqual(prompt.call_count, len(answers))
                if answers:
                    scope = "web + target" if "--workspace" in flags else "web only"
                    self.assertIn(scope, prompt.call_args_list[0].args[0])
                if "lab" in answers:
                    self.assertEqual(args.workspace, ".")
                    self.assertEqual(args.target, "lab")
                    self.assertFalse(args.in_place)
                else:
                    self.assertIsNone(args.workspace)
                    self.assertIsNone(args.target)
