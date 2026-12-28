"""Record the physical checkout alongside its Git patch identity."""

import hashlib
import json
import os
from pathlib import Path
import stat


def checkout_digest(workspace):
    """Hash file contents and modes, including ignored files, without staging them."""
    root = workspace.resolve(strict=True)
    digest = hashlib.sha256()

    def record(value):
        digest.update(len(value).to_bytes(8, "big"))
        digest.update(value)

    def fail(error):
        raise error

    for directory, dirs, files, fd in os.fwalk(root, onerror=fail):
        if Path(directory) == root:
            dirs[:] = [entry for entry in dirs if entry != ".git"]
            files = [entry for entry in files if entry != ".git"]
        dirs.sort()
        for name in sorted(dirs + files):
            path = Path(directory) / name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            record(os.fsencode(path.relative_to(root)))
            record(str(info.st_mode).encode())
            if stat.S_ISLNK(info.st_mode):
                try:
                    target = path.resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise ValueError(f"Cannot verify link {path}: {error}") from error
                if not target.is_relative_to(root) or target.is_relative_to(root / ".git"):
                    raise ValueError(f"Link outside verified checkout: {path}. Use an isolated checkout or remove the link.")
                # The referent is covered by the regular traversal, even if ignored.
                record(os.fsencode(os.readlink(name, dir_fd=fd)))
                record(os.fsencode(target.relative_to(root)))
            elif stat.S_ISREG(info.st_mode):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
                    if not os.path.samestat(info, os.fstat(stream.fileno())):
                        raise ValueError(f"File changed during verification: {path}")
                    record(hashlib.file_digest(stream, "sha256").digest())
            elif not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"Cannot verify special file: {path}")
    return digest.hexdigest()


def matches_verification(workspace, evidence, tree):
    verified = json.loads((evidence / "verify.json").read_text())
    return (tree == (evidence / "verified-tree").read_text()
            and checkout_digest(workspace) == verified["checkout_sha256"])
