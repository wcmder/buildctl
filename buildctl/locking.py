"""Nonblocking run locks on POSIX and Windows."""

from contextlib import contextmanager
import errno
import os


@contextmanager
def run_lock(path, workspace):
    with path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                # Lock a fixed range even when the file is empty.
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            contended = (error.errno in {errno.EACCES, errno.EDEADLK}
                         if os.name == "nt" else isinstance(error, BlockingIOError))
            if contended:
                raise ValueError(f"another process is already running in {workspace}") from error
            raise
        yield
