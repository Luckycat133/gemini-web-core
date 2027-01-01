"""Unit tests for Wave 3 core optimizations: disk cookie status, XDG, DB pruning, retries, debounce, secure bootstrap."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gemini_web_core import bootstrap_cache, browser_session_cache, client_manager, client_wrapper
from gemini_web_core.infrastructure.cleanup_store import CleanupStore
from gemini_web_core.infrastructure.cleanup_store_ops import _default_keep_completed
from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.infrastructure.operation_store_approvals import (
    mac_attached_chat_retention_seconds,
    prune_mac_attached_chats,
)
from gemini_web_core.remote_chat_cleanup_manager import RemoteChatCleanupManager
from gemini_web_core.services import browser_cookie_refresh, process_session_shell


def _write_session_cache(
    path: Path, *, verified_at: float, source: str = "browser_chrome:Default", psid: str = "psid-1"
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "verified_at": verified_at,
                "profile": "Default",
                "source": source,
                "cookies": {"__Secure-1PSID": psid, "__Secure-1PSIDTS": "ts-1"},
            }
        ),
        encoding="utf-8",
    )


def test_xdg_state_home_unification(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    xdg = tmp_path / "custom-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg))
    assert browser_session_cache._default_verified_browser_session_dir() == xdg / "gemini-web-mcp" / "cookies"
    assert browser_cookie_refresh._cookie_refresh_status_path() == (
        xdg / "gemini-web-mcp" / "cookie-refresh" / "status.json"
    )

    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    assert browser_session_cache._default_verified_browser_session_dir() == (
        Path.home() / ".local" / "state" / "gemini-web-mcp" / "cookies"
    )


def test_inspect_verified_cache_and_get_cookie_status_side_effect_free(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Under PYTEST_CURRENT_TEST without GEMINI_SHARED_COOKIE_CACHE_DIR, inspection stays isolated (None).
    monkeypatch.delenv("GEMINI_SHARED_COOKIE_CACHE_DIR", raising=False)
    assert browser_session_cache.inspect_verified_browser_session_cache() is None

    cache_dir = tmp_path / "cookies"
    cache_file = cache_dir / ".cli_browser_session.json"
    now = time.time()
    _write_session_cache(cache_file, verified_at=now - 60.0)
    monkeypatch.setenv("GEMINI_SHARED_COOKIE_CACHE_DIR", str(cache_dir))

    inspected = browser_session_cache.inspect_verified_browser_session_cache()
    assert inspected is not None
    assert inspected["has_cookie"] is True
    assert inspected["source"] == "browser_chrome:Default"
    assert inspected["fresh"] is True
    assert inspected["cache_path"] == str(cache_file)
    assert "cookies" not in inspected and "__Secure-1PSID" not in json.dumps(inspected)

    # Symlink target must be rejected.
    symlink_dir = tmp_path / "sym-cookies"
    symlink_dir.mkdir()
    (symlink_dir / ".cli_browser_session.json").symlink_to(cache_file)
    monkeypatch.setenv("GEMINI_SHARED_COOKIE_CACHE_DIR", str(symlink_dir))
    assert browser_session_cache.inspect_verified_browser_session_cache() is None

    # get_cookie_status surfaces fresh cached session without mutating env or CookieManager.
    monkeypatch.setenv("GEMINI_SHARED_COOKIE_CACHE_DIR", str(cache_dir))
    monkeypatch.delenv("GEMINI_PSID", raising=False)
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    cm = client_wrapper.init_cookie_manager(auto_refresh=False)
    assert cm.get_cookie() is None

    status = client_wrapper.get_cookie_status()
    assert status["has_cookie"] is True
    assert status["status"] == "valid"
    assert status["needs_refresh"] is False
    assert status["cached_session"] is True
    assert status["source"] == "browser_chrome:Default"
    assert status["cache_path"] == str(cache_file)
    assert "GEMINI_PSID" not in __import__("os").environ
    assert cm.get_cookie() is None

    # Stale (>15m, <=7d) session reports expired + needs_refresh=True.
    _write_session_cache(cache_file, verified_at=now - 3600.0)
    stale_status = client_wrapper.get_cookie_status()
    assert stale_status["has_cookie"] is True
    assert stale_status["status"] == "expired"
    assert stale_status["needs_refresh"] is True
    assert stale_status["cached_session"] is True

    # Disabled auto-load does not report cached disk session.
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "false")
    disabled_status = client_wrapper.get_cookie_status()
    assert disabled_status["has_cookie"] is False


def test_mac_attached_task_chats_index_ttl_cap_and_throttled_prune(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GEMINI_MAC_ATTACHED_CHAT_RETENTION_SECONDS", "nan")
    assert mac_attached_chat_retention_seconds() == 7 * 24 * 60 * 60
    monkeypatch.setenv("GEMINI_MAC_ATTACHED_CHAT_RETENTION_SECONDS", "120")
    assert mac_attached_chat_retention_seconds() == 120.0

    clock_now = [1000.0]
    db_path = tmp_path / "ops.sqlite3"
    store = OperationStore(db_path, clock=lambda: clock_now[0])

    store.mark_mac_attached_chat("acct1", "c_old")
    assert store.is_mac_attached_chat("acct1", "c_old") is True

    # Verify seen_at index exists.
    with sqlite3.connect(db_path) as con:
        indexes = {row[1] for row in con.execute("PRAGMA index_list(mac_attached_task_chats)").fetchall()}
    assert "idx_mac_attached_seen_at" in indexes

    # Advance past retention + prune interval -> next mark_mac_attached_chat triggers prune.
    clock_now[0] = 1200.0
    store.mark_mac_attached_chat("acct1", "c_fresh")
    assert store.is_mac_attached_chat("acct1", "c_old") is False
    assert store.is_mac_attached_chat("acct1", "c_fresh") is True

    # Verify hard row cap enforcement in prune_mac_attached_chats.
    with sqlite3.connect(db_path) as con:
        for i in range(10):
            con.execute(
                "INSERT OR REPLACE INTO mac_attached_task_chats (account_key, chat_id, seen_at) VALUES (?, ?, ?)",
                ("acct1", f"c_cap_{i}", 1200.0 + i),
            )
        deleted = prune_mac_attached_chats(con, now=1220.0, retention_seconds=3600.0, max_rows=3)
        remaining = [
            row[0] for row in con.execute("SELECT chat_id FROM mac_attached_task_chats ORDER BY seen_at ASC").fetchall()
        ]
    assert deleted >= 7
    assert remaining == ["c_cap_7", "c_cap_8", "c_cap_9"]


def test_cleanup_store_keep_completed_env_and_release_retained_by_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("GEMINI_CLEANUP_KEEP_COMPLETED", raising=False)
    assert _default_keep_completed() == 1000
    monkeypatch.setenv("GEMINI_CLEANUP_KEEP_COMPLETED", "250")
    assert _default_keep_completed() == 250
    monkeypatch.setenv("GEMINI_CLEANUP_KEEP_COMPLETED", "-5")
    assert _default_keep_completed() == 1000
    monkeypatch.setenv("GEMINI_CLEANUP_KEEP_COMPLETED", "invalid")
    assert _default_keep_completed() == 1000

    store = CleanupStore(tmp_path / "cleanup.sqlite3")
    acct = "a" * 64
    other_acct = "b" * 64
    store.schedule(acct, "c_orphan_1", 0.0, "http_api:active", retain=True)
    store.schedule(acct, "c_orphan_2", 0.0, "http_api:active", retain=True)
    store.schedule(acct, "c_sticky", 0.0, "http_api:sticky", retain=True)
    store.schedule(acct, "c_user", 0.0, "user_explicit", retain=True)
    store.schedule(other_acct, "c_other_acct", 0.0, "http_api:active", retain=True)

    released = store.release_retained_by_source(acct, "http_api:active", now=5000.0)
    assert released == 2
    assert store.get(acct, "c_orphan_1")["state"] == "pending"
    assert store.get(acct, "c_orphan_1")["delete_at"] == 5000.0
    assert store.get(acct, "c_orphan_2")["state"] == "pending"
    assert store.get(acct, "c_sticky")["state"] == "retained"
    assert store.get(acct, "c_user")["state"] == "retained"
    assert store.get(other_acct, "c_other_acct")["state"] == "retained"

    # Empty source is a no-op.
    assert store.release_retained_by_source(acct, "   ", now=5000.0) == 0

    # RemoteChatCleanupManager wrapper delegates cleanly.
    store.schedule(acct, "c_orphan_3", 0.0, "http_api:active", retain=True)
    mgr = RemoteChatCleanupManager(
        client_provider=lambda: None,
        store_path=tmp_path / "cleanup.sqlite3",
        account_key_provider=lambda: acct,
    )
    assert mgr.release_retained_by_source("http_api:active") == 1
    assert store.get(acct, "c_orphan_3")["state"] == "pending"


def test_ensure_shell_config_retries_transient_5xx_and_marks_unhealthy(monkeypatch: pytest.MonkeyPatch) -> None:
    from curl_cffi.requests.exceptions import RequestException

    process_session_shell._SHELL_CONFIG_CACHE.clear()
    unhealthy_calls = 0
    valid_key = "AIzaSyTestKey1234567890123456789012345"
    valid_token = "T" * 60
    responses: list[object] = [
        SimpleNamespace(status_code=502, text="bad gateway"),
        RequestException("TLS reset", code=35),
        SimpleNamespace(status_code=200, text=f'"d2zJAe":"{valid_key}" "PI9WOb":"{valid_token}"'),
    ]

    class FakeSession:
        async def get(self, *_args, **_kwargs):
            nxt = responses.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

    @asynccontextmanager
    async def fake_borrow(_cls, _kwargs_fn, *, pool_key: str, force_pool: bool = False):
        def mark_unhealthy() -> None:
            nonlocal unhealthy_calls
            unhealthy_calls += 1

        yield FakeSession(), mark_unhealthy

    monkeypatch.setattr(process_session_shell, "borrow_process_session_http", fake_borrow)
    api_key, server_token = asyncio.run(
        process_session_shell._ensure_shell_config({"__Secure-1PSID": "p1"}, "acct_retry", force_refresh=True)
    )
    assert api_key == valid_key
    assert server_token == valid_token
    assert unhealthy_calls == 2

    # Three consecutive 503s exhaust retries, mark unhealthy each time, and raise RuntimeError.
    unhealthy_calls = 0
    responses.extend([SimpleNamespace(status_code=503, text="err")] * 3)
    with pytest.raises(RuntimeError, match="HTTP 503"):
        asyncio.run(
            process_session_shell._ensure_shell_config({"__Secure-1PSID": "p1"}, "acct_503", force_refresh=True)
        )
    assert unhealthy_calls == 3

    # 401 fails immediately without retrying and marks unhealthy once.
    unhealthy_calls = 0
    get_count = 0

    class AuthFailSession:
        async def get(self, *_args, **_kwargs):
            nonlocal get_count
            get_count += 1
            return SimpleNamespace(status_code=401, text="unauth")

    @asynccontextmanager
    async def fake_borrow_auth(_cls, _kwargs_fn, *, pool_key: str, force_pool: bool = False):
        def mark_unhealthy() -> None:
            nonlocal unhealthy_calls
            unhealthy_calls += 1

        yield AuthFailSession(), mark_unhealthy

    monkeypatch.setattr(process_session_shell, "borrow_process_session_http", fake_borrow_auth)
    with pytest.raises(process_session_shell.ProcessSessionAuthError):
        asyncio.run(
            process_session_shell._ensure_shell_config({"__Secure-1PSID": "p1"}, "acct_auth", force_refresh=True)
        )
    assert get_count == 1
    assert unhealthy_calls == 1


def test_client_manager_initialize_debounces_cache_stat_calls(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cache_file = tmp_path / ".cli_browser_session.json"
    _write_session_cache(cache_file, verified_at=time.time())
    monkeypatch.setenv("GEMINI_SHARED_COOKIE_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("GEMINI_PSID", "psid-1")
    monkeypatch.setenv("GEMINI_PSIDTS", "ts-1")

    stat_calls = 0
    real_stat = client_manager._verified_browser_session_cache_stat

    def counting_stat():
        nonlocal stat_calls
        stat_calls += 1
        return real_stat()

    monkeypatch.setattr(client_manager, "_verified_browser_session_cache_stat", counting_stat)

    fake_now = [100.0]
    from gemini_web_core import client_manager_health

    monkeypatch.setattr(client_manager_health.time, "monotonic", lambda: fake_now[0])

    mgr = client_manager.ClientManager()
    live_client = SimpleNamespace(_running=True, account_status=None, close=AsyncMock())
    mgr._client = live_client
    mgr._initialized = True
    mgr._loaded_cache_stat = real_stat()

    async def run() -> None:
        # First check stats disk once.
        assert await mgr.initialize() is live_client
        assert stat_calls == 1
        # Within 2.0s debounce window -> 0 additional stat syscalls.
        fake_now[0] = 100.5
        assert await mgr.initialize() is live_client
        fake_now[0] = 101.9
        assert await mgr.initialize() is live_client
        assert stat_calls == 1
        # Once >= 2.0s passes -> re-stats disk.
        fake_now[0] = 102.1
        assert await mgr.initialize() is live_client
        assert stat_calls == 2
        # Changing cache path bypasses debounce immediately.
        other_dir = tmp_path / "other"
        other_dir.mkdir()
        monkeypatch.setenv("GEMINI_SHARED_COOKIE_CACHE_DIR", str(other_dir))
        fake_now[0] = 102.2
        assert await mgr.initialize() is live_client
        assert stat_calls == 3

    asyncio.run(run())


def test_bootstrap_cache_secure_fs_symlink_and_size_guards(tmp_path: Path) -> None:
    cookies = {"__Secure-1PSID": "psid-secure"}
    real_file = tmp_path / "real.json"
    assert bootstrap_cache.save_bootstrap_cache(
        cookies,
        access_token="tok",
        build_label="bl",
        session_id="sid",
        language="en",
        push_id="pid",
        abuse_status={"is_clean": True},
        cache_path=real_file,
    )
    assert bootstrap_cache.load_bootstrap_cache(cookies, cache_path=real_file) is not None

    # Symlink file rejected on load, save, and clear.
    link_file = tmp_path / "link.json"
    link_file.symlink_to(real_file)
    assert bootstrap_cache.load_bootstrap_cache(cookies, cache_path=link_file) is None
    assert (
        bootstrap_cache.save_bootstrap_cache(
            cookies,
            access_token="tok",
            build_label="bl",
            session_id="sid",
            language="en",
            push_id="pid",
            abuse_status={"is_clean": True},
            cache_path=link_file,
        )
        is False
    )
    bootstrap_cache.clear_bootstrap_cache(cache_path=link_file)
    assert link_file.is_symlink()

    # Symlinked parent directory rejected.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    assert (
        bootstrap_cache.save_bootstrap_cache(
            cookies,
            access_token="tok",
            build_label="bl",
            session_id="sid",
            language="en",
            push_id="pid",
            abuse_status={"is_clean": True},
            cache_path=link_dir / ".cli_bootstrap_cache.json",
        )
        is False
    )

    # Oversized (>256 KiB) file rejected cleanly.
    big_file = tmp_path / "big.json"
    big_file.write_bytes(b"{" + b" " * (300 * 1024) + b"}")
    assert bootstrap_cache.load_bootstrap_cache(cookies, cache_path=big_file) is None
