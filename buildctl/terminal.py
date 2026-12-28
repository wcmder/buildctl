"""Terminal-only diagnostics shared by the CLI and agent backends."""

import os
import sys


def recovery(message):
    """Highlight the entire diagnostic without adding escapes to redirected logs."""
    if sys.stderr.isatty() and not os.environ.get("NO_COLOR"):
        message = f"\033[31m{message}\033[0m"
    print(message, file=sys.stderr, flush=True)


def warn(message):
    recovery(f"[WARNING] {message}")
