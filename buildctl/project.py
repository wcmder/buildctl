"""Shared validation of manifest input and saved project settings."""

import re
import shlex
from threading import TIMEOUT_MAX

from .runner import redact, sensitive_name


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


def validate_project(project, *, solution_only):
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


def check_serializable(value, manifest, field="project"):
    """Identify unsupported TOML values without printing their contents."""
    if isinstance(value, dict):
        for key, child in value.items():
            check_serializable(child, manifest, f"{field}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            check_serializable(child, manifest, f"{field}[{index}]")
    elif not isinstance(value, (str, int, float, bool)) and value is not None:
        raise ValueError(f"{manifest}: unsupported {type(value).__name__} in {field}. "
                         "Quote TOML dates and times to store them as strings.")
