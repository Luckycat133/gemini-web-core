"""Browser profile paths, safe file reads, and cookie jar filtering helpers."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .cookie_types import (
    _GEMINI_HOST,
    _GEMINI_SECURE_SESSION_COOKIE,
    _GEMINI_SESSION_COOKIE,
    _GOOGLE_ACCOUNTS_COOKIE,
    _GOOGLE_ACCOUNTS_HOST,
    _GOOGLE_CHALLENGE_COOKIE,
)
from .infrastructure.secure_fs import has_symlink_ancestor as _secure_has_symlink_ancestor

logger = logging.getLogger(__name__)

MAX_COOKIE_FILE_BYTES = 4 * 1024 * 1024


def has_symlink_ancestor(path: Path) -> bool:
    """Return True if path or any non-system ancestor is a symlink."""
    return _secure_has_symlink_ancestor(path)


def read_regular_file_bounded(path: Path, *, max_bytes: int = MAX_COOKIE_FILE_BYTES) -> bytes:
    """Read a regular file safely without following symlinks or exceeding max_bytes."""
    if path.is_symlink():
        raise OSError(f"Refusing symlink target: {path.name}")
    if has_symlink_ancestor(path.parent):
        raise OSError(f"Refusing symlink ancestor directory: {path.parent.name}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Not a regular file: {path.name}")
        if st.st_size > max_bytes:
            raise ValueError(f"File exceeds maximum allowed size: {path.name}")
        stream = os.fdopen(fd, "rb")
        fd = -1
        with stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"File exceeds maximum allowed size: {path.name}")
        return data
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def chrome_base_path() -> Optional[Path]:
    """Return the platform-specific Chrome user data directory."""
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Google/Chrome"
    if sys.platform == "win32":
        return Path.home() / "AppData/Local/Google/Chrome/User Data"
    return Path.home() / ".config/google-chrome"


def browser_base_paths(browser: str) -> list[Path]:
    """Return candidate user data directories for the requested browser."""
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library/Application Support"
        paths = {
            "chrome": base / "Google/Chrome",
            "chrome-beta": base / "Google/Chrome Beta",
            "safari": home / "Library/Containers/com.apple.Safari/Data/Library/Cookies",
            "edge": base / "Microsoft Edge",
            "brave": base / "BraveSoftware/Brave-Browser",
            "opera": base / "com.operasoftware.Opera",
            "firefox": home / "Library/Application Support/Firefox/Profiles",
        }
    elif sys.platform == "win32":
        base = home / "AppData/Local"
        paths = {
            "chrome": base / "Google/Chrome/User Data",
            "chrome-beta": base / "Google/Chrome SxS/User Data",
            "edge": base / "Microsoft/Edge/User Data",
            "brave": base / "BraveSoftware/Brave-Browser/User Data",
            "opera": base / "Opera Software/Opera Stable",
            "firefox": home / "AppData/Roaming/Mozilla/Firefox/Profiles",
        }
    else:
        base = home / ".config"
        paths = {
            "chrome": base / "google-chrome",
            "chrome-beta": base / "google-chrome-beta",
            "edge": base / "microsoft-edge",
            "brave": base / "BraveSoftware/Brave-Browser",
            "opera": base / "opera",
            "firefox": home / ".mozilla/firefox",
        }
    return [p for p in [paths.get(browser)] if p is not None]


def chrome_selected_profile_directory(
    *,
    base_path_fn: Callable[[], Optional[Path]] = chrome_base_path,
    read_file_fn: Callable[[Path], bytes] = read_regular_file_bounded,
) -> str:
    """Return the last-used or active Chrome profile directory name."""
    base = base_path_fn()
    if base is None:
        return ""
    local_state = base / "Local State"
    if local_state.is_symlink():
        logger.debug("跳过符号链接 Chrome Local State")
        return ""
    try:
        raw = read_file_fn(local_state)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.debug("无法读取 Chrome Local State error_type=%s", type(e).__name__)
        return ""
    profile_info = data.get("profile") if isinstance(data, dict) else {}
    if not isinstance(profile_info, dict):
        return ""
    selected = profile_info.get("last_used") or profile_info.get("last_active_profiles")
    if isinstance(selected, str):
        return selected
    if isinstance(selected, list) and selected and isinstance(selected[0], str):
        return selected[0]
    return ""


def read_cookie_jar(cookie_jar: Any, cookie_names: set[str]) -> Dict[str, str]:
    """Filter a cookie jar down to scoped Google/Gemini cookies."""
    cookies: Dict[str, str] = {}
    gemini_host_cookies: set[str] = set()
    now = time.time()
    for cookie in cookie_jar:
        if cookie.name not in cookie_names or not cookie.value:
            continue
        domain = cookie.domain.lstrip(".").lower()
        if getattr(cookie, "path", "/") != "/":
            continue
        if cookie.name == _GOOGLE_ACCOUNTS_COOKIE:
            if cookie.domain.lower() != _GOOGLE_ACCOUNTS_HOST:
                continue
        elif cookie.name in (_GEMINI_SESSION_COOKIE, _GEMINI_SECURE_SESSION_COOKIE):
            if cookie.domain.lower() != _GEMINI_HOST:
                continue
        elif cookie.name == _GOOGLE_CHALLENGE_COOKIE:
            if cookie.domain.lower() != ".google.com":
                continue
        elif domain not in {"google.com", _GEMINI_HOST}:
            continue
        expires = getattr(cookie, "expires", None)
        if isinstance(expires, (int, float)) and expires <= now:
            continue
        if domain == _GEMINI_HOST:
            gemini_host_cookies.add(cookie.name)
        elif cookie.name in gemini_host_cookies:
            continue
        cookies[cookie.name] = cookie.value
    return cookies


def select_named_cookie_candidate(
    candidates: list[tuple[str, Dict[str, str]]],
    profile: str,
) -> Dict[str, str]:
    """Select a cookie candidate jar matching the requested profile name."""
    requested = profile.strip().lower()
    for profile_name, cookies in candidates:
        if profile_name.lower() == requested:
            logger.info("✅ 使用指定 Chrome profile: %s", profile_name)
            return cookies
    logger.warning("⚠️ 未找到指定 Chrome profile: %s", profile)
    return {}


def read_firefox_profile_cookies(cookie_db: Path, cookie_names: set[str]) -> Dict[str, str]:
    """Read Google cookie values from a Firefox cookies.sqlite database."""
    conn = sqlite3.connect(f"file:{cookie_db}?mode=ro", uri=True)
    try:
        cur = conn.execute(
            "SELECT name, value FROM moz_cookies WHERE base_domain LIKE '%google.com'",
        )
        return {
            row[0]: row[1]
            for row in cur
            if row[0] in cookie_names and row[0] not in {_GOOGLE_ACCOUNTS_COOKIE, _GEMINI_SESSION_COOKIE} and row[1]
        }
    finally:
        conn.close()
