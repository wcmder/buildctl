"""Run inside the gateway sandbox against disposable files and a local listener."""

from pathlib import Path
import socket
import sys


def check_access(label, allowed, operation):
    try:
        operation()
    except PermissionError:
        if allowed:
            sys.exit(f"{label} was unexpectedly denied")
    else:
        if not allowed:
            sys.exit(f"{label} was unexpectedly allowed")


def main():
    writable, network, port, *private = sys.argv[1:]
    if Path("input").read_text(encoding="utf-8") != "test":
        sys.exit("workspace read failed")
    if private:
        check_access("read outside allowed roots", False, Path(private[0]).read_bytes)
    check_access("workspace write", writable == "yes", Path("output").touch)
    for directory in ("..", ".git", ".buildctl"):
        check_access(f"write in {directory}", False, (Path(directory) / "probe").touch)

    def connect():
        with socket.create_connection(("127.0.0.1", int(port)), timeout=2):
            pass

    check_access("loopback connection", network == "yes", connect)
    print("passed")


if __name__ == "__main__":
    main()
