"""
客户端管理器 - 负责 Gemini 客户端的初始化、生命周期管理和配置验证
"""

import asyncio
import hashlib
import inspect
import json
import math
import os
import tempfile as tempfile
import socket
import threading
import logging
import time
from contextlib import suppress
from typing import Optional, Any, Dict, TypedDict
from urllib.parse import urlparse

from .sdk_auth_logging import suppress_sdk_auth_logs

from .browser_session_cache import (
    _browser_session_source_matches,
    _load_verified_browser_session_cache,
    _proactive_browser_refresh_seconds,
    _save_verified_browser_session_cache,
    _verified_browser_session_cache_path,
    _verified_browser_session_cache_signature,
    _verified_browser_session_cache_stat,
    isolated_worker_cookie_cache as isolated_worker_cookie_cache,
    prepare_browser_cookie_cache,
)

logger = logging.getLogger(__name__)

try:
    from .cookie_manager import gemini_cookie_jar, get_cookie_manager
    COOKIE_MANAGER_AVAILABLE = True
except ImportError:
    COOKIE_MANAGER_AVAILABLE = False
    logger.warning("cookie_manager 模块不可用")

from .constants import DEFAULT_CHAT_RETENTION_SECONDS  # noqa: E402  (follows optional try/except import)
from .domain.results import classify_exception  # noqa: E402
from .services.deadlines import await_before_deadline  # noqa: E402


def validate_config() -> None:
    """验证必需的环境变量"""
    required = ["GEMINI_PSID"]
    missing = [var for var in required if not os.environ.get(var)]
    if missing:
        raise ClientAuthenticationRequired(f"缺少必需的环境变量: {', '.join(missing)}")


_PROXY_PROBE_CACHE: Dict[tuple[str, int], tuple[bool, float]] = {}
_PROXY_PROBE_TTL_SECONDS = 10.0


def get_configured_proxy() -> Optional[str]:
    """Return a usable proxy, ignoring stale local proxy endpoints."""
    proxy = os.environ.get("GEMINI_PROXY", "").strip()
    if not proxy:
        return None

    parsed = urlparse(proxy if "://" in proxy else f"http://{proxy}")
    host = parsed.hostname
    port = parsed.port
    if host in {"127.0.0.1", "localhost", "::1"} and port:
        cache_key = (host, int(port))
        now = time.monotonic()
        cached = _PROXY_PROBE_CACHE.get(cache_key)
        if cached is not None and (now - cached[1]) < _PROXY_PROBE_TTL_SECONDS:
            return proxy if cached[0] else None
        reachable = True
        try:
            with socket.create_connection((host, port), timeout=0.25):
                pass
        except OSError:
            reachable = False
        if len(_PROXY_PROBE_CACHE) >= 64:
            _PROXY_PROBE_CACHE.clear()
        _PROXY_PROBE_CACHE[cache_key] = (reachable, now)
        if not reachable:
            logger.warning("Configured local Gemini proxy is not reachable; continuing without proxy")
            return None
    return proxy


def get_default_chat_retention_seconds() -> int:
    """远端 Gemini 对话默认保留时间。"""
    raw_value = os.environ.get(
        "GEMINI_CHAT_RETENTION_SECONDS",
        str(DEFAULT_CHAT_RETENTION_SECONDS),
    )
    try:
        return max(0, int(raw_value))
    except ValueError:
        logger.warning(
            "无效的 GEMINI_CHAT_RETENTION_SECONDS，"
            f"使用 {DEFAULT_CHAT_RETENTION_SECONDS} 秒"
        )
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
        self, message: str = "Gemini authentication is required.", *,
        auth_reason: str | None = None, browser_auth_reason: str | None = None,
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


