"""Helper mixins for ThinkingLevelGeminiClient transport, bootstrap, and media parsing."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import uuid
from contextlib import suppress
from typing import Any

import orjson
from curl_cffi.requests import AsyncSession
from gemini_webapi.constants import BROWSER_TYPE, DEFAULT_LANGUAGE, DEFAULT_PUSH_ID, Endpoint, MODEL_HEADER_KEY
from gemini_webapi.exceptions import TimeoutError as SDKTimeoutError

from . import thinking_request_options as _tro
from .browser_session_cache import clear_bootstrap_cache, load_bootstrap_cache, save_bootstrap_cache
from .infrastructure.rpc_contracts import (
    VideoTransportChanged,
    WebWorkflowTransportChanged,
)
from .services.resilience import persist_client_quota_snapshot

logger = logging.getLogger(__name__)


def _tc():
    from . import thinking_client as tc

    return tc


class ThinkingClientHelpersMixin:
    """Extracted helpers for bootstrap cache init, RPC transport, and candidate parsing."""

    async def _init_rpc(self, *args: Any, **kwargs: Any) -> Any:
        tc = _tc()
        return await tc.GeminiClient._init_rpc(self, *args, **kwargs)  # type: ignore[attr-defined]

    async def _batch_execute(self, *args: Any, **kwargs: Any) -> Any:
        tc = _tc()
        max_attempts = 2
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            try:
                return await tc.GeminiClient._batch_execute(self, *args, **kwargs)  # type: ignore[attr-defined]
            except Exception as exc:
                last_exc = exc
                if attempt + 1 >= max_attempts or not self._is_transient_rpc_error(exc):
                    raise
                await asyncio.sleep(0.25 * (attempt + 1))
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _is_transient_rpc_error(exc: Exception) -> bool:
        if isinstance(exc, (SDKTimeoutError, asyncio.TimeoutError, ConnectionError, OSError)):
            return True
        msg = str(exc).lower()
        return any(k in msg for k in ("timed out", "timeout", "connection reset", "broken pipe", "503", "429"))

    async def _init_with_bootstrap_cache(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> bool:
        tc = _tc()
        use_bootstrap_cache = bool(kwargs.pop("use_bootstrap_cache", True))
        fresh_env = os.environ.get("GEMINI_API_FRESH_INIT", "").strip().lower() in {"1", "true", "yes"}
        auto_refresh = bool(kwargs.get("auto_refresh", True))
        already_used_cache = bool(getattr(self, "_bootstrap_cache_used", False))
        pre_init_cookies = dict(getattr(self, "cookies", {}) or {})
        if use_bootstrap_cache and not fresh_env and not already_used_cache and not getattr(self, "_running", False):
            cached = load_bootstrap_cache(pre_init_cookies)
            if cached is not None:
                timeout = float(kwargs.get("timeout", 450))
                impersonate = kwargs.get("impersonate", BROWSER_TYPE)
                self.verbose = bool(kwargs.get("verbose", False))  # type: ignore[attr-defined]
                self.watchdog_timeout = float(kwargs.get("watchdog_timeout", 120))  # type: ignore[attr-defined]
                self.impersonate = impersonate  # type: ignore[attr-defined]
                client: Any = AsyncSession(
                    cookies=self.cookies,  # type: ignore[attr-defined]
                    proxy=self.proxy,  # type: ignore[attr-defined]
                    timeout=timeout,
                    impersonate=impersonate,
                    verify=self.kwargs.get("verify", True),  # type: ignore[attr-defined]
                )
                self.client = client  # type: ignore[attr-defined]
                self._cookie_source = "bootstrap_cache"  # type: ignore[attr-defined]
                self.access_token = cached["access_token"]  # type: ignore[attr-defined]
                self.build_label = cached["build_label"]  # type: ignore[attr-defined]
                self.session_id = cached["session_id"]  # type: ignore[attr-defined]
                self.language = cached.get("language") or DEFAULT_LANGUAGE  # type: ignore[attr-defined]
                self.push_id = cached.get("push_id") or DEFAULT_PUSH_ID  # type: ignore[attr-defined]
                self._abuse_status = dict(cached["abuse_status"])  # type: ignore[attr-defined]
                self._running = True  # type: ignore[attr-defined]
                self._sessionid = str(uuid.uuid4()).upper()  # type: ignore[attr-defined]
                self._reqid = random.randint(10000, 99999)  # type: ignore[attr-defined]
                self.timeout = timeout  # type: ignore[attr-defined]
                self.auto_close = bool(kwargs.get("auto_close", False))  # type: ignore[attr-defined]
                self.close_delay = float(kwargs.get("close_delay", 450))  # type: ignore[attr-defined]
                self.auto_refresh = auto_refresh  # type: ignore[attr-defined]
                self.refresh_interval = float(kwargs.get("refresh_interval", 600))  # type: ignore[attr-defined]
                self._bootstrap_cache_used = True  # type: ignore[attr-defined]
                self._install_thinking_transport()  # type: ignore[attr-defined]
                if auto_refresh and hasattr(self, "_refresh_task"):
                    with suppress(Exception):
                        refresh_fn = getattr(self, "start_auto_refresh", None)
                        if callable(refresh_fn):
                            refresh_fn()
                logger.info("Reused warm bootstrap session cache (skipped redundant homepage/bootstrap RPCs).")
                return True

        await tc.GeminiClient.init(self, *args, **kwargs)
        self._install_thinking_transport()  # type: ignore[attr-defined]
        abuse = getattr(self, "_abuse_status", None)
        if isinstance(abuse, dict) and abuse.get("is_clean") is True:
            with suppress(Exception):
                save_bootstrap_cache(
                    pre_init_cookies,
                    access_token=str(getattr(self, "access_token", "") or ""),
                    build_label=str(getattr(self, "build_label", "") or ""),
                    session_id=str(getattr(self, "session_id", "") or ""),
                    language=str(getattr(self, "language", "") or "zh-CN"),
                    push_id=str(getattr(self, "push_id", "") or ""),
                    abuse_status=abuse,
                )
        elif isinstance(abuse, dict) and abuse.get("is_clean") is False:
            with suppress(Exception):
                clear_bootstrap_cache()
        with suppress(Exception):
            persist_client_quota_snapshot(self)
        return False

    def _install_thinking_transport_impl(self) -> None:
        session = self.client  # type: ignore[attr-defined]
        if not session or getattr(session, "_mcp_thinking_stream", False):
            return

        stream = session.stream

        def stream_with_thinking(method: str, url: str, *args: Any, **kwargs: Any):
            request = _tro._web_request.get()
            data = kwargs.get("data")
            if (
                request
                and (
                    request.image_generation or request.music_generation or request.task_generation or request.notebooks
                )
                and url == Endpoint.GENERATE
                and not isinstance(data, dict)
            ):
                raise WebWorkflowTransportChanged("Web workflow request is unavailable.")
            if request and request.video_generation and url == Endpoint.GENERATE and not isinstance(data, dict):
                raise VideoTransportChanged("Video generation transport request is unavailable")
            if request and url == Endpoint.GENERATE and isinstance(data, dict):
                kwargs["data"] = _tro.inject_web_request_options(data, request)
                headers = dict(kwargs.get("headers") or {})
                if request.thinking_level_id is not None:
                    raw_header = headers.get(MODEL_HEADER_KEY)
                    if raw_header is None:
                        if request.thinking_level_id == 4:
                            raise ValueError("Thinking-level model header is unavailable.")
                    else:
                        try:
                            model_header = orjson.loads(raw_header)
                            if (
                                not isinstance(model_header, list)
                                or len(model_header) < 17
                                or type(model_header[-3]) is not int
                                or type(model_header[-2]) is not int
                                or not isinstance(model_header[-1], str)
                            ):
                                raise ValueError
                            if model_header[-2] != request.thinking_level_id:
                                model_header[-2] = request.thinking_level_id
                                headers[MODEL_HEADER_KEY] = orjson.dumps(model_header).decode()
                        except (ValueError, TypeError):
                            raise ValueError("Thinking-level model header has changed.") from None
                headers["x-goog-ext-73010990-jspb"] = "[0,0,0]"
                kwargs["headers"] = headers
            return stream(method, url, *args, **kwargs)

        session.stream = stream_with_thinking
        setattr(session, "_mcp_thinking_stream", True)
