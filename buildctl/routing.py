"""Workflow decisions from saved evidence, independent of agent execution."""

import hashlib
import json
import re

from .layout import RunLayout
from .evidence import ReviewEvidence, execution, record
from .handoffs import report_lines, save, unresolved
from .verification import matches_verification


DIRECT_RETRIES = {"VALIDATION_REQUIRED": "validate", "EXECUTION_REQUIRED": "execute"}
REVISIONS = {**DIRECT_RETRIES, "CHANGES_REQUESTED": "build", "PLAN_REQUIRED": "plan",
             "RESEARCH_REQUIRED": "research"}


def direct_routes(meta, facts):
    if meta["solution_only"]:
        return ("VALIDATION_REQUIRED",) if facts.validation else ()
    if meta["check_mode"] != "live" or facts.checks_failed:
        return ()
    outcome = facts.execution
    if outcome in {"RETRYABLE", "NO_EFFECT"}:
        return ("EXECUTION_REQUIRED",)
    if outcome in {"SUCCEEDED", "COMPLETED"}:
        return ("VALIDATION_REQUIRED",)
    return ()


def allowed_verdicts(meta, facts):
    solution = meta["solution_only"]
    live = not solution and meta["check_mode"] == "live"
    if live and facts.uncertain:
        return ["BLOCKED"]
    if live and facts.execution == "NO_EFFECT":
        return ["BLOCKED", *direct_routes(meta, facts)]
    allowed = ["BLOCKED", "PLAN_REQUIRED", "RESEARCH_REQUIRED", "CHANGES_REQUESTED"]
    allowed.extend(direct_routes(meta, facts))
    validation = facts.validation.get("outcome")
    if solution and validation in {"PASS", "UNVERIFIED"}:
        allowed.append("VALIDATION_INCOMPLETE")
    passed = solution or not facts.checks_failed
    if live:
        passed = passed and facts.execution in {"SUCCEEDED", "COMPLETED"}
    if passed and (not (solution or live) or validation == "PASS"):
        allowed.append("PASS")
    return allowed


def follow_up(meta, previous, feedback):
    """Only an explicit, eligible retry may route straight to Executor."""
    facts = ReviewEvidence(previous)
    if facts.uncertain:
        return "validate"
    text = " ".join(feedback.casefold().split()).rstrip(".!").removeprefix("please ")
    # Avoid interpreting a negated instruction as an affirmative routing keyword.
    if re.search(r"\b(do not|don['’]t|never|no|avoid|skip|without)\b", text):
        return "plan"
    if re.search(r"https?://|\b(new evidence|new sources?|new logs?|research|investigate|documentation)\b", text):
        return "research"
    if re.search(r"\b(plan|replan|requirements?|scope|architecture|design|criteria|instead)\b", text):
        return "plan"
    routes = direct_routes(meta, facts)
    prior = record(previous, "routing")
    pending = prior.get("proposed") if prior.get("budget_exhausted") else None
    if text == "retry" and pending == "RESEARCH_REQUIRED":
        return "research"
    if text in {"retry execution", "retry execute", "retry deployment"} and "EXECUTION_REQUIRED" in routes:
        if pending == "EXECUTION_REQUIRED":
            return "execute"
    if "VALIDATION_REQUIRED" in routes and (
        re.match(r"^(revalidate|validate|verify|recheck|retry validation|check again)\b", text)
        or (text == "retry" and pending == "VALIDATION_REQUIRED")
    ):
        return "validate"
    has_build = (previous / "build.json").is_file() or record(previous, "retry").get("build_attempt")
    if has_build and re.match(r"^(fix|repair|correct|rebuild)\b", text):
        return "build"
    return "plan"


def after_plan(meta, evidence, workspace, snapshot_tree):
    """Reuse only a successful live readback path with unchanged criteria."""
    if meta["solution_only"] or meta["check_mode"] != "live" or (evidence / "follow-up.json").exists():
        return "build"
    layout = RunLayout.from_attempt(evidence)
    previous = layout.attempt(int(evidence.name) - 1)
    route = record(previous, "routing")
    if (route.get("requested") != "VALIDATION_REQUIRED" or route.get("outcome") != "RESEARCH_REQUIRED"
            or execution(previous) not in {"SUCCEEDED", "COMPLETED"}):
        return "build"
    if not matches_verification(workspace, previous, snapshot_tree()):
        raise ValueError("Checkout changed during readback escalation. Restore the verified files before resuming.")
    old = record(previous, "plan").get("criteria")
    current = record(layout.staging, "plan").get("criteria")
    return "validate" if old and old == current else "build"


def after_verify(meta, evidence, passed):
    """After fresh verification, reuse only the latest matching successful operation."""
    if not passed or meta["check_mode"] != "live":
        return "review", None
    layout = RunLayout.from_attempt(evidence)
    current = record(evidence, "verify")
    for number in range(int(evidence.name) - 1, 0, -1):
        previous = layout.attempt(number)
        if not (previous / "execute.json").exists():
            continue
        if execution(previous) not in {"SUCCEEDED", "COMPLETED"}:
            return "execute", None
        if (current != record(previous, "verify") or current.get("outcome") != "PASS"
                or (previous / "verified-tree").read_bytes() != (evidence / "verified-tree").read_bytes()):
            return "execute", None
        return "validate", previous
    return "execute", None


