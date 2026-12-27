"""Tests for cookie_browser_discovery extraction and cookie_manager re-exports."""

from pathlib import Path
from types import SimpleNamespace

import gemini_web_core.cookie_browser_discovery as discovery
import gemini_web_core.cookie_manager as cookie_manager


def test_direct_discovery_imports_and_manager_reexports():
    assert discovery.chrome_base_path() == cookie_manager.CookieManager._chrome_base_path()
    assert discovery.browser_base_paths("chrome") == cookie_manager.CookieManager._browser_base_paths("chrome")
    assert discovery.select_named_cookie_candidate([("Default", {"a": "1"})], "default") == {"a": "1"}
    assert cookie_manager._has_symlink_ancestor is discovery.has_symlink_ancestor
    assert cookie_manager._read_regular_file_bounded is discovery.read_regular_file_bounded


def test_read_cookie_jar_filters_expired_and_host_scoped_cookies():
    cookies = [
        SimpleNamespace(
            name="__Secure-1PSID",
            value="psid-val",
            domain=".google.com",
            path="/",
            expires=None,
        ),
        SimpleNamespace(
            name="__Secure-1PSID",
            value="expired-val",
            domain=".google.com",
            path="/",
            expires=1.0,
        ),
    ]
    result = discovery.read_cookie_jar(cookies, {"__Secure-1PSID"})
    assert result == {"__Secure-1PSID": "psid-val"}


def test_chrome_selected_profile_directory_reads_local_state(tmp_path: Path):
    local_state = tmp_path / "Local State"
    local_state.write_text(
        '{"profile": {"last_used": "Profile 2"}}',
        encoding="utf-8",
    )
    selected = discovery.chrome_selected_profile_directory(
        base_path_fn=lambda: tmp_path,
        read_file_fn=discovery.read_regular_file_bounded,
    )
    assert selected == "Profile 2"


def test_discover_browser_cookies_forwards_cookie_names_to_read_candidates(monkeypatch):
    import sys

    seen: list[set[str] | None] = []

    def fake_read_candidates(
        browser,
        timeout_seconds,
        reasons=None,
        *,
        require_psid=True,
        cookie_names=None,
        candidates_fn=None,
        read_jar_fn=None,
    ):
        seen.append(cookie_names)
        return [("Default", {"__Secure-1PSID": "psid-1", "__Secure-1PSIDTS": "ts-1"})]

    monkeypatch.setitem(sys.modules, "browser_cookie3", SimpleNamespace())
    monkeypatch.setattr(cookie_manager, "_discovery_read_browser_candidates", fake_read_candidates)
    monkeypatch.setattr(
        cookie_manager.CookieManager,
        "_validate_browser_candidates",
        staticmethod(lambda sources: discovery.BrowserCookieDiscovery(cookies=sources[0][1], source=sources[0][0])),
    )

    result = cookie_manager.CookieManager.discover_browser_cookies(browser="chrome", profile="Default")
    assert result.cookies == {"__Secure-1PSID": "psid-1", "__Secure-1PSIDTS": "ts-1"}
    assert result.source == "browser_chrome:Default"
    assert seen and "__Secure-1PSID" in (seen[0] or set())
