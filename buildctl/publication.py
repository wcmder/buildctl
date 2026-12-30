"""Publish independent final files from a committed staging attempt."""

import hashlib
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from . import markdown_links
from .evidence import record
from .handoffs import save
from .layout import RunLayout
from .verification import solution_digest
from .windows_files import pinned_parent


def destinations(run, evidence, build):
    """Keep the Builder's detailed design separate from the reviewed solution."""
    layout = RunLayout(run)
    if build is None:
        return {evidence / "patch.diff": layout.patch}
    with pinned_parent(build / "artifacts"):
        entries = sorted((build / "artifacts").iterdir())
    previous_entries = record(evidence, "publication").get("entries", {})
    reserved = {"summary.md", "solution.md", "staging", "summary.md.tmp"}
    if "goal.md" not in previous_entries:
        reserved.add("goal.md")
    used = reserved.union(p.name.casefold() for p in entries)
    result = {}
    for source in entries:
        name = source.name
        folded = name.casefold()
        architecture_design = folded == "architecture-solutions.md" and name not in previous_entries
        if folded in reserved or architecture_design:
            name = "design.md" if folded == "solution.md" or architecture_design else "builder-" + name
            while name.casefold() in used:
                name = "builder-" + name
            used.add(name.casefold())
        result[source] = layout.root / name
    recommendation = layout.recommendation(evidence)
    if recommendation.is_symlink() or not recommendation.is_file():
        raise ValueError(f"Restore the accepted recommendation at {recommendation} before resuming")
    result[recommendation] = layout.solution
    return result


def inventory(files):
    """Walk real directories in parent-first order without traversing links."""
    for source, target in files.items():
        with pinned_parent(source):
            directory = not source.is_symlink() and source.is_dir()
            yield source, target, directory
            if directory:
                yield from inventory({child: target / child.name for child in sorted(source.iterdir())})


def artifact_digest(data, solution_fingerprint=""):
    """Bind the recommendation and the validated Builder tree together."""
    return hashlib.sha256(solution_fingerprint.encode("ascii") + data).hexdigest()


def accepted_artifact(path, expected, solution_fingerprint=""):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Restore the accepted artifact at {path} before resuming")
    with pinned_parent(path):
        data = path.read_bytes()
    if artifact_digest(data, solution_fingerprint) != expected:
        raise ValueError(f"Restore the accepted artifact at {path} before resuming")
    return data


def publish(run, evidence, build, *, accepted=None, solution_fingerprint=""):
    """Record ownership first, then restore only missing files on each resume."""
    files = destinations(run, evidence, build)
    if build is None or accepted is None:
        return publish_files(run, evidence, build, files, files, accepted, solution_fingerprint)
    with TemporaryDirectory(dir=run) as folder:
        snapshot = Path(folder)
        draft, artifacts = build / "build.md", build / "artifacts"
        if draft.is_symlink() or not draft.is_file() or artifacts.is_symlink() or not artifacts.is_dir():
            raise ValueError("Restore the validated Builder files before publishing final artifacts")
        if os.name == "nt":
            from .windows_files import copy_tree

            with pinned_parent(draft):
                shutil.copy2(draft, snapshot / "build.md", follow_symlinks=False)
            copy_tree(artifacts, snapshot / "artifacts")
        else:
            shutil.copy2(draft, snapshot / "build.md", follow_symlinks=False)
            shutil.copytree(artifacts, snapshot / "artifacts", symlinks=True)
        if solution_digest(snapshot) != solution_fingerprint:
            raise ValueError("Restore the validated Builder files before publishing final artifacts")
        copies = {snapshot / source.relative_to(build) if source.is_relative_to(artifacts) else source: target
                  for source, target in files.items()}
        return publish_files(run, evidence, build, copies, files, accepted, solution_fingerprint)


def publish_files(run, evidence, build, files, link_files, accepted, solution_fingerprint):
    layout = RunLayout(run)
    accepted_source = evidence / "patch.diff" if build is None else layout.recommendation(evidence)
    accepted_bytes = None
    if accepted is not None:
        accepted_bytes = accepted_artifact(accepted_source, accepted, solution_fingerprint)
    entries = list(inventory(files))
    manifest = {str(dst.relative_to(layout.root)): "directory" if directory else "file"
                for _, dst, directory in entries}
    marker = record(evidence, "publication")
    if not marker:
        shared = []
        for _, target, directory in entries:
            with pinned_parent(target, allow_missing=True):
                if directory and not target.is_symlink() and target.is_dir():
                    shared.append(str(target.relative_to(layout.root)))
                elif target.exists() or target.is_symlink():
                    raise ValueError(f"Move the existing {target} aside and resume to publish final files")
        save(evidence, "publication", "READY", entries=manifest, shared=shared)
    elif marker.get("entries") != manifest:
        raise ValueError("Published file list differs from the accepted attempt")

    with TemporaryDirectory(dir=run) as folder:
        for source, target, directory in entries:
            with pinned_parent(source), pinned_parent(target):
                if directory:
                    if target.is_symlink() or (target.exists() and not target.is_dir()):
                        raise ValueError(f"Expected a real directory at {target}. Move the conflict aside and resume.")
                    target.mkdir(exist_ok=True)
                    continue
                if source.is_symlink():
                    resolved = source.resolve(strict=True)
                    dest = files.get(resolved)
                    if dest is None:
                        top = next((parent for parent in resolved.parents if parent in files), None)
                        if top is None:
                            raise ValueError(f"Link outside published files: {source}")
                        dest = files[top] / resolved.relative_to(top)
                    relative = os.path.relpath(dest, target.parent)
                    if target.is_symlink() and os.readlink(target) == relative:
                        continue
                    if not target.exists() and not target.is_symlink():
                        target.symlink_to(relative)
                        continue
                elif target.is_file() and not target.is_symlink():
                    continue
                if target.exists() or target.is_symlink():
                    raise ValueError(f"Conflicting published file at {target}. Move it aside and resume.")
                temp = Path(folder) / "copy"
                if source == layout.recommendation(evidence):
                    temp.write_text(markdown_links.render(accepted_bytes.decode() if accepted_bytes is not None else source.read_text(encoding="utf-8"), link_files), encoding="utf-8")
                elif source == accepted_source and accepted_bytes is not None:
                    temp.write_bytes(accepted_bytes)
                else:
                    shutil.copy2(source, temp)
                # Linking a finished temporary copy never replaces a concurrent edit.
                os.link(temp, target)
                temp.unlink()
