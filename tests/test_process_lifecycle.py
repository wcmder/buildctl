"""Native lifecycle checks using short-lived local workers and private pipes."""

from contextlib import ExitStack
import os
import select
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from buildctl.processes import owned_process


# The only worker action is a bounded wait on a private pipe. The supervisor
# releases it after cleanup. EOF reports termination without relying on PID reuse.
WORKER = """
import os, select, sys
reader, writer = map(int, sys.argv[1:])
os.write(writer, b"R")
if select.select([reader], [], [], 4)[0] and os.read(reader, 1):
    os.write(writer, b"A")
"""
LEADER = """
import subprocess, sys
reader, writer, separate, code = map(int, sys.argv[1:5])
worker = subprocess.Popen([sys.executable, "-I", "-B", "-c", sys.argv[5], str(reader), str(writer)],
                          pass_fds=(reader, writer), start_new_session=bool(separate))
if not sys.stdin.buffer.read(1):
    worker.wait(timeout=6)
sys.exit(code)
"""


def receive(fd, timeout):
    if not select.select([fd], [], [], timeout)[0]:
        raise TimeoutError("Worker did not respond before the lifecycle check deadline")
    return os.read(fd, 1)


def worker_survived(outcome, *, separate=False):
    """Return whether the worker could acknowledge a request after group cleanup."""
    with ExitStack() as stack:
        root = stack.enter_context(TemporaryDirectory(prefix="owned-worker-"))
        request, release = os.pipe()
        reply, ready = os.pipe()
        writer = stack.enter_context(os.fdopen(ready, "wb"))
        for fd in (request, release, reply):
            stack.callback(os.close, fd)
        command = [sys.executable, "-I", "-B", "-c", LEADER, str(request), str(ready),
                   str(int(separate)), "1" if outcome == "failure" else "0", WORKER]
        expected = {"timeout": subprocess.TimeoutExpired, "interrupt": KeyboardInterrupt,
                    "failure": subprocess.CalledProcessError}.get(outcome)
        try:
            with owned_process(command, pass_fds=(request, ready), cwd=root, stdin=subprocess.PIPE,
                               env={"HOME": root, "TMPDIR": root}, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL) as leader:
                writer.close()
                if receive(reply, 3) != b"R":
                    raise AssertionError("Worker did not confirm startup")
                if outcome == "interrupt":
                    raise KeyboardInterrupt
                if outcome == "timeout":
                    leader.wait(timeout=0.05)
                else:
                    leader.communicate(input=b"X", timeout=2)
                    if leader.returncode:
                        raise subprocess.CalledProcessError(leader.returncode, command)
        except (KeyboardInterrupt, subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            if expected is None or not isinstance(error, expected):
                raise
        else:
            if expected is not None:
                raise AssertionError(f"Expected {outcome} was not observed")
        if leader.returncode is None:
            raise AssertionError("Leader was not reaped")
        # The parent still owns a copy of the read descriptor so a closed
        # worker cannot turn this observation into a broken pipe.
        os.write(release, b"X")
        response = receive(reply, 2)
        if response == b"A":
            if receive(reply, 2):
                raise AssertionError("Unexpected data after worker acknowledgement")
            return True
        if response:
            raise AssertionError("Unexpected worker response")
        return False


@unittest.skipUnless(sys.platform == "darwin", "native macOS process groups")
class ProcessLifecycle(unittest.TestCase):
    def test_group_cleanup(self):
        for outcome in ("success", "failure", "timeout", "interrupt"):
            with self.subTest(outcome=outcome):
                self.assertFalse(worker_survived(outcome))
