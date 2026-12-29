"""Run and resume a goal-driven development workflow."""

import argparse
from importlib.metadata import version
import json
import math
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from threading import TIMEOUT_MAX
import tomllib
from uuid import uuid4

from .layout import RunLayout
from . import publication, routing
from . import gateway
from .runner import AGENT_ROLES, git, redact, sensitive_name
from .storage import initialize_state, read_checkpoint, read_origins, read_state
from .terminal import display, display_patch, prompt_multiline, recovery, visible, warn
from .workflow import WORKFLOW_VERSION, execute, load_run, state_detail, terminal_paths, validate_target, workspace_has_changes


def validate_project_context(project):
    for key in ("references", "constraints", "required_reading", "live_targets"):
        values = project.get(key, [])
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(f"{key} must be an array of nonempty strings")
    for key in ("skill", "target_label_suffix"):
        if key in project and (not isinstance(project[key], str) or not project[key].strip()):
            raise ValueError(f"{key} must be a nonempty string")
    aliases = project.get("target_aliases", {})
    if not isinstance(aliases, dict) or any(
        not key.strip() or not isinstance(value, str) or not value.strip() for key, value in aliases.items()
    ):
        raise ValueError("target_aliases must map nonempty names to target identifiers")
    if aliases:
        normalized = {key.strip().casefold(): value.strip() for key, value in aliases.items()}
        if len(normalized) != len(aliases):
            raise ValueError("duplicate target aliases after case normalization")
        project["target_aliases"] = normalized
    ssh = project.get("ssh", {})
    if not isinstance(ssh, dict) or any(not isinstance(ssh.get(k, ""), str) for k in ("config", "section")):
        raise ValueError("ssh must be a table with string config and section settings")


def load_project(path, *, solution_only=False):
    project = tomllib.loads(path.read_text())
    validate_project_context(project)
    for field in ("checks", "evidence_sources"):
        entries = project.get(field, [])
        if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
            raise ValueError(f"{field} must be an array of tables")
    checks = project.get("checks", [])
    if not checks and not solution_only:
        raise ValueError("project must declare at least one validation check")
    names = set()
    for check in [*checks, *project.get("evidence_sources", [])]:
        name = check.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or name in names:
            raise ValueError(f"invalid or duplicate check name: {name}")
        argv = check.get("argv")
        if (not isinstance(argv, list) or not argv or
                not all(isinstance(arg, str) for arg in argv) or not argv[0].strip()):
            raise ValueError(f"check {name} must have a nonempty argv array")
        env = check.get("env", {})
        if not isinstance(env, dict) or any(not isinstance(value, str) for value in env.values()):
            raise ValueError(f"{name}: env must be a table of strings")
        if any(sensitive_name(key) for key in env):
            raise ValueError(f"{name}: inherit credentials from the environment instead of storing them in the manifest")
        if redact(shlex.join(check["argv"])) != shlex.join(check["argv"]):
            raise ValueError(f"{name}: remove credentials from command arguments")
        names.add(name)
        timeout = check.get("timeout", 300)
        if type(timeout) not in (int, float) or not 0 < timeout <= TIMEOUT_MAX:
            raise ValueError(f"invalid timeout for {name}")
    for collector in project.get("evidence_sources", []):
        for field in ("live", "source_only"):
            if not isinstance(collector.get(field, False), bool):
                raise ValueError(f"evidence source {field} must be a boolean")
        if collector.get("live") and not collector.get("source_only"):
            raise ValueError("live evidence sources require source_only = true")
        if collector.get("source_only") and any(
                "{workspace}" in value for value in [*collector["argv"], *collector.get("env", {}).values()]):
            raise ValueError("source-only evidence cannot reference the editable workspace")
    return project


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


DEFAULT_MODEL = "gpt-6.2-sol"


def resolve_models(project, model=None, overrides=(), gateway_models=None):
    configured = project.get("models", {})
    if not isinstance(configured, dict):
        raise ValueError("models must be a TOML table")
    roles = AGENT_ROLES.values()
    selected = {role: DEFAULT_MODEL for role in roles}
    for role, value in configured.items():
        if role not in roles or not isinstance(value, str) or not value.strip():
            raise ValueError(f"invalid model setting for {role}")
        selected[role] = value.strip()
    for role, value in (gateway_models or {}).items():
        if role not in roles:
            raise ValueError(f"unknown gateway role {role}")
        selected[role] = value.strip()
    if model is not None:
        if not model.strip():
            raise ValueError("provide a nonempty --model")
        selected = dict.fromkeys(roles, model.strip())
    for item in overrides:
        role, _, value = item.partition("=")
        if role not in roles or not value.strip():
            raise ValueError("--agent-model expects ROLE=MODEL using " + ", ".join(roles))
        selected[role] = value.strip()
    return selected


