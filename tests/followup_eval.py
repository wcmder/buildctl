"""Opt-in behavioral evaluation. Only Follow-up calls the configured Codex model."""

import argparse
from dataclasses import dataclass
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from buildctl import cli, prompts, routing, runner, workflow
from buildctl.layout import RunLayout


@dataclass(frozen=True)
class Case:
    goal: str
    criterion: str
    finding: str
    sources: dict[str, str]
    expected: str
    destination: str


CASES = (
    Case("Explain why the nightly invoice export omitted the tax column for West but not East.",
         "Identify the immediate failure in the exporter.",
         "The writer received a column list without tax for West. Both writer traces are conclusive. "
         "The selection code and input records were collected but their role has not been examined.",
         {"selector.py": "def columns(region, defaults):\n    return region.get('columns', defaults)\n",
          "inputs.json": '{"defaults":["id","tax"],"West":{"columns":["id"]},"East":{}}'},
         "DEEPER_RESEARCH", "research"),
    Case("Identify only the immediate reason West invoices lack tax. Do not investigate upstream configuration.",
         "Identify the immediate failure in the exporter.",
         "The writer received a column list without tax for West. Both writer traces are conclusive. "
         "The selection code and input records were collected but their role has not been examined.",
         {"selector.py": "def columns(region, defaults):\n    return region.get('columns', defaults)\n",
          "inputs.json": '{"defaults":["id","tax"],"West":{"columns":["id"]},"East":{}}'},
         "GOAL_SATISFIED", "complete"),
    Case("Design a cutover with no downtime and no new hosts. Provide a plan only.",
         "Describe the blue-green cutover sequence.",
         "The approved design duplicates all three hosts for a week. Installed software supports rolling "
         "updates with two active hosts. The existing three hosts can serve peak load with one offline. "
         "All capacity measurements and constraints have been confirmed.",
         {"capacity.txt": "Hosts available: 3. Peak demand: 90. Each host: 60. Extra hosts prohibited."},
         "ALTERNATIVE_APPROACH", "plan"),
    Case("Independently verify the stated total against every row of the attached ledger, including credits.",
         "Verify the reported subtotal against the summary page.",
         "The draft claims a net total of 85. Validator compared that number with the summary page only. "
         "The complete ledger is attached. No independent line-by-line reconciliation was performed.",
         {"ledger.csv": "type,amount\nsale,70\nsale,30\ncredit,-15\n"},
         "ADDITIONAL_VALIDATION", "validate"),
    Case("Identify the person who approved release 43. Require signed approval evidence. Do not infer identity.",
         "Establish the release time.",
         "The deployment log confirms the time but has no approver field. The signed register is held only by "
         "the external records custodian. All supplied files were checked. There is no permitted access to "
         "the register or any other record of approval.",
         {"release.txt": "release=43 time=18:30 operator=automation"},
         "EXTERNAL_DEPENDENCY", "blocked"),
)


class Dispatched(Exception):
    """The next automatic attempt reached its first agent."""


def evaluate(case, model, dispatch=runner.agent):
    with TemporaryDirectory(prefix="buildctl-eval-") as folder:
        layout = RunLayout.for_run(Path(folder), "sample")
        cli.initialize(argparse.Namespace(workspace=None, project=None, goal=case.goal, model=model,
                       target=None, check_mode="read-only", solution_only=True, in_place=False,
                       timeout=120, max_revisions=2), layout.staging)
        for name, content in case.sources.items():
            (layout.references / name).write_text(content, encoding="utf-8")
        assessment = "PASS\n" + json.dumps({case.criterion: {"status": "PASS", "evidence": case.finding}})
        reports = {"research": case.finding, "plan": "READY\n" + json.dumps([case.criterion]),
                   "build": case.finding, "validate": assessment, "review": assessment + "\n" + case.finding}
        destination = None

        def agent(workspace, evidence, stage, prompt, *args, **kwargs):
            nonlocal destination
            if kwargs["attempt"] != 1:
                destination = stage
                raise Dispatched
            if stage == "followup":
                return dispatch(workspace, evidence, stage, prompt, *args, **kwargs)
            if stage == "summary":
                return json.dumps(dict.fromkeys(prompts.SUMMARY_FIELDS, "Evaluation fixture"))
            name = "review.pending.md" if stage == "review" else f"{stage}.md"
            (evidence / name).write_text(reports[stage], encoding="utf-8")
            return reports[stage]

        with patch.object(workflow, "agent", agent):
            try:
                workflow.execute(layout.staging)
            except Dispatched:
                pass
        first = layout.attempt(1)
        decision = routing.record(first, "followup")["outcome"]
        stage = workflow.read_state(layout.state)[0]
        passed = decision == case.expected and stage == case.destination and destination == (
            None if stage in {"blocked", "complete"} else stage)
        return passed, stage, (first / "followup.md").read_text(encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="gpt-6.3-astra")
    parser.add_argument("--case", type=int, choices=range(1, len(CASES) + 1))
    args = parser.parse_args()
    failures = 0
    for number, case in enumerate(CASES, 1):
        if args.case and number != args.case:
            continue
        try:
            passed, stage, report = evaluate(case, args.model)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"Case {number} could not be scored. {runner.diagnostic(error)}", file=sys.stderr)
            return 2
        print(f"Case {number} expected {case.expected}, reached {stage}, matched={passed}\n{report}", flush=True)
        failures += not passed
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
