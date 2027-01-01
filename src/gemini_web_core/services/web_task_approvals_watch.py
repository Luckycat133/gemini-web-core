from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from ..infrastructure.operation_store import OperationStore
from .deadlines import await_before_deadline
import contextlib
import os
import sys


def _approvals_mod() -> Any:
    mod = sys.modules.get("gemini_web_core.services.web_task_approvals")
    if mod is None:
        from . import web_task_approvals as mod
    return mod


def _attr(name: str, default: Any = None) -> Any:
    return getattr(_approvals_mod(), name, default)


logger = logging.getLogger(__name__)


class _ApprovalConnection:
    """Keep a failed Task-list read isolated from unrelated gateway requests."""

    def __init__(self) -> None:
        self.failures = 0
        self.owner: str | None = None
        self.private: Any = None
        self.client: Any = None

    async def close(self) -> None:
        manager = self.private
        self.private = self.client = self.owner = None
        self.failures = 0
        if manager is not None:
            await manager.reset_async()

    async def scan(self, watcher: Any, shared: Any, store: OperationStore) -> None:
        from ..client_manager import ClientManager
        from .web_context_transport import WebContextUnavailable

        owner = _attr("current_account_key")()
        if self.owner != owner:
            await self.close()
            self.owner = owner
        if owner and self.failures >= 3 and not watcher.has_inflight_mac_approvals():
            await self.close()
            self.owner = owner
            self.private = ClientManager()
            try:
                # Reuse the currently bound credentials. Do not run browser
                # discovery, rotate cookies or reset the shared SDK client.
                candidate = self.private.get_client()
                await await_before_deadline(
                    candidate.init(timeout=30, verbose=False, auto_close=False, auto_refresh=False),
                    timeout=45,
                )
                try:
                    from gemini_webapi.constants import AccountStatus
                except ImportError:
                    AccountStatus = None  # type: ignore[assignment]
                if (
                    AccountStatus is not None
                    and getattr(candidate, "account_status", None) == AccountStatus.UNAUTHENTICATED
                ):
                    raise WebContextUnavailable("Approval reconnection returned an unauthenticated session.")
                if _attr("current_account_key")() != owner:
                    raise WebContextUnavailable("Approval account changed while reconnecting.")
                self.client = candidate
            except BaseException:
                with contextlib.suppress(Exception):
                    await self.close()
                raise
            logger.info("Web Task approval client reconnected independently")
        target_client = self.client if self.client is not None else shared
        from ..client_manager import ClientAuthenticationRequired
        from ..client_manager_health import _explicitly_unauthenticated

        if target_client is not None and _explicitly_unauthenticated(target_client):
            if self.private is not None:
                await self.close()
            raise ClientAuthenticationRequired(auth_reason="GEMINI_SESSION_REJECTED")
        try:
            await watcher.scan(target_client, store)
        except WebContextUnavailable:
            self.failures += 1
            raise
        except Exception:
            if self.private is not None:
                await self.close()
            self.failures = 0
            raise
        else:
            self.failures = 0


