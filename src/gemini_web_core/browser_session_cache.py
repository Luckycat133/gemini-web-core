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
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Dict, Optional

from .infrastructure.secure_fs import (
    ensure_private_dir as _ensure_private_dir,
    has_symlink_ancestor as _has_symlink_ancestor,
    open_regular_nofollow_read as _open_regular_nofollow_read,
    read_bounded_regular_bytes as _read_bounded_regular_bytes,
    reject_symlink as _reject_symlink,
)

logger = logging.getLogger("gemini_web_core.client_manager")

_VERIFIED_BROWSER_SESSION_TTL_SECONDS = 900.0

_STALE_BROWSER_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60.0

_VERIFIED_BROWSER_SESSION_FILENAME = ".cli_browser_session.json"

_BOOTSTRAP_CACHE_FILENAME = ".cli_bootstrap_cache.json"
_BOOTSTRAP_CACHE_TTL_SECONDS = 600.0
_BOOTSTRAP_COOKIE_KEYS = (
    "__Secure-1PSID",
    "__Secure-1PSIDTS",
    "__Secure-1PSIDCC",
    "SAPISID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
)

_MAX_CACHE_BYTES = 4 * 1024 * 1024


def _default_verified_browser_session_dir() -> Path:
    return Path.home() / ".local" / "state" / "gemini-web-mcp" / "cookies"


def _resolve_verified_browser_session_cache_path() -> Optional[Path]:
    cm_mod = sys.modules.get("gemini_web_core.client_manager")
    fn = getattr(cm_mod, "_verified_browser_session_cache_path", None) if cm_mod is not None else None
    if callable(fn):
        return fn()
    return _verified_browser_session_cache_path()


