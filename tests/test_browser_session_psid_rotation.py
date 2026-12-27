"""Regression tests for hot-reloading rotated __Secure-1PSID from verified same-profile disk cache."""

from __future__ import annotations

import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_web_core import client_manager, client_wrapper
from gemini_web_core.cookie_manager import BrowserCookieDiscovery, CookieManager
from gemini_web_core.services.resilience import try_auto_refresh_auth


def _write_cache(cache_file, *, psid: str, psidts: str, source: str, verified_at: float | None = None) -> None:
    cache_file.write_text(
        json.dumps(
            {
                "verified_at": time.time() if verified_at is None else verified_at,
                "profile": "",
                "source": source,
                "cookies": {"__Secure-1PSID": psid, "__Secure-1PSIDTS": psidts},
            }
        ),
        encoding="utf-8",
    )


def test_restore_browser_authentication_adopts_fresh_same_profile_rotated_psid_without_restart(monkeypatch, tmp_path):
    """Long-lived MCP process must self-heal when user re-logs-in and __Secure-1PSID rotates on disk."""
    from gemini_webapi.constants import AccountStatus

    cache_file = tmp_path / ".cli_browser_session.json"
    _write_cache(
        cache_file, psid="psid-old", psidts="ts-old", source="browser_chrome:Default", verified_at=time.time() - 7200
    )

    monkeypatch.setenv("GEMINI_PSID", "psid-old")
    monkeypatch.setenv("GEMINI_PSIDTS", "ts-old")
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_path", lambda: cache_file)
    monkeypatch.setattr(client_manager, "COOKIE_MANAGER_AVAILABLE", True)
    monkeypatch.setattr(client_manager, "prepare_browser_cookie_cache", lambda **_kw: None)

    discover_calls = 0
    cookie_mgr = CookieManager(auto_refresh=False)
    cookie_mgr.update_cookie("psid-old", "ts-old", source="browser_chrome:Default", notify=False)

    def denied_discover(**_kw):
        nonlocal discover_calls
        discover_calls += 1
        return BrowserCookieDiscovery(reason="BROWSER_COOKIE_ACCESS_DENIED")

    monkeypatch.setattr(cookie_mgr, "discover_browser_cookies", denied_discover)
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: cookie_mgr)

    class FakeClient:
        def __init__(self):
            self._running = False
            self._cookies = {}
            self.cookies = {"__Secure-1PSID": "psid-old", "__Secure-1PSIDTS": "ts-old"}
            self.account_status = AccountStatus.UNAUTHENTICATED

        async def init(self, **_kw):
            self._running = True
            if (
                self.cookies.get("__Secure-1PSID") == "psid-rotated"
                and self.cookies.get("__Secure-1PSIDTS") == "ts-rotated"
            ):
                self.account_status = None
            else:
                self.account_status = AccountStatus.UNAUTHENTICATED

        async def close(self):
            self._running = False

    mgr = client_manager.ClientManager()
    mgr._client = FakeClient()
    mgr._loaded_cache_sig = client_manager._verified_browser_session_cache_signature()

    # 1st attempt: old session rejected -> MCP child has no Chrome TCC permission -> fails with BROWSER_COOKIE_ACCESS_DENIED
    with pytest.raises(client_manager.ClientAuthenticationRequired) as first_err:
        asyncio.run(mgr.initialize())
    assert first_err.value.browser_auth_reason == "BROWSER_COOKIE_ACCESS_DENIED"
    assert discover_calls == 1

    # User re-signs in / Studio refreshes cookies -> __Secure-1PSID rotates on disk from the same browser profile
    _write_cache(cache_file, psid="psid-rotated", psidts="ts-rotated", source="browser_chrome:Default")

    healed = asyncio.run(mgr.initialize())
    assert healed.account_status != AccountStatus.UNAUTHENTICATED
    assert healed.cookies["__Secure-1PSID"] == "psid-rotated"
    assert healed.cookies["__Secure-1PSIDTS"] == "ts-rotated"
    assert os.environ["GEMINI_PSID"] == "psid-rotated"
    assert os.environ["GEMINI_PSIDTS"] == "ts-rotated"
    assert cookie_mgr.get_cookie().psid == "psid-rotated"
    assert mgr.auth_status_snapshot() == {"auth_status": "ready", "auth_reason": None}
    assert discover_calls == 1  # Never fell back to Chrome TCC!


def test_initialize_hot_reloads_rotated_psid_from_fresh_same_profile_disk_cache(monkeypatch, tmp_path):
    """Even while initialized, a freshly published rotated same-profile session triggers hot reload."""
    cache_file = tmp_path / ".cli_browser_session.json"
    _write_cache(cache_file, psid="psid-old", psidts="ts-old", source="browser_chrome:Default")

    monkeypatch.setenv("GEMINI_PSID", "psid-old")
    monkeypatch.setenv("GEMINI_PSIDTS", "ts-old")
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_path", lambda: cache_file)
    monkeypatch.setattr(client_manager, "COOKIE_MANAGER_AVAILABLE", True)
    monkeypatch.setattr(client_manager, "prepare_browser_cookie_cache", lambda **_kw: None)

    cookie_mgr = CookieManager(auto_refresh=False)
    cookie_mgr.update_cookie("psid-old", "ts-old", source="browser_chrome:Default", notify=False)
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: cookie_mgr)

    class FakeClient:
        def __init__(self, psid: str, psidts: str):
            self._running = True
            self._cookies = {}
            self.cookies = {"__Secure-1PSID": psid, "__Secure-1PSIDTS": psidts}
            self.account_status = None

        async def init(self, **_kw):
            self._running = True
            self.account_status = None

        async def close(self):
            self._running = False

    mgr = client_manager.ClientManager()
    old_client = FakeClient("psid-old", "ts-old")
    mgr._client = old_client
    mgr._initialized = True
    mgr._loaded_cache_sig = client_manager._verified_browser_session_cache_signature()
    mgr._loaded_cache_stat = (0, 0)  # Force stat-change check
    monkeypatch.setattr(
        mgr,
        "_build_client",
        lambda *, psid, psidts, extra_cookies=None: FakeClient(psid, psidts),
    )

    _write_cache(cache_file, psid="psid-new", psidts="ts-new", source="browser_chrome:Default")
    reloaded = asyncio.run(mgr.initialize())
    assert reloaded is not old_client
    assert reloaded.cookies["__Secure-1PSID"] == "psid-new"
    assert os.environ["GEMINI_PSID"] == "psid-new"
    assert cookie_mgr.get_cookie().psid == "psid-new"


