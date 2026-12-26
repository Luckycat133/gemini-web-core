"""Regression tests for DeleteRemyGoal readback lag and gateway deferred cleanup grace window."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import gemini_web_core.client_wrapper as cw
import gemini_web_core.remote_chat_cleanup_manager as rcm
from gemini_web_core.domain import CleanupState
from gemini_web_core.remote_chat_cleanup_manager import CleanupTask, RemoteChatCleanupManager
from gemini_web_core.services import web_context_transport


def test_task_delete_settles_eventual_consistency_before_failing(monkeypatch, tmp_path: Path) -> None:
    """DeleteRemyGoal readback polls absorb 0.5-1.5s eventual consistency lag."""
    monkeypatch.setattr(rcm, "_TASK_DELETE_READBACK_DELAYS", (0.0, 0.0, 0.0))
    reads = 0
    delete_calls: list[str] = []

    async def fake_fetch_task_metadata(_client, cid: str):
        nonlocal reads
        reads += 1
        if reads <= 3:
            return {"chat_id": cid, "upstream_status": 3}
        return None

    async def fake_delete_task_metadata(_client, cid: str) -> None:
        delete_calls.append(cid)

    monkeypatch.setattr(web_context_transport, "fetch_task_metadata", fake_fetch_task_metadata)
    monkeypatch.setattr(web_context_transport, "delete_task_metadata", fake_delete_task_metadata)
    monkeypatch.setattr(web_context_transport, "refresh_task_schedule_guard", AsyncMock(return_value=[]))
    monkeypatch.setattr("gemini_web_core.services.history.observe_chat_absence", AsyncMock(return_value=(True, {})))

    manager = RemoteChatCleanupManager(
        store_path=tmp_path / "cleanup.db",
        account_key_provider=lambda: "test-account",
        cleanup_guard=lambda _cid: False,
    )
    manager._store.schedule("test-account", "c_stale_task", 0, "gemini_run_task", retain=False)
    obs = asyncio.run(manager.delete_chat_result("c_stale_task", client=SimpleNamespace()))
    assert obs.state is CleanupState.COMPLETED
    assert delete_calls == ["c_stale_task"]
    assert reads == 4


def test_drain_due_cleanup_respects_gateway_grace_window_and_drains_overdue(monkeypatch) -> None:
    """Freshly due entries yield to running local gateway, while overdue entries still drain."""
    monkeypatch.setattr(cw, "cleanup_expired_sessions", lambda: None)
    monkeypatch.setattr("gemini_web_core.services.web_task_approvals.local_gateway_running", lambda: True)
    drain_mock = AsyncMock(return_value=1)
    monkeypatch.setattr(cw, "cleanup_due_remote_chats", drain_mock)

    now = time.time()
    monkeypatch.setattr(
        cw._cleanup_manager,
        "list_pending_cleanup",
        lambda: {"c_fresh": CleanupTask(delete_at=now - 10, source="test")},
    )
    asyncio.run(cw._drain_due_cleanup())
    drain_mock.assert_not_awaited()

    monkeypatch.setattr(
        cw._cleanup_manager,
        "list_pending_cleanup",
        lambda: {"c_overdue": CleanupTask(delete_at=now - 300, source="test")},
    )
    asyncio.run(cw._drain_due_cleanup())
    drain_mock.assert_awaited_once()