def _shared_cookie_cache_dir() -> Optional[Path]:
    """Return an explicit shared cache directory for bootstrap/session metadata when configured."""
    raw = os.environ.get("GEMINI_SHARED_COOKIE_CACHE_DIR", "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def _verified_browser_session_cache_path() -> Optional[Path]:
    """Return shared verified-browser-session cache path so CLI/MCP and gateway stay synced."""
    explicit_shared = _shared_cookie_cache_dir()
    if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("GEMINI_WEB_CLI_NO_CONFIG") == "1":
        return explicit_shared / _VERIFIED_BROWSER_SESSION_FILENAME if explicit_shared is not None else None
    configured = os.environ.get("GEMINI_COOKIE_PATH", "").strip()
    cache_dir = Path(configured).expanduser() if configured else _default_verified_browser_session_dir()
    if cache_dir.name.startswith("gemini-web-worker-cookies-"):
        if explicit_shared is not None:
            return explicit_shared / _VERIFIED_BROWSER_SESSION_FILENAME
        return _default_verified_browser_session_dir() / _VERIFIED_BROWSER_SESSION_FILENAME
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


def _enforce_dir_mode(path: Path, mode: int = 0o700) -> bool:
    return _ensure_private_dir(path, mode=mode)


def _read_regular_file_bounded(path: Path, *, max_bytes: int = _MAX_CACHE_BYTES) -> Optional[bytes]:
    return _read_bounded_regular_bytes(path, max_bytes=max_bytes)


def _verified_browser_session_cache_stat() -> Optional[tuple[int, int]]:
    cache_path = _resolve_verified_browser_session_cache_path()
    if cache_path is None or _reject_symlink(cache_path) or _has_symlink_ancestor(cache_path.parent):
        return None
    fd = _open_regular_nofollow_read(cache_path)
    if fd is None:
        return None
    try:
        st = os.fstat(fd)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    finally:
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


def _browser_session_source_matches(current_source: str, candidate_source: str) -> bool:
    """Return True when a freshly verified disk session matches the bound browser source/profile."""
    cur = (current_source or "").strip().casefold()
    cand = (candidate_source or "").strip().casefold()
    if not cur.startswith(("browser_", "browser_worker")) or not cand.startswith("browser_"):
        return False
    if cur == cand:
        return True
    cur_profile = cur.split(":", 1)[1].strip() if ":" in cur else ""
    cand_profile = cand.split(":", 1)[1].strip() if ":" in cand else ""
    if cur_profile and cand_profile:
        return cur_profile == cand_profile
    return not cur_profile and not cand_profile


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
    normalized_cookies = {k: v for k, v in cookies.items() if isinstance(k, str) and isinstance(v, str) and v}
    if not normalized_cookies.get("__Secure-1PSID"):
        return None
    expected_profile = os.environ.get("GEMINI_BROWSER_COOKIE_PROFILE", "").strip()
    if expected_profile:
        cached_profile = payload.get("profile")
        profile_matches = (
            isinstance(cached_profile, str) and cached_profile.strip().casefold() == expected_profile.casefold()
        )
        source_matches = source.casefold().endswith(f":{expected_profile.casefold()}")
        if not profile_matches and not source_matches:
            return None
    return normalized_cookies, source


def _save_verified_browser_session_cache(
    cookies: Dict[str, str],
    source: str,
    *,
    guard: Callable[[], bool] | None = None,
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
        if not _ensure_private_dir(cache_path.parent, mode=0o700):
            return False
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
            if (
                _reject_symlink(cache_path)
                or _has_symlink_ancestor(cache_path.parent)
                or _reject_symlink(lock_path)
                or _has_symlink_ancestor(lock_path.parent)
            ):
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


def _bootstrap_cache_ttl_seconds() -> float:
    raw = os.environ.get("GEMINI_BOOTSTRAP_CACHE_TTL_SECONDS", "").strip()
    if not raw:
        return _BOOTSTRAP_CACHE_TTL_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return _BOOTSTRAP_CACHE_TTL_SECONDS
    return max(0.0, parsed) if math.isfinite(parsed) else _BOOTSTRAP_CACHE_TTL_SECONDS


def _bootstrap_cache_path() -> Optional[Path]:
    session_path = _resolve_verified_browser_session_cache_path()
    if session_path is None:
        return None
    return session_path.parent / _BOOTSTRAP_CACHE_FILENAME


def bootstrap_cookie_fingerprint(cookies: Mapping[str, Any]) -> str:
    """Stable SHA-256 fingerprint over auth cookies so cookie/account changes invalidate bootstrap cache."""
    parts = [f"{k}={cookies.get(k) or ''}" for k in _BOOTSTRAP_COOKIE_KEYS]
    return hashlib.sha256("\n".join(parts).encode("utf-8", errors="ignore")).hexdigest()[:32]


def load_bootstrap_cache(cookies: Mapping[str, Any], *, cache_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Load verified short-TTL init tokens to avoid redundant homepage/bootstrap RPC bursts on cold starts."""
    if os.environ.get("GEMINI_DISABLE_BOOTSTRAP_CACHE", "").strip().lower() in {"1", "true", "yes"}:
        return None
    ttl = _bootstrap_cache_ttl_seconds()
    if ttl <= 0:
        return None
    path = cache_path if cache_path is not None else _bootstrap_cache_path()
    if path is None or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    cached_at = payload.get("cached_at")
    if isinstance(cached_at, bool) or not isinstance(cached_at, (int, float)):
        return None
    if time.time() - float(cached_at) >= ttl:
        return None
    if payload.get("cookie_fingerprint") != bootstrap_cookie_fingerprint(cookies):
        return None
    abuse_status = payload.get("abuse_status")
    if not isinstance(abuse_status, dict) or abuse_status.get("is_clean") is not True:
        return None
    for req_key in ("access_token", "build_label", "session_id"):
        val = payload.get(req_key)
        if not isinstance(val, str) or not val.strip():
            return None
    return {
        "access_token": payload["access_token"],
        "build_label": payload["build_label"],
        "session_id": payload["session_id"],
        "language": payload.get("language") if isinstance(payload.get("language"), str) else "zh-CN",
        "push_id": payload.get("push_id") if isinstance(payload.get("push_id"), str) else "",
        "abuse_status": dict(abuse_status),
    }


def save_bootstrap_cache(
    cookies: Mapping[str, Any],
    *,
    access_token: str,
    build_label: str,
    session_id: str,
    language: str,
    push_id: str,
    abuse_status: Any,
    cache_path: Optional[Path] = None,
) -> bool:
    """Persist verified clean-account bootstrap tokens atomically with 0600 permissions."""
    if os.environ.get("GEMINI_DISABLE_BOOTSTRAP_CACHE", "").strip().lower() in {"1", "true", "yes"}:
        return False
    if _bootstrap_cache_ttl_seconds() <= 0:
        return False
    if not isinstance(abuse_status, dict) or abuse_status.get("is_clean") is not True:
        return False
    if not (access_token and build_label and session_id):
        return False
    path = cache_path if cache_path is not None else _bootstrap_cache_path()
    if path is None:
        return False
    temporary_path: Optional[Path] = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "cached_at": time.time(),
                "cookie_fingerprint": bootstrap_cookie_fingerprint(cookies),
                "access_token": access_token,
                "build_label": build_label,
                "session_id": session_id,
                "language": language or "zh-CN",
                "push_id": push_id or "",
                "abuse_status": dict(abuse_status),
            },
            ensure_ascii=False,
        )
        fd, temporary_name = tempfile.mkstemp(prefix=".cli_bootstrap.", suffix=".tmp", dir=path.parent)
        temporary_path = Path(temporary_name)
        os.chmod(temporary_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
        return True
    except OSError:
        return False
    finally:
        if temporary_path is not None:
            with suppress(OSError):
                temporary_path.unlink()


def clear_bootstrap_cache(*, cache_path: Optional[Path] = None) -> None:
    """Delete cached bootstrap tokens (called on auth recovery or non-clean abuse status)."""
    path = cache_path if cache_path is not None else _bootstrap_cache_path()
    if path is not None:
        with suppress(OSError):
            path.unlink()


def invalidate_verified_browser_session_cache() -> None:
    """Remove any cached verified browser session when cookies become unauthenticated."""
    cache_path = _resolve_verified_browser_session_cache_path()
    if cache_path is None:
        return
    if _reject_symlink(cache_path) or _has_symlink_ancestor(cache_path.parent):
        return
    lock_path = cache_path.with_suffix(".lock")
    if _reject_symlink(lock_path) or _has_symlink_ancestor(lock_path.parent):
        return
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except OSError:
        return
    try:
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            return
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            if _reject_symlink(cache_path) or _has_symlink_ancestor(cache_path.parent):
                return
            with suppress(OSError):
                cache_path.unlink()
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        with suppress(OSError):
            os.close(lock_fd)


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

    if not _enforce_dir_mode(cache_dir, 0o700):
        logger.warning("Refusing to create or modify cookie cache directory due to mode/symlink check: %s", cache_dir)
        return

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
    previous_shared = os.environ.get("GEMINI_SHARED_COOKIE_CACHE_DIR")
    shared_dir = previous_shared.strip() if previous_shared else ""
    if not shared_dir:
        if previous and not Path(previous).expanduser().name.startswith("gemini-web-worker-cookies-"):
            shared_dir = str(Path(previous).expanduser())
        elif not (os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("GEMINI_WEB_CLI_NO_CONFIG") == "1"):
            shared_dir = str(_default_verified_browser_session_dir())
    with tempfile.TemporaryDirectory(prefix="gemini-web-worker-cookies-") as directory:
        cache_dir = Path(directory)
        cache_dir.chmod(0o700)
        try:
            os.environ["GEMINI_COOKIE_PATH"] = str(cache_dir)
            if shared_dir:
                os.environ["GEMINI_SHARED_COOKIE_CACHE_DIR"] = shared_dir
            yield cache_dir
        finally:
            if previous is None:
                os.environ.pop("GEMINI_COOKIE_PATH", None)
            else:
                os.environ["GEMINI_COOKIE_PATH"] = previous
            if previous_shared is None:
                os.environ.pop("GEMINI_SHARED_COOKIE_CACHE_DIR", None)
            else:
                os.environ["GEMINI_SHARED_COOKIE_CACHE_DIR"] = previous_shared
