"""Request one refresh from the user's existing permission-owning macOS helper."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import plistlib
import sys
import time
from collections.abc import Iterator
from datetime import datetime

LABEL = "com.gemini-web-mcp.cookie-refresh"
_ALLOW_REFRESH = ContextVar("allow_browser_cookie_refresh", default=True)
_DEFAULT_RECENT_SUCCESS_COOLDOWN_SECONDS = 60.0


def browser_cookie_refresh_allowed() -> bool:
    return _ALLOW_REFRESH.get()


@contextmanager
def without_browser_cookie_refresh() -> Iterator[None]:
    """Background metadata observation must not drive credential refresh loops."""
    token = _ALLOW_REFRESH.set(False)
    try:
        yield
    finally:
        _ALLOW_REFRESH.reset(token)


@dataclass(frozen=True)
class VerifiedBrowserRefresh:
    cookies: dict[str, str]
    source: str
    signature: str


def _studio_app_candidates(home: Path) -> tuple[Path, ...]:
    return (
        home / "Applications/Gemini Web Studio.app",
        Path("/Applications/Gemini Web Studio.app"),
    )


def _legacy_app_candidates(home: Path) -> tuple[Path, ...]:
    return (
        home / "Applications/Gemini Cookie Refresh.app",
        Path("/Applications/Gemini Cookie Refresh.app"),
    )


def _matches_on_demand_helper(program_args: object, *, home: Path) -> bool:
    if not isinstance(program_args, list) or not all(isinstance(item, str) for item in program_args):
        return False
    # Prefer signed Gemini Web Studio.app headless --once mode (direct binary or open -n -g -W).
    for studio_app in _studio_app_candidates(home):
        studio_bin = studio_app / "Contents/MacOS/GeminiWebStudio"
        if studio_bin.is_file() and program_args == [str(studio_bin), "--once"]:
            return True
        if studio_app.is_dir() and program_args == [
            "/usr/bin/open",
            "-n",
            "-g",
            "-W",
            str(studio_app),
            "--args",
            "--once",
        ]:
            return True
    # Legacy fallback for non-Studio hosts still using standalone Gemini Cookie Refresh.app.
    for legacy_app in _legacy_app_candidates(home):
        if legacy_app.is_dir() and program_args == [
            "/usr/bin/open",
            "-g",
            "-W",
            str(legacy_app),
            "--args",
            "--once",
        ]:
            return True
    return False


def _installed_on_demand_helper() -> bool:
    if (
        sys.platform != "darwin"
        or not _ALLOW_REFRESH.get()
        or os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("GEMINI_WEB_CLI_NO_CONFIG") == "1"
    ):
        return False
    home = Path.home()
    agent = home / "Library/LaunchAgents" / f"{LABEL}.plist"
    try:
        settings = plistlib.loads(agent.read_bytes())
    except (OSError, ValueError, plistlib.InvalidFileException):
        return False
    return bool(
        settings.get("Label") == LABEL
        and _matches_on_demand_helper(settings.get("ProgramArguments"), home=home)
        and not settings.get("KeepAlive")
        and not settings.get("StartInterval")
    )


async def _kickstart_helper() -> bool:
    process = await asyncio.create_subprocess_exec(
        "/bin/launchctl",
        "kickstart",
        f"gui/{os.getuid()}/{LABEL}",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        return await asyncio.wait_for(process.wait(), timeout=5) == 0
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        raise


def _recent_success_cooldown_seconds() -> float:
    raw = os.environ.get("GEMINI_COOKIE_REFRESH_COOLDOWN_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_RECENT_SUCCESS_COOLDOWN_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return _DEFAULT_RECENT_SUCCESS_COOLDOWN_SECONDS
    if not math.isfinite(value):
        return _DEFAULT_RECENT_SUCCESS_COOLDOWN_SECONDS
    return max(0.0, value)


def _parse_status_timestamp(raw: object) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.timestamp()
    return dt.timestamp()


def _status_has_recent_verified_success(status_path: Path, *, now: float | None = None) -> bool:
    cooldown = _recent_success_cooldown_seconds()
    if cooldown <= 0:
        return False
    try:
        payload = json.loads(status_path.read_text(encoding="utf-8"))
        stat = status_path.stat()
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("ok") is not True or payload.get("verified") is not True:
        return False

    observed_at = _parse_status_timestamp(payload.get("checked_at"))
    if observed_at is None:
        observed_at = stat.st_mtime
    reference_now = time.time() if now is None else now
    age = reference_now - observed_at
    return -300.0 <= age < cooldown


def _cookie_refresh_status_path() -> Path:
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state").expanduser()
    return root / "gemini-web-mcp" / "cookie-refresh" / "status.json"


def _cdp_fallback_enabled() -> bool:
    if (
        not _ALLOW_REFRESH.get()
        or os.environ.get("PYTEST_CURRENT_TEST")
        or os.environ.get("GEMINI_WEB_CLI_NO_CONFIG") == "1"
    ):
        return False
    explicit_url = os.environ.get("GEMINI_CHROME_CDP_URL", "").strip()
    if explicit_url:
        return True
    flag = os.environ.get("GEMINI_CHROME_CDP_FALLBACK", "").strip().lower()
    return flag in {"1", "true", "yes", "on"}


async def refresh_browser_cookies_via_cdp(
    expected_psid: str,
    *,
    cdp_url: str | None = None,
    timeout: float = 5.0,
) -> VerifiedBrowserRefresh | None:
    """Optional Chrome 146+ CDP cookie fallback via Network.getCookies/Storage.getCookies."""
    from ..client_manager import (
        _save_verified_browser_session_cache,
        _verified_browser_session_cache_signature,
    )
    from ..infrastructure.cdp_cookie_fallback import fetch_gemini_cookies_via_cdp

    cookies = await asyncio.to_thread(fetch_gemini_cookies_via_cdp, cdp_url=cdp_url, timeout=timeout)
    if not cookies:
        return None
    psid = cookies.get("__Secure-1PSID", "")
    if not psid or (expected_psid and psid != expected_psid):
        return None
    _save_verified_browser_session_cache(dict(cookies), "chrome_cdp")
    signature = _verified_browser_session_cache_signature() or ""
    return VerifiedBrowserRefresh(dict(cookies), "chrome_cdp", signature)


async def refresh_browser_cookies_on_demand(expected_psid: str) -> VerifiedBrowserRefresh | None:
    """Wake the existing one-shot job only for auth recovery; never restart a running job.

    The CLI used by the helper does not call this function, so denied permissions
    cannot recursively launch helpers. launchd and the app's lock own dispatch.
    """
    from ..client_manager import (
        _load_verified_browser_session_cache,
        _verified_browser_session_cache_signature,
    )

    if not expected_psid:
        return None
    if not _installed_on_demand_helper():
        if _cdp_fallback_enabled():
            return await refresh_browser_cookies_via_cdp(expected_psid)
        return None
    import fcntl

    old_signature = _verified_browser_session_cache_signature()
    current = _load_verified_browser_session_cache(allow_stale=True)
    if current and current[0].get("__Secure-1PSID") != expected_psid:
        return None
    status_path = _cookie_refresh_status_path()

    if _status_has_recent_verified_success(status_path):
        cached = _load_verified_browser_session_cache()
        signature = _verified_browser_session_cache_signature()
        if signature and signature != old_signature and cached and cached[0].get("__Secure-1PSID") == expected_psid:
            return VerifiedBrowserRefresh(cached[0], cached[1], signature)
        return None

    def status_signature() -> int | None:
        try:
            return status_path.stat().st_mtime_ns
        except OSError:
            return None

    previous_status = status_signature()
    lock_fd: int | None = None
    owns_request = False
    waited_for_request = False

    def fresh_cache() -> VerifiedBrowserRefresh | None:
        signature = _verified_browser_session_cache_signature()
        cached = _load_verified_browser_session_cache()
        if (
            signature
            and signature != old_signature
            and cached
            and cached[0].get("__Secure-1PSID") == expected_psid
            and _verified_browser_session_cache_signature() == signature
        ):
            return VerifiedBrowserRefresh(cached[0], cached[1], signature)
        return None

    def completed_once_receipt() -> bool:
        try:
            status = json.loads(status_path.read_text())
        except (OSError, ValueError):
            return False
        return isinstance(status, dict) and status.get("mode") == "once"

    def completed_since_observation() -> bool:
        return status_signature() != previous_status and completed_once_receipt()

    try:
        deadline = time.monotonic() + 95
        status_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        lock_fd = os.open(status_path.parent / "request.lock", os.O_CREAT | os.O_RDWR | nofollow, 0o600)
        while time.monotonic() < deadline:
            cached_result = fresh_cache()
            if cached_result is not None:
                return cached_result
            if completed_since_observation():
                return None
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                owns_request = True
                break
            except BlockingIOError:
                waited_for_request = True
                await asyncio.sleep(0.2)
        if not owns_request:
            return None
        cached_result = fresh_cache()
        if cached_result is not None:
            return cached_result
        if completed_since_observation() or (waited_for_request and completed_once_receipt()):
            return None
        if not await _kickstart_helper():
            return None
        while time.monotonic() < deadline:
            # A cache atomically published by any verified same-account writer
            # satisfies this recovery; do not wait just for an observer receipt.
            cached = _load_verified_browser_session_cache()
            if cached and cached[0].get("__Secure-1PSID") != expected_psid:
                return None
            cached_result = fresh_cache()
            if cached_result is not None:
                return cached_result
            if completed_since_observation():
                # Publication precedes receipt. Share this completed failure
                # with waiting callers instead of starting another worker.
                return None
            await asyncio.sleep(0.2)
    except (OSError, TimeoutError):
        return None
    finally:
        if lock_fd is not None:
            if owns_request:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
    if _cdp_fallback_enabled():
        return await refresh_browser_cookies_via_cdp(expected_psid)
    return None
