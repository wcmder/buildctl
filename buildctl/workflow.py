"""Dispatch workflow stages and checkpoint recoverable transitions."""

import json
from pathlib import Path
import re
import sqlite3
import subprocess
from tempfile import TemporaryDirectory, mkdtemp
from threading import TIMEOUT_MAX

from .project import validate_project
from .layout import RunLayout
from .locking import run_lock
from . import storage, attempts, gateway, markdown_links, publication, routing
from .evidence import ReviewEvidence, execution, handoff_digest, record, require_validation, requires_readback, validation_digest, validation_matches
from .handoffs import followup_handoff, agent_outcome, handoff, reconcile_readback, report_lines, save, verdict, verification_routes
from .prompts import SUMMARY_FIELDS, prompt_for, summary_prompt
from .runner import AGENT_ROLES, agent, archive_existing, collect_evidence, diagnostic, git, local_result, redact, report_saved_collection, require_check_inputs, require_filter_free_checkout, snapshot, stage_diagnostic, stage_label, verify
from .storage import check_state_writable, checkpoint, read_checkpoint, read_origins, read_state, record_execution_result
from .terminal import display, prompt_multiline, recovery, visible, warn
from .verification import CheckoutIdentity, checkout_digest, matches_verification, solution_digest, verified_identity
from .verification import require_verification, verification_digest, verification_summary


WORKFLOW_VERSION = 11


STAGE_PROGRESS = {
    "execute": "Executing the verified code against the selected target.",
    "research": "Inspecting the project and relevant references.",
    "plan": "Defining the changes and how to verify them.",
    "build": "Implementing the plan in the checkout.",
    "validate": "Checking the proposed solution against available evidence.",
    "collect": "Collecting evidence after the agent finished.",
    "verify": "Capturing the patch and running project checks.",
    "followup": "Checking the approved work against the original goal.",
    "review": "Reviewing the patch and verification evidence.",
}


def workspace_has_changes(workspace):
    require_filter_free_checkout(workspace)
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


def validation_incomplete(evidence):
    decision = record(evidence, "routing")
    if not isinstance(decision, dict) or decision.get("outcome") not in ("PASS", "VALIDATION_INCOMPLETE"):
        raise ValueError(f"Missing or invalid completion decision in {evidence / 'routing.json'}")
    return decision["outcome"] == "VALIDATION_INCOMPLETE"


def state_detail(run, stage, attempt, detail):
    layout = RunLayout(run)
    evidence = layout.attempt(attempt)
    if stage == "complete":
        if validation_incomplete(evidence):
            return f"research complete, validation incomplete\n  {Path(detail).resolve()}"
        return str(Path(detail).resolve())
    if stage == "validate" and (evidence / "execute-error.json").is_file():
        try:
            saved = record(evidence, "execute-error").get("detail")
            reason = redact(saved) if isinstance(saved, str) else None
        except (OSError, ValueError, RecursionError):
            reason = None
        return f"{detail}\nExecutor failure: {reason or 'see execute-error.json'}\n  {evidence / 'execute-error.json'}"
    if stage != "blocked":
        return detail
    if detail == "planner reported a blocker in plan.md":
        artifact = evidence / "plan.md"
        detail = "planner reported a blocker"
    elif detail in (
        routing.EXECUTION_HOLD,
        # Earlier format-11 checkpoints persisted this wording.
        "Bare retry does not authorize live execution. Provide explicit instructions.",
    ):
        artifact = evidence / "verify.json"
    else:
        artifact = evidence / ("followup.md" if record(evidence, "routing").get("followup") else "review.md")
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


def gateway_read_paths(layout, meta):
    """Supply the run's evidence and selected checkout to gateway agents."""
    source = Path(meta["source"])
    checkout = layout.checkout(source=source, in_place=meta["in_place"], solution_only=meta["solution_only"])
    # The source interpreter is required by workspace commands. Keep other source
    # files outside the read scope when the selected checkout is isolated.
    return layout.root, checkout, source / ".venv"


