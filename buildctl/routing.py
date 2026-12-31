"""Workflow decisions from saved evidence, independent of agent execution."""

import hashlib
import json
import re
from typing import NamedTuple
from pathlib import Path

from .layout import RunLayout
from .storage import attempt_validation, attempt_verification, blocked_at, latest_execution, route_history
from .evidence import ReviewEvidence, execution, matches_execution, record, validation_matches
from .handoffs import concrete_text, save, unresolved
from .verification import CheckoutIdentity, matches_verification, verified_identity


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


def validate_origin(folder, manual_attempts):
    number = int(folder.name)
    path = folder / "follow-up.json"
    if number not in manual_attempts:
        if path.exists() or path.is_symlink():
            raise ValueError(f"Unexpected follow-up marker in {path}")
        return
    try:
        marker = record(folder, "follow-up")
    except ValueError as error:
        raise ValueError(f"Invalid follow-up marker in {path}") from error
    if (not isinstance(marker, dict) or marker.get("outcome") != "USER_INPUT"
            or marker.get("source_attempt") != number - 1 or marker.get("next_stage") != manual_attempts[number]):
        raise ValueError(f"Missing or inconsistent follow-up marker in {path}")


FOLLOWUP_ROUTES = {
    "GOAL_SATISFIED": "PASS",
    "DEEPER_RESEARCH": "RESEARCH_REQUIRED",
    "ALTERNATIVE_APPROACH": "PLAN_REQUIRED",
    "ADDITIONAL_VALIDATION": "VALIDATION_REQUIRED",
    "EXTERNAL_DEPENDENCY": "BLOCKED",
}


def followup_options(meta, facts):
    allowed = allowed_verdicts(meta, facts)
    if "PASS" not in allowed:
        raise ValueError("Follow-up requires evidence eligible for Reviewer PASS")
    return [name for name, route in FOLLOWUP_ROUTES.items() if route in allowed]


def report_digest(folder, role):
    markdown = folder / f"{role}.md"
    if markdown.is_symlink() or not markdown.is_file():
        raise ValueError(f"Restore original evidence at {markdown}")
    return route_digest([record(folder, role), hashlib.sha256(markdown.read_bytes()).hexdigest()])


def consistent_request(route, review):
    requested = route["requested"]
    action = route["route_request"]
    proposed = route["proposed"]
    if not isinstance(review, dict) or review.get("outcome") != requested:
        return False
    if "followup" in route:
        if requested != "PASS" or not isinstance(route["followup"], str) or FOLLOWUP_ROUTES.get(route["followup"]) != action:
            return False
    elif action != requested and (requested, action) != ("VALIDATION_INCOMPLETE", "VALIDATION_REQUIRED"):
        return False
    if proposed == action or (action in REVISIONS and proposed == "BLOCKED"):
        return True
    return proposed == "RESEARCH_REQUIRED" and (
        action in DIRECT_RETRIES or (action == "CHANGES_REQUESTED" and route.get("failure") == "implementation"))


def review_destination(outcome):
    return REVISIONS.get(outcome, "blocked" if outcome == "BLOCKED" else "complete")


def route_digest(route):
    return hashlib.sha256(json.dumps(route, sort_keys=True).encode()).hexdigest()


def budget_successor(route):
    """A budget override alone never grants a direct execution retry."""
    if route.get("budget_exhausted") and route.get("proposed") != "EXECUTION_REQUIRED":
        return REVISIONS.get(route.get("proposed"))
    return None