def initialize(args, run):
    layout = RunLayout(run)
    standalone = args.workspace is None
    source = layout.scratch_workspace if standalone else Path(args.workspace).resolve()
    manifest = Path(args.project).resolve() if args.project else None
    if standalone:
        context = tomllib.loads(manifest.read_text()) if manifest else {}
        project = {k: context[k] for k in ("name", "skill", "references", "constraints", "models") if k in context}
        validate_project_context(project)
    else:
        project = load_project(manifest, solution_only=args.solution_only)
    models = resolve_models(project, args.model, getattr(args, "agent_model", ()),
                            getattr(args, "gateway_models", None))
    args.target = normalize_target(project, args.target)
    if args.check_mode == "live" and not standalone:
        validate_target(project, args.target)
    if redact(args.goal) != args.goal or (args.target and redact(args.target) != args.target):
        raise ValueError("remove credentials from the goal")
    revision = None if standalone else git(
        source, "rev-parse", "--verify", "--end-of-options", args.ref + "^{commit}"
    ).decode().strip()
    if run.is_relative_to(source):
        raise ValueError("use a state directory outside the source checkout")
    if not standalone and args.in_place:
        if Path(git(source, "rev-parse", "--show-toplevel").decode().strip()).resolve() != source:
            raise ValueError("--in-place requires the Git repository root")
        if git(source, "rev-parse", "HEAD").decode().strip() != revision:
            raise ValueError("--in-place requires --ref to resolve to the current HEAD")
        if not args.solution_only and workspace_has_changes(source):
            raise ValueError("--in-place requires a clean working tree and index; use --isolated to run from the committed revision")
    state_dir = layout.state_dir
    if not state_dir.exists():
        warn(f"Run target folder {state_dir} was not found. Creating it.")
    layout.root.mkdir(parents=True, mode=0o700)
    run.mkdir(mode=0o700)
    print(f"Run {layout.run_id}", flush=True)
    workspace = layout.checkout(source=source, in_place=args.in_place, solution_only=args.solution_only)
    if standalone:
        workspace.mkdir()
    elif not args.in_place:
        repository = layout.repository
        git(run, "clone", "--quiet", "--no-checkout", "--no-local", "--", str(source), str(repository))
        git(repository, "worktree", "add", "--quiet", "--detach", str(workspace), revision)
    for entry in project.get("required_reading", []):
        if not (workspace / entry).resolve().is_relative_to(workspace) or not (workspace / entry).is_file():
            raise ValueError(f"required reading missing from checkout: {entry}")
    skill = getattr(args, "skill", None)
    if not skill and project.get("skill"):
        skill = manifest.parent / project["skill"]
    if skill:
        layout.skill.write_text(Path(skill).read_text())
    references = layout.references
    references.mkdir()
    for entry in project.get("references", []):
        original = manifest.parent / entry
        if original.is_dir():
            shutil.copytree(original, references / original.name)
        else:
            shutil.copyfile(original, references / original.name)
    display_goal = " ".join(args.goal.split())
    layout.goal.write_text(args.goal.rstrip("\n") + "\n")
    metadata = {
        "interactive": getattr(args, "interactive", True), "debug": getattr(args, "debug", False),
        "name": getattr(args, "name", None), "run_id": layout.run_id,
        "goal": display_goal, "formatted_goal": display_goal != args.goal, "source": str(source), "revision": revision, "project": project,
        "models": models, "timeout": args.timeout, "max_revisions": args.max_revisions,
        "in_place": args.in_place, "check_mode": args.check_mode, "solution_only": args.solution_only,
        "target": args.target, "workflow_version": WORKFLOW_VERSION, "standalone": standalone,
    }
    if getattr(args, "backend_gw", None):
        metadata["backend_gw"] = args.backend_gw
    layout.metadata.write_text(json.dumps(metadata, indent=2) + "\n")
    initialize_state(layout.state)


