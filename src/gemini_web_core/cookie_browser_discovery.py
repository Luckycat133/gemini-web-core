"""Browser profile, SQLite, and cookie-jar discovery helpers."""

from __future__ import annotations

import errno
import inspect
import logging
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .cookie_browser_paths import (
    MAX_COOKIE_FILE_BYTES as MAX_COOKIE_FILE_BYTES,
    browser_base_paths as browser_base_paths,
    chrome_base_path as chrome_base_path,
    chrome_selected_profile_directory as chrome_selected_profile_directory,
    has_symlink_ancestor as has_symlink_ancestor,
    read_cookie_jar as read_cookie_jar,
    read_firefox_profile_cookies as read_firefox_profile_cookies,
    read_regular_file_bounded as read_regular_file_bounded,
    select_named_cookie_candidate as select_named_cookie_candidate,
)
from .cookie_types import (
    BrowserCookieDiscovery,
    _BrowserCookieAccessTimeout,
    _SUPPORTED_BROWSERS,
    _bounded_macos_keychain_reader,
    _browser_cookie_timeout_seconds,
)

logger = logging.getLogger(__name__)


def browser_cookie_candidates(
    browser_cookie3: Any,
    browser: str,
    cookie_function: Callable[..., Any],
    cookie_names: set[str],
    require_psid: bool = True,
    reasons: set[str] | None = None,
    *,
    chrome_base_path_fn: Callable[[], Optional[Path]] = chrome_base_path,
    browser_base_paths_fn: Callable[[str], list[Path]] = browser_base_paths,
    selected_profile_fn: Callable[[], str] = chrome_selected_profile_directory,
    read_jar_fn: Callable[[Any, set[str]], Dict[str, str]] = read_cookie_jar,
    firefox_reader_fn: Callable[[Path, set[str]], Dict[str, str]] = read_firefox_profile_cookies,
) -> list[tuple[str, Dict[str, str]]]:
    """Enumerate candidate cookie jars across browser profiles."""
    if browser == "chrome":
        base = chrome_base_path_fn()
        bases = [base] if base else []
    else:
        bases = browser_base_paths_fn(browser)

    if not bases:
        return []

    candidates: list[tuple[str, Dict[str, str]]] = []
    seen_profiles: set[str] = set()
    reasons = reasons if reasons is not None else set()

    for base in bases:
        try:
            base.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except PermissionError:
            reasons.add("BROWSER_COOKIE_ACCESS_DENIED")
            continue

        if browser != "chrome-beta":
            try:
                cookies = read_jar_fn(cookie_function(domain_name="google.com"), cookie_names)
                if cookies.get("__Secure-1PSID") and "auto" not in seen_profiles:
                    seen_profiles.add("auto")
                    candidates.append(("auto", cookies))
            except PermissionError:
                reasons.add("BROWSER_COOKIE_ACCESS_DENIED")
            except Exception as e:
                logger.debug("跳过 %s 自动 Cookie error_type=%s", browser, type(e).__name__)

        if browser in ("chrome", "chrome-beta", "edge", "brave", "opera"):
            try:
                named_profiles = sorted(path for path in base.iterdir() if path.name.startswith("Profile "))
            except PermissionError:
                reasons.add("BROWSER_COOKIE_ACCESS_DENIED")
                named_profiles = []
            for profile_dir in (base / "Default", *named_profiles):
                profile_name = profile_dir.name
                if profile_name in seen_profiles:
                    continue
                for path in (profile_dir / "Network/Cookies", profile_dir / "Cookies"):
                    try:
                        if path.is_symlink():
                            continue
                        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                        try:
                            os.read(fd, 0)
                        finally:
                            os.close(fd)
                        profile_cookies = read_jar_fn(
                            (browser_cookie3.chrome if browser in {"chrome", "chrome-beta"} else cookie_function)(
                                cookie_file=str(path),
                                domain_name="google.com",
                            ),
                            cookie_names,
                        )
                    except (FileNotFoundError, NotADirectoryError):
                        continue
                    except PermissionError:
                        logger.warning(
                            "Browser Cookie file access denied browser=%s profile=%s",
                            browser,
                            profile_name,
                        )
                        reasons.add("BROWSER_COOKIE_ACCESS_DENIED")
                        continue
                    except OSError as e:
                        if e.errno in {errno.EACCES, errno.EPERM}:
                            logger.warning(
                                "Browser Cookie file access denied browser=%s profile=%s",
                                browser,
                                profile_name,
                            )
                            reasons.add("BROWSER_COOKIE_ACCESS_DENIED")
                            continue
                        logger.debug("Skipping %s profile Cookie error_type=%s", browser, type(e).__name__)
                        continue
                    except Exception as e:
                        logger.debug("Skipping %s profile Cookie error_type=%s", browser, type(e).__name__)
                        continue
                    if profile_cookies.get("__Secure-1PSID") or not require_psid:
                        seen_profiles.add(profile_name)
                        candidates.append((profile_name, profile_cookies))
                        break

        elif browser == "firefox":
            for profile_dir in sorted(base.glob("*")):
                if not profile_dir.is_dir():
                    continue
                profile_name = profile_dir.name
                if profile_name in seen_profiles:
                    continue
                cookie_db = profile_dir / "cookies.sqlite"
                if not cookie_db.exists():
                    continue
                try:
                    profile_cookies = firefox_reader_fn(cookie_db, cookie_names)
                except Exception as e:
                    logger.debug("跳过 Firefox profile %s Cookie error_type=%s", profile_name, type(e).__name__)
                    continue
                if profile_cookies.get("__Secure-1PSID") or not require_psid:
                    seen_profiles.add(profile_name)
                    candidates.append((profile_name, profile_cookies))

    if not candidates:
        return []
    if browser == "chrome":
        selected = selected_profile_fn()
        if selected:
            candidates.sort(key=lambda candidate: candidate[0] != selected)
    return candidates


