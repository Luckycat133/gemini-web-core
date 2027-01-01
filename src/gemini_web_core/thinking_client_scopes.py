"""Request context scopes, learning prompt prefixing, and init bootstrap helpers for ThinkingLevelGeminiClient."""

from __future__ import annotations

import logging
import os
import random
import uuid
from contextlib import contextmanager, suppress
from dataclasses import replace
from typing import Any, Iterator

from .constants import resolve_learning_mode_config
from .thinking_request_options import (
    WebRequestOptions,
    _no_hang_enabled,
    _notebook_context,
    _task_action_choice,
    _task_conversation,
    _task_generation,
    _video_aspect_ratio,
    _video_duration_seconds,
    _video_format,
    _video_generation,
    _web_request,
)

logger = logging.getLogger("gemini_web_core.thinking_client_generation")


class ThinkingClientScopesMixin:
    """Context-scoped feature selectors and bootstrap-cache init helpers."""

    def _try_init_from_bootstrap_cache(
        self,
        pre_init_cookies: dict[str, Any],
        *,
        use_bootstrap_cache: bool,
        auto_refresh: bool,
        kwargs: dict[str, Any],
    ) -> bool:
        from .browser_session_cache import load_bootstrap_cache

        fresh_env = os.environ.get("GEMINI_API_FRESH_INIT", "").strip().lower() in {"1", "true", "yes"}
        already_used_cache = bool(getattr(self, "_bootstrap_cache_used", False))
        if not (
            use_bootstrap_cache and not fresh_env and not already_used_cache and not getattr(self, "_running", False)
        ):
            return False
        cached = load_bootstrap_cache(pre_init_cookies)
        if cached is None:
            return False

        from curl_cffi.requests import AsyncSession
        from gemini_webapi.constants import BROWSER_TYPE, DEFAULT_LANGUAGE, DEFAULT_PUSH_ID

        timeout = float(kwargs.get("timeout", 450))
        impersonate = kwargs.get("impersonate", BROWSER_TYPE)
        self.verbose = bool(kwargs.get("verbose", False))
        self.watchdog_timeout = float(kwargs.get("watchdog_timeout", 120))
        self.impersonate = impersonate
        client: Any = AsyncSession(
            cookies=self.cookies,
            proxy=self.proxy,
            timeout=timeout,
            impersonate=impersonate,
            verify=self.kwargs.get("verify", True),
        )
        self.client = client
        self._cookie_source = "bootstrap_cache"
        self.access_token = cached["access_token"]
        self.build_label = cached["build_label"]
        self.session_id = cached["session_id"]
        self.language = cached.get("language") or DEFAULT_LANGUAGE
        self.push_id = cached.get("push_id") or DEFAULT_PUSH_ID
        self._abuse_status = dict(cached["abuse_status"])
        self._running = True
        self._sessionid = str(uuid.uuid4()).upper()
        self._reqid = random.randint(10000, 99999)
        self.timeout = timeout
        self.auto_close = bool(kwargs.get("auto_close", False))
        self.close_delay = float(kwargs.get("close_delay", 450))
        self.auto_refresh = auto_refresh
        self.refresh_interval = float(kwargs.get("refresh_interval", 600))
        self._bootstrap_cache_used = True
        self._install_thinking_transport()
        if auto_refresh:
            with suppress(Exception):
                refresh_fn = getattr(self, "start_auto_refresh", None)
                if callable(refresh_fn):
                    refresh_fn()
        logger.info("Reused warm bootstrap session cache (skipped redundant homepage/bootstrap RPCs).")
        return True

    def _finalize_init_postprocess(self, pre_init_cookies: dict[str, Any]) -> None:
        from .browser_session_cache import clear_bootstrap_cache, save_bootstrap_cache
        from .services.resilience import persist_client_quota_snapshot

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

    @contextmanager
    def thinking_scope(self, model: Any, thinking_level: str) -> Iterator[None]:
        """Keep a thinking level active through upstream helper workflows."""
        token = self._set_web_request(model, thinking_level, None)
        try:
            yield
        finally:
            _web_request.reset(token)

    @contextmanager
    def no_hang_scope(self, enabled: bool = True) -> Iterator[None]:
        """Enable paid-tier no-hang payload slots within this context."""
        token = _no_hang_enabled.set(enabled)
        try:
            yield
        finally:
            _no_hang_enabled.reset(token)

    @contextmanager
    def image_generation_scope(
        self,
        *,
        aspect_ratio: str | None = None,
        resolution: str | None = None,
        output_format: str | None = None,
    ) -> Iterator[None]:
        """Select the Web image tool for this request (resolution: '1K'|'2K', output_format: 'image'|'gif')."""
        token = _web_request.set(
            replace(
                _web_request.get() or WebRequestOptions(),
                image_generation=True,
                image_aspect_ratio=aspect_ratio,
                image_resolution=resolution,
                image_format=output_format,
            )
        )
        try:
            yield
        finally:
            _web_request.reset(token)

    @contextmanager
    def music_generation_scope(
        self,
        *,
        music_duration: str | None = None,
        music_vocals: str | None = None,
        music_genre: str | None = None,
    ) -> Iterator[None]:
        """Select the Web Create music tool independently of chat thinking."""
        token = _web_request.set(
            replace(
                _web_request.get() or WebRequestOptions(),
                music_generation=True,
                music_duration=music_duration,
                music_vocals=music_vocals,
                music_genre=music_genre,
            )
        )
        try:
            yield
        finally:
            _web_request.reset(token)

    @contextmanager
    def video_generation_scope(
        self,
        *,
        duration_seconds: int | None = None,
        aspect_ratio: str | None = None,
        output_format: str | None = None,
    ) -> Iterator[None]:
        """Select the observed Web video mode and optional composer choices."""
        token = _video_generation.set(True)
        duration_token = _video_duration_seconds.set(duration_seconds)
        aspect_token = _video_aspect_ratio.set(aspect_ratio)
        format_token = _video_format.set(output_format)
        try:
            yield
        finally:
            _video_format.reset(format_token)
            _video_aspect_ratio.reset(aspect_token)
            _video_duration_seconds.reset(duration_token)
            _video_generation.reset(token)

    @contextmanager
    def task_generation_scope(
        self, conversation_id: str | None = None, *, action_choice_id: str | None = None
    ) -> Iterator[None]:
        """Select the observed Task workflow without changing model or preferences."""
        token = _task_generation.set(True)
        context_token = _task_conversation.set(conversation_id)
        choice_token = _task_action_choice.set(action_choice_id)
        try:
            yield
        finally:
            _task_generation.reset(token)
            _task_conversation.reset(context_token)
            _task_action_choice.reset(choice_token)

    @contextmanager
    def notebook_scope(self, notebooks: tuple[tuple[str, str], ...]) -> Iterator[None]:
        """Carry freshly resolved notebook references for this request only."""
        token = _notebook_context.set(notebooks)
        try:
            yield
        finally:
            _notebook_context.reset(token)

    def _with_learning_prompt(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        learning_mode: str | None,
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        config = resolve_learning_mode_config(learning_mode)
        if not config:
            return args, kwargs

        prefix = str(config["prompt_prefix"])
        if "prompt" in kwargs:
            patched = dict(kwargs)
            patched["prompt"] = self._prefix_learning_prompt(prefix, patched.get("prompt"))
            return args, patched

        if args:
            patched_args = list(args)
            patched_args[0] = self._prefix_learning_prompt(prefix, patched_args[0])
            return tuple(patched_args), kwargs

        return args, kwargs

    @staticmethod
    def _prefix_learning_prompt(prefix: str, prompt: Any) -> Any:
        if not isinstance(prompt, str) or prompt.startswith(prefix):
            return prompt
        return f"{prefix}{prompt}"

    async def _ensure_running_and_registry(self) -> None:
        import sys

        from .services.model_policy import ModelPolicyError

        if not self._running:
            await self.init(
                timeout=self.timeout,
                auto_close=self.auto_close,
                close_delay=self.close_delay,
                auto_refresh=self.auto_refresh,
                refresh_interval=self.refresh_interval,
                verbose=self.verbose,
                watchdog_timeout=self.watchdog_timeout,
            )
        if not self._running:
            raise ModelPolicyError("The model registry is unavailable before generation.")
        if not getattr(self, "_model_registry", None):
            try:
                _tl_cls = getattr(sys.modules.get("gemini_web_core.thinking_client"), "ThinkingLevelGeminiClient", None)
                if (
                    self._running
                    and (
                        "_init_rpc" in self.__dict__
                        or (_tl_cls is not None and type(self)._init_rpc is not _tl_cls._init_rpc)
                    )
                    and hasattr(self, "_init_rpc")
                ):
                    await self._init_rpc()
                if not getattr(self, "_model_registry", None):
                    was_running = bool(self._running)
                    if was_running:
                        self._running = False
                    await self.init(
                        timeout=self.timeout,
                        auto_close=self.auto_close,
                        close_delay=self.close_delay,
                        auto_refresh=self.auto_refresh,
                        refresh_interval=self.refresh_interval,
                        verbose=self.verbose,
                        watchdog_timeout=self.watchdog_timeout,
                        use_bootstrap_cache=False,
                    )
                    if was_running and not self._running:
                        self._running = True
            except Exception as err:
                if type(err).__name__ in {"AuthError", "ClientAuthenticationRequired"} or isinstance(
                    err, PermissionError
                ):
                    raise
                logger.warning("Cold-start model registry refresh failed: %s", err)
            if not self._running:
                raise ModelPolicyError("The model registry is unavailable before generation.")

    def _resolve_requested_model(self, requested: Any) -> tuple[str, Any]:
        from gemini_webapi.constants import Model
        from gemini_webapi.types import AvailableModel

        from .services.model_policy import ModelPolicyError

        if requested is None or requested == Model.UNSPECIFIED:
            return "flash", self._resolve_policy_model("flash")
        if isinstance(requested, str):
            return requested, self._resolve_policy_model(requested)
        if isinstance(requested, Model):
            resolved = self._resolve_enum_model(requested)
            return requested.model_name, self._resolve_policy_model(resolved)
        if isinstance(requested, dict):
            try:
                descriptor = AvailableModel.from_dict(requested)
            except (ValueError, TypeError) as error:
                raise ModelPolicyError("The requested model is unavailable in the discovered registry.") from error
            return descriptor.model_name, self._resolve_policy_model(descriptor)
        return str(getattr(requested, "model_name", "")), self._resolve_policy_model(requested)
