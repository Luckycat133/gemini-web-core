"""Verified browser session cache helpers for ClientManager."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import math
import os
import stat
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger("gemini_web_core.client_manager")

_VERIFIED_BROWSER_SESSION_TTL_SECONDS = 900.0

_STALE_BROWSER_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60.0

_VERIFIED_BROWSER_SESSION_FILENAME = ".cli_browser_session.json"

_MAX_CACHE_BYTES = 4 * 1024 * 1024

_SYSTEM_ROOTS = frozenset(
    {
        Path("/"),
        Path("/tmp"),
        Path("/var"),
        Path("/private"),
        Path("/private/tmp"),
        Path("/private/var"),
    }
)

def _default_verified_browser_session_dir() -> Path:
    return Path.home() / ".local" / "state" / "gemini-web-mcp" / "cookies"

def _resolve_verified_browser_session_cache_path() -> Optional[Path]:
    cm_mod = sys.modules.get("gemini_web_core.client_manager")
    fn = getattr(cm_mod, "_verified_browser_session_cache_path", None) if cm_mod is not None else None
    if callable(fn):
        return fn()
    return _verified_browser_session_cache_path()


def _verified_browser_session_cache_path() -> Optional[Path]:
    """Return shared verified-browser-session cache path so CLI/MCP and gateway stay synced."""
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("GEMINI_WEB_CLI_NO_CONFIG") == "1":
        return None
    configured = os.environ.get("GEMINI_COOKIE_PATH", "").strip()
    cache_dir = Path(configured).expanduser() if configured else _default_verified_browser_session_dir()
    if cache_dir.name.startswith("gemini-web-worker-cookies-"):
        return None
    return cache_dir / _VERIFIED_BROWSER_SESSION_FILENAME

def _proactive_browser_refresh_seconds() -> float:
    """Proactively wake the macOS on-demand cookie helper before ~60m __Secure-1PSIDTS expiry (0 disables)."""
    raw = os.environ.get("GEMINI_BROWSER_PROACTIVE_REFRESH_SECONDS", "").strip()
    if not raw:
        return 2700.0
    try:
        parsed = float(raw)
    except ValueError:
        return 2700.0
    return max(0.0, parsed) if math.isfinite(parsed) else 2700.0

def _reject_symlink(path: Path) -> bool:
    try:
        return path.is_symlink()
    except OSError:
        return True


def _has_symlink_ancestor(path: Path) -> bool:
    for parent in (path, *path.parents):
        if parent in _SYSTEM_ROOTS:
            break
        if _reject_symlink(parent):
            return True
    return False


def _enforce_dir_mode(path: Path, mode: int = 0o700) -> None:
    if _has_symlink_ancestor(path):
        return
    with suppress(OSError):
        path.chmod(mode)


def _read_regular_file_bounded(path: Path, *, max_bytes: int = _MAX_CACHE_BYTES) -> Optional[bytes]:
    if _reject_symlink(path) or _has_symlink_ancestor(path.parent):
        return None
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        stream = os.fdopen(fd, "rb")
        fd = -1
        with stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            return None
        return data
    except OSError:
        return None
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)


def _verified_browser_session_cache_stat() -> Optional[tuple[int, int]]:
    cache_path = _resolve_verified_browser_session_cache_path()
    if cache_path is None or _reject_symlink(cache_path) or _has_symlink_ancestor(cache_path.parent):
        return None
    fd = -1
    try:
        fd = os.open(cache_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    finally:
        if fd >= 0:
            with suppress(OSError):
                os.close(fd)


def _verified_browser_session_cache_signature() -> Optional[str]:
    cache_path = _resolve_verified_browser_session_cache_path()
    if cache_path is None:
        return None
    raw = _read_regular_file_bounded(cache_path)
    if raw is None:
        return None
    return hashlib.sha256(raw).hexdigest()


def _load_verified_browser_session_cache(*, allow_stale: bool = False) -> Optional[tuple[Dict[str, str], str]]:
    cache_path = _resolve_verified_browser_session_cache_path()
    if cache_path is None:
        return None
    raw = _read_regular_file_bounded(cache_path)
    if raw is None:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    verified_at = payload.get("verified_at")
    cookies = payload.get("cookies")
    source = payload.get("source")
    max_age = _STALE_BROWSER_SESSION_TTL_SECONDS if allow_stale else _VERIFIED_BROWSER_SESSION_TTL_SECONDS
    if (
        isinstance(verified_at, bool)
        or not isinstance(verified_at, (int, float))
        or time.time() - float(verified_at) >= max_age
        or not isinstance(cookies, dict)
        or not isinstance(source, str)
        or not source.strip()
    ):
        return None
    normalized_cookies = {
        k: v for k, v in cookies.items()
        if isinstance(k, str) and isinstance(v, str) and v
    }
    if not normalized_cookies.get("__Secure-1PSID"):
        return None
    expected_profile = os.environ.get("GEMINI_BROWSER_COOKIE_PROFILE", "").strip()
    if expected_profile:
        cached_profile = payload.get("profile")
        profile_matches = isinstance(cached_profile, str) and cached_profile.strip().casefold() == expected_profile.casefold()
        source_matches = source.casefold().endswith(f":{expected_profile.casefold()}")
        if not profile_matches and not source_matches:
            return None
    return normalized_cookies, source

def _save_verified_browser_session_cache(
    cookies: Dict[str, str], source: str, *, guard: Callable[[], bool] | None = None,
) -> bool:
    cache_path = _resolve_verified_browser_session_cache_path()
    if cache_path is None or not source.startswith("browser_") or not cookies.get("__Secure-1PSID"):
        return False
    if _reject_symlink(cache_path) or _has_symlink_ancestor(cache_path.parent):
        return False
    lock_path = cache_path.with_suffix(".lock")
    if _reject_symlink(lock_path):
        return False
    temporary_path: Path | None = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        if _has_symlink_ancestor(cache_path.parent):
            return False
        _enforce_dir_mode(cache_path.parent, 0o700)
        payload = json.dumps(
            {
                "verified_at": time.time(),
                "profile": os.environ.get("GEMINI_BROWSER_COOKIE_PROFILE", "").strip(),
                "source": source,
                "cookies": cookies,
            },
            ensure_ascii=False,
        )
        fd, temporary_name = tempfile.mkstemp(prefix=".cli_browser_session.", suffix=".tmp", dir=cache_path.parent)
        temporary_path = Path(temporary_name)
        with suppress(OSError):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                os.fchmod(fd, 0o600)
        stream = os.fdopen(fd, "w", encoding="utf-8")
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        # All cooperative writers serialize the final guard and replacement.
        # Otherwise two processes can both pass a signature guard and then
        # publish their results in the opposite order.
        if _reject_symlink(lock_path) or _has_symlink_ancestor(lock_path.parent):
            return False
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                return False
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            if _reject_symlink(cache_path) or _has_symlink_ancestor(cache_path.parent):
                return False
            if guard is not None and not guard():
                return False
            os.replace(temporary_path, cache_path)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        temporary_path = None
        return True
    except OSError:
        return False
    finally:
        if temporary_path is not None:
            with suppress(OSError):
                temporary_path.unlink()

def invalidate_verified_browser_session_cache() -> None:
    """Remove any cached verified browser session when cookies become unauthenticated."""
    cache_path = _resolve_verified_browser_session_cache_path()
    if cache_path is not None and not _reject_symlink(cache_path):
        with suppress(OSError):
            cache_path.unlink()

def prepare_browser_cookie_cache(force: bool = False, *, preserve_verified_session_cache: bool = False) -> None:
    """Avoid stale gemini_webapi cache when cookies were refreshed from a browser."""
    if force and not preserve_verified_session_cache:
        invalidate_verified_browser_session_cache()
    import importlib
    cm_mod = importlib.import_module(".client_manager", __package__)
    if not getattr(cm_mod, "COOKIE_MANAGER_AVAILABLE", False):
        return
    if not force:
        cookie_data = cm_mod.get_cookie_manager().get_cookie()
        if not cookie_data or not str(getattr(cookie_data, "source", "")).startswith("browser_"):
            return
    cache_dir = Path(tempfile.gettempdir()) / "gemini_web_mcp_webapi_cookie_cache"
    configured_cache = os.environ.get("GEMINI_COOKIE_PATH")
    if configured_cache and Path(configured_cache) != cache_dir:
        configured_dir = Path(configured_cache)
        # Never touch a detached worker's ephemeral cache directory.
        if configured_dir.name.startswith("gemini-web-worker-cookies-"):
            return
        if configured_dir.is_dir():
            for cache_file in configured_dir.glob(".cached_cookies_*.json"):
                try:
                    cache_file.unlink()
                except OSError as e:
                    logger.debug("无法删除 Gemini WebAPI cookie cache error_type=%s", type(e).__name__)
        return

    cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        cache_dir.chmod(0o700)
    except OSError:
        pass

    for cache_file in cache_dir.glob(".cached_cookies_*.json"):
        try:
            cache_file.unlink()
        except OSError as e:
            logger.debug("无法删除 Gemini WebAPI cookie cache error_type=%s", type(e).__name__)

    os.environ["GEMINI_COOKIE_PATH"] = str(cache_dir)

@contextmanager
def isolated_worker_cookie_cache() -> Iterator[Path]:
    """Own a Web worker's SDK cache until its clients have been closed.

    Use only at the detached process entrypoint: GEMINI_COOKIE_PATH is
    process-wide. Never clear or reuse the submitting process's cache.
    """
    previous = os.environ.get("GEMINI_COOKIE_PATH")
    with tempfile.TemporaryDirectory(prefix="gemini-web-worker-cookies-") as directory:
        cache_dir = Path(directory)
        cache_dir.chmod(0o700)
        try:
            os.environ["GEMINI_COOKIE_PATH"] = str(cache_dir)
            yield cache_dir
        finally:
            if previous is None:
                os.environ.pop("GEMINI_COOKIE_PATH", None)
            else:
                os.environ["GEMINI_COOKIE_PATH"] = previous
