"""Own Windows subprocess trees before allowing them to run."""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import subprocess
from threading import Lock, Thread


class BasicLimits(ctypes.Structure):
    _fields_ = [
        ("per_process_time", ctypes.c_longlong), ("per_job_time", ctypes.c_longlong),
        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t), ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t), ("priority_class", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    ]


class ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", BasicLimits), ("io_counters", ctypes.c_ulonglong * 6),
        ("process_memory_limit", ctypes.c_size_t), ("job_memory_limit", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t),
    ]


def _function(library, name, result, *arguments):
    function = getattr(library, name)
    function.argtypes = arguments
    function.restype = result
    return function


@contextmanager
def owned_process(argv, **options):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = wintypes.HANDLE
    dword = wintypes.DWORD
    create = _function(kernel, "CreateJobObjectW", handle, ctypes.c_void_p, wintypes.LPCWSTR)
    configure = _function(kernel, "SetInformationJobObject", wintypes.BOOL, handle,
                          ctypes.c_int, ctypes.c_void_p, dword)
    assign = _function(kernel, "AssignProcessToJobObject", wintypes.BOOL, handle, handle)
    terminate = _function(kernel, "TerminateJobObject", wintypes.BOOL, handle, wintypes.UINT)
    close = _function(kernel, "CloseHandle", wintypes.BOOL, handle)
    # Popen closes the primary thread handle, so resume through the process handle.
    resume = _function(ctypes.WinDLL("ntdll"), "NtResumeProcess", wintypes.LONG, handle)

    job = create(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    process = None
    watcher = None
    job_lock = Lock()
    job_closed = False
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not configure(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        flags = options.pop("creationflags", 0) | 0x00000004  # CREATE_SUSPENDED
        process = subprocess.Popen(argv, creationflags=flags, **options)
        try:
            if not assign(job, int(process._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
            status = resume(int(process._handle))
            if status:
                raise OSError(f"Could not resume owned process (NTSTATUS 0x{status & 0xffffffff:08x})")
        except BaseException:
            process.kill()
            raise
        def finish_descendants():
            process.wait()
            with job_lock:
                if not job_closed:
                    terminate(job, 1)

        # Descendants may inherit captured pipes. End their lifetime when the
        # leader exits, even while communicate is waiting for pipe EOF.
        watcher = Thread(target=finish_descendants, daemon=True)
        watcher.start()
        yield process
    finally:
        with job_lock:
            close(job)
            job_closed = True
        if watcher is not None and watcher.ident is not None:
            watcher.join()
        if process is not None:
            try:
                with process:
                    process.wait()
            finally:
                # Popen closes the streams but retains the OS process handle.
                process._handle.Close()
