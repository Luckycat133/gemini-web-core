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
        "{\"profile\": {\"last_used\": \"Profile 2\"}}",
        encoding="utf-8",
    )
    selected = discovery.chrome_selected_profile_directory(
        base_path_fn=lambda: tmp_path,
        read_file_fn=discovery.read_regular_file_bounded,
    )
    assert selected == "Profile 2"
