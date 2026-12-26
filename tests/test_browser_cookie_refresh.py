"""Tests for macOS on-demand browser cookie refresh LaunchAgent detection."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import plistlib
import sys
import time

from gemini_web_core.services import browser_cookie_refresh as bcr


def _write_agent(home: Path, payload: dict) -> Path:
    agent = home / "Library/LaunchAgents" / f"{bcr.LABEL}.plist"
    agent.parent.mkdir(parents=True, exist_ok=True)
    agent.write_bytes(plistlib.dumps(payload))
    return agent


def test_installed_on_demand_helper_recognizes_studio_direct_binary_and_open_n(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("GEMINI_WEB_CLI_NO_CONFIG", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    studio_app = tmp_path / "Applications/Gemini Web Studio.app"
    studio_bin = studio_app / "Contents/MacOS/GeminiWebStudio"
    studio_bin.parent.mkdir(parents=True, exist_ok=True)
    studio_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    # 1. Direct GeminiWebStudio --once works even when legacy Gemini Cookie Refresh.app is absent
    _write_agent(
        tmp_path,
        {
            "Label": bcr.LABEL,
            "ProgramArguments": [str(studio_bin), "--once"],
            "KeepAlive": False,
        },
    )
    assert bcr._installed_on_demand_helper() is True

    # 2. /usr/bin/open -n -g -W <Studio.app> --args --once is also accepted
    _write_agent(
        tmp_path,
        {
            "Label": bcr.LABEL,
            "ProgramArguments": ["/usr/bin/open", "-n", "-g", "-W", str(studio_app), "--args", "--once"],
            "KeepAlive": False,
        },
    )
    assert bcr._installed_on_demand_helper() is True

    # 3. /usr/bin/open -g -W WITHOUT -n must be rejected (would activate running GUI instead of --once)
    _write_agent(
        tmp_path,
        {
            "Label": bcr.LABEL,
            "ProgramArguments": ["/usr/bin/open", "-g", "-W", str(studio_app), "--args", "--once"],
            "KeepAlive": False,
        },
    )
    assert bcr._installed_on_demand_helper() is False

    # 4. KeepAlive=True or StartInterval set must be rejected (must stay one-shot on-demand)
    _write_agent(
        tmp_path,
        {
            "Label": bcr.LABEL,
            "ProgramArguments": [str(studio_bin), "--once"],
            "KeepAlive": True,
        },
    )
    assert bcr._installed_on_demand_helper() is False

    _write_agent(
        tmp_path,
        {
            "Label": bcr.LABEL,
            "ProgramArguments": [str(studio_bin), "--once"],
            "StartInterval": 1800,
        },
    )
    assert bcr._installed_on_demand_helper() is False

    # 5. Suppression context disables helper discovery cleanly
    _write_agent(
        tmp_path,
        {
            "Label": bcr.LABEL,
            "ProgramArguments": [str(studio_bin), "--once"],
        },
    )
    with bcr.without_browser_cookie_refresh():
        assert bcr._installed_on_demand_helper() is False


def test_installed_on_demand_helper_preserves_legacy_cookie_refresh_app_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("GEMINI_WEB_CLI_NO_CONFIG", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    legacy_app = tmp_path / "Applications/Gemini Cookie Refresh.app"
    legacy_app.mkdir(parents=True, exist_ok=True)
    _write_agent(
        tmp_path,
        {
            "Label": bcr.LABEL,
            "ProgramArguments": ["/usr/bin/open", "-g", "-W", str(legacy_app), "--args", "--once"],
            "KeepAlive": False,
        },
    )
    assert bcr._installed_on_demand_helper() is True

    # Removing legacy app invalidates legacy plist cleanly
    legacy_app.rmdir()
    assert bcr._installed_on_demand_helper() is False


def test_matches_on_demand_helper_checks_system_legacy_app(monkeypatch, tmp_path):
    system_legacy = Path("/Applications/Gemini Cookie Refresh.app")
    orig_is_dir = Path.is_dir

    def fake_is_dir(self: Path) -> bool:
        if self == system_legacy:
            return True
        return orig_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", fake_is_dir)
    program_args = ["/usr/bin/open", "-g", "-W", str(system_legacy), "--args", "--once"]
    assert bcr._matches_on_demand_helper(program_args, home=tmp_path) is True


def test_refresh_skips_kickstart_during_recent_verified_success_cooldown(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(bcr, "_installed_on_demand_helper", lambda: True)
    monkeypatch.delenv("GEMINI_COOKIE_REFRESH_COOLDOWN_SECONDS", raising=False)

    status_path = tmp_path / ".local/state/gemini-web-mcp/cookie-refresh/status.json"
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(
        json.dumps(
            {
                "ok": True,
                "verified": True,
                "mode": "once",
                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 10)),
            }
        ),
        encoding="utf-8",
    )

    kickstart_calls = 0

    async def fake_kickstart() -> bool:
        nonlocal kickstart_calls
        kickstart_calls += 1
        return True

    monkeypatch.setattr(bcr, "_kickstart_helper", fake_kickstart)

    import gemini_web_core.client_manager as cm

    monkeypatch.setattr(cm, "_verified_browser_session_cache_signature", lambda: "sig-same")
    monkeypatch.setattr(
        cm,
        "_load_verified_browser_session_cache",
        lambda allow_stale=False: ({
            "__Secure-1PSID": "psid-1"
        }, "cache"),
    )

    result = asyncio.run(bcr.refresh_browser_cookies_on_demand("psid-1"))
    assert result is None
    assert kickstart_calls == 0

    # When a newer verified cache signature is on disk, return it without kickstarting.
    sigs = iter(["sig-old", "sig-new", "sig-new"])
    monkeypatch.setattr(cm, "_verified_browser_session_cache_signature", lambda: next(sigs))
    refreshed = asyncio.run(bcr.refresh_browser_cookies_on_demand("psid-1"))
    assert refreshed is not None
    assert refreshed.signature == "sig-new"
    assert kickstart_calls == 0


def test_refresh_kickstarts_when_status_is_stale_or_failed(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(bcr, "_installed_on_demand_helper", lambda: True)
    monkeypatch.setenv("GEMINI_COOKIE_REFRESH_COOLDOWN_SECONDS", "60")

    status_path = tmp_path / ".local/state/gemini-web-mcp/cookie-refresh/status.json"
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(
        json.dumps(
            {
                "ok": True,
                "verified": True,
                "mode": "once",
                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 300)),
            }
        ),
        encoding="utf-8",
    )

    kickstart_calls = 0

    async def fake_kickstart() -> bool:
        nonlocal kickstart_calls
        kickstart_calls += 1
        return False

    monkeypatch.setattr(bcr, "_kickstart_helper", fake_kickstart)

    import gemini_web_core.client_manager as cm

    monkeypatch.setattr(cm, "_verified_browser_session_cache_signature", lambda: "sig-same")
    monkeypatch.setattr(
        cm,
        "_load_verified_browser_session_cache",
        lambda allow_stale=False: ({
            "__Secure-1PSID": "psid-1"
        }, "cache"),
    )

    assert asyncio.run(bcr.refresh_browser_cookies_on_demand("psid-1")) is None
    assert kickstart_calls == 1

    # Failed status also does not trigger cooldown skip.
    status_path.write_text(
        json.dumps(
            {
                "ok": False,
                "verified": False,
                "mode": "once",
                "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 5)),
            }
        ),
        encoding="utf-8",
    )
    assert asyncio.run(bcr.refresh_browser_cookies_on_demand("psid-1")) is None
    assert kickstart_calls == 2