def validate_history(layout, attempt, stage, manual_attempts):
    """Check committed decisions only. An active review may have provisional files."""
    terminal = stage in {"complete", "blocked"}
    last = attempt if terminal else attempt - 1
    outcomes = (*REVISIONS, "PASS", "VALIDATION_INCOMPLETE", "BLOCKED")
    committed = route_history(layout.state, attempt)
    current = {}
    for number in range(attempt, 0, -1):
        folder = layout.attempt(number)
        validate_origin(folder, manual_attempts)
        if number > last:
            continue
        path = folder / "routing.json"
        try:
            route = record(folder, "routing")
            review = record(folder, "review")
        except ValueError as error:
            raise ValueError(f"Invalid routing decision in {path}") from error
        digest = committed[number][2]
        successor = committed.get(number + 1)
        if digest is None and not route and not path.exists() and not (folder / "review.json").exists():
            if number != attempt or stage == "blocked":
                origin = blocked_at(layout.state, number)
                if origin == "plan" and record(folder, "plan").get("outcome") == "BLOCKED":
                    continue
                if origin in {"verify", "execute"} and record(folder, "verify").get("outcome") == "PASS":
                    continue
        if not isinstance(route, dict) or any(
                route.get(key) not in outcomes for key in ("requested", "route_request", "proposed", "outcome")):
            raise ValueError(f"Missing or invalid routing decision in {path}")
        if "followup" in route:
            if (route.get("followup_digest") != report_digest(folder, "followup")
                    or route.get("review_digest") != report_digest(folder, "review")
                    or route["followup"] != record(folder, "followup").get("outcome")):
                raise ValueError(f"Restore original review and followup evidence in {folder}")
        exhausted = route.get("budget_exhausted")
        outcome = route["outcome"]
        expected = ("PASS", "VALIDATION_INCOMPLETE") if stage == "complete" else ("BLOCKED",)
        if number == attempt:
            current = route
        destination = budget_successor(route) if exhausted else route.get("next_stage")
        if (digest != route_digest(route)
                or (successor and not successor[0] and destination != successor[1])
                or not consistent_request(route, review)
                or not isinstance(exhausted, bool)
                or (exhausted and route["proposed"] not in REVISIONS)
                or outcome != ("BLOCKED" if exhausted else route.get("proposed"))
                or route.get("next_stage") != review_destination(outcome)
                or (number == attempt and outcome not in expected)):
            raise ValueError(f"Inconsistent routing decision in {path}")
    return current


def damaged_execution(layout, number):
    latest = latest_execution(layout.state, number)
    return bool(latest and latest[0] == number and not matches_execution(layout.attempt(number), latest[1]))


EXECUTION_HOLD = "This continuation cannot authorize live execution. Provide explicit instructions."


def follow_up_text(feedback):
    return " ".join(feedback.casefold().split()).rstrip(".!").removeprefix("please ")


def follow_up(meta, previous, feedback, *, missing_execution=False):
    """Only an explicit, eligible retry may route straight to Executor."""
    facts = ReviewEvidence(previous)
    if missing_execution or facts.uncertain:
        return "validate"
    text = follow_up_text(feedback)
    # Match research cues after excluding directly negated cues.
    research = r"https?://|\b(new evidence|new sources?|new logs?|research|investigate|documentation)\b"
    negated = r"\b(?:do not|don['’]t|never|no|avoid|skip|without)\s+(?:further\s+)?"
    research_text = re.sub(negated + rf"(?:{research})[^,.;!?]*", "", text)
    if re.search(research, research_text):
        return "research"
    if re.search(r"\b(plan|replan|requirements?|scope|architecture|design|criteria|instead)\b", text):
        return "plan"
    routes = direct_routes(meta, facts)
    prior = record(previous, "routing")
    pending = prior.get("proposed") if prior.get("budget_exhausted") else None
    if text == "retry" and pending == "RESEARCH_REQUIRED":
        return "research"
    if text in {"retry execution", "retry execute", "retry deployment"} and "EXECUTION_REQUIRED" in routes:
        if pending == prior.get("requested") == prior.get("route_request") == "EXECUTION_REQUIRED":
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


def check_direct_retry(meta, evidence, manual_attempts, last, identity):
    number = int(evidence.name)
    previous = RunLayout.from_attempt(evidence).attempt(number - 1)
    if not last or last.attempt != number - 1:
        raise ValueError(f"Missing execution checkpoint for {previous}. Require independent readback.")
    retry = record(evidence, "retry")
    if (number < 2 or not isinstance(retry, dict) or retry.get("outcome") != "EXECUTION_REQUIRED"
            or retry.get("source_attempt") != number - 1):
        raise ValueError(f"Missing or invalid execution retry source in {evidence / 'retry.json'}")
    manual = number in manual_attempts
    route = record(previous, "routing")
    if (not isinstance(route, dict)
            or any(route.get(key) != "EXECUTION_REQUIRED" for key in ("requested", "route_request", "proposed"))
            or not consistent_request(route, record(previous, "review"))
            or route.get("budget_exhausted") is not manual
            or route.get("outcome") != ("BLOCKED" if manual else "EXECUTION_REQUIRED")
            or route.get("next_stage") != ("blocked" if manual else "execute")):
        raise ValueError(f"Execution retry conflicts with {previous / 'routing.json'}")
    facts = ReviewEvidence(previous)
    if ("EXECUTION_REQUIRED" not in direct_routes(meta, facts)
            or last.identity != identity
            or facts.checks != record(evidence, "checks")):
        raise ValueError(f"Execution retry no longer eligible. Check the original evidence in {previous}")


def followed_outcome(route):
    """Recover the effective route when an automatic retry followed a budget stop."""
    return route.get("proposed") if route.get("budget_exhausted") else route.get("outcome")