def progress_key(data, facts):
    # A proposed next check is not a new observation.
    observations = {
        name: {key: value for key, value in item.items() if key != "retry_check"}
        for name, item in facts.validation.get("criteria", data["criteria"]).items()
    }
    state = [observations, facts.checkout, facts.execution]
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def analyze_history(facts, data, key, gap):
    """Count all attempts, comparing only reviews since the last manual follow-up."""
    requested = data["outcome"]
    targeted = requested in DIRECT_RETRIES
    attempt = int(facts.directory.name)
    manual = retries = escalations = repeats = 0
    compare = requested in REVISIONS
    outcome = requested
    reason = ("Reviewer selected this action based on the recorded criterion evidence."
              if compare else data.get("retry_limitation", "Reviewer issued a terminal verdict."))
    for number, prior, follow_up, retry in facts.history():
        manual += follow_up
        retries += retry
        escalations += prior.get("outcome") == "RESEARCH_REQUIRED" and prior.get("requested") != "RESEARCH_REQUIRED"
        # Include the follow-up attempt itself, then count older attempts only.
        eligible = compare
        if follow_up:
            compare = False
        if not eligible or prior.get("route_request", prior.get("requested")) != requested or prior.get("unresolved") != gap:
            continue
        if not targeted and data.get("failure") != prior.get("failure"):
            continue
        if prior.get("checkout_sha256") == facts.checkout:
            repeats += 1
        if repeats >= 3:
            outcome, reason = "BLOCKED", "Repeated reviews left the same criteria unresolved. Supply new input."
        elif prior.get("progress_key") != key:
            continue
        elif prior["outcome"] == "RESEARCH_REQUIRED" or number != attempt - 1:
            outcome, reason = "BLOCKED", "The same unresolved criteria and evidence recurred. New input is required."
        elif targeted or (requested == "CHANGES_REQUESTED" and data["failure"] == "implementation"):
            # An older stop condition takes precedence over immediate escalation.
            outcome, reason = "RESEARCH_REQUIRED", "The retry left the same criteria unresolved. Investigate before replanning."
        else:
            outcome, reason = "BLOCKED", "The same revision made no progress. New input is required."
        if outcome == "BLOCKED":
            compare = False
    counts = dict(attempt=attempt, manual_followups=manual, automatic_revisions=attempt - 1 - manual,
                  targeted_retries=retries, research_escalations=escalations)
    return outcome, reason, counts


def validation_actions(facts, data):
    """Find permitted checks and reviewer findings still needing independent proof."""
    actions = {}
    for name, review in data["criteria"].items():
        validation = facts.validation.get("criteria", {}).get(name, {})
        if validation.get("status") == "UNVERIFIED" and review["status"] == "PASS":
            actions[name] = "Independently confirm the Reviewer evidence in review.json"
        elif check := review.get("retry_check") or validation.get("retry_check"):
            actions[name] = check
    return actions


def decide(meta, facts, data, report):
    requested = data["outcome"]
    key = progress_key(data, facts)
    gap = unresolved(data)
    actions = validation_actions(facts, data) if requested in {"VALIDATION_INCOMPLETE", "VALIDATION_REQUIRED"} else {}
    route_request = requested
    if actions:
        route_request = "VALIDATION_REQUIRED"
        gap = sorted(set(gap).union(actions))
    outcome, reason, counts = analyze_history(facts, dict(data, outcome=route_request), key, gap)
    limit = meta["max_revisions"]
    proposed = outcome
    exhausted = outcome in REVISIONS and limit is not None and counts["automatic_revisions"] >= limit
    if exhausted:
        reason = f"Revision budget exhausted before {outcome}."
        outcome = "BLOCKED"
    action = "\n".join(report_lines(report)[3:]).strip()
    if outcome == "BLOCKED" and facts.uncertain:
        reason = "Execution outcome is partial or uncertain after readback."
        action = "Resolve pending operations and provide new evidence for read-only validation."
    elif actions and outcome == "VALIDATION_REQUIRED":
        reason = "Independent validation is still achievable."
        action = "\n".join(f"{name}: {check}" for name, check in actions.items())
        if requested == "VALIDATION_REQUIRED" and report_lines(report)[3:]:
            action += "\n" + "\n".join(report_lines(report)[3:]).strip()
    elif outcome != requested:
        action = "Await user input." if outcome == "BLOCKED" else reason
    elif outcome == "PASS":
        action = "Complete the run."
    elif outcome == "VALIDATION_INCOMPLETE":
        action = data["prerequisite"]
    else:
        reason = "; ".join(f"{k}: {data['criteria'][k]['evidence']}" for k in gap) or reason
    return save(facts.directory, "routing", outcome, requested=requested, route_request=route_request,
                proposed=proposed, failure=data.get("failure"),
                unresolved=gap, reason=reason, next_action=action or reason,
                next_stage=REVISIONS.get(outcome, "blocked" if outcome == "BLOCKED" else "complete"),
                budget_exhausted=exhausted, max_revisions=limit, progress_key=key,
                checkout_sha256=facts.checkout, **counts)


def after_execution(outcome):
    """Use the same rule at dispatch and after an interrupted checkpoint."""
    return "collect" if outcome in {"FAILED", "RETRYABLE"} else "validate"


def next_stage(meta, stage, outcome=None):
    """Ordinary transitions. Plan, Verify and Review require evidence decisions."""
    if stage == "research":
        return "plan"
    if stage == "execute":
        return after_execution(outcome)
    if stage == "build":
        if meta["solution_only"]:
            return "validate"
        return "verify" if meta["check_mode"] == "live" else "collect"
    if stage == "validate":
        return "review" if meta["standalone"] else "collect"
    if stage == "collect":
        return "review" if meta["solution_only"] or meta["check_mode"] == "live" else "verify"
    raise ValueError(f"No ordinary transition for {stage}")