def prompt_check_mode(*, standalone):
    default = "2" if standalone else "1"
    scope = "web only" if standalone else "web + target"
    while True:
        choice = input(f"Check mode [1=offline, 2=live ({scope})] ({default}): ").strip() or default
        if choice in {"1", "2"}:
            return "read-only" if choice == "1" else "live"
        print("Enter 1 or 2.", file=sys.stderr)


def prompt_run(args):
    if args.goal is None:
        args.goal = prompt_multiline("Goal: ")
    if not args.goal.strip():
        raise ValueError("provide a goal")
    if args.workspace is None:
        return
    if args.check_mode is None:
        args.check_mode = prompt_check_mode(standalone=False)
    if args.check_mode == "live":
        target = args.target or input("Live target: ").strip()
        if not target:
            raise ValueError("provide a target for live verification")
        args.target = target
    else:
        target = args.target or input("Target context for offline checks (Enter to skip): ").strip()
        if target:
            args.target = target


NAME_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}"


def infer_project(workspace, name):
    candidates = []
    if workspace:
        candidates.append(Path(workspace).resolve().name)
    if name:
        candidates.append(name)
    for candidate in candidates:
        manifest = Path("projects") / f"{candidate}.toml"
        if manifest.is_file():
            return manifest
    return None


def timeout_minutes(value):
    """Convert CLI minutes to the seconds used in saved runs and by backends."""
    seconds = float(value) * 60
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("timeout must be a positive number of minutes")
    if seconds > TIMEOUT_MAX:
        raise argparse.ArgumentTypeError("timeout exceeds the platform limit")
    return seconds


def cli_version():
    # A source checkout can shadow a different release installed in this environment.
    manifest = Path(__file__).resolve().parents[1] / "pyproject.toml"
    if manifest.is_file():
        project = tomllib.loads(manifest.read_text(encoding="utf-8")).get("project", {})
        if project.get("name") == "buildctl":
            return project["version"]
    return version("buildctl")


