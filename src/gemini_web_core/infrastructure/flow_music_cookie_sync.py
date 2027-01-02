"""Best-effort Chrome cookie auto-sync for standalone flow-music-mcp auth.json.

Reuses the bounded macOS Keychain + browser_cookie3 machinery trusted by signed
Gemini Web Studio.app to keep ~/.local/state/flow-music-mcp/auth.json fresh with
zero extra Keychain prompts or manual logins.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
import json
import logging
import math
import os
from pathlib import Path
import secrets
import stat
import sys
import time
from typing import Any
from urllib.parse import unquote

from ..cookie_browser_paths import browser_base_paths, chrome_base_path, chrome_selected_profile_directory
from ..cookie_types import _bounded_macos_keychain_reader, _browser_cookie_timeout_seconds

logger = logging.getLogger(__name__)

_FLOW_MUSIC_COOKIE_BASE = "sb-sb-auth-token"
_FLOW_MUSIC_DOMAIN = "flowmusic.app"
_MAX_AUTH_JSON_BYTES = 1024 * 1024
_EXPIRY_SAFETY_SECONDS = 60.0


def resolve_flow_music_auth_path() -> Path:
    """Resolve flow-music-mcp auth.json path (FLOW_MUSIC_MCP_STATE_DIR > XDG_STATE_HOME > default)."""
    explicit = os.environ.get("FLOW_MUSIC_MCP_STATE_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser() / "auth.json"
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".local" / "state")
    return base / "flow-music-mcp" / "auth.json"


def _reassemble_supabase_cookie(cookies: Mapping[str, str]) -> str | None:
    single = cookies.get(_FLOW_MUSIC_COOKIE_BASE)
    if isinstance(single, str) and single.strip():
        return unquote(single.strip())
    chunks: list[str] = []
    idx = 0
    while True:
        val = cookies.get(f"{_FLOW_MUSIC_COOKIE_BASE}.{idx}")
        if not isinstance(val, str) or not val:
            break
        chunks.append(unquote(val))
        idx += 1
    return "".join(chunks).strip() if chunks else None


def parse_flow_music_supabase_cookies(cookies: Mapping[str, str]) -> dict[str, Any] | None:
    """Parse @supabase/ssr sb-sb-auth-token (single or chunked, URL/base64url encoded) into session fields."""
    raw = _reassemble_supabase_cookie(cookies)
    if not raw:
        return None
    decoded_text = raw
    if raw.startswith("base64-"):
        encoded = raw.removeprefix("base64-").strip()
        padded = encoded + ("=" * (-len(encoded) % 4))
        try:
            decoded_text = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
    try:
        payload = json.loads(decoded_text)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        return None
    raw_refresh = payload.get("refresh_token")
    refresh_token = raw_refresh.strip() if isinstance(raw_refresh, str) and raw_refresh.strip() else ""
    expires_at = _coerce_finite_float(payload.get("expires_at"))
    user_id = ""
    user_obj = payload.get("user")
    if isinstance(user_obj, dict) and isinstance(user_obj.get("id"), str):
        user_id = user_obj["id"].strip()
    elif isinstance(payload.get("user_id"), str):
        user_id = payload["user_id"].strip()
    return {
        "access_token": access_token.strip(),
        "refresh_token": refresh_token,
        "expires_at": expires_at,
        "user_id": user_id,
        "token_type": "bearer",
    }


def _assert_no_symlink_dir(directory: Path) -> None:
    if directory.exists() or directory.is_symlink():
        st = os.lstat(directory)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise OSError("Refusing symlink or non-directory state directory")


def _read_auth_json_nofollow(path: Path) -> dict[str, Any] | None:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, os.O_RDONLY | nofollow)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_AUTH_JSON_BYTES:
            raise OSError("Refusing non-regular or oversized auth file")
        chunks: list[bytes] = []
        remaining = _MAX_AUTH_JSON_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > _MAX_AUTH_JSON_BYTES:
            raise OSError("Oversized auth file")
    finally:
        os.close(fd)
    parsed = json.loads(raw.decode("utf-8"))
    return parsed if isinstance(parsed, dict) else None


def _write_auth_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    parent = path.parent
    _assert_no_symlink_dir(parent)
    if not parent.exists():
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _assert_no_symlink_dir(parent)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass
    if path.exists() or path.is_symlink():
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise OSError("Refusing to overwrite symlink or non-regular auth file")

    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    tmp_path = parent / f".{path.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        view = memoryview(encoded)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    except Exception:
        os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    else:
        os.close(fd)
    try:
        if path.is_symlink():
            raise OSError("Refusing to overwrite symlink auth file")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _extract_flow_music_jar(cookie_jar: Any) -> dict[str, str]:
    extracted: dict[str, str] = {}
    for cookie in cookie_jar:
        domain = str(getattr(cookie, "domain", "") or "").lstrip(".").lower()
        name = getattr(cookie, "name", None)
        value = getattr(cookie, "value", None)
        if not (
            (domain == _FLOW_MUSIC_DOMAIN or domain.endswith(f".{_FLOW_MUSIC_DOMAIN}"))
            and isinstance(name, str)
            and isinstance(value, str)
            and value
        ):
            continue
        if name == _FLOW_MUSIC_COOKIE_BASE or name.startswith(f"{_FLOW_MUSIC_COOKIE_BASE}."):
            extracted[name] = value
    return extracted


def _read_flow_music_cookies_from_chrome(
    *, browser: str = "chrome", profile: str = "Default", timeout: float = 15.0
) -> dict[str, str]:
    import browser_cookie3

    if browser == "safari" and sys.platform != "darwin":
        return {}
    reader = getattr(browser_cookie3, "chrome" if browser == "chrome-beta" else browser, None)
    if not callable(reader):
        return {}
    if browser == "chrome":
        base = chrome_base_path()
        bases = [base] if base else []
    else:
        bases = browser_base_paths(browser)

    target_profile = (
        profile.strip() or (chrome_selected_profile_directory() if browser == "chrome" else "Default") or "Default"
    )
    with _bounded_macos_keychain_reader(browser_cookie3, _browser_cookie_timeout_seconds(timeout)):
        for base_dir in bases:
            profile_dir = base_dir / target_profile
            for cookie_file in (profile_dir / "Network" / "Cookies", profile_dir / "Cookies"):
                try:
                    if cookie_file.is_symlink():
                        continue
                    fd = os.open(cookie_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    os.close(fd)
                except OSError:
                    continue
                try:
                    jar = (browser_cookie3.chrome if browser in {"chrome", "chrome-beta"} else reader)(
                        cookie_file=str(cookie_file),
                        domain_name=_FLOW_MUSIC_DOMAIN,
                    )
                    extracted = _extract_flow_music_jar(jar)
                    if extracted:
                        return extracted
                except Exception:
                    continue
        if browser != "chrome-beta" and not profile.strip():
            try:
                return _extract_flow_music_jar(reader(domain_name=_FLOW_MUSIC_DOMAIN))
            except Exception:
                return {}
    return {}


def _coerce_finite_float(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        val = float(value)
        if math.isfinite(val):
            return val
    return None


def _should_preserve_independent_session(existing: dict[str, Any] | None, *, now: float) -> bool:
    if not isinstance(existing, dict):
        return False
    if existing.get("source") != "pkce_login":
        return False
    refresh_token = existing.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token.strip():
        return False
    expires_at = _coerce_finite_float(existing.get("expires_at"))
    if expires_at is not None:
        return expires_at > (now + _EXPIRY_SAFETY_SECONDS)
    return True


def _is_existing_session_newer(
    existing: dict[str, Any] | None,
    incoming: Mapping[str, Any],
    *,
    now: float,
) -> bool:
    """Strict monotonic freshness guard across all auth sources (prevents stale Chrome R0 overwriting refreshed R1)."""
    if not isinstance(existing, dict):
        return False
    existing_access = existing.get("access_token")
    has_existing_access = isinstance(existing_access, str) and bool(existing_access.strip())
    existing_refresh_raw = existing.get("refresh_token")
    existing_refresh = existing_refresh_raw.strip() if isinstance(existing_refresh_raw, str) else ""
    if not has_existing_access and not existing_refresh:
        return False

    existing_exp = _coerce_finite_float(existing.get("expires_at"))
    incoming_refresh_raw = incoming.get("refresh_token")
    incoming_refresh = incoming_refresh_raw.strip() if isinstance(incoming_refresh_raw, str) else ""
    incoming_exp = _coerce_finite_float(incoming.get("expires_at"))

    if existing_refresh and not incoming_refresh:
        return True

    if existing_refresh:
        if existing_exp is not None:
            if incoming_exp is None or incoming_exp <= existing_exp:
                return True
            if existing_exp > (now + _EXPIRY_SAFETY_SECONDS) and incoming_exp <= (now + _EXPIRY_SAFETY_SECONDS):
                return True
        else:
            if existing_refresh == incoming_refresh:
                return True
            if incoming_exp is None or incoming_exp <= (now + _EXPIRY_SAFETY_SECONDS):
                return True
        return False

    if incoming_refresh and (incoming_exp is None or incoming_exp > (now + _EXPIRY_SAFETY_SECONDS)):
        return False
    if existing_exp is not None and (incoming_exp is None or incoming_exp <= existing_exp):
        return True
    return False


def sync_flow_music_cookies_from_chrome(
    *,
    browser: str = "chrome",
    profile: str = "Default",
    state_path: Path | None = None,
    timeout: float = 15.0,
    force: bool = False,
    _cookie_reader: Callable[..., dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Best-effort, non-fatal Chrome Flow Music cookie sync to flow-music-mcp auth.json."""
    try:
        if _cookie_reader is None and os.environ.get("PYTEST_CURRENT_TEST"):
            return {
                "synced": False,
                "reason": "skipped_in_pytest",
                "has_refresh_token": False,
                "expires_at": None,
            }
        target = state_path if state_path is not None else resolve_flow_music_auth_path()
        now = time.time()
        existing = _read_auth_json_nofollow(target)
        if not force and _should_preserve_independent_session(existing, now=now):
            assert existing is not None
            return {
                "synced": False,
                "reason": "preserved_pkce_session",
                "has_refresh_token": True,
                "expires_at": existing.get("expires_at"),
            }
        reader_fn = _cookie_reader if _cookie_reader is not None else _read_flow_music_cookies_from_chrome
        raw_cookies = reader_fn(browser=browser, profile=profile, timeout=timeout)
        if not isinstance(raw_cookies, Mapping) or not raw_cookies:
            return {
                "synced": False,
                "reason": "no_flow_music_cookies",
                "has_refresh_token": False,
                "expires_at": None,
            }
        session = parse_flow_music_supabase_cookies(raw_cookies)
        if session is None:
            return {
                "synced": False,
                "reason": "invalid_supabase_cookie",
                "has_refresh_token": False,
                "expires_at": None,
            }
        if not force and _is_existing_session_newer(existing, session, now=now):
            assert existing is not None
            return {
                "synced": False,
                "reason": "existing_session_newer",
                "has_refresh_token": bool(existing.get("refresh_token")),
                "expires_at": _coerce_finite_float(existing.get("expires_at")),
            }
        record: dict[str, Any] = {
            "access_token": session["access_token"],
            "refresh_token": session["refresh_token"],
            "expires_at": session["expires_at"],
            "user_id": session["user_id"],
            "token_type": "bearer",
            "source": "chrome_cookie_refresh",
            "synced_at": now,
        }
        _write_auth_json_atomic(target, record)
        return {
            "synced": True,
            "reason": "synced",
            "has_refresh_token": bool(record["refresh_token"]),
            "expires_at": record["expires_at"],
        }
    except Exception as exc:
        logger.debug("Flow Music Chrome cookie sync skipped error_type=%s", type(exc).__name__)
        return {
            "synced": False,
            "reason": f"error:{type(exc).__name__}",
            "has_refresh_token": False,
            "expires_at": None,
        }


__all__ = [
    "parse_flow_music_supabase_cookies",
    "resolve_flow_music_auth_path",
    "sync_flow_music_cookies_from_chrome",
]
