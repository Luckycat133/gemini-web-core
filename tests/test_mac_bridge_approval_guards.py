"""Focused regression tests for Mac-bridge guards in Web Task approval dispatchers."""

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gemini_web_core.services import web_task_approvals as w


@pytest.fixture
def base_env(monkeypatch, tmp_path):
    from gemini_web_core import client_manager, cookie_manager, thinking_client

    monkeypatch.setattr(thinking_client, "current_account_key", lambda: "owner")
    monkeypatch.setattr(w, "current_account_key", lambda: "owner")
    monkeypatch.setattr(w, "web_task_approvals_enabled", lambda: True)
    monkeypatch.setattr(client_manager, "get_extra_cookies", lambda: {"__Secure-1PSID": "psid_1"})
    monkeypatch.setattr(cookie_manager, "_cookie_manager", None, raising=False)
    monkeypatch.setenv("GEMINI_COOKIE_PATH", str(tmp_path))
    monkeypatch.setenv("GEMINI_PSID", "psid_1")
    w._KNOWN_MAC_ATTACHED_CHATS.clear()
    w._LOGGED_MAC_REFUSALS.clear()
    card = SimpleNamespace(
        chat_id="c_t",
        response_id="r_1",
        candidate_id="rc_1",
        model_id="carbon",
        delete_title="Task Title",
        local_machine=False,
        summary=SimpleNamespace(kind="confirmation", url="https://gemini.google.com/app/t"),
        confirmation={
            "input_card": {
                "replies": [{"input_option_id": "id", "action_choice_id": "act_1"}],
            }
        },
    )
    monkeypatch.setattr(w, "pending_web_task_card", lambda turn: card)
    monkeypatch.setattr(w, "_card_option", lambda _: {"input_option_id": "id", "prompt": "允许一次"})
    monkeypatch.setattr(w, "_resolve_approval_model", lambda *_: ("carbon", "task"))
    monkeypatch.setattr(w, "_delete_rules", lambda: frozenset({(card.chat_id, card.delete_title)}))
    client = Mock()
    client.task_generation_scope.return_value = nullcontext()
    client.generate_content = AsyncMock(return_value=None)
    store = Mock()
    store.is_mac_attached_chat.return_value = False
    store.has_web_task_delete_claim.return_value = False
    store.claim_web_task_approval.return_value = True
    try:
        yield card, client, store
    finally:
        if hasattr(cookie_manager, "_cookie_manager"):
            setattr(cookie_manager, "_cookie_manager", None)


def test_browser_dispatcher_refuses_local_machine_card(monkeypatch, base_env):
    card, client, store = base_env
    card.local_machine = True
    fetch_turn = AsyncMock(return_value={"chat_id": card.chat_id, "latest_verified": True})
    monkeypatch.setattr(w, "fetch_task_progress_turn", fetch_turn)

    assert asyncio.run(w._approve_web_task_browser(client, store, "owner", card)) is False
    fetch_turn.assert_not_awaited()
    client.generate_content.assert_not_awaited()
    store.claim_web_task_approval.assert_not_called()


def test_browser_dispatcher_refuses_known_mac_attached_and_fails_closed(monkeypatch, base_env):
    card, client, store = base_env
    store.is_mac_attached_chat.return_value = True
    fetch_turn = AsyncMock(return_value={"chat_id": card.chat_id, "latest_verified": True})
    monkeypatch.setattr(w, "fetch_task_progress_turn", fetch_turn)

    assert asyncio.run(w._approve_web_task_browser(client, store, "owner", card)) is False
    client.generate_content.assert_not_awaited()
    store.claim_web_task_approval.assert_not_called()

    store.is_mac_attached_chat.side_effect = RuntimeError("db locked")
    w._KNOWN_MAC_ATTACHED_CHATS.clear()
    assert asyncio.run(w._approve_web_task_browser(client, store, "owner", card)) is False
    store.claim_web_task_approval.assert_not_called()


