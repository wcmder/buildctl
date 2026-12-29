"""Stage and recover attempt artifacts under the run lock. SQLite commits the route."""

import shutil

from .layout import RunLayout
from . import archival, routing
from .evidence import record
from .handoffs import save
from .runner import archive_existing, redact


EXECUTION_FILES = ("execute.json", "execute.md", "reconciliation.json")
VERIFICATION_FILES = ("verified-tree", "patch.diff", "checks.json", "verify.json", "checks")
RETRY_FILES = (*VERIFICATION_FILES, "build.md", "build.json")
RETRY_BY_STAGE = {stage: route for route, stage in routing.DIRECT_RETRIES.items()}


def solution_build_dir(evidence):
    source = record(evidence, "retry").get("build_attempt")
    return RunLayout.from_attempt(evidence).attempt(source) if source is not None else evidence


def archive_research_and_plan(run, attempt):
    layout = RunLayout(run)
    evidence = layout.attempt(attempt)
    for name in ("research.md", "plan.md", "research.log", "plan.log", "research.json", "plan.json"):
        if not (run / name).exists():
            continue
        shutil.copyfile(run / name, evidence / name)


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
    run = layout.staging
    number = int(previous.name)
    following = layout.attempt(number + 1)
    archive_existing(previous, [following])
    following.mkdir()
    if feedback is not None:
        (following / "goal.md.pending").write_text(
            layout.goal.read_text() + f"\n## Follow-up after attempt {number}\n\n{redact(feedback)}\n"
        )
        save(following, "follow-up", "USER_INPUT", source_attempt=number, next_stage=stage)
    if stage in RETRY_BY_STAGE:
        stage_retry(meta, previous, following, stage)
    elif stage in {"research", "plan"}:
        archive_research_and_plan(run, number)


def publish_goal(run, evidence):
    """Publish only after checkpoint. Rename last so cleanup can be repeated."""
    layout = RunLayout(run)
    pending = evidence / "goal.md.pending"
    if pending.is_file():
        archival.archive(layout, layout.attempt(int(evidence.name) - 1))
        layout.summary.unlink(missing_ok=True)
        pending.replace(layout.goal)


def publish_review(evidence, report):
    """Promote only the response accepted by the workflow under the run lock."""
    pending = evidence / "review.pending.md"
    # Text-mode reads translate CRLF, but the gateway returns the original text.
    if pending.is_symlink() or pending.read_bytes().decode("utf-8").strip() != report.strip():
        raise ValueError("Staged review changed before publication. Resume to repeat Review.")
    pending.replace(evidence / "review.md")


def prepare_stage(meta, evidence, stage):
    """Archive artifacts that could have been staged before a failed checkpoint."""
    pending = []
    if stage == "review":
        pending = [RunLayout.from_attempt(evidence).attempt(int(evidence.name) + 1), evidence / "routing.json", evidence / "review.json",
                   evidence / "review.md", evidence / "review.pending.md", evidence / "review.log"]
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
