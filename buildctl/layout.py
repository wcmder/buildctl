"""Paths shared by initialization, dispatch, publication and recovery."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RunLayout:
    staging: Path

    @classmethod
    def for_run(cls, state_dir, run_id):
        return cls(state_dir.resolve() / "runs" / run_id / "staging")

    @classmethod
    def from_attempt(cls, evidence):
        return cls(evidence.parent.parent)

    @property
    def root(self):
        return self.staging.parent

    @property
    def run_id(self):
        return self.root.name

    @property
    def state_dir(self):
        return self.root.parent.parent

    @property
    def state(self):
        return self.staging / "state.sqlite"

    @property
    def metadata(self):
        return self.staging / "run.json"

    @property
    def goal(self):
        return self.staging / "goal.md"

    @staticmethod
    def recommendation(evidence):
        return evidence / "solution.md"

    @property
    def summary(self):
        return self.root / "summary.md"

    @property
    def solution(self):
        return self.root / "solution.md"

    @property
    def patch(self):
        return self.root / "patch.diff"

    @property
    def attempts(self):
        return self.staging / "attempts"

    def report_links(self, role):
        return tuple(self.staging / f"{role}.{ext}" for ext in ("md", "log", "json"))

    def attempt(self, number):
        return self.attempts / str(number)

    @property
    def lock(self):
        return self.staging / "lock"

    @property
    def index(self):
        return self.staging / "patch.index"

    @property
    def repository(self):
        return self.staging / "repository"

    @property
    def references(self):
        return self.staging / "references"

    @property
    def skill(self):
        return self.staging / "skill.md"

    @property
    def plan(self):
        return self.staging / "plan.md"

    @property
    def criteria(self):
        return self.staging / "plan.json"

    @property
    def research(self):
        return self.staging / "research.md"

    @property
    def scratch_workspace(self):
        return self.staging / "workspace"

    def checkout(self, *, source, in_place, solution_only):
        if in_place:
            return Path(source)
        return self.scratch_workspace if solution_only else self.root / "workspace"

    def terminal(self, text):
        return text.replace(str(self.root) + "/", f"runs/{self.run_id}/")
