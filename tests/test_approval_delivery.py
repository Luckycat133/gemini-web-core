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
        chat_id="c_t",
        response_id="r_1",
        candidate_id="rc_1",
        model_id="carbon",
        local_machine=False,
        summary=SimpleNamespace(kind="confirmation"),
        confirmation={"input_card": {"replies": [{"input_option_id": "id", "action_choice_id": None}]}},
    )
    monkeypatch.setattr(w, "pending_web_task_card", lambda turn: card)
    monkeypatch.setattr(w, "_card_option", lambda _: {"input_option_id": "id", "prompt": "允许一次"})
    monkeypatch.setattr(w, "_resolve_approval_model", lambda *_: ("carbon", "task"))
    monkeypatch.setattr(
        w,
        "fetch_recent_task_turns",
        AsyncMock(return_value=[{"chat_id": card.chat_id, "client_origin": 40, "bound_device": None}]),
    )
    w._KNOWN_MAC_ATTACHED_CHATS.clear()
    w._LOGGED_MAC_REFUSALS.clear()
    client = Mock()
    client.task_generation_scope.return_value = nullcontext()
    client.generate_content = AsyncMock(side_effect=TimeoutError)
    store = Mock()
    store.is_mac_attached_chat.return_value = False
    return card, client, store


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
            "owner",
            "c_t",
            "r_1",
            "rc_1",
            continuation_verified=outcome == "delayed",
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
        "input_option_id": turn["input_options"][0]["input_option_id"],
        "prompt": "在此对话中允许",
    }
    assert w._card_option(_permission_turn("始终允许"))["prompt"] == "始终允许"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("action_choice_id", "other"),
        ("action_path", [6, 1]),
        ("subagent_conversation_id", "c_other"),
        ("prompt", "始终允许"),
        ("input_option_id", "unknown"),
    ],
)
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
    assert w._find_local_mac_app_approval_button(tree.replace("在此对话中允许", "始终允许"), "s") == ("s:4", "始终允许")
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


@pytest.mark.parametrize("source", ["local_text", "local_tool", "browser_local_tool", "cloud"])
def test_task_workers_keep_local_approvals_off_web(monkeypatch, source):
    from gemini_web_core.infrastructure.task_confirmation import (
        one_time_browser_option,
        parse_confirmation_replies,
        select_auto_approve_option,
    )

    monkeypatch.setenv("GEMINI_TASK_PREFER_CONVERSATION_ALLOW", "true")
    native = [None] * 13
    native[1] = "Browser" if source == "browser_local_tool" else "Run command"
    native[2] = "在您的电脑上运行" if source == "local_text" else "Confirm"
    native[11] = [["terminal" if source.endswith("_tool") else "terminal_rond100"]]
    first = "Always allow" if source == "browser_local_tool" else "Allow in this conversation"
    for slot, label in enumerate((first, "Allow once", "Deny"), start=6):
        native[slot] = [[label, [None, None, None, label]]]
    turn = parse_confirmation_replies(native, chat_id="c_t", response_id="r_one", candidate_id="rc_one")
    assert len(turn["input_options"]) == 3
    assert bool(turn["input_card"].get("local_machine")) == (source != "cloud")
    if source == "cloud":
        assert select_auto_approve_option(turn)["prompt"] == "Allow in this conversation"
    else:
        assert select_auto_approve_option(turn) is None
        assert one_time_browser_option(turn) is None
        assert w._card_option(turn) is None