def after_plan(meta, evidence, workspace, snapshot_tree, *, previous_plan, manual=False):
    """Reuse only a successful live readback path with unchanged criteria."""
    if meta["solution_only"] or meta["check_mode"] != "live" or manual:
        return "build"
    layout = RunLayout.from_attempt(evidence)
    previous = layout.attempt(int(evidence.name) - 1)
    route = record(previous, "routing")
    if (route.get("route_request", route.get("requested")) != "VALIDATION_REQUIRED" or followed_outcome(route) != "RESEARCH_REQUIRED"
            or execution(previous) not in {"SUCCEEDED", "COMPLETED"}):
        return "build"
    if not matches_verification(workspace, previous, snapshot_tree()):
        raise ValueError("Checkout changed during readback escalation. Restore the verified files before resuming.")
    old = record(previous_plan, "plan").get("criteria") if previous_plan is not None else None
    current = record(evidence, "plan").get("criteria")
    return "validate" if old and old == current else "build"


class ExecutionDecision(NamedTuple):
    stage: str
    source: Path | None = None
    identity: CheckoutIdentity | None = None


def execution_decision(meta, evidence, state, manual_attempts):
    """Apply the same policy after Verify and immediately before live dispatch."""
    if workflow_mode(meta) != "live":
        raise ValueError("Live implementation required for execution")
    layout = RunLayout.from_attempt(evidence)
    last = latest_execution(layout.state, int(evidence.name))
    if last and last.attempt == int(evidence.name):
        raise ValueError("Existing execution requires independent readback")
    if last:
        previous = layout.attempt(last.attempt)
        prior = execution(previous) if matches_execution(previous, last.outcome) else "UNKNOWN"
        if last.outcome == "UNKNOWN" and not validation_matches(
                previous, attempt_validation(layout.state, last.attempt),
                attempt_verification(layout.state, last.attempt)):
            prior = "UNKNOWN"
        if prior in {"UNKNOWN", "PARTIAL"}:
            raise ValueError(f"Execution in {previous} requires independent readback before retrying")
        if verified_identity(previous) != last.identity:
            raise ValueError(f"Historical verification conflicts with the execution checkpoint in {previous}")
    identity = verified_identity(evidence)
    if ReviewEvidence(evidence).checks_failed:
        raise ValueError("Execution requires successful checks")
    if state.first_stage == "execute":
        check_direct_retry(meta, evidence, manual_attempts, last, identity)
    elif (evidence / "retry.json").exists():
        raise ValueError(f"Unexpected execution retry in {evidence}")
    elif last and prior in {"SUCCEEDED", "COMPLETED"} and identity == last.identity:
        return ExecutionDecision("validate", previous)
    if state.restricted:
        return ExecutionDecision("blocked")
    return ExecutionDecision("execute", identity=identity)


def progress_key(data, facts, identity):
    # A proposed next check is not a new observation.
    observations = {
        name: {key: value for key, value in item.items() if key != "retry_check"}
        for name, item in facts.validation.get("criteria", data["criteria"]).items()
    }
    state = [observations, identity, facts.execution]
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def analyze_history(facts, data, key, gap, identity, identity_field):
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
        followed = prior.get("outcome") if number + 1 in facts.manual_attempts else followed_outcome(prior)
        escalations += followed == "RESEARCH_REQUIRED" and prior.get("route_request", prior.get("requested")) != "RESEARCH_REQUIRED"
        # Include the follow-up attempt itself, then count older attempts only.
        eligible = compare
        if follow_up:
            compare = False
        if not eligible or prior.get("route_request") != requested or prior.get("unresolved") != gap:
            continue
        if not targeted and data.get("failure") != prior.get("failure"):
            continue
        if prior.get(identity_field) == identity:
            repeats += 1
        if repeats >= 3:
            outcome, reason = "BLOCKED", "Repeated reviews left the same criteria unresolved. Supply new input."
        elif prior.get("progress_key") != key:
            continue
        elif followed == "RESEARCH_REQUIRED" or number != attempt - 1:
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
        checks = []
        if validation.get("status") == "UNVERIFIED" and review["status"] == "PASS":
            checks.append("Independently confirm the Reviewer evidence in review.json")
        for item in (validation, review):
            check = item.get("retry_check")
            if item.get("status") == "UNVERIFIED" and concrete_text(check) and check.strip() not in checks:
                checks.append(check.strip())
        if checks:
            actions[name] = "\n  ".join(checks)
    return actions