def read_browser_candidates(
    browser: str,
    timeout_seconds: float | None,
    reasons: set[str] | None = None,
    *,
    require_psid: bool = True,
    cookie_names: set[str],
    candidates_fn: Callable[..., list[tuple[str, Dict[str, str]]]] = browser_cookie_candidates,
    read_jar_fn: Callable[[Any, set[str]], Dict[str, str]] = read_cookie_jar,
) -> list[tuple[str, dict[str, str]]]:
    """Read candidate cookies for a browser under bounded Keychain access."""
    import browser_cookie3

    if browser == "safari" and sys.platform != "darwin":
        return []
    reader = getattr(browser_cookie3, "chrome" if browser == "chrome-beta" else browser, None)
    if not callable(reader):
        return []
    reasons = reasons if reasons is not None else set()
    with _bounded_macos_keychain_reader(browser_cookie3, _browser_cookie_timeout_seconds(timeout_seconds)):
        candidates = candidates_fn(
            browser_cookie3,
            browser,
            reader,
            cookie_names,
            require_psid=require_psid,
            reasons=reasons,
        )
        if not candidates and browser != "chrome-beta" and "BROWSER_COOKIE_ACCESS_DENIED" not in reasons:
            try:
                cookies = read_jar_fn(reader(domain_name="google.com"), cookie_names)
            except PermissionError:
                reasons.add("BROWSER_COOKIE_ACCESS_DENIED")
                cookies = {}
            except OSError as error:
                if error.errno in {errno.EACCES, errno.EPERM}:
                    reasons.add("BROWSER_COOKIE_ACCESS_DENIED")
                else:
                    logger.debug(
                        "Browser Cookie fallback read failed browser=%s error_type=%s", browser, type(error).__name__
                    )
                cookies = {}
            except Exception as error:
                logger.debug(
                    "Browser Cookie fallback read failed browser=%s error_type=%s", browser, type(error).__name__
                )
                cookies = {}
            if cookies and (not require_psid or cookies.get("__Secure-1PSID")):
                candidates = [("auto", cookies)]
    return candidates