@pytest.mark.parametrize("case", ["matched", "truncated", "other_chat", "duplicate_title", "stale", "wrong_group"])
def test_mac_dispatch_uses_shared_matcher_and_verifies_turn(monkeypatch, approval, case):
    from gemini_auto_approver import find_local_approval_button

    assert w._find_local_mac_app_approval_button is find_local_approval_button
    monkeypatch.setenv("GEMINI_TASK_PREFER_CONVERSATION_ALLOW", "true")
    card, client, store = approval
    card.local_machine = True
    tree = """- [1] AXWindow "Gemini - Example"
  - [2] AXButton (Example) [id=sidebar.conversation.c_t, press]
  - [3] AXGroup (要运行 在本机上)
    - [4] AXButton (在此对话中允许) [press]
    - [5] AXButton (允许一次) [press]
    - [6] AXButton (不允许) [press]"""
    if case == "duplicate_title":
        tree += "\n  - [7] AXButton (Example) [id=sidebar.conversation.c_second, press]"
    elif case == "other_chat":
        tree = tree.replace("conversation.c_t", "conversation.c_other")
    elif case == "wrong_group":
        tree = tree.replace("    - [4]", "  - [9] AXGroup (Connect)\n    - [4]")
    clicks = []

    async def driver(tool, args, **kwargs):
        if tool == "list_windows":
            return {"windows": [{"layer": 0, "pid": 1, "window_id": 2}]}
        if tool == "list_apps":
            return {"apps": [{"pid": 1, "active": False}]}
        if tool == "get_window_state":
            assert "AXWindow" in args["query"] and "在本机上" in args["query"]
            return {"snapshot_id": "s", "tree_markdown": tree, "truncated": case == "truncated"}
        assert tool == "click"
        clicks.append(args["element_token"])
        return {"ok": True}

    monkeypatch.setattr(w, "_run_cua_tool", driver)
    monkeypatch.setattr(w, "_MAC_UNVERIFIED_RETRIES", {})
    monkeypatch.setattr(w.asyncio, "sleep", AsyncMock())
    latest = dict(chat_id=card.chat_id, response_id="r_1" if case == "stale" else "r_2", latest_verified=True)
    monkeypatch.setattr(w, "fetch_task_progress_turn", AsyncMock(return_value=latest))
    result = asyncio.run(w._approve_mac_gemini_app_card_locked(client, store, "owner", card))
    assert result == (case == "matched")
    assert clicks == (["s:4"] if case in {"matched", "stale"} else [])
    client.generate_content.assert_not_awaited()
    if case == "stale":
        store.release_unmatched_web_task_approval.assert_called_once()


def test_resolve_approval_model_never_defaults_to_hydrogen():
    client = SimpleNamespace(
        _model_registry={
            "95a4c0abcba24364": SimpleNamespace(
                model_id="95a4c0abcba24364",
                model_name="gemini-carbon",
                display_name="4 Carbon",
                aliases=(),
            ),
            "1d44b34bcaa1c04d": SimpleNamespace(
                model_id="1d44b34bcaa1c04d",
                model_name="gemini-自动",
                display_name="自动",
                aliases=(),
            ),
        }
    )
    assert w._resolve_approval_model(client, None) is None
    assert w._resolve_approval_model(client, "unknown_id") is None
    matched_carbon = w._resolve_approval_model(client, "95a4c0abcba24364")
    assert (
        matched_carbon is not None and matched_carbon[0].model_name == "gemini-carbon" and matched_carbon[1] == "task"
    )
    matched_auto = w._resolve_approval_model(client, "1d44b34bcaa1c04d")
    assert matched_auto is not None and matched_auto[1] == "unspecified"


def test_web_approval_falls_back_to_dom_instead_of_downgrading_when_model_unknown(monkeypatch, approval):
    card, client, store = approval
    card.model_id = None
    monkeypatch.setattr(w, "_resolve_approval_model", lambda *_: None)
    monkeypatch.setattr(w, "fetch_task_progress_turn", AsyncMock(return_value={"latest_verified": True}))
    monkeypatch.setattr(w, "fetch_recent_task_turns", AsyncMock(return_value=[]))
    dom_fallback = AsyncMock(return_value=True)
    monkeypatch.setattr(w, "_approve_web_task_dom_card", dom_fallback)

    result = asyncio.run(w._approve_web_task_browser(client, store, "owner", card))
    assert result is True
    dom_fallback.assert_awaited_once_with(client, store, "owner", card)
    client.generate_content.assert_not_awaited()
    store.claim_web_task_approval.assert_not_called()


def test_unverified_web_approval_logs_warning_and_uses_extended_timeout(monkeypatch, approval, caplog):
    card, client, store = approval
    assert w._APPROVAL_DISPATCH_TIMEOUT_SECONDS >= 12.0
    active = dict(chat_id=card.chat_id, response_id="r_1", upstream_status=5, latest_verified=True)
    store.claim_web_task_approval.return_value = True
    monkeypatch.setattr(w, "fetch_task_progress_turn", AsyncMock(return_value=active))
    monkeypatch.setattr(w.asyncio, "sleep", AsyncMock())
    with caplog.at_level("WARNING", logger=w.logger.name):
        result = asyncio.run(w._approve_web_task_browser(client, store, "owner", card))
    assert result is False
    assert any("verified=False" in rec.getMessage() for rec in caplog.records)


