"""Tests for the rate-limit spiral guards across client, quota, and cleanup."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from gemini_web_core.client_manager import ClientManager, ClientRateLimited
from gemini_web_core.domain import CleanupState
from gemini_web_core.remote_chat_cleanup_manager import RemoteChatCleanupManager
from gemini_web_core.services.quota import (
    fetch_initialized_quota_summary,
    fetch_quota_summary,
)
from gemini_web_core.thinking_client import ThinkingLevelGeminiClient


def test_batch_execute_defaults_close_on_error_false_outside_readback() -> None:
    async def _run() -> None:
        client = ThinkingLevelGeminiClient.__new__(ThinkingLevelGeminiClient)
        captured: list[dict[str, object]] = []

        async def fake_parent_batch_execute(self, *args, **kwargs):
            captured.append(dict(kwargs))
            return SimpleNamespace(text="")

        from gemini_web_core.thinking_client import GeminiClient

        with patch.object(GeminiClient, "_batch_execute", new=fake_parent_batch_execute):
            await client._batch_execute([], source_path="/usage")

        assert len(captured) == 1
        assert captured[0]["close_on_error"] is False

    asyncio.run(_run())


def test_client_manager_rate_limit_backoff_and_reset_semantics() -> None:
    manager = ClientManager()
    assert manager.rate_limit_cooldown_remaining() == 0.0

    expected_delays = [30.0, 60.0, 120.0, 240.0, 300.0, 300.0]
    for expected in expected_delays:
        before = time.monotonic()
        manager._remember_rate_limit()
        remaining = manager.rate_limit_cooldown_remaining()
        assert expected - 1.0 <= remaining <= expected + 0.5
        assert manager._browser_retry_at >= before + expected - 0.5

    # reset() detaches client without clearing the rate-limit streak.
    manager.reset()
    assert manager._rate_limit_streak == len(expected_delays)
    assert manager.rate_limit_cooldown_remaining() > 0.0


def test_client_manager_rate_limit_streak_resets_only_on_successful_init() -> None:
    async def _run() -> None:
        manager = ClientManager()
        manager._remember_rate_limit()
        manager._remember_rate_limit()
        assert manager._rate_limit_streak == 2

        fake_client = SimpleNamespace(
            init=AsyncMock(return_value=None),
            close=AsyncMock(return_value=None),
            _running=True,
            _abuse_status={"is_clean": True},
        )
        manager._client = fake_client

        with (
            patch("gemini_web_core.client_manager.COOKIE_MANAGER_AVAILABLE", False),
            patch("gemini_web_core.client_manager._verified_browser_session_cache_signature", return_value=None),
            patch("gemini_web_core.client_manager._verified_browser_session_cache_stat", return_value=None),
        ):
            initialized = await manager._initialize_generation(fake_client, 0)

        assert initialized is fake_client
        assert manager._rate_limit_streak == 0
        assert manager._rate_limit_reset_timestamp == 0.0
        assert manager.rate_limit_cooldown_remaining() == 0.0

    asyncio.run(_run())


def test_fetch_quota_summary_passes_close_on_error_false() -> None:
    async def _run() -> None:
        batch_execute = AsyncMock(return_value=SimpleNamespace(text="[]"))
        client = SimpleNamespace(
            _batch_execute=batch_execute,
            _parse_rpc_results=lambda text, rpc_id: [],
        )

        result = await fetch_quota_summary(client)
        assert not result.ok
        batch_execute.assert_awaited_once()
        assert batch_execute.call_args.kwargs.get("close_on_error") is False

    asyncio.run(_run())


def test_fetch_initialized_quota_summary_wait_on_cooldown_flag() -> None:
    async def _run() -> None:
        rate_limit = ClientRateLimited(
            retry_after_seconds=5,
            reset_at="2026-12-26T12:00:00+00:00",
            quota_window="browser_probe_cooldown",
        )

        # wait_on_cooldown=False does not sleep or retry.
        init_no_wait = AsyncMock(side_effect=rate_limit)
        with patch("gemini_web_core.services.quota.asyncio.sleep", new=AsyncMock()) as sleep_mock:
            res_no_wait = await fetch_initialized_quota_summary(
                lambda: SimpleNamespace(),
                init_no_wait,
                wait_on_cooldown=False,
            )
        assert not res_no_wait.ok
        assert init_no_wait.await_count == 1
        sleep_mock.assert_not_awaited()

        # wait_on_cooldown=True still retries once for 1..30s cooldown.
        init_wait = AsyncMock(side_effect=[rate_limit, None])
        client = SimpleNamespace(
            _batch_execute=AsyncMock(return_value=SimpleNamespace(text="[]")),
            _parse_rpc_results=lambda text, rpc_id: [],
        )
        with patch("gemini_web_core.services.quota.asyncio.sleep", new=AsyncMock()) as sleep_mock:
            await fetch_initialized_quota_summary(
                lambda: client,
                init_wait,
                wait_on_cooldown=True,
            )
        assert init_wait.await_count == 2
        sleep_mock.assert_awaited_once_with(5)

    asyncio.run(_run())


def test_cleanup_due_chat_results_stops_after_rate_limit(tmp_path) -> None:
    async def _run() -> None:
        manager = RemoteChatCleanupManager(
            store_path=tmp_path / "cleanup.sqlite3",
            account_key_provider=lambda: "acct-1",
        )
        now = time.time() - 10
        manager.schedule_cleanup_result("c_due_1", delete_after_seconds=0, dispatch=False)
        manager.schedule_cleanup_result("c_due_2", delete_after_seconds=0, dispatch=False)
        # Force both records to be due in the past.
        with manager._store._connect() as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "cleanup_records" in tables:
                conn.execute("UPDATE cleanup_records SET delete_at = ?", (now,))
            elif "cleanup_tasks" in tables:
                conn.execute("UPDATE cleanup_tasks SET delete_at = ?", (now,))

        delete_calls: list[str] = []

        async def fake_delete_chat_result(client, cid, *, expected_account=None, account_key_provider=None):
            delete_calls.append(cid)
            raise ClientRateLimited(retry_after_seconds=30, quota_window="browser_probe_cooldown")

        with patch("gemini_web_core.services.history.delete_chat_result", side_effect=fake_delete_chat_result):
            results = await manager.cleanup_due_chat_results(client=MagicMock())

        assert delete_calls == ["c_due_1"]
        assert len(results) == 1
        assert results[0].state is CleanupState.FAILED

    asyncio.run(_run())
