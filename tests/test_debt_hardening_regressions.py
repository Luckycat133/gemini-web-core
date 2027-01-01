"""Regression tests for core hardening, facade contracts, finite guards, and cleanup auth short-circuit."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_web_core import client_manager, cookie_manager, thinking_client
from gemini_web_core.client_manager_lifecycle import _client_init_timeout_seconds
from gemini_web_core.infrastructure import operation_store
from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.remote_chat_cleanup_manager import RemoteChatCleanupManager
from gemini_web_core.services import web_task_approval_actions, web_task_approvals
from gemini_web_core.services.process_session_framing import _noop_stall_timeout_seconds


def test_finite_float_env_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    for bad in ("", "garbage", "nan", "inf", "-inf"):
        monkeypatch.setenv("GEMINI_CLIENT_INIT_TIMEOUT_SECONDS", bad)
        assert _client_init_timeout_seconds() == 45.0
        monkeypatch.setenv("GEMINI_API_PS_NOOP_STALL_SECONDS", bad)
        assert _noop_stall_timeout_seconds() == 0.0

    monkeypatch.setenv("GEMINI_CLIENT_INIT_TIMEOUT_SECONDS", "2")
    assert _client_init_timeout_seconds() == 5.0
    monkeypatch.setenv("GEMINI_CLIENT_INIT_TIMEOUT_SECONDS", "60")
    assert _client_init_timeout_seconds() == 60.0
    monkeypatch.setenv("GEMINI_API_PS_NOOP_STALL_SECONDS", "12.5")
    assert _noop_stall_timeout_seconds() == 12.5


def test_thinking_client_reexports_and_canonical_class_identity() -> None:
    from gemini_web_core import (
        thinking_client_generation,
        thinking_client_media,
        thinking_client_models,
        thinking_client_transport,
        thinking_request_options,
    )

    assert thinking_client._web_request is thinking_request_options._web_request
    assert thinking_client._candidate_evidence is thinking_request_options._candidate_evidence
    assert hasattr(thinking_client, "ModelPolicyStore")
    assert hasattr(thinking_client, "current_account_key")

    for mod in (
        thinking_client_generation,
        thinking_client_media,
        thinking_client_models,
        thinking_client_transport,
    ):
        assert mod._ObservedChatSession is thinking_client._ObservedChatSession
        assert mod.AnimatedGeneratedImage is thinking_client.AnimatedGeneratedImage


def test_client_and_cookie_manager_facade_reexports() -> None:
    assert hasattr(client_manager, "invalidate_verified_browser_session_cache")
    assert cookie_manager.Path is Path


def test_operation_store_crud_uses_facade_current_account_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(operation_store, "current_account_key", lambda: "acct_from_facade")
    store = OperationStore(tmp_path / "ops.sqlite3")
    store.create("op_1", "gemini_run_task")
    rec = store.get("op_1")
    assert rec is not None
    assert rec.account_key == "acct_from_facade"


def test_operation_store_approval_claim_rolls_back_on_mid_tx_account_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    active = ["a" * 64]
    monkeypatch.setattr(operation_store, "current_account_key", lambda: active[0])
    store = OperationStore(tmp_path / "ops.sqlite3")
    original_connect = store._connect

    @contextmanager
    def switch_mid_write(**kwargs):
        with original_connect(**kwargs) as db:

            def on_sql(stmt: str) -> None:
                if stmt.lstrip().startswith("INSERT OR IGNORE INTO web_task_approval_claims"):
                    active[0] = "b" * 64

            db.set_trace_callback(on_sql)
            try:
                yield db
            finally:
                db.set_trace_callback(None)

    monkeypatch.setattr(store, "_connect", switch_mid_write)
    with pytest.raises(PermissionError, match="account changed"):
        store.claim_web_task_approval("a" * 64, "c_1234567890abcdef", "r_1", "rc_1")

    # Transaction must have rolled back so no claim row remains.
    active[0] = "a" * 64
    with original_connect(read_only=True) as db:
        rows = db.execute("SELECT * FROM web_task_approval_claims").fetchall()
    assert rows == []


def test_cleanup_due_chats_defers_when_client_unauthenticated(tmp_path: Path) -> None:
    from gemini_webapi.constants import AccountStatus

    mgr = RemoteChatCleanupManager(
        store_path=tmp_path / "cleanup.sqlite3",
        account_key_provider=lambda: "acct_1",
        cleanup_guard=lambda _cid: False,
    )
    mgr.schedule_cleanup("c_1111111111111111", delete_after_seconds=0, source="test")
    mgr.schedule_cleanup("c_2222222222222222", delete_after_seconds=0, source="test")

    unauth_client = SimpleNamespace(_running=True, account_status=AccountStatus.UNAUTHENTICATED)
    delete_mock = AsyncMock()
    mgr.delete_chat_result = delete_mock  # type: ignore[method-assign]

    results = asyncio.run(mgr.cleanup_due_chat_results(client=unauth_client))
    assert results == ()
    delete_mock.assert_not_awaited()


def test_cleanup_due_chats_stops_batch_on_auth_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from gemini_web_core.client_manager import ClientAuthenticationRequired

    mgr = RemoteChatCleanupManager(
        store_path=tmp_path / "cleanup.sqlite3",
        account_key_provider=lambda: "acct_1",
        cleanup_guard=lambda _cid: False,
    )
    mgr.schedule_cleanup("c_1111111111111111", delete_after_seconds=0, source="test")
    mgr.schedule_cleanup("c_2222222222222222", delete_after_seconds=0, source="test")
    mgr.schedule_cleanup("c_3333333333333333", delete_after_seconds=0, source="test")

    calls: list[str] = []

    async def fail_auth(_client, cid, **_kwargs):
        calls.append(cid)
        raise ClientAuthenticationRequired(auth_reason="GEMINI_SESSION_REJECTED")

    monkeypatch.setattr("gemini_web_core.services.history.delete_chat_result", fail_auth)
    client = SimpleNamespace(_running=True, account_status=None)
    results = asyncio.run(mgr.cleanup_due_chat_results(client=client))

    # Stops after first auth failure instead of spamming the remaining 2 due items.
    assert len(results) == 1
    assert calls == ["c_1111111111111111"]


def test_cleanup_due_chats_stops_batch_on_raw_unauthenticated_runtime_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = RemoteChatCleanupManager(
        store_path=tmp_path / "cleanup.sqlite3",
        account_key_provider=lambda: "acct_1",
        cleanup_guard=lambda _cid: False,
    )
    mgr.schedule_cleanup("c_1111111111111111", delete_after_seconds=0, source="test")
    mgr.schedule_cleanup("c_2222222222222222", delete_after_seconds=0, source="test")

    calls: list[str] = []

    async def fail_rpc_unauth(_client, cid, **_kwargs):
        calls.append(cid)
        raise RuntimeError("RPC request GPRiHf failed: Permission denied or unauthenticated")

    monkeypatch.setattr("gemini_web_core.services.history.delete_chat_result", fail_rpc_unauth)
    client = SimpleNamespace(_running=True, account_status=None)
    results = asyncio.run(mgr.cleanup_due_chat_results(client=client))

    assert len(results) == 1
    assert calls == ["c_1111111111111111"]


def test_web_task_approval_actions_reexports_native_ax_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    assert hasattr(web_task_approval_actions, "run_native_ax_tool")
    assert hasattr(web_task_approval_actions, "native_macos_ax_available")
    monkeypatch.setattr(web_task_approvals.sys, "platform", "darwin")
    monkeypatch.delenv("GEMINI_MAC_APP_AX_BACKEND", raising=False)
    monkeypatch.setattr(web_task_approvals, "native_macos_ax_available", lambda: True)
    monkeypatch.setattr(web_task_approvals, "_cua_driver_bin", lambda: None)
    assert web_task_approvals.mac_app_ax_backend_status() == "native"


def test_client_init_gprihf_failure_reloads_disk_session_before_chrome_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#137 P1: GPRiHf auth failure during init reloads refreshed disk session before blocked Chrome DB read."""
    import json
    import time

    from gemini_web_core.cookie_manager import BrowserCookieDiscovery, CookieManager

    cache_file = tmp_path / ".cli_browser_session.json"
    cache_file.write_text(
        json.dumps(
            {
                "verified_at": time.time(),
                "profile": "",
                "source": "browser_chrome:Default",
                "cookies": {"__Secure-1PSID": "psid-1", "__Secure-1PSIDTS": "ts-fresh"},
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("GEMINI_PSID", "psid-1")
    monkeypatch.setenv("GEMINI_PSIDTS", "ts-stale")
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_path", lambda: cache_file)
    monkeypatch.setattr(client_manager, "COOKIE_MANAGER_AVAILABLE", True)
    monkeypatch.setattr(client_manager, "prepare_browser_cookie_cache", lambda **_kw: None)

    chrome_calls = 0
    cookie_mgr = CookieManager(auto_refresh=False)
    cookie_mgr.update_cookie("psid-1", "ts-stale", source="browser_chrome:Default", notify=False)

    def blocked_chrome_discover(**_kw):
        nonlocal chrome_calls
        chrome_calls += 1
        return BrowserCookieDiscovery(reason="BROWSER_COOKIE_ACCESS_DENIED")

    monkeypatch.setattr(cookie_mgr, "discover_browser_cookies", blocked_chrome_discover)
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: cookie_mgr)

    class FakeClient:
        def __init__(self) -> None:
            self._running = False
            self._cookies: dict[str, str] = {}
            self.cookies: dict[str, str] = {"__Secure-1PSID": "psid-1", "__Secure-1PSIDTS": "ts-stale"}
            self.account_status = None

        async def init(self, **_kw) -> None:
            if self.cookies.get("__Secure-1PSIDTS") != "ts-fresh":
                raise RuntimeError("RPC request GPRiHf failed: Permission denied or unauthenticated")
            self._running = True
            self.account_status = None

        async def close(self) -> None:
            self._running = False

    mgr = client_manager.ClientManager()
    mgr._client = FakeClient()

    healed = asyncio.run(mgr.initialize())
    assert healed.cookies["__Secure-1PSIDTS"] == "ts-fresh"
    assert chrome_calls == 0
    assert mgr.auth_status_snapshot() == {"auth_status": "ready", "auth_reason": None}


def test_unauthenticated_client_blocked_from_direct_cleanup_and_approval_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#137 P1: UNAUTHENTICATED client is never treated as ready for cleanup or approval dispatch."""
    from gemini_webapi.constants import AccountStatus

    from gemini_web_core.client_manager import ClientAuthenticationRequired
    from gemini_web_core.services.web_task_approvals_watch import _ApprovalConnection

    unauth_client = SimpleNamespace(_running=True, account_status=AccountStatus.UNAUTHENTICATED)

    # 1. Direct remote chat cleanup must not dispatch delete_chat_result RPC
    mgr = RemoteChatCleanupManager(
        store_path=tmp_path / "cleanup.sqlite3",
        account_key_provider=lambda: "acct_1",
        cleanup_guard=lambda _cid: False,
    )
    delete_rpc = AsyncMock()
    monkeypatch.setattr("gemini_web_core.services.history.delete_chat_result", delete_rpc)
    obs = asyncio.run(mgr.delete_chat_result("c_1111111111111111", client=unauth_client))
    assert obs.state.value == "failed"
    delete_rpc.assert_not_awaited()

    # 2. Web task approval connection must not dispatch watcher.scan on UNAUTHENTICATED client
    watcher = SimpleNamespace(
        scan=AsyncMock(),
        has_inflight_mac_approvals=lambda: False,
    )
    monkeypatch.setattr(web_task_approvals, "current_account_key", lambda: "acct_1")
    conn = _ApprovalConnection()
    with pytest.raises(ClientAuthenticationRequired):
        asyncio.run(conn.scan(watcher, unauth_client, OperationStore(tmp_path / "ops.sqlite3")))
    watcher.scan.assert_not_awaited()
