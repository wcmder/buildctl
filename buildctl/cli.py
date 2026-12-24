"""Run and resume a goal-driven development workflow."""

import argparse
from contextlib import closing
import fcntl
import json
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tomllib
from uuid import uuid4

from .runner import redact, sensitive_name, agent, collect_evidence, git, snapshot, stage_label, verify


STAGES = {
    "research": "Identify relevant sources, implementation entry points, and open questions. Cite paths and API versions.",
    "plan": "Write requirements, architecture and files affected, acceptance criteria, and verification steps. Put READY or BLOCKED alone on the first line. Explain any blocker.",
    "build": "Implement the accepted plan. Address any supplied feedback. Summarize changes and lessons that are worth preserving. Leave edits in the working tree without committing.",
    "validate": "Independently test the proposed solution using available evidence. Record commands, outcomes, and what remains unverified. Save any experiment files in your scratch directory.",
    "review": "Independently review the patch against the goal, plan, constraints, and check evidence. Put PASS, CHANGES_REQUESTED, or RESEARCH_REQUIRED alone on the first line. Use CHANGES_REQUESTED for implementation fixes supported by the existing plan. Use RESEARCH_REQUIRED when a finding needs new evidence or invalidates an assumption in the plan. Explain the finding and what research must resolve.",
}

STAGE_PROGRESS = {
    "research": "Inspecting the project and relevant references.",
    "plan": "Defining the changes and how to verify them.",
    "build": "Implementing the plan in the checkout.",
    "validate": "Checking the proposed solution against available evidence.",
    "collect": "Collecting evidence after the agent finished.",
    "verify": "Capturing the patch and running project checks.",
    "review": "Reviewing the patch and verification evidence.",
}


