from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from gemini_web_core.infrastructure import secure_fs


def test_ensure_private_dir_and_reject_symlinks(tmp_path: Path) -> None:
    priv = tmp_path / "nested" / "priv"
    assert secure_fs.ensure_private_dir(priv, mode=0o700) is True
    assert priv.is_dir()
    if os.name == "posix":
        assert stat.S_IMODE(priv.stat().st_mode) == 0o700

    real_target = tmp_path / "real"
    real_target.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_target)

    assert secure_fs.reject_symlink(link_dir) is True
    assert secure_fs.has_symlink_ancestor(link_dir / "child") is True
    assert secure_fs.ensure_private_dir(link_dir / "child") is False


def test_read_bounded_regular_bytes_and_fifo(tmp_path: Path) -> None:
    file_path = tmp_path / "data.bin"
    file_path.write_bytes(b"abcdef")
    assert secure_fs.read_bounded_regular_bytes(file_path, max_bytes=6) == b"abcdef"
    assert secure_fs.read_bounded_regular_bytes(file_path, max_bytes=5) is None

    link_file = tmp_path / "link.bin"
    link_file.symlink_to(file_path)
    assert secure_fs.open_regular_nofollow_read(link_file) is None
    assert secure_fs.read_bounded_regular_bytes(link_file, max_bytes=64) is None

    if os.name == "posix" and hasattr(os, "mkfifo"):
        fifo = tmp_path / "pipe.fifo"
        os.mkfifo(fifo)
        assert secure_fs.open_regular_nofollow_read(fifo) is None
        assert secure_fs.read_bounded_regular_bytes(fifo, max_bytes=64) is None


def test_write_atomic_private_bytes_and_sqlite(tmp_path: Path) -> None:
    target = tmp_path / "sub" / "atomic.json"
    assert secure_fs.write_atomic_private_bytes(target, b"{\"ok\":true}", mode=0o600) is True
    assert target.read_bytes() == b'{"ok":true}'
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    db_path = tmp_path / "dbdir" / "store.sqlite3"
    with secure_fs.open_sqlite_regular_nofollow(db_path) as conn:
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
    assert db_path.exists()
    if os.name == "posix":
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

    symlink_db = tmp_path / "dbdir" / "link.sqlite3"
    symlink_db.symlink_to(db_path)
    with pytest.raises(OSError):
        with secure_fs.open_sqlite_regular_nofollow(symlink_db):
            pass