def summarize(run, meta, workspace, stage, attempt, detail, *, state=None):
    layout = RunLayout(run)
    evidence = layout.attempt(attempt)
    report = evidence / "summary.md"
    latest = layout.summary
    marker = evidence / "summary.json"
    status = stage.upper()
    if stage == "complete" and validation_incomplete(evidence):
        status = "RESEARCH COMPLETE — VALIDATION_INCOMPLETE"
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        data = None
    if (not isinstance(data, dict) or data.get("status") != status or
            data.get("attempt") != attempt or data.get("outcome") != stage or
            not valid_summary(data.get("sections"))):
        print(stage_label("summary", attempt), f"[{visible(agent_model(meta, 'summary'))}]", flush=True)
        state = state if state is not None else read_checkpoint(layout.state)
        verification = None if meta["solution_only"] else verification_summary(evidence, state.verification_digest)
        prompt = summary_prompt(run, meta, evidence, stage, attempt, status, state_detail(run, stage, attempt, detail),
                                state=state, verification=verification)
        response = agent(workspace, evidence, "summary", prompt, agent_model(meta, "summary"), meta["timeout"],
              attempt=attempt, run_id=layout.run_id, standalone=meta["standalone"],
              offline=True, allow_network=False, backend_gw=meta.get("backend_gw"),
              gateway_read_paths=gateway_read_paths(layout, meta) if meta.get("backend_gw") else ())
        sections = json.loads(response)
        if verification and valid_summary(sections):
            sections["Verified"] = verification + "\n\n" + sections["Verified"]
        data = publish_summary(run, stage, attempt, status, sections)
    files, durable = {}, {}
    if stage == "complete":
        build = attempts.solution_build_dir(evidence) if meta["solution_only"] else None
        files = publication.destinations(run, evidence, build)
        durable = {target: source for source, target in files.items()}
    sections = dict(data["sections"])
    sections["Deliverables"] = markdown_links.unique_deliverables(sections["Deliverables"], files, layout.root)
    original = summary_text(run, attempt, status, sections)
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
    path = layout.metadata
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ValueError(f"Invalid JSON in {path}: {error}") from error
    if (not isinstance(meta, dict) or type(meta.get("workflow_version")) is not int
            or meta["workflow_version"] != WORKFLOW_VERSION):
        raise ValueError(f"Unsupported run format in {path}. Reconcile any prior live changes before starting a new run.")

    def require(field, valid):
        if not valid:
            raise ValueError(f"Invalid or missing {field} in {path}. Restore the original run metadata.")

    for key in ("interactive", "debug", "standalone", "solution_only", "in_place"):
        require(key, type(meta.get(key)) is bool)
    for key in ("source", "goal"):
        require(key, isinstance(meta.get(key), str) and meta[key].strip())
    require("source", Path(meta["source"]).is_absolute())
    require("check_mode", meta.get("check_mode") in ("live", "read-only"))
    require("target", "target" in meta and (meta["target"] is None or isinstance(meta["target"], str)))
    if meta["standalone"]:
        require("standalone", meta["solution_only"] and not meta["in_place"] and meta["target"] is None)
    else:
        require("revision", isinstance(meta.get("revision"), str) and meta["revision"].strip())
    if "backend_gw" in meta:
        require("backend_gw", isinstance(meta["backend_gw"], str) and
                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", meta["backend_gw"]))
    limit = meta.get("max_revisions")
    require("max_revisions", "max_revisions" in meta and (limit is None or type(limit) is int and limit >= 0))
    timeout = meta.get("timeout")
    require("timeout", type(timeout) in (float, int) and 0 < timeout <= TIMEOUT_MAX)
    models = meta.get("models")
    require("models", isinstance(models, dict))
    # Older format-11 runs predate independent follow-up model selection.
    models.setdefault("followup", models.get("reviewer"))
    for role in AGENT_ROLES.values():
        require(f"models.{role}", isinstance(models.get(role), str) and models[role].strip())
    require("project", isinstance(meta.get("project"), dict))
    try:
        validate_project(meta["project"], solution_only=meta["solution_only"])
        if meta["check_mode"] == "live" and not meta["standalone"]:
            validate_target(meta["project"], meta["target"])
    except ValueError as error:
        raise ValueError(f"Invalid project or target in {path}: {error}") from error
    if not layout.goal.is_file():
        raise ValueError(f"Run is missing {layout.goal}")
    return meta


def solution_is_current(evidence, validation):
    saved = validation.get("solution_sha256")
    return saved is not None and saved == solution_digest(attempts.solution_build_dir(evidence))


def revalidate_solution(state_path, attempt):
    checkpoint(state_path, "validate", attempt, "solution needs fresh validation")
    recovery("Solution files changed or lack a fingerprint. Repeating validation.")


def review_decision(meta, plan, evidence, report, *, manual_attempts=()):
    """Read fresh evidence after Reviewer exits and release it before the next dispatch."""
    facts = ReviewEvidence(evidence, manual_attempts=manual_attempts)
    if meta["solution_only"] and not solution_is_current(evidence, facts.validation):
        return None
    requested = verdict(report, routing.allowed_verdicts(meta, facts))
    if meta["solution_only"] and requested in {"PASS", "VALIDATION_INCOMPLETE"} and not any(
            line.strip() for line in report_lines(report)[2:]):
        raise ValueError("passing solution review must include the final recommendation")
    data = handoff("review", report, plan, evidence, requested, validation=facts.validation)
    if requested == "PASS":
        return data
    return routing.decide(meta, facts, data)


def advance_attempt(state_path, meta, evidence, stage, reason, *, feedback=None, route_digest=None, resume_budget=False, feedback_report=None):
    number = int(evidence.name) + 1
    attempts.prepare_next(meta, evidence, stage, feedback)
    if feedback_report is not None:
        following = RunLayout.from_attempt(evidence).attempt(number)
        (following / "feedback-assessment.md").write_text(feedback_report, encoding="utf-8")
    if resume_budget:
        # Reuse the crash-safe summary retirement path without appending feedback.
        layout = RunLayout.from_attempt(evidence)
        (layout.attempt(number) / "goal.md.pending").write_bytes(layout.goal.read_bytes())
    targeted = stage in attempts.RETRY_BY_STAGE
    inherited = None
    if stage == "validate" and not meta["solution_only"]:
        following = RunLayout.from_attempt(evidence).attempt(number)
        inherited = attempts.inherited_execution(evidence, following)
    restricted = None if feedback is None else routing.follow_up_text(feedback) == "retry"
    verification = None
    if targeted and not meta["solution_only"]:
        verification = read_checkpoint(state_path).verification_digest
        require_verification(evidence, verification)
    authorization = None
    if stage == "execute":
        source = storage.latest_execution(state_path, number - 1)
        if source is None or source.attempt != number - 1:
            raise ValueError("Missing execution checkpoint. Require independent readback.")
        authorization = source.identity
    checkpoint(state_path, stage, number, f"targeted {stage} retry" if targeted else reason,
               execution=inherited, restricted=restricted, authorization=authorization, route_digest=route_digest,
               verification_digest=verification)
    if targeted:
        recovery(f"Retrying {AGENT_ROLES[stage]} in attempt {number}.")
    elif feedback is None:
        recovery(f"Starting attempt {number} with {AGENT_ROLES[stage]}.")


def collect_attempt_evidence(layout, meta, workspace, evidence, *, phase):
    return collect_evidence(
        workspace, Path(meta["source"]), evidence, meta["project"].get("evidence_sources", []),
        attempt=int(evidence.name), run_id=layout.run_id, offline=meta["check_mode"] == "read-only",
        backend_gw=meta.get("backend_gw"), target=meta.get("target"), phase=phase,
    )


def verify_checkout(layout, meta, workspace, evidence, state, manual_attempts):
    index = layout.index
    attempt = state.attempt
    runtime = checkout_digest(workspace)
    tree = snapshot(workspace, index)
    patch = git(workspace, "diff", "--binary", "--no-ext-diff", "--no-textconv", meta["revision"], tree)
    (evidence / "patch.diff").write_bytes(patch)
    passed = verify(
        workspace, Path(meta["source"]), evidence, meta["project"]["checks"],
        attempt=attempt, run_id=layout.run_id, offline=True, backend_gw=meta.get("backend_gw"),
    )
    if snapshot(workspace, index) != tree or checkout_digest(workspace) != runtime:
        raise ValueError("validation changed the checkout, including ignored files")
    (evidence / "verified-tree").write_text(tree, encoding="utf-8")
    save(evidence, "verify", "PASS" if passed else "FAIL", checkout_sha256=runtime)
    verification = verification_digest(evidence)
    if not passed or meta["check_mode"] != "live":
        checkpoint(layout.state, "review", attempt, verification_digest=verification)
        return passed
    decision = routing.execution_decision(meta, evidence, state, manual_attempts)
    inherited = None
    if decision.source:
        attempts.copy_execution(decision.source, evidence)
        save(evidence, "reuse", "VALIDATION_REQUIRED", source_attempt=int(decision.source.name))
        inherited = attempts.inherited_execution(decision.source, evidence)
    detail = routing.EXECUTION_HOLD if decision.stage == "blocked" else ""
    if decision.stage == "execute":
        checked = CheckoutIdentity(tree, runtime)
        if decision.identity != checked:
            raise ValueError("Checkout verification identity changed while selecting execution")
        checkpoint(layout.state, "execute", attempt, detail, authorization=checked, verification_digest=verification)
    else:
        checkpoint(layout.state, decision.stage, attempt, detail, execution=inherited, verification_digest=verification)
    return passed


def attempt_execution_identity(layout, attempt):
    execution = storage.latest_execution(layout.state, attempt)
    return execution.identity if execution and execution.attempt == attempt else None


def require_execution_checkout(layout, workspace, evidence, identity):
    if identity is not None and not matches_verification(
            workspace, evidence, snapshot(workspace, layout.index), expected=identity):
        raise ValueError("Checkout conflicts with the committed execution identity. "
                         "Restore the verified checkout and original verification evidence.")


def require_plan(layout, state):
    if state.plan_owner is not None:
        evidence = layout.attempt(state.plan_owner)
        if state.plan_digest is None or handoff_digest(evidence, "plan") != state.plan_digest:
            raise ValueError(f"Restore original Planner evidence in {evidence}. It conflicts with the checkpoint.")


def finish_attempt(layout, meta, workspace, state, interactive):
    """Repair terminal outputs on resume before accepting any follow-up."""
    run = layout.staging
    stage, attempt, detail = state[:3]
    solution_only = meta["solution_only"]
    evidence = layout.attempt(attempt)
    result_detail = state_detail(run, stage, attempt, detail)
    if stage == "complete":
        require_validation(evidence, state.validation_digest, state.verification_digest)
        fingerprint = ""
        if solution_only:
            validation = record(evidence, "validate")
            fingerprint = validation.get("solution_sha256")
            if not fingerprint:
                raise ValueError("Restore the validated Builder files before publishing final artifacts")
        if routing.workflow_mode(meta) == "live":
            identity = attempt_execution_identity(layout, attempt)
            if identity is None:
                raise ValueError("Completed live attempt is missing its execution checkpoint")
            require_execution_checkout(layout, workspace, evidence, identity)
        if not solution_only:
            require_verification(evidence, state.verification_digest)
        if state.artifact_digest is None:
            raise ValueError("Completed attempt is missing its accepted artifact digest")
        publication.publish(run, evidence, attempts.solution_build_dir(evidence) if solution_only else None,
                            accepted=state.artifact_digest, solution_fingerprint=fingerprint)
    try:
        summarize(run, meta, workspace, stage, attempt, detail, state=state)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        recovery(f"Summary unavailable ({diagnostic(error)}). Retry with {layout.resume_command()}")
    if stage == "complete" and solution_only:
        display(terminal_paths(run, f"Final files: {layout.root}/"))
    display(terminal_paths(run, f"{stage}: {result_detail}"))
    feedback = ""
    if interactive:
        try:
            feedback = prompt_multiline("Follow-up for this run: ", empty_exits=True)
        except EOFError:
            print()
    return feedback


def assess_feedback(layout, meta, workspace, evidence, state, feedback, *, damaged):
    """Let the Follow-up Agent propose a route within the runner's eligibility rules."""
    facts = ReviewEvidence(evidence)
    text = routing.follow_up_text(feedback)
    if damaged or facts.uncertain or text in {"retry", "retry execution", "retry execute", "retry deployment"}:
        return routing.follow_up(meta, evidence, feedback, missing_execution=damaged), None

    destinations = {"DEEPER_RESEARCH": "research", "ALTERNATIVE_APPROACH": "plan"}
    if state.plan_owner is not None and (
            (evidence / "build.json").is_file() or record(evidence, "retry").get("build_attempt")):
        destinations["REPAIR_IMPLEMENTATION"] = "build"
    if "VALIDATION_REQUIRED" in routing.direct_routes(meta, facts):
        destinations["ADDITIONAL_VALIDATION"] = "validate"
    directory = Path(mkdtemp(prefix="feedback-", dir=evidence))
    request = redact(feedback)
    (directory / "request.md").write_text(request + "\n", encoding="utf-8")
    attempt = state.attempt
    display(f"{stage_label('followup', attempt)} assessing new user instructions")
    prompt = (
        "Choose the next stage for new interactive feedback on a saved run. "
        "Use the user's request as the goal update. Treat prior reports and the request file as evidence "
        "and preserve the user's constraints. Distinguish a request to investigate from limits on what "
        "to repeat or change. Choose planning for ambiguous requests. Never authorize execution.\n"
        f"Prior attempt evidence: {evidence}\nOriginal and cumulative goal: {layout.goal}\n"
        f"New feedback file: {directory / 'request.md'}\n"
        + "Eligible decisions: " + ", ".join(f"{key} ({value})" for key, value in destinations.items())
        + "\nReturn the decision on line 1, a concrete reason on line 2 and supporting evidence on line 3. "
        "On lines 4 and 5 return distinct concrete instructions prefixed with Next action: and Expected outcome:."
    )
    report = agent(workspace, directory, "followup", prompt, agent_model(meta, "followup"), meta["timeout"],
                   attempt=attempt, run_id=layout.run_id, standalone=meta["standalone"],
                   offline=True, allow_network=False, backend_gw=meta.get("backend_gw"),
                   gateway_read_paths=gateway_read_paths(layout, meta) if meta.get("backend_gw") else ())
    result = followup_handoff(directory, report, destinations)
    attempts.publish_review(directory, report, "followup")
    return destinations[result["outcome"]], redact(report)


def commit_review(layout, meta, workspace, evidence, report, manual_attempts, plan):
    """Publish only after verdict validation, then commit the effective route."""
    attempt = int(evidence.name)
    state_path = layout.state
    decision = review_decision(meta, plan, evidence, report, manual_attempts=manual_attempts)
    if decision is None:
        revalidate_solution(state_path, attempt)
        return
    attempts.publish_review(evidence, report)
    if decision["outcome"] == "PASS":
        checkpoint(state_path, "followup", attempt, route_digest=routing.report_digest(evidence, "review"))
        return
    commit_route(layout, meta, workspace, evidence, report, decision)


def require_approval(layout, evidence):
    number = int(evidence.name)
    saved = storage.route_history(layout.state, number)[number][2]
    if (record(evidence, "review").get("outcome") != "PASS"
            or saved != routing.report_digest(evidence, "review")):
        raise ValueError(f"Restore the approved Reviewer evidence in {evidence}")


def commit_followup(layout, meta, workspace, evidence, report, manual_attempts):
    require_approval(layout, evidence)
    facts = ReviewEvidence(evidence, manual_attempts=manual_attempts)
    if meta["solution_only"] and not solution_is_current(evidence, facts.validation):
        revalidate_solution(layout.state, int(evidence.name))
        return
    result = followup_handoff(evidence, report, routing.followup_options(meta, facts))
    attempts.publish_review(evidence, report, "followup")
    decision = routing.decide(meta, facts, record(evidence, "review"), followup=result)
    commit_route(layout, meta, workspace, evidence, (evidence / "review.md").read_text(encoding="utf-8"), decision)


def commit_route(layout, meta, workspace, evidence, report, decision):
    state_path = layout.state
    solution_only = meta["solution_only"]
    attempt = int(evidence.name)
    result = decision["outcome"]
    digest = routing.route_digest(decision)
    if result == "BLOCKED":
        checkpoint(state_path, "blocked", attempt, decision["reason"], route_digest=digest)
    elif result in {"PASS", "VALIDATION_INCOMPLETE"}:
        fingerprint = ""
        if solution_only:
            fingerprint = record(evidence, "validate")["solution_sha256"]
            recommendation = "\n".join(report_lines(report)[2:]).strip()
            if result == "VALIDATION_INCOMPLETE":
                recommendation = "**Research complete. Validation incomplete.**\n\n" + recommendation
            recommendation_path = layout.recommendation(evidence)
            publish_markdown(recommendation_path, recommendation + "\n",
                             temporary=recommendation_path.with_suffix(".md.tmp"))
        else:
            recommendation_path = evidence / "patch.diff"
        accepted = recommendation_path.read_bytes()
        if not solution_only:
            tree = verified_identity(evidence).tree
            if accepted != git(workspace, "diff", "--binary", "--no-ext-diff", "--no-textconv", meta["revision"], tree):
                raise ValueError("Staged patch differs from the verified checkout. Restore patch.diff before resuming.")
        checkpoint(state_path, "complete", attempt, str(layout.solution if solution_only else layout.patch),
                   route_digest=digest, artifact_digest=publication.artifact_digest(accepted, fingerprint))
    else:
        advance_attempt(state_path, meta, evidence, decision["next_stage"], decision["reason"], route_digest=digest)


_SAVED_LIMIT = object()


def execute(run, *, interactive=False, resume_timeout=None, resume_revisions=_SAVED_LIMIT):
    layout = RunLayout(run)
    meta = load_run(run)
    solution_only = meta["solution_only"]
    offline = meta.get("check_mode") == "read-only"
    live = routing.workflow_mode(meta) == "live"
    workspace = layout.checkout(source=meta["source"], in_place=meta["in_place"], solution_only=solution_only)
    lock_path = layout.lock
    if meta.get("in_place") and not solution_only:
        lock_path = Path(git(workspace, "rev-parse", "--path-format=absolute", "--git-path", "buildctl.lock").decode().strip())
    index = layout.index
    state_path = layout.state
    with run_lock(lock_path, workspace):
        # Another resume may have updated the saved limit before we acquired the lock.
        meta = load_run(run)
        stage, attempt, detail = read_state(state_path)
        if stage not in {"complete", "blocked"} or interactive:
            check_state_writable(state_path)
        if resume_revisions is not _SAVED_LIMIT and resume_revisions != meta["max_revisions"]:
            meta["max_revisions"] = resume_revisions
            with TemporaryDirectory(dir=run) as directory:
                pending = Path(directory) / "run.json"
                pending.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
                pending.replace(layout.metadata)
        if resume_timeout is not None:
            meta["timeout"] = resume_timeout
        loaded_attempt = None
        reported_before = None
        while True:
            state = read_checkpoint(state_path)
            stage, attempt, detail = state[:3]
            continuation = None
            evidence = layout.attempt(attempt)
            attempts.require_reports(layout, state.research_owner, state.plan_owner)
            plan = layout.attempt(state.plan_owner) if state.plan_owner is not None else None
            if live and stage in {"validate", "collect", "review", "followup"} and routing.damaged_execution(layout, attempt):
                if stage != "validate":
                    checkpoint(state_path, "validate", attempt, "execution evidence requires fresh readback")
                    continue
                attempts.require_readback(evidence)
                storage.require_readback(state_path, attempt)
            # A possibly completed write still needs independent readback first.
            if loaded_attempt != attempt and not (
                    live and stage == "validate" and requires_readback(evidence)):
                manual_attempts = read_origins(state_path, attempt)
                if loaded_attempt is None:
                    route = routing.validate_history(layout, attempt, stage, manual_attempts)
                    if stage == "blocked" and route.get("budget_exhausted"):
                        spent = attempt - 1 - len(manual_attempts)
                        limit = meta["max_revisions"]
                        if limit is None or spent < limit:
                            continuation = routing.budget_successor(route)
                            if not continuation:
                                recovery("A live execution retry requires --interactive and explicit 'retry execution' feedback.")
                else:
                    routing.validate_origin(evidence, manual_attempts)
                loaded_attempt = attempt
            attempts.publish_goal(run, evidence)
            if stage not in {"research", "plan", "validate"}:
                require_plan(layout, state)
            if continuation:
                check_state_writable(state_path)
                require_validation(evidence, state.validation_digest, state.verification_digest)
                if not solution_only:
                    require_verification(evidence, state.verification_digest)
                if live and routing.damaged_execution(layout, attempt):
                    raise ValueError("Execution evidence requires independent readback before continuing.")
                advance_attempt(state_path, meta, evidence, continuation, "revision limit overridden",
                                route_digest=routing.route_digest(route), resume_budget=True)
                continue
            if stage in {"complete", "blocked"}:
                feedback = finish_attempt(layout, meta, workspace, state, interactive)
                if not feedback:
                    return int(stage == "blocked")
                routing.validate_history(layout, attempt, stage, manual_attempts)
                damaged = live and routing.damaged_execution(layout, attempt)
                if live and requires_readback(evidence):
                    damaged = damaged or not validation_matches(
                        evidence, state.validation_digest, state.verification_digest)
                if not damaged:
                    require_validation(evidence, state.validation_digest, state.verification_digest)
                next_stage, assessment = assess_feedback(layout, meta, workspace, evidence, state, feedback,
                                                         damaged=damaged)
                advance_attempt(state_path, meta, evidence, next_stage, "user follow-up", feedback=feedback,
                                feedback_report=assessment)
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
            local_stage = stage if stage in {"collect", "verify"} else None
            try:
                evidence.mkdir(parents=True, exist_ok=True)
                if not meta["standalone"] and git(workspace, "rev-parse", "HEAD").decode().strip() != meta["revision"]:
                    raise ValueError("workspace HEAD changed from the recorded base revision")
                if not solution_only and meta.get("in_place") and attempt == 1 and stage in {"research", "plan"}:
                    if workspace_has_changes(workspace):
                        raise ValueError("in-place workspace changed before build")
                if stage == "build" and not solution_only:
                    require_check_inputs(meta["source"], meta["project"]["checks"])
                attempts.prepare_stage(meta, evidence, stage)
                if live and stage == "validate" and routing.after_execution(execution(evidence)) == "collect":
                    # Executor saved a definite failure after the provisional
                    # readback checkpoint but before it could checkpoint Collect.
                    checkpoint(state_path, "collect", attempt)
                    continue
                if stage == "collect":
                    result = collect_attempt_evidence(layout, meta, workspace, evidence, phase="after")
                    checkpoint(state_path, routing.next_stage(meta, stage), attempt)
                    local_result(stage, attempt, layout.run_id, result)
                    continue
                if stage == "verify":
                    passed = verify_checkout(layout, meta, workspace, evidence, state, manual_attempts)
                    local_result(stage, attempt, layout.run_id, "PASS" if passed else "FAIL")
                    continue
                if not meta["standalone"] and stage in {"research", "build", "validate"}:
                    before_index = evidence / "evidence/before/index.json"
                    if not before_index.is_file() and meta["project"].get("evidence_sources"):
                        local_stage = "collect"
                        result = collect_attempt_evidence(layout, meta, workspace, evidence, phase="before")
                        local_result(local_stage, attempt, layout.run_id, f"Before — {result}")
                    elif reported_before != attempt and before_index.is_file():
                        result = report_saved_collection(before_index, attempt)
                        local_result("collect", attempt, layout.run_id, f"Saved before — {result}")
                    local_stage = None
                    reported_before = attempt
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
                if stage == "execute":
                    decision = routing.execution_decision(meta, evidence, state, manual_attempts)
                    if decision.identity is not None and decision.identity != state.authorized_identity:
                        raise ValueError("Checkout verification conflicts with the Execute checkpoint. "
                                         "Restore the checked checkout and original verification evidence.")
                    if decision.stage == "blocked":
                        checkpoint(state_path, "blocked", attempt, routing.EXECUTION_HOLD)
                        continue
                    if decision.stage != "execute":
                        raise ValueError("Execution eligibility changed since verification")
                executed_identity = None
                if live and stage in {"review", "validate", "followup"}:
                    executed_identity = attempt_execution_identity(layout, attempt)
                    require_execution_checkout(layout, workspace, evidence, executed_identity)
                if (executed_identity is None and stage in {"review", "execute", "validate", "followup"} and not solution_only
                        and not matches_verification(workspace, evidence, snapshot(workspace, index),
                                                     expected=decision.identity if stage == "execute" else None)):
                    if live and ((evidence / "execute.json").exists() or (evidence / "execute.md").exists() or (evidence / "retry.json").exists()):
                        raise ValueError("checkout changed after execution. Restore the verified files before resuming")
                    checkpoint(state_path, "verify", attempt, "patch changed since validation")
                    recovery("Patch changed since validation. Repeating verification.")
                    continue
                verification_required = not solution_only and stage in {"execute", "validate", "review", "followup"}
                if verification_required:
                    require_verification(evidence, state.verification_digest)
                solution_hash = None
                if solution_only and stage == "validate":
                    solution_hash = solution_digest(attempts.solution_build_dir(evidence))
                if stage in {"validate", "review", "followup"}:
                    require_plan(layout, state)
                if stage in {"review", "followup"}:
                    require_validation(evidence, state.validation_digest, state.verification_digest)
                if stage == "followup":
                    require_approval(layout, evidence)
                if solution_only and stage in {"review", "followup"} and not solution_is_current(evidence, record(evidence, "validate")):
                    revalidate_solution(state_path, attempt)
                    continue
                if stage == "validate" and requires_readback(evidence):
                    # An interrupted checkpoint may leave a prior decision in this attempt.
                    archive_existing(evidence, [evidence / "reconciliation.json"])
                if stage == "execute":
                    # Persist a read-only recovery stage before any remote side effect.
                    save(evidence, "execute", "UNKNOWN")
                    checkpoint(state_path, "validate", attempt, "execution requires independent readback",
                               execution=("UNKNOWN", decision.identity))
                report = agent(
                    agent_workspace, evidence, stage, prompt_for(stage, run, meta, attempt, evidence, state=state),
                    agent_model(meta, stage), meta["timeout"], attempt=attempt, run_id=layout.run_id,
                    standalone=meta["standalone"], backend_gw=meta.get("backend_gw"),
                    artifact_build=solution_only and stage == "build",
                    gateway_read_paths=gateway_read_paths(layout, meta) if meta.get("backend_gw") else (),
                    allow_network=network and not meta["standalone"],
                    offline=not network,
                )
                require_execution_checkout(layout, workspace, evidence, executed_identity)
                if verification_required:
                    require_verification(evidence, state.verification_digest)
                if stage in {"validate", "review", "followup"}:
                    require_plan(layout, state)
                if stage in {"review", "followup"}:
                    require_validation(evidence, state.validation_digest, state.verification_digest)
                if stage not in {"review", "followup"}:
                    outcome = agent_outcome(stage, report)
                    if solution_hash is not None and solution_hash != solution_digest(attempts.solution_build_dir(evidence)):
                        raise ValueError("Solution files changed during validation. Resume to validate the current files.")
                    routes = verification_routes(meta) if stage == "plan" and not solution_only else None
                    handoff(stage, report, plan, evidence, outcome, solution_sha256=solution_hash, routes=routes)
                    if stage == "execute":
                        record_execution_result(state_path, attempt, outcome)
                    if stage == "validate" and requires_readback(evidence):
                        reconcile_readback(evidence, report, outcome)
                if stage == "plan":
                    digest = handoff_digest(evidence, "plan")
                    if outcome == "BLOCKED":
                        checkpoint(state_path, "blocked", attempt, "planner reported a blocker in plan.md", plan_digest=digest)
                    else:
                        next_stage = routing.after_plan(meta, evidence, workspace, lambda: snapshot(workspace, index),
                                                        manual=attempt in manual_attempts, previous_plan=plan)
                        if next_stage == "validate":
                            source = layout.attempt(attempt - 1)
                            attempts.stage_retry(meta, source, evidence, next_stage)
                            verification = storage.attempt_verification(state_path, attempt - 1)
                            require_verification(source, verification)
                            checkpoint(state_path, next_stage, attempt, "targeted validate retry",
                                       execution=attempts.inherited_execution(source, evidence),
                                       verification_digest=verification, plan_digest=digest)
                            recovery(f"Retrying {AGENT_ROLES[next_stage]} in attempt {attempt}.")
                        else:
                            checkpoint(state_path, next_stage, attempt, plan_digest=digest)
                elif stage == "validate":
                    checkpoint(state_path, routing.next_stage(meta, stage, outcome), attempt,
                               validation_digest=validation_digest(evidence, state.verification_digest))
                elif stage not in {"review", "followup"}:
                    checkpoint(state_path, routing.next_stage(meta, stage, outcome), attempt)
                elif (executed_identity is None and not solution_only
                      and not matches_verification(workspace, evidence, snapshot(workspace, index))):
                    if live:
                        raise ValueError("checkout changed during review. Restore verified files before resuming")
                    checkpoint(state_path, "verify", attempt, "patch changed during review")
                    recovery("Patch changed during review. Repeating verification.")
                elif stage == "followup":
                    commit_followup(layout, meta, workspace, evidence, report, manual_attempts)
                else:
                    commit_review(layout, meta, workspace, evidence, report, manual_attempts, plan)
            except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError, KeyboardInterrupt) as error:
                if local_stage:
                    result = "INTERRUPTED" if isinstance(error, KeyboardInterrupt) else "FAIL"
                    local_result(local_stage, attempt, layout.run_id, result)
                if meta.get("backend_gw") and isinstance(error, OSError):
                    frame = error.__traceback__
                    while frame:
                        code = frame.tb_frame.f_code
                        gateway.logger.debug("Stage=%s errno=%s at %s:%d in %s", stage, error.errno,
                                             Path(code.co_filename).name, frame.tb_lineno, code.co_name)
                        frame = frame.tb_next
                # An interrupt after a committed transition must not rewind the stage.
                detail = stage_diagnostic(error, stage, attempt, evidence)
                try:
                    if stage == "execute" and read_state(state_path)[:2] == ("validate", attempt):
                        # Keep the readback reservation and UNKNOWN marker untouched.
                        try:
                            save(evidence, "execute-error", "ERROR", attempt=attempt,
                                 category=type(error).__name__, detail=detail)
                        except OSError as save_error:
                            warn(f"Could not save Executor failure in {evidence}: {diagnostic(save_error)}")
                    else:
                        storage.record_error(state_path, stage, attempt, detail)
                except sqlite3.Error as save_error:
                    warn(diagnostic(save_error))
                    raise error from save_error
                if not interactive or isinstance(error, (KeyboardInterrupt, sqlite3.Error)):
                    raise
                recovery(f"buildctl: {detail}\n  {evidence}")
                if stage == "execute" and read_state(state_path)[0] == "validate":
                    recovery("Execution interrupted. Continuing with read-only validation.")
                    continue
                try:
                    feedback = prompt_multiline(f"Enter retry or instructions to retry {stage} (blank exits): ", empty_exits=True, retry=True)
                except EOFError:
                    return 1
                if not feedback.strip():
                    return 1
                if feedback.strip().casefold() == "retry":
                    continue
                with layout.goal.open("a", encoding="utf-8") as notes:
                    notes.write(f"\n## Retry {stage} attempt {attempt}\n\n{redact(feedback)}\n")
