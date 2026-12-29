"""Dispatch workflow stages and checkpoint recoverable transitions."""

import fcntl
import json
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

from .layout import RunLayout
from . import attempts, gateway, markdown_links, publication, routing
from .evidence import ReviewEvidence, execution, record, requires_readback
from .handoffs import agent_outcome, handoff, reconcile_readback, report_lines, save, verdict
from .prompts import SUMMARY_FIELDS, prompt_for, summary_prompt
from .runner import AGENT_ROLES, agent, archive_existing, collect_evidence, git, redact, snapshot, stage_label, verify
from .storage import check_state_writable, database, read_state
from .terminal import display, prompt_multiline, recovery, visible, warn
from .verification import checkout_digest, matches_verification, solution_digest


WORKFLOW_VERSION = 3


STAGE_PROGRESS = {
    "execute": "Executing the verified code against the selected target.",
    "research": "Inspecting the project and relevant references.",
    "plan": "Defining the changes and how to verify them.",
    "build": "Implementing the plan in the checkout.",
    "validate": "Checking the proposed solution against available evidence.",
    "collect": "Collecting evidence after the agent finished.",
    "verify": "Capturing the patch and running project checks.",
    "review": "Reviewing the patch and verification evidence.",
}


def workspace_has_changes(workspace):
    return bool(git(workspace, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"))


def validate_target(project, target):
    if not target or not target.strip() or redact(target) != target:
        raise ValueError("live checks require --target")
    targets = project.get("live_targets")
    if targets is not None and target not in targets:
        raise ValueError("choose a live target from " + ", ".join(targets))
    if "ssh" in project and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", target):
        raise ValueError("provide a single SSH target identifier")


def agent_model(meta, stage):
    return meta["models"][AGENT_ROLES[stage]]


def checkpoint(path, stage, attempt, detail=""):
    with database(path, f"Save {stage} checkpoint for attempt {attempt}") as db, db:
        if db.execute("UPDATE state SET stage = ?, attempt = ?, detail = ?", (stage, attempt, detail)).rowcount != 1:
            raise sqlite3.DatabaseError("Expected exactly one workflow state row")


def validation_incomplete(evidence):
    decision = record(evidence, "routing") or record(evidence, "review")
    return decision.get("outcome") == "VALIDATION_INCOMPLETE"


def state_detail(run, stage, attempt, detail):
    layout = RunLayout(run)
    evidence = layout.attempt(attempt)
    if stage == "complete":
        if validation_incomplete(evidence):
            return f"research complete, validation incomplete\n  {Path(detail).resolve()}"
        return str(Path(detail).resolve())
    if stage != "blocked":
        return detail
    if detail == "planner reported a blocker in plan.md":
        artifact = layout.plan
        detail = "planner reported a blocker"
    elif detail.startswith("validation failed"):
        artifact = evidence / "checks.json"
    else:
        artifact = evidence / "review.md"
    return f"{detail}\n  {artifact.resolve()}"


def terminal_paths(run, text):
    return RunLayout(run).terminal(text)


def valid_summary(sections):
    return isinstance(sections, dict) and all(
        isinstance(sections.get(key), str) and sections[key].strip() for key in SUMMARY_FIELDS
    )


def publish_summary(run, stage, attempt, status, sections):
    layout = RunLayout(run)
    if not valid_summary(sections):
        raise ValueError("summary requires nonempty text for " + ", ".join(SUMMARY_FIELDS))
    evidence = layout.attempt(attempt)
    return save(evidence, "summary", stage, attempt=attempt, status=status, sections=sections)


def summary_text(run, attempt, status, sections):
    layout = RunLayout(run)
    text = f"# Run {layout.run_id} · Attempt {attempt}\n\n**Status — {status}**\n"
    for key in SUMMARY_FIELDS:
        text += f"\n## {key}\n\n{sections[key].strip()}\n"
    return text


def publish_markdown(path, text, *, temporary):
    """Replace the destination only after the full UTF-8 document is written."""
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def summarize(run, meta, workspace, stage, attempt, detail):
    layout = RunLayout(run)
    evidence = layout.attempt(attempt)
    report = evidence / "summary.md"
    latest = layout.summary
    marker = evidence / "summary.json"
    status = stage.upper()
    if stage == "complete" and validation_incomplete(evidence):
        status = "RESEARCH COMPLETE — VALIDATION_INCOMPLETE"
    try:
        data = json.loads(marker.read_text())
    except (FileNotFoundError, ValueError):
        data = None
    if (not isinstance(data, dict) or data.get("status") != status or
            data.get("attempt") != attempt or data.get("outcome") != stage or
            not valid_summary(data.get("sections"))):
        print(stage_label("summary", attempt), f"[{visible(agent_model(meta, 'summary'))}]", flush=True)
        prompt = summary_prompt(run, meta, evidence, stage, attempt, status, state_detail(run, stage, attempt, detail))
        response = agent(workspace, evidence, "summary", prompt, agent_model(meta, "summary"), meta["timeout"],
              attempt=attempt, run_id=layout.run_id, standalone=meta["standalone"],
              offline=True, allow_network=False, backend_gw=meta.get("backend_gw"))
        data = publish_summary(run, stage, attempt, status, json.loads(response))
    original = summary_text(run, attempt, status, data["sections"])
    files, durable = {}, {}
    if stage == "complete":
        build = attempts.solution_build_dir(evidence) if meta["solution_only"] else None
        files = publication.destinations(run, evidence, build)
        durable = {target: source for source, target in files.items()}
    # Compare bytes so a damaged Markdown file can be repaired from valid JSON.
    for path in (report, latest):
        expected = markdown_links.render(original, files, root=layout.root, output=path.parent,
                                         historical=durable if path == report else None)
        if not path.is_file() or path.read_bytes() != expected.encode("utf-8"):
            # The public directory can contain unrelated files, including editor backups.
            with TemporaryDirectory(dir=layout.staging) as folder:
                publish_markdown(path, expected, temporary=Path(folder) / path.name)
    visible_summary = markdown_links.render(original, files, root=layout.root, output=layout.state_dir)
    display(visible_summary + layout.terminal(f"Summary: {latest}"))


def load_run(run):
    layout = RunLayout(run)
    meta = json.loads(layout.metadata.read_text())
    if not isinstance(meta, dict) or meta.get("workflow_version") != WORKFLOW_VERSION:
        raise ValueError("Unsupported run format. Reconcile any prior live changes before starting a new run.")
    if meta.get("check_mode") not in ("live", "read-only") or not layout.goal.is_file():
        raise ValueError("Run is missing its check mode or goal.md")
    if meta["check_mode"] == "live" and not meta["standalone"]:
        validate_target(meta["project"], meta["target"])
    return meta


def solution_is_current(evidence, validation):
    saved = validation.get("solution_sha256")
    return saved is not None and saved == solution_digest(attempts.solution_build_dir(evidence))


def revalidate_solution(state_path, attempt):
    checkpoint(state_path, "validate", attempt, "solution needs fresh validation")
    recovery("Solution files changed or lack a fingerprint. Repeating validation.")


def review_decision(meta, run, evidence, report):
    """Read fresh evidence after Reviewer exits and release it before the next dispatch."""
    facts = ReviewEvidence(evidence)
    if meta["solution_only"] and not solution_is_current(evidence, facts.validation):
        return None
    requested = verdict(report, routing.allowed_verdicts(meta, facts))
    if meta["solution_only"] and requested in {"PASS", "VALIDATION_INCOMPLETE"} and not any(
            line.strip() for line in report_lines(report)[2:]):
        raise ValueError("passing solution review must include the final recommendation")
    data = handoff("review", report, run, evidence, requested, validation=facts.validation)
    return routing.decide(meta, facts, data, report)


def advance_attempt(state_path, meta, evidence, stage, reason, *, feedback=None):
    number = int(evidence.name) + 1
    attempts.prepare_next(meta, evidence, stage, feedback)
    targeted = stage in attempts.RETRY_BY_STAGE
    checkpoint(state_path, stage, number, f"targeted {stage} retry" if targeted else reason)
    if targeted:
        recovery(f"Retrying {AGENT_ROLES[stage]} in attempt {number}.")
    elif feedback is None:
        recovery(f"Starting attempt {number} with {AGENT_ROLES[stage]}.")


def execute(run, *, interactive=False, resume_timeout=None):
    layout = RunLayout(run)
    meta = load_run(run)
    solution_only = meta["solution_only"]
    offline = meta.get("check_mode") == "read-only"
    live = not offline and not solution_only
    workspace = layout.checkout(source=meta["source"], in_place=meta["in_place"], solution_only=solution_only)
    lock_path = layout.lock
    if meta.get("in_place") and not solution_only:
        lock_path = Path(git(workspace, "rev-parse", "--path-format=absolute", "--git-path", "buildctl.lock").decode().strip())
    index = layout.index
    state_path = layout.state
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"another process is already running in {workspace}") from error
        if resume_timeout is not None:
            meta["timeout"] = resume_timeout
        stage, attempt, detail = read_state(state_path)
        if stage not in {"complete", "blocked"} or interactive:
            check_state_writable(state_path)
        while True:
            stage, attempt, detail = read_state(state_path)
            evidence = layout.attempt(attempt)
            attempts.publish_goal(run, evidence)
            if stage == "complete" and solution_only:
                if not solution_is_current(evidence, record(evidence, "validate")):
                    raise ValueError("Restore the validated Builder files before publishing final artifacts")
            if stage == "complete":
                publication.publish(run, evidence, attempts.solution_build_dir(evidence) if solution_only else None)
            if stage in {"complete", "blocked"}:
                try:
                    summarize(run, meta, workspace, stage, attempt, detail)
                except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
                    recovery(f"Summary unavailable ({redact(str(error))}). Retry with buildctl resume {layout.run_id}.")
                if stage == "complete" and solution_only:
                    display(terminal_paths(run, f"Final files: {layout.root}/"))
                display(terminal_paths(run, f"{stage}: {state_detail(run, stage, attempt, detail)}"))
                feedback = ""
                if interactive:
                    try:
                        feedback = prompt_multiline("Follow-up for this run: ", empty_exits=True)
                    except (EOFError, KeyboardInterrupt):
                        print()
                if not feedback:
                    return int(stage == "blocked")
                next_stage = routing.follow_up(meta, evidence, feedback)
                advance_attempt(state_path, meta, evidence, next_stage, "user follow-up", feedback=feedback)
                continue
            heading = stage_label(stage, attempt)
            if stage in AGENT_ROLES:
                heading += f" [{visible(agent_model(meta, stage))}]"
            progress = STAGE_PROGRESS[stage]
            if solution_only and stage == "build":
                progress = "Drafting the recommendation and creating deliverables."
            if solution_only and stage == "review":
                progress = "Reviewing the recommendation and validation evidence."
            print(f"{heading}\n  {progress}", flush=True)
            evidence.mkdir(parents=True, exist_ok=True)
            try:
                if not meta["standalone"] and git(workspace, "rev-parse", "HEAD").decode().strip() != meta["revision"]:
                    raise ValueError("workspace HEAD changed from the recorded base revision")
                if not solution_only and meta.get("in_place") and attempt == 1 and stage in {"research", "plan"}:
                    if workspace_has_changes(workspace):
                        raise ValueError("in-place workspace changed before build")
                attempts.prepare_stage(meta, evidence, stage)
                if live and stage == "validate" and routing.after_execution(execution(evidence)) == "collect":
                    # Executor saved a definite failure after the provisional
                    # readback checkpoint but before it could checkpoint Collect.
                    checkpoint(state_path, "collect", attempt)
                    continue
                if stage == "collect":
                    collect_evidence(workspace, Path(meta["source"]), evidence,
                                     meta["project"].get("evidence_sources", []), attempt=attempt, run_id=layout.run_id,
                                     offline=offline, backend_gw=meta.get("backend_gw"), target=meta.get("target"), phase="after")
                    checkpoint(state_path, routing.next_stage(meta, stage), attempt)
                    continue
                if stage == "verify":
                    runtime = checkout_digest(workspace)
                    tree = snapshot(workspace, index)
                    patch = git(workspace, "diff", "--binary", "--no-ext-diff", meta["revision"], tree)
                    (evidence / "patch.diff").write_bytes(patch)
                    passed = verify(
                        workspace, Path(meta["source"]), evidence, meta["project"]["checks"],
                        attempt=attempt, run_id=layout.run_id, offline=True, backend_gw=meta.get("backend_gw"),
                    )
                    if snapshot(workspace, index) != tree or checkout_digest(workspace) != runtime:
                        raise ValueError("validation changed the checkout, including ignored files")
                    (evidence / "verified-tree").write_text(tree)
                    save(evidence, "verify", "PASS" if passed else "FAIL", checkout_sha256=runtime)
                    next_stage, previous = routing.after_verify(meta, evidence, passed)
                    if previous is not None:
                        attempts.copy_execution(previous, evidence)
                        save(evidence, "reuse", "VALIDATION_REQUIRED", source_attempt=int(previous.name))
                    checkpoint(state_path, next_stage, attempt)
                    continue
                report_dir = run if stage in {"research", "plan"} else evidence
                if not meta["standalone"] and stage in {"research", "build", "validate"} and not (evidence / "evidence/before/index.json").is_file():
                    collect_evidence(workspace, Path(meta["source"]), evidence,
                                     meta["project"].get("evidence_sources", []), attempt=attempt, run_id=layout.run_id, offline=offline, backend_gw=meta.get("backend_gw"), target=meta.get("target"))
                agent_workspace = workspace
                network = not offline and stage in {"execute", "research", "validate"}
                if solution_only and stage == "build":
                    agent_workspace = evidence / "artifacts"
                    agent_workspace.mkdir(exist_ok=True)
                elif stage in {"validate", "execute"} or (network and stage == "research"):
                    agent_workspace = evidence / ("scratch" if stage == "validate" else stage + "-scratch")
                    agent_workspace.mkdir(exist_ok=True)
                if meta.get("backend_gw"):
                    gateway.connect(meta["backend_gw"])
                if (stage in {"review", "execute", "validate"} and not solution_only
                        and not matches_verification(workspace, evidence, snapshot(workspace, index))):
                    if live and ((evidence / "execute.json").exists() or (evidence / "execute.md").exists() or (evidence / "retry.json").exists()):
                        raise ValueError("checkout changed after execution. Restore the verified files before resuming")
                    checkpoint(state_path, "verify", attempt, "patch changed since validation")
                    recovery("Patch changed since validation. Repeating verification.")
                    continue
                solution_hash = None
                if solution_only and stage == "validate":
                    solution_hash = solution_digest(attempts.solution_build_dir(evidence))
                if solution_only and stage == "review" and not solution_is_current(evidence, record(evidence, "validate")):
                    revalidate_solution(state_path, attempt)
                    continue
                if stage == "validate" and requires_readback(evidence):
                    # An interrupted checkpoint may leave a prior decision in this attempt.
                    archive_existing(evidence, [evidence / "reconciliation.json"])
                if stage == "execute":
                    # Persist a read-only recovery stage before any remote side effect.
                    save(evidence, "execute", "UNKNOWN")
                    checkpoint(state_path, "validate", attempt, "execution requires independent readback")
                report = agent(
                    agent_workspace, report_dir, stage, prompt_for(stage, run, meta, attempt, evidence),
                    agent_model(meta, stage), meta["timeout"], attempt=attempt, run_id=layout.run_id,
                    standalone=meta["standalone"], backend_gw=meta.get("backend_gw"),
                    artifact_build=solution_only and stage == "build",
                    allow_network=network and not meta["standalone"],
                    offline=not network,
                )
                if stage != "review":
                    outcome = agent_outcome(stage, report)
                    if solution_hash is not None and solution_hash != solution_digest(attempts.solution_build_dir(evidence)):
                        raise ValueError("Solution files changed during validation. Resume to validate the current files.")
                    handoff(stage, report, run, evidence, outcome, solution_sha256=solution_hash)
                    if stage == "validate" and requires_readback(evidence):
                        reconcile_readback(evidence, report, outcome)
                if stage == "plan":
                    if outcome == "BLOCKED":
                        checkpoint(state_path, "blocked", attempt, "planner reported a blocker in plan.md")
                    else:
                        next_stage = routing.after_plan(meta, evidence, workspace, lambda: snapshot(workspace, index))
                        if next_stage == "validate":
                            attempts.stage_retry(meta, layout.attempt(attempt - 1), evidence, next_stage)
                            checkpoint(state_path, next_stage, attempt, "targeted validate retry")
                            recovery(f"Retrying {AGENT_ROLES[next_stage]} in attempt {attempt}.")
                        else:
                            checkpoint(state_path, next_stage, attempt)
                elif stage != "review":
                    checkpoint(state_path, routing.next_stage(meta, stage, outcome), attempt)
                elif not solution_only and not matches_verification(workspace, evidence, snapshot(workspace, index)):
                    if live:
                        raise ValueError("checkout changed during review. Restore verified files before resuming")
                    checkpoint(state_path, "verify", attempt, "patch changed during review")
                    recovery("Patch changed during review. Repeating verification.")
                else:
                    decision = review_decision(meta, run, evidence, report)
                    if decision is None:
                        revalidate_solution(state_path, attempt)
                        continue
                    # Publish only after eligibility, report validation and routing succeed.
                    attempts.publish_review(evidence, report)
                    result = decision["outcome"]
                    if result == "BLOCKED":
                        checkpoint(state_path, "blocked", attempt, decision["reason"])
                    elif result in {"PASS", "VALIDATION_INCOMPLETE"}:
                        if solution_only:
                            recommendation = "\n".join(report_lines(report)[2:]).strip()
                            if result == "VALIDATION_INCOMPLETE":
                                recommendation = "**Research complete. Validation incomplete.**\n\n" + recommendation
                            recommendation_path = layout.recommendation(evidence)
                            publish_markdown(recommendation_path, recommendation + "\n",
                                             temporary=recommendation_path.with_suffix(".md.tmp"))
                        checkpoint(state_path, "complete", attempt, str(layout.solution if solution_only else layout.patch))
                    else:
                        advance_attempt(state_path, meta, evidence, decision["next_stage"], decision["reason"])
            except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as error:
                if meta.get("backend_gw") and isinstance(error, OSError):
                    frame = error.__traceback__
                    while frame:
                        code = frame.tb_frame.f_code
                        gateway.logger.debug("Stage=%s errno=%s at %s:%d in %s", stage, error.errno,
                                             Path(code.co_filename).name, frame.tb_lineno, code.co_name)
                        frame = frame.tb_next
                # An interrupt after a committed transition must not rewind the stage.
                try:
                    with database(state_path, f"Record {stage} error") as db, db:
                        db.execute("UPDATE state SET detail = ? WHERE stage = ? AND attempt = ?",
                                   (redact(str(error)) or "interrupted", stage, attempt))
                except sqlite3.Error as save_error:
                    warn(str(save_error))
                    raise error from save_error
                if not interactive or isinstance(error, KeyboardInterrupt):
                    raise
                recovery(f"buildctl: {redact(str(error))}\n  {evidence}")
                if stage == "execute" and read_state(state_path)[0] == "validate":
                    recovery("Execution interrupted. Continuing with read-only validation.")
                    continue
                try:
                    feedback = prompt_multiline(f"Enter retry or instructions to retry {stage} (blank exits): ", empty_exits=True, retry=True)
                except (EOFError, KeyboardInterrupt):
                    return 1
                if not feedback.strip():
                    return 1
                with layout.goal.open("a") as notes:
                    notes.write(f"\n## Retry {stage} attempt {attempt}\n\n{redact(feedback)}\n")