def test_rotated_psid_from_different_profile_or_stale_or_manual_fails_closed(monkeypatch, tmp_path):
    """Security boundary: never adopt rotated PSID across different browser profiles, stale caches, or manual PSID."""
    from gemini_webapi.constants import AccountStatus

    cache_file = tmp_path / ".cli_browser_session.json"
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_path", lambda: cache_file)
    monkeypatch.setattr(client_manager, "COOKIE_MANAGER_AVAILABLE", True)
    monkeypatch.setattr(client_manager, "prepare_browser_cookie_cache", lambda **_kw: None)

    for case_name, bound_source, disk_source, disk_age in [
        ("different_profile", "browser_chrome:Default", "browser_chrome:Profile 2", 5.0),
        ("stale_rotated_cache", "browser_chrome:Default", "browser_chrome:Default", 3600.0),
        ("manual_psid_override", "manual", "browser_chrome:Default", 5.0),
    ]:
        monkeypatch.setenv("GEMINI_PSID", "psid-bound")
        monkeypatch.setenv("GEMINI_PSIDTS", "ts-bound")
        _write_cache(
            cache_file, psid="psid-other", psidts="ts-other", source=disk_source, verified_at=time.time() - disk_age
        )

        cookie_mgr = CookieManager(auto_refresh=False)
        cookie_mgr.update_cookie("psid-bound", "ts-bound", source=bound_source, notify=False)
        monkeypatch.setattr(
            cookie_mgr,
            "discover_browser_cookies",
            lambda **_kw: BrowserCookieDiscovery(reason="BROWSER_COOKIE_ACCOUNT_MISMATCH"),
        )
        monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: cookie_mgr)

        class UnauthClient:
            def __init__(self):
                self._running = False
                self._cookies = {}
                self.cookies = {"__Secure-1PSID": "psid-bound", "__Secure-1PSIDTS": "ts-bound"}
                self.account_status = AccountStatus.UNAUTHENTICATED

            async def init(self, **_kw):
                self._running = True
                self.account_status = AccountStatus.UNAUTHENTICATED

            async def close(self):
                self._running = False

        mgr = client_manager.ClientManager()
        mgr._client = UnauthClient()
        with pytest.raises(client_manager.ClientAuthenticationRequired) as caught:
            asyncio.run(mgr.initialize())
        assert caught.value.browser_auth_reason == "BROWSER_COOKIE_ACCOUNT_MISMATCH", case_name
        assert os.environ["GEMINI_PSID"] == "psid-bound", case_name


def test_try_auto_refresh_auth_adopts_fresh_same_profile_rotated_psid(monkeypatch, tmp_path):
    """try_auto_refresh_auth must also recover cleanly when a fresh same-profile disk cache rotates PSID."""
    fresh_cookies = {"__Secure-1PSID": "psid-rotated", "__Secure-1PSIDTS": "ts-rotated"}
    cache_file = tmp_path / ".cli_browser_session.json"
    _write_cache(cache_file, psid="psid-rotated", psidts="ts-rotated", source="browser_chrome:Default")

    cm = CookieManager(auto_refresh=False)
    cm.update_cookie("psid-old", "ts-old", source="browser_chrome:Default", notify=False)
    monkeypatch.setattr(
        cm,
        "_verify_cookie_candidates",
        AsyncMock(return_value=BrowserCookieDiscovery(cookies=fresh_cookies, source="browser_chrome:Default")),
    )
    monkeypatch.setenv("GEMINI_PSID", "psid-old")
    monkeypatch.setenv("GEMINI_PSIDTS", "ts-old")
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_path", lambda: cache_file)
    monkeypatch.setattr(client_manager, "get_cookie_manager", lambda: cm)
    monkeypatch.setattr(client_manager, "COOKIE_MANAGER_AVAILABLE", True)
    monkeypatch.setattr(client_manager, "prepare_browser_cookie_cache", lambda **_kw: None)

    reset_async = AsyncMock()
    init_client = AsyncMock()
    fake_mgr = SimpleNamespace(
        _generation=1,
        _loaded_cache_sig=None,
        browser_auth_reason=None,
        _browser_retry_at=0.0,
        _rejected_stale_cache_sig=None,
        reset_async=reset_async,
    )
    monkeypatch.setattr(client_wrapper, "_client_manager", fake_mgr)
    monkeypatch.setattr(client_wrapper, "initialize_client", init_client)

    recovered = asyncio.run(try_auto_refresh_auth(client_manager.ClientAuthenticationRequired("expired")))
    assert recovered is True
    assert os.environ["GEMINI_PSID"] == "psid-rotated"
    assert os.environ["GEMINI_PSIDTS"] == "ts-rotated"
    assert cm.get_cookie().psid == "psid-rotated"
    assert reset_async.await_count == 1
    assert init_client.await_count == 1
