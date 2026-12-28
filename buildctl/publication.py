"""Publish independent final files from a committed staging attempt."""

from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from .evidence import record
from .handoffs import save


def destinations(run, evidence, build):
    """Keep the Builder's detailed design separate from the reviewed solution."""
    if build is None:
        return {evidence / "patch.diff": run.parent / "patch.diff"}
    entries = sorted((build / "artifacts").iterdir())
    reserved = {"summary.md", "solution.md", "staging", "summary.md.tmp"}
    used = reserved.union(p.name.casefold() for p in entries)
    result = {}
    for source in entries:
        name = source.name
        if name.casefold() in reserved:
            name = "design.md" if name.casefold() == "solution.md" else "builder-" + name
            while name.casefold() in used:
                name = "builder-" + name
            used.add(name.casefold())
        result[source] = run.parent / name
    result[run / "solution.md"] = run.parent / "solution.md"
    return result


def public_links(text, files):
    for source, target in sorted(files.items(), key=lambda pair: -len(str(pair[0]))):
        text = text.replace(str(source), str(target))
    return text


def publish(run, evidence, build):
    """Record ownership before copying so interrupted publication can resume."""
    files = destinations(run, evidence, build)
    names = [target.name for target in files.values()]
    marker = record(evidence, "publication")
    if not marker:
        for target in files.values():
            if target.exists() or target.is_symlink():
                raise ValueError(f"Move the existing {target} aside and resume to publish final files")
        save(evidence, "publication", "READY", names=names)
    elif marker["names"] != names:
        raise ValueError("Published file list differs from the accepted attempt")
    for source, target in files.items():
        if target.exists() or target.is_symlink():
            continue
        with TemporaryDirectory(dir=run) as folder:
            temp = Path(folder) / target.name
            if source.is_symlink():
                temp.symlink_to(public_links(str(source.resolve()), files))
            elif source.is_dir():
                shutil.copytree(source, temp, symlinks=True)
            elif source == run / "solution.md":
                temp.write_text(public_links(source.read_text(), files))
            else:
                shutil.copy2(source, temp)
            temp.rename(target)


def archive(run, previous):
    """Keep user edits and remove only files owned by the previous publication."""
    for name in record(previous, "publication").get("names", []):
        if Path(name).name != name or name in {"", "..", "staging"}:
            raise ValueError("Invalid published filename")
        path = run.parent / name
        if path.exists() or path.is_symlink():
            folder = previous / "published"
            folder.mkdir(exist_ok=True)
            path.rename(folder / name)
