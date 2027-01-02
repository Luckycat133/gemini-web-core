"""Browser authentication restoration helper for ClientManager."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import suppress
from typing import Any, Dict

from .browser_session_cache import (
    _browser_session_source_matches,
    _load_verified_browser_session_cache,
    _save_verified_browser_session_cache,
    _verified_browser_session_cache_path,
    _verified_browser_session_cache_signature,
    prepare_browser_cookie_cache,
)
from .client_manager_browser_auth import (
    COOKIE_MANAGER_AVAILABLE,
    _client_init_timeout_seconds,
    _cm_attr,
    get_cookie_manager,
    is_unauthenticated_init_error,
)
from .client_manager_health import (
    ClientAuthenticationRequired,
    ClientInitializationResetError,
    ClientRateLimited,
    _configured_browser_profile,
    _explicitly_unauthenticated,
    browser_cookie_auto_load_enabled,
)
from .domain.results import classify_exception
from .services.deadlines import await_before_deadline

try:
    from .cookie_types import gemini_cookie_jar
except Exception:

    def gemini_cookie_jar(cookies: Any) -> Any:  # type: ignore[misc]
        return cookies


logger = logging.getLogger(__name__)


async def discover_restore_cookies(
    lifecycle: Any,
    manager: Any,
    old_psid: str,
    current_cookie_source: str,
    disk_sig: Any,
    auth_reason: str,
) -> tuple[Dict[str, str], str, bool, bool, str, Any, tuple[Dict[str, str], str] | None, str | None]:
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
                logger.info("Reloading rotated verified browser session cache from disk source=%s", resolved_source)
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
            if _cm_attr("classify_exception", classify_exception)(error).error_code == "RATE_LIMITED":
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


async def restore_browser_authentication(
    lifecycle: Any,
    client: Any,
    generation: int,
    options: dict[str, Any],
    *,
    auth_reason: str,
    create_replacement: bool = False,
) -> Any:
    """Reinitialize an undispatched client or build a verified replacement for a live client."""
    from gemini_webapi.exceptions import AuthError

    if (
        not _cm_attr("COOKIE_MANAGER_AVAILABLE", COOKIE_MANAGER_AVAILABLE)
        or not _cm_attr("browser_cookie_auto_load_enabled", browser_cookie_auto_load_enabled)()
    ):
        reason = (
            "BROWSER_COOKIE_AUTO_LOAD_DISABLED"
            if _cm_attr("COOKIE_MANAGER_AVAILABLE", COOKIE_MANAGER_AVAILABLE)
            else "BROWSER_COOKIE_DEPENDENCY_MISSING"
        )
        raise ClientAuthenticationRequired(auth_reason=auth_reason, browser_auth_reason=reason)
    manager = _cm_attr("get_cookie_manager", get_cookie_manager)()
    old_psid = os.environ.get("GEMINI_PSID", "")
    if not old_psid:
        raise ClientAuthenticationRequired(auth_reason=auth_reason)
    disk_sig = _cm_attr("_verified_browser_session_cache_signature", _verified_browser_session_cache_signature)()
    current_cookie_source = str(getattr(manager.get_cookie(), "source", "") or "")

    def generation_current() -> bool:
        with lifecycle._lock:
            current = (
                lifecycle._generation == generation
                and lifecycle._client is client
                and os.environ.get("GEMINI_PSID", "") == old_psid
            )
        cached = _cm_attr("load_verified_browser_session_cache", _load_verified_browser_session_cache)(allow_stale=True)
        cached_psid = cached[0].get("__Secure-1PSID", "") if cached else ""
        return (
            current
            and (not cached_psid or cached_psid == target_psid)
            and (published_payload is None or cached == published_payload)
            and _cm_attr("_verified_browser_session_cache_signature", _verified_browser_session_cache_signature)()
            == disk_sig
        )

    (
        cookies,
        resolved_source,
        from_disk_cache,
        rotated_from_disk_cache,
        target_psid,
        disk_sig,
        published_payload,
        discovery_reason,
    ) = await discover_restore_cookies(
        lifecycle,
        manager,
        old_psid,
        current_cookie_source,
        disk_sig,
        auth_reason,
    )
    psid = cookies.get("__Secure-1PSID")
    if psid != target_psid or os.environ.get("GEMINI_PSID", "") != old_psid:
        lifecycle.browser_auth_reason = (
            "BROWSER_COOKIE_ACCOUNT_MISMATCH"
            if from_disk_cache
            else (discovery_reason or "BROWSER_COOKIE_ACCOUNT_MISMATCH")
        )
        if lifecycle.browser_auth_reason == "BROWSER_COOKIE_ACCESS_DENIED":
            stale_sig = lifecycle._loaded_cache_sig or disk_sig
            if stale_sig is not None:
                lifecycle._rejected_stale_cache_sig = stale_sig
            lifecycle._browser_retry_at = time.monotonic() + 10
        raise ClientAuthenticationRequired(
            auth_reason=auth_reason,
            browser_auth_reason=lifecycle.browser_auth_reason,
        )
    if not generation_current():
        raise ClientInitializationResetError("credentials changed during initialization")
    assert client is not None
    if create_replacement:
        # Never close or mutate cookies on an already-dispatched live client while
        # concurrent gateway requests hold references to it. Initialize a fresh
        # candidate and only swap self._client after verification succeeds.
        target = lifecycle._build_client(
            psid=psid,
            psidts=cookies.get("__Secure-1PSIDTS", ""),
            extra_cookies=cookies,
        )
    else:
        await client.close()
        if not generation_current():
            raise ClientInitializationResetError("credentials changed during initialization")
        client._cookies.clear()
        client.cookies = gemini_cookie_jar(cookies)
        target = client
    _cm_attr("prepare_browser_cookie_cache", prepare_browser_cookie_cache)(
        force=True, preserve_verified_session_cache=True
    )
    init_timeout = _client_init_timeout_seconds()
    try:
        await _cm_attr("await_before_deadline", await_before_deadline)(target.init(**options), timeout=init_timeout)
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning("GeminiClient.init() during auth restore timed out after %.1fs", init_timeout)
        with suppress(Exception):
            await asyncio.wait_for(target.close(), timeout=5.0)
        raise TimeoutError(f"GeminiClient.init() timed out after {init_timeout:.1f}s") from None
    except AuthError as error:
        if create_replacement:
            with suppress(Exception):
                await asyncio.wait_for(target.close(), timeout=5.0)
        if _cm_attr("classify_exception", classify_exception)(error).error_code == "RATE_LIMITED":
            raise
        if from_disk_cache and disk_sig is not None:
            lifecycle._rejected_stale_cache_sig = disk_sig
        raise ClientAuthenticationRequired(auth_reason="GEMINI_SESSION_UNVERIFIED") from None
    except Exception as error:
        if is_unauthenticated_init_error(error):
            if create_replacement:
                with suppress(Exception):
                    await asyncio.wait_for(target.close(), timeout=5.0)
            if from_disk_cache and disk_sig is not None:
                lifecycle._rejected_stale_cache_sig = disk_sig
            raise ClientAuthenticationRequired(auth_reason="GEMINI_SESSION_REJECTED") from None
        raise
    if _explicitly_unauthenticated(target):
        await target.close()
        if from_disk_cache and disk_sig is not None:
            lifecycle._rejected_stale_cache_sig = disk_sig
        raise ClientAuthenticationRequired(auth_reason="GEMINI_SESSION_REJECTED")
    if not generation_current():
        if create_replacement:
            with suppress(Exception):
                await asyncio.wait_for(target.close(), timeout=5.0)
        raise ClientInitializationResetError("credentials changed during initialization")
    if not from_disk_cache and _verified_browser_session_cache_path() is not None:
        if not _save_verified_browser_session_cache(cookies, resolved_source, guard=generation_current):
            if create_replacement:
                with suppress(Exception):
                    await asyncio.wait_for(target.close(), timeout=5.0)
            raise ClientInitializationResetError("verified credentials could not be published")
        published_payload = (cookies, resolved_source)
        disk_sig = _verified_browser_session_cache_signature()
    if not manager.update_cookie(
        psid,
        cookies.get("__Secure-1PSIDTS", ""),
        source=resolved_source,
        extra_cookies=cookies,
        notify=False,
        guard=generation_current,
    ):
        if create_replacement:
            with suppress(Exception):
                await asyncio.wait_for(target.close(), timeout=5.0)
        raise ClientInitializationResetError("client reset during initialization")
    if rotated_from_disk_cache or psid != old_psid:
        os.environ["GEMINI_PSID"] = psid
    new_psidts = cookies.get("__Secure-1PSIDTS", "")
    if new_psidts:
        os.environ["GEMINI_PSIDTS"] = new_psidts
    else:
        os.environ.pop("GEMINI_PSIDTS", None)
    with suppress(Exception):
        from .services.process_session_transport import invalidate_shell_config_cache

        invalidate_shell_config_cache()
    lifecycle._loaded_cache_sig = _verified_browser_session_cache_signature()
    lifecycle._rejected_stale_cache_sig = None
    lifecycle.browser_auth_reason = None
    return target
