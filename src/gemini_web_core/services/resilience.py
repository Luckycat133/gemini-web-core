"""Transient error auto-recovery and structured rate-limit reset guidance."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import math
import os
import time
import threading
from typing import Any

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
_RATE_LIMIT_DEFAULT_CAPACITY_WAIT_SECONDS = 600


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
            # Never start a second refresh against the process-wide credentials
            # while another event loop still owns a refresh transaction.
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
    """Verify and publish a browser session candidate without invalidating the old session.

    Returns the verified active ``__Secure-1PSID`` (which may be a rotated PSID when
    reloaded from a fresh verified same-profile disk cache) or ``None`` on failure.
    """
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
        # A newer session published by another process wins over this probe.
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
        # Restore both GEMINI_PSID and GEMINI_PSIDTS together before returning.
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
                    # reset_client_async clears active sessions and may delete their
                    # remote chats. Authentication recovery owns only this client.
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


def _format_local_iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone().isoformat(timespec="seconds")


def _parse_iso_timestamp(value: object) -> tuple[str | None, float | None]:
    if not isinstance(value, str) or not value.strip():
        return None, None
    raw = value.strip()
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        ts = parsed.timestamp()
        return parsed.astimezone().isoformat(timespec="seconds"), ts
    except ValueError:
        return raw, None


def extract_quota_reset_from_quotas(quotas: Any) -> dict[str, Any] | None:
    """Return a future account-window reset only with a known depleted balance."""
    usage = quotas.get("usage_info") if isinstance(quotas, Mapping) else None
    if not isinstance(usage, Mapping):
        return None
    now = time.time()
    for window in ("weekly", "current_5h"):
        entry = usage.get(window)
        if not isinstance(entry, Mapping):
            continue
        remaining = entry.get("remaining_credits")
        if type(remaining) is not int or remaining > 0:
            continue
        reset_at, timestamp = _parse_iso_timestamp(entry.get("reset_at"))
        if reset_at and timestamp is not None and timestamp > now:
            return {
                "quota_window": window,
                "reset_at": reset_at,
                "reset_timestamp": timestamp,
                "remaining_credits": remaining,
            }
    return None


def persist_client_quota_snapshot(client: Any, *, account_key: str | None = None) -> dict[str, Any] | None:
    """Persist observed quota reset timestamp for offline/subsequent rate-limit guidance."""
    snapshot = extract_quota_reset_from_quotas(getattr(client, "quotas", None))
    if snapshot is None:
        return None
    from ..infrastructure.account_identity import current_account_key
    from ..infrastructure.model_policy_store import ModelPolicyStore

    resolved_key = account_key or current_account_key()
    if resolved_key:
        ModelPolicyStore().record_quota_snapshot(
            resolved_key,
            quota_window=str(snapshot["quota_window"]),
            reset_at=str(snapshot["reset_at"]),
            reset_timestamp=float(snapshot["reset_timestamp"]),
            remaining_credits=snapshot.get("remaining_credits"),
        )
    return snapshot


def parse_retry_after_seconds(raw: object, *, now: float) -> int | None:
    """Parse a complete Retry-After delay without shortening the server's wait."""
    try:
        raw_value = str(raw).strip()
        if raw_value.isascii() and raw_value.isdecimal():
            seconds = int(raw_value)
        else:
            retry_at = parsedate_to_datetime(raw_value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            seconds = math.ceil(retry_at.timestamp() - now)
        if seconds > 0:
            return seconds
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return None


def _retry_after_header_seconds(error: BaseException | None, now: float) -> int | None:
    if error is None:
        return None
    headers = getattr(getattr(error, "response", None), "headers", None)
    if not isinstance(headers, Mapping):
        return None
    for key in ("Retry-After", "retry-after"):
        if key in headers:
            seconds = parse_retry_after_seconds(headers[key], now=now)
            if seconds is not None:
                return seconds
    return None


def resolve_rate_limit_reset(
    error: BaseException | None = None,
    *,
    client: Any = None,
    account_key: str | None = None,
) -> dict[str, Any]:
    """Resolve the best available quota/cooldown reset timestamp and wait duration."""
    now = time.time()
    if error is not None:
        window = getattr(error, "quota_window", None)
        delay = getattr(error, "retry_after_seconds", None)
        timestamp = getattr(error, "reset_timestamp", None)
        if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool):
            _, timestamp = _parse_iso_timestamp(getattr(error, "reset_at", None))
        header_delay = _retry_after_header_seconds(error, now)
        source = "browser_probe_cooldown" if window == "browser_probe_cooldown" else "upstream_reset"
        if header_delay is not None and (type(delay) is not int or header_delay >= delay):
            source, window, delay, timestamp = "http_retry_after", "http_retry_after", header_delay, None
        if timestamp is None and type(delay) is int and delay > 0:
            timestamp = now + delay
        if timestamp is not None and math.isfinite(timestamp) and timestamp > now:
            return {
                "retry_after_source": source,
                **({"quota_window": window} if window else {}),
                "reset_at": _format_local_iso(timestamp),
                "reset_timestamp": timestamp,
                "retry_after_seconds": max(1, math.ceil(timestamp - now)),
            }

    if client is None:
        try:
            from ..client_wrapper import get_gemini_client

            client = get_gemini_client()
        except Exception:
            pass
    quotas = getattr(client, "quotas", None)
    usage = quotas.get("usage_info") if isinstance(quotas, Mapping) else None
    snapshot = extract_quota_reset_from_quotas(quotas)
    source = "client_quota_snapshot"
    if snapshot is None:
        # A client observation for the same window supersedes a stored balance.
        try:
            from ..infrastructure.account_identity import current_account_key
            from ..infrastructure.model_policy_store import ModelPolicyStore

            resolved_key = account_key or current_account_key()
            cached = ModelPolicyStore().get_quota_snapshot(resolved_key) if resolved_key else None
            if cached:
                window = cached["quota_window"]
                current = usage.get(window) if isinstance(usage, Mapping) else None
                remaining = cached.get("remaining_credits")
                if (
                    window in {"weekly", "current_5h"}
                    and type(remaining) is int
                    and remaining <= 0
                    and cached["reset_timestamp"] > now
                    and not isinstance(current, Mapping)
                ):
                    snapshot = cached
                    source = "stored_quota_snapshot"
        except Exception:
            pass
    if snapshot is None:
        return {}
    return {
        **snapshot,
        "retry_after_source": source,
        "retry_after_seconds": max(1, math.ceil(float(snapshot["reset_timestamp"]) - now)),
    }


