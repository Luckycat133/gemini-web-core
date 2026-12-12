"""Offline regression cases for single dispatch, read-back and Mac routing."""

import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gemini_web_core.services import web_task_approvals as w


@pytest.fixture
def approval(monkeypatch):
    from gemini_web_core import thinking_client
    monkeypatch.setattr(thinking_client, "current_account_key", lambda: "owner")
    monkeypatch.setattr(w, "current_account_key", lambda: "owner")
    monkeypatch.setattr(w, "web_task_approvals_enabled", lambda: True)
    card = SimpleNamespace(
        chat_id="c_t", response_id="r_1", candidate_id="rc_1", model_id="carbon",
        local_machine=False, summary=SimpleNamespace(kind="confirmation"),
        confirmation={"input_card": {"replies": [{"input_option_id": "id", "action_choice_id": None}]}},
    )
    monkeypatch.setattr(w, "pending_web_task_card", lambda turn: card)
    monkeypatch.setattr(w, "_card_option", lambda _: {"input_option_id": "id", "prompt": "允许一次"})
    monkeypatch.setattr(w, "_resolve_approval_model", lambda *_: ("carbon", "task"))
    client = Mock()
    client.task_generation_scope.return_value = nullcontext()
    client.generate_content = AsyncMock(side_effect=TimeoutError)
    return card, client, Mock()


@pytest.mark.parametrize("outcome", ["delayed", "unchanged", "other_chat", "claimed"])
def test_single_submission_and_verified_summary(monkeypatch, approval, outcome):
    card, client, store = approval
    active = dict(chat_id=card.chat_id, response_id="r_1", upstream_status=5, latest_verified=True)
    last = dict(active)
    if outcome == "delayed":
        last.update(response_id="r_2")
    if outcome == "other_chat":
        last.update(chat_id="c_other", response_id="r_2")
    store.claim_web_task_approval.return_value = outcome != "claimed"
    read = AsyncMock(side_effect=[active, active, active, active, last])
    monkeypatch.setattr(w, "fetch_task_progress_turn", read)
    monkeypatch.setattr(w.asyncio, "sleep", AsyncMock())
    watcher = w.WebTaskApprovalWatcher()
    result = asyncio.run(watcher._process_task_chat(client, store, "owner", card.chat_id, set()))
    assert result == ("approved" if outcome == "delayed" else "skipped")
    if outcome == "claimed":
        client.generate_content.assert_not_awaited()
        store.finish_web_task_approval.assert_not_called()
    else:
        client.generate_content.assert_awaited_once()
        assert client.generate_content.await_args.kwargs["model"] == "carbon"
        store.finish_web_task_approval.assert_called_once_with(
            "owner", "c_t", "r_1", "rc_1", continuation_verified=outcome == "delayed",
        )


@pytest.mark.parametrize("enabled", [True, False])
def test_local_card_never_sent_to_web(monkeypatch, approval, enabled):
    card, client, store = approval
    card.local_machine = True
    monkeypatch.setattr(w, "mac_app_approvals_enabled", lambda: enabled)
    monkeypatch.setattr(w, "fetch_task_progress_turn", AsyncMock(return_value={}))
    mac = AsyncMock(return_value=False)
    monkeypatch.setattr(w, "_approve_mac_gemini_app_card", mac)
    watcher = w.WebTaskApprovalWatcher(background_mac_approvals=True)

    async def run():
        result = await watcher._process_task_chat(client, store, "owner", card.chat_id, set())
        assert result == ("scheduled" if enabled else "skipped")
        await asyncio.sleep(0)
        assert not watcher.has_inflight_mac_approvals()

    asyncio.run(run())
    assert mac.await_count == int(enabled)
    client.generate_content.assert_not_awaited()


@pytest.mark.parametrize(("active", "explicit", "delay"), [(1, None, 1.0), (0, None, 8.0), (1, "7", 7.0)])
def test_active_scan_interval(monkeypatch, active, explicit, delay):
    from gemini_web_core import client_wrapper
    monkeypatch.delenv("GEMINI_TASK_APPROVAL_POLL_SECONDS", raising=False)
    if explicit:
        monkeypatch.setenv("GEMINI_TASK_APPROVAL_POLL_SECONDS", explicit)
    monkeypatch.setattr(w, "web_task_approvals_enabled", lambda: True)
    monkeypatch.setattr(w, "time", SimpleNamespace(monotonic=Mock(side_effect=[10.0, 11.3])))
    monkeypatch.setattr(client_wrapper, "initialize_client", AsyncMock())
    monkeypatch.setattr(client_wrapper, "get_gemini_client", Mock())
    monkeypatch.setattr(w, "OperationStore", Mock())

    async def scan(self, *_):
        self.last_scan_summary = {"active_tasks": active, "errors": []}

    monkeypatch.setattr(w.WebTaskApprovalWatcher, "scan", scan)
    pause = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(w.asyncio, "sleep", pause)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(w.watch_web_task_approvals())
    pause.assert_awaited_once_with(delay)


def test_targeted_mac_scan_requests_window_and_checks_title(monkeypatch):
    tree = """- [1] AXWindow "Gemini - Example"
  - [2] AXButton (Example) [id=sidebar.conversation.c_t, press]
  - [3] AXGroup (要运行 在本机上)
    - [4] AXButton (允许一次) [press]
    - [5] AXButton (取消) [press]"""
    read = AsyncMock(return_value={"snapshot_id": "s", "tree_markdown": tree})
    monkeypatch.setattr(w, "_run_cua_tool", read)
    assert asyncio.run(w._query_mac_approval_button(1, 2, chat_id="c_t")) == ("s:4", "允许一次")
    assert "AXWindow" in read.await_args.args[1]["query"]
    read.return_value["tree_markdown"] = tree.replace("Gemini - Example", "Gemini - Other")
    assert asyncio.run(w._query_mac_approval_button(1, 2, chat_id="c_t")) is None


