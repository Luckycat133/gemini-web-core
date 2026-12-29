from __future__ import annotations

import logging
import os
import threading
from typing import Dict, Optional, TypedDict

from .client_manager_health import (  # noqa: F401
    _configured_browser_profile as _configured_browser_profile,
    _explicitly_unauthenticated as _explicitly_unauthenticated,
    browser_cookie_auto_load_enabled as browser_cookie_auto_load_enabled,
    extract_client_abuse_status as extract_client_abuse_status,
    get_configured_proxy_with_cache,
)
from .constants import DEFAULT_CHAT_RETENTION_SECONDS


try:
    from .cookie_manager import get_cookie_manager

    COOKIE_MANAGER_AVAILABLE = True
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


class _ConfiguredBrowserProfile(TypedDict, total=False):
    profile: str