def test_task_progress_turn_parses_mac_client_origin_and_bound_device():
    from gemini_web_core.infrastructure.rpc_parsers import _task_progress_turn

    mac_turn = [
        ["c_mac", "r_1"],
        None,
        [
            ["hello"],
            2,
            None,
            1,
            "797f3d0293f288ad",
            None,
            41,
            None,
            None,
            None,
            None,
            None,
            ["UUID-1", "Robert's Mac Mini"],
        ],
        [[["rc_1", ["ok"]]]],
    ]
    parsed_mac = _task_progress_turn(mac_turn)
    assert parsed_mac is not None
    assert parsed_mac["client_origin"] == 41
    assert parsed_mac["bound_device"] == ["UUID-1", "Robert's Mac Mini"]

    cloud_turn = [
        ["c_cloud", "r_2"],
        None,
        [["允许"], 2, None, 1, "95a4c0abcba24364", None, 40],
        [[["rc_2", ["ok"]]]],
    ]
    parsed_cloud = _task_progress_turn(cloud_turn)
    assert parsed_cloud is not None
    assert parsed_cloud["client_origin"] == 40
    assert "bound_device" not in parsed_cloud


def test_pending_card_marks_mac_device_bridge_turn_as_local_machine():
    native = [None] * 16
    native[1] = "运行命令"
    native[2] = "Push repos"
    native[6] = [["允许", [None, None, None, "允许"]]]
    native[8] = [["拒绝", [None, None, None, "拒绝"]]]
    native[11] = [["terminal_rond100", "命令", "`git push`"]]
    native[15] = "shield_lock_rond100"
    cand = ["rc_1", ["需要网络权限"], None, None, None, None, None, None, [2], None, None, None, [None] * 35]
    cand[12][34] = [[["action"], {"154": native}]]

    cloud_payload = {
        "chat_id": "c_cloud1",
        "response_id": "r_1",
        "candidate": cand,
        "latest_verified": True,
        "upstream_status": 5,
        "client_origin": 40,
    }
    cloud_card = w.pending_web_task_card(cloud_payload)
    assert cloud_card is not None and cloud_card.local_machine is False

    mac_payload = dict(cloud_payload, chat_id="c_mac1", client_origin=41, bound_device=["UUID-1", "Robert's Mac Mini"])
    mac_card = w.pending_web_task_card(mac_payload)
    assert mac_card is not None and mac_card.local_machine is True


def test_process_task_chat_refuses_web_rpc_when_recent_turn_is_mac_attached(monkeypatch, approval):
    card, client, store = approval
    card.local_machine = False
    monkeypatch.setattr(w, "mac_app_approvals_enabled", lambda: False)
    monkeypatch.setattr(w, "fetch_task_progress_turn", AsyncMock(return_value={"chat_id": card.chat_id}))
    monkeypatch.setattr(
        w,
        "fetch_recent_task_turns",
        AsyncMock(
            return_value=[{"chat_id": card.chat_id, "client_origin": 41, "bound_device": ["UUID-1", "Mac Mini"]}]
        ),
    )
    watcher = w.WebTaskApprovalWatcher()
    result = asyncio.run(watcher._process_task_chat(client, store, "owner", card.chat_id, set()))
    assert result == "skipped"
    client.generate_content.assert_not_awaited()
    store.claim_web_task_approval.assert_not_called()


def test_web_task_approval_runtime_toggle_and_snapshot(monkeypatch):
    monkeypatch.setenv("GEMINI_TASK_AUTO_APPROVE", "true")
    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "true")
    try:
        assert w.set_web_task_approvals_enabled(False) is False
        assert w.web_task_approvals_enabled() is False
        assert w.set_web_task_approvals_enabled(True) is True
        assert w.web_task_approvals_enabled() is True
        assert w.set_task_prefer_conversation_allow(False) is False
        assert w.set_task_prefer_conversation_allow(True) is True
        snap = w.web_task_approval_status_snapshot()
        assert snap["enabled"] is True
        assert snap["prefer_conversation_allow"] is True
        assert "approved_total" in snap and "recent_approvals" in snap
    finally:
        w.set_web_task_approvals_enabled(None)


