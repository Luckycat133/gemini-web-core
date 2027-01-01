"""
CookieManager browser discovery, validation, and file I/O mixin.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional, cast
from urllib.parse import urlsplit

from .cookie_types import (
    BrowserCookieDiscovery,
    _BrowserCookieAccessTimeout,
    _GOOGLE_ACCOUNTS_HOST,
    _SUPPORTED_BROWSERS,
    gemini_cookie_jar,
)
from .infrastructure.secure_fs import (
    ensure_private_dir as _ensure_private_dir,
    read_bounded_regular_bytes as _read_bounded_regular_bytes,
    reject_symlink as _reject_symlink,
    write_atomic_private_bytes as _write_atomic_private_bytes,
)
from .sdk_auth_logging import suppress_sdk_auth_logs

from .cookie_browser_discovery import (
    browser_base_paths as _discovery_browser_base_paths,
    browser_cookie_candidates as _discovery_browser_cookie_candidates,
    chrome_base_path as _discovery_chrome_base_path,
    chrome_selected_profile_directory as _discovery_chrome_selected_profile_directory,
    discover_browser_cookies as _discovery_discover_browser_cookies,
    has_symlink_ancestor as _has_symlink_ancestor,
    read_browser_candidates as _discovery_read_browser_candidates,
    read_cookie_jar as _discovery_read_cookie_jar,
    read_firefox_profile_cookies as _discovery_read_firefox_profile_cookies,
    read_regular_file_bounded as _read_regular_file_bounded,
    select_named_cookie_candidate as _discovery_select_named_cookie_candidate,
)


logger = logging.getLogger(__name__)


def _cm_mod():
    mod = sys.modules.get("gemini_web_core.cookie_manager")
    if mod is not None:
        return mod
    from . import cookie_manager as _mod

    return _mod


class CookieManagerOpsMixin:
    """Browser cookie discovery, candidate validation, and file I/O operations."""

    @staticmethod
    def _browser_cookie_access_error_row(browser: str, exc: Exception) -> dict[str, Any]:
        if isinstance(exc, _BrowserCookieAccessTimeout):
            return {
                "browser": browser,
                "error": "Browser cookie access timed out while waiting for macOS Keychain.",
                "error_code": "BROWSER_COOKIE_ACCESS_TIMEOUT",
            }
        if isinstance(exc, PermissionError):
            return {
                "browser": browser,
                "error": "Browser cookie access denied.",
                "error_code": "BROWSER_COOKIE_ACCESS_DENIED",
            }
        logger.debug(
            "Failed to read browser cookie profiles browser=%s error_type=%s",
            browser,
            type(exc).__name__,
        )
        return {
            "browser": browser,
            "error": "Failed to read browser cookie profiles.",
            "error_code": "BROWSER_COOKIE_ACCESS_FAILED",
            "error_type": type(exc).__name__,
        }

    @staticmethod
    def list_browser_cookie_profiles(
        browser: str = "chrome",
        validate: bool = False,
        timeout_seconds: Optional[float] = None,
    ) -> list[dict[str, Any]]:
        if browser not in _SUPPORTED_BROWSERS:
            return [
                {
                    "browser": browser,
                    "error": f"Unsupported browser: {browser}",
                    "error_code": "BROWSER_COOKIE_NOT_FOUND",
                }
            ]
        reasons: set[str] = set()
        try:
            candidates = _cm_mod().CookieManager._read_browser_candidates(
                browser,
                timeout_seconds,
                reasons,
                require_psid=False,
            )
        except (Exception, _BrowserCookieAccessTimeout) as exc:
            return [_cm_mod().CookieManager._browser_cookie_access_error_row(browser, cast(Exception, exc))]

        selected_profile = _cm_mod().CookieManager._chrome_selected_profile_directory() if browser == "chrome" else ""
        profiles: list[dict[str, Any]] = []
        if candidates:
            for profile_name, cookies in candidates:
                profiles.append(
                    {
                        "browser": browser,
                        "profile": profile_name,
                        "selected": bool(selected_profile and profile_name == selected_profile),
                        "has_psid": bool(cookies.get("__Secure-1PSID")),
                        "has_psidts": bool(cookies.get("__Secure-1PSIDTS")),
                        "cookie_count": len(cookies),
                    }
                )
        else:
            try:
                import browser_cookie3

                reader = getattr(browser_cookie3, "chrome" if browser == "chrome-beta" else browser, None)
                if callable(reader):
                    jar = reader(domain_name="google.com")
                    cookies = _cm_mod().CookieManager._read_cookie_jar(
                        jar, _cm_mod().CookieManager._google_cookie_names()
                    )
                    profiles.append(
                        {
                            "browser": browser,
                            "profile": "auto",
                            "selected": False,
                            "has_psid": bool(cookies.get("__Secure-1PSID")),
                            "has_psidts": bool(cookies.get("__Secure-1PSIDTS")),
                            "cookie_count": len(cookies),
                        }
                    )
            except PermissionError:
                return [_cm_mod().CookieManager._browser_cookie_access_error_row(browser, PermissionError())]
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EPERM}:
                    return [_cm_mod().CookieManager._browser_cookie_access_error_row(browser, PermissionError())]
                return [_cm_mod().CookieManager._browser_cookie_access_error_row(browser, exc)]
            except Exception as exc:
                return [_cm_mod().CookieManager._browser_cookie_access_error_row(browser, exc)]

        if not profiles and "BROWSER_COOKIE_ACCESS_DENIED" in reasons:
            return [
                {
                    "browser": browser,
                    "error": "Browser cookie access denied.",
                    "error_code": "BROWSER_COOKIE_ACCESS_DENIED",
                }
            ]

        if validate and candidates:
            validation_rows = _cm_mod().CookieManager._validate_cookie_candidate_profiles(candidates)
            by_profile = {
                str(row.get("profile")): row
                for row in validation_rows
                if isinstance(row, dict) and row.get("profile") is not None
            }
            for entry in profiles:
                row = by_profile.get(str(entry.get("profile")))
                if row:
                    for key, value in row.items():
                        if key != "profile":
                            entry[key] = value
            if len(profiles) == 1 and "profile" not in profiles[0]:
                profiles[0]["profile"] = candidates[0][0]

        return profiles

    @staticmethod
    def get_cookies_from_browser(
        browser: str = "chrome",
        profile: str = "",
        timeout_seconds: Optional[float] = None,
    ) -> Dict[str, str]:
        """Compatibility adapter. A named profile is a local extraction only."""
        if not profile:
            discovery = _cm_mod().CookieManager.discover_browser_cookies(browser, timeout_seconds=timeout_seconds)
            if discovery.cookies:
                return discovery.cookies
            try:
                candidates = _cm_mod().CookieManager._read_browser_candidates(browser, timeout_seconds)
            except (Exception, _BrowserCookieAccessTimeout) as exc:
                logger.warning(
                    "Failed to read browser cookie candidates browser=%s profile=%s error_type=%s",
                    browser,
                    profile,
                    type(exc).__name__,
                )
                return {}
            for _name, jar in candidates:
                if jar.get("__Secure-1PSID"):
                    return jar
            return {}
        try:
            candidates = _cm_mod().CookieManager._read_browser_candidates(browser, timeout_seconds)
        except (Exception, _BrowserCookieAccessTimeout) as exc:
            logger.warning(
                "Failed to read browser cookie candidates browser=%s profile=%s error_type=%s",
                browser,
                profile,
                type(exc).__name__,
            )
            return {}
        return _cm_mod().CookieManager._select_named_cookie_candidate(candidates, profile)

    @staticmethod
    def discover_browser_cookies(
        browser: str = "chrome",
        profile: str = "",
        *,
        expected_psid: str | None = None,
        timeout_seconds: float | None = None,
    ) -> BrowserCookieDiscovery:
        return _discovery_discover_browser_cookies(
            browser,
            profile,
            expected_psid=expected_psid,
            timeout_seconds=timeout_seconds,
            cookie_names=_cm_mod().CookieManager._google_cookie_names(),
            read_candidates_fn=_cm_mod().CookieManager._read_browser_candidates,
            validate_candidates_fn=_cm_mod().CookieManager._validate_browser_candidates,
        )

    @staticmethod
    def _read_browser_candidates(
        browser: str,
        timeout_seconds: float | None,
        reasons: set[str] | None = None,
        *,
        require_psid: bool = True,
        cookie_names: set[str] | None = None,
    ) -> list[tuple[str, dict[str, str]]]:
        read_fn = getattr(_cm_mod(), "_discovery_read_browser_candidates", _discovery_read_browser_candidates)
        return read_fn(
            browser,
            timeout_seconds,
            reasons,
            require_psid=require_psid,
            cookie_names=cookie_names if cookie_names is not None else _cm_mod().CookieManager._google_cookie_names(),
            candidates_fn=_cm_mod().CookieManager._browser_cookie_candidates,
            read_jar_fn=_cm_mod().CookieManager._read_cookie_jar,
        )

    @staticmethod
    def _read_cookie_jar(cookie_jar, cookie_names: set[str]) -> Dict[str, str]:
        return _discovery_read_cookie_jar(cookie_jar, cookie_names)

    @staticmethod
    def _chrome_base_path() -> Optional[Path]:
        return _discovery_chrome_base_path()

    @staticmethod
    def _browser_base_paths(browser: str) -> list[Path]:
        return _discovery_browser_base_paths(browser)

    @staticmethod
    def _browser_cookie_candidates(
        browser_cookie3,
        browser: str,
        cookie_function,
        cookie_names: set[str],
        require_psid: bool = True,
        reasons: set[str] | None = None,
    ) -> list[tuple[str, Dict[str, str]]]:
        return _discovery_browser_cookie_candidates(
            browser_cookie3,
            browser,
            cookie_function,
            cookie_names,
            require_psid=require_psid,
            reasons=reasons,
            chrome_base_path_fn=_cm_mod().CookieManager._chrome_base_path,
            browser_base_paths_fn=_cm_mod().CookieManager._browser_base_paths,
            selected_profile_fn=_cm_mod().CookieManager._chrome_selected_profile_directory,
            read_jar_fn=_cm_mod().CookieManager._read_cookie_jar,
            firefox_reader_fn=_discovery_read_firefox_profile_cookies,
        )

    @staticmethod
    def write_cookies_file(path: Path | str, payload: Dict[str, Any]) -> Path:
        """Atomically persist cookie data with 0o700 dir and 0o600 file permissions."""
        target = Path(path).expanduser()
        if _reject_symlink(target):
            raise OSError(f"Refusing symlink target: {target.name}")
        parent = target.parent
        if _has_symlink_ancestor(parent):
            raise OSError(f"Refusing symlink ancestor directory: {parent.name}")
        if not _ensure_private_dir(parent, mode=0o700):
            raise OSError(f"Unable to prepare private directory: {parent.name}")
        if _reject_symlink(parent):
            raise OSError(f"Refusing symlink parent directory: {parent.name}")
        serialized = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        if not _write_atomic_private_bytes(target, serialized, mode=stat.S_IRUSR | stat.S_IWUSR):
            raise OSError(f"Failed to atomically write cookies file: {target.name}")
        return target

    @staticmethod
    def load_cookies_file(path: Path | str) -> Dict[str, Any]:
        """Load cookie data from a regular file, rejecting symlinks."""
        target = Path(path).expanduser()
        raw = _read_bounded_regular_bytes(target, max_bytes=1024 * 1024)
        if raw is None:
            raise OSError(f"Unable to safely read cookies file: {target.name}")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Invalid cookie payload")
        return data

    @staticmethod
    def _chrome_selected_profile_directory() -> str:
        return _discovery_chrome_selected_profile_directory(
            base_path_fn=_cm_mod().CookieManager._chrome_base_path,
            read_file_fn=_read_regular_file_bounded,
        )

    @staticmethod
    def _validate_browser_candidates(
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

    @staticmethod
    def _select_named_cookie_candidate(candidates: list[tuple[str, Dict[str, str]]], profile: str) -> Dict[str, str]:
        return _discovery_select_named_cookie_candidate(candidates, profile)

    @staticmethod
    def _validate_cookie_candidate_profiles(candidates: list[tuple[str, Dict[str, str]]]) -> list[dict[str, object]]:
        result: dict[str, list[dict[str, object]]] = {}

        def validate_worker() -> None:
            result["profiles"] = asyncio.run(
                _cm_mod().CookieManager._validate_cookie_candidate_profiles_async(candidates)
            )

        thread = threading.Thread(target=validate_worker, daemon=True)
        thread.start()
        thread.join(timeout=45)
        return result.get("profiles", [])

    @staticmethod
    async def _validate_cookie_candidates_async(candidates: list[tuple[str, Dict[str, str]]]) -> Dict[str, str]:
        return (await _cm_mod().CookieManager._verify_cookie_candidates(candidates)).cookies

    @staticmethod
    def _make_browser_cookie_probe_client(cookies: dict[str, str]) -> Any:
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

    @staticmethod
    async def _verify_cookie_candidates(candidates: list[tuple[str, dict[str, str]]]) -> BrowserCookieDiscovery:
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

    @staticmethod
    async def _validate_cookie_candidate_profiles_async(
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
                    info["scheduled_registry_count"] = await _cm_mod().CookieManager._probe_scheduled_registry_count(
                        client
                    )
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
