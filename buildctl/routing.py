"""Workflow decisions from saved evidence, independent of agent execution."""

import hashlib
import json
import re

from .handoffs import save, unresolved
from .verification import matches_verification


DIRECT_RETRIES = {"VALIDATION_REQUIRED": "validate", "EXECUTION_REQUIRED": "execute"}
REVISIONS = {**DIRECT_RETRIES, "CHANGES_REQUESTED": "build", "PLAN_REQUIRED": "plan",
             "RESEARCH_REQUIRED": "research"}


def record(directory, name):
    path = directory / f"{name}.json"
    return json.loads(path.read_text()) if path.is_file() else {}


def checks_failed(evidence):
    checks = record(evidence, "checks")
    return not checks or any(check.get("exit_code") != 0 for check in checks)


def execution(evidence):
    outcome = record(evidence, "execute").get("outcome")
    if outcome == "UNKNOWN":
        return record(evidence, "reconciliation").get("outcome", "UNKNOWN")
    return outcome


def requires_readback(evidence):
    """Each new validation of an originally uncertain operation needs fresh evidence."""
    return record(evidence, "execute").get("outcome") == "UNKNOWN"


def uncertain_execution(evidence):
    return execution(evidence) in {"UNKNOWN", "PARTIAL"}


def direct_routes(meta, evidence):
    if meta["solution_only"]:
        return ("VALIDATION_REQUIRED",) if (evidence / "validate.json").is_file() else ()
    if meta["check_mode"] != "live" or checks_failed(evidence):
        return ()
    outcome = execution(evidence)
    if outcome in {"RETRYABLE", "NO_EFFECT"}:
        return ("EXECUTION_REQUIRED",)
    if outcome in {"SUCCEEDED", "COMPLETED"}:
        return ("VALIDATION_REQUIRED",)
    return ()


def allowed_verdicts(meta, evidence):
    solution = meta["solution_only"]
    live = not solution and meta["check_mode"] == "live"
    if live and uncertain_execution(evidence):
        return ["BLOCKED"]
    if live and execution(evidence) == "NO_EFFECT":
        return ["BLOCKED", *direct_routes(meta, evidence)]
    allowed = ["BLOCKED", "PLAN_REQUIRED", "RESEARCH_REQUIRED", "CHANGES_REQUESTED"]
    allowed.extend(direct_routes(meta, evidence))
    validation = record(evidence, "validate").get("outcome")
    if solution and validation in {"PASS", "UNVERIFIED"}:
        allowed.append("VALIDATION_INCOMPLETE")
    passed = solution or not checks_failed(evidence)
    if live:
        passed = passed and execution(evidence) in {"SUCCEEDED", "COMPLETED"}
    if passed and (not (solution or live) or validation == "PASS"):
        allowed.append("PASS")
    return allowed


def follow_up(meta, previous, feedback):
    """Only an explicit, eligible retry may route straight to Executor."""
    if uncertain_execution(previous):
        return "validate"
    text = " ".join(feedback.casefold().split()).rstrip(".!").removeprefix("please ")
    # Avoid interpreting a negated instruction as an affirmative routing keyword.
    if re.search(r"\b(do not|don['’]t|never|no|avoid|skip|without)\b", text):
        return "plan"
    if re.search(r"https?://|\b(new evidence|new sources?|new logs?|research|investigate|documentation)\b", text):
        return "research"
    if re.search(r"\b(plan|replan|requirements?|scope|architecture|design|criteria|instead)\b", text):
        return "plan"
    routes = direct_routes(meta, previous)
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
    previous = evidence.parent / str(int(evidence.name) - 1)
    route = record(previous, "routing")
    if (route.get("requested") != "VALIDATION_REQUIRED" or route.get("outcome") != "RESEARCH_REQUIRED"
            or execution(previous) not in {"SUCCEEDED", "COMPLETED"}):
        return "build"
    if not matches_verification(workspace, previous, snapshot_tree()):
        raise ValueError("Checkout changed during readback escalation. Restore the verified files before resuming.")
    old = record(previous, "plan").get("criteria")
    current = record(evidence.parent.parent, "plan").get("criteria")
    return "validate" if old and old == current else "build"


