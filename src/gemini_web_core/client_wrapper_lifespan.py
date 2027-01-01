"""Server lifespan, deferred cleanup draining, and shutdown hooks for client_wrapper."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import signal
import sys
import time
from contextlib import asynccontextmanager, suppress
from typing import Any

import anyio

logger = logging.getLogger("gemini_web_core.client_wrapper")

_GATEWAY_CLEANUP_GRACE_SECONDS = 120.0
_maintenance_hooks: list[Any] = []
_shutdown_hooks: list[Any] = []


def _cw_mod() -> Any:
    mod = sys.modules.get("gemini_web_core.client_wrapper")
    if mod is not None:
        return mod
    from . import client_wrapper as _mod

    return _mod


async def _drain_due_cleanup() -> None:
    from .services.web_task_approvals import local_gateway_running

    cw = _cw_mod()
    cw.cleanup_expired_sessions()
    pending = cw._cleanup_manager.list_pending_cleanup()
    grace = cw._GATEWAY_CLEANUP_GRACE_SECONDS if local_gateway_running() else 0.0
    cutoff = time.time() - grace
    if not any(task.delete_at <= cutoff for task in pending.values()):
        return
    try:
        await cw.cleanup_due_remote_chats()
    except Exception as error:
        logger.warning("Deferred cleanup could not run error_type=%s", type(error).__name__)


def register_maintenance_hook(hook: Any) -> None:
    """Register an optional async/sync maintenance callback invoked during server_lifespan."""
    if hook not in _maintenance_hooks:
        _maintenance_hooks.append(hook)


def register_shutdown_hook(hook: Any) -> None:
    """Register an optional async/sync shutdown callback invoked during server_lifespan teardown."""
    if hook not in _shutdown_hooks:
        _shutdown_hooks.append(hook)


def _parent_process_gone(initial_ppid: int) -> bool:
    """Return True when a POSIX stdio MCP server has been reparented after parent exit."""
    if os.name != "posix" or initial_ppid <= 1 or os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return os.getppid() != initial_ppid


@asynccontextmanager
async def server_lifespan(_server: Any):
    """Resume durable cleanup while serving and finish active sessions on exit."""
    from .services.web_task_approvals import (
        _YIELD_TO_LOCAL_GATEWAY,
        watch_web_task_approvals,
        web_task_approvals_enabled,
    )

    cw = _cw_mod()
    initial_ppid = os.getppid()

    async def maintain() -> None:
        while True:
            if cw._parent_process_gone(initial_ppid):
                logger.warning("Parent process %s exited; terminating orphaned gemini-web-mcp", initial_ppid)
                os.kill(os.getpid(), signal.SIGTERM)
                return
            try:
                for hook in tuple(_maintenance_hooks):
                    outcome = hook()
                    if inspect.isawaitable(outcome):
                        await outcome
                await cw._drain_due_cleanup()
            except Exception as error:
                logger.warning("Cleanup queue remains unverified error_type=%s", type(error).__name__)
            await asyncio.sleep(30)

    maintenance = asyncio.create_task(maintain())
    approval_watch = None
    # Keep Web Task auto-approval owned by a single singleton process (com.gemini-web-mcp.gateway
    # or explicit `gemini-web-cli approve-tasks`). Long-lived stdio MCP server children spawned by
    # desktop apps must not run stale duplicate approval watchers unless explicitly opted in.
    mcp_watcher_opt_in = os.environ.get("GEMINI_MCP_WEB_APPROVAL_WATCHER", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if mcp_watcher_opt_in and web_task_approvals_enabled():
        token = _YIELD_TO_LOCAL_GATEWAY.set(True)
        try:
            approval_watch = asyncio.create_task(watch_web_task_approvals())
        finally:
            _YIELD_TO_LOCAL_GATEWAY.reset(token)
    try:
        yield {}
    finally:
        maintenance.cancel()
        if approval_watch is not None:
            approval_watch.cancel()
        # Stdio EOF normally cancels the serving scope; shield finalization so
        # a short-lived caller cannot discard its non-retained conversations.
        with anyio.CancelScope(shield=True):
            deadline = asyncio.get_running_loop().time() + 30
            try:
                with suppress(asyncio.CancelledError):
                    await _await_shutdown_step(maintenance, deadline)
                if approval_watch is not None:
                    with suppress(asyncio.CancelledError):
                        await _await_shutdown_step(approval_watch, deadline)
                for hook in tuple(_shutdown_hooks):
                    if asyncio.get_running_loop().time() >= deadline:
                        break
                    outcome = hook()
                    if inspect.isawaitable(outcome):
                        await _await_shutdown_step(outcome, deadline)
                if asyncio.get_running_loop().time() < deadline:
                    await _await_shutdown_step(
                        cw._lifecycle_service.reset_all(delete_callback=cw.delete_remote_chat_result),
                        deadline,
                    )
                if asyncio.get_running_loop().time() < deadline:
                    await _await_shutdown_step(cw._drain_due_cleanup(), deadline)
            except Exception as error:
                logger.warning("Shutdown cleanup remains unverified error_type=%s", type(error).__name__)
            finally:
                if asyncio.get_running_loop().time() < deadline:
                    await _await_shutdown_step(cw._client_manager.reset_async(), deadline)


async def _await_shutdown_step(awaitable: Any, deadline: float) -> bool:
    """Honor one shared deadline even if an upstream coroutine ignores cancel."""
    task = asyncio.ensure_future(awaitable)
    remaining = max(0.0, deadline - asyncio.get_running_loop().time())
    done, _ = await asyncio.wait({task}, timeout=remaining)
    if done:
        await task
        return True
    task.cancel()

    def consume(finished: asyncio.Future[Any]) -> None:
        with suppress(BaseException):
            finished.result()

    task.add_done_callback(consume)
    logger.warning("Shutdown deadline reached; cleanup remains in the durable queue")
    return False
