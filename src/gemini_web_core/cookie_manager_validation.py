"""Browser cookie candidate probe and verification helpers for CookieManager."""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from typing import Any, Dict
from urllib.parse import urlsplit

from .cookie_types import (
    BrowserCookieDiscovery,
    _BrowserCookieAccessTimeout,
    _GOOGLE_ACCOUNTS_HOST,
    gemini_cookie_jar,
)
from .sdk_auth_logging import suppress_sdk_auth_logs

logger = logging.getLogger(__name__)


def _cm_mod() -> Any:
    mod = sys.modules.get("gemini_web_core.cookie_manager")
    if mod is not None:
        return mod
    from . import cookie_manager as _mod

    return _mod


def validate_browser_candidates(
    candidates: list[tuple[str, dict[str, str]]],
) -> BrowserCookieDiscovery:
    verify_fn = _cm_mod().CookieManager._verify_cookie_candidates
    result = BrowserCookieDiscovery(reason="BROWSER_COOKIE_AUTH_UNVERIFIED")

    def validate_worker() -> None:
        nonlocal result
        try:
            outcome = verify_fn(candidates)
            if isinstance(outcome, BrowserCookieDiscovery):
                result = outcome
                return
            if asyncio.iscoroutine(outcome):
                result = asyncio.run(asyncio.wait_for(outcome, 40))
        except (Exception, _BrowserCookieAccessTimeout) as error:
            logger.debug("Browser Cookie verification unavailable error_type=%s", type(error).__name__)

    thread = threading.Thread(target=validate_worker, daemon=True)
    thread.start()
    thread.join(timeout=45)
    if thread.is_alive():
        logger.warning("Browser Cookie verification timed out after 45s")
        return BrowserCookieDiscovery(reason="BROWSER_COOKIE_AUTH_TIMEOUT")
    return result


def validate_cookie_candidate_profiles(candidates: list[tuple[str, Dict[str, str]]]) -> list[dict[str, object]]:
    result: dict[str, list[dict[str, object]]] = {}

    def validate_worker() -> None:
        result["profiles"] = asyncio.run(_cm_mod().CookieManager._validate_cookie_candidate_profiles_async(candidates))

    thread = threading.Thread(target=validate_worker, daemon=True)
    thread.start()
    thread.join(timeout=45)
    return result.get("profiles", [])


async def validate_cookie_candidates_async(candidates: list[tuple[str, Dict[str, str]]]) -> Dict[str, str]:
    return (await _cm_mod().CookieManager._verify_cookie_candidates(candidates)).cookies


def make_browser_cookie_probe_client(cookies: dict[str, str]) -> Any:
    from gemini_webapi import GeminiClient
    from gemini_webapi.constants import AccountStatus, Endpoint
    from gemini_webapi.utils.get_access_token import (
        AsyncSession,
        CurlFollow,
        CurlHttpVersion,
        _extract_payload,
        _send_request,
    )

    from .client_manager import get_configured_proxy

    class BrowserCookieProbeClient(GeminiClient):
        verified_browser_cookies: dict[str, str] | None = None

        async def init(self, *, timeout: float = 15, **_options: Any) -> None:
            # Reuse the SDK's exact-jar transport and frontend parser.
            # Its general bootstrap prefers a persistent cache and can
            # fall back to another jar. Neither verifies this candidate.
            candidate = self.cookies
            self.client = AsyncSession(
                impersonate=self.impersonate,
                proxy=self.proxy,
                allow_redirects=CurlFollow.SAFE,
                http_version=CurlHttpVersion.NONE,
                timeout=timeout,
            )
            response = await _send_request(self.client, candidate, verbose=False)
            landing = urlsplit(response.url)
            if landing.scheme != "https" or landing.hostname != urlsplit(Endpoint.INIT).hostname:
                if landing.scheme == "https" and landing.hostname == _GOOGLE_ACCOUNTS_HOST:
                    self.account_status = AccountStatus.UNAUTHENTICATED
                return
            frontend = _extract_payload(response)
            if not frontend:
                return
            self.access_token, self.build_label, self.session_id, language, _ = frontend
            if language:
                self.language = language
            self._running = True
            await self._fetch_user_status()
            # The SDK treats a missing numeric status as AVAILABLE. A
            # positive probe also needs the model catalog from that RPC.
            if getattr(self, "account_status", None) == AccountStatus.AVAILABLE and not self.list_models():
                setattr(self, "account_status", None)
            if self.account_status == AccountStatus.AVAILABLE:
                verified = _cm_mod().CookieManager._read_cookie_jar(
                    self.cookies.jar, _cm_mod().CookieManager._google_cookie_names()
                )
                if verified.get("__Secure-1PSID") != cookies.get("__Secure-1PSID"):
                    self.account_status = AccountStatus.UNAUTHENTICATED
                else:
                    self.verified_browser_cookies = verified

        async def _batch_execute(self, *args: Any, **kwargs: Any) -> Any:
            kwargs.update(current_retry=0, close_on_error=False)
            return await super()._batch_execute(*args, **kwargs)

        async def close(self, delay: float = 0) -> None:
            # Profile probes must not overwrite a persistent SDK cache.
            self._running = False
            await super().close(delay)

    client = BrowserCookieProbeClient(
        cookies.get("__Secure-1PSID"), cookies.get("__Secure-1PSIDTS", ""), proxy=get_configured_proxy()
    )
    client.cookies = gemini_cookie_jar(cookies)
    client.account_status = None  # The SDK starts with a synthetic AVAILABLE default.
    return client


