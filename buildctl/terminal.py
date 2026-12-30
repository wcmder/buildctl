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


def configure_windows_streams():
    if sys.platform == "win32":
        for stream in (sys.stdin, sys.stdout, sys.stderr):
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure and not stream.isatty():
                reconfigure(encoding="utf-8", errors="backslashreplace")


def prompt_multiline(label, *, empty_exits=False, retry=False):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return input(label).strip()

    from prompt_toolkit import prompt
    from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.keys import Keys

    bindings = KeyBindings()

    @bindings.add("c-d")
    @bindings.add("c-m")
    def submit(event):
        event.current_buffer.validate_and_handle()

    @bindings.add("c-j")
    @bindings.add("escape", "c-m")
    def newline(event):
        event.current_buffer.insert_text("\n")

    # Preserve prompt-toolkit's bindings when the terminal reports Ctrl keys as CSI-u.
    extended_keys = {
        f"\x1b[{ord(letter)};5u": ANSI_SEQUENCES[chr(ord(letter) - 96)]
        for letter in "abcdefghijklmnopqrstuvwxyz"
    }
    extended_keys.update({
        "\x1b[13;2u": Keys.ControlJ,
        "\x1b[27;2;13~": Keys.ControlJ,
        "\x1b[27u": Keys.Escape,
    })
    original_keys = {sequence: ANSI_SEQUENCES.get(sequence) for sequence in extended_keys}
    ANSI_SEQUENCES.update(extended_keys)
    print("Enter submits. Shift+Enter or Ctrl+J adds a line."
          + (" Submit a blank follow-up to exit." if empty_exits else ""))
    try:
        # Request distinct modified keys and restore the terminal's prior mode on exit.
        if sys.platform != "win32":
            sys.stdout.write("\x1b[>1u")
            sys.stdout.flush()
        message = [("ansired", label)] if retry else label
        return prompt(message, multiline=True, key_bindings=bindings).strip()
    finally:
        if sys.platform != "win32":
            sys.stdout.write("\x1b[<u")
            sys.stdout.flush()
        for sequence, original in original_keys.items():
            if original is None:
                del ANSI_SEQUENCES[sequence]
            else:
                ANSI_SEQUENCES[sequence] = original
