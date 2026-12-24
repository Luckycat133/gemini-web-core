"""Verified browser session and short-TTL bootstrap cache helpers for ClientManager."""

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
    write_atomic_private_bytes as _write_atomic_private_bytes,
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
    clear_bootstrap_cache()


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
    if path is None:
        return None
    raw = _read_regular_file_bounded(path)
    if raw is None:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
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
    ).encode("utf-8")
    return _write_atomic_private_bytes(path, payload, mode=0o600)


def clear_bootstrap_cache(*, cache_path: Optional[Path] = None) -> None:
    """Delete cached bootstrap tokens (called on auth recovery or non-clean abuse status)."""
    path = cache_path if cache_path is not None else _bootstrap_cache_path()
    if path is not None and not _reject_symlink(path):
        with suppress(OSError):
            path.unlink()


def try_restore_bootstrap_session(
    client: Any,
    kwargs: dict[str, Any],
    pre_init_cookies: Mapping[str, Any],
) -> bool:
    """Populate ThinkingGeminiClient from short-TTL bootstrap cache when eligible."""
    use_bootstrap_cache = bool(kwargs.pop("use_bootstrap_cache", True))
    fresh_env = os.environ.get("GEMINI_API_FRESH_INIT", "").strip().lower() in {"1", "true", "yes"}
    auto_refresh = bool(kwargs.get("auto_refresh", True))
    already_used_cache = bool(getattr(client, "_bootstrap_cache_used", False))
    if (
        not use_bootstrap_cache
        or fresh_env
        or auto_refresh
        or already_used_cache
        or getattr(client, "_running", False)
    ):
        return False
    cached = load_bootstrap_cache(pre_init_cookies)
    if cached is None:
        return False
    import random
    import uuid

    from curl_cffi.requests import AsyncSession
    from gemini_webapi.constants import BROWSER_TYPE, DEFAULT_LANGUAGE, DEFAULT_PUSH_ID

    timeout = float(kwargs.get("timeout", 450))
    impersonate = kwargs.get("impersonate", BROWSER_TYPE)
    client.verbose = bool(kwargs.get("verbose", False))
    client.watchdog_timeout = float(kwargs.get("watchdog_timeout", 120))
    client.impersonate = impersonate
    client.client = AsyncSession(
        cookies=client.cookies,
        proxy=client.proxy,
        timeout=timeout,
        impersonate=impersonate,
        verify=client.kwargs.get("verify", True),
    )
    client._cookie_source = "bootstrap_cache"
    client.access_token = cached["access_token"]
    client.build_label = cached["build_label"]
    client.session_id = cached["session_id"]
    client.language = cached.get("language") or DEFAULT_LANGUAGE
    client.push_id = cached.get("push_id") or DEFAULT_PUSH_ID
    client._abuse_status = dict(cached["abuse_status"])
    client._running = True
    client._sessionid = str(uuid.uuid4()).upper()
    client._reqid = random.randint(10000, 99999)
    client.timeout = timeout
    client.auto_close = bool(kwargs.get("auto_close", False))
    client.close_delay = float(kwargs.get("close_delay", 450))
    client.auto_refresh = False
    client.refresh_interval = float(kwargs.get("refresh_interval", 600))
    client._bootstrap_cache_used = True
    return True


def persist_or_clear_bootstrap_session(client: Any, pre_init_cookies: Mapping[str, Any]) -> None:
    """Save clean bootstrap tokens or evict bootstrap cache when abuse status is flagged."""
    abuse = getattr(client, "_abuse_status", None)
    if isinstance(abuse, dict) and abuse.get("is_clean") is True:
        with suppress(Exception):
            save_bootstrap_cache(
                pre_init_cookies,
                access_token=str(getattr(client, "access_token", "") or ""),
                build_label=str(getattr(client, "build_label", "") or ""),
                session_id=str(getattr(client, "session_id", "") or ""),
                language=str(getattr(client, "language", "") or "zh-CN"),
                push_id=str(getattr(client, "push_id", "") or ""),
                abuse_status=abuse,
            )
    elif isinstance(abuse, dict) and abuse.get("is_clean") is False:
        with suppress(Exception):
            clear_bootstrap_cache()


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
        cache_dir.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            cache_dir.chmod(0o700)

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
