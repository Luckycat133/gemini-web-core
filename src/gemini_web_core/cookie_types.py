"""Cookie dataclasses, jars, and bounded macOS keychain helpers."""

from __future__ import annotations

import logging
import math
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Dict, Iterator, Optional

if TYPE_CHECKING:
    from curl_cffi.requests import Cookies

logger = logging.getLogger(__name__)

_BROWSER_COOKIE_ACCESS_LOCK = threading.Lock()

_SUPPORTED_BROWSERS = ("chrome", "chrome-beta", "safari", "edge", "brave", "firefox", "opera")

_GOOGLE_ACCOUNTS_HOST = "accounts.google.com"

_GOOGLE_ACCOUNTS_COOKIE = "LSID"

_GOOGLE_CHALLENGE_COOKIE = "GOOGLE_ABUSE_EXEMPTION"

_GEMINI_HOST = "gemini.google.com"

_GEMINI_SESSION_COOKIE = "OSID"

_GEMINI_SECURE_SESSION_COOKIE = "__Secure-OSID"

_GEMINI_HOST_COOKIES = {
    _GEMINI_SESSION_COOKIE,
    _GEMINI_SECURE_SESSION_COOKIE,
    "COMPASS",
    "_ga",
    "_ga_BF8Q35BMLM",
    "_ga_WC57KJ50ZZ",
    "_gcl_au",
}


def gemini_cookie_jar(cookies: dict[str, str]) -> dict[str, str] | Cookies:
    """Keep Google's sign-in handoff cookies restricted to the Accounts host."""
    if not any(
        name in cookies
        for name in (
            _GOOGLE_ACCOUNTS_COOKIE,
            _GEMINI_SESSION_COOKIE,
            _GEMINI_SECURE_SESSION_COOKIE,
            _GOOGLE_CHALLENGE_COOKIE,
        )
    ):
        return cookies
    from curl_cffi.requests import Cookies as _Cookies

    jar = _Cookies()
    for name, value in cookies.items():
        domain = ".google.com"
        if name == _GOOGLE_ACCOUNTS_COOKIE:
            domain = _GOOGLE_ACCOUNTS_HOST
        elif name in _GEMINI_HOST_COOKIES:
            domain = _GEMINI_HOST
        jar.set(name, value, domain=domain, secure=True)
    return jar


def __getattr__(name: str) -> Any:
    if name == "Cookies":
        from curl_cffi.requests import Cookies as _Cookies

        globals()["Cookies"] = _Cookies
        return _Cookies
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class _BrowserCookieAccessTimeout(BaseException):
    """Stop browser profile enumeration even when the dependency swallows Exception."""


def _browser_cookie_timeout_seconds(value: Optional[float] = None) -> float:
    raw_value: object = value if value is not None else os.environ.get("GEMINI_BROWSER_COOKIE_TIMEOUT_SECONDS", "15")
    try:
        timeout = float(raw_value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        timeout = 15.0
    if not math.isfinite(timeout):
        timeout = 15.0
    return min(max(timeout, 0.01), 120.0)


@contextmanager
def _bounded_macos_keychain_reader(browser_cookie3: object, timeout_seconds: float) -> Iterator[None]:
    """Bound browser-cookie3's unbounded macOS ``security`` subprocess call."""
    original_reader = getattr(browser_cookie3, "_get_osx_keychain_password", None)
    if sys.platform != "darwin" or not callable(original_reader):
        yield
        return

    default_password = getattr(browser_cookie3, "CHROMIUM_DEFAULT_PASSWORD", b"peanuts")

    def bounded_reader(osx_key_service: object, osx_key_user: object) -> bytes:
        command = [
            "/usr/bin/security",
            "-q",
            "find-generic-password",
            "-w",
            "-a",
            str(osx_key_user),
            "-s",
            str(osx_key_service),
        ]
        try:
            completed = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as error:
            raise _BrowserCookieAccessTimeout from error
        if completed.returncode != 0:
            if completed.returncode != 44:
                logger.warning(
                    "macOS Keychain lookup failed for service=%s user=%s rc=%d (falling back to default key)",
                    osx_key_service,
                    osx_key_user,
                    completed.returncode,
                )
            else:
                logger.debug(
                    "macOS Keychain item absent for service=%s user=%s (rc=44)",
                    osx_key_service,
                    osx_key_user,
                )
            return default_password
        return completed.stdout.strip()

    with _BROWSER_COOKIE_ACCESS_LOCK:
        setattr(browser_cookie3, "_get_osx_keychain_password", bounded_reader)
        try:
            yield
        except subprocess.TimeoutExpired as error:
            raise _BrowserCookieAccessTimeout from error
        finally:
            setattr(browser_cookie3, "_get_osx_keychain_password", original_reader)


class CookieStatus(Enum):
    """Cookie 状态枚举"""

    VALID = "valid"
    EXPIRED = "expired"
    UNKNOWN = "unknown"
    REFRESHING = "refreshing"


@dataclass
class CookieData:
    """Cookie 数据结构"""

    psid: str
    psidts: str = ""
    extra_cookies: Dict[str, str] = field(default_factory=dict)
    acquired_at: float = field(default_factory=time.time)
    expires_at: Optional[float] = None
    status: CookieStatus = CookieStatus.UNKNOWN
    source: str = "manual"  # manual, browser, refresh


@dataclass(frozen=True)
class BrowserCookieDiscovery:
    """Credentials for a verified browser session or a safe reason discovery failed."""

    cookies: dict[str, str] = field(default_factory=dict, repr=False)
    source: str | None = None
    reason: str | None = None
