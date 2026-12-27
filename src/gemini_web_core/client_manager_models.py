from __future__ import annotations

import logging
import os
import threading
from typing import Any, Dict, Optional, TypedDict

from .constants import DEFAULT_CHAT_RETENTION_SECONDS
def get_configured_proxy_with_cache(cache, ttl_seconds, logger_obj=None):
    for key in ("GEMINI_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    return None


try:
    from .cookie_manager import COOKIE_MANAGER_AVAILABLE, get_cookie_manager
except Exception:
    COOKIE_MANAGER_AVAILABLE = False

    def get_cookie_manager():
        return None






def validate_config() -> None:
    """验证必需的环境变量"""
    required = ["GEMINI_PSID"]
    missing = [var for var in required if not os.environ.get(var)]
    if missing:
        raise ClientAuthenticationRequired(f"缺少必需的环境变量: {', '.join(missing)}")


_PROXY_PROBE_CACHE: Dict[tuple[str, int], tuple[bool, float]] = {}
_PROXY_PROBE_CACHE_LOCK = threading.Lock()
_PROXY_PROBE_TTL_SECONDS = 10.0
logger = logging.getLogger(__name__)


def get_configured_proxy() -> Optional[str]:
    """Return a usable proxy, ignoring stale local proxy endpoints."""
    with _PROXY_PROBE_CACHE_LOCK:
        return get_configured_proxy_with_cache(_PROXY_PROBE_CACHE, _PROXY_PROBE_TTL_SECONDS, logger)


def get_default_chat_retention_seconds() -> int:
    """远端 Gemini 对话默认保留时间。"""
    raw_value = os.environ.get(
        "GEMINI_CHAT_RETENTION_SECONDS",
        str(DEFAULT_CHAT_RETENTION_SECONDS),
    )
    try:
        return max(0, int(raw_value))
    except ValueError:
        logger.warning(f"无效的 GEMINI_CHAT_RETENTION_SECONDS，使用 {DEFAULT_CHAT_RETENTION_SECONDS} 秒")
        return DEFAULT_CHAT_RETENTION_SECONDS


def get_extra_cookies() -> Dict[str, str]:
    """获取当前 Cookie Manager 中的完整认证 Cookie。"""
    if not COOKIE_MANAGER_AVAILABLE:
        return {}
    cookie_data = get_cookie_manager().get_cookie()
    if not cookie_data:
        return {}
    return cookie_data.extra_cookies


class ClientInitializationResetError(RuntimeError):
    """Raised when a reset supersedes an in-flight client initialization."""


class ClientAuthenticationRequired(PermissionError):
    """Authentication could not be restored before request dispatch."""

    def __init__(
        self,
        message: str = "Gemini authentication is required.",
        *,
        auth_reason: str | None = None,
        browser_auth_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.auth_reason = auth_reason
        self.browser_auth_reason = browser_auth_reason


class ClientRateLimited(RuntimeError):
    """A temporary upstream limit is not a failed account credential."""

    code = "RATE_LIMITED"

    def __init__(
        self,
        *,
        retry_after_seconds: int | None = None,
        reset_at: str | None = None,
        reset_timestamp: float | None = None,
        quota_window: str | None = None,
    ) -> None:
        self.retry_after_seconds = retry_after_seconds
        self.reset_at = reset_at
        self.reset_timestamp = reset_timestamp
        self.quota_window = quota_window
        message = "Gemini temporarily limited requests"
        if reset_at:
            message += f"; cooldown resets at {reset_at}"
        elif retry_after_seconds:
            message += f"; wait ~{retry_after_seconds}s"
        else:
            message += "; wait before retrying"
        super().__init__(message + ".")


def browser_cookie_auto_load_enabled() -> bool:
    return os.environ.get("GEMINI_BROWSER_AUTO_LOAD", "true").lower() == "true"


class _ConfiguredBrowserProfile(TypedDict, total=False):
    profile: str


def _configured_browser_profile() -> _ConfiguredBrowserProfile:
    profile = os.environ.get("GEMINI_BROWSER_COOKIE_PROFILE", "").strip()
    return {"profile": profile} if profile else {}


def _explicitly_unauthenticated(client: Any) -> bool:
    from gemini_webapi.constants import AccountStatus

    return bool(getattr(client, "account_status", None) == AccountStatus.UNAUTHENTICATED)


def extract_client_abuse_status(client: Any) -> dict[str, Any]:
    """Return normalized Gemini Web account abuse status observed on the client."""
    raw = getattr(client, "_abuse_status", None) if client is not None else None
    if not isinstance(raw, dict):
        return {"checked": False, "is_clean": None, "status_code": None, "signal": None}
    is_clean = raw.get("is_clean")
    return {
        "checked": True,
        "is_clean": bool(is_clean) if isinstance(is_clean, bool) else None,
        "status_code": raw.get("status_code"),
        "signal": raw.get("signal"),
    }
