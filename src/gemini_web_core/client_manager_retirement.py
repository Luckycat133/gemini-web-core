from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any, Optional

from .client_manager_models import ClientInitializationResetError

logger = logging.getLogger(__name__)


class ClientManagerRetirementMixin:
    """Client detachment and asynchronous retirement helpers."""

    _client: Optional[Any] = None
    _initialized: bool = False
    _init_task: Optional[asyncio.Task[Any]] = None
    _client_loop: Optional[asyncio.AbstractEventLoop] = None
    _generation: int = 0
    _auth_retry_failure: Optional[tuple[Optional[str], Optional[str]]] = None
    _auth_retry_inputs: Optional[tuple[int, str, Optional[str]]] = None
    _auth_retry_at: float = 0.0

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
            self._last_cache_stat_check_at = 0.0
            self._last_cache_stat_path = None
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
