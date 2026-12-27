from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from gemini_web_core.domain import CleanupState
from gemini_web_core.infrastructure.cleanup_store import CleanupStore
from gemini_web_core.remote_chat_cleanup_manager import RemoteChatCleanupManager


def _make_manager(tmp_path: Path, *, delete_side_effect=None) -> tuple[RemoteChatCleanupManager, AsyncMock]:
    delete_mock = AsyncMock(side_effect=delete_side_effect)
    client = MagicMock()
    client.delete_chat = delete_mock
    manager = RemoteChatCleanupManager(
        default_retention_seconds=0,
        client_provider=lambda: client,
        store_path=tmp_path / "cleanup.sqlite3",
        account_key_provider=lambda: "acct-1",
        cleanup_guard=lambda _cid: False,
    )
    return manager, delete_mock


def test_prune_completed_trims_excess_and_preserves_pending_and_retained(tmp_path: Path) -> None:
    store = CleanupStore(tmp_path / "cleanup.sqlite3")
    now = time.time()

    for i in range(12):
        cid = f"chat-done-{i:02d}"
        assert store.schedule("acct-1", cid, now - 100 + i, "test", retain=False)
        token = store.claim("acct-1", cid, force=True)
        assert token is not None
        store.finish("acct-1", cid, token, verified=True, diagnostic_id=None)

    assert store.schedule("acct-1", "chat-pending", now - 10, "test", retain=False)
    assert store.schedule("acct-1", "chat-retained", now + 1000, "test", retain=True)

    # Below keep_recent * 2 (5 * 2 = 10? No, 12 > 10 so keep_recent=5 prunes 7)
    pruned = store.prune_completed(keep_recent=5)
    assert pruned == 7

    assert store.get("acct-1", "chat-pending") is not None
    assert store.get("acct-1", "chat-pending")["state"] == "pending"
    assert store.get("acct-1", "chat-retained") is not None
    assert store.get("acct-1", "chat-retained")["state"] == "retained"

    completed_remaining = [r for r in store.all_records("acct-1") if r["state"] == "completed"]
    assert len(completed_remaining) == 5


def test_prune_completed_noop_below_threshold(tmp_path: Path) -> None:
    store = CleanupStore(tmp_path / "cleanup.sqlite3")
    now = time.time()

    for i in range(6):
        cid = f"chat-done-{i}"
        assert store.schedule("acct-1", cid, now - 10, "test", retain=False)
        token = store.claim("acct-1", cid, force=True)
        assert token is not None
        store.finish("acct-1", cid, token, verified=True, diagnostic_id=None)

    assert store.prune_completed(keep_recent=5) == 0


def test_prune_completed_respects_batch_limit(tmp_path: Path) -> None:
    store = CleanupStore(tmp_path / "cleanup.sqlite3")
    now = time.time()

    for i in range(15):
        cid = f"chat-batch-{i:02d}"
        assert store.schedule("acct-1", cid, now - 100 + i, "test", retain=False)
        token = store.claim("acct-1", cid, force=True)
        assert token is not None
        store.finish("acct-1", cid, token, verified=True, diagnostic_id=None)

    pruned = store.prune_completed(keep_recent=3, batch_limit=4)
    assert pruned == 4
    completed_remaining = [r for r in store.all_records("acct-1") if r["state"] == "completed"]
    assert len(completed_remaining) == 11


def test_cleanup_due_fifo_and_max_items(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _delete_mock = _make_manager(tmp_path)
    now = time.time()

    # Schedule out of order so FIFO must sort by oldest delete_at first.
    manager.schedule_cleanup_result("c_newest", delete_after_seconds=0, dispatch=False)
    manager._store.schedule(
        "acct-1", "c_newest", now - 1.0, "test", retain=False, override_retained=True, reschedule_pending=True
    )
    manager._store.schedule(
        "acct-1", "c_oldest", now - 30.0, "test", retain=False, override_retained=True, reschedule_pending=True
    )
    manager._store.schedule(
        "acct-1", "c_middle", now - 10.0, "test", retain=False, override_retained=True, reschedule_pending=True
    )

    deleted_order: list[str] = []

    async def fake_execute_delete(cid: str, **kwargs):
        deleted_order.append(cid)
        manager._store.record_explicit_verified_absence("acct-1", cid)
        return manager._cleanup_observations.get(cid) or __import__(
            "gemini_web_core.domain", fromlist=["CleanupObservation"]
        ).CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=cid)

    monkeypatch.setattr(manager, "_execute_delete", fake_execute_delete)

    count = asyncio.run(manager.cleanup_due_chats(max_items=2))
    assert count == 2
    assert deleted_order == ["c_oldest", "c_middle"]

    remaining = list(manager.list_pending_cleanup().keys())
    assert remaining == ["c_newest"]


def test_cleanup_due_time_budget_stops_cooperatively(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _delete_mock = _make_manager(tmp_path)
    now = time.time()

    for i in range(4):
        cid = f"c_budget_{i}"
        manager._store.schedule(
            "acct-1", cid, now - 50 + i, "test", retain=False, override_retained=True, reschedule_pending=True
        )

    deleted_order: list[str] = []

    async def fake_execute_delete(cid: str, **kwargs):
        deleted_order.append(cid)
        await asyncio.sleep(0.03)
        manager._store.record_explicit_verified_absence("acct-1", cid)
        return __import__("gemini_web_core.domain", fromlist=["CleanupObservation"]).CleanupObservation(
            state=CleanupState.COMPLETED, upstream_chat_id=cid
        )

    monkeypatch.setattr(manager, "_execute_delete", fake_execute_delete)

    results = asyncio.run(manager.cleanup_due_chat_results(time_budget_seconds=0.05))
    assert 1 <= len(results) < 4
    assert all(r.state is CleanupState.COMPLETED for r in results)
    assert len(deleted_order) == len(results)
