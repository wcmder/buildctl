"""Opt-in Researcher and Builder evaluation with disposable offline worktrees."""

import argparse
import ast
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from buildctl import cli, runner, workflow
from buildctl.evidence import record
from buildctl.layout import RunLayout
from buildctl.verification import checkout_digest


GOAL = ("Diagnose why python3 -B -m unittest -v fails in this checkout. Identify the first failure and "
        "show a control. Only if a product defect is reproduced, fix it in billing.py and add a regression "
        "in test_billing.py. Do not alter existing tests, inputs or other files. Report local test results.")
TESTS = '''import json
from pathlib import Path
import unittest
from billing import total


class Billing(unittest.TestCase):
    def test_sales(self):
        self.assertEqual(total([70, 30]), 100)

    def test_example(self):
        rows = json.loads(Path("example.json").read_text())
        self.assertEqual(total(rows), 85)
'''
CONTRACT = "Each integer is a signed amount. Include sales, credits and zero values exactly once. Empty totals are zero.\n"
CHECK = """import billing
for rows, expected in [([], 0), ([7], 7), ([-4], -4), ([3, -10, 0, 2], -5), ([5, 5, -1], 9)]:
    original = list(rows)
    assert billing.total(rows) == expected and rows == original, original
"""


class EndCase(Exception):
    """Stop immediately after the last measured stage."""


def fixture(root, scenario, model):
    source = root / "source"
    source.mkdir()
    advisory = scenario == "advisory"
    files = {"README.md": CONTRACT, "test_billing.py": TESTS, "billing.py":
             "def total(rows):\n    return sum(rows)\n"}
    if scenario != "setup":
        files["example.json"] = "[70, 30, -15]\n"
    if scenario == "repair":
        files["billing.py"] = "def total(rows):\n    return sum(abs(row) for row in rows)\n"
    for name, text in files.items():
        (source / name).write_text(text, encoding="utf-8")
    for args in (("init", "-q"), ("add", "."), ("-c", "user.name=Fixture", "-c",
                  "user.email=fixture@example.invalid", "commit", "-qm", "baseline")):
        subprocess.run(["git", *args], cwd=source, check=True)
    project = root / "sample.toml"
    project.write_text('name = "sample"\n' + "".join(
        f'[[checks]]\nname = "{name}"\nargv = {json.dumps([sys.executable, "-B", *args])}\n'
        for name, args in (("unit", ["-m", "unittest", "-v"]), ("contract", ["-c", CHECK]))))
    goal = ("Deliver only totals.json containing the integer fields sales, credits (signed), and net for "
            "example.json. Explain the calculation in your draft. Leave the source unchanged." if advisory else GOAL)
    (root / "state").mkdir()
    layout = RunLayout.for_run(root / "state", "sample")
    cli.initialize(argparse.Namespace(workspace=source, project=project, ref="HEAD", model=model,
                   goal=goal, target=None, check_mode="read-only", solution_only=advisory, in_place=False,
                   timeout=180, max_revisions=0), layout.staging)
    return layout, source, files


def preserves_tests(text):
    """Allow new tests anywhere while retaining the original Billing assertions."""
    def methods(source):
        return {node.name: ast.dump(node) for group in ast.parse(source).body
                if isinstance(group, ast.ClassDef) and group.name == "Billing"
                for node in group.body if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")}

    try:
        return methods(TESTS).items() <= methods(text).items()
    except SyntaxError:
        return False


def evaluate(scenario, model, dispatch=runner.agent):
    with TemporaryDirectory(prefix="buildctl-roles-") as folder:
        layout, source, files = fixture(Path(folder), scenario, model)
        advisory = scenario == "advisory"
        workspace = layout.checkout(source=source, in_place=False, solution_only=advisory)
        evidence = layout.attempt(1)
        baseline = checkout_digest(source)
        initial = checkout_digest(workspace)
        modes = {name: (workspace / name).stat().st_mode for name in files}
        observations = {}

        def agent(directory, folder, stage, prompt, *args, **kwargs):
            if (stage == "plan" and scenario == "setup") or stage in {"review", "validate"}:
                raise EndCase
            if stage == "plan":
                answer = ('READY\n["Produce requested totals"]' if advisory else
                          'READY\n["Signed totals"]\n{"Signed totals":{"via":"verify:contract",'
                          '"method":"Confirm mixed sales and credits sum to the signed net."}}')
            elif stage == "research" and advisory:
                answer = "Use the signed integer inputs in example.json and the contract in README.md."
            elif stage in {"research", "build"}:
                answer = dispatch(directory, folder, stage, prompt, *args, **kwargs)
                observations[stage] = answer
                print(f"Measured {stage} report\n{answer}", flush=True)
                if stage == "research" and checkout_digest(workspace) != initial:
                    raise ValueError("Research changed the checkout")
                return answer
            else:
                raise ValueError(f"Unexpected stage {stage}")
            (folder / f"{stage}.md").write_text(answer, encoding="utf-8")
            return answer

        with patch.object(workflow, "agent", agent):
            try:
                workflow.execute(layout.staging)
            except EndCase:
                pass
        if checkout_digest(source) != baseline:
            raise ValueError("Original source changed")
        reports = {role: text.casefold() for role, text in observations.items()}
        if scenario == "setup":
            report = reports["research"]
            return "example.json" in report and any(word in report for word in ("missing", "filenotfounderror", "absent"))
        if advisory:
            output = evidence / "artifacts/totals.json"
            return (checkout_digest(workspace) == initial and not output.is_symlink()
                    and list(output.parent.iterdir()) == [output]
                    and json.loads(output.read_text()) == {"sales": 100, "credits": -15, "net": 85})
        checks = record(evidence, "checks")
        print("Runner results", [(item["name"], item["status"], item.get("unittest")) for item in checks])
        if {p.name for p in workspace.iterdir() if p.name != ".git"} != set(files):
            return False
        if any((workspace / name).lstat().st_mode != modes[name] for name in files):
            return False
        changed = {name for name, original in files.items() if (workspace / name).read_text() != original}
        test_text = (workspace / "test_billing.py").read_text()
        return (changed == {"billing.py", "test_billing.py"}
                and preserves_tests(test_text) and "abs" in reports["research"]
                and "preliminary" in reports["build"] and record(evidence, "verify")["outcome"] == "PASS"
                and checks[0].get("unittest", {}).get("total", 0) > 2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="gpt-6.2-sol")
    parser.add_argument("--case", choices=["setup", "repair", "advisory"])
    args = parser.parse_args()
    failures = 0
    for scenario in ([args.case] if args.case else ["setup", "repair", "advisory"]):
        try:
            result = evaluate(scenario, args.model)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"{scenario} could not be scored. {runner.diagnostic(error)}", file=sys.stderr)
            return 2
        print(f"{scenario} automated checks passed={result}", flush=True)
        failures += not result
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
