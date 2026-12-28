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
        lines.append("For BLOCKED or any revision verdict (including targeted retries) put the failure class alone on line 3 (implementation, design, vendor, environment, evidence), then explain. Use PLAN_REQUIRED for design errors. Prefer VALIDATION_REQUIRED when offered for a concrete check, including vendor or evidence gaps. Request research only for a specific new source. Use BLOCKED for unavailable prerequisites. On line 4 describe the specific next action and expected result.")
    return lines


def save(directory, stage, outcome, **fields):
    data = dict(stage=stage, outcome=outcome, **fields)
    path = directory / f"{stage}.json"
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n")
    temporary.replace(path)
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


def unresolved(review):
    return sorted(key for key, value in review["criteria"].items() if value["status"] != "PASS")


def retry_route(data, evidence, attempt):
    requested = data["outcome"]
    previous = evidence.parent / str(attempt - 1) / "review.json"
    if previous.exists() and not (evidence / "follow-up.json").exists():
        prior = json.loads(previous.read_text())
        same_gap = unresolved(data) == unresolved(prior)
        if same_gap and prior["outcome"] == requested:
            targeted = requested in {"VALIDATION_REQUIRED", "EXECUTION_REQUIRED"}
            if not targeted and prior.get("failure") != data["failure"]:
                return requested, "Reviewer identified a different failure class."
            implementation = requested == "CHANGES_REQUESTED" and data["failure"] == "implementation"
            if targeted or implementation:
                previous_route = previous.with_name("routing.json")
                if not previous_route.exists() or json.loads(previous_route.read_text())["outcome"] != "RESEARCH_REQUIRED":
                    return "RESEARCH_REQUIRED", "The retry left the same criteria unresolved. Investigate the cause before replanning."
            return "BLOCKED", "The same revision left the same criteria unresolved. New evidence or a changed approach is required."
    return requested, "Reviewer selected this action based on the recorded criterion evidence."
