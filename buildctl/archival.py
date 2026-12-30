"""Archive only owned outputs after a committed follow-up."""

import errno
import os
from pathlib import Path

from .evidence import record
from .windows_files import pinned_parent, validate_relative


def archive(layout, previous):
    marker = record(previous, "publication")
    entries = marker.get("entries", {})
    shared = set(marker.get("shared", []))
    destination = previous / "published"
    directories = []
    if os.name == "nt":
        for name in entries:
            validate_relative(name)
        if len({str(Path(name)).casefold() for name in entries}) != len(entries):
            raise ValueError("Case-insensitive collision in published filenames")
    for name in sorted(entries, key=lambda path: len(Path(path).parts)):
        kind = entries[name]
        relative = Path(name)
        if (relative.is_absolute() or not relative.parts or ".." in relative.parts
                or relative.parts[0].casefold() in {"staging", "summary.md"}
                or (len(relative.parts) > 1 and entries.get(str(relative.parent)) != "directory")):
            raise ValueError("Invalid published filename")
        source = layout.root / relative
        target = destination / relative
        if os.name == "nt" and not destination.is_dir():
            with pinned_parent(destination):
                destination.mkdir(exist_ok=True)
        with pinned_parent(source, allow_missing=True), pinned_parent(target):
            if kind == "directory":
                if source.is_symlink() or (source.exists() and not source.is_dir()):
                    raise ValueError(f"Expected a real directory at {source}")
                if name not in shared:
                    directories.append(source)
                target.mkdir(parents=os.name != "nt", exist_ok=True)
            elif source.exists() or source.is_symlink():
                if (source.is_dir() and not source.is_symlink()) or target.exists() or target.is_symlink():
                    raise ValueError(f"Cannot archive conflicting output {source}")
                if os.name != "nt":
                    destination.mkdir(exist_ok=True)
                with pinned_parent(source):
                    source.rename(target)
    for directory in reversed(directories):
        try:
            with pinned_parent(directory, allow_missing=True):
                directory.rmdir()
        except OSError as error:
            # Retain unrelated files and tolerate an interruption during cleanup.
            if error.errno not in {errno.ENOTEMPTY, errno.ENOENT}:
                raise