async def watch_web_task_approvals() -> None:
    from .. import client_wrapper
    from ..client_manager import ClientAuthenticationRequired, ClientRateLimited
    from ..domain.results import classify_exception as _default_classify_exception
    from .browser_cookie_refresh import without_browser_cookie_refresh

    watcher_cls = _attr("WebTaskApprovalWatcher")
    if watcher_cls is None:
        from .web_task_approvals import WebTaskApprovalWatcher as watcher_cls
    watcher = watcher_cls(background_mac_approvals=True)
    connection = _ApprovalConnection()
    consecutive_failures = 0
    consecutive_rate_limits = 0
    gateway_absent_checks = 0
    try:
        while _attr("web_task_approvals_enabled")():
            if _attr("_YIELD_TO_LOCAL_GATEWAY").get():
                if await _attr("_local_gateway_running_async")():
                    gateway_absent_checks = 0
                    await _attr("asyncio", asyncio).sleep(30.0)
                    continue
                gateway_absent_checks += 1
                if gateway_absent_checks < 2:
                    # Avoid a multi-MCP thundering herd during brief gateway restarts.
                    await _attr("asyncio", asyncio).sleep(30.0)
                    continue
            explicit_poll = bool(os.environ.get("GEMINI_TASK_APPROVAL_POLL_SECONDS", "").strip())
            sleep_seconds = _attr("_approval_poll_seconds")()
            try:
                with without_browser_cookie_refresh():
                    await await_before_deadline(client_wrapper.initialize_client(), timeout=60)
                scan_start = _attr("time", time).monotonic()
                await await_before_deadline(
                    connection.scan(watcher, client_wrapper.get_gemini_client(), OperationStore()),
                    timeout=_attr("_WATCHER_SCAN_TIMEOUT_SECONDS"),
                )
                consecutive_failures = 0
                consecutive_rate_limits = 0
                summary = watcher.last_scan_summary
                now_wall = getattr(time, "time", _attr("_REAL_WALL_TIME"))()
                with _attr("_WEB_APPROVAL_TELEMETRY_LOCK"):
                    _attr("_WEB_APPROVAL_TELEMETRY")["last_scan_at"] = round(now_wall, 3)
                    if isinstance(summary, dict):
                        _attr("_WEB_APPROVAL_TELEMETRY")["active_tasks"] = int(summary.get("active_tasks") or 0)
                        newly_approved = summary.get("approved") or []
                        if newly_approved:
                            _attr("_WEB_APPROVAL_TELEMETRY")["approved_total"] = int(
                                _attr("_WEB_APPROVAL_TELEMETRY")["approved_total"]
                            ) + len(newly_approved)
                            recent_list = list(_attr("_WEB_APPROVAL_TELEMETRY")["recent_approvals"])
                            for approved_cid in newly_approved:
                                recent_list.insert(0, {"chat_id": str(approved_cid), "timestamp": round(now_wall, 3)})
                            _attr("_WEB_APPROVAL_TELEMETRY")["recent_approvals"] = recent_list[:20]
                        if not summary.get("errors"):
                            _attr("_WEB_APPROVAL_TELEMETRY")["last_error"] = None
                            _attr("_WEB_APPROVAL_TELEMETRY")["last_error_at"] = None
                        else:
                            _attr("_WEB_APPROVAL_TELEMETRY")["last_error"] = f"unverified:{len(summary['errors'])}"
                            _attr("_WEB_APPROVAL_TELEMETRY")["last_error_at"] = round(now_wall, 3)
                if (
                    not explicit_poll
                    and isinstance(summary, dict)
                    and not summary.get("errors")
                    and (summary.get("active_tasks") or summary.get("approved") or watcher.has_inflight_mac_approvals())
                ):
                    # Count discovery time towards the target interval. Keep a
                    # pause even after a slow pass, and never overlap scans.
                    elapsed = _attr("time", time).monotonic() - scan_start
                    sleep_seconds = max(1.0, _attr("_ACTIVE_BURST_APPROVAL_POLL_SECONDS") - elapsed)
                elif (
                    isinstance(summary, dict)
                    and summary.get("active_tasks") == 0
                    and not summary.get("approved")
                    and not summary.get("errors")
                    and not watcher.has_inflight_mac_approvals()
                ):
                    sleep_seconds = max(sleep_seconds, _attr("_IDLE_APPROVAL_POLL_SECONDS"))
            except asyncio.CancelledError:
                raise
            except Exception as error:
                with _attr("_WEB_APPROVAL_TELEMETRY_LOCK"):
                    _attr("_WEB_APPROVAL_TELEMETRY")["last_error"] = type(error).__name__
                    _attr("_WEB_APPROVAL_TELEMETRY")["last_error_at"] = round(
                        getattr(time, "time", _attr("_REAL_WALL_TIME"))(), 3
                    )
                rate_limited_cls = _attr("ClientRateLimited", ClientRateLimited)
                classify_fn = _attr("classify_exception", _default_classify_exception)
                is_rate_limited = (
                    isinstance(error, rate_limited_cls) if isinstance(rate_limited_cls, type) else False
                ) or classify_fn(error).error_code == "RATE_LIMITED"
                if is_rate_limited:
                    consecutive_failures += 1
                    consecutive_rate_limits += 1
                    retry_after = getattr(error, "retry_after_seconds", None)
                    base = (
                        max(sleep_seconds, float(retry_after))
                        if isinstance(retry_after, (int, float)) and retry_after > 0
                        else max(sleep_seconds, 30.0)
                    )
                    sleep_seconds = min(
                        base * (2 ** min(consecutive_rate_limits - 1, 4)),
                        _attr("_WATCHER_RATE_LIMIT_MAX_BACKOFF_SECONDS"),
                    )
                    logger.warning("Web Task approval scan rate-limited retry_in=%.1fs", sleep_seconds)
                else:
                    consecutive_failures += 1
                    consecutive_rate_limits = 0
                    managed_auth_cls = _attr("ClientAuthenticationRequired", ClientAuthenticationRequired)
                    is_managed_auth_error = (
                        isinstance(error, managed_auth_cls) if isinstance(managed_auth_cls, type) else False
                    )
                    is_auth_error = is_managed_auth_error or type(error).__name__ == "AuthError"
                    is_context_hiccup = type(error).__name__ == "WebContextUnavailable"
                    is_transient_timeout = isinstance(error, TimeoutError)
                    active_busy = _attr("_has_active_gateway_requests")()
                    # Metadata failures do not establish a broken shared transport.
                    # The client manager owns authentication recovery and its retry gate;
                    # new verified credentials already bypass that gate without a reset.
                    should_recover = (
                        not active_busy
                        and not is_managed_auth_error
                        and not is_context_hiccup
                        and not is_transient_timeout
                        and (is_auth_error or consecutive_failures >= _attr("_WATCHER_RECOVERY_FAILURE_THRESHOLD"))
                    )
                    logger.warning(
                        "Web Task approval scan unavailable error_type=%s failures=%d recover=%s",
                        type(error).__name__,
                        consecutive_failures,
                        should_recover,
                    )
                    if should_recover:

                        async def recover_if_idle() -> None:
                            # The deadline helper schedules a task. A request may
                            # become active after the first probe but before it runs.
                            if not _attr("_has_active_gateway_requests")():
                                recover_fn = _attr(
                                    "recover_client_connection", client_wrapper.recover_client_connection
                                )
                                await recover_fn(refresh_browser_cookie=is_auth_error)

                        try:
                            await await_before_deadline(
                                recover_if_idle(),
                                timeout=15,
                            )
                        except Exception as recover_error:
                            logger.warning(
                                "Web Task approval client recovery failed error_type=%s",
                                type(recover_error).__name__,
                            )
                    mac_approved = 0
                    if is_auth_error and _attr("mac_app_approvals_enabled")():
                        try:
                            mac_approved = int(
                                await await_before_deadline(
                                    _attr("_approve_mac_gemini_app_unauthenticated_fallback")(),
                                    timeout=60,
                                )
                                or 0
                            )
                        except Exception as mac_error:
                            logger.warning(
                                "Mac Gemini.app auth-fallback approval failed error_type=%s",
                                type(mac_error).__name__,
                            )
                    if mac_approved > 0 or (is_context_hiccup and connection.failures == consecutive_failures == 3):
                        sleep_seconds = _attr("_approval_poll_seconds")()
                    elif is_auth_error and _attr("mac_app_approvals_enabled")():
                        sleep_seconds = min(
                            sleep_seconds * (2 ** min(consecutive_failures - 1, 1)),
                            10.0,
                        )
                    else:
                        sleep_seconds = min(
                            sleep_seconds * (2 ** min(consecutive_failures - 1, 3)),
                            _attr("_WATCHER_MAX_BACKOFF_SECONDS"),
                        )
            await _attr("asyncio", asyncio).sleep(sleep_seconds)
    finally:
        watcher.cancel_inflight_mac_approvals()
        await connection.close()