def after_verify(meta, evidence, passed):
    """After fresh verification, reuse only the latest matching successful operation."""
    if not passed or meta["check_mode"] != "live":
        return "review", None
    current = record(evidence, "verify")
    for number in range(int(evidence.name) - 1, 0, -1):
        previous = evidence.parent / str(number)
        if not (previous / "execute.json").exists():
            continue
        if execution(previous) not in {"SUCCEEDED", "COMPLETED"}:
            return "execute", None
        if (current != record(previous, "verify") or current.get("outcome") != "PASS"
                or (previous / "verified-tree").read_bytes() != (evidence / "verified-tree").read_bytes()):
            return "execute", None
        return "validate", previous
    return "execute", None


def counters(evidence):
    attempt = int(evidence.name)
    manual = targeted = escalations = 0
    for number in range(1, attempt + 1):
        directory = evidence.parent / str(number)
        manual += (directory / "follow-up.json").is_file()
        targeted += (directory / "retry.json").is_file()
        if number < attempt:
            route = record(directory, "routing")
            escalations += route.get("outcome") == "RESEARCH_REQUIRED" and route.get("requested") != "RESEARCH_REQUIRED"
    return dict(attempt=attempt, manual_followups=manual, automatic_revisions=attempt - 1 - manual,
                targeted_retries=targeted, research_escalations=escalations)


def progress_key(data, evidence):
    # Stable observations matter more than changes in the reviewer's prose.
    observations = record(evidence, "validate").get("criteria", data["criteria"])
    state = [observations, record(evidence, "verify").get("checkout_sha256"), execution(evidence)]
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def retry_route(data, evidence, key):
    requested = data["outcome"]
    gap = unresolved(data)
    targeted = requested in DIRECT_RETRIES
    attempt = int(evidence.name)
    repeats = 0
    escalate = False
    checkout = record(evidence, "verify").get("checkout_sha256")
    for number in range(attempt - 1, 0, -1):
        if (evidence.parent / str(number + 1) / "follow-up.json").exists():
            break
        prior = record(evidence.parent / str(number), "routing")
        if prior.get("requested") != requested or prior.get("unresolved") != gap:
            continue
        if not targeted and data.get("failure") != prior.get("failure"):
            continue
        # Count matching requests even when the latest evidence is identical.
        # An immediate escalation must not hide an older stop condition.
        if prior.get("checkout_sha256") == checkout:
            repeats += 1
            if repeats >= 3:
                return "BLOCKED", "Repeated reviews left the same criteria unresolved. Supply new input."
        if prior.get("progress_key") != key:
            continue
        if prior["outcome"] == "RESEARCH_REQUIRED" or number != attempt - 1:
            return "BLOCKED", "The same unresolved criteria and evidence recurred. New input is required."
        if targeted or (requested == "CHANGES_REQUESTED" and data["failure"] == "implementation"):
            escalate = True
            continue
        return "BLOCKED", "The same revision made no progress. New input is required."
    if escalate:
        return "RESEARCH_REQUIRED", "The retry left the same criteria unresolved. Investigate before replanning."
    return requested, "Reviewer selected this action based on the recorded criterion evidence."


def decide(meta, evidence, data, report):
    requested = data["outcome"]
    key = progress_key(data, evidence)
    counts = counters(evidence)
    limit = meta["max_revisions"]
    outcome = requested
    reason = data.get("retry_limitation", "Reviewer issued a terminal verdict.")
    if requested in REVISIONS:
        outcome, reason = retry_route(data, evidence, key)
    proposed = outcome
    exhausted = outcome in REVISIONS and limit is not None and counts["automatic_revisions"] >= limit
    if exhausted:
        reason = f"Revision budget exhausted before {outcome}."
        outcome = "BLOCKED"
    action = "\n".join(report.splitlines()[3:]).strip()
    if outcome == "BLOCKED" and uncertain_execution(evidence):
        reason = "Execution outcome is partial or uncertain after readback."
        action = "Resolve pending operations and provide new evidence for read-only validation."
    elif outcome != requested:
        action = "Await user input." if outcome == "BLOCKED" else reason
    elif outcome == "PASS":
        action = "Complete the run."
    elif outcome == "VALIDATION_INCOMPLETE":
        action = data["prerequisite"]
    else:
        reason = "; ".join(f"{k}: {data['criteria'][k]['evidence']}" for k in unresolved(data)) or reason
    return save(evidence, "routing", outcome, requested=requested, proposed=proposed, failure=data.get("failure"),
                unresolved=unresolved(data), reason=reason, next_action=action or reason,
                next_stage=REVISIONS.get(outcome, "blocked" if outcome == "BLOCKED" else "complete"),
                budget_exhausted=exhausted, max_revisions=limit, progress_key=key,
                checkout_sha256=record(evidence, "verify").get("checkout_sha256"), **counts)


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
