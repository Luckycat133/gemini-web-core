"""Regression tests for import stubs in client manager modules (refactor d2f1df4 / #7).

Ensures cookie imports resolve to the real implementations so
``get_extra_cookies()`` returns the full cookie dict instead of ``{}``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gemini_web_core.client_manager import ClientManager
import gemini_web_core.client_manager_lifecycle as lifecycle
import gemini_web_core.client_manager_models as models
import gemini_web_core.client_manager_restore as restore
from gemini_web_core.cookie_types import CookieData, gemini_cookie_jar
from gemini_web_core.domain import results
from gemini_web_core.services import deadlines


def test_cookie_manager_available_flags_are_true() -> None:
    assert models.COOKIE_MANAGER_AVAILABLE is True
    assert lifecycle.COOKIE_MANAGER_AVAILABLE is True


def test_get_extra_cookies_returns_full_cookie_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    extra = {
        "__Secure-1PSID": "p",
        "__Secure-1PSIDTS": "t",
        "SID": "s",
        "SAPISID": "sa",
        "OSID": "o",
    }

    fake_manager = SimpleNamespace()
    fake_manager.get_cookie = lambda: CookieData(psid="p", psidts="t", extra_cookies=dict(extra), source="manual")

    monkeypatch.setattr(models, "get_cookie_manager", lambda: fake_manager)
    assert models.get_extra_cookies() == extra


def test_gemini_cookie_jar_is_real_jar() -> None:
    assert lifecycle.gemini_cookie_jar is gemini_cookie_jar


def test_build_client_loads_all_cookie_keys() -> None:
    extra_cookies = {
        "__Secure-1PSID": "p",
        "__Secure-1PSIDTS": "t",
        "SID": "s",
        "SAPISID": "sa",
        "OSID": "o",
    }
    manager = ClientManager()
    instance = manager._build_client(psid="p", psidts="t", extra_cookies=extra_cookies)
    cookies = instance.cookies
    keys = set(cookies.keys()) if hasattr(cookies, "keys") else {c.name for c in cookies}
    assert {"__Secure-1PSID", "__Secure-1PSIDTS", "SID", "SAPISID", "OSID"} <= keys


def test_classify_exception_and_await_before_deadline_are_real() -> None:
    assert lifecycle.classify_exception is results.classify_exception
    assert restore.classify_exception is results.classify_exception
    assert lifecycle.await_before_deadline is deadlines.await_before_deadline


def test_get_configured_proxy_with_cache_delegates_to_health() -> None:
    import gemini_web_core.client_manager_health as health

    assert models.get_configured_proxy_with_cache is health.get_configured_proxy_with_cache
