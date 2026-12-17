"""File access in students' folders, which their code can write to.

A notebook can replace any file in its folder with a symbolic link, named pipe
or enormous file. The hub runs outside the sandbox, so following such a link
would read or write other students' work or the hub's own files on the
student's behalf. These helpers only ever touch a regular file of that name.

The folder itself is not under the student's control (it is the sandbox's
mount point), so only the last path component needs care.
"""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path

MAX_BYTES = 100 * 1024 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_BINARY = getattr(os, "O_BINARY", 0)


def is_regular(path: Path) -> bool:
    """Whether *path* is a regular file, not following a link."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def read_bytes(path: Path) -> bytes:
    """Contents of a regular file; FileNotFoundError for anything else."""
    if not is_regular(path):
        raise FileNotFoundError(f"Not a regular file: {path.name}")
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _NONBLOCK | _BINARY)
    except OSError as e:
        raise FileNotFoundError(f"Cannot read {path.name}") from e
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES:
            raise FileNotFoundError(f"Not a readable file: {path.name}")
        return f.read(MAX_BYTES)


def read_text(path: Path) -> str:
    return read_bytes(path).decode("utf-8").replace("\r\n", "\n")


def _create(path: Path, data: bytes) -> None:
    """Create *path*, failing if anything (even a dangling link) is there."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _BINARY
    with os.fdopen(os.open(path, flags, 0o644), "wb") as f:
        f.write(data)


def write_bytes(path: Path, data: bytes) -> None:
    """Write *path*, replacing whatever is there rather than following it."""
    tmp = path.with_name(f".{secrets.token_hex(8)}.tmp")
    _create(tmp, data)
    os.replace(tmp, path)


def write_text(path: Path, text: str) -> None:
    write_bytes(path, text.encode("utf-8"))


def create_bytes(path: Path, data: bytes) -> bool:
    """Write *path* only if nothing is there; returns whether it was written."""
    try:
        _create(path, data)
    except FileExistsError:
        return False
    return True


def touch(path: Path) -> None:
    """Set *path* (an empty marker file) to the current time."""
    write_bytes(path, b"")