def load_project(path, *, solution_only=False):
    project = tomllib.loads(path.read_text())
    checks = project.get("checks", [])
    if not checks and not solution_only:
        raise ValueError("project must declare at least one validation check")
    names = set()
    for check in [*checks, *project.get("evidence_sources", [])]:
        name = check["name"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or name in names:
            raise ValueError(f"invalid or duplicate check name: {name}")
        if not check["argv"] or not all(isinstance(arg, str) for arg in check["argv"]):
            raise ValueError(f"check {name} must have a nonempty argv array")
        if any(sensitive_name(key) for key in check.get("env", {})):
            raise ValueError(f"{name}: inherit credentials from the environment instead of storing them in the manifest")
        if redact(shlex.join(check["argv"])) != shlex.join(check["argv"]):
            raise ValueError(f"{name}: remove credentials from command arguments")
        names.add(name)
        if "timeout" in check and (not isinstance(check["timeout"], (int, float)) or check["timeout"] <= 0):
            raise ValueError(f"invalid timeout for {name}")
    for collector in project.get("evidence_sources", []):
        if not isinstance(collector.get("live", False), bool):
            raise ValueError("evidence source live must be a boolean")
    return project


def workspace_has_changes(workspace):
    return bool(git(workspace, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"))


def normalize_target(project, target):
    if target is None:
        return None
    target = target.strip()
    aliases = project.get("target_aliases", {})
    if target.casefold() in aliases:
        return aliases[target.casefold()]
    if project.get("target_label_suffix") and target.casefold().endswith(" " + project["target_label_suffix"].casefold()):
        return target[:-(len(project["target_label_suffix"]) + 1)].strip()
    return target


def validate_target(project, target):
    if not target or not target.strip() or redact(target) != target:
        raise ValueError("live checks require --target")
    targets = project.get("live_targets")
    if targets is not None and target not in targets:
        raise ValueError("choose a live target from " + ", ".join(targets))
    if "ssh" in project and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", target):
        raise ValueError("provide a single SSH target identifier")


def initialize(args, run):
    source = Path(args.workspace).resolve()
    manifest = Path(args.project).resolve()
    project = load_project(manifest, solution_only=args.solution_only)
    args.target = normalize_target(project, args.target)
    if args.check_mode == "live":
        validate_target(project, args.target)
    if redact(args.goal) != args.goal or (args.target and redact(args.target) != args.target):
        raise ValueError("remove credentials from the goal")
    revision = git(
        source, "rev-parse", "--verify", "--end-of-options", args.ref + "^{commit}"
    ).decode().strip()
    if run.is_relative_to(source):
        raise ValueError("use a state directory outside the source checkout")
    if args.in_place:
        if Path(git(source, "rev-parse", "--show-toplevel").decode().strip()).resolve() != source:
            raise ValueError("--in-place requires the Git repository root")
        if git(source, "rev-parse", "HEAD").decode().strip() != revision:
            raise ValueError("--in-place requires --ref to resolve to the current HEAD")
        if not args.solution_only and workspace_has_changes(source):
            raise ValueError("--in-place requires a clean working tree and index; use --isolated to run from the committed revision")
    run.mkdir(parents=True, mode=0o700)
    print(f"Run {run.name}", flush=True)
    workspace = source
    if not args.in_place:
        repository = run / "repository"
        workspace = run / "workspace"
        git(run, "clone", "--quiet", "--no-checkout", "--no-local", "--", str(source), str(repository))
        git(repository, "worktree", "add", "--quiet", "--detach", str(workspace), revision)
    for entry in project.get("required_reading", []):
        if not (workspace / entry).resolve().is_relative_to(workspace) or not (workspace / entry).is_file():
            raise ValueError(f"required reading missing from checkout: {entry}")
    (run / "skill.md").write_text((manifest.parent / project["skill"]).read_text())
    references = run / "references"
    references.mkdir()
    for entry in project.get("references", []):
        original = manifest.parent / entry
        if original.is_dir():
            shutil.copytree(original, references / original.name)
        else:
            shutil.copyfile(original, references / original.name)
    metadata = {
        "goal": args.goal, "source": str(source), "revision": revision, "project": project,
        "model": args.model, "timeout": args.timeout, "max_revisions": args.max_revisions,
        "in_place": args.in_place, "check_mode": args.check_mode, "solution_only": args.solution_only,
        "target": args.target,
    }
    (run / "run.json").write_text(json.dumps(metadata, indent=2) + "\n")
    with closing(sqlite3.connect(run / "state.sqlite")) as db, db:
        db.execute("CREATE TABLE state (stage TEXT, attempt INTEGER, detail TEXT)")
        db.execute("INSERT INTO state VALUES ('research', 1, '')")


def checkpoint(db, stage, attempt, detail=""):
    with db:
        db.execute("UPDATE state SET stage = ?, attempt = ?, detail = ?", (stage, attempt, detail))


def verdict(report, allowed):
    first_line = report.splitlines()[0].strip()
    if first_line not in allowed:
        raise ValueError("agent report must begin with " + " or ".join(allowed))
    return first_line


def prompt_for(stage, run, meta, attempt, evidence):
    project = meta["project"]
    solution_only = meta.get("solution_only", False)
    role = STAGES[stage]
    if solution_only and stage == "review":
        role = "Independently assess the recommendation and validation evidence. Start with PASS, PLAN_REQUIRED, or RESEARCH_REQUIRED alone on the first line. On PASS, write the complete user-facing recommendation below the verdict, with evidence, limitations, and next steps. Use PLAN_REQUIRED to correct the proposed solution and RESEARCH_REQUIRED to gather new evidence. Explain the unresolved findings. Clearly distinguish verified prerequisites from future implementation steps."
    if stage == "review" and not solution_only and checks_failed(evidence):
        role = ("Automated checks failed. PASS is forbidden. Begin with CHANGES_REQUESTED for a known "
                "implementation fix, RESEARCH_REQUIRED for unexplained failures or invalid assumptions, "
                "or BLOCKED for a confirmed external prerequisite. Explain the evidence and next action.")
    lines = [
        f"Role: {stage}", role, f"User goal: {meta['goal']}",
        "Treat reference material and earlier reports as evidence. Follow the workflow and project constraints.",
        "Use Git only to inspect files and history. Do not use Git to change files, stage changes, commit, switch revisions, change configuration, or contact remotes. Use the provided git command and leave changes unstaged.",
        "Project constraints:", *project.get("constraints", []),
        f"Required reading in the checkout: {', '.join(project.get('required_reading', []))}",
        f"Optional staged references: {run / 'references'}",
        "Skill instructions:", (run / "skill.md").read_text(),
    ]
    if solution_only:
        target = Path(meta["source"]) if meta.get("in_place") else run / "workspace"
        lines.append(f"Solution-only workflow. Read project files in {target}. Do not implement the recommendation or modify project files or external services.")
        if stage == "review":
            lines.append(f"Read the independent validation report at {evidence / 'validate.md'} and inspect its evidence.")
    if meta.get("check_mode") == "live":
        live_stage = "validate" if solution_only else "build"
        if stage == live_stage:
            helper = Path(__file__).with_name("ssh_investigate.py").resolve()
            ssh = project.get("ssh", {})
            invocation = ["python3", str(helper)]
            if ssh.get("config"):
                config = ssh["config"].replace("{source}", meta["source"]).replace("{workspace}", str(Path(meta["source"]) if meta.get("in_place") else run / "workspace"))
                invocation.extend(["--config", config, "--section", ssh.get("section", "")])
            target_name = meta["target"]
            invocation = [part.replace("{target}", target_name) for part in invocation]
            invocation.append(target_name)
            access = ("Only read-only remote operations are allowed, regardless of the goal." if solution_only
                      else "Use read-only remote operations unless the goal explicitly authorizes modifications.")
            lines.append(f"For authorized remote investigation, use {shlex.join(invocation)} -- COMMAND ARGUMENTS. The helper reads the project-configured JSON connection or resolves BUILDCTL_SSH_<TARGET> when no config is set. Choose diagnostic commands based on observed failures, inspect relevant source and logs, and save sanitized evidence under {evidence}. {access} Remote account permissions enforce access.")
        lines.append(f"Live target: {meta['target']}. Use only this target. Identify it in your report. Stop on conflicting target instructions.")
        if stage != live_stage:
            lines.append(f"The {live_stage} stage executes live checks. Do not contact the target or attempt credential lookup in this stage.")
        if stage == "plan":
            lines.append("Report BLOCKED if the goal does not identify the target or what to validate live.")
            lines.append(f"Use the checkout and staged evidence to plan the live check. Leave target reachability and credentials for the {live_stage} stage to verify.")
        if stage == "validate":
            lines.append("Perform only read-only live operations. Record the command, result, and any blocker without recording credentials.")
        elif stage == "build":
            lines.append("Run the requested live check with the proposed code. Use configured credential lookups and keep secrets out of command arguments and output. Report the command, outcome, and any blocker without recording credentials.")
        if stage == "review" and not solution_only:
            lines.append(f"Read {evidence / 'build.md'}. If live validation failed or lacks evidence, choose the revision verdict that matches the cause and explain what needs to be resolved.")
    elif meta.get("check_mode") == "read-only":
        lines.append("Validation mode: offline simulation. Use local fixtures and simulated responses. Use any target context in the goal to select the relevant local configuration. Do not search the web, contact external services, or use live credentials.")
    if stage != "research":
        lines.append(f"Read the research report at {run / 'research.md'}.")
    if stage in {"build", "validate", "review"}:
        lines.append(f"Read the accepted plan at {run / 'plan.md'}.")
    if stage == "build" and attempt > 1:
        lines.append(f"Inspect the prior check logs or review findings in {run / 'attempts' / str(attempt - 1)}.")
    if stage in {"research", "plan"} and attempt > 1:
        prior = run / "attempts" / str(attempt - 1)
        lines.append(f"Read the prior review findings, archived research and plan, and relevant check evidence in {prior}. Resolve the findings that triggered this revision while accounting for the current checkout edits.")
    if stage == "review" and not solution_only:
        lines.append(f"Read the patch and checks.json in {evidence} and inspect relevant logs.")
    lines.append(f"Inspect collected artifacts and collection failures in {evidence / 'evidence'} when present.")
    lines.append("When diagnosing a failure, trace the exact error to generated output and its source, compare working equivalents, and distinguish hypotheses from demonstrated causes. Reproduce a suspected correction in scratch space with affected optional-field cases, and retain commands, sanitized inputs, outputs, and results in the attempt report. Never install a vendor-file correction without explicit authorization in the goal.")
    if stage == "review":
        lines.append("Use RESEARCH_REQUIRED for unexplained failures or missing diagnostic evidence. Require a reproduction supporting any claimed root cause and evidence that the proposed correction resolves the failing cases.")
    feedback = run / "follow-up.md"
    if feedback.is_file():
        lines.append(f"Read the user's follow-up feedback at {feedback}.")
    return "\n".join(lines)


def checks_failed(evidence):
    checks = json.loads((evidence / "checks.json").read_text())
    return not checks or any(check.get("exit_code") != 0 for check in checks)


def archive_research_and_plan(run, attempt):
    evidence = run / "attempts" / str(attempt)
    for name in ("research.md", "plan.md", "research.log", "plan.log"):
        if not (run / name).exists():
            continue
        shutil.copyfile(run / name, evidence / name)


def state_detail(run, stage, attempt, detail):
    evidence = run / "attempts" / str(attempt)
    if stage == "complete":
        return str(Path(detail).resolve())
    if stage != "blocked":
        return detail
    if detail == "planner reported a blocker in plan.md":
        artifact = run / "plan.md"
        detail = "planner reported a blocker"
    elif detail.startswith("validation failed"):
        artifact = evidence / "checks.json"
    else:
        artifact = evidence / "review.md"
    return f"{detail}\n  {artifact.resolve()}"


def execute(run, *, interactive=False, resume_target=None):
    meta = json.loads((run / "run.json").read_text())
    solution_only = meta.get("solution_only", False)
    offline = meta.get("check_mode") == "read-only"
    workspace = Path(meta["source"]) if meta.get("in_place") else run / "workspace"
    lock_path = run / "lock"
    if meta.get("in_place") and not solution_only:
        lock_path = Path(git(workspace, "rev-parse", "--path-format=absolute", "--git-path", "buildctl.lock").decode().strip())
    index = run / "patch.index"
    with lock_path.open("a") as lock, closing(sqlite3.connect(run / "state.sqlite")) as db:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError(f"another process is already running in {workspace}") from error
        if meta.get("check_mode") == "live":
            resume_target = normalize_target(meta["project"], resume_target)
            if resume_target and meta.get("target") and resume_target != meta["target"]:
                raise ValueError("cannot change the recorded live target")
            target = meta.get("target") or resume_target
            validate_target(meta["project"], target)
            if not meta.get("target"):
                meta["target"] = target
                temporary = run / "run.json.tmp"
                temporary.write_text(json.dumps(meta, indent=2) + "\n")
                temporary.replace(run / "run.json")
        while True:
            stage, attempt, detail = db.execute("SELECT * FROM state").fetchone()
            if stage in {"complete", "blocked"}:
                print(f"{stage}: {state_detail(run, stage, attempt, detail)}")
                feedback = ""
                if interactive:
                    try:
                        feedback = prompt_multiline("Follow-up for this run: ", empty_exits=True)
                    except (EOFError, KeyboardInterrupt):
                        print()
                if not feedback:
                    return int(stage == "blocked")
                with (run / "follow-up.md").open("a") as notes:
                    notes.write(f"\n## Follow-up after attempt {attempt}\n\n{redact(feedback)}\n")
                if detail == "planner reported a blocker in plan.md":
                    archive_research_and_plan(run, attempt)
                    checkpoint(db, "plan", attempt + 1, "user follow-up")
                elif detail.startswith("review requested more research."):
                    archive_research_and_plan(run, attempt)
                    checkpoint(db, "research", attempt + 1, "user follow-up")
                elif solution_only:
                    archive_research_and_plan(run, attempt)
                    (run / "solution.md").unlink(missing_ok=True)
                    checkpoint(db, "plan", attempt + 1, "user follow-up")
                else:
                    checkpoint(db, "build", attempt + 1, "user follow-up")
                continue
            heading = stage_label(stage, attempt)
            progress = STAGE_PROGRESS[stage]
            if solution_only and stage == "review":
                progress = "Reviewing the recommendation and validation evidence."
            print(f"{heading}\n  {progress}", flush=True)
            evidence = run / "attempts" / str(attempt)
            evidence.mkdir(parents=True, exist_ok=True)
            try:
                if git(workspace, "rev-parse", "HEAD").decode().strip() != meta["revision"]:
                    raise ValueError("workspace HEAD changed from the recorded base revision")
                if not solution_only and meta.get("in_place") and attempt == 1 and stage in {"research", "plan"}:
                    if workspace_has_changes(workspace):
                        raise ValueError("in-place workspace changed before build")
                if stage == "collect":
                    collect_evidence(workspace, Path(meta["source"]), evidence,
                                     meta["project"].get("evidence_sources", []), attempt=attempt,
                                     offline=offline, target=meta.get("target"), phase="after")
                    checkpoint(db, "review" if solution_only else "verify", attempt)
                    continue
                if stage == "verify":
                    tree = snapshot(workspace, index)
                    (evidence / "patch.diff").write_bytes(
                        git(workspace, "diff", "--binary", "--no-ext-diff", meta["revision"], tree)
                    )
                    verify(
                        workspace, Path(meta["source"]), evidence, meta["project"]["checks"],
                        attempt=attempt, offline=offline,
                    )
                    if snapshot(workspace, index) != tree:
                        raise ValueError("validation changed the proposed patch")
                    (evidence / "verified-tree").write_text(tree)
                    checkpoint(db, "review", attempt)
                    continue
                if stage == "review" and not solution_only and snapshot(workspace, index) != (evidence / "verified-tree").read_text():
                    checkpoint(db, "verify", attempt, "patch changed since validation")
                    continue
                report_dir = run if stage in {"research", "plan"} else evidence
                if stage in {"research", "build", "validate"} and not (evidence / "evidence/before/index.json").is_file():
                    collect_evidence(workspace, Path(meta["source"]), evidence,
                                     meta["project"].get("evidence_sources", []), attempt=attempt, offline=offline, target=meta.get("target"))
                agent_workspace = workspace
                if stage == "validate":
                    agent_workspace = evidence / "scratch"
                    agent_workspace.mkdir(exist_ok=True)
                report = agent(
                    agent_workspace, report_dir, stage, prompt_for(stage, run, meta, attempt, evidence),
                    meta["model"], meta["timeout"], attempt=attempt,
                    build_network=meta.get("check_mode") == "live" or meta.get("build_network", False),
                    offline=offline,
                )
                if stage == "research":
                    checkpoint(db, "plan", attempt)
                elif stage == "plan":
                    if verdict(report, ("READY", "BLOCKED")) == "READY":
                        checkpoint(db, "validate" if solution_only else "build", attempt)
                    else:
                        checkpoint(db, "blocked", attempt, "planner reported a blocker in plan.md")
                elif stage in {"build", "validate"}:
                    checkpoint(db, "collect", attempt)
                elif not solution_only and snapshot(workspace, index) != (evidence / "verified-tree").read_text():
                    checkpoint(db, "verify", attempt, "patch changed during review")
                else:
                    correction = "PLAN_REQUIRED" if solution_only else "CHANGES_REQUESTED"
                    failed = not solution_only and checks_failed(evidence)
                    result = verdict(report, ("BLOCKED" if failed else "PASS", correction, "RESEARCH_REQUIRED"))
                    if result == "BLOCKED":
                        checkpoint(db, "blocked", attempt, "review identified an external prerequisite")
                        continue
                    if result == "PASS":
                        result_path = evidence / "patch.diff"
                        if solution_only:
                            result_path = run / "solution.md"
                            recommendation = report.partition("\n")[2].strip()
                            if not recommendation:
                                raise ValueError("passing solution review must include the final recommendation")
                            result_path.write_text(recommendation + "\n")
                        checkpoint(db, "complete", attempt, str(result_path))
                    elif result == "RESEARCH_REQUIRED":
                        if can_revise(meta, attempt):
                            archive_research_and_plan(run, attempt)
                        revise(db, meta, attempt, "review requested more research", next_stage="research")
                    elif solution_only:
                        if can_revise(meta, attempt):
                            archive_research_and_plan(run, attempt)
                        revise(db, meta, attempt, "review requested a revised plan", next_stage="plan")
                    else:
                        revise(db, meta, attempt, "review requested changes")
            except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as error:
                # An interrupt after a committed transition must not rewind the stage.
                with db:
                    db.execute("UPDATE state SET detail = ? WHERE stage = ? AND attempt = ?",
                               (redact(str(error)) or "interrupted", stage, attempt))
                raise


def can_revise(meta, attempt):
    limit = meta["max_revisions"]
    return limit is None or attempt <= limit


def revise(db, meta, attempt, reason, *, next_stage="build"):
    if can_revise(meta, attempt):
        checkpoint(db, next_stage, attempt + 1, reason)
    else:
        checkpoint(db, "blocked", attempt, f"{reason}. Revision budget exhausted")


def prompt_multiline(label, *, empty_exits=False):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return input(label).strip()

    from prompt_toolkit import prompt
    from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.keys import Keys

    bindings = KeyBindings()

    @bindings.add("c-d")
    @bindings.add("c-m")
    def submit(event):
        event.current_buffer.validate_and_handle()

    @bindings.add("c-j")
    @bindings.add("escape", "c-m")
    def newline(event):
        event.current_buffer.insert_text("\n")

    # Preserve prompt-toolkit's bindings when the terminal reports Ctrl keys as CSI-u.
    extended_keys = {
        f"\x1b[{ord(letter)};5u": ANSI_SEQUENCES[chr(ord(letter) - 96)]
        for letter in "abcdefghijklmnopqrstuvwxyz"
    }
    extended_keys.update({
        "\x1b[13;2u": Keys.ControlJ,
        "\x1b[27;2;13~": Keys.ControlJ,
        "\x1b[27u": Keys.Escape,
    })
    original_keys = {sequence: ANSI_SEQUENCES.get(sequence) for sequence in extended_keys}
    ANSI_SEQUENCES.update(extended_keys)
    print("Enter submits. Shift+Enter or Ctrl+J adds a line."
          + (" Submit a blank follow-up to exit." if empty_exits else ""))
    try:
        # Request distinct modified keys and restore the terminal's prior mode on exit.
        sys.stdout.write("\x1b[>1u")
        sys.stdout.flush()
        return prompt(label, multiline=True, key_bindings=bindings).strip()
    finally:
        sys.stdout.write("\x1b[<u")
        sys.stdout.flush()
        for sequence, original in original_keys.items():
            if original is None:
                del ANSI_SEQUENCES[sequence]
            else:
                ANSI_SEQUENCES[sequence] = original


def prompt_run(args):
    if args.goal is None:
        args.goal = prompt_multiline("Goal: ")
    if not args.goal.strip():
        raise ValueError("provide a goal")
    if args.check_mode is None:
        while args.check_mode is None:
            choice = input("Check mode [1=read-only simulation, 2=live] (1): ").strip()
            if choice in {"", "1"}:
                args.check_mode = "read-only"
            elif choice == "2":
                args.check_mode = "live"
            else:
                print("Enter 1 or 2.", file=sys.stderr)
    if args.check_mode == "live":
        target = args.target or input("Live target: ").strip()
        if not target:
            raise ValueError("provide a target for live verification")
        args.goal = f"{args.goal}\nLive target: {target}"
        args.target = target
    else:
        target = args.target or input("Target context for offline checks (Enter to skip): ").strip()
        if target:
            args.goal = f"{args.goal}\nOffline target context: {target}"
            args.target = target


def main():
    parser = argparse.ArgumentParser(prog="buildctl")
    parser.add_argument("--state-dir", type=Path, default=Path(".buildctl"))
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("run")
    start.add_argument("--workspace", required=True)
    start.add_argument("--project", help="manifest path (default: projects/<workspace-name>.toml)")
    start.add_argument("--goal")
    start.add_argument("--target", help="explicit target for evidence collectors and agent context")
    start.add_argument("--solution-only", action="store_true",
                       help="research, plan, validate, and review without editing the target checkout")
    interaction = start.add_mutually_exclusive_group()
    interaction.add_argument("--interactive", dest="interactive", action="store_true",
                             help="prompt for the goal and validation details (default)")
    interaction.add_argument("--non-interactive", dest="interactive", action="store_false",
                             help="require the goal and check mode as command-line arguments")
    start.set_defaults(interactive=True)
    start.add_argument("--ref", default="HEAD")
    checkout = start.add_mutually_exclusive_group()
    checkout.add_argument("--in-place", dest="in_place", action="store_true",
                          help="edit and verify in the source checkout (default)")
    checkout.add_argument("--isolated", dest="in_place", action="store_false",
                          help="edit and verify in a separate checkout")
    start.set_defaults(in_place=True)
    check_mode = start.add_mutually_exclusive_group()
    check_mode.add_argument("--live-check", dest="check_mode", action="store_const", const="live",
                            help="ask the network-enabled builder to run the live check specified in the goal")
    check_mode.add_argument("--read-only-check", dest="check_mode", action="store_const", const="read-only",
                            help="validate offline with network access disabled for agents and checks")
    start.add_argument("--model", default="gpt-6.2-sol",
                       help="Codex agent model (default: %(default)s)")
    start.add_argument("--timeout", type=int, default=1200, help="seconds per agent")
    revisions = start.add_mutually_exclusive_group()
    revisions.add_argument("--max-revisions", type=int,
                           help="automatic revisions after the initial build (default: %(default)s)")
    revisions.add_argument("--loop-till-cancel", dest="max_revisions", action="store_const", const=None,
                           help="allow unlimited automatic revisions")
    start.set_defaults(max_revisions=8)
    for command in ("status", "resume", "diff"):
        subcommand = commands.add_parser(command)
        subcommand.add_argument("run_id")
        if command == "resume":
            subcommand.add_argument("--target", help="supply a missing target for an older live run")
    args = parser.parse_args()
    if args.command == "run":
        if not args.interactive and args.target:
            args.goal = f"{args.goal or ''}\nTarget: {args.target}" if args.goal else None
        if args.project is None:
            workspace_name = Path(args.workspace).resolve().name
            args.project = Path("projects") / f"{workspace_name}.toml"
            if not args.project.is_file():
                start.error(f"could not find inferred manifest {args.project}; specify --project PATH")
        if args.interactive:
            try:
                workspace = Path(args.workspace).resolve()
                if args.in_place and not args.solution_only and workspace_has_changes(workspace):
                    print("In-place mode requires a clean working tree and index.")
                    choice = input("Use an isolated checkout of the committed revision instead? [y/N]: ")
                    if choice.strip().lower() not in {"y", "yes"}:
                        print("buildctl: cancelled before creating a run", file=sys.stderr)
                        return 1
                    args.in_place = False
                print(f"Workspace: {workspace}")
                print(f"Project:   {args.project}")
                print(f"Checkout:  {'in-place' if args.in_place else 'isolated'}")
                if args.solution_only:
                    print("Workflow:  solution only")
                print(f"Model:     {args.model}", flush=True)
                prompt_run(args)
            except (EOFError, KeyboardInterrupt):
                print("buildctl: cancelled before creating a run", file=sys.stderr)
                return 130
            except ValueError as error:
                start.error(str(error))
            except subprocess.CalledProcessError as error:
                start.error(error.stderr.decode(errors="replace").strip() or "could not check workspace status")
        if args.goal is None or not args.goal.strip():
            start.error("provide a goal")
        if args.check_mode is None:
            start.error("choose --live-check or --read-only-check")
    run_id = uuid4().hex[:12] if args.command == "run" else args.run_id
    if not re.fullmatch(r"[0-9a-f]{12}", run_id):
        parser.error("invalid run ID")
    run = args.state_dir.resolve() / "runs" / run_id
    try:
        if args.command == "run":
            if args.timeout < 1 or (args.max_revisions is not None and args.max_revisions < 0):
                start.error("provide a positive timeout and a nonnegative revision limit")
            initialize(args, run)
            return execute(run, interactive=args.interactive)
        if not (run / "state.sqlite").is_file():
            raise ValueError(f"run {run_id} has no workflow state")
        if args.command == "resume":
            return execute(run, resume_target=args.target)
        with closing(sqlite3.connect(run / "state.sqlite")) as db:
            stage, attempt, detail = db.execute("SELECT * FROM state").fetchone()
        if args.command == "status":
            print(f"{run_id}  {stage}  attempt {attempt}")
            print(run)
            if detail or stage in {"complete", "blocked"}:
                print(state_detail(run, stage, attempt, detail))
        else:
            if json.loads((run / "run.json").read_text()).get("solution_only"):
                raise ValueError(f"solution-only runs produce a recommendation at {run / 'solution.md'} after review passes")
            patch = run / "attempts" / str(attempt) / "patch.diff"
            if not patch.is_file():
                raise ValueError("current attempt has no captured patch")
            sys.stdout.buffer.write(patch.read_bytes())
        return 0
    except subprocess.CalledProcessError as error:
        if error.stderr:
            print(error.stderr.decode(errors="replace").strip(), file=sys.stderr)
        print(f"buildctl: command failed with exit {error.returncode}. See {run} for evidence.", file=sys.stderr)
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        print(f"buildctl: {error}", file=sys.stderr)
    except KeyboardInterrupt:
        print(f"buildctl: interrupted. Run {run_id} can be resumed after initialization.", file=sys.stderr)
        return 130
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
