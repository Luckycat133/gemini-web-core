"""
CookieManager browser discovery, validation, and file I/O mixin.
"""

from __future__ import annotations

import errno
import json
import logging
import stat
import sys
from pathlib import Path
from typing import Any, Dict, Optional, cast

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
from .cookie_manager_validation import (
    make_browser_cookie_probe_client as _make_probe_client,
    validate_browser_candidates as _validate_browser_candidates_impl,
    validate_cookie_candidate_profiles as _validate_cookie_candidate_profiles_impl,
    validate_cookie_candidate_profiles_async as _validate_cookie_candidate_profiles_async_impl,
    validate_cookie_candidates_async as _validate_cookie_candidates_async_impl,
    verify_cookie_candidates as _verify_cookie_candidates_impl,
)
from .cookie_types import (
    BrowserCookieDiscovery,
    _BrowserCookieAccessTimeout,
    _SUPPORTED_BROWSERS,
)
from .infrastructure.secure_fs import (
    ensure_private_dir as _ensure_private_dir,
    read_bounded_regular_bytes as _read_bounded_regular_bytes,
    reject_symlink as _reject_symlink,
    write_atomic_private_bytes as _write_atomic_private_bytes,
)

logger = logging.getLogger(__name__)


def _cm_mod() -> Any:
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
    def _read_cookie_jar(cookie_jar: Any, cookie_names: set[str]) -> Dict[str, str]:
        return _discovery_read_cookie_jar(cookie_jar, cookie_names)

    @staticmethod
    def _chrome_base_path() -> Optional[Path]:
        return _discovery_chrome_base_path()

    @staticmethod
    def _browser_base_paths(browser: str) -> list[Path]:
        return _discovery_browser_base_paths(browser)

    @staticmethod
    def _browser_cookie_candidates(
        browser_cookie3: Any,
        browser: str,
        cookie_function: Any,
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
        return _validate_browser_candidates_impl(candidates)

    @staticmethod
    def _select_named_cookie_candidate(candidates: list[tuple[str, Dict[str, str]]], profile: str) -> Dict[str, str]:
        return _discovery_select_named_cookie_candidate(candidates, profile)

    @staticmethod
    def _validate_cookie_candidate_profiles(candidates: list[tuple[str, Dict[str, str]]]) -> list[dict[str, object]]:
        return _validate_cookie_candidate_profiles_impl(candidates)

    @staticmethod
    async def _validate_cookie_candidates_async(candidates: list[tuple[str, Dict[str, str]]]) -> Dict[str, str]:
        return await _validate_cookie_candidates_async_impl(candidates)

    @staticmethod
    def _make_browser_cookie_probe_client(cookies: dict[str, str]) -> Any:
        return _make_probe_client(cookies)

    @staticmethod
    async def _verify_cookie_candidates(candidates: list[tuple[str, dict[str, str]]]) -> BrowserCookieDiscovery:
        return await _verify_cookie_candidates_impl(candidates)

    @staticmethod
    async def _validate_cookie_candidate_profiles_async(
        candidates: list[tuple[str, Dict[str, str]]],
    ) -> list[dict[str, object]]:
        return await _validate_cookie_candidate_profiles_async_impl(candidates)
