"""Run commands in owned process groups and clean up on every exit."""

from contextlib import contextmanager, suppress
import os
import signal
import subprocess

from .terminal import warn


@contextmanager
def owned_process(argv, **options):
    if os.name == "nt":
        from .windows_process import owned_process as windows_process

        with windows_process(argv, **options) as process:
            yield process
        return
    with subprocess.Popen(argv, start_new_session=True, **options) as process:
        try:
            yield process
        except BaseException:
            finish_group(process, failed=True)
            raise
        else:
            finish_group(process, failed=False)


def finish_group(process, *, failed):
    """Always reap the leader. A secondary cleanup failure cannot replace the primary."""
    errors = []
    try:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    except OSError as error:
        errors.append(error)
        if process.returncode is None:
            try:
                process.kill()
            except OSError as kill_error:
                errors.append(kill_error)
    try:
        process.wait()
    except OSError as error:
        errors.append(error)
    for error in errors:
        warn(f"Process group cleanup failed ({type(error).__name__}, errno={error.errno})")
    if errors and not failed:
        raise errors[0]


def run_command(argv, *, timeout, input=None, check=False, capture_output=False, **options):
    if input is not None:
        options["stdin"] = subprocess.PIPE
    if capture_output:
        options.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with owned_process(argv, **options) as process:
        stdout, stderr = process.communicate(input, timeout=timeout)
        result = subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)
        if check:
            result.check_returncode()
        return result
