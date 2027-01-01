"""
客户端管理器 - 负责 Gemini 客户端的初始化、生命周期管理和配置验证
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import socket as socket
import tempfile as tempfile
import threading
import time
from typing import Any, Dict, Optional

from .browser_session_cache import (
    _browser_session_source_matches as _browser_session_source_matches,
    _load_verified_browser_session_cache as _load_verified_browser_session_cache,
    _proactive_browser_refresh_seconds as _proactive_browser_refresh_seconds,
    _save_verified_browser_session_cache as _save_verified_browser_session_cache,
    _verified_browser_session_cache_path as _verified_browser_session_cache_path,
    _verified_browser_session_cache_signature as _verified_browser_session_cache_signature,
    _verified_browser_session_cache_stat as _verified_browser_session_cache_stat,
    inspect_verified_browser_session_cache as inspect_verified_browser_session_cache,
    invalidate_verified_browser_session_cache as invalidate_verified_browser_session_cache,
    isolated_worker_cookie_cache as isolated_worker_cookie_cache,
    prepare_browser_cookie_cache as prepare_browser_cookie_cache,
)
from .client_manager_health import (
    _configured_browser_profile as _configured_browser_profile,
    _explicitly_unauthenticated as _explicitly_unauthenticated,
    auth_status_snapshot_for_manager,
    browser_cookie_auto_load_enabled as browser_cookie_auto_load_enabled,
    extract_client_abuse_status as extract_client_abuse_status,
    get_configured_proxy_with_cache,
    maybe_schedule_proactive_browser_refresh as maybe_schedule_proactive_browser_refresh,
    run_proactive_browser_refresh as run_proactive_browser_refresh,
)
from .client_manager_lifecycle import ClientManagerLifecycleMixin
from .client_manager_models import (
    ClientAuthenticationRequired as ClientAuthenticationRequired,
    ClientInitializationResetError as ClientInitializationResetError,
    ClientRateLimited as ClientRateLimited,
    _ConfiguredBrowserProfile as _ConfiguredBrowserProfile,
)
from .client_manager_retirement import ClientManagerRetirementMixin
from .constants import DEFAULT_CHAT_RETENTION_SECONDS
from .domain.results import classify_exception as classify_exception
from .sdk_auth_logging import suppress_sdk_auth_logs as suppress_sdk_auth_logs
from .services.deadlines import await_before_deadline as await_before_deadline

try:
    from .cookie_manager import get_cookie_manager
    from .cookie_types import gemini_cookie_jar as gemini_cookie_jar

    COOKIE_MANAGER_AVAILABLE = True
except Exception:
    COOKIE_MANAGER_AVAILABLE = False

    def get_cookie_manager() -> Any:  # type: ignore[misc]
        return None

    def gemini_cookie_jar(cookies: Any) -> Any:  # type: ignore[misc]
        return cookies


logger = logging.getLogger(__name__)


def validate_config() -> None:
    """验证必需的环境变量"""
    required = ["GEMINI_PSID"]
    missing = [var for var in required if not os.environ.get(var)]
    if missing:
        raise ClientAuthenticationRequired(f"缺少必需的环境变量: {', '.join(missing)}")


_PROXY_PROBE_CACHE: Dict[tuple[str, int], tuple[bool, float]] = {}
_PROXY_PROBE_CACHE_LOCK = threading.Lock()
_PROXY_PROBE_TTL_SECONDS = 10.0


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


class ClientManager(ClientManagerLifecycleMixin, ClientManagerRetirementMixin):  # type: ignore[misc]
    _auth_retry_at: float

    def __init__(self):
        self._client: Optional[Any] = None
        self._initialized: bool = False
        self._lock = threading.Lock()
        self._generation = 0
        self._init_task: Optional[asyncio.Task[Any]] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None
        self._retirement_tasks: set[asyncio.Task[None]] = set()
        self._browser_auth_lock = threading.Lock()
        self._browser_retry_at = 0.0
        self._rate_limit_reset_timestamp = 0.0
        self._rate_limit_streak: int = 0
        self.browser_auth_reason: str | None = None
        self._loaded_cache_sig: str | None = None
        self._loaded_cache_stat: tuple[int, int] | None = None
        self._last_cache_stat_check_at: float = 0.0
        self._last_cache_stat_path: Any = None
        self._rejected_stale_cache_sig: str | None = None
        self._proactive_refresh_retry_at = 0.0
        self._proactive_refresh_task: Optional[asyncio.Task[None]] = None
        self._auth_retry_failure: tuple[str | None, str | None] | None = None
        self._auth_retry_at = 0.0
        self._auth_retry_inputs: tuple[int, str, str | None] | None = None

    def _authentication_inputs(self) -> tuple[int, str, str | None]:
        with self._lock:
            generation = self._generation
        credential_digest = hashlib.sha256(
            json.dumps(
                [
                    os.environ.get("GEMINI_PSID", ""),
                    os.environ.get("GEMINI_PSIDTS", ""),
                ]
            ).encode()
        ).hexdigest()
        return generation, credential_digest, _verified_browser_session_cache_signature()

    def _check_auth_retry(self) -> None:
        with self._lock:
            failure, retry_at, inputs = self._auth_retry_failure, self._auth_retry_at, self._auth_retry_inputs
        if failure is not None and time.monotonic() < retry_at and inputs == self._authentication_inputs():
            from .services.browser_cookie_refresh import _installed_on_demand_helper

            if getattr(self, "_auth_retry_background_only", False) and _installed_on_demand_helper():
                # Metadata observation cannot consume the user's first chance
                # to recover with the permission-owning foreground helper.
                return
            raise ClientAuthenticationRequired(auth_reason=failure[0], browser_auth_reason=failure[1])

    def _remember_auth_failure(
        self,
        error: ClientAuthenticationRequired,
        client: Any,
        generation: int,
        inputs: tuple[int, str, str | None],
    ) -> None:
        from .services.browser_cookie_refresh import browser_cookie_refresh_allowed

        with self._lock:
            if self._generation != generation or self._client is not client:
                return
            self._auth_retry_failure = (error.auth_reason, error.browser_auth_reason)
            self._auth_retry_background_only = not browser_cookie_refresh_allowed()
            self._auth_retry_inputs = inputs
            self._auth_retry_at = time.monotonic() + 30.0
            self.browser_auth_reason = error.browser_auth_reason or error.auth_reason

    def auth_status_snapshot(self) -> dict[str, Any]:
        """Return side-effect-free auth readiness state for /health diagnostics."""
        return auth_status_snapshot_for_manager(self, _explicitly_unauthenticated)

    def abuse_status_snapshot(self) -> dict[str, Any]:
        """Return the latest observed Gemini Web account abuse status without network I/O."""
        with self._lock:
            client = self._client
        return extract_client_abuse_status(client)

    def _remember_rate_limit(self) -> None:
        self.browser_auth_reason = "BROWSER_COOKIE_RATE_LIMITED"
        self._rate_limit_streak += 1
        base_delay = min(30.0 * (2 ** min(self._rate_limit_streak - 1, 4)), 300.0)
        jitter = 0.0
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            import random

            jitter = random.uniform(0.0, 5.0)
        delay = base_delay + jitter
        # Reuse the existing local browser-probe debounce, not a fabricated Retry-After.
        self._browser_retry_at = time.monotonic() + delay
        self._rate_limit_reset_timestamp = time.time() + delay
        logger.warning(
            "Browser cookie rate limit recorded streak=%d delay=%.1fs",  # noqa: G004
            self._rate_limit_streak,
            delay,
        )

    def rate_limit_cooldown_remaining(self) -> float:
        """Return remaining seconds in the active browser-probe rate-limit cooldown."""
        if self.browser_auth_reason != "BROWSER_COOKIE_RATE_LIMITED":
            return 0.0
        return max(0.0, self._browser_retry_at - time.monotonic())

    def _rate_limit_error(self) -> ClientRateLimited:
        remaining = max(1, math.ceil(self._browser_retry_at - time.monotonic()))
        reset_ts = self._rate_limit_reset_timestamp or (time.time() + remaining)
        from datetime import datetime, timezone

        reset_at = datetime.fromtimestamp(reset_ts, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
        return ClientRateLimited(
            retry_after_seconds=remaining,
            reset_at=reset_at,
            reset_timestamp=reset_ts,
            quota_window="browser_probe_cooldown",
        )

    def is_rate_limited(self) -> bool:
        """Return True while the local browser-probe rate-limit cooldown is active."""
        return self.browser_auth_reason == "BROWSER_COOKIE_RATE_LIMITED" and time.monotonic() < self._browser_retry_at

    def _check_rate_limit(self) -> None:
        if self.is_rate_limited():
            raise self._rate_limit_error()
