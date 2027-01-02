"""Shared filesystem hardening helpers for private caches and SQLite stores."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Optional

SYSTEM_SYMLINK_ROOTS = frozenset(
    {
        Path("/"),
        Path("/tmp"),
        Path("/var"),
        Path("/private"),
        Path("/private/tmp"),
        Path("/private/var"),
    }
)


def reject_symlink(path: Path) -> bool:
    """Return True if path is a symlink or cannot be inspected safely."""
    try:
        return path.is_symlink()
    except OSError:
        return True


def has_symlink_ancestor(path: Path) -> bool:
    """Return True if path or any non-system ancestor is a symlink."""
    for parent in (path, *path.parents):
        if parent in SYSTEM_SYMLINK_ROOTS:
            break
        if reject_symlink(parent):
            return True
    return False


def ensure_private_dir(path: Path, mode: int = 0o700) -> bool:
    """Ensure directory exists without symlink ancestors and enforce private mode."""
    if has_symlink_ancestor(path):
        return False
    try:
        path.mkdir(parents=True, exist_ok=True, mode=mode)
    except OSError:
        return False
    if has_symlink_ancestor(path):
        return False
    with suppress(OSError):
        path.chmod(mode)
    return True


def open_regular_nofollow_read(path: Path) -> Optional[int]:
    """Open a regular file read-only with O_NOFOLLOW, returning fd or None."""
    if reject_symlink(path) or has_symlink_ancestor(path.parent):
        return None
    fd = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
        nonblock = getattr(os, "O_NONBLOCK", 0)
        if nonblock and hasattr(fcntl, "F_GETFL") and hasattr(fcntl, "F_SETFL"):
            current_flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, current_flags & ~nonblock)
        return fd
    except OSError:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)
        return None


def read_bounded_regular_bytes(path: Path, *, max_bytes: int) -> Optional[bytes]:
    """Read up to max_bytes from a regular file without following symlinks."""
    fd = open_regular_nofollow_read(path)
    if fd is None:
        return None
    try:
        st = os.fstat(fd)
        if st.st_size > max_bytes:
            return None
        stream = os.fdopen(fd, "rb")
        fd = -1
        with stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            return None
        return data
    except OSError:
        return None
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)


def open_sqlite_persistent_nofollow(
    path: Path, *, timeout: float = 10.0
) -> tuple[sqlite3.Connection, tuple[int, int], tuple[int, int]]:
    """Open a verified no-symlink SQLite connection and return (conn, file_dev_ino, parent_dev_ino)."""
    parent = path.parent
    if not ensure_private_dir(parent, mode=0o700):
        raise OSError(f"Refusing unsafe directory: {parent.name}")
    if reject_symlink(path) or has_symlink_ancestor(parent):
        raise OSError(f"Refusing symlink target: {path.name}")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    conn: sqlite3.Connection | None = None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Not a regular file: {path.name}")
        with suppress(OSError):
            os.fchmod(fd, 0o600)
        if reject_symlink(path) or has_symlink_ancestor(parent):
            raise OSError(f"Refusing symlink target: {path.name}")
        conn = sqlite3.connect(path, timeout=timeout)
        conn_st = os.fstat(fd)
        disk_st = os.lstat(path)
        parent_st = os.lstat(parent)
        if (
            not stat.S_ISREG(disk_st.st_mode)
            or not stat.S_ISDIR(parent_st.st_mode)
            or disk_st.st_ino != st.st_ino
            or disk_st.st_dev != st.st_dev
            or conn_st.st_ino != st.st_ino
            or conn_st.st_dev != st.st_dev
        ):
            raise OSError(f"Backing file replaced during open: {path.name}")
        if reject_symlink(path) or has_symlink_ancestor(parent):
            raise OSError(f"Refusing symlink target: {path.name}")
        return conn, (st.st_dev, st.st_ino), (parent_st.st_dev, parent_st.st_ino)
    except BaseException:
        if conn is not None:
            with suppress(Exception):
                conn.close()
        raise
    finally:
        with suppress(OSError):
            os.close(fd)


@contextmanager
def open_sqlite_regular_nofollow(path: Path, *, timeout: float = 10.0) -> Iterator[sqlite3.Connection]:
    """Ensure SQLite backing file is a private regular file without symlinks, then connect."""
    conn, _file_id, _parent_id = open_sqlite_persistent_nofollow(path, timeout=timeout)
    try:
        yield conn
    finally:
        conn.close()


def write_atomic_private_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> bool:
    """Atomically write bytes to path using a temp file in the same directory."""
    parent = path.parent
    if not ensure_private_dir(parent, mode=0o700):
        return False
    if reject_symlink(path):
        return False
    tmp_path: Optional[Path] = None
    try:
        fd, raw_tmp = tempfile.mkstemp(prefix=".tmp_", dir=str(parent))
        tmp_path = Path(raw_tmp)
        try:
            with suppress(OSError):
                os.fchmod(fd, mode)
            view = memoryview(data)
            total = 0
            while total < len(data):
                written = os.write(fd, view[total:])
                if written <= 0:
                    raise OSError("Short write")
                total += written
            with suppress(OSError):
                os.fsync(fd)
        finally:
            os.close(fd)
        lock_path = path.with_name(f".{path.name}.lock")
        if reject_symlink(lock_path) or has_symlink_ancestor(parent):
            return False
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                return False
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                if reject_symlink(path) or has_symlink_ancestor(parent):
                    return False
                os.replace(tmp_path, path)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
        tmp_path = None
        return True
    except OSError:
        return False
    finally:
        if tmp_path is not None:
            with suppress(OSError):
                tmp_path.unlink()