@pytest.mark.parametrize("history_behavior", ["error", "empty"])
def test_process_task_chat_fails_closed_when_history_unverifiable(monkeypatch, approval, history_behavior):
    card, client, store = approval
    card.local_machine = False
    monkeypatch.setattr(w, "mac_app_approvals_enabled", lambda: False)
    monkeypatch.setattr(w, "fetch_task_progress_turn", AsyncMock(return_value={"chat_id": card.chat_id}))
    if history_behavior == "error":
        monkeypatch.setattr(w, "fetch_recent_task_turns", AsyncMock(side_effect=RuntimeError("network blip")))
    else:
        monkeypatch.setattr(w, "fetch_recent_task_turns", AsyncMock(return_value=[]))
    watcher = w.WebTaskApprovalWatcher()
    result = asyncio.run(watcher._process_task_chat(client, store, "owner", card.chat_id, set()))
    assert result == "skipped"
    client.generate_content.assert_not_awaited()
    store.claim_web_task_approval.assert_not_called()


def test_persistent_mac_attached_chat_blocks_later_web_origin_turn(monkeypatch, approval, tmp_path):
    from gemini_web_core.infrastructure.operation_store import OperationStore

    card, client, _mock_store = approval
    db_path = tmp_path / "ops.sqlite3"
    store1 = OperationStore(db_path)
    owner = "a" * 64
    monkeypatch.setattr(w, "current_account_key", lambda: owner)
    store1.mark_mac_attached_chat(owner, card.chat_id)
    assert store1.is_mac_attached_chat(owner, card.chat_id) is True

    # Simulate process restart: clear in-memory set and open fresh OperationStore.
    w._KNOWN_MAC_ATTACHED_CHATS.clear()
    store2 = OperationStore(db_path)
    card.local_machine = False
    monkeypatch.setattr(w, "mac_app_approvals_enabled", lambda: False)
    monkeypatch.setattr(w, "fetch_task_progress_turn", AsyncMock(return_value={"chat_id": card.chat_id}))
    monkeypatch.setattr(
        w,
        "fetch_recent_task_turns",
        AsyncMock(return_value=[{"chat_id": card.chat_id, "client_origin": 40, "bound_device": None}]),
    )
    watcher = w.WebTaskApprovalWatcher()
    result = asyncio.run(watcher._process_task_chat(client, store2, owner, card.chat_id, set()))
    assert result == "skipped"
    client.generate_content.assert_not_awaited()


def test_server_lifespan_skips_duplicate_mcp_approval_watcher_by_default(monkeypatch):
    from gemini_web_core import client_wrapper

    started = []

    async def fake_watch():
        started.append(True)

    monkeypatch.delenv("GEMINI_MCP_WEB_APPROVAL_WATCHER", raising=False)
    monkeypatch.setattr(w, "web_task_approvals_enabled", lambda: True)
    monkeypatch.setattr(w, "watch_web_task_approvals", fake_watch)
    monkeypatch.setattr(client_wrapper, "_drain_due_cleanup", AsyncMock())
    monkeypatch.setattr(client_wrapper._lifecycle_service, "reset_all", AsyncMock())
    monkeypatch.setattr(client_wrapper._client_manager, "reset_async", AsyncMock())

    async def run():
        async with client_wrapper.server_lifespan(None):
            await asyncio.sleep(0)

    asyncio.run(run())
    assert started == []


def test_mac_attached_store_error_fails_closed(monkeypatch, approval):
    import sqlite3

    card, client, store = approval
    owner = "b" * 64
    card.local_machine = False
    w._KNOWN_MAC_ATTACHED_CHATS.clear()
    monkeypatch.setattr(w, "current_account_key", lambda: owner)
    monkeypatch.setattr(w, "fetch_task_progress_turn", AsyncMock(return_value={"chat_id": card.chat_id}))
    store.is_mac_attached_chat.side_effect = sqlite3.OperationalError("database is locked")

    watcher = w.WebTaskApprovalWatcher()
    result = asyncio.run(watcher._process_task_chat(client, store, owner, card.chat_id, set()))
    assert result == "skipped"
    client.generate_content.assert_not_awaited()


