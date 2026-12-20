"""Tests for web_task_approvals facade lookup, Mac chat deduplication, and retry pruning."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gemini_web_core.services import web_task_approval_actions as actions
from gemini_web_core.services import web_task_approvals as facade
from gemini_web_core.services.web_task_approval_cards import PendingWebTaskCard


def _make_card(*, chat_id: str = "c_1", response_id: str = "r_1", candidate_id: str = "cand_1") -> PendingWebTaskCard:
    return PendingWebTaskCard(
        chat_id=chat_id,
        response_id=response_id,
        candidate_id=candidate_id,
        confirmation={"input_card": {"replies": []}},
        summary=SimpleNamespace(kind="generic", url="https://example.com"),
        model_id=None,
        delete_title=None,
        local_machine=True,
    )


def test_facade_attr_respects_monkeypatch_on_web_task_approvals(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = object()
    monkeypatch.setattr(facade, "_TEST_FACADE_SENTINEL", sentinel, raising=False)
    assert actions._facade_attr("_TEST_FACADE_SENTINEL", "fallback") is sentinel
    assert actions._facade_attr("_NONEXISTENT_ATTR", "fallback") == "fallback"


def test_schedule_mac_action_deduplicates_by_chat_id_across_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        watcher = facade.WebTaskApprovalWatcher(background_mac_approvals=True)
        gate = asyncio.Event()
        calls = 0

        async def _slow_mac(*_args: object, **_kwargs: object) -> bool:
            nonlocal calls
            calls += 1
            await gate.wait()
            return True

        monkeypatch.setattr(facade, "_approve_mac_gemini_app_card", _slow_mac)
        store = MagicMock()
        card_a = _make_card(chat_id="c_shared", response_id="r_1", candidate_id="cand_1")
        card_b = _make_card(chat_id="c_shared", response_id="r_2", candidate_id="cand_2")

        status_card = watcher._schedule_mac_approval(None, store, "owner_1", card_a)
        assert status_card == "scheduled"
        assert watcher.has_inflight_mac_approvals() is True

        # Different card identity on the same chat_id is scheduled separately (preserves multi-card scan).
        assert watcher._schedule_mac_approval(None, store, "owner_1", card_b) == "scheduled"

        # Unparsed UI key on the same chat_id is also scheduled separately.
        async def _ui_action() -> bool:
            return True

        assert watcher._schedule_mac_action(("c_shared", "ui", "ui"), _ui_action) == "scheduled"

        gate.set()
        tasks = list(watcher._inflight_mac_cards.values())
        await asyncio.gather(*tasks)
        assert calls == 2
        assert watcher.has_inflight_mac_approvals() is False

    asyncio.run(_run())


def test_prune_retry_map_evicts_expired_before_capping() -> None:
    now = 1000.0
    retry_map: dict[str, float] = {
        f"expired_{i}": now - 10.0 for i in range(120)
    }
    for i in range(15):
        retry_map[f"active_{i}"] = now + 60.0

    actions._prune_retry_map(retry_map, now, max_entries=128)

    assert all(key.startswith("active_") for key in retry_map)
    assert len(retry_map) == 15


def test_watcher_uses_facade_fetch_recent_task_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        watcher = facade.WebTaskApprovalWatcher(background_mac_approvals=False)
        monkeypatch.setattr(facade, "current_account_key", lambda: "owner_1")
        monkeypatch.setattr(facade, "web_task_approvals_enabled", lambda: True)

        async def _fake_page(_client: object, _limit: int, _token: object) -> dict[str, object]:
            return {"items": [{"chat_id": "c_parent", "upstream_status": 3}], "next_page_token": None}

        turns_mock = AsyncMock(return_value=[])
        monkeypatch.setattr(facade, "fetch_task_metadata_page", _fake_page)
        monkeypatch.setattr(facade, "fetch_recent_task_turns", turns_mock)

        await watcher.scan(MagicMock(), MagicMock())
        assert turns_mock.await_count == 1

    asyncio.run(_run())
