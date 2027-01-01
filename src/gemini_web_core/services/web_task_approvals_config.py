"""Configuration, gateway probe, and telemetry helpers for Web Task approvals."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import ContextVar
import math
import os
import socket
import sys
import threading
import time
from typing import Any

from ..infrastructure.task_confirmation import prefer_conversation_allow


def task_auto_approve_enabled() -> bool:
    return os.environ.get("GEMINI_TASK_AUTO_APPROVE", "true").strip().lower() not in {"false", "0", "no", "off"}


_SUBAGENT_PARENT_SCAN_LIMIT = 20
_RECENT_COMPLETED_SUBAGENT_SCAN_LIMIT = 3
_ACTIVE_BURST_APPROVAL_POLL_SECONDS = 2.0
_DEFAULT_APPROVAL_POLL_SECONDS = 3.0
_IDLE_APPROVAL_POLL_SECONDS = 8.0
_WATCHER_SCAN_TIMEOUT_SECONDS = 120.0
_WATCHER_RECOVERY_FAILURE_THRESHOLD = 2
_WATCHER_MAX_BACKOFF_SECONDS = 30.0
_WATCHER_RATE_LIMIT_MAX_BACKOFF_SECONDS = 300.0
_YIELD_TO_LOCAL_GATEWAY: ContextVar[bool] = ContextVar("_YIELD_TO_LOCAL_GATEWAY", default=False)
_ACTIVE_REQUEST_PROBE: Callable[[], bool] | None = None


def register_active_request_probe(probe: Callable[[], bool] | None) -> None:
    """Register a callback indicating active HTTP gateway requests are in flight."""
    global _ACTIVE_REQUEST_PROBE
    _ACTIVE_REQUEST_PROBE = probe


def _has_active_gateway_requests() -> bool:
    probe = _ACTIVE_REQUEST_PROBE
    if probe is None:
        return False
    try:
        return bool(probe())
    except Exception:
        return True


def _approval_poll_seconds() -> float:
    raw = os.environ.get("GEMINI_TASK_APPROVAL_POLL_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_APPROVAL_POLL_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return _DEFAULT_APPROVAL_POLL_SECONDS
    if not math.isfinite(parsed) or parsed <= 0:
        return _DEFAULT_APPROVAL_POLL_SECONDS
    return max(2.0, parsed)


_GATEWAY_PROBE_CACHE_TTL_SECONDS = 0.5
_GATEWAY_PROBE_CACHE_LOCK = threading.Lock()
_GATEWAY_PROBE_CACHE: tuple[int, float, bool] | None = None


async def _local_gateway_running_async() -> bool:
    facade = sys.modules.get("gemini_web_core.services.web_task_approvals")
    probe = (
        getattr(facade, "local_gateway_running", local_gateway_running) if facade is not None else local_gateway_running
    )
    return await asyncio.to_thread(probe)


def local_gateway_running() -> bool:
    """Return True when the persistent local HTTP gateway (default 127.0.0.1:18090) is listening."""
    if os.environ.get("GEMINI_TASK_WEB_APPROVALS_FORCE", "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    raw_port = os.environ.get("GEMINI_API_PORT", "").strip()
    try:
        port = int(raw_port) if raw_port else 18090
    except ValueError:
        port = 18090
    now = time.monotonic()
    global _GATEWAY_PROBE_CACHE
    with _GATEWAY_PROBE_CACHE_LOCK:
        cached = _GATEWAY_PROBE_CACHE
        if cached is not None and cached[0] == port and (now - cached[1]) < _GATEWAY_PROBE_CACHE_TTL_SECONDS:
            return cached[2]
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.15):
            running = True
    except OSError:
        running = False
    with _GATEWAY_PROBE_CACHE_LOCK:
        _GATEWAY_PROBE_CACHE = (port, time.monotonic(), running)
    return running


_REAL_WALL_TIME = time.time
_WEB_TASK_APPROVALS_OVERRIDE: bool | None = None
_PREFER_CONVERSATION_ALLOW_OVERRIDE: bool | None = None
_WEB_APPROVAL_TELEMETRY_LOCK = threading.Lock()
_WEB_APPROVAL_TELEMETRY: dict[str, Any] = {
    "last_scan_at": None,
    "active_tasks": 0,
    "approved_total": 0,
    "recent_approvals": [],
    "last_error": None,
    "last_error_at": None,
}


def set_web_task_approvals_enabled(enabled: bool | None) -> bool:
    """Dynamically override Web Task auto-approval without restarting the process."""
    global _WEB_TASK_APPROVALS_OVERRIDE
    _WEB_TASK_APPROVALS_OVERRIDE = None if enabled is None else bool(enabled)
    return web_task_approvals_enabled()


def set_task_prefer_conversation_allow(enabled: bool) -> bool:
    """Toggle conversation-scoped Web Task approval ('Allow in this conversation') at runtime."""
    global _PREFER_CONVERSATION_ALLOW_OVERRIDE
    _PREFER_CONVERSATION_ALLOW_OVERRIDE = bool(enabled)
    return _PREFER_CONVERSATION_ALLOW_OVERRIDE


def web_task_approval_status_snapshot() -> dict[str, Any]:
    """Return a sanitized live snapshot of the Web Task auto-approval watcher."""
    facade = sys.modules.get("gemini_web_core.services.web_task_approvals")
    enabled_fn = (
        getattr(facade, "web_task_approvals_enabled", web_task_approvals_enabled)
        if facade is not None
        else web_task_approvals_enabled
    )
    with _WEB_APPROVAL_TELEMETRY_LOCK:
        return {
            "enabled": enabled_fn(),
            "prefer_conversation_allow": (
                _PREFER_CONVERSATION_ALLOW_OVERRIDE
                if _PREFER_CONVERSATION_ALLOW_OVERRIDE is not None
                else prefer_conversation_allow()
            ),
            "last_scan_at": _WEB_APPROVAL_TELEMETRY["last_scan_at"],
            "active_tasks": int(_WEB_APPROVAL_TELEMETRY["active_tasks"]),
            "approved_total": int(_WEB_APPROVAL_TELEMETRY["approved_total"]),
            "recent_approvals": [
                dict(entry) if isinstance(entry, dict) else entry
                for entry in _WEB_APPROVAL_TELEMETRY["recent_approvals"]
            ],
            "last_error": _WEB_APPROVAL_TELEMETRY["last_error"],
            "last_error_at": _WEB_APPROVAL_TELEMETRY["last_error_at"],
        }


def web_task_approvals_enabled() -> bool:
    if _WEB_TASK_APPROVALS_OVERRIDE is not None:
        return _WEB_TASK_APPROVALS_OVERRIDE
    return task_auto_approve_enabled() and os.environ.get("GEMINI_TASK_WEB_APPROVALS", "true").strip().lower() not in {
        "false",
        "0",
        "no",
        "off",
    }


def mac_app_approvals_enabled() -> bool:
    return sys.platform == "darwin" and os.environ.get("GEMINI_TASK_MAC_APP_APPROVALS", "true").strip().lower() not in {
        "false",
        "0",
        "no",
        "off",
    }


def mac_app_restore_tab_enabled() -> bool:
    return os.environ.get("GEMINI_MAC_APP_RESTORE_TAB", "false").strip().lower() in {"true", "1", "yes", "on"}
