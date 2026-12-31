"""Validate agent handoffs and retain acceptance evidence per attempt."""

import json


AGENT_OUTCOMES = {
    "execute": ("SUCCEEDED", "FAILED", "UNKNOWN", "RETRYABLE"),
    "plan": ("READY", "BLOCKED"),
    "validate": ("PASS", "FAIL", "UNVERIFIED"),
}


def report_lines(report):
    """Split protocol lines without breaking Unicode separators inside JSON strings."""
    return report.replace("\r\n", "\n").split("\n")


def verdict(report, allowed):
    first_line = report.partition("\n")[0].strip()
    if first_line not in allowed:
        raise ValueError("agent report must begin with " + " or ".join(allowed))
    return first_line


def agent_outcome(stage, report):
    allowed = AGENT_OUTCOMES.get(stage)
    if not allowed:
        return "DONE"
    # Ambiguous execution must require independent readback, never automatic replay.
    if stage == "execute" and report.partition("\n")[0].strip() not in allowed:
        return "UNKNOWN"
    return verdict(report, allowed)


def save(directory, stage, outcome, **fields):
    data = dict(stage=stage, outcome=outcome, **fields)
    path = directory / f"{stage}.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return data


def verification_routes(meta):
    """A plan may cite only evidence available in the selected implementation mode."""
    routes = ["review", *("verify:" + check["name"] for check in meta["project"]["checks"])]
    if meta["check_mode"] == "live":
        routes.append("validate")
    return routes


def plan_verification(lines, criteria, routes):
    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate verification field")
        return result

    try:
        mapping = json.loads(lines[2], object_pairs_hook=unique_fields) if len(lines) > 2 else None
    except (ValueError, RecursionError):
        mapping = None
    if not isinstance(mapping, dict) or set(mapping) != set(criteria):
        raise ValueError("expected a verification method for every planned criterion on line 3")
    for criterion, item in mapping.items():
        if not isinstance(item, dict) or item.get("via") not in routes:
            raise ValueError(f"invalid verification route on line 3 for {criterion!r}. Choose from {', '.join(routes)}")
        method = item.get("method")
        if not isinstance(method, str) or method.strip().casefold() in {"", "none", "n/a", "unknown", "tbd"}:
            raise ValueError(f"expected a concrete verification method on line 3 for {criterion!r}")
    return mapping


def normalized_text(value):
    return " ".join(value.casefold().split()).rstrip(".!?")


def concrete_text(value):
    """Reject empty, placeholder and unfilled template values at handoff boundaries."""
    if not isinstance(value, str):
        return False
    text = normalized_text(value)
    return (text not in {"", "none", "n/a", "unknown", "tbd", "todo", "pending"}
            and any(char.isalnum() for char in text)
            and not (text.startswith("<") and text.endswith(">")))


def parse_review_instructions(lines):
    """Parse only the two protocol lines. Later explanations stay in review.md."""
    labels = ("Next action:", "Expected outcome:")

    values = []
    for index, label in enumerate(labels, start=3):
        line = lines[index] if len(lines) > index else ""
        value = line.removeprefix(label).strip() if line.startswith(label) else ""
        if not concrete_text(value) or any(marker in value for marker in labels):
            raise ValueError(f"expected a concrete {label[:-1].lower()} on line {index + 1} prefixed with {label}")
        values.append(value)
    if any(line.lstrip().startswith(labels) for line in lines[5:]):
        raise ValueError("duplicate Reviewer instruction after line 5")
    if normalized_text(values[0]) == normalized_text(values[1]):
        raise ValueError("expected outcome on line 5 must differ from the next action")
    return {"next_action": values[0], "expected_outcome": values[1]}


def followup_handoff(evidence, report, allowed):
    lines = report_lines(report)
    decision = verdict(report, allowed)
    if len(lines) < 3 or not all(concrete_text(line) for line in lines[1:3]):
        raise ValueError("Follow-up requires a reason and supporting evidence on lines 2 and 3")
    fields = {} if decision == "GOAL_SATISFIED" else parse_review_instructions(lines)
    return save(evidence, "followup", decision, reason=lines[1], evidence=lines[2], **fields)