def _permission_turn(first="在此对话中允许"):
    from gemini_web_core.infrastructure.task_confirmation import parse_confirmation_replies
    card = [None] * 13
    for slot, label in enumerate((first, "允许一次", "不允许"), start=6):
        card[slot] = [[label, [None, None, None, label]]]
    return parse_confirmation_replies(card, chat_id="c_t", response_id="r_one", candidate_id="rc_one")


def test_scoped_grant_is_opt_in_and_bound_to_native_reply(monkeypatch):
    turn = _permission_turn()
    monkeypatch.delenv("GEMINI_TASK_PREFER_CONVERSATION_ALLOW", raising=False)
    assert w._card_option(turn)["prompt"] == "允许一次"
    monkeypatch.setenv("GEMINI_TASK_PREFER_CONVERSATION_ALLOW", "true")
    assert w._card_option(turn) == {
        "input_option_id": turn["input_options"][0]["input_option_id"], "prompt": "在此对话中允许",
    }
    assert w._card_option(_permission_turn("始终允许"))["prompt"] == "允许一次"


@pytest.mark.parametrize(("field", "value"), [
    ("action_choice_id", "other"), ("action_path", [6, 1]), ("subagent_conversation_id", "c_other"),
    ("prompt", "始终允许"), ("input_option_id", "unknown"),
])
def test_mismatched_scoped_action_never_grants_conversation(monkeypatch, field, value):
    monkeypatch.setenv("GEMINI_TASK_PREFER_CONVERSATION_ALLOW", "1")
    turn = _permission_turn()
    turn["input_card"]["replies"][0][field] = value
    assert w._card_option(turn)["prompt"] == "允许一次"


def test_mac_conversation_scope_requires_local_card_and_bound_chat(monkeypatch):
    monkeypatch.setenv("GEMINI_TASK_PREFER_CONVERSATION_ALLOW", "true")
    tree = """- [1] AXWindow "Gemini - Example"
  - [2] AXButton (Example) [id=sidebar.conversation.c_t, press]
  - [3] AXGroup (要运行 在本机上)
    - [4] AXButton (在此对话中允许) [press]
    - [5] AXButton (允许一次) [press]
    - [6] AXButton (不允许) [press]"""
    read = AsyncMock(return_value={"snapshot_id": "s", "tree_markdown": tree})
    monkeypatch.setattr(w, "_run_cua_tool", read)
    assert asyncio.run(w._query_mac_approval_button(1, 2, chat_id="c_t")) == ("s:4", "在此对话中允许")
    assert asyncio.run(w._query_mac_approval_button(1, 2, chat_id="c_other")) is None
    assert w._find_mac_app_approval_button(tree, "s") == ("s:5", "允许一次")
    assert w._find_local_mac_app_approval_button(tree.replace("在此对话中允许", "始终允许"), "s") == ("s:5", "允许一次")
    assert w._find_local_mac_app_approval_button(tree.replace("在本机上", "云端"), "s") is None


def test_metadata_outage_switches_only_scan_client(monkeypatch):
    from gemini_web_core import client_manager
    from gemini_web_core.services.web_context_transport import WebContextUnavailable
    shared, private = Mock(), Mock()
    private.init = AsyncMock()
    manager = Mock()
    manager.get_client.return_value = private
    manager.reset_async = AsyncMock()
    factory = Mock(return_value=manager)
    monkeypatch.setattr(client_manager, "ClientManager", factory)
    monkeypatch.setattr(w, "current_account_key", lambda: "owner")
    watcher = Mock()
    watcher.has_inflight_mac_approvals.return_value = False
    watcher.scan = AsyncMock(side_effect=[WebContextUnavailable()] * 3 + [None, None, None])

    async def run():
        conn = w._ApprovalConnection()
        for _ in range(3):
            with pytest.raises(WebContextUnavailable):
                await conn.scan(watcher, shared, None)
        factory.assert_not_called()
        await conn.scan(watcher, shared, None)
        await conn.scan(watcher, shared, None)
        monkeypatch.setattr(w, "current_account_key", lambda: "other")
        await conn.scan(watcher, shared, None)
        await conn.close()

    asyncio.run(run())
    assert [call.args[0] for call in watcher.scan.await_args_list] == [shared] * 3 + [private, private, shared]
    private.init.assert_awaited_once_with(timeout=30, verbose=False, auto_close=False, auto_refresh=False)
    manager.reset_async.assert_awaited_once()
    shared.close.assert_not_called()


def test_changed_owner_during_private_init_cannot_approve(monkeypatch):
    from gemini_web_core import client_manager
    from gemini_web_core.services.web_context_transport import WebContextUnavailable
    manager = Mock()
    manager.get_client.return_value.init = AsyncMock()
    manager.reset_async = AsyncMock()
    monkeypatch.setattr(client_manager, "ClientManager", lambda: manager)
    monkeypatch.setattr(w, "current_account_key", Mock(side_effect=["a", "b"]))
    watcher = Mock()
    watcher.has_inflight_mac_approvals.return_value = False
    conn = w._ApprovalConnection()
    conn.owner, conn.failures = "a", 3
    with pytest.raises(WebContextUnavailable):
        asyncio.run(conn.scan(watcher, Mock(), None))
    watcher.scan.assert_not_called()
    manager.reset_async.assert_awaited_once()
