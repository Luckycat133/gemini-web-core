"""Tests for macOS on-demand browser cookie refresh LaunchAgent detection."""

from __future__ import annotations

from pathlib import Path
import plistlib
import sys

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
