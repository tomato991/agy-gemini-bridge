"""Private runtime state for the stdio MCP shim."""
import contextlib
import json
import os
import stat

def _runtime_dir():
    explicit = os.environ.get("AGY_BRIDGE_RUNTIME_DIR")
    data = os.environ.get("PLUGIN_DATA", "")
    if explicit:
        return explicit
    if os.path.isabs(data):
        return os.path.join(data, "mcp-runtime")
    return os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", f"agy-bridge-{os.getuid()}")


def _private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid():
            raise PermissionError("MCP runtime directory owner mismatch")
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)


def _private_file_fd(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise PermissionError("Unsafe MCP runtime state file")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_epoch(ep_file):
    with contextlib.suppress(OSError, ValueError), os.fdopen(_private_file_fd(ep_file, os.O_RDONLY), "r", encoding="utf-8") as fh:
        return d if isinstance((d := json.load(fh)), dict) else {}
    return {}