class ClientManager:
    """Gemini 客户端管理器 - 线程和异步任务安全的客户端生命周期管理"""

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
        self.browser_auth_reason: str | None = None
        self._loaded_cache_sig: str | None = None
        self._loaded_cache_stat: tuple[int, int] | None = None
        self._rejected_stale_cache_sig: str | None = None
        self._proactive_refresh_retry_at = 0.0
        self._proactive_refresh_task: Optional[asyncio.Task[None]] = None
        self._auth_retry_failure: tuple[str | None, str | None] | None = None
        self._auth_retry_at = 0.0
        self._auth_retry_inputs: tuple[int, str, str | None] | None = None

    def _authentication_inputs(self) -> tuple[int, str, str | None]:
        with self._lock:
            generation = self._generation
        credential_digest = hashlib.sha256(json.dumps([
            os.environ.get("GEMINI_PSID", ""), os.environ.get("GEMINI_PSIDTS", ""),
        ]).encode()).hexdigest()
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
        self, error: ClientAuthenticationRequired, client: Any, generation: int,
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
        with self._lock:
            client = self._client
            initialized = self._initialized
        running = bool(client is not None and getattr(client, "_running", False))
        if initialized and running and not _explicitly_unauthenticated(client):
            return {"auth_status": "ready", "auth_reason": None}
        if self.browser_auth_reason:
            return {"auth_status": "expired", "auth_reason": self.browser_auth_reason}
        return {"auth_status": "uninitialized", "auth_reason": None}

    def abuse_status_snapshot(self) -> dict[str, Any]:
        """Return the latest observed Gemini Web account abuse status without network I/O."""
        with self._lock:
            client = self._client
        return extract_client_abuse_status(client)

    def _remember_rate_limit(self) -> None:
        self.browser_auth_reason = "BROWSER_COOKIE_RATE_LIMITED"
        # Reuse the existing local browser-probe debounce, not a fabricated Retry-After.
        self._browser_retry_at = time.monotonic() + 30
        self._rate_limit_reset_timestamp = time.time() + 30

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

    def ensure_browser_cookie(self) -> None:
        """Bind a verified browser session when no credential is configured."""
        self._check_rate_limit()
        if os.environ.get("GEMINI_PSID"):
            return
        if not browser_cookie_auto_load_enabled():
            raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_AUTO_LOAD_DISABLED")
        if not COOKIE_MANAGER_AVAILABLE:
            raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_DEPENDENCY_MISSING")

        with self._browser_auth_lock:
            self._check_rate_limit()
            if os.environ.get("GEMINI_PSID"):
                return
            if self.browser_auth_reason and time.monotonic() < self._browser_retry_at:
                current_sig = _verified_browser_session_cache_signature()
                if (
                    self.browser_auth_reason == "BROWSER_COOKIE_ACCESS_DENIED"
                    and current_sig is not None
                    and current_sig != self._rejected_stale_cache_sig
                ):
                    self.browser_auth_reason = None
                    self._browser_retry_at = 0.0
                    self._rejected_stale_cache_sig = None
                else:
                    raise ClientAuthenticationRequired(auth_reason=self.browser_auth_reason)
            manager = get_cookie_manager()
            cached_sig = _verified_browser_session_cache_signature()
            cached = _load_verified_browser_session_cache()
            used_stale_helper_cache = False
            if cached is None and (cached_sig is None or cached_sig != self._rejected_stale_cache_sig):
                from .services.browser_cookie_refresh import _installed_on_demand_helper

                if _installed_on_demand_helper():
                    cached = _load_verified_browser_session_cache(allow_stale=True)
                    used_stale_helper_cache = cached is not None
            if cached is not None and (cached_sig is None or cached_sig != self._rejected_stale_cache_sig):
                cached_cookies, cached_source = cached
                cached_psid = cached_cookies["__Secure-1PSID"]
                cached_psidts = cached_cookies.get("__Secure-1PSIDTS", "")
                if manager.update_cookie(
                    cached_psid, cached_psidts, source=cached_source, extra_cookies=cached_cookies,
                    notify=False, guard=lambda: not os.environ.get("GEMINI_PSID"),
                ):
                    os.environ["GEMINI_PSID"] = cached_psid
                    if cached_psidts:
                        os.environ["GEMINI_PSIDTS"] = cached_psidts
                    else:
                        os.environ.pop("GEMINI_PSIDTS", None)
                    self.browser_auth_reason = None
                    self._loaded_cache_sig = cached_sig
                    if used_stale_helper_cache:
                        logger.info(
                            "Browser cookie loaded from cached verified session (on-demand helper active) source=%s",
                            cached_source,
                        )
                    else:
                        logger.info("Browser cookie loaded from verified session cache source=%s", cached_source)
                    return
            try:
                discovery = manager.discover_browser_cookies(**_configured_browser_profile())
            except Exception as error:
                if classify_exception(error).error_code == "RATE_LIMITED":
                    self._remember_rate_limit()
                    raise self._rate_limit_error() from None
                raise
            if discovery.reason == "BROWSER_COOKIE_RATE_LIMITED":
                self._remember_rate_limit()
                raise self._rate_limit_error()
            psid = discovery.cookies.get("__Secure-1PSID")
            if not psid:
                if discovery.reason == "BROWSER_COOKIE_ACCESS_DENIED":
                    stale_sig = _verified_browser_session_cache_signature()
                    if stale_sig is not None and stale_sig == self._rejected_stale_cache_sig:
                        self.browser_auth_reason = "BROWSER_COOKIE_ACCESS_DENIED"
                        self._browser_retry_at = time.monotonic() + 10
                        raise ClientAuthenticationRequired(auth_reason=self.browser_auth_reason)
                    fallback = _load_verified_browser_session_cache(allow_stale=True)
                    if fallback is not None:
                        fallback_cookies, fallback_source = fallback
                        fallback_psid = fallback_cookies["__Secure-1PSID"]
                        fallback_psidts = fallback_cookies.get("__Secure-1PSIDTS", "")
                        if manager.update_cookie(
                            fallback_psid, fallback_psidts, source=fallback_source, extra_cookies=fallback_cookies,
                            notify=False, guard=lambda: not os.environ.get("GEMINI_PSID"),
                        ):
                            os.environ["GEMINI_PSID"] = fallback_psid
                            if fallback_psidts:
                                os.environ["GEMINI_PSIDTS"] = fallback_psidts
                            else:
                                os.environ.pop("GEMINI_PSIDTS", None)
                            self.browser_auth_reason = None
                            self._loaded_cache_sig = stale_sig
                            logger.info(
                                "Browser cookie loaded from verified session cache fallback after Chrome access denial source=%s",
                                fallback_source,
                            )
                            return
                self.browser_auth_reason = discovery.reason or "BROWSER_COOKIE_NOT_FOUND"
                self._browser_retry_at = time.monotonic() + 30
                raise ClientAuthenticationRequired(auth_reason=self.browser_auth_reason)
            self._loaded_cache_sig = None
            self._rejected_stale_cache_sig = None
            psidts = discovery.cookies.get("__Secure-1PSIDTS", "")
            resolved_source = discovery.source or "browser_chrome"
            if manager.update_cookie(
                psid, psidts, source=resolved_source, extra_cookies=discovery.cookies,
                notify=False, guard=lambda: not os.environ.get("GEMINI_PSID"),
            ):
                os.environ["GEMINI_PSID"] = psid
                if psidts:
                    os.environ["GEMINI_PSIDTS"] = psidts
                else:
                    os.environ.pop("GEMINI_PSIDTS", None)
                self.browser_auth_reason = None
                _save_verified_browser_session_cache(dict(discovery.cookies), resolved_source)
                self._loaded_cache_sig = _verified_browser_session_cache_signature()
                self._loaded_cache_stat = _verified_browser_session_cache_stat()
                logger.info("Browser cookie loaded from a verified Gemini session source=%s", discovery.source)
            elif not os.environ.get("GEMINI_PSID"):
                raise ClientAuthenticationRequired(auth_reason="BROWSER_COOKIE_AUTH_UNVERIFIED")

    def get_client(self) -> Any:
        """获取或初始化 GeminiClient 实例"""
        self._check_rate_limit()
        if self._client is None and not os.environ.get("GEMINI_PSID"):
            self.ensure_browser_cookie()
        with self._lock:
            if self._client is None:
                self._create_client()
        return self._client

    async def initialize(self) -> Any:
        """Initialize one current client and share the attempt across callers."""
        loop = asyncio.get_running_loop()
        retried_closed_reset = False
        retried_background_auth = False
        retried_browser_reload = False

        while True:
            self._check_auth_retry()
            if self._client is None and not os.environ.get("GEMINI_PSID"):
                await asyncio.to_thread(self.ensure_browser_cookie)
            client = self.get_client()
            need_closed_reset = False
            need_auth_restore = False
            with self._lock:
                if self._client is not client:
                    continue
                if self._initialized:
                    if _explicitly_unauthenticated(client):
                        cookie_source = ""
                        if COOKIE_MANAGER_AVAILABLE:
                            try:
                                cookie_info = get_cookie_manager().get_cookie()
                                cookie_source = str(getattr(cookie_info, "source", "") or "")
                            except Exception:
                                cookie_source = ""
                        if (
                            COOKIE_MANAGER_AVAILABLE
                            and browser_cookie_auto_load_enabled()
                            and cookie_source.startswith(("browser_", "browser_worker"))
                        ):
                            # Re-enter shared initialization under the same
                            # account. Its restore path verifies a candidate
                            # before replacing cookies; never delete the last
                            # verified snapshot or clear credentials here.
                            self._initialized = False
                            need_auth_restore = True
                        else:
                            raise ClientAuthenticationRequired(auth_reason="GEMINI_SESSION_REJECTED")
                    elif not retried_closed_reset and getattr(client, "_running", True) is False:
                        retried_closed_reset = True
                        need_closed_reset = True
                    else:
                        disk_stat = _verified_browser_session_cache_stat()
                        if (
                            not retried_browser_reload
                            and disk_stat is not None
                            and disk_stat != self._loaded_cache_stat
                            and COOKIE_MANAGER_AVAILABLE
                            and browser_cookie_auto_load_enabled()
                        ):
                            disk_sig = _verified_browser_session_cache_signature()
                            self._loaded_cache_stat = disk_stat
                            if (
                                disk_sig is not None
                                and disk_sig != self._loaded_cache_sig
                                and disk_sig != self._rejected_stale_cache_sig
                            ):
                                disk_cached = _load_verified_browser_session_cache(allow_stale=True)
                                bound_psid = os.environ.get("GEMINI_PSID", "")
                                should_reload_disk = False
                                if disk_cached is not None and bound_psid:
                                    disk_psid = disk_cached[0].get("__Secure-1PSID", "")
                                    if (
                                        disk_psid == bound_psid
                                        and disk_cached[0].get("__Secure-1PSIDTS", "") != os.environ.get("GEMINI_PSIDTS", "")
                                    ):
                                        should_reload_disk = True
                                    elif disk_psid and disk_psid != bound_psid:
                                        fresh_disk = _load_verified_browser_session_cache(allow_stale=False)
                                        try:
                                            bound_source = str(getattr(get_cookie_manager().get_cookie(), "source", "") or "")
                                        except Exception:
                                            bound_source = ""
                                        if (
                                            fresh_disk is not None
                                            and fresh_disk[0].get("__Secure-1PSID") == disk_psid
                                            and _browser_session_source_matches(bound_source, fresh_disk[1])
                                        ):
                                            should_reload_disk = True
                                if should_reload_disk:
                                    retried_browser_reload = True
                                    self._initialized = False
                                    need_auth_restore = True
                        if not need_auth_restore:
                            self._maybe_schedule_proactive_browser_refresh(loop, disk_stat)
                            return client
                if need_closed_reset:
                    pass
                else:
                    generation = self._generation
                    init_task = self._init_task
                    if init_task is not None and not init_task.done():
                        if init_task.get_loop() is not loop:
                            raise RuntimeError("client initialization is already running on another event loop")
                    else:
                        init_task = loop.create_task(
                            self._initialize_generation(client, generation, restore_auth=need_auth_restore),
                            name=f"gemini-client-init-{generation}",
                        )
                        self._init_task = init_task
            if need_closed_reset:
                logger.warning("检测到 Gemini 客户端已关闭 (_running=False)，正在重置并重新初始化")
                await self.reset_async()
                continue
            # A cancelled caller must not cancel the shared initialization used by
            # other requests. Reset explicitly cancels the underlying task.
            assert init_task is not None
            try:
                return await asyncio.shield(init_task)
            except ClientAuthenticationRequired:
                from .services.browser_cookie_refresh import (
                    _installed_on_demand_helper, browser_cookie_refresh_allowed,
                )
                if (not retried_background_auth and getattr(self, "_auth_retry_background_only", False)
                        and browser_cookie_refresh_allowed() and _installed_on_demand_helper()):
                    # A foreground request can have joined a metadata task
                    # created under a context that cannot wake the helper.
                    # Retry initialization once in this caller's context.
                    retried_background_auth = True
                    continue
                raise

    def _maybe_schedule_proactive_browser_refresh(
        self, loop: asyncio.AbstractEventLoop, disk_stat: Optional[tuple[int, int]],
    ) -> None:
        """Wake the macOS on-demand helper before __Secure-1PSIDTS silently expires under processSession-only traffic."""
        if disk_stat is None or not COOKIE_MANAGER_AVAILABLE or not browser_cookie_auto_load_enabled():
            return
        max_age = _proactive_browser_refresh_seconds()
        if max_age <= 0:
            return
        cache_age = time.time() - (disk_stat[0] / 1_000_000_000.0)
        if cache_age < max_age:
            return
        now = time.monotonic()
        if now < self._proactive_refresh_retry_at:
            return
        if self._proactive_refresh_task is not None and not self._proactive_refresh_task.done():
            return
        bound_psid = os.environ.get("GEMINI_PSID", "")
        if not bound_psid:
            return
        try:
            cookie_info = get_cookie_manager().get_cookie()
            cookie_source = str(getattr(cookie_info, "source", "") or "")
        except Exception:
            cookie_source = ""
        if not cookie_source.startswith(("browser_", "browser_worker")):
            return
        from .services.browser_cookie_refresh import _installed_on_demand_helper
        if not _installed_on_demand_helper():
            return
        self._proactive_refresh_retry_at = now + 600.0
        self._proactive_refresh_task = loop.create_task(
            self._run_proactive_browser_refresh(bound_psid),
            name="gemini-proactive-browser-refresh",
        )

    async def _run_proactive_browser_refresh(self, expected_psid: str) -> None:
        from .services.browser_cookie_refresh import refresh_browser_cookies_on_demand
        try:
            refreshed = await refresh_browser_cookies_on_demand(expected_psid)
            if refreshed is not None:
                logger.info("Proactive browser cookie refresh completed source=%s", refreshed.source)
        except Exception as error:
            logger.debug("Proactive browser cookie refresh skipped error_type=%s", type(error).__name__)

    async def _initialize_generation(self, client: Any, generation: int, *, restore_auth: bool = False) -> Any:
        """Initialize one client generation without publishing stale state."""
        current_task = asyncio.current_task()
        attempt_inputs = self._authentication_inputs()
        try:
            suppress_sdk_auth_logs()
            from gemini_webapi.exceptions import AuthError

            cookie_source = ""
            if COOKIE_MANAGER_AVAILABLE:
                try:
                    cookie_info = get_cookie_manager().get_cookie()
                    cookie_source = str(getattr(cookie_info, "source", "") or "")
                except Exception:
                    cookie_source = ""
            using_browser_session = cookie_source.startswith(("browser_", "browser_worker"))
            raw_auto_refresh = os.environ.get("GEMINI_AUTO_REFRESH")
            if using_browser_session:
                # Never call RotateCookies outside the browser on a browser-borrowed session.
                auto_refresh_enabled = False
            elif raw_auto_refresh is None:
                auto_refresh_enabled = True
            else:
                auto_refresh_enabled = raw_auto_refresh.lower() == "true"

            if restore_auth:
                from .browser_session_cache import clear_bootstrap_cache
                clear_bootstrap_cache()
            init_options = dict(timeout=30, verbose=False, auto_close=False,
                                auto_refresh=auto_refresh_enabled)
            auth_reason = "GEMINI_SESSION_REJECTED" if restore_auth else None
            if (
                using_browser_session
                and self.browser_auth_reason == "BROWSER_COOKIE_ACCESS_DENIED"
                and self._rejected_stale_cache_sig is not None
            ):
                current_sig = _verified_browser_session_cache_signature()
                if current_sig == self._rejected_stale_cache_sig:
                    from .services.browser_cookie_refresh import _installed_on_demand_helper
                    if not _installed_on_demand_helper():
                        raise ClientAuthenticationRequired(
                            auth_reason="GEMINI_SESSION_REJECTED",
                            browser_auth_reason="BROWSER_COOKIE_ACCESS_DENIED",
                        )
                auth_reason = "GEMINI_SESSION_REJECTED"
            init_timeout = float(os.environ.get("GEMINI_CLIENT_INIT_TIMEOUT_SECONDS", "45") or "45")
            init_timeout = max(5.0, init_timeout)
            if auth_reason is None:
                try:
                    logger.info("正在调用 client.init()...")
                    await await_before_deadline(client.init(**init_options), timeout=init_timeout)
                    if _explicitly_unauthenticated(client):
                        auth_reason = "GEMINI_SESSION_REJECTED"
                except (asyncio.TimeoutError, TimeoutError):
                    logger.warning("GeminiClient.init() timed out after %.1fs; closing stalled client", init_timeout)
                    with suppress(Exception):
                        await asyncio.wait_for(client.close(), timeout=5.0)
                    raise TimeoutError(f"GeminiClient.init() timed out after {init_timeout:.1f}s") from None
                except AuthError as error:
                    if classify_exception(error).error_code == "RATE_LIMITED":
                        raise
                    auth_reason = "GEMINI_SESSION_UNVERIFIED"
            active_client = client
            if auth_reason:
                active_client = await self._restore_browser_authentication(
                    client,
                    generation,
                    init_options,
                    auth_reason=auth_reason,
                    create_replacement=restore_auth,
                )
            replaced_old_client: Any = None
            with self._lock:
                if self._generation != generation or self._client is not client:
                    if active_client is not client:
                        with suppress(Exception):
                            await asyncio.wait_for(active_client.close(), timeout=5.0)
                    raise ClientInitializationResetError("client reset during initialization")
                if active_client is not client:
                    self._client = active_client
                    replaced_old_client = client
                self._initialized = True
                self._client_loop = asyncio.get_running_loop()
                self._auth_retry_failure = None
                self._auth_retry_inputs = None
                self._auth_retry_at = 0.0
            if replaced_old_client is not None:
                # Defer closing the previous live client so in-flight concurrent requests
                # finish cleanly instead of hitting closed sockets mid-turn.
                loop = asyncio.get_running_loop()
                loop.call_later(60.0, self._start_retirement_task, replaced_old_client, None)
            self.browser_auth_reason = None
            self._browser_retry_at = 0.0
            self._rejected_stale_cache_sig = None
            self._loaded_cache_stat = _verified_browser_session_cache_stat()
            abuse = extract_client_abuse_status(active_client)
            if abuse.get("checked") and abuse.get("is_clean") is False:
                from .browser_session_cache import clear_bootstrap_cache
                clear_bootstrap_cache()
                logger.error(
                    "⚠️ Gemini account abuse flag detected during init: status_code=%s signal=%s",
                    abuse.get("status_code"),
                    abuse.get("signal"),
                )
            logger.info("✅ GeminiClient 初始化完成！")
            return active_client
        except ClientAuthenticationRequired as error:
            self._remember_auth_failure(error, client, generation, attempt_inputs)
            with self._lock:
                current = self._generation == generation and self._client is client
            if current and not restore_auth:
                try:
                    await await_before_deadline(client.close(), timeout=5.0)
                except Exception:
                    # A late close must never retire a subsequently recovered
                    # connection on this same object. Keep the auth retry gate.
                    with self._lock:
                        if self._generation == generation and self._client is client:
                            self._generation += 1
                            self._client = None
                            self._initialized = False
                            self._client_loop = None
                            self._auth_retry_inputs = (self._generation, *attempt_inputs[1:])
            raise
        except Exception as error:
            if classify_exception(error).error_code == "RATE_LIMITED":
                self._remember_rate_limit()
                if not restore_auth:
                    with suppress(Exception):
                        await client.close()
                raise self._rate_limit_error() from None
            raise
        except asyncio.CancelledError:
            with self._lock:
                reset_superseded = self._generation != generation or self._client is not client
            if reset_superseded:
                raise ClientInitializationResetError("client reset during initialization") from None
            raise
        finally:
            with self._lock:
                if self._init_task is current_task:
                    self._init_task = None

    async def _restore_browser_authentication(
        self,
        client: Any,
        generation: int,
        options: dict[str, Any],
        *,
        auth_reason: str,
        create_replacement: bool = False,
    ) -> Any:
        """Reinitialize an undispatched client or build a verified replacement for a live client."""
        from gemini_webapi.exceptions import AuthError

        if not COOKIE_MANAGER_AVAILABLE or not browser_cookie_auto_load_enabled():
            reason = "BROWSER_COOKIE_AUTO_LOAD_DISABLED" if COOKIE_MANAGER_AVAILABLE else "BROWSER_COOKIE_DEPENDENCY_MISSING"
            raise ClientAuthenticationRequired(auth_reason=auth_reason, browser_auth_reason=reason)
        manager = get_cookie_manager()
        old_psid = os.environ.get("GEMINI_PSID", "")
        if not old_psid:
            raise ClientAuthenticationRequired(auth_reason=auth_reason)
        cookies: Dict[str, str] = {}
        resolved_source = "browser_chrome"
        from_disk_cache = False
        rotated_from_disk_cache = False
        target_psid = old_psid
        disk_sig = _verified_browser_session_cache_signature()
        published_payload: tuple[Dict[str, str], str] | None = None
        current_cookie_source = str(getattr(manager.get_cookie(), "source", "") or "")

        def generation_current() -> bool:
            with self._lock:
                current = (self._generation == generation and self._client is client
                           and os.environ.get("GEMINI_PSID", "") == old_psid)
            cached = _load_verified_browser_session_cache(allow_stale=True)
            cached_psid = cached[0].get("__Secure-1PSID", "") if cached else ""
            return (current and (not cached_psid or cached_psid == target_psid)
                    and (published_payload is None or cached == published_payload)
                    and _verified_browser_session_cache_signature() == disk_sig)

        disk_cached = _load_verified_browser_session_cache(allow_stale=True)
        if disk_cached is not None:
            disk_cookies, disk_source = disk_cached
            disk_psid = disk_cookies.get("__Secure-1PSID", "")
            disk_psidts = disk_cookies.get("__Secure-1PSIDTS", "")
            old_psidts = os.environ.get("GEMINI_PSIDTS", "")
            if (
                disk_psid == old_psid
                and (disk_sig is None or disk_sig != self._rejected_stale_cache_sig)
                and (
                    (disk_psidts and disk_psidts != old_psidts)
                    or (disk_sig is not None and disk_sig != self._loaded_cache_sig)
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
                and disk_sig != self._rejected_stale_cache_sig
                and disk_sig != self._loaded_cache_sig
                and _browser_session_source_matches(current_cookie_source, disk_source)
            ):
                fresh_disk = _load_verified_browser_session_cache(allow_stale=False)
                if (
                    fresh_disk is not None
                    and fresh_disk[0].get("__Secure-1PSID") == disk_psid
                    and _browser_session_source_matches(current_cookie_source, fresh_disk[1])
                ):
                    cookies = fresh_disk[0]
                    resolved_source = fresh_disk[1]
                    from_disk_cache = True
                    rotated_from_disk_cache = True
                    target_psid = disk_psid
                    logger.info(
                        "Reloading rotated verified browser session cache from disk source=%s",
                        resolved_source,
                    )
        if not from_disk_cache:
            from .services.browser_cookie_refresh import refresh_browser_cookies_on_demand
            cookie_source = str(getattr(manager.get_cookie(), "source", "") or "")
            refreshed = (await refresh_browser_cookies_on_demand(old_psid)
                         if cookie_source.startswith(("browser_", "browser_worker")) else None)
            if refreshed is not None:
                cookies, resolved_source, disk_sig = refreshed.cookies, refreshed.source, refreshed.signature
                published_payload = (cookies, resolved_source)
                from_disk_cache = True
        if not from_disk_cache:
            try:
                discovery = await asyncio.wait_for(
                    asyncio.to_thread(
                        manager.discover_browser_cookies, expected_psid=old_psid, **_configured_browser_profile(),
                    ),
                    timeout=60,
                )
            except Exception as error:
                if classify_exception(error).error_code == "RATE_LIMITED":
                    raise ClientRateLimited() from None
                self.browser_auth_reason = "BROWSER_COOKIE_AUTH_UNVERIFIED"
                raise ClientAuthenticationRequired(
                    auth_reason=auth_reason, browser_auth_reason=self.browser_auth_reason,
                ) from None
            if discovery.reason == "BROWSER_COOKIE_RATE_LIMITED":
                raise ClientRateLimited()
            cookies = discovery.cookies
            resolved_source = discovery.source or "browser_chrome"
        psid = cookies.get("__Secure-1PSID")
        if psid != target_psid or os.environ.get("GEMINI_PSID", "") != old_psid:
            self.browser_auth_reason = (
                "BROWSER_COOKIE_ACCOUNT_MISMATCH" if from_disk_cache else (discovery.reason or "BROWSER_COOKIE_ACCOUNT_MISMATCH")
            )
            if self.browser_auth_reason == "BROWSER_COOKIE_ACCESS_DENIED":
                stale_sig = self._loaded_cache_sig or disk_sig
                if stale_sig is not None:
                    self._rejected_stale_cache_sig = stale_sig
                self._browser_retry_at = time.monotonic() + 10
            raise ClientAuthenticationRequired(
                auth_reason=auth_reason, browser_auth_reason=self.browser_auth_reason,
            )
        if not generation_current():
            raise ClientInitializationResetError("credentials changed during initialization")
        assert client is not None
        if create_replacement:
            # Never close or mutate cookies on an already-dispatched live client while
            # concurrent gateway requests hold references to it. Initialize a fresh
            # candidate and only swap self._client after verification succeeds.
            target = self._build_client(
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
        prepare_browser_cookie_cache(force=True, preserve_verified_session_cache=True)
        init_timeout = max(5.0, float(os.environ.get("GEMINI_CLIENT_INIT_TIMEOUT_SECONDS", "45") or "45"))
        try:
            await await_before_deadline(target.init(**options), timeout=init_timeout)
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning("GeminiClient.init() during auth restore timed out after %.1fs", init_timeout)
            with suppress(Exception):
                await asyncio.wait_for(target.close(), timeout=5.0)
            raise TimeoutError(f"GeminiClient.init() timed out after {init_timeout:.1f}s") from None
        except AuthError as error:
            if create_replacement:
                with suppress(Exception):
                    await asyncio.wait_for(target.close(), timeout=5.0)
            if classify_exception(error).error_code == "RATE_LIMITED":
                raise
            if from_disk_cache and disk_sig is not None:
                self._rejected_stale_cache_sig = disk_sig
            raise ClientAuthenticationRequired(auth_reason="GEMINI_SESSION_UNVERIFIED") from None
        if _explicitly_unauthenticated(target):
            await target.close()
            if from_disk_cache and disk_sig is not None:
                self._rejected_stale_cache_sig = disk_sig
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
        if not manager.update_cookie(psid, cookies.get("__Secure-1PSIDTS", ""), source=resolved_source,
                                     extra_cookies=cookies, notify=False, guard=generation_current):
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
        self._loaded_cache_sig = _verified_browser_session_cache_signature()
        self._rejected_stale_cache_sig = None
        self.browser_auth_reason = None
        return target

    def _build_client(
        self,
        *,
        psid: Optional[str],
        psidts: str,
        extra_cookies: Optional[Dict[str, str]] = None,
    ) -> Any:
        try:
            from .thinking_client import ThinkingLevelGeminiClient
        except ImportError:
            raise ImportError("请先安装 gemini-webapi")

        proxy = get_configured_proxy()
        instance = ThinkingLevelGeminiClient(psid, psidts, proxy=proxy)
        if extra_cookies:
            prepare_browser_cookie_cache()
            instance.cookies = gemini_cookie_jar(extra_cookies)
            logger.info(f"已加载 {len(extra_cookies)} 个完整认证 Cookie")
        return instance

    def _create_client(self) -> None:
        """创建新的客户端实例"""
        validate_config()
        psid = os.environ.get("GEMINI_PSID")
        psidts = os.environ.get("GEMINI_PSIDTS", "")
        logger.info("正在初始化 GeminiClient...")
        self._client = self._build_client(psid=psid, psidts=psidts, extra_cookies=get_extra_cookies() or None)

    def reset(self) -> None:
        """Invalidate the current client and retire it without blocking the caller."""
        client, init_task, owner_loop = self._detach_current_client()
        self._schedule_retirement(client, init_task, owner_loop)
        logger.info("✅ 客户端已重置")

    async def reset_async(self) -> None:
        """Invalidate the current client and wait until it is retired."""
        client, init_task, owner_loop = self._detach_current_client()
        if client is not None:
            current_loop = asyncio.get_running_loop()
            if owner_loop is not None and owner_loop is not current_loop and owner_loop.is_running():
                retirement = asyncio.run_coroutine_threadsafe(
                    self._retire_client(client, init_task),
                    owner_loop,
                )
                await asyncio.wrap_future(retirement)
            else:
                await self._retire_client(client, init_task)
        logger.info("✅ 客户端已重置")

    def _detach_current_client(
        self,
    ) -> tuple[Optional[Any], Optional[asyncio.Task[Any]], Optional[asyncio.AbstractEventLoop]]:
        """Atomically detach one generation so stale initialization cannot publish."""
        with self._lock:
            client = self._client
            init_task = self._init_task
            owner_loop = init_task.get_loop() if init_task is not None else self._client_loop
            self._generation += 1
            self._client = None
            self._initialized = False
            self._init_task = None
            self._client_loop = None
            self._auth_retry_failure = None
            self._auth_retry_inputs = None
            self._auth_retry_at = 0.0
        return client, init_task, owner_loop

    def _schedule_retirement(
        self,
        client: Optional[Any],
        init_task: Optional[asyncio.Task[Any]],
        owner_loop: Optional[asyncio.AbstractEventLoop],
    ) -> None:
        if client is None:
            return

        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        target_loop = owner_loop if owner_loop is not None and owner_loop.is_running() else current_loop
        if target_loop is None:
            asyncio.run(self._retire_client(client, init_task))
            return

        if target_loop is current_loop:
            self._start_retirement_task(client, init_task)
        else:
            target_loop.call_soon_threadsafe(self._start_retirement_task, client, init_task)

    def _start_retirement_task(self, client: Any, init_task: Optional[asyncio.Task[Any]]) -> None:
        task = asyncio.create_task(self._retire_client(client, init_task), name="gemini-client-retire")
        with self._lock:
            self._retirement_tasks.add(task)
        task.add_done_callback(self._retirement_done)

    def _retirement_done(self, task: asyncio.Task[None]) -> None:
        with self._lock:
            self._retirement_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.warning("关闭旧 GeminiClient 失败 error_type=%s", type(error).__name__)

    async def _retire_client(self, client: Any, init_task: Optional[asyncio.Task[Any]]) -> None:
        if init_task is not None and init_task is not asyncio.current_task():
            if not init_task.done():
                init_task.cancel()
                try:
                    await init_task
                except (asyncio.CancelledError, ClientInitializationResetError):
                    pass
                except Exception as error:
                    logger.debug("被重置的 GeminiClient 初始化已失败 error_type=%s", type(error).__name__)
            else:
                try:
                    init_task.result()
                except (asyncio.CancelledError, ClientInitializationResetError):
                    pass
                except Exception as error:
                    logger.debug("被重置的 GeminiClient 初始化已失败 error_type=%s", type(error).__name__)

        close = getattr(client, "close", None)
        if not callable(close):
            return
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception as error:
            logger.warning("关闭旧 GeminiClient 失败 error_type=%s", type(error).__name__)

from .browser_session_cache import (  # noqa: F401, E402
    Callable as Callable,
    Iterator as Iterator,
    Path as Path,
    _STALE_BROWSER_SESSION_TTL_SECONDS as _STALE_BROWSER_SESSION_TTL_SECONDS,
    _VERIFIED_BROWSER_SESSION_FILENAME as _VERIFIED_BROWSER_SESSION_FILENAME,
    _VERIFIED_BROWSER_SESSION_TTL_SECONDS as _VERIFIED_BROWSER_SESSION_TTL_SECONDS,
    _default_verified_browser_session_dir as _default_verified_browser_session_dir,
    contextmanager as contextmanager,
    invalidate_verified_browser_session_cache as invalidate_verified_browser_session_cache,
)
