"""Short-TTL bootstrap token cache helpers for Gemini client cold starts."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import sys
import tempfile
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Optional

from .infrastructure.secure_fs import (
    ensure_private_dir as _ensure_private_dir,
    has_symlink_ancestor as _has_symlink_ancestor,
    read_bounded_regular_bytes as _read_bounded_regular_bytes,
    reject_symlink as _reject_symlink,
)

_BOOTSTRAP_CACHE_FILENAME = ".cli_bootstrap_cache.json"
_BOOTSTRAP_CACHE_TTL_SECONDS = 600.0
_BOOTSTRAP_CACHE_MAX_BYTES = 256 * 1024
_BOOTSTRAP_COOKIE_KEYS = (
    "__Secure-1PSID",
    "__Secure-1PSIDTS",
    "__Secure-1PSIDCC",
    "SAPISID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
)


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
    bsc_mod = sys.modules.get("gemini_web_core.browser_session_cache")
    if bsc_mod is not None and callable(getattr(bsc_mod, "_resolve_verified_browser_session_cache_path", None)):
        session_path = bsc_mod._resolve_verified_browser_session_cache_path()
    else:
        from .browser_session_cache import _resolve_verified_browser_session_cache_path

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
    if path is None or _reject_symlink(path) or _has_symlink_ancestor(path.parent):
        return None
    raw = _read_bounded_regular_bytes(path, max_bytes=_BOOTSTRAP_CACHE_MAX_BYTES)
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
    if path is None or _reject_symlink(path) or _has_symlink_ancestor(path.parent):
        return False
    temporary_path: Optional[Path] = None
    try:
        if not _ensure_private_dir(path.parent, mode=0o700):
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
        )
        fd, temporary_name = tempfile.mkstemp(prefix=".cli_bootstrap.", suffix=".tmp", dir=path.parent)
        temporary_path = Path(temporary_name)
        with suppress(OSError):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if _reject_symlink(path) or _has_symlink_ancestor(path.parent):
            return False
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
    if path is not None and not _reject_symlink(path) and not _has_symlink_ancestor(path.parent):
        with suppress(OSError):
            path.unlink()
