"""Browser cookie acquisition and auth-init helper functions for ClientManager."""

from __future__ import annotations

import logging
import math
import os
import sys
import time
from typing import Any

from .browser_session_cache import (
    _load_verified_browser_session_cache,
    _save_verified_browser_session_cache,
    _verified_browser_session_cache_signature,
    _verified_browser_session_cache_stat,
)
from .client_manager_health import _configured_browser_profile, browser_cookie_auto_load_enabled
from .client_manager_models import ClientAuthenticationRequired
from .domain.results import DomainErrorCode, classify_exception

try:
    from .cookie_manager import get_cookie_manager

    COOKIE_MANAGER_AVAILABLE = True
except Exception:
    COOKIE_MANAGER_AVAILABLE = False

    def get_cookie_manager() -> Any:  # type: ignore[misc]
        return None


logger = logging.getLogger(__name__)


def _cm_attr(name: str, default: Any) -> Any:
    cm = sys.modules.get("gemini_web_core.client_manager")
    if cm is not None and hasattr(cm, name):
        return getattr(cm, name)
    return default


def _client_init_timeout_seconds() -> float:
    raw = os.environ.get("GEMINI_CLIENT_INIT_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return 45.0
    try:
        parsed = float(raw)
    except ValueError:
        return 45.0
    if not math.isfinite(parsed):
        return 45.0
    return max(5.0, parsed)


def is_unauthenticated_init_error(error: BaseException) -> bool:
    """Return True when client.init() failed due to UNAUTHENTICATED / GPRiHf auth rejection."""
    classified = _cm_attr("classify_exception", classify_exception)(error)
    if classified.error_code == DomainErrorCode.RATE_LIMITED.value:
        return False
    if classified.error_code in {DomainErrorCode.AUTH_REQUIRED.value, DomainErrorCode.AUTH_EXPIRED.value}:
        return True
    msg = str(error).lower()
    return (
        "gprihf" in msg
        or "permission denied or unauthenticated" in msg
        or "account status: unauthenticated" in msg
        or "unauthenticated" in msg
    )


def ensure_browser_cookie_for_manager(lifecycle: Any) -> None:
    """Ensure GEMINI_PSID is populated from verified cache or browser discovery."""
    lifecycle._check_rate_limit()
    if os.environ.get("GEMINI_PSID"):
        return
    if not _cm_attr("browser_cookie_auto_load_enabled", browser_cookie_auto_load_enabled)():
        raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_AUTO_LOAD_DISABLED")
    if not _cm_attr("COOKIE_MANAGER_AVAILABLE", COOKIE_MANAGER_AVAILABLE):
        raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_DEPENDENCY_MISSING")

    sig_fn = _cm_attr("_verified_browser_session_cache_signature", _verified_browser_session_cache_signature)
    load_fn = _cm_attr("_load_verified_browser_session_cache", _load_verified_browser_session_cache)
    manager_fn = _cm_attr("get_cookie_manager", get_cookie_manager)

    with lifecycle._browser_auth_lock:
        lifecycle._check_rate_limit()
        if os.environ.get("GEMINI_PSID"):
            return
        if lifecycle.browser_auth_reason and time.monotonic() < lifecycle._browser_retry_at:
            current_sig = sig_fn()
            if (
                lifecycle.browser_auth_reason == "BROWSER_COOKIE_ACCESS_DENIED"
                and current_sig is not None
                and current_sig != lifecycle._rejected_stale_cache_sig
            ):
                lifecycle.browser_auth_reason = None
                lifecycle._browser_retry_at = 0.0
                lifecycle._rejected_stale_cache_sig = None
            else:
                raise ClientAuthenticationRequired(auth_reason=lifecycle.browser_auth_reason)
        manager = manager_fn()
        cached_sig = sig_fn()
        cached = load_fn()
        used_stale_helper_cache = False
        if cached is None and (cached_sig is None or cached_sig != lifecycle._rejected_stale_cache_sig):
            from .services.browser_cookie_refresh import _installed_on_demand_helper

            if _installed_on_demand_helper():
                cached = load_fn(allow_stale=True)
                used_stale_helper_cache = cached is not None
        if cached is not None and (cached_sig is None or cached_sig != lifecycle._rejected_stale_cache_sig):
            cached_cookies, cached_source = cached
            cached_psid = cached_cookies["__Secure-1PSID"]
            cached_psidts = cached_cookies.get("__Secure-1PSIDTS", "")
            if manager.update_cookie(
                cached_psid,
                cached_psidts,
                source=cached_source,
                extra_cookies=cached_cookies,
                notify=False,
                guard=lambda: not os.environ.get("GEMINI_PSID"),
            ):
                os.environ["GEMINI_PSID"] = cached_psid
                if cached_psidts:
                    os.environ["GEMINI_PSIDTS"] = cached_psidts
                else:
                    os.environ.pop("GEMINI_PSIDTS", None)
                lifecycle.browser_auth_reason = None
                lifecycle._loaded_cache_sig = cached_sig
                if used_stale_helper_cache:
                    logger.info(
                        "Browser cookie loaded from cached verified session (on-demand helper active) source=%s",
                        cached_source,
                    )
                else:
                    logger.info("Browser cookie loaded from verified session cache source=%s", cached_source)
                return
        try:
            discovery = manager.discover_browser_cookies(**_configured_browser_profile())
        except Exception as error:
            if _cm_attr("classify_exception", classify_exception)(error).error_code == "RATE_LIMITED":
                lifecycle._remember_rate_limit()
                raise lifecycle._rate_limit_error() from None
            raise
        if discovery.reason == "BROWSER_COOKIE_RATE_LIMITED":
            lifecycle._remember_rate_limit()
            raise lifecycle._rate_limit_error()
        psid = discovery.cookies.get("__Secure-1PSID")
        if not psid:
            if discovery.reason == "BROWSER_COOKIE_ACCESS_DENIED":
                stale_sig = sig_fn()
                if stale_sig is not None and stale_sig == lifecycle._rejected_stale_cache_sig:
                    lifecycle.browser_auth_reason = "BROWSER_COOKIE_ACCESS_DENIED"
                    lifecycle._browser_retry_at = time.monotonic() + 10
                    raise ClientAuthenticationRequired(auth_reason=lifecycle.browser_auth_reason)
                fallback = load_fn(allow_stale=True)
                if fallback is not None:
                    fallback_cookies, fallback_source = fallback
                    fallback_psid = fallback_cookies["__Secure-1PSID"]
                    fallback_psidts = fallback_cookies.get("__Secure-1PSIDTS", "")
                    if manager.update_cookie(
                        fallback_psid,
                        fallback_psidts,
                        source=fallback_source,
                        extra_cookies=fallback_cookies,
                        notify=False,
                        guard=lambda: not os.environ.get("GEMINI_PSID"),
                    ):
                        os.environ["GEMINI_PSID"] = fallback_psid
                        if fallback_psidts:
                            os.environ["GEMINI_PSIDTS"] = fallback_psidts
                        else:
                            os.environ.pop("GEMINI_PSIDTS", None)
                        lifecycle.browser_auth_reason = None
                        lifecycle._loaded_cache_sig = stale_sig
                        logger.info(
                            "Browser cookie loaded from verified session cache fallback after Chrome access denial source=%s",
                            fallback_source,
                        )
                        return
            lifecycle.browser_auth_reason = discovery.reason or "BROWSER_COOKIE_NOT_FOUND"
            lifecycle._browser_retry_at = time.monotonic() + 30
            raise ClientAuthenticationRequired(auth_reason=lifecycle.browser_auth_reason)
        lifecycle._loaded_cache_sig = None
        lifecycle._rejected_stale_cache_sig = None
        psidts = discovery.cookies.get("__Secure-1PSIDTS", "")
        resolved_source = discovery.source or "browser_chrome"
        if manager.update_cookie(
            psid,
            psidts,
            source=resolved_source,
            extra_cookies=discovery.cookies,
            notify=False,
            guard=lambda: not os.environ.get("GEMINI_PSID"),
        ):
            os.environ["GEMINI_PSID"] = psid
            if psidts:
                os.environ["GEMINI_PSIDTS"] = psidts
            else:
                os.environ.pop("GEMINI_PSIDTS", None)
            lifecycle.browser_auth_reason = None
            _save_verified_browser_session_cache(dict(discovery.cookies), resolved_source)
            lifecycle._loaded_cache_sig = _verified_browser_session_cache_signature()
            lifecycle._loaded_cache_stat = _verified_browser_session_cache_stat()
            logger.info("Browser cookie loaded from a verified Gemini session source=%s", discovery.source)
        elif not os.environ.get("GEMINI_PSID"):
            raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_AUTH_UNVERIFIED")
