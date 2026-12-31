"""Paths shared by initialization, dispatch, publication and recovery."""

from dataclasses import dataclass
import os
import shlex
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
    def public_goal(self):
        return self.root / "goal.md"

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
    def scratch_workspace(self):
        return self.staging / "workspace"

    def checkout(self, *, source, in_place, solution_only):
        if in_place:
            return Path(source)
        return self.scratch_workspace if solution_only else self.root / "workspace"

    def resume_command(self):
        """Render a pasteable command for POSIX shells or PowerShell."""
        if os.name == "nt":
            directory = str(self.state_dir).replace("'", "''")
            return f"buildctl --state-dir '{directory}' resume {self.run_id}"
        return shlex.join(["buildctl", "--state-dir", str(self.state_dir), "resume", self.run_id])

    def terminal(self, text):
        prefix = f"runs/{self.run_id}/"
        return text.replace(str(self.root) + os.sep, prefix).replace(self.root.as_posix() + "/", prefix)
