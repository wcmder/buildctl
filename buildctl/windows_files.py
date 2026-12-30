"""Windows file handles for traversal without following reparse points."""

from contextlib import contextmanager, ExitStack
import ctypes
from ctypes import wintypes
import hashlib
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat

from .windows_process import _function

_REPARSE_POINT = 0x400
_DIRECTORY = 0x10
_RESERVED = re.compile(r"(?i)(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])(?:\.|$)")


def validate_name(name):
    if (not name or name.endswith((" ", ".")) or _RESERVED.match(name.split(".", 1)[0].rstrip())
            or any(ord(char) < 32 or char in '<>:"/\\|?*' for char in name)):
        raise ValueError(f"Unsupported Windows filename: {name}")


def validate_relative(path):
    windows = PureWindowsPath(path)
    if windows.anchor or not windows.parts:
        raise ValueError(f"Invalid Windows relative path: {path}")
    for part in windows.parts:
        validate_name(part)


class FileInformation(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("created", wintypes.FILETIME), ("accessed", wintypes.FILETIME),
        ("written", wintypes.FILETIME),
        ("volume", wintypes.DWORD), ("size_high", wintypes.DWORD),
        ("size_low", wintypes.DWORD), ("links", wintypes.DWORD),
        ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD),
    ]


class Files:
    def __init__(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = wintypes.HANDLE
        dword = wintypes.DWORD
        self.create = _function(kernel, "CreateFileW", handle, wintypes.LPCWSTR, dword, dword,
                                ctypes.c_void_p, dword, dword, handle)
        self.close = _function(kernel, "CloseHandle", wintypes.BOOL, handle)
        self.information = _function(kernel, "GetFileInformationByHandle", wintypes.BOOL,
                                     handle, ctypes.POINTER(FileInformation))
        self.file_type = _function(kernel, "GetFileType", dword, handle)

    def info(self, handle):
        info = FileInformation()
        if not self.information(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        return info

    @contextmanager
    def open(self, path, *, directory=False):
        # Deny delete sharing to pin each path component. Deny write sharing on
        # files so their contents and metadata cannot change during the read.
        handle = self.create(str(path), 0x80 if directory else 0x80000000,
                             1, None, 3, 0x02200000, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            info = self.info(handle)
            if (info.attributes & _REPARSE_POINT or self.file_type(handle) != 1
                    or bool(info.attributes & _DIRECTORY) != directory):
                raise ValueError(f"Cannot verify Windows filesystem entry: {path}")
            yield handle, info
        finally:
            self.close(handle)

    def pin(self, path, stack, *, allow_missing=False):
        path = path.absolute()
        if not re.fullmatch(r"[A-Za-z]:", path.drive):
            raise ValueError(f"Windows filesystem verification requires a drive-qualified path: {path}")
        for directory in (*reversed(path.parents), path):
            try:
                stack.enter_context(self.open(directory, directory=True))
            except FileNotFoundError:
                if not allow_missing:
                    raise
                break

    def hash_content(self, handle):
        import msvcrt

        # Transfer a duplicate to Python's stream and retain the original pin.
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        process = _function(kernel, "GetCurrentProcess", wintypes.HANDLE)()
        duplicate = _function(kernel, "DuplicateHandle", wintypes.BOOL, wintypes.HANDLE,
                              wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.HANDLE),
                              wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        copy = wintypes.HANDLE()
        if not duplicate(process, handle, process, ctypes.byref(copy), 0, False, 2):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(copy.value, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            self.close(copy)
            raise
        with os.fdopen(fd, "rb") as stream:
            return hashlib.file_digest(stream, "sha256")


def checkout_digest(root, *, exclude_git):
    files = Files()
    root = Path(os.path.abspath(root))
    digest = hashlib.sha256()

    def record(value):
        digest.update(len(value).to_bytes(8, "big"))
        digest.update(value)

    def entries(directory):
        return sorted((entry for entry in directory.iterdir()
                       if not (exclude_git and directory == root and entry.name.casefold() == ".git")),
                      key=lambda entry: entry.name)

    def walk(directory):
        before = entries(directory)
        names = set()
        for path in before:
            validate_name(path.name)
            name = path.name.casefold()
            if name in names:
                raise ValueError(f"Case-insensitive filename collision in {directory}: {path.name}")
            names.add(name)
            initial = path.lstat()
            if initial.st_file_attributes & _REPARSE_POINT:
                raise ValueError(f"Cannot verify Windows reparse point: {path}")
            is_directory = stat.S_ISDIR(initial.st_mode)
            if not is_directory and not stat.S_ISREG(initial.st_mode):
                raise ValueError(f"Cannot verify special file: {path}")
            with files.open(path, directory=is_directory) as (handle, info):
                if not os.path.samestat(initial, path.lstat()):
                    raise ValueError(f"File changed during verification: {path}")
                record(path.relative_to(root).as_posix().encode("utf-8"))
                record(str(info.attributes).encode("ascii"))
                if is_directory:
                    walk(path)
                else:
                    record(files.hash_content(handle).digest())
        if [path.name for path in before] != [path.name for path in entries(directory)]:
            raise ValueError(f"Directory changed during verification: {directory}")

    with ExitStack() as stack:
        files.pin(root, stack)
        walk(root)
    return digest.hexdigest()


@contextmanager
def pinned_parent(path, *, allow_missing=False):
    """Check existing ancestors before an artifact operation."""
    with ExitStack() as stack:
        if os.name == "nt":
            files = Files()
            files.pin(path.parent, stack, allow_missing=allow_missing)
            validate_name(path.name)
            try:
                attributes = path.lstat().st_file_attributes
            except FileNotFoundError:
                pass
            else:
                if attributes & _REPARSE_POINT:
                    raise ValueError(f"Unsupported Windows reparse point: {path}")
        yield


def copy_tree(source, target):
    files = Files()

    def copy(directory, destination):
        destination.mkdir()
        for path in sorted(directory.iterdir()):
            validate_name(path.name)
            output = destination / path.name
            if path.is_dir():
                with files.open(path, directory=True):
                    copy(path, output)
            else:
                with files.open(path):
                    shutil.copy2(path, output)

    with ExitStack() as stack:
        files.pin(source, stack)
        copy(source, target)
