"""Read saved reports once per decision. Never retain a snapshot across agent calls."""

from functools import cached_property
import json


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


class ReviewEvidence:
    def __init__(self, directory):
        self.directory = directory

    @cached_property
    def execution(self):
        return execution(self.directory)

    @property
    def uncertain(self):
        return self.execution in {"UNKNOWN", "PARTIAL"}

    @cached_property
    def checks_failed(self):
        return checks_failed(self.directory)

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
            yield number, route, (folder / "follow-up.json").is_file(), (folder / "retry.json").is_file()
