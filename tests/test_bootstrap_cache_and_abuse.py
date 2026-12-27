"""Unit tests for short-TTL bootstrap cache and account abuse-status inspection."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from gemini_web_core.browser_session_cache import (
    bootstrap_cookie_fingerprint,
    clear_bootstrap_cache,
    load_bootstrap_cache,
    save_bootstrap_cache,
)
from gemini_web_core.client_manager import extract_client_abuse_status
from gemini_web_core.client_manager_health import auth_status_snapshot_for_manager


def test_bootstrap_cache_roundtrip_and_invalidations(tmp_path: Path) -> None:
    cache_path = tmp_path / ".cli_bootstrap_cache.json"
    cookies_a = {"__Secure-1PSID": "psid_a", "__Secure-1PSIDTS": "ts_a", "SAPISID": "sap_a"}
    cookies_b = {"__Secure-1PSID": "psid_b", "__Secure-1PSIDTS": "ts_b", "SAPISID": "sap_b"}

    # Clean account persists and reloads cleanly
    assert save_bootstrap_cache(
        cookies_a,
        access_token="snlm0e_tok",
        build_label="boq_test_1",
        session_id="sid_123",
        language="zh-CN",
        push_id="push_1",
        abuse_status={"is_clean": True, "status_code": None, "signal": None},
        cache_path=cache_path,
    )
    loaded = load_bootstrap_cache(cookies_a, cache_path=cache_path)
    assert loaded is not None
    assert loaded["access_token"] == "snlm0e_tok"
    assert loaded["build_label"] == "boq_test_1"
    assert loaded["abuse_status"]["is_clean"] is True

    # Different cookies/account must miss
    assert bootstrap_cookie_fingerprint(cookies_a) != bootstrap_cookie_fingerprint(cookies_b)
    assert load_bootstrap_cache(cookies_b, cache_path=cache_path) is None

    # Expired TTL must miss
    raw = json.loads(cache_path.read_text(encoding="utf-8"))
    raw["cached_at"] = time.time() - 9999.0
    cache_path.write_text(json.dumps(raw), encoding="utf-8")
    assert load_bootstrap_cache(cookies_a, cache_path=cache_path) is None

    # Clear removes cache file
    clear_bootstrap_cache(cache_path=cache_path)
    assert not cache_path.exists()


def test_bootstrap_cache_refuses_non_clean_abuse_status(tmp_path: Path) -> None:
    cache_path = tmp_path / ".cli_bootstrap_cache.json"
    cookies = {"__Secure-1PSID": "psid_a", "SAPISID": "sap_a"}
    saved = save_bootstrap_cache(
        cookies,
        access_token="tok",
        build_label="boq_test",
        session_id="sid",
        language="zh-CN",
        push_id="push",
        abuse_status={"is_clean": False, "status_code": 7, "signal": "restricted"},
        cache_path=cache_path,
    )
    assert saved is False
    assert not cache_path.exists()


def test_extract_client_abuse_status_handles_missing_clean_and_flagged() -> None:
    assert extract_client_abuse_status(None) == {
        "checked": False,
        "is_clean": None,
        "status_code": None,
        "signal": None,
    }
    clean = SimpleNamespace(_abuse_status={"is_clean": True, "status_code": None, "signal": None})
    assert extract_client_abuse_status(clean) == {
        "checked": True,
        "is_clean": True,
        "status_code": None,
        "signal": None,
    }
    flagged = SimpleNamespace(_abuse_status={"is_clean": False, "status_code": 4, "signal": "ABUSE_FLAG"})
    assert extract_client_abuse_status(flagged) == {
        "checked": True,
        "is_clean": False,
        "status_code": 4,
        "signal": "ABUSE_FLAG",
    }


def test_auth_status_snapshot_for_manager_rate_limited_vs_expired() -> None:
    import threading

    rate_limited_manager = SimpleNamespace(
        _lock=threading.Lock(),
        _client=None,
        _initialized=False,
        browser_auth_reason="BROWSER_COOKIE_RATE_LIMITED",
    )
    assert auth_status_snapshot_for_manager(rate_limited_manager, lambda _c: False) == {
        "auth_status": "rate_limited",
        "auth_reason": "BROWSER_COOKIE_RATE_LIMITED",
    }

    expired_manager = SimpleNamespace(
        _lock=threading.Lock(),
        _client=None,
        _initialized=False,
        browser_auth_reason="BROWSER_COOKIE_EXPIRED",
    )
    assert auth_status_snapshot_for_manager(expired_manager, lambda _c: False) == {
        "auth_status": "expired",
        "auth_reason": "BROWSER_COOKIE_EXPIRED",
    }