def decide(meta, facts, data, *, followup=None):
    requested = data["outcome"]
    identity_field = "solution_sha256" if meta.get("solution_only") else "checkout_sha256"
    identity = facts.validation.get(identity_field) if meta.get("solution_only") else facts.checkout
    key = progress_key(data, facts, identity)
    gap = unresolved(data)
    actions = validation_actions(facts, data) if requested in {"VALIDATION_INCOMPLETE", "VALIDATION_REQUIRED"} else {}
    binding = {}
    route_request = requested
    if followup:
        route_request = FOLLOWUP_ROUTES[followup["outcome"]]
        binding = dict(followup=followup["outcome"], review_digest=report_digest(facts.directory, "review"),
                       followup_digest=report_digest(facts.directory, "followup"))
        data = dict(data, failure=None if route_request == "PASS" else "evidence",
                    next_action=followup.get("next_action"),
                    expected_outcome=followup.get("expected_outcome"))
    if actions:
        route_request = "VALIDATION_REQUIRED"
        gap = sorted(set(gap).union(actions))
    outcome, reason, counts = analyze_history(facts, dict(data, outcome=route_request), key, gap, identity, identity_field)
    limit = meta["max_revisions"]
    proposed = outcome
    exhausted = outcome in REVISIONS and limit is not None and counts["automatic_revisions"] >= limit
    action = data.get("next_action")
    expected = data.get("expected_outcome")
    if outcome == "BLOCKED" and facts.uncertain:
        reason = "Execution outcome is partial or uncertain after readback."
        action = "Resolve pending operations and provide new evidence for read-only validation."
        expected = "Independent readback establishes the operation's effect and whether anything remains pending."
    elif actions and outcome == "VALIDATION_REQUIRED":
        reason = "Independent validation is still achievable."
        action = "\n".join(f"{name}: {check}" for name, check in actions.items())
        if requested == "VALIDATION_REQUIRED" and data.get("next_action"):
            action += "\n" + data["next_action"]
        if requested == "VALIDATION_INCOMPLETE":
            expected = "Validator independently confirms or refutes the cited findings for each flagged criterion."
    elif followup and outcome == route_request:
        reason = followup["reason"]
        if outcome == "PASS":
            action = "Complete the run."
    elif outcome != requested:
        if outcome == "BLOCKED":
            action = "Await user input."
            expected = "New input resolves the blocker or clarifies how to proceed."
        else:
            action = reason
            expected = "Research identifies new evidence or a specific missing prerequisite for replanning."
    elif outcome == "PASS":
        action = "Complete the run."
    elif outcome == "VALIDATION_INCOMPLETE":
        action = data["prerequisite"]
    else:
        reason = "; ".join(f"{k}: {data['criteria'][k]['evidence']}" for k in gap) or reason
    if exhausted:
        binding["proposed_instructions"] = dict(next_action=action or reason, expected_outcome=expected)
        reason = f"Revision budget exhausted before {outcome}."
        outcome = "BLOCKED"
        action = "Await user input."
        expected = "New input resolves the blocker or clarifies how to proceed."
        if facts.uncertain:
            reason = "Execution outcome is partial or uncertain after readback."
            action = "Resolve pending operations and provide new evidence for read-only validation."
            expected = "Independent readback establishes the operation's effect and whether anything remains pending."
    if meta.get("solution_only"):
        binding["solution_sha256"] = identity
    return save(facts.directory, "routing", outcome, requested=requested, route_request=route_request,
                proposed=proposed, failure=data.get("failure"),
                unresolved=gap, reason=reason, next_action=action or reason, expected_outcome=expected,
                next_stage=review_destination(outcome),
                budget_exhausted=exhausted, max_revisions=limit, progress_key=key,
                checkout_sha256=facts.checkout, **binding, **counts)


def after_execution(outcome):
    """Use the same rule at dispatch and after an interrupted checkpoint."""
    return "collect" if outcome in {"FAILED", "RETRYABLE"} else "validate"


# Only deterministic edges belong here. Decisions consume fresh evidence.
TRANSITIONS = {
    "standalone": {"build": "validate", "validate": "review"},
    "solution": {"build": "validate", "validate": "collect", "collect": "review"},
    "offline": {"build": "collect", "collect": "verify"},
    "live": {"build": "verify", "validate": "collect", "collect": "review"},
}


def workflow_mode(meta):
    if meta["solution_only"]:
        return "standalone" if meta["standalone"] else "solution"
    return "live" if meta["check_mode"] == "live" else "offline"


def next_stage(meta, stage, outcome=None):
    """Ordinary transitions. Plan, Verify and Review require evidence decisions."""
    if stage == "research":
        return "plan"
    if stage == "execute":
        return after_execution(outcome)
    mode = workflow_mode(meta)
    try:
        return TRANSITIONS[mode][stage]
    except KeyError as error:
        raise ValueError(f"No ordinary transition for {stage} in {mode}") from error
