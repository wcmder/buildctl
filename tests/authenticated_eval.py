"""Run a synthetic advisory workflow with the configured backend and verify terminal resume."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import mkdtemp
from unittest.mock import patch

from buildctl import cli, workflow
from buildctl.evidence import record
from buildctl.layout import RunLayout
from buildctl.storage import read_checkpoint


GOAL = ("Using only these synthetic counts, report net units for each depot. North received 18 and shipped 7. "
        "South received 12 and shipped 15. Net means received minus shipped. Deliver exactly one data file, "
        "net.json, with keys North and South and integer values. Include the two calculations in the "
        "recommendation. No other deliverables or external checks are needed.")
EXPECTED = {"North": 11, "South": -3}


def invoke(root, *args):
    with patch.object(sys, "argv", ["buildctl", "--state-dir", str(root), *args]):
        if cli.main() != 0:
            raise ValueError(f"{args[0]} did not succeed. Inspect the retained run in {root}")


def check_output(layout, attempt):
    """Require the signed answers, full completion and a reusable summary."""
    folder = layout.attempt(attempt)
    def unique_keys(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("Duplicate depot key")
        return dict(pairs)

    names = {path.name for path in layout.root.iterdir()}
    if names != {"goal.md", "net.json", "solution.md", "summary.md", "staging"}:
        raise ValueError("Expected exactly one published depot data file")
    totals = json.loads((layout.root / "net.json").read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
    if totals != EXPECTED or any(type(n) is not int for n in totals.values()):
        raise ValueError("Unexpected depot totals or value types")
    if not layout.solution.read_text(encoding="utf-8").strip() or not layout.summary.read_text(encoding="utf-8").strip():
        raise ValueError("Missing published recommendation or summary")
    for name, verdict in (("validate", "PASS"), ("review", "PASS"), ("followup", "GOAL_SATISFIED"),
                          ("routing", "PASS"), ("summary", "complete")):
        if record(folder, name).get("outcome") != verdict:
            raise ValueError(f"Expected {name} outcome {verdict}")
    summary = record(folder, "summary")
    if (summary.get("attempt") != attempt or summary.get("status") != "COMPLETE"
            or not workflow.valid_summary(summary.get("sections"))):
        raise ValueError("Incomplete or stale summary")


def snapshot(layout):
    paths = [layout.root / "net.json", layout.solution, layout.summary, layout.metadata]
    paths.extend(p for p in layout.attempts.rglob("*") if p.is_file())
    return {p.relative_to(layout.root): sha256(p.read_bytes()).digest() for p in paths}


def verify(layout):
    state = read_checkpoint(layout.state)
    if state.stage != "complete" or layout.goal.read_text(encoding="utf-8").strip() != GOAL:
        raise ValueError("Expected a completed synthetic depot run")
    invoke(layout.state_dir, "status", layout.run_id)
    check_output(layout, state.attempt)
    before = snapshot(layout)
    # A cache miss during verification must never spend another model call.
    with patch.object(workflow, "agent", side_effect=AssertionError("Unexpected dispatch on terminal resume")):
        invoke(layout.state_dir, "resume", layout.run_id, "--non-interactive")
    if read_checkpoint(layout.state) != state or snapshot(layout) != before:
        raise ValueError("Terminal resume changed the checkpoint, evidence or published output")
    print("Verified signed totals, approval, goal satisfaction, publication and stable terminal resume.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model")
    parser.add_argument("--backend-gw")
    parser.add_argument("--check", type=Path, help="verify a completed synthetic run directory without starting a run")
    args = parser.parse_args()
    if args.check:
        if args.model or args.backend_gw:
            parser.error("--check uses the saved backend and model")
        layout = RunLayout(args.check.resolve() / "staging")
    else:
        root = Path(mkdtemp(prefix="buildctl-auth-")).resolve()
        print(f"Retaining evaluation state in {root}", flush=True)
        flags = ["--backend-gw", args.backend_gw] if args.backend_gw else []
        if args.model:
            flags.extend(["--model", args.model])
        invoke(root, "run", "--solution-only", "--read-only-check", "--non-interactive",
               "--max-revisions", "1", "--timeout", "4", *flags, "--goal", GOAL)
        run, = (root / "runs").iterdir()
        layout = RunLayout(run / "staging")
    verify(layout)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as error:
        raise SystemExit(str(error)) from None
