from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest

from gemini_web_core import browser_session_cache as bsc


def _patch_cache_path(monkeypatch: pytest.MonkeyPatch, cache_file: Path) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(bsc, "_verified_browser_session_cache_path", lambda: cache_file)
    cm_mod = sys.modules.get("gemini_web_core.client_manager")
    if cm_mod is not None and hasattr(cm_mod, "_verified_browser_session_cache_path"):
        monkeypatch.setattr(cm_mod, "_verified_browser_session_cache_path", lambda: cache_file)


def test_save_and_load_enforces_permissions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    cache_file = cache_dir / bsc._VERIFIED_BROWSER_SESSION_FILENAME
    _patch_cache_path(monkeypatch, cache_file)

    saved = bsc._save_verified_browser_session_cache({"__Secure-1PSID": "sid_val"}, "browser_chrome")
    assert saved is True
    if os.name == "posix":
        assert stat.S_IMODE(cache_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600

    loaded = bsc._load_verified_browser_session_cache()
    assert loaded == ({"__Secure-1PSID": "sid_val"}, "browser_chrome")


def test_rejects_symlink_cache_and_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    target = tmp_path / "outside.json"
    target.write_text(
        json.dumps({"verified_at": time.time(), "source": "browser_chrome", "cookies": {"__Secure-1PSID": "x"}})
    )
    cache_file = cache_dir / bsc._VERIFIED_BROWSER_SESSION_FILENAME
    cache_file.symlink_to(target)
    _patch_cache_path(monkeypatch, cache_file)

    assert bsc._load_verified_browser_session_cache() is None
    assert bsc._verified_browser_session_cache_signature() is None
    assert bsc._save_verified_browser_session_cache({"__Secure-1PSID": "sid_val"}, "browser_chrome") is False

    cache_file.unlink()
    lock_file = cache_file.with_suffix(".lock")
    lock_file.symlink_to(target)
    assert bsc._save_verified_browser_session_cache({"__Secure-1PSID": "sid_val"}, "browser_chrome") is False


def test_corrupted_json_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    cache_file = cache_dir / bsc._VERIFIED_BROWSER_SESSION_FILENAME
    cache_file.write_text("{not valid json", encoding="utf-8")
    _patch_cache_path(monkeypatch, cache_file)

    assert bsc._load_verified_browser_session_cache() is None
    assert bsc._save_verified_browser_session_cache({"__Secure-1PSID": "recovered"}, "browser_chrome") is True
    assert bsc._load_verified_browser_session_cache() == (
        {
            "__Secure-1PSID": "recovered",
        },
        "browser_chrome",
    )
    if os.name == "posix":
        assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600


def test_rejects_ancestor_symlink_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    cache_file = link_dir / bsc._VERIFIED_BROWSER_SESSION_FILENAME
    _patch_cache_path(monkeypatch, cache_file)

    assert bsc._load_verified_browser_session_cache() is None
    assert bsc._verified_browser_session_cache_signature() is None
    assert bsc._verified_browser_session_cache_stat() is None
    assert bsc._save_verified_browser_session_cache({"__Secure-1PSID": "sid_val"}, "browser_chrome") is False
