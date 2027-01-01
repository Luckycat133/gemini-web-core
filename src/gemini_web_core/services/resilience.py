"""Transient error auto-recovery and structured rate-limit reset guidance."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import logging
import os
import threading
import time
from typing import Any

from .resilience_rate_limit import (  # noqa: F401
    _RATE_LIMIT_DEFAULT_CAPACITY_WAIT_SECONDS as _RATE_LIMIT_DEFAULT_CAPACITY_WAIT_SECONDS,
    _format_local_iso as _format_local_iso,
    _parse_iso_timestamp as _parse_iso_timestamp,
    _retry_after_header_seconds as _retry_after_header_seconds,
    extract_quota_reset_from_quotas as extract_quota_reset_from_quotas,
    format_rate_limit_guidance as format_rate_limit_guidance,
    parse_retry_after_seconds as parse_retry_after_seconds,
    persist_client_quota_snapshot as persist_client_quota_snapshot,
    resolve_rate_limit_reset as resolve_rate_limit_reset,
)

logger = logging.getLogger(__name__)

_TRANSIENT_HTTP_STATUSES = frozenset({500, 502, 503, 504})
_TRANSIENT_MARKERS = (
    "connection reset",
    "connection refused",
    "connection closed abruptly",
    "empty reply",
    "recv failure",
    "send failure",
    "broken pipe",
    "ssl_connect",
    "remote protocol",
    "proxy error",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
)


def is_transient_error(error: BaseException) -> bool:
    """Return True only for recoverable transport/startup blips before remote commitment."""
    if isinstance(error, (asyncio.CancelledError, PermissionError, ValueError)):
        return False
    from ..client_manager import ClientAuthenticationRequired, ClientInitializationResetError, ClientRateLimited

    if isinstance(error, (ClientAuthenticationRequired, ClientRateLimited)):
        return False
    if isinstance(error, ClientInitializationResetError):
        return True
    status_code = getattr(error, "status_code", None)
    if status_code is None:
        status_code = getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(status_code, int) and not isinstance(status_code, bool):
        if status_code == 429 or 400 <= status_code < 500:
            return False
        if status_code in _TRANSIENT_HTTP_STATUSES:
            return True
    from ..domain.results import DomainErrorCode, classify_exception

    code = classify_exception(error).error.code  # type: ignore[union-attr]
    if code in {
        DomainErrorCode.RATE_LIMITED,
        DomainErrorCode.INVALID_ARGUMENT,
        DomainErrorCode.CAPABILITY_UNAVAILABLE,
        DomainErrorCode.UPSTREAM_REJECTED,
        DomainErrorCode.AUTH_REQUIRED,
        DomainErrorCode.AUTH_EXPIRED,
    }:
        return False
    if code in {DomainErrorCode.NETWORK_ERROR, DomainErrorCode.TIMED_OUT}:
        return True
    if isinstance(error, (ConnectionError, TimeoutError)):
        return True
    lowered = str(error).lower()
    return any(marker in lowered for marker in _TRANSIENT_MARKERS)


@dataclass
class _AuthRefreshState:
    manager: Any
    loop: asyncio.AbstractEventLoop
    lock: asyncio.Lock
    inputs: tuple[str, str | None, int | None] | None = None
    completed_inputs: tuple[str, str | None, int | None] | None = None
    retry_at: float = 0.0
    recovered: bool = False


_AUTH_REFRESH_STATE: _AuthRefreshState | None = None
_AUTH_REFRESH_STATE_LOCK = threading.Lock()


def _auth_refresh_state(manager: Any) -> _AuthRefreshState | None:
    global _AUTH_REFRESH_STATE
    loop = asyncio.get_running_loop()
    with _AUTH_REFRESH_STATE_LOCK:
        state = _AUTH_REFRESH_STATE
        if state is not None and (state.loop.is_closed() or (state.manager is None and not state.lock.locked())):
            state = None
            _AUTH_REFRESH_STATE = None
        if state is None or state.manager is not manager or state.loop is not loop:
            if state is not None and state.lock.locked() and not state.loop.is_closed():
                return None
            state = _AuthRefreshState(manager=manager, loop=loop, lock=asyncio.Lock())
            _AUTH_REFRESH_STATE = state
        return state


def _refresh_account_current(manager: Any, bound_psid: str) -> bool:
    from ..client_manager import _load_verified_browser_session_cache

    info = manager.get_cookie()
    cached = _load_verified_browser_session_cache(allow_stale=True)
    return all(
        not value or value == bound_psid
        for value in (
            os.environ.get("GEMINI_PSID", ""),
            str(getattr(info, "psid", "") or ""),
            cached[0].get("__Secure-1PSID", "") if cached else "",
        )
    )


async def _refresh_verified_browser_cookies(manager: Any, client_manager: Any, bound_psid: str) -> str | None:
    """Verify and publish a browser session candidate without invalidating the old session."""
    from ..browser_session_cache import (
        _browser_session_source_matches,
        _save_verified_browser_session_cache,
    )
    from ..client_manager import (
        _configured_browser_profile,
        _load_verified_browser_session_cache,
        _verified_browser_session_cache_signature,
    )

    generation = getattr(client_manager, "_generation", None)
    previous_signature = _verified_browser_session_cache_signature()
    current_source = str(getattr(manager.get_cookie(), "source", "") or "")
    target_psid = bound_psid
    from_fresh_disk_cache = False

    def external_owner_current() -> bool:
        current = _load_verified_browser_session_cache(allow_stale=True)
        cache_psid = current[0].get("__Secure-1PSID", "") if current else ""
        return (
            getattr(client_manager, "_generation", None) == generation
            and (not os.environ.get("GEMINI_PSID", "") or os.environ.get("GEMINI_PSID", "") == bound_psid)
            and (not cache_psid or cache_psid == target_psid)
        )

    def owner_current() -> bool:
        info = manager.get_cookie()
        current_psid = str(getattr(info, "psid", "") or "")
        return (not current_psid or current_psid == bound_psid) and external_owner_current()

    cached = _load_verified_browser_session_cache()
    helper_published = False
    if (
        cached is not None
        and previous_signature is not None
        and previous_signature != getattr(client_manager, "_loaded_cache_sig", None)
    ):
        cached_cookies, cached_source = cached
        cached_psid = cached_cookies.get("__Secure-1PSID", "")
        if cached_psid == bound_psid:
            from_fresh_disk_cache = True
        elif cached_psid and _browser_session_source_matches(current_source, cached_source):
            target_psid = cached_psid
            from_fresh_disk_cache = True
        else:
            return None
        if not owner_current():
            return None
        discovery = await manager._verify_cookie_candidates([(cached_source, cached_cookies)])
    else:
        if not owner_current():
            return None
        from .browser_cookie_refresh import refresh_browser_cookies_on_demand

        refreshed = await refresh_browser_cookies_on_demand(bound_psid)
        if refreshed is not None:
            from ..cookie_types import BrowserCookieDiscovery

            discovery = BrowserCookieDiscovery(cookies=refreshed.cookies, source=refreshed.source)
            previous_signature = refreshed.signature
            helper_published = True
        else:
            discovery = await asyncio.to_thread(
                manager.discover_browser_cookies,
                expected_psid=bound_psid,
                **_configured_browser_profile(),
            )
    cookies = discovery.cookies
    if not cookies or cookies.get("__Secure-1PSID") != target_psid or not owner_current():
        return None
    source = discovery.source or "browser_refresh"

    def publish_current() -> bool:
        return owner_current() and _verified_browser_session_cache_signature() == previous_signature

    if helper_published and not publish_current():
        return None
    if not helper_published and not _save_verified_browser_session_cache(cookies, source, guard=publish_current):
        return None
    published = _load_verified_browser_session_cache()
    if published != (cookies, source) or not owner_current():
        return None
    previous_psid = os.environ.get("GEMINI_PSID")
    previous_psid_present = "GEMINI_PSID" in os.environ
    previous_psidts = os.environ.get("GEMINI_PSIDTS")
    previous_psidts_present = "GEMINI_PSIDTS" in os.environ
    if not manager.update_cookie(
        target_psid,
        cookies.get("__Secure-1PSIDTS", ""),
        source=source,
        extra_cookies=cookies,
        notify=False,
        expected_psid=bound_psid,
        guard=external_owner_current,
    ):
        return None
    if not from_fresh_disk_cache and not owner_current():
        return None
    os.environ["GEMINI_PSID"] = target_psid
    if cookies.get("__Secure-1PSIDTS"):
        os.environ["GEMINI_PSIDTS"] = cookies["__Secure-1PSIDTS"]
    else:
        os.environ.pop("GEMINI_PSIDTS", None)
    if not from_fresh_disk_cache and not owner_current():
        if not previous_psid_present or previous_psid is None:
            os.environ.pop("GEMINI_PSID", None)
        else:
            os.environ["GEMINI_PSID"] = previous_psid
        if not previous_psidts_present or previous_psidts is None:
            os.environ.pop("GEMINI_PSIDTS", None)
        else:
            os.environ["GEMINI_PSIDTS"] = previous_psidts
        return None
    return target_psid


async def try_auto_refresh_auth(error: BaseException) -> bool:
    """Refresh verified same-account credentials before retiring only the transport."""
    from ..browser_session_cache import _browser_session_source_matches
    from ..client_manager import (
        COOKIE_MANAGER_AVAILABLE,
        ClientAuthenticationRequired,
        _load_verified_browser_session_cache,
        _verified_browser_session_cache_signature,
        browser_cookie_auto_load_enabled,
        get_cookie_manager,
    )
    from ..client_wrapper import _client_manager, initialize_client
    from ..domain.results import DomainErrorCode, classify_exception

    if not browser_cookie_auto_load_enabled() or not COOKIE_MANAGER_AVAILABLE:
        return False
    classified = classify_exception(error)
    if classified.error is None or classified.error.code not in {
        DomainErrorCode.AUTH_EXPIRED,
        DomainErrorCode.AUTH_REQUIRED,
    }:
        return False
    check_retry = getattr(_client_manager, "_check_auth_retry", None)
    try:
        if callable(check_retry):
            check_retry()
        manager = get_cookie_manager()
        info = manager.get_cookie()
        source = str(getattr(info, "source", "") or "")
        bound_psid = os.environ.get("GEMINI_PSID") or str(getattr(info, "psid", "") or "")
        if not bound_psid or not source.startswith(("browser_", "browser_worker")):
            return False
        state = _auth_refresh_state(_client_manager)
        if state is None:
            return False

        def refresh_inputs() -> tuple[str, str | None, int | None]:
            generation = getattr(_client_manager, "_generation", None)
            return (
                hashlib.sha256(json.dumps([bound_psid, os.environ.get("GEMINI_PSIDTS", "")]).encode()).hexdigest(),
                _verified_browser_session_cache_signature(),
                generation if isinstance(generation, int) else None,
            )

        waited = state.lock.locked()
        async with state.lock:
            cached_for_lock = _load_verified_browser_session_cache()
            fresh_rotated_disk = (
                cached_for_lock is not None
                and cached_for_lock[0].get("__Secure-1PSID", "") not in ("", bound_psid)
                and _browser_session_source_matches(source, cached_for_lock[1])
            )
            if not fresh_rotated_disk and not _refresh_account_current(manager, bound_psid):
                return False
            inputs = refresh_inputs()
            if waited and state.recovered and state.completed_inputs == inputs and time.monotonic() < state.retry_at:
                return True
            if state.inputs == inputs and time.monotonic() < state.retry_at:
                return state.recovered
            if callable(check_retry):
                check_retry()
            recovered = False
            try:
                active_psid = await _refresh_verified_browser_cookies(manager, _client_manager, bound_psid)
                if active_psid:
                    await _client_manager.reset_async()
                    if _refresh_account_current(manager, active_psid):
                        await initialize_client()
                        recovered = _refresh_account_current(manager, active_psid)
            finally:
                state.inputs = inputs
                state.completed_inputs = refresh_inputs() if recovered else None
                state.retry_at = time.monotonic() + 30.0
                state.recovered = recovered
            return recovered
    except ClientAuthenticationRequired:
        return False
    except Exception as refresh_error:
        logger.debug("Silent cookie refresh did not recover auth error_type=%s", type(refresh_error).__name__)
        return False