def handoff(stage, report, plan, evidence, outcome, *, validation=None, solution_sha256=None, routes=None):
    lines = report_lines(report)
    fields = {}
    if stage == "validate" and solution_sha256 is not None:
        fields["solution_sha256"] = solution_sha256
    if stage == "plan" and outcome == "READY":
        criteria = json.loads(lines[1] if len(lines) > 1 else "null")
        if not isinstance(criteria, list) or not criteria or not all(isinstance(x, str) and x.strip() for x in criteria) or len(set(criteria)) != len(criteria):
            raise ValueError("expected unique acceptance criteria on line 2")
        fields["criteria"] = criteria
        if routes is not None:
            fields["verification"] = plan_verification(lines, criteria, routes)
    if stage in {"validate", "review"}:
        criteria = json.loads((plan / "plan.json").read_text(encoding="utf-8"))["criteria"]
        results = json.loads(lines[1] if len(lines) > 1 else "null")
        if not isinstance(results, dict) or set(results) != set(criteria):
            raise ValueError("line 2 must assess every planned criterion")
        for value in results.values():
            if not isinstance(value, dict) or value.get("status") not in ("PASS", "FAIL", "UNVERIFIED"):
                raise ValueError("invalid criterion status")
            if outcome == "PASS" and value["status"] != "PASS":
                raise ValueError("unresolved criterion prevents PASS")
            if "retry_check" in value and (value["status"] != "UNVERIFIED"
                    or not concrete_text(value["retry_check"])):
                raise ValueError("retry_check requires an unverified criterion and a concrete check")
            if not isinstance(value.get("evidence"), str) or not value["evidence"].strip():
                raise ValueError("each criterion needs evidence or an explanation")
        fields["criteria"] = results
        if outcome in {"UNVERIFIED", "VALIDATION_INCOMPLETE"}:
            statuses = {item["status"] for item in results.values()}
            if "FAIL" in statuses or (outcome == "UNVERIFIED" and "UNVERIFIED" not in statuses):
                raise ValueError("inconsistent validation status or failed criterion")
        if outcome == "VALIDATION_INCOMPLETE":
            for index, label in enumerate(("Prerequisite", "Retry limitation"), start=2):
                prefix = label + ":"
                if len(lines) <= index or not lines[index].startswith(prefix):
                    raise ValueError(f"missing {label} for incomplete validation")
                explanation = lines[index][len(prefix):].strip()
                if explanation.lower() in {"", "none", "n/a", "unknown"}:
                    raise ValueError(f"explain {label} for incomplete validation")
                fields[label.lower().replace(" ", "_")] = explanation
            if not any(line.strip() for line in lines[4:]):
                raise ValueError("missing recommendation after validation limitations")
            if not validation:
                raise ValueError("incomplete review requires independent validation")
            # A reviewer can finish a pending check, but cannot grant full validation.
            fields["validator_unverified"] = {
                key: item["evidence"] for key, item in validation["criteria"].items()
                if item["status"] == "UNVERIFIED"
            }
        if stage == "review" and outcome not in {"PASS", "VALIDATION_INCOMPLETE"}:
            if len(lines) < 3 or lines[2] not in ("implementation", "design", "vendor", "environment", "evidence"):
                raise ValueError("expected failure class on line 3")
            fields.update(parse_review_instructions(lines))
            fields["failure"] = lines[2]
    return save(evidence, stage, outcome, **fields)


def unresolved(review):
    return sorted(key for key, value in review["criteria"].items() if value["status"] != "PASS")


def validate_readback(item, outcome):
    """Apply the same evidence requirements to new and persisted observations."""
    if not isinstance(item, dict) or item.get("status") not in ("COMPLETED", "NO_EFFECT", "PARTIAL", "UNKNOWN"):
        raise ValueError("invalid reconciliation status")
    status = item["status"]
    observation = item.get("evidence")
    if not concrete_text(observation):
        raise ValueError("reconciliation needs independent target evidence")
    if status in {"COMPLETED", "NO_EFFECT"} and item.get("pending") is not False:
        raise ValueError("reconciliation must explicitly rule out pending operations")
    if (status == "COMPLETED") != (outcome == "PASS"):
        raise ValueError("only confirmed completion with passing criteria can reconcile as completed")
    return {"outcome": status, "evidence": observation, "pending": item.get("pending")}


def parse_readback(lines, outcome):
    if len(lines) < 3 or not lines[2].startswith("Reconciliation:"):
        return {"outcome": "UNKNOWN", "evidence": "No structured readback supplied."}
    return validate_readback(json.loads(lines[2].partition(":")[2]), outcome)


def reconcile_readback(evidence, report, outcome):
    """Keep the original UNKNOWN record. Only explicit readback can resolve it."""
    return save(evidence, "reconciliation", **parse_readback(report_lines(report), outcome))


def saved_readback(saved, validation, report):
    """Require agreement between the observation and both Validator artifacts."""
    if not isinstance(saved, dict) or not isinstance(validation, dict):
        return "UNKNOWN"
    lines = report_lines(report.strip())
    outcome = validation.get("outcome")
    if (saved.get("stage") != "reconciliation" or validation.get("stage") != "validate"
            or outcome not in AGENT_OUTCOMES["validate"] or len(lines) < 3 or lines[0] != outcome
            or not validation.get("criteria") or json.loads(lines[1]) != validation["criteria"]):
        return "UNKNOWN"
    item = validate_readback({"status": saved.get("outcome"), "evidence": saved.get("evidence"),
                              "pending": saved.get("pending")}, outcome)
    return item["outcome"] if item == parse_readback(lines, outcome) else "UNKNOWN"
