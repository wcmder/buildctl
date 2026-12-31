"""Stage and recover attempt artifacts under the run lock. SQLite commits the route."""

from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from .layout import RunLayout
from . import archival, routing
from .evidence import matches_execution, record
from .handoffs import save
from .storage import latest_execution
from .verification import verified_identity
from .runner import archive_existing, redact


EXECUTION_FILES = ("execute.json", "execute.md", "reconciliation.json")
VERIFICATION_FILES = ("verified-tree", "patch.diff", "checks.json", "verify.json", "checks")
RETRY_FILES = (*VERIFICATION_FILES, "build.md", "build.json")
RETRY_BY_STAGE = {stage: route for route, stage in routing.DIRECT_RETRIES.items()}


def solution_build_dir(evidence):
    source = record(evidence, "retry").get("build_attempt")
    return RunLayout.from_attempt(evidence).attempt(source) if source is not None else evidence


def require_reports(layout, research_owner, plan_owner):
    """Require the reports from the producing attempts recorded in SQLite."""
    for role, owner in (("research", research_owner), ("plan", plan_owner)):
        if owner is None:
            continue
        folder = layout.attempt(owner)
        for ext in ("md", "json"):
            source = folder / f"{role}.{ext}"
            if source.is_symlink() or not source.is_file():
                raise ValueError(f"Incomplete {role} evidence in {folder}. Restore {source.name} before resuming.")


def require_readback(evidence):
    archive_existing(evidence, [evidence / "execute.json", evidence / "reconciliation.json"])
    save(evidence, "execute", "UNKNOWN")


def inherited_execution(source, destination):
    """A copy can carry forward only the outcome committed for its source."""
    number = int(source.name)
    last = latest_execution(RunLayout.from_attempt(source).state, number)
    if not last or last.attempt != number:
        raise ValueError(f"Missing execution checkpoint for {source}. Require independent readback.")
    if verified_identity(source) != last.identity or verified_identity(destination) != last.identity:
        raise ValueError(f"Cannot inherit conflicting verification evidence from {source}")
    if matches_execution(destination, last.outcome):
        return last.outcome, last.identity
    require_readback(destination)
    return "UNKNOWN", last.identity


def copy_execution(source, destination):
    for name in EXECUTION_FILES:
        if (source / name).is_file():
            shutil.copyfile(source / name, destination / name)


def stage_retry(meta, previous, following, stage):
    """Copy only the evidence needed by the destination stage."""
    fields = {}
    if meta["solution_only"]:
        fields["build_attempt"] = int(solution_build_dir(previous).name)
    else:
        if stage == "validate":
            copy_execution(previous, following)
        for name in RETRY_FILES:
            if name == "checks":
                shutil.copytree(previous / name, following / name)
            else:
                shutil.copyfile(previous / name, following / name)
    save(following, "retry", RETRY_BY_STAGE[stage], source_attempt=int(previous.name), **fields)


def prepare_next(meta, previous, stage, feedback=None):
    """Prepare a successor without changing the committed goal or attempt."""
    layout = RunLayout.from_attempt(previous)
    number = int(previous.name)
    following = layout.attempt(number + 1)
    archive_existing(previous, [following])
    following.mkdir()
    if feedback is not None:
        (following / "goal.md.pending").write_text(
            layout.goal.read_text(encoding="utf-8") + f"\n## Follow-up after attempt {number}\n\n{redact(feedback)}\n", encoding="utf-8"
        )
        save(following, "follow-up", "USER_INPUT", source_attempt=number, next_stage=stage)
    if stage in RETRY_BY_STAGE:
        stage_retry(meta, previous, following, stage)


def sync_public_goal(layout, evidence):
    """Repair the run-root copy without using it as workflow input."""
    if "goal.md" in record(evidence, "publication").get("entries", {}):
        # An earlier run may already have published a Builder file with this name.
        return
    goal = layout.goal.read_bytes()
    target = layout.public_goal
    if not target.is_symlink() and target.is_file() and target.read_bytes() == goal:
        return
    with TemporaryDirectory(dir=layout.staging) as temporary:
        staged = Path(temporary) / target.name
        staged.write_bytes(goal)
        staged.replace(target)


def publish_goal(run, evidence):
    """Publish only after checkpoint. Rename last so cleanup can be repeated."""
    layout = RunLayout(run)
    pending = evidence / "goal.md.pending"
    if pending.is_file():
        archival.archive(layout, layout.attempt(int(evidence.name) - 1))
        layout.summary.unlink(missing_ok=True)
        pending.replace(layout.goal)
    sync_public_goal(layout, evidence)


def publish_review(evidence, report, stage="review"):
    """Promote only the response accepted by the workflow under the run lock."""
    pending = evidence / f"{stage}.pending.md"
    # Text-mode reads translate CRLF, but the gateway returns the original text.
    if pending.is_symlink() or pending.read_bytes().decode("utf-8").strip() != report.strip():
        raise ValueError(f"Staged {stage} changed before publication. Resume to repeat {stage}.")
    pending.replace(evidence / f"{stage}.md")


def prepare_stage(meta, evidence, stage):
    """Archive artifacts that could have been staged before a failed checkpoint."""
    pending = []
    if stage in {"review", "followup"}:
        pending = [RunLayout.from_attempt(evidence).attempt(int(evidence.name) + 1), evidence / "routing.json"]
        for role in (("review", "followup") if stage == "review" else ("followup",)):
            pending.extend(evidence / f"{role}.{ext}" for ext in ("json", "md", "pending.md", "log", "jsonl"))
        if meta["solution_only"]:
            snapshot = RunLayout.recommendation(evidence)
            pending.extend((snapshot, snapshot.with_suffix(".md.tmp")))
    if stage == "verify":
        pending.extend(evidence / name for name in VERIFICATION_FILES)
    if not meta["solution_only"] and meta["check_mode"] == "live" and stage in {"plan", "verify"}:
        pending.extend(evidence / name for name in ("retry.json", "reuse.json", *EXECUTION_FILES))
        if stage == "plan":
            # A readback escalation can copy the entire verified build before committing.
            pending.extend(evidence / name for name in RETRY_FILES)
    archive_existing(evidence, pending)
