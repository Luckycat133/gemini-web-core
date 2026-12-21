"""Offline security hardening tests for stores and CookieManager."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from gemini_web_core.cookie_manager import CookieManager
from gemini_web_core.infrastructure.cleanup_store import CleanupStore
from gemini_web_core.infrastructure.model_policy_store import ModelPolicyStore
from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.infrastructure.task_schedule_store import TaskScheduleGuardStore


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize(
    "factory",
    [
        lambda p: ModelPolicyStore(p),
        lambda p: OperationStore(p),
    ],
)
def test_sqlite_stores_enforce_0600_and_refuse_symlink_targets(tmp_path: Path, factory) -> None:
    db_path = tmp_path / "store_dir" / "state.sqlite3"
    store = factory(db_path)
    if isinstance(store, ModelPolicyStore):
        store.record_flash_exhausted("acc_1")
        assert store.flash_exhausted("acc_1") is True
    else:
        store.create("op_1", "gemini_generate_image")
        assert store.get("op_1") is not None

    assert _mode(db_path.parent) == 0o700
    assert _mode(db_path) == 0o600

    # Symlink target must not be clobbered on read or write.
    outside_target = tmp_path / "outside.sqlite3"
    outside_target.write_bytes(b"SENTINEL_BYTES")
    symlink_path = tmp_path / "symlink.sqlite3"
    symlink_path.symlink_to(outside_target)

    symlink_store = factory(symlink_path)
    with pytest.raises(OSError):
        if isinstance(symlink_store, ModelPolicyStore):
            symlink_store.flash_exhausted("acc_1")
        else:
            symlink_store.get("op_1")
    assert outside_target.read_bytes() == b"SENTINEL_BYTES"


def test_task_schedule_and_cleanup_stores_enforce_0600_and_refuse_symlinks(tmp_path: Path) -> None:
    sched_path = tmp_path / "sched" / "guard.sqlite3"
    guard = TaskScheduleGuardStore(sched_path)
    assert guard.protects("chat_1", "acct_test") is False
    assert _mode(sched_path.parent) == 0o700
    assert _mode(sched_path) == 0o600

    cleanup_path = tmp_path / "cleanup" / "cleanup.sqlite3"
    cleanup = CleanupStore(cleanup_path)
    cleanup.schedule("acct_test", "chat_1", 9999999999.0, "test", retain=True)
    assert cleanup.get("acct_test", "chat_1") is not None
    assert _mode(cleanup_path.parent) == 0o700
    assert _mode(cleanup_path) == 0o600

    outside = tmp_path / "outside_guard.sqlite3"
    outside.write_bytes(b"DO_NOT_TOUCH")
    link = tmp_path / "link_guard.sqlite3"
    link.symlink_to(outside)

    with pytest.raises(OSError):
        TaskScheduleGuardStore(link).protects("chat_1", "acct_test")
    with pytest.raises(OSError):
        CleanupStore(link).get("acct_test", "chat_1")
    assert outside.read_bytes() == b"DO_NOT_TOUCH"


@pytest.mark.parametrize("corrupt_payload", [b"{not-json", b"", b"[]"])
def test_cookie_manager_load_rejects_corrupted_json(tmp_path: Path, corrupt_payload: bytes) -> None:
    cookie_file = tmp_path / "cookies.json"
    cookie_file.write_bytes(corrupt_payload)
    with pytest.raises((json.JSONDecodeError, ValueError)):
        CookieManager.load_cookies_file(cookie_file)


def test_cookie_manager_persistence_permissions_symlink_and_redaction(tmp_path: Path) -> None:
    secret_psid = "SECRET_PSID_VALUE_12345"
    secret_psidts = "SECRET_PSIDTS_VALUE_67890"

    out_file = tmp_path / "nested" / "cookies.json"
    saved = CookieManager.write_cookies_file(
        out_file,
        {"__Secure-1PSID": secret_psid, "__Secure-1PSIDTS": secret_psidts},
    )
    assert saved == out_file
    assert _mode(out_file.parent) == 0o700
    assert _mode(out_file) == 0o600

    loaded = CookieManager.load_cookies_file(out_file)
    assert loaded["__Secure-1PSID"] == secret_psid

    # Symlink refusal on both write and read without clobbering target.
    sentinel = tmp_path / "sentinel.json"
    sentinel.write_text('{"keep": true}', encoding="utf-8")
    symlink_file = tmp_path / "cookies_link.json"
    symlink_file.symlink_to(sentinel)

    with pytest.raises(OSError):
        CookieManager.write_cookies_file(symlink_file, {"__Secure-1PSID": secret_psid})
    with pytest.raises(OSError):
        CookieManager.load_cookies_file(symlink_file)
    assert sentinel.read_text(encoding="utf-8") == '{"keep": true}'

    # Secret redaction in log text.
    raw_msg = f"Failed auth with __Secure-1PSID={secret_psid}; __Secure-1PSIDTS={secret_psidts}"
    redacted = CookieManager._redact_log_text(raw_msg)
    assert secret_psid not in redacted
    assert secret_psidts not in redacted
    assert "<redacted>" in redacted

    # Temp file cleanup on serialization failure.
    class Unserializable:
        pass

    bad_target = tmp_path / "bad_cookies.json"
    with pytest.raises(TypeError):
        CookieManager.write_cookies_file(bad_target, {"bad": Unserializable()})  # type: ignore[dict-item]
    leftovers = list(tmp_path.glob(".cookies-*.tmp"))
    assert leftovers == []


def test_rejects_ancestor_symlink_on_stores_and_cookies(tmp_path: Path) -> None:
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)

    with pytest.raises(OSError):
        ModelPolicyStore(link_dir / "model.sqlite3").flash_exhausted("acc_1")
    with pytest.raises(OSError):
        OperationStore(link_dir / "ops.sqlite3").get("op_1")
    with pytest.raises(OSError):
        CleanupStore(link_dir / "cleanup.sqlite3").get("acct", "chat_1")
    with pytest.raises(OSError):
        TaskScheduleGuardStore(link_dir / "guard.sqlite3").protects("chat_1", "acct")
    with pytest.raises(OSError):
        CookieManager.write_cookies_file(link_dir / "cookies.json", {"__Secure-1PSID": "x"})
    with pytest.raises(OSError):
        CookieManager.load_cookies_file(link_dir / "cookies.json")


def test_cleanup_store_invalidates_cache_on_inode_replace_and_rejects_bad_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "cleanup.sqlite3"
    store = CleanupStore(db_path)
    assert store.schedule("acct_a", "chat_1", 9999999999.0, "test", retain=True)
    assert store.get("acct_a", "chat_1") is not None

    # Replace file with a fresh SQLite DB (new inode) and verify schema is re-initialized.
    db_path.unlink()
    store2 = CleanupStore(db_path)
    assert store2.get("acct_a", "chat_1") is None
    assert store.get("acct_a", "chat_1") is None

    # Corrupt schema (missing required columns) must raise OperationalError instead of silently succeeding.
    import sqlite3

    db_path.unlink()
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE cleanup (account_key TEXT NOT NULL)")
    conn.commit()
    conn.close()
    store._initialized_paths.clear()
    with pytest.raises(sqlite3.OperationalError):
        store.get("acct_a", "chat_1")
