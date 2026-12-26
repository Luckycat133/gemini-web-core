"""Browser profile, SQLite, and cookie-jar discovery helpers."""

from __future__ import annotations

import errno
import inspect
import json
import logging
import os
import sqlite3
import stat
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .cookie_types import (
    BrowserCookieDiscovery,
    _BrowserCookieAccessTimeout,
    _GEMINI_HOST,
    _GEMINI_SECURE_SESSION_COOKIE,
    _GEMINI_SESSION_COOKIE,
    _GOOGLE_ACCOUNTS_COOKIE,
    _GOOGLE_ACCOUNTS_HOST,
    _GOOGLE_CHALLENGE_COOKIE,
    _SUPPORTED_BROWSERS,
    _bounded_macos_keychain_reader,
    _browser_cookie_timeout_seconds,
)

from .infrastructure.secure_fs import has_symlink_ancestor as _secure_has_symlink_ancestor

logger = logging.getLogger(__name__)

MAX_COOKIE_FILE_BYTES = 4 * 1024 * 1024


def has_symlink_ancestor(path: Path) -> bool:
    """Return True if path or any non-system ancestor is a symlink."""
    return _secure_has_symlink_ancestor(path)


def read_regular_file_bounded(path: Path, *, max_bytes: int = MAX_COOKIE_FILE_BYTES) -> bytes:
    """Read a regular file safely without following symlinks or exceeding max_bytes."""
    if path.is_symlink():
        raise OSError(f"Refusing symlink target: {path.name}")
    if has_symlink_ancestor(path.parent):
        raise OSError(f"Refusing symlink ancestor directory: {path.parent.name}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"Not a regular file: {path.name}")
        if st.st_size > max_bytes:
            raise ValueError(f"File exceeds maximum allowed size: {path.name}")
        stream = os.fdopen(fd, "rb")
        fd = -1
        with stream:
            data = stream.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"File exceeds maximum allowed size: {path.name}")
        return data
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def chrome_base_path() -> Optional[Path]:
    """Return the platform-specific Chrome user data directory."""
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/Google/Chrome"
    if sys.platform == "win32":
        return Path.home() / "AppData/Local/Google/Chrome/User Data"
    return Path.home() / ".config/google-chrome"


def browser_base_paths(browser: str) -> list[Path]:
    """Return candidate user data directories for the requested browser."""
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library/Application Support"
        paths = {
            "chrome": base / "Google/Chrome",
            "chrome-beta": base / "Google/Chrome Beta",
            "safari": home / "Library/Containers/com.apple.Safari/Data/Library/Cookies",
            "edge": base / "Microsoft Edge",
            "brave": base / "BraveSoftware/Brave-Browser",
            "opera": base / "com.operasoftware.Opera",
            "firefox": home / "Library/Application Support/Firefox/Profiles",
        }
    elif sys.platform == "win32":
        base = home / "AppData/Local"
        paths = {
            "chrome": base / "Google/Chrome/User Data",
            "chrome-beta": base / "Google/Chrome SxS/User Data",
            "edge": base / "Microsoft/Edge/User Data",
            "brave": base / "BraveSoftware/Brave-Browser/User Data",
            "opera": base / "Opera Software/Opera Stable",
            "firefox": home / "AppData/Roaming/Mozilla/Firefox/Profiles",
        }
    else:
        base = home / ".config"
        paths = {
            "chrome": base / "google-chrome",
            "chrome-beta": base / "google-chrome-beta",
            "edge": base / "microsoft-edge",
            "brave": base / "BraveSoftware/Brave-Browser",
            "opera": base / "opera",
            "firefox": home / ".mozilla/firefox",
        }
    return [p for p in [paths.get(browser)] if p is not None]


def chrome_selected_profile_directory(
    *,
    base_path_fn: Callable[[], Optional[Path]] = chrome_base_path,
    read_file_fn: Callable[[Path], bytes] = read_regular_file_bounded,
) -> str:
    """Return the last-used or active Chrome profile directory name."""
    base = base_path_fn()
    if base is None:
        return ""
    local_state = base / "Local State"
    if local_state.is_symlink():
        logger.debug("跳过符号链接 Chrome Local State")
        return ""
    try:
        raw = read_file_fn(local_state)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.debug("无法读取 Chrome Local State error_type=%s", type(e).__name__)
        return ""
    profile_info = data.get("profile") if isinstance(data, dict) else {}
    if not isinstance(profile_info, dict):
        return ""
    selected = profile_info.get("last_used") or profile_info.get("last_active_profiles")
    if isinstance(selected, str):
        return selected
    if isinstance(selected, list) and selected and isinstance(selected[0], str):
        return selected[0]
    return ""


def read_cookie_jar(cookie_jar: Any, cookie_names: set[str]) -> Dict[str, str]:
    """Filter a cookie jar down to scoped Google/Gemini cookies."""
    cookies: Dict[str, str] = {}
    gemini_host_cookies: set[str] = set()
    now = time.time()
    for cookie in cookie_jar:
        if cookie.name not in cookie_names or not cookie.value:
            continue
        domain = cookie.domain.lstrip(".").lower()
        if getattr(cookie, "path", "/") != "/":
            continue
        if cookie.name == _GOOGLE_ACCOUNTS_COOKIE:
            if cookie.domain.lower() != _GOOGLE_ACCOUNTS_HOST:
                continue
        elif cookie.name in (_GEMINI_SESSION_COOKIE, _GEMINI_SECURE_SESSION_COOKIE):
            if cookie.domain.lower() != _GEMINI_HOST:
                continue
        elif cookie.name == _GOOGLE_CHALLENGE_COOKIE:
            if cookie.domain.lower() != ".google.com":
                continue
        elif domain not in {"google.com", _GEMINI_HOST}:
            continue
        expires = getattr(cookie, "expires", None)
        if isinstance(expires, (int, float)) and expires <= now:
            continue
        if domain == _GEMINI_HOST:
            gemini_host_cookies.add(cookie.name)
        elif cookie.name in gemini_host_cookies:
            continue
        cookies[cookie.name] = cookie.value
    return cookies


def select_named_cookie_candidate(
    candidates: list[tuple[str, Dict[str, str]]],
    profile: str,
) -> Dict[str, str]:
    """Select a cookie candidate jar matching the requested profile name."""
    requested = profile.strip().lower()
    for profile_name, cookies in candidates:
        if profile_name.lower() == requested:
            logger.info("✅ 使用指定 Chrome profile: %s", profile_name)
            return cookies
    logger.warning("⚠️ 未找到指定 Chrome profile: %s", profile)
    return {}


def read_firefox_profile_cookies(cookie_db: Path, cookie_names: set[str]) -> Dict[str, str]:
    """Read Google cookie values from a Firefox cookies.sqlite database."""
    conn = sqlite3.connect(f"file:{cookie_db}?mode=ro", uri=True)
    try:
        cur = conn.execute(
            "SELECT name, value FROM moz_cookies WHERE base_domain LIKE '%google.com'",
        )
        return {
            row[0]: row[1]
            for row in cur
            if row[0] in cookie_names and row[0] not in {_GOOGLE_ACCOUNTS_COOKIE, _GEMINI_SESSION_COOKIE} and row[1]
        }
    finally:
        conn.close()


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
        accepts_cookie_names = any(
            p.name == "cookie_names" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params
        )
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