def discover_browser_cookies(
    browser: str = "chrome",
    profile: str = "",
    *,
    expected_psid: str | None = None,
    timeout_seconds: float | None = None,
    cookie_names: set[str],
    read_candidates_fn: Callable[..., list[tuple[str, dict[str, str]]]] = read_browser_candidates,
    validate_candidates_fn: Callable[[list[tuple[str, dict[str, str]]]], BrowserCookieDiscovery],
) -> BrowserCookieDiscovery:
    """Find a locally readable browser Cookie that authenticates to Gemini."""
    try:
        import browser_cookie3  # noqa: F401 - distinguishes unavailable browser support
    except ImportError:
        return BrowserCookieDiscovery(reason="BROWSER_COOKIE_DEPENDENCY_MISSING")

    if browser not in _SUPPORTED_BROWSERS:
        return BrowserCookieDiscovery(reason="BROWSER_COOKIE_NOT_FOUND")
    if browser == "safari" and sys.platform != "darwin":
        return BrowserCookieDiscovery(reason="BROWSER_COOKIE_NOT_FOUND")
    if profile:
        attempt_browsers = [browser]
    else:
        fallback_browsers = [
            name for name in _SUPPORTED_BROWSERS if name != browser and (name != "safari" or sys.platform == "darwin")
        ]
        attempt_browsers = [browser, *fallback_browsers]
    accepts_cookie_names = False
    try:
        params = inspect.signature(read_candidates_fn).parameters.values()
        accepts_cookie_names = any(p.name == "cookie_names" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
    except (TypeError, ValueError):
        accepts_cookie_names = True
    reasons: set[str] = set()
    for attempt_browser in attempt_browsers:
        browser_reasons: set[str] = set()
        try:
            if accepts_cookie_names:
                candidates = read_candidates_fn(
                    attempt_browser,
                    timeout_seconds,
                    browser_reasons,
                    cookie_names=cookie_names,
                )
            else:
                candidates = read_candidates_fn(
                    attempt_browser,
                    timeout_seconds,
                    browser_reasons,
                )
        except _BrowserCookieAccessTimeout:
            reasons.add("BROWSER_COOKIE_ACCESS_TIMEOUT")
            break
        except PermissionError:
            reasons.add("BROWSER_COOKIE_ACCESS_DENIED")
            continue
        except Exception as error:
            logger.debug("Browser Cookie read failed browser=%s error_type=%s", attempt_browser, type(error).__name__)
            continue
        finally:
            reasons.update(browser_reasons)

        if profile:
            normalized_profile = profile.strip().casefold()
            candidates = [
                (name, jar)
                for name, jar in candidates
                if jar.get("__Secure-1PSID") and name.casefold() == normalized_profile
            ]
        else:
            candidates = [(name, jar) for name, jar in candidates if jar.get("__Secure-1PSID")]
        if expected_psid is not None:
            matching = [(name, jar) for name, jar in candidates if jar["__Secure-1PSID"] == expected_psid]
            if candidates and not matching:
                reasons.add("BROWSER_COOKIE_ACCOUNT_MISMATCH")
            candidates = matching
        if not candidates:
            continue

        named_jars = [jar for name, jar in candidates if name != "auto"]
        sources = [
            (f"browser_{attempt_browser}" + (f":{name}" if name != "auto" else ""), jar)
            for name, jar in candidates
            if name != "auto" or not any(jar == existing for existing in named_jars)
        ]
        if expected_psid is not None and not profile:
            non_auto = [(source_name, jar) for source_name, jar in sources if not source_name.endswith(":auto")]
            if non_auto:
                sources = non_auto
        if not sources:
            continue
        result = validate_candidates_fn(sources)
        if result.reason == "BROWSER_COOKIE_RATE_LIMITED":
            return result
        if result.cookies:
            if not result.source:
                result = BrowserCookieDiscovery(cookies=result.cookies, source=sources[0][0])
            return result
        if result.reason:
            reasons.add(result.reason)

    for reason in (
        "BROWSER_COOKIE_ACCESS_TIMEOUT",
        "BROWSER_COOKIE_ACCESS_DENIED",
        "BROWSER_COOKIE_AUTH_UNVERIFIED",
        "BROWSER_COOKIE_AUTH_REJECTED",
        "BROWSER_COOKIE_ACCOUNT_MISMATCH",
    ):
        if reason in reasons:
            return BrowserCookieDiscovery(reason=reason)
    return BrowserCookieDiscovery(reason="BROWSER_COOKIE_NOT_FOUND")
