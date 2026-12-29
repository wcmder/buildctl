"""Record the physical checkout alongside its Git patch identity."""

import hashlib
import json
import os
import re
from typing import NamedTuple
from pathlib import Path
import stat


def checkout_digest(workspace, *, exclude_git=True):
    """Hash file contents and modes, including ignored files, without staging them."""
    root = workspace.resolve(strict=True)
    digest = hashlib.sha256()
    # Reuse one buffer per traversal while still reading every file in full.
    buffer = memoryview(bytearray(256 * 1024))

    def record(value):
        digest.update(len(value).to_bytes(8, "big"))
        digest.update(value)

    def fail(error):
        raise error

    for directory, dirs, files, fd in os.fwalk(root, onerror=fail):
        parent = Path(directory)
        if exclude_git and parent == root:
            dirs[:] = [entry for entry in dirs if entry != ".git"]
            files = [entry for entry in files if entry != ".git"]
        relative = parent.relative_to(root)
        prefix = os.fsencode(relative) + b"/" if relative.parts else b""
        dirs.sort()
        for name in sorted(dirs + files):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            record(prefix + os.fsencode(name))
            record(str(info.st_mode).encode())
            if stat.S_ISLNK(info.st_mode):
                path = parent / name
                try:
                    target = path.resolve(strict=True)
                except (OSError, RuntimeError) as error:
                    raise ValueError(f"Cannot verify link {path}: {error}") from error
                if not target.is_relative_to(root) or (exclude_git and target.is_relative_to(root / ".git")):
                    raise ValueError(f"Link outside verified checkout: {path}. Use an isolated checkout or remove the link.")
                # The referent is covered by the regular traversal, even if ignored.
                record(os.fsencode(os.readlink(name, dir_fd=fd)))
                record(os.fsencode(target.relative_to(root)))
            elif stat.S_ISREG(info.st_mode):
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(name, flags, dir_fd=fd), "rb", buffering=0) as stream:
                    if not os.path.samestat(info, os.fstat(stream.fileno())):
                        raise ValueError(f"File changed during verification: {parent / name}")
                    content = hashlib.sha256()
                    while size := stream.readinto(buffer):
                        content.update(buffer[:size])
                    record(content.digest())
            elif not stat.S_ISDIR(info.st_mode):
                raise ValueError(f"Cannot verify special file: {parent / name}")
    return digest.hexdigest()


def solution_digest(build):
    """Bind independent validation to the draft and the entire deliverable tree."""
    draft = build / "build.md"
    artifacts = build / "artifacts"
    if draft.is_symlink() or not draft.is_file() or artifacts.is_symlink() or not artifacts.is_dir():
        raise ValueError(f"Restore the original Builder draft and artifacts directory in {build} before resuming")
    with draft.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256")
    digest.update(bytes.fromhex(checkout_digest(artifacts, exclude_git=False)))
    return digest.hexdigest()


class CheckoutIdentity(NamedTuple):
    tree: str
    digest: str


def verified_identity(evidence, *, require_pass=True):
    """Metadata outside the two identity fields cannot indicate a checkout change."""
    try:
        report = json.loads((evidence / "verify.json").read_text())
        tree = (evidence / "verified-tree").read_text().strip()
        digest = report["checkout_sha256"]
        if (not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", tree)
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or (require_pass and report.get("outcome") != "PASS")):
            raise ValueError
        return CheckoutIdentity(tree, digest)
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise ValueError(f"Restore valid verification evidence in {evidence}") from error


def matches_verification(workspace, evidence, tree, *, expected=None):
    # Failed checks still need an integrity comparison before Reviewer dispatch.
    actual = CheckoutIdentity(tree, checkout_digest(workspace))
    return (expected is None or actual == expected) and actual == verified_identity(evidence, require_pass=False)


def verification_digest(evidence):
    """Bind the checked identity, result and structured check observations."""
    try:
        identity = verified_identity(evidence, require_pass=False)
        outcome = json.loads((evidence / "verify.json").read_text())["outcome"]
        checks = json.loads((evidence / "checks.json").read_text())
        if outcome not in {"PASS", "FAIL"} or not isinstance(checks, list):
            raise ValueError
        return hashlib.sha256(json.dumps((identity, outcome, checks), sort_keys=True).encode()).hexdigest()
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise ValueError(f"Restore valid verification evidence in {evidence}") from error


def require_verification(evidence, expected):
    if expected is None or verification_digest(evidence) != expected:
        raise ValueError(f"Restore original verification evidence in {evidence}. It conflicts with the checkpoint.")