def main():
    parser = argparse.ArgumentParser(prog="buildctl")
    parser.add_argument("--version", action="version",
                        version=f"buildctl {cli_version()} (workflow format {WORKFLOW_VERSION})",
                        help="show the CLI release and workflow format versions")
    parser.add_argument("--state-dir", type=Path, default=Path(".buildctl"))
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("run")
    start.add_argument("-name", "--name", help="override the default project prefix and look up projects/NAME.toml")
    start.add_argument("--workspace", help="Git checkout, optional for solution-only research")
    start.add_argument("--research-only", action="store_true", help="standalone solution with public web search")
    start.add_argument("--skill", type=Path, help="optional standalone skill Markdown file")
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
    start.add_argument("--ref")
    checkout = start.add_mutually_exclusive_group()
    checkout.add_argument("--in-place", dest="in_place", action="store_true",
                          help="edit and verify in the source checkout (default)")
    checkout.add_argument("--isolated", dest="in_place", action="store_false",
                          help="edit and verify in a separate checkout")
    start.set_defaults(in_place=None)
    check_mode = start.add_mutually_exclusive_group()
    check_mode.add_argument("--live-check", dest="check_mode", action="store_const", const="live",
                            help="enable public web research and, with a workspace, live target checks")
    check_mode.add_argument("--read-only-check", dest="check_mode", action="store_const", const="read-only",
                            help="validate offline with network access disabled for agents and checks")
    start.add_argument("--backend-gw", metavar="NAME", help="use a private gateway with its configured model or --model")
    start.add_argument("--model", help="override all project models")
    start.add_argument("--agent-model", action="append", default=[], metavar="ROLE=MODEL",
                       help="override one agent model, repeatable")
    start.add_argument("--timeout", type=timeout_minutes, metavar="MINUTES", default="30", help="minutes per agent (default %(default)s)")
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
            interaction = subcommand.add_mutually_exclusive_group()
            interaction.add_argument("--interactive", action="store_true")
            interaction.add_argument("--non-interactive", dest="interactive", action="store_false")
            subcommand.set_defaults(interactive=None)
    gateway_parser = commands.add_parser("gateway", help="inspect a private LLM gateway")
    gateway_commands = gateway_parser.add_subparsers(dest="gateway_command", required=True)
    models_parser = gateway_commands.add_parser("models", help="list available model IDs")
    models_parser.add_argument("name", help="gateway profile name")
    models_parser.add_argument("--json", action="store_true", help="print a JSON array of model IDs")
    test_parser = gateway_commands.add_parser("test", help="test chat responses with and without tools")
    test_parser.add_argument("name", help="gateway profile name")
    test_parser.add_argument("--model", help="model ID (defaults to gateway researcher or model)")
    test_parser.add_argument("--timeout", type=timeout_minutes, metavar="MINUTES", default="1", help="minutes per probe (default 1)")
    for subparser in (start, commands.choices["resume"], models_parser, test_parser):
        subparser.add_argument("--debug", action="store_true", help="show gateway diagnostics and timings on stderr")
    resume = commands.choices["resume"]
    resume.add_argument("--timeout", type=timeout_minutes, metavar="MINUTES", help="override minutes per agent for this resume only")
    resume.add_argument("--no-debug", dest="debug", action="store_false", help="disable saved gateway diagnostics")
    resume.set_defaults(debug=None)
    args = parser.parse_args()
    gateway.configure_debug(getattr(args, "debug", False))
    if args.command == "gateway":
        try:
            if args.gateway_command == "test":
                *_, default, roles = gateway.profile(args.name)
                model = args.model or roles.get("researcher", default)
                if not model or not model.strip():
                    test_parser.error("provide a model ID")
                gateway.test_model(args.name, model.strip(), args.timeout)
                return 0
            models = gateway.list_models(args.name)
        except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as error:
            display(f"buildctl: {error}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(models))
        else:
            for model in models:
                display(model)
        return 0
    if args.command == "run":
        args.gateway_models = {}
        if args.backend_gw is not None:
            try:
                *_, gateway_model, args.gateway_models = gateway.profile(args.backend_gw)
                if gateway_model:
                    args.gateway_models = {**dict.fromkeys(AGENT_ROLES.values(), gateway_model),
                                           **args.gateway_models}
                if not args.model and not args.gateway_models:
                    start.error("set model or models in the gateway JSON or supply --model MODEL")
            except (OSError, ValueError) as error:
                start.error(visible(error))
        if args.research_only:
            if args.workspace or args.check_mode:
                start.error("--research-only uses public web search without a workspace or check flags")
            args.solution_only = True
        if args.workspace is None:
            if not args.solution_only:
                start.error("provide --workspace or use --solution-only or --research-only")
            if args.in_place is not None or args.ref or args.target is not None:
                start.error("checkout options and --target require --workspace")
            if args.interactive and not args.research_only and args.check_mode is None:
                try:
                    args.check_mode = prompt_check_mode(standalone=True)
                except (EOFError, KeyboardInterrupt):
                    print("buildctl: cancelled before creating a run", file=sys.stderr)
                    return 130
            args.check_mode = args.check_mode or "live"
            args.in_place = False
        elif args.skill:
            start.error("--skill is for standalone research. Configure workspace skills in the manifest")
        if args.in_place is None:
            args.in_place = True
        args.ref = args.ref or "HEAD"
        if args.name is not None and not re.fullmatch(NAME_PATTERN, args.name):
            start.error("--name must start with a letter or digit and contain up to 64 letters, digits, underscores or hyphens")
        if args.project is None:
            args.project = infer_project(args.workspace, args.name)
            if args.workspace and args.project is None:
                warn(f"No project manifest matched workspace {str(args.workspace)!r}.")
                start.error("no matching workspace or named manifest in projects/; specify --project PATH")
            if args.name and args.project is None:
                warn(f"Project manifest projects/{args.name}.toml was not found.")
        if args.project and args.name is None:
            manifest = Path(args.project)
            try:
                project_name = tomllib.loads(manifest.read_text()).get("name")
            except (OSError, ValueError) as error:
                start.error(visible(error))
            args.name = project_name if isinstance(project_name, str) and re.fullmatch(NAME_PATTERN, project_name) else manifest.stem
            if not re.fullmatch(NAME_PATTERN, args.name):
                start.error("provide --name because the project name and filename are unsuitable for a run ID")
        if args.interactive:
            try:
                workspace = Path(args.workspace).resolve() if args.workspace else None
                if args.in_place and not args.solution_only and workspace_has_changes(workspace):
                    print("In-place mode requires a clean working tree and index.")
                    choice = input("Use an isolated checkout of the committed revision instead? [y/N]: ")
                    if choice.strip().lower() not in {"y", "yes"}:
                        print("buildctl: cancelled before creating a run", file=sys.stderr)
                        return 1
                    args.in_place = False
                if workspace:
                    display(f"Workspace: {workspace}")
                    print(f"Checkout:  {'in-place' if args.in_place else 'isolated'}")
                else:
                    mode = "offline" if args.check_mode == "read-only" else "live (public web)"
                    print("Standalone research · " + mode)
                if args.backend_gw:
                    display(f"Gateway:   {args.backend_gw}")
                if args.project:
                    display(f"Project:   {args.project}")
                if args.skill:
                    display(f"Skill:     {args.skill}")
                if args.solution_only:
                    print("Workflow:  solution only")
                config = tomllib.loads(Path(args.project).read_text()) if args.project else {}
                models = resolve_models(config, args.model, args.agent_model, args.gateway_models)
                groups = {}
                for role, model in models.items():
                    if args.solution_only and role == "executor":
                        continue
                    groups.setdefault(model, []).append(role)
                for model, roles in groups.items():
                    display(f"Model:     {model} ({', '.join(roles)})")
                prompt_run(args)
            except (EOFError, KeyboardInterrupt):
                print("buildctl: cancelled before creating a run", file=sys.stderr)
                return 130
            except (ValueError, OSError) as error:
                start.error(visible(error))
            except subprocess.CalledProcessError as error:
                start.error(visible(error.stderr.decode(errors="replace").strip()) or "could not check workspace status")
        if args.goal is None or not args.goal.strip():
            start.error("provide a goal")
        if args.check_mode is None:
            start.error("choose --live-check or --read-only-check")
    run_id = uuid4().hex[:12] if args.command == "run" else args.run_id
    if args.command == "run" and args.name:
        run_id = f"{args.name}-{run_id}"
    if not re.fullmatch(rf"(?:{NAME_PATTERN}-)?[0-9a-f]{{12}}", run_id):
        parser.error("invalid run ID")
    layout = RunLayout.for_run(args.state_dir, run_id)
    run = layout.staging
    try:
        if args.command == "run":
            if args.max_revisions is not None and args.max_revisions < 0:
                start.error("provide a nonnegative revision limit")
            if args.backend_gw:
                gateway.check_sandbox()
            initialize(args, run)
            return execute(run, interactive=args.interactive)
        if not layout.state.is_file():
            raise ValueError(f"run {run_id} has no workflow state")
        saved = load_run(run)
        if args.command == "resume":
            if args.interactive is None:
                args.interactive = saved["interactive"] and sys.stdin.isatty() and sys.stdout.isatty()
            if args.debug is None:
                gateway.configure_debug(saved["debug"])
            if saved.get("backend_gw"):
                gateway.logger.debug("Resuming %s interactive=%s", run_id, args.interactive)
                gateway.check_sandbox()
            return execute(run, interactive=args.interactive, resume_timeout=args.timeout)
        stage, attempt, detail = read_state(layout.state)
        if args.command == "status":
            if stage in {"complete", "blocked"}:
                routing.validate_history(layout, attempt, stage, read_origins(layout.state, attempt))
            display(f"{run_id}  {stage}  attempt {attempt}")
            print(f"runs/{layout.run_id}")
            if layout.summary.is_file():
                print(f"Summary: runs/{layout.run_id}/summary.md")
            if detail or stage in {"complete", "blocked"}:
                display(terminal_paths(run, state_detail(run, stage, attempt, detail)))
        else:
            if saved.get("solution_only"):
                raise ValueError(f"solution-only runs produce a recommendation at {layout.solution} after review passes")
            patch = layout.attempt(attempt) / "patch.diff"
            if not patch.is_file():
                raise ValueError("current attempt has no captured patch")
            if stage == "complete":
                state = read_checkpoint(layout.state)
                display_patch(publication.accepted_artifact(patch, state.artifact_digest))
            else:
                display_patch(patch.read_bytes())
        return 0
    except subprocess.CalledProcessError as error:
        if error.stderr:
            display(error.stderr.decode(errors="replace").strip(), file=sys.stderr)
        recovery(f"buildctl: command failed with exit {error.returncode}. See {run} for evidence.")
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        recovery(f"buildctl: {error}")
    except KeyboardInterrupt:
        recovery(f"buildctl: interrupted. Run {run_id} can be resumed after initialization.")
        return 130
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