async def verify_cookie_candidates(candidates: list[tuple[str, dict[str, str]]]) -> BrowserCookieDiscovery:
    from gemini_webapi.exceptions import AuthError

    from .domain.results import DomainErrorCode, classify_exception

    reasons: set[str] = set()
    time_mod = getattr(_cm_mod(), "time", time)
    for source, cookies in candidates:
        deadline = time_mod.monotonic() + 30
        for attempt in range(2):
            remaining = deadline - time_mod.monotonic()
            if remaining <= 0:
                reasons.add("BROWSER_COOKIE_AUTH_UNVERIFIED")
                break
            client = None
            retry_network_probe = False
            try:
                client = _cm_mod().CookieManager._make_browser_cookie_probe_client(cookies)
                suppress_sdk_auth_logs()
                await asyncio.wait_for(
                    client.init(
                        timeout=remaining,
                        auto_close=False,
                        auto_refresh=False,
                        verbose=False,
                    ),
                    remaining,
                )
                reason = _cm_mod().CookieManager._browser_auth_reason(client)
                if not reason:
                    verified = getattr(client, "verified_browser_cookies", None) or cookies
                    return BrowserCookieDiscovery(cookies=verified, source=source)
                reasons.add(reason)
            except Exception as e:
                classified = classify_exception(e)
                if classified.error_code == DomainErrorCode.RATE_LIMITED.value:
                    return BrowserCookieDiscovery(reason="BROWSER_COOKIE_RATE_LIMITED")
                reasons.add(
                    "BROWSER_COOKIE_AUTH_REJECTED" if isinstance(e, AuthError) else "BROWSER_COOKIE_AUTH_UNVERIFIED"
                )
                retry_network_probe = (
                    not isinstance(e, AuthError)
                    and attempt == 0
                    and classified.error_code == DomainErrorCode.NETWORK_ERROR.value
                )
            finally:
                if client is not None:
                    try:
                        await client.close()
                    except Exception as close_err:
                        logger.debug("关闭验证用 client 失败 error_type=%s", type(close_err).__name__)
            # Only a failed read-only network probe is repeated, with a fresh
            # client and whatever remains of this candidate's original budget.
            if not retry_network_probe:
                break
    reason = (
        "BROWSER_COOKIE_AUTH_REJECTED"
        if reasons == {"BROWSER_COOKIE_AUTH_REJECTED"}
        else "BROWSER_COOKIE_AUTH_UNVERIFIED"
    )
    return BrowserCookieDiscovery(reason=reason)


async def validate_cookie_candidate_profiles_async(
    candidates: list[tuple[str, Dict[str, str]]],
) -> list[dict[str, object]]:
    from .domain.results import classify_exception

    try:
        import gemini_webapi  # noqa: F401 - keep this diagnostic usable without the SDK
    except Exception as e:
        return [
            {
                "profile": profile_name,
                "validation_error": "Cookie validation is unavailable.",
                "error_type": type(e).__name__,
            }
            for profile_name, _ in candidates
        ]

    profiles: list[dict[str, object]] = []
    for profile_name, cookies in candidates:
        info: dict[str, object] = {
            "profile": profile_name,
            "account_available": False,
            "scheduled_registry_count": 0,
        }
        client = None
        try:
            client = _cm_mod().CookieManager._make_browser_cookie_probe_client(cookies)
            suppress_sdk_auth_logs()
            await asyncio.wait_for(client.init(timeout=30, auto_close=False, auto_refresh=False, verbose=False), 30)
            status = getattr(client, "account_status", None)
            info["account_status"] = str(status)
            reason = _cm_mod().CookieManager._browser_auth_reason(client)
            info["account_available"] = reason is None
            if reason:
                info["error_code"] = reason
            if info["account_available"]:
                info["scheduled_registry_count"] = await _cm_mod().CookieManager._probe_scheduled_registry_count(client)
                info["language"] = getattr(client, "language", "")
                info["build_label"] = getattr(client, "build_label", "")
        except Exception as e:
            info["validation_error"] = "Cookie validation failed."
            info["error_type"] = type(e).__name__
            if classify_exception(e).error_code == "RATE_LIMITED":
                info["error_code"] = "BROWSER_COOKIE_RATE_LIMITED"
        finally:
            if client is not None:
                try:
                    await client.close()
                except Exception as close_err:
                    logger.debug("关闭 profile 验证 client 失败 error_type=%s", type(close_err).__name__)
        profiles.append(info)
        if info.get("error_code") == "BROWSER_COOKIE_RATE_LIMITED":
            break
    return profiles
