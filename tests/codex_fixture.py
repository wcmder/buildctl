"""Execute local Codex fixtures without depending on shebang or shell handling."""

import sys

from buildctl.processes import run_command


def run_codex_fixture(argv, **kwargs):
    if argv[0] == "fixture-sandbox":
        if argv[1] != "sandbox":
            raise AssertionError("expected a direct sandbox command")
        return run_command(argv[argv.index("--") + 1:], **kwargs)
    return run_command([sys.executable, *argv], **kwargs)