def format_rate_limit_guidance(
    reset_info: Mapping[str, Any] | None,
    *,
    generation_limited: bool = False,
) -> tuple[str, str]:
    """Describe the observed limit and recommend a bounded follow-up."""
    info = reset_info or {}
    source = info.get("retry_after_source")
    reset_at = info.get("reset_at")
    retry_after = info.get("retry_after_seconds")
    message = (
        "Gemini Web limited this generation request."
        if generation_limited
        else "Gemini Web temporarily limited this request."
    )
    if source == "browser_probe_cooldown":
        message = "Gemini Web session initialization is in a short local cooldown."
    if isinstance(reset_at, str) and type(retry_after) is int and retry_after > 0:
        if source in {"client_quota_snapshot", "stored_quota_snapshot"}:
            window = "weekly" if info.get("quota_window") == "weekly" else "5-hour"
            message += f" A quota snapshot showed a depleted {window} balance and a scheduled reset at {reset_at}."
            next_step = f"Check the current balance with `check-quota` or wait until {reset_at}."
        else:
            message += f" Retry after {reset_at} (in about {retry_after}s)."
            next_step = f"Wait until {reset_at}."
    else:
        message += " The cause and retry time are unconfirmed."
        minutes = _RATE_LIMIT_DEFAULT_CAPACITY_WAIT_SECONDS // 60
        next_step = (
            f"Wait about {minutes} minutes or try again during off-peak hours. "
            "Use `check-quota` (CLI: `gemini-web-cli quotas`) to verify the account balance separately."
        )
    suggested_action = (
        f"{next_step} Avoid tight-loop retries. For a pending or unverified operation, "
        "resume the original handle with `get-operation`. Otherwise, retry a confirmed failed request only once "
        "after waiting, using a host environment timer if available."
    )
    return message, suggested_action
