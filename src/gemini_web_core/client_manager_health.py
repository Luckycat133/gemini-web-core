"""Health-check, proxy probing, and proactive browser refresh helpers for ClientManager."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .client_manager_models import _ConfiguredBrowserProfile
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlparse


def get_configured_proxy_with_cache(
    cache: Dict[tuple[str, int], tuple[bool, float]],
    ttl_seconds: float,
    logger: logging.Logger,
) -> Optional[str]:
    """Return a usable proxy, ignoring stale local proxy endpoints."""
    proxy = os.environ.get("GEMINI_PROXY", "").strip()
    if not proxy:
        return None

    parsed = urlparse(proxy if "://" in proxy else f"http://{proxy}")
    host = parsed.hostname
    port = parsed.port
    if host in {"127.0.0.1", "localhost", "::1"} and port:
        cache_key = (host, int(port))
        now = time.monotonic()
        cached = cache.get(cache_key)
        if cached is not None and (now - cached[1]) < ttl_seconds:
            return proxy if cached[0] else None
        reachable = True
        try:
            with socket.create_connection((host, port), timeout=0.25):
                pass
        except OSError:
            reachable = False
        if len(cache) >= 64:
            oldest_key = min(cache.items(), key=lambda item: item[1][1])[0]
            cache.pop(oldest_key, None)
        cache[cache_key] = (reachable, now)
        if not reachable:
            logger.warning("Configured local Gemini proxy is not reachable; continuing without proxy")
            return None
    return proxy


def extract_client_abuse_status(client: Any) -> dict[str, Any]:
    """Return normalized Gemini Web account abuse status observed on the client."""
    raw = getattr(client, "_abuse_status", None) if client is not None else None
    if not isinstance(raw, dict):
        return {"checked": False, "is_clean": None, "status_code": None, "signal": None}
    is_clean = raw.get("is_clean")
    return {
        "checked": True,
        "is_clean": bool(is_clean) if isinstance(is_clean, bool) else None,
        "status_code": raw.get("status_code"),
        "signal": raw.get("signal"),
    }


def abuse_status_snapshot_for_manager(manager: Any) -> dict[str, Any]:
    """Return the latest observed Gemini Web account abuse status without network I/O."""
    with manager._lock:
        client = manager._client
    return extract_client_abuse_status(client)


def auth_status_snapshot_for_manager(
    manager: Any,
    explicitly_unauthenticated: Callable[[Any], bool],
) -> dict[str, Any]:
    """Return side-effect-free auth readiness state for /health diagnostics."""
    with manager._lock:
        client = manager._client
        initialized = manager._initialized
    running = bool(client is not None and getattr(client, "_running", False))
    if initialized and running and not explicitly_unauthenticated(client):
        return {"auth_status": "ready", "auth_reason": None}
    if manager.browser_auth_reason:
        if manager.browser_auth_reason == "BROWSER_COOKIE_RATE_LIMITED":
            return {"auth_status": "rate_limited", "auth_reason": manager.browser_auth_reason}
        return {"auth_status": "expired", "auth_reason": manager.browser_auth_reason}
    return {"auth_status": "uninitialized", "auth_reason": None}


def maybe_schedule_proactive_browser_refresh(
    manager: Any,
    loop: asyncio.AbstractEventLoop,
    disk_stat: Optional[tuple[int, int]],
    *,
    cookie_manager_available: bool,
    browser_cookie_auto_load_enabled: Callable[[], bool],
    proactive_refresh_seconds: Callable[[], float],
    get_cookie_manager: Callable[[], Any],
    logger: logging.Logger,
) -> None:
    """Wake the macOS on-demand helper before __Secure-1PSIDTS silently expires."""
    if disk_stat is None or not cookie_manager_available or not browser_cookie_auto_load_enabled():
        return
    max_age = proactive_refresh_seconds()
    if max_age <= 0:
        return
    cache_age = time.time() - (disk_stat[0] / 1_000_000_000.0)
    if cache_age < max_age:
        return
    now = time.monotonic()
    if now < manager._proactive_refresh_retry_at:
        return
    if manager._proactive_refresh_task is not None and not manager._proactive_refresh_task.done():
        return
    bound_psid = os.environ.get("GEMINI_PSID", "")
    if not bound_psid:
        return
    try:
        cookie_info = get_cookie_manager().get_cookie()
        cookie_source = str(getattr(cookie_info, "source", "") or "")
    except Exception:
        cookie_source = ""
    if not cookie_source.startswith(("browser_", "browser_worker")):
        return
    from .services.browser_cookie_refresh import _installed_on_demand_helper

    if not _installed_on_demand_helper():
        return
    manager._proactive_refresh_retry_at = now + 600.0
    manager._proactive_refresh_task = loop.create_task(
        run_proactive_browser_refresh(bound_psid, logger=logger),
        name="gemini-proactive-browser-refresh",
    )


async def run_proactive_browser_refresh(expected_psid: str, *, logger: logging.Logger) -> None:
    """Execute proactive browser cookie refresh in the background."""
    from .services.browser_cookie_refresh import refresh_browser_cookies_on_demand

    try:
        refreshed = await refresh_browser_cookies_on_demand(expected_psid)
        if refreshed is not None:
            logger.info("Proactive browser cookie refresh completed source=%s", refreshed.source)
    except Exception as error:
        logger.debug("Proactive browser cookie refresh skipped error_type=%s", type(error).__name__)


def _explicitly_unauthenticated(client: Any) -> bool:
    from gemini_webapi.constants import AccountStatus

    return bool(getattr(client, "account_status", None) == AccountStatus.UNAUTHENTICATED)


def _configured_browser_profile() -> _ConfiguredBrowserProfile:
    profile = os.environ.get("GEMINI_BROWSER_COOKIE_PROFILE", "").strip()
    return {"profile": profile} if profile else {}


_CACHE_STAT_DEBOUNCE_SECONDS = 2.0


def read_debounced_cache_stat(
    manager: Any,
    *,
    resolve_path: Callable[[], Any],
    read_stat: Callable[[], Optional[tuple[int, int]]],
    debounce_seconds: float = _CACHE_STAT_DEBOUNCE_SECONDS,
) -> Optional[tuple[int, int]]:
    """Return cached (mtime_ns, size) within the debounce window unless path changed."""
    cache_path = resolve_path()
    now_mono = time.monotonic()
    if (
        manager._last_cache_stat_check_at > 0.0
        and cache_path == manager._last_cache_stat_path
        and (now_mono - manager._last_cache_stat_check_at) < debounce_seconds
    ):
        return manager._loaded_cache_stat
    disk_stat = read_stat()
    manager._last_cache_stat_check_at = now_mono
    manager._last_cache_stat_path = cache_path
    return disk_stat


def browser_cookie_auto_load_enabled() -> bool:
    return os.environ.get("GEMINI_BROWSER_AUTO_LOAD", "true").lower() == "true"
