from __future__ import annotations

import asyncio
import logging
import os
import sys
from typing import Any, Dict

from .browser_session_cache import _browser_session_source_matches, _load_verified_browser_session_cache
from .client_manager_health import _configured_browser_profile
from .client_manager_models import ClientAuthenticationRequired, ClientRateLimited

logger = logging.getLogger(__name__)


def _cm_attr(name: str, default: Any) -> Any:
    cm = sys.modules.get("gemini_web_core.client_manager")
    if cm is not None and hasattr(cm, name):
        return getattr(cm, name)
    return default


def classify_exception(error):
    class _Info:
        error_code = "AUTH_ERROR"

    return _Info()


async def discover_restore_cookies(
    lifecycle: Any,
    manager: Any,
    old_psid: str,
    current_cookie_source: str,
    disk_sig: Any,
    auth_reason: str,
) -> tuple[Dict[str, str], str, bool, bool, str, Any, tuple[Dict[str, str], str] | None]:
    cookies: Dict[str, str] = {}
    resolved_source = "browser_chrome"
    from_disk_cache = False
    rotated_from_disk_cache = False
    target_psid = old_psid
    published_payload: tuple[Dict[str, str], str] | None = None
    discovery_reason: str | None = None

    disk_cached = _cm_attr("_load_verified_browser_session_cache", _load_verified_browser_session_cache)(
        allow_stale=True
    )
    if disk_cached is not None:
        disk_cookies, disk_source = disk_cached
        disk_psid = disk_cookies.get("__Secure-1PSID", "")
        disk_psidts = disk_cookies.get("__Secure-1PSIDTS", "")
        old_psidts = os.environ.get("GEMINI_PSIDTS", "")
        if (
            disk_psid == old_psid
            and (disk_sig is None or disk_sig != lifecycle._rejected_stale_cache_sig)
            and (
                (disk_psidts and disk_psidts != old_psidts)
                or (disk_sig is not None and disk_sig != lifecycle._loaded_cache_sig)
            )
        ):
            cookies = disk_cookies
            resolved_source = disk_source
            from_disk_cache = True
            logger.info("Reloading fresher verified browser session cache from disk source=%s", resolved_source)
        elif (
            disk_psid
            and disk_psid != old_psid
            and disk_sig is not None
            and disk_sig != lifecycle._rejected_stale_cache_sig
            and disk_sig != lifecycle._loaded_cache_sig
            and _cm_attr("_browser_session_source_matches", _browser_session_source_matches)(
                current_cookie_source, disk_source
            )
        ):
            fresh_disk = _cm_attr("_load_verified_browser_session_cache", _load_verified_browser_session_cache)(
                allow_stale=False
            )
            if (
                fresh_disk is not None
                and fresh_disk[0].get("__Secure-1PSID") == disk_psid
                and _cm_attr("_browser_session_source_matches", _browser_session_source_matches)(
                    current_cookie_source, fresh_disk[1]
                )
            ):
                cookies = fresh_disk[0]
                resolved_source = fresh_disk[1]
                from_disk_cache = True
                rotated_from_disk_cache = True
                target_psid = disk_psid
                logger.info(
                    "Reloading rotated verified browser session cache from disk source=%s",
                    resolved_source,
                )
    if not from_disk_cache:
        from .services.browser_cookie_refresh import refresh_browser_cookies_on_demand

        cookie_source = str(getattr(manager.get_cookie(), "source", "") or "")
        refreshed = (
            await refresh_browser_cookies_on_demand(old_psid)
            if cookie_source.startswith(("browser_", "browser_worker"))
            else None
        )
        if refreshed is not None:
            cookies, resolved_source, disk_sig = refreshed.cookies, refreshed.source, refreshed.signature
            published_payload = (cookies, resolved_source)
            from_disk_cache = True
    if not from_disk_cache:
        try:
            discovery = await asyncio.wait_for(
                asyncio.to_thread(
                    manager.discover_browser_cookies,
                    expected_psid=old_psid,
                    **_configured_browser_profile(),
                ),
                timeout=60,
            )
        except Exception as error:
            if classify_exception(error).error_code == "RATE_LIMITED":
                raise ClientRateLimited() from None
            lifecycle.browser_auth_reason = "BROWSER_COOKIE_AUTH_UNVERIFIED"
            raise ClientAuthenticationRequired(
                auth_reason=auth_reason,
                browser_auth_reason=lifecycle.browser_auth_reason,
            ) from None
        if discovery.reason == "BROWSER_COOKIE_RATE_LIMITED":
            raise ClientRateLimited()
        cookies = discovery.cookies
        resolved_source = discovery.source or "browser_chrome"
        discovery_reason = discovery.reason
    return (
        cookies,
        resolved_source,
        from_disk_cache,
        rotated_from_disk_cache,
        target_psid,
        disk_sig,
        published_payload,
        discovery_reason,
    )
