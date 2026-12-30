"""Git command policy for agent shells."""

import os
import sys


READ_COMMANDS = {
    "blame", "cat-file", "check-attr", "check-ignore", "describe", "diff", "for-each-ref",
    "grep", "log", "ls-files", "ls-tree", "merge-base", "name-rev", "rev-list", "rev-parse",
    "shortlog", "show", "status",
}


def main():
    executable, *args = sys.argv[1:]
    remaining = args[:]
    while remaining and remaining[0] in {"-C", "--no-pager", "--no-optional-locks"}:
        del remaining[:2 if remaining[0] == "-C" else 1]
    if remaining != ["--version"]:
        if not remaining or remaining[0] not in READ_COMMANDS:
            sys.exit("buildctl: agent Git access is read-only; use status, diff, log, or another inspection command")
        restricted = ("--output", "--ext-diff", "--textconv", "--open-files-in-pager")
        for arg in remaining[1:]:
            if arg == "--":
                break
            option = arg.split("=", 1)[0]
            if option.startswith("-O") or (option.startswith("--") and any(
                flag.startswith(option) for flag in restricted
            )):
                sys.exit("buildctl: Git output files and external helpers are disabled for agents")
        if remaining[0] in {"diff", "log", "show"}:
            after_command = len(args) - len(remaining) + 1
            args[after_command:after_command] = ["--no-ext-diff", "--no-textconv"]
    argv = [executable, "--no-pager", "--no-optional-locks", *args]
    if sys.platform == "win32":
        # The Windows CRT exec family does not preserve argument boundaries.
        import subprocess

        sys.exit(subprocess.call(argv))
    os.execv(executable, argv)


if __name__ == "__main__":
    main()