def test_background_mac_approval_updates_telemetry():
    before_total = int(w._WEB_APPROVAL_TELEMETRY["approved_total"])
    watcher = w.WebTaskApprovalWatcher(background_mac_approvals=True)

    async def fake_approve() -> bool:
        return True

    async def run():
        status = watcher._schedule_mac_action(("c_0123456789abcdef", "r_1", "rc_1"), fake_approve)
        assert status == "scheduled"
        await asyncio.sleep(0.05)

    asyncio.run(run())
    assert int(w._WEB_APPROVAL_TELEMETRY["approved_total"]) == before_total + 1
    assert w._WEB_APPROVAL_TELEMETRY["recent_approvals"][0]["chat_id"] == "c_0123456789abcdef"


def test_watcher_consecutive_timeout_errors_do_not_recover_client(monkeypatch, caplog):
    from gemini_web_core import client_wrapper

    monkeypatch.setattr(w, "web_task_approvals_enabled", lambda: True)
    monkeypatch.setattr(client_wrapper, "initialize_client", AsyncMock())
    monkeypatch.setattr(client_wrapper, "get_gemini_client", Mock())
    monkeypatch.setattr(w, "OperationStore", Mock())
    recover_mock = AsyncMock()
    monkeypatch.setattr(client_wrapper, "recover_client_connection", recover_mock)
    monkeypatch.setattr(w, "_has_active_gateway_requests", lambda: False)

    async def _timeout_scan(self, *_args, **_kwargs):
        raise TimeoutError("approval scan timed out")

    monkeypatch.setattr(w.WebTaskApprovalWatcher, "scan", _timeout_scan)

    sleeps = 0

    async def _sleep(_delay):
        nonlocal sleeps
        sleeps += 1
        if sleeps >= 3:
            raise asyncio.CancelledError()

    monkeypatch.setattr(w.asyncio, "sleep", _sleep)

    with caplog.at_level("WARNING", logger=w.logger.name):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(w.watch_web_task_approvals())

    recover_mock.assert_not_awaited()
    unavailable_logs = [rec.getMessage() for rec in caplog.records if "approval scan unavailable" in rec.getMessage()]
    assert len(unavailable_logs) >= 2
    assert any(
        "error_type=TimeoutError" in msg and "failures=2" in msg and "recover=False" in msg for msg in unavailable_logs
    )


def test_watch_managed_auth_error_skips_recovery(monkeypatch, caplog):
    from gemini_web_core import client_wrapper
    from gemini_web_core.services import web_task_approvals_watch as watch_mod

    class ManagedAuthError(Exception):
        pass

    recover = AsyncMock()
    monkeypatch.setattr(w, "ClientAuthenticationRequired", ManagedAuthError, raising=False)
    monkeypatch.setattr(w, "web_task_approvals_enabled", lambda: True)
    monkeypatch.setattr(w, "_has_active_gateway_requests", lambda: False, raising=False)
    monkeypatch.setattr(w, "_WATCHER_RECOVERY_FAILURE_THRESHOLD", 1, raising=False)
    monkeypatch.setattr(client_wrapper, "initialize_client", AsyncMock())
    monkeypatch.setattr(client_wrapper, "get_gemini_client", Mock())
    monkeypatch.setattr(client_wrapper, "recover_client_connection", recover, raising=False)
    monkeypatch.setattr(w, "recover_client_connection", recover, raising=False)
    monkeypatch.setattr(w, "OperationStore", Mock())
    monkeypatch.setattr(w.WebTaskApprovalWatcher, "scan", AsyncMock(side_effect=ManagedAuthError("auth required")))

    calls = 0

    async def sleep_twice(_):
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(w.asyncio, "sleep", sleep_twice)
    with caplog.at_level("WARNING", logger=watch_mod.logger.name):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(w.watch_web_task_approvals())

    assert calls == 2
    recover.assert_not_awaited()
    warnings = [r.getMessage() for r in caplog.records if "recover=" in r.getMessage()]
    assert len(warnings) >= 2
    assert all("recover=False" in msg for msg in warnings)
