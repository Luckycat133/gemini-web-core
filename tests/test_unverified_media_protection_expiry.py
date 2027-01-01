"""Regression coverage for the staleness bound on unverified Web media cleanup protection."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.infrastructure.operation_store_cleanup import (
    UNVERIFIED_MEDIA_PROTECTION_SECONDS,
    is_cleanup_protected,
    unverified_media_protection_seconds,
)


def _unverified_media_row(
    db_path: Path, operation_id: str, chat_id: str, *, updated_at: float, protected: int = 0
) -> None:
    """Write one abandoned read-back row directly so aging does not depend on wall-clock races."""
    conn = sqlite3.connect(db_path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute(
            """UPDATE operations SET media_type='image', upstream_chat_id=?, effective_backend='web_gateway',
               state='partial', phase='media_readback_paused', cleanup_protected=?, cleanup_state='not_scheduled',
               verification_status='not_observed', updated_at=? WHERE operation_id=?""",
            (chat_id, protected, updated_at, operation_id),
        )
        conn.commit()
    finally:
        conn.close()


def test_default_window_is_positive_and_rejects_malformed_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_UNVERIFIED_MEDIA_PROTECTION_SECONDS", raising=False)
    assert unverified_media_protection_seconds() == UNVERIFIED_MEDIA_PROTECTION_SECONDS
    for bad in ("garbage", "nan", "NaN", "inf", "+inf", "-inf", "Infinity", "-Infinity"):
        monkeypatch.setenv("GEMINI_UNVERIFIED_MEDIA_PROTECTION_SECONDS", bad)
        assert unverified_media_protection_seconds() == UNVERIFIED_MEDIA_PROTECTION_SECONDS, bad
    monkeypatch.setenv("GEMINI_UNVERIFIED_MEDIA_PROTECTION_SECONDS", "-1")
    assert unverified_media_protection_seconds() == 0.0
    monkeypatch.setenv("GEMINI_UNVERIFIED_MEDIA_PROTECTION_SECONDS", "42.5")
    assert unverified_media_protection_seconds() == 42.5


def test_is_cleanup_protected_uses_store_clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gemini_web_core.infrastructure.task_schedule_store.current_account_key", lambda: None)
    now = [1000.0]
    db_path = tmp_path / "ops.sqlite3"
    store = OperationStore(db_path, clock=lambda: now[0])
    store.create("op_clock", "gemini_generate_image")
    _unverified_media_row(db_path, "op_clock", "c_clock", updated_at=now[0])

    assert store.is_cleanup_protected("c_clock") is True
    now[0] += UNVERIFIED_MEDIA_PROTECTION_SECONDS + 5
    assert store.is_cleanup_protected("c_clock") is False


def test_recent_unverified_media_stays_protected(tmp_path: Path) -> None:
    db_path = tmp_path / "ops.sqlite3"
    store = OperationStore(db_path)
    store.create("op_live", "gemini_generate_image")
    _unverified_media_row(db_path, "op_live", "c_recent", updated_at=store.clock())

    with store._connect(read_only=True) as db:  # noqa: SLF001 - deterministic read-only view
        assert is_cleanup_protected(db, db_path, "c_recent") is True


@pytest.mark.parametrize("account_key", [None, "acct_leak"])
def test_abandoned_readback_chat_loses_protection_after_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, account_key: str | None
) -> None:
    db_path = tmp_path / "ops.sqlite3"
    store = OperationStore(db_path)
    store.create("op_abandoned", "gemini_generate_image")
    now = store.clock()
    _unverified_media_row(
        db_path, "op_abandoned", "c_abandoned", updated_at=now - UNVERIFIED_MEDIA_PROTECTION_SECONDS - 5
    )

    monkeypatch.setattr(
        "gemini_web_core.infrastructure.task_schedule_store.current_account_key", lambda: account_key or "acct_leak"
    )
    with store._connect(read_only=True) as db:  # noqa: SLF001 - deterministic read-only view
        assert is_cleanup_protected(db, db_path, "c_abandoned", account_key) is False


def test_explicitly_protected_row_never_expires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "ops.sqlite3"
    store = OperationStore(db_path)
    store.create("op_retained", "gemini_generate_image")
    now = store.clock()
    _unverified_media_row(
        db_path, "op_retained", "c_retained", updated_at=now - 3 * UNVERIFIED_MEDIA_PROTECTION_SECONDS, protected=1
    )

    monkeypatch.setattr("gemini_web_core.infrastructure.task_schedule_store.current_account_key", lambda: None)
    monkeypatch.setenv("GEMINI_UNVERIFIED_MEDIA_PROTECTION_SECONDS", "0")
    with store._connect(read_only=True) as db:  # noqa: SLF001 - deterministic read-only view
        assert is_cleanup_protected(db, db_path, "c_retained") is True
