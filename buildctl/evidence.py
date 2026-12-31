"""Read saved reports once per decision. Never retain a snapshot across agent calls."""

from functools import cached_property
import hashlib
import json

from .handoffs import AGENT_OUTCOMES, saved_readback


def record(directory, name):
    path = directory / f"{name}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError as error:
        raise ValueError(f"Invalid JSON in {path}: {error}") from error
    if name == "checks":
        if not isinstance(data, list) or not all(isinstance(check, dict) for check in data):
            raise ValueError(f"Expected a list of check results in {path}")
    elif not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    elif name in ("validate", "review") and "criteria" in data:
        criteria = data["criteria"]
        if not isinstance(criteria, dict) or any(not isinstance(item, dict) for item in criteria.values()):
            raise ValueError(f"Invalid criterion results in {path}")
    elif name == "publication":
        entries = data.get("entries")
        shared = data.get("shared", [])
        if (not isinstance(entries, dict) or any(kind not in ("file", "directory") for kind in entries.values())
                or not isinstance(shared, list)
                or any(not isinstance(key, str) or entries.get(key) != "directory" for key in shared)):
            raise ValueError(f"Invalid publication entries or shared directories in {path}")
    elif name == "retry":
        for field in ("source_attempt", "build_attempt"):
            if field in data and (type(data[field]) is not int or data[field] < 1):
                raise ValueError(f"Invalid {field} in {path}")
    return data


def handoff_digest(evidence, stage, *context):
    """Bind structured results and the original report to their inputs."""
    report = record(evidence, stage)
    if not isinstance(report, dict) or report.get("outcome") not in AGENT_OUTCOMES[stage]:
        raise ValueError(f"Restore valid {stage} evidence in {evidence}")
    markdown = (evidence / f"{stage}.md").read_bytes()
    content = (report, hashlib.sha256(markdown).hexdigest(), context)
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()


def validation_digest(evidence, verification=None):
    return handoff_digest(evidence, "validate", verification, record(evidence, "reconciliation"))


def validation_matches(evidence, expected, verification=None):
    if expected is None:
        return not (evidence / "validate.json").exists()
    try:
        return validation_digest(evidence, verification) == expected
    except (OSError, ValueError, TypeError):
        return False


def require_validation(evidence, expected, verification=None):
    if not validation_matches(evidence, expected, verification):
        raise ValueError(f"Restore original Validator evidence in {evidence}. It conflicts with the checkpoint.")


def matches_execution(evidence, expected):
    """The recorded dispatch result must agree with the structured handoff."""
    try:
        item = record(evidence, "execute")
    except (OSError, ValueError):
        return False
    return isinstance(item, dict) and item.get("stage") == "execute" and item.get("outcome") == expected


def execution(evidence):
    return ReviewEvidence(evidence).execution


def requires_readback(evidence):
    """Each new validation of an originally uncertain operation needs fresh evidence."""
    return record(evidence, "execute").get("outcome") == "UNKNOWN"


class ReviewEvidence:
    def __init__(self, directory, *, manual_attempts=()):
        self.manual_attempts = frozenset(manual_attempts)
        self.directory = directory

    @cached_property
    def execution(self):
        operation = record(self.directory, "execute")
        if not operation:
            return None
        outcome = operation.get("outcome")
        if outcome not in AGENT_OUTCOMES["execute"]:
            return "UNKNOWN"
        if outcome != "UNKNOWN":
            return outcome
        try:
            saved = record(self.directory, "reconciliation")
            if not saved:
                return "UNKNOWN"
            return saved_readback(saved, self.validation, (self.directory / "validate.md").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # Unreadable or inconsistent readback cannot authorize writes or completion.
            return "UNKNOWN"

    @property
    def uncertain(self):
        return self.execution in {"UNKNOWN", "PARTIAL"}

    @cached_property
    def checks(self):
        return record(self.directory, "checks")

    @cached_property
    def checks_failed(self):
        return not self.checks or any(check.get("exit_code") != 0 for check in self.checks)

    @cached_property
    def validation(self):
        return record(self.directory, "validate")

    @cached_property
    def checkout(self):
        return record(self.directory, "verify").get("checkout_sha256")

    def history(self):
        """Stream newest first so loop detection can stop at the latest follow-up."""
        current = int(self.directory.name)
        for number in range(current, 0, -1):
            folder = self.directory.parent / str(number)
            route = record(folder, "routing") if number != current else {}
            if number != current and (route or (folder / "review.json").is_file() or (folder / "routing.json").exists()):
                if not isinstance(route, dict) or not route.get("route_request"):
                    raise ValueError(f"Missing route_request in {folder / 'routing.json'}")
            yield number, route, number in self.manual_attempts, (folder / "retry.json").is_file()
