"""Terminal-only diagnostics shared by the CLI and agent backends."""

import logging
import os
import re
import sys


_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


def visible(text):
    """Show untrusted control bytes literally, retaining tabs and line breaks."""
    return _CONTROLS.sub(lambda m: m[0].encode("unicode_escape").decode("ascii"), str(text))


class DiagnosticFormatter(logging.Formatter):
    def format(self, record):
        return visible(super().format(record))


def display(text, *, file=None):
    print(visible(text), file=file, flush=True)


def display_patch(data):
    if sys.stdout.isatty():
        sys.stdout.write(visible(data.decode("utf-8", "backslashreplace")))
    else:
        sys.stdout.buffer.write(data)


def recovery(message):
    """Highlight the entire diagnostic without adding escapes to redirected logs."""
    message = visible(message)
    if sys.stderr.isatty() and not os.environ.get("NO_COLOR"):
        message = f"\033[31m{message}\033[0m"
    print(message, file=sys.stderr, flush=True)


def warn(message):
    recovery(f"[WARNING] {message}")
