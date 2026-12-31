"""Record the physical checkout alongside its Git patch identity."""

import hashlib
import json
import os
import re
from typing import NamedTuple
from pathlib import Path
import stat


def venv_interpreter(root):
    """Find the external Python executable recorded by a standard root venv."""
    config = root / ".venv/pyvenv.cfg"
    if config.is_symlink() or config.parent.is_symlink() or not config.is_file():
        return None
    for line in config.read_text(errors="replace", encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() != "executable":
            continue
        executable = Path(value.strip())
        if executable.is_absolute() and re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", executable.name):
            try:
                target = executable.resolve(strict=True)
                return target if not target.is_relative_to(root) else None
            except (OSError, RuntimeError):
                return None
    return None


def checkout_digest(workspace, *, exclude_git=True):
    """Hash file contents and modes, including ignored files, without staging them."""
    if os.name == "nt":
        from .windows_files import checkout_digest as windows_digest

        return windows_digest(workspace, exclude_git=exclude_git)
    root = workspace.resolve(strict=True)
    digest = hashlib.sha256()
    interpreter = venv_interpreter(root) if exclude_git else None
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
                record(os.fsencode(os.readlink(name, dir_fd=fd)))
                if target.is_relative_to(root) and not (exclude_git and target.is_relative_to(root / ".git")):
                    # The referent is covered by the regular traversal, even if ignored.
                    record(os.fsencode(target.relative_to(root)))
                elif target == interpreter and relative == Path(".venv/bin"):
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    with os.fdopen(os.open(target, flags), "rb") as stream:
                        executable = os.fstat(stream.fileno())
                        if not stat.S_ISREG(executable.st_mode) or not executable.st_mode & 0o111:
                            raise ValueError(f"Invalid virtual-environment interpreter: {target}")
                        record(os.fsencode(target))
                        record(str(executable.st_mode).encode())
                        record(hashlib.file_digest(stream, "sha256").digest())
                else:
                    raise ValueError(f"Link outside verified checkout: {path}. Use an isolated checkout or remove the link.")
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
    if os.name == "nt":
        from contextlib import ExitStack
        from .windows_files import Files

        files = Files()
        with ExitStack() as stack:
            files.pin(build, stack)
            handle, _ = stack.enter_context(files.open(draft))
            digest = files.hash_content(handle)
    else:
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
        report = json.loads((evidence / "verify.json").read_text(encoding="utf-8"))
        tree = (evidence / "verified-tree").read_text(encoding="utf-8").strip()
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


def _verification_snapshot(evidence):
    """Bind the checked identity, result and structured check observations."""
    try:
        identity = verified_identity(evidence, require_pass=False)
        outcome = json.loads((evidence / "verify.json").read_text(encoding="utf-8"))["outcome"]
        checks = json.loads((evidence / "checks.json").read_text(encoding="utf-8"))
        if outcome not in {"PASS", "FAIL"} or not isinstance(checks, list):
            raise ValueError
        digest = hashlib.sha256(json.dumps((identity, outcome, checks), sort_keys=True).encode()).hexdigest()
        return digest, checks
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise ValueError(f"Restore valid verification evidence in {evidence}") from error


def verification_digest(evidence):
    return _verification_snapshot(evidence)[0]


def require_verification(evidence, expected):
    digest, checks = _verification_snapshot(evidence)
    if expected is None or digest != expected:
        raise ValueError(f"Restore original verification evidence in {evidence}. It conflicts with the checkpoint.")
    return checks


def verification_summary(evidence, expected):
    """Describe only checkpoint-bound Runner results, including inherited checks."""
    if expected is None:
        return "No Runner Verify result was committed for this attempt."
    checks = require_verification(evidence, expected)
    if not checks:
        return "No manifest check results were recorded."
    origin = checks[0].get("attempt")
    launcher = checks[0].get("launcher")
    context = "source attempt and launcher unrecorded"
    if origin and launcher:
        environment = "direct" if launcher == "direct" else f"{launcher} offline sandbox"
        context = f"attempt {origin}, {environment}"
        if str(origin) != evidence.name:
            context += f", reused in attempt {evidence.name}"
    passed = sum(check.get("exit_code") == 0 for check in checks)
    noun = "check" if len(checks) == 1 else "checks"
    lines = [f"**Runner Verify ({context})** — {passed}/{len(checks)} manifest {noun} passed."]
    for check in checks:
        stats = check.get("unittest")
        details = []
        if check.get("exit_code") != 0:
            if "exit_code" in check:
                details.append(f"exit {check['exit_code']}")
            else:
                reason = {"timeout": "timed out", "launch_error": "command could not start"}
                details.append(reason.get(check.get("status"), "command error"))
        if stats:
            details.append(f"{stats['total']} test" + ("" if stats["total"] == 1 else "s"))
            if check["exit_code"] == 0:
                count = stats["total"] - stats.get("skipped", 0) - stats.get("expected failures", 0)
                details.append(f"{count} passed")
            for name, number in stats.items():
                if name == "total":
                    continue
                label = name
                if number == 1:
                    label = "unexpected success" if name == "unexpected successes" else name.removesuffix("s")
                details.append(f"{number} {label}")
        if details:
            lines.append(f"- `{check.get('name', 'check')}` — " + ", ".join(details))
    return "\n".join(lines)