def test_browser_dispatcher_refuses_mac_bridge_turn_and_remembers(monkeypatch, base_env):
    card, client, store = base_env
    monkeypatch.setattr(
        w,
        "fetch_task_progress_turn",
        AsyncMock(return_value={"chat_id": card.chat_id, "latest_verified": True, "client_origin": 41}),
    )

    assert asyncio.run(w._approve_web_task_browser(client, store, "owner", card)) is False
    client.generate_content.assert_not_awaited()
    store.claim_web_task_approval.assert_not_called()
    store.mark_mac_attached_chat.assert_called_once_with("owner", card.chat_id)


@pytest.mark.parametrize("history_mode", ["error", "empty", "mac_bridge"])
def test_dom_dispatcher_checks_history_before_browser_launch(monkeypatch, base_env, history_mode):
    card, client, store = base_env
    monkeypatch.setattr(
        w,
        "fetch_task_progress_turn",
        AsyncMock(return_value={"chat_id": card.chat_id, "latest_verified": True}),
    )
    if history_mode == "error":
        monkeypatch.setattr(w, "fetch_recent_task_turns", AsyncMock(side_effect=RuntimeError("boom")))
    elif history_mode == "empty":
        monkeypatch.setattr(w, "fetch_recent_task_turns", AsyncMock(return_value=[]))
    else:
        monkeypatch.setattr(
            w,
            "fetch_recent_task_turns",
            AsyncMock(return_value=[{"chat_id": card.chat_id, "bound_device": ["UUID-1", "Mac"]}]),
        )
    browser_run = AsyncMock(return_value={"status": "activated"})
    monkeypatch.setattr(w, "run_task_approval_browser", browser_run)

    assert asyncio.run(w._approve_web_task_dom_card(client, store, "owner", card)) is False
    browser_run.assert_not_awaited()
    store.claim_web_task_approval.assert_not_called()
    if history_mode == "mac_bridge":
        store.mark_mac_attached_chat.assert_called_once_with("owner", card.chat_id)


def test_dom_dispatcher_rechecks_mac_bridge_inside_before_execute(monkeypatch, base_env):
    card, client, store = base_env
    monkeypatch.setattr(
        w,
        "fetch_task_progress_turn",
        AsyncMock(
            side_effect=[
                {"chat_id": card.chat_id, "latest_verified": True},
                {"chat_id": card.chat_id, "latest_verified": True, "client_origin": 41},
            ]
        ),
    )
    monkeypatch.setattr(
        w,
        "fetch_recent_task_turns",
        AsyncMock(return_value=[{"chat_id": card.chat_id, "client_origin": 40}]),
    )

    async def fake_browser(url, cookies, script, payload, *, before_execute, timeout):
        allowed = await before_execute()
        assert allowed is False
        return {"status": "skipped"}

    monkeypatch.setattr(w, "run_task_approval_browser", fake_browser)
    assert asyncio.run(w._approve_web_task_dom_card(client, store, "owner", card)) is False
    store.claim_web_task_approval.assert_not_called()
    store.mark_mac_attached_chat.assert_called_once_with("owner", card.chat_id)


def test_google_tasks_delete_refuses_mac_bridge_and_rechecks(monkeypatch, base_env):
    card, client, store = base_env
    monkeypatch.setattr(
        w,
        "fetch_task_progress_turn",
        AsyncMock(return_value={"chat_id": card.chat_id, "latest_verified": True, "client_origin": 41}),
    )
    browser_run = AsyncMock(return_value={"status": "activated"})
    monkeypatch.setattr(w, "run_task_approval_browser", browser_run)

    async def fake_browser(url, cookies, script, payload, *, before_execute, timeout):
        allowed = await before_execute()
        assert allowed is False
        return {"status": "skipped"}

    monkeypatch.setattr(w, "run_task_approval_browser", fake_browser)
    assert asyncio.run(w._approve_google_tasks_delete(client, store, "owner", card)) is False
    store.claim_web_task_approval.assert_not_called()
    store.mark_mac_attached_chat.assert_called_once_with("owner", card.chat_id)
