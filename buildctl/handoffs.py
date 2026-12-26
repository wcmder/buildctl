"""Validate agent handoffs and retain acceptance evidence per attempt."""

import json


def instructions(stage, run):
    lines = ["Write Markdown. Keep credentials out of all artifacts."]
    if stage == "plan":
        lines.append('On READY put a nonempty JSON list of acceptance criteria on line 2, e.g. ["Resource exists"]. Keep unchanged criteria stable across revisions. Include dependencies, verification, safe retries and recovery.')
    if stage in {"validate", "review"}:
        if stage == "validate":
            lines.append("Start with PASS, FAIL or UNVERIFIED alone on line 1.")
        lines.append('Line 2 must be one raw JSON object keyed by every exact criterion in plan.json. Each value is {"status":"PASS","evidence":"specific observation and source"}. Use PASS, FAIL or UNVERIFIED per criterion. PASS requires all criteria to pass. Continue with Markdown on line 3.')
        lines.append(f"Read {run / 'plan.json'}.")
    if stage == "review":
        lines.append("For BLOCKED or any revision verdict (including targeted retries) put the failure class alone on line 3 (implementation, design, vendor, environment, evidence), then explain. Use PLAN_REQUIRED for design errors, RESEARCH_REQUIRED for vendor defects or unexplained evidence gaps, BLOCKED for confirmed external prerequisites.")
    return lines


def save(directory, stage, outcome, **fields):
    data = dict(stage=stage, outcome=outcome, **fields)
    (directory / f"{stage}.json").write_text(json.dumps(data, indent=2) + "\n")
    return data


def handoff(stage, report, run, evidence, outcome):
    lines = report.splitlines()
    fields = {}
    if stage == "plan" and outcome == "READY":
        criteria = json.loads(lines[1] if len(lines) > 1 else "null")
        if not isinstance(criteria, list) or not criteria or not all(isinstance(x, str) and x.strip() for x in criteria) or len(set(criteria)) != len(criteria):
            raise ValueError("expected unique acceptance criteria on line 2")
        fields["criteria"] = criteria
    if stage in {"validate", "review"}:
        criteria = json.loads((run / "plan.json").read_text())["criteria"]
        results = json.loads(lines[1] if len(lines) > 1 else "null")
        if not isinstance(results, dict) or set(results) != set(criteria):
            raise ValueError("line 2 must assess every planned criterion")
        for value in results.values():
            if not isinstance(value, dict) or value.get("status") not in ("PASS", "FAIL", "UNVERIFIED"):
                raise ValueError("invalid criterion status")
            if outcome == "PASS" and value["status"] != "PASS":
                raise ValueError("unresolved criterion prevents PASS")
            if not isinstance(value.get("evidence"), str) or not value["evidence"].strip():
                raise ValueError("each criterion needs evidence or an explanation")
        fields["criteria"] = results
        if outcome in {"UNVERIFIED", "VALIDATION_INCOMPLETE"}:
            statuses = {item["status"] for item in results.values()}
            if "FAIL" in statuses or (outcome == "UNVERIFIED" and "UNVERIFIED" not in statuses):
                raise ValueError("inconsistent validation status or failed criterion")
        if outcome == "VALIDATION_INCOMPLETE":
            validation = json.loads((evidence / "validate.json").read_text())
            # A reviewer can finish a pending check, but cannot grant full validation.
            fields["validator_unverified"] = {
                key: item["evidence"] for key, item in validation["criteria"].items()
                if item["status"] == "UNVERIFIED"
            }
        if stage == "review" and outcome not in {"PASS", "VALIDATION_INCOMPLETE"}:
            if len(lines) < 3 or lines[2] not in ("implementation", "design", "vendor", "environment", "evidence"):
                raise ValueError("expected failure class on line 3")
            fields["failure"] = lines[2]
    return save(run if stage in {"plan", "research"} else evidence, stage, outcome, **fields)


def retry_route(data, evidence, attempt):
    failure = data["failure"]
    targeted = data["outcome"] in ("EXECUTION_REQUIRED", "VALIDATION_REQUIRED")
    if not targeted and failure in ("vendor", "evidence"):
        return "RESEARCH_REQUIRED"
    previous = evidence.parent / str(attempt - 1) / "review.json"
    if previous.exists():
        prior = json.loads(previous.read_text())
        def unresolved(item):
            return {k for k, v in item["criteria"].items() if v["status"] != "PASS"}
        if targeted and prior["outcome"] == data["outcome"] and unresolved(data) == unresolved(prior):
            return "RESEARCH_REQUIRED"
        if not targeted and prior.get("failure") == failure and unresolved(data) & unresolved(prior):
            return "RESEARCH_REQUIRED"
    return data["outcome"]
