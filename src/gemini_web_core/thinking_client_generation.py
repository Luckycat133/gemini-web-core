"""Gemini Web thinking-level transport compatibility."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from dataclasses import replace
from typing import Any, AsyncGenerator

from gemini_webapi.client import ChatSession, GeminiClient
from gemini_webapi.exceptions import TimeoutError as SDKTimeoutError, UsageLimitExceededError
from gemini_webapi.types import ModelOutput

from .constants import (
    gemini_4_model_family,
    is_generation_failure_reply,
)
from .infrastructure.account_identity import current_account_key
from .infrastructure.model_policy_store import ModelPolicyStore
from .infrastructure.rpc_contracts import VIDEO_FORMAT_CODES
from .infrastructure.rpc_parsers import AnimatedGifArtifact
from .services.cleanup_scope import observe_upstream_identity
from .services.model_policy import (
    ModelPolicyError,
    ModelSelection,
    account_model_tier,
    current_model_policy,
    membership_restriction,
)
from .thinking_client_models import AnimatedGeneratedImage as AnimatedGeneratedImage, _ObservedChatSession
from .thinking_client_scopes import ThinkingClientScopesMixin
from .thinking_request_options import (
    _FLASH_COMPAT_NAMES,
    WebRequestOptions,
    _MediaReadback as _MediaReadback,
    _apply_no_hang_slots as _apply_no_hang_slots,
    _candidate_evidence,
    _encode_learning_goa as _encode_learning_goa,
    _encode_learning_x9b as _encode_learning_x9b,
    _no_hang_enabled,
    _notebook_context,
    _policy_family,
    _read_chat_animated_gifs,
    _scoped_generation_timeout,
    _strict_session_recovery,
    _task_generation,
    _task_model_supported,
    _uncapped_generation,
    _video_generation,
    _web_request,
    gem_mutation_scope,
    inject_thinking_level,
    mutation_scope,
    strict_session_recovery_scope as strict_session_recovery_scope,
)

logger = logging.getLogger(__name__)

__all__ = [
    "gem_mutation_scope",
    "inject_thinking_level",
    "mutation_scope",
]


def _tc_attr(name: str, default: Any) -> Any:
    tc = sys.modules.get("gemini_web_core.thinking_client")
    if tc is not None and hasattr(tc, name):
        return getattr(tc, name)
    return default


class ThinkingClientGenerationMixin(ThinkingClientScopesMixin):
    def __getattribute__(self, name: str) -> Any:
        if name in {"timeout", "watchdog_timeout"}:
            owner = _uncapped_generation.get()
            if owner is not None and owner[0] is self and super().__getattribute__("_running"):
                try:
                    if owner[1] is asyncio.current_task():
                        return float("inf")
                except RuntimeError:  # A copied context may be used in a synchronous thread.
                    pass
            scoped = _scoped_generation_timeout.get()
            if scoped is not None and scoped[0] is self and super().__getattribute__("_running"):
                try:
                    if scoped[1] is asyncio.current_task():
                        return scoped[2]
                except RuntimeError:  # A copied context may be used in a synchronous thread.
                    pass
        return super().__getattribute__(name)

    def start_chat(self, **kwargs: Any) -> ChatSession:
        return _ObservedChatSession(geminiclient=self, **kwargs)

    def create_cleanup_chat(self) -> ChatSession:
        return self.start_chat()

    async def read_chat(self, cid: str, limit: int = 10) -> Any:
        if _strict_session_recovery.get():
            raise SDKTimeoutError("The session stream is incomplete; exact-turn recovery is required.")
        gif_sink: dict[str, tuple[AnimatedGifArtifact, ...]] = {}
        gif_token = _read_chat_animated_gifs.set(gif_sink)
        try:
            history = await super().read_chat(cid, limit=limit)
        finally:
            _read_chat_animated_gifs.reset(gif_token)
        if history is not None and gif_sink:
            for turn in getattr(history, "turns", ()) or ():
                if getattr(turn, "role", None) != "model":
                    continue
                output = getattr(turn, "model_output", None)
                if output is None:
                    continue
                meta_raw = getattr(output, "metadata", ()) or ()
                meta = list(meta_raw) if isinstance(meta_raw, (list, tuple)) else []
                rid = meta[1] if len(meta) > 1 and isinstance(meta[1], str) else ""
                gifs = gif_sink.get(rid)
                if not gifs:
                    continue
                for candidate in getattr(output, "candidates", ()) or ():
                    existing = list(getattr(candidate, "generated_images", ()) or ())
                    extra = self._build_animated_gif_images(
                        gifs,
                        existing,
                        cid=cid,
                        rid=rid,
                        rcid=getattr(candidate, "rcid", "") or "",
                    )
                    if extra:
                        candidate.generated_images = [*existing, *extra]
        return history

    async def read_chat_for_media(self, cid: str, limit: int = 10) -> Any:
        with self.media_readback_scope():
            return await self.read_chat(cid, limit=limit)

    async def _generate(self, *args: Any, **kwargs: Any) -> AsyncGenerator[ModelOutput, None]:
        kwargs["current_retry"] = 0
        await self._ensure_running_and_registry()
        requested_name, selected = self._resolve_requested_model(kwargs.get("model"))
        account = _tc_attr("current_account_key", current_account_key)()
        policy = current_model_policy()
        store = _tc_attr("ModelPolicyStore", ModelPolicyStore)()
        request_started = store.clock()
        family = _policy_family(selected)
        tier = account_model_tier(self)
        if restriction := membership_restriction(tier, family, policy.purpose):
            raise ModelPolicyError(restriction)
        if family == "lite" and policy.purpose in {"task", "notebook_chat"}:
            raise ModelPolicyError("Flash-Lite is unavailable for Task workflows.")
        if policy.purpose == "task" and not _task_model_supported(selected):
            raise ModelPolicyError("The requested model is unavailable for Task workflows.")
        exhausted = store.flash_exhausted(account) if family in {"flash", "lite"} else False
        reason = None
        if family == "lite" and not exhausted:
            raise ModelPolicyError("Flash-Lite model unavailable without verified Flash quota exhaustion.")
        options = _web_request.get()
        plain_chat = (
            policy.purpose in {"query", "unspecified"}
            and not kwargs.get("deep_research")
            and not kwargs.get("req_file_data")
            and not _notebook_context.get()
            and not (
                options
                and (
                    options.learning_mode_id
                    or options.image_generation
                    or options.music_generation
                    or options.video_generation
                )
            )
        )
        explicit_helium = requested_name.strip().lower() not in _FLASH_COMPAT_NAMES and any(
            gemini_4_model_family(label) == "helium" for label in (selected.model_name, selected.display_name)
        )
        if (
            family == "flash"
            and exhausted
            and policy.purpose == "query"
            and policy.allow_fallback
            and plain_chat
            and not explicit_helium
        ):
            selected = self._resolve_policy_model("gemini-flash-lite")
            if _policy_family(selected) != "lite":
                raise ModelPolicyError("The requested fallback model is unavailable.")
            family, reason = "lite", "flash_quota_exhausted"
        kwargs["model"] = selected
        options = _web_request.get()
        if options and (options.image_generation or options.music_generation or options.video_generation):
            has_video_upload = options.video_generation and self._has_video_file_attachment(kwargs)
            if has_video_upload:
                options = replace(
                    options,
                    media_option_ids=(),
                    video_duration_seconds=None,
                    video_aspect_ratio=None,
                    video_format=None,
                    video_format_code=None,
                    video_has_video_attachment=True,
                )
            else:
                media_choices = self._media_companion_options(options)
                video_fmt_code: int | None = None
                video_dur = options.video_duration_seconds
                if options.video_generation:
                    if 66 in media_choices:
                        video_fmt_code = VIDEO_FORMAT_CODES[66]
                        video_dur = None
                    elif 67 in media_choices:
                        video_fmt_code = VIDEO_FORMAT_CODES[67]
                options = replace(
                    options,
                    media_option_ids=media_choices,
                    video_duration_seconds=video_dur,
                    video_format_code=video_fmt_code,
                )
        selectable = family not in {"lite", "auto"}
        if not selectable:
            kwargs["extended_thinking"] = False
            if options is not None:
                options = replace(options, thinking_mode_id=None, thinking_level_id=None, thinking_level_name=None)
        no_hang_enabled = os.getenv("GEMINI_WEB_NO_HANG_SLOTS", "1").strip().lower() not in {"0", "false", "no", "off"}
        if (
            _no_hang_enabled.get()
            and no_hang_enabled
            and tier in {"plus", "pro", "ultra"}
            and not kwargs.get("deep_research")
        ):
            options = (
                replace(options, apply_no_hang=True) if options is not None else WebRequestOptions(apply_no_hang=True)
            )
        token = _web_request.set(options)
        selection = ModelSelection(
            requested_model=requested_name,
            effective_model=selected.model_name,
            fallback_reason=reason,
            thinking_selectable=selectable,
            effective_thinking_level=(
                (options.thinking_level_name if options else None)
                or ("extended" if kwargs.get("extended_thinking") else "standard")
            )
            if selectable
            else None,
        )
        completed = False
        observed_success = False
        basic_thinking = (options is None or options.thinking_level_id in (None, 1)) and not kwargs.get(
            "extended_thinking"
        )
        if policy.purpose == "research" or kwargs.get("deep_research"):
            kwargs["timeout"] = 0
        wait_token = _uncapped_generation.set((self, asyncio.current_task())) if kwargs.get("timeout") == 0 else None
        raw_scoped_timeout = kwargs.get("timeout")
        scoped_token = (
            _scoped_generation_timeout.set((self, asyncio.current_task(), float(raw_scoped_timeout)))
            if wait_token is None and isinstance(raw_scoped_timeout, (int, float)) and float(raw_scoped_timeout) > 0
            else None
        )
        try:
            base_generate = getattr(super(), "_generate", None)
            if base_generate is None:
                base_generate = GeminiClient._generate.__get__(self, type(self))
            else:
                base_generate = base_generate(*args, **kwargs)
            gen = base_generate if hasattr(base_generate, "__aiter__") else base_generate(*args, **kwargs)
            async for response in gen:
                reply_text = getattr(response, "text", "")
                if reply_text:
                    observed_success = not is_generation_failure_reply(reply_text)
                object.__setattr__(response, "_mcp_model_selection", selection)
                observe_upstream_identity(response)
                yield response
            completed = True
        except UsageLimitExceededError as error:
            setattr(error, "code", "UPSTREAM_LIMIT_EXCEEDED")
            if (
                family == "flash"
                and policy.purpose == "query"
                and account
                and _tc_attr("current_account_key", current_account_key)() == account
                and not kwargs.get("deep_research")
                and basic_thinking
                and not kwargs.get("req_file_data")
                and not (options and options.learning_mode_id)
                and not _video_generation.get()
            ):
                store.record_flash_exhausted(account)
            raise
        finally:
            if scoped_token is not None:
                _scoped_generation_timeout.reset(scoped_token)
            if wait_token is not None:
                _uncapped_generation.reset(wait_token)
            _web_request.reset(token)
            if (
                completed
                and observed_success
                and family == "flash"
                and policy.purpose == "query"
                and not kwargs.get("deep_research")
                and basic_thinking
                and not kwargs.get("req_file_data")
                and not (options and options.learning_mode_id)
                and not _video_generation.get()
                and account
                and _tc_attr("current_account_key", current_account_key)() == account
            ):
                store.clear_flash_exhausted(account, observed_before=request_started)

    async def init(self, *args: Any, **kwargs: Any) -> None:
        use_bootstrap_cache = bool(kwargs.pop("use_bootstrap_cache", True))
        auto_refresh = bool(kwargs.get("auto_refresh", True))
        pre_init_cookies = dict(getattr(self, "cookies", {}) or {})
        if self._try_init_from_bootstrap_cache(
            pre_init_cookies,
            use_bootstrap_cache=use_bootstrap_cache,
            auto_refresh=auto_refresh,
            kwargs=kwargs,
        ):
            return

        tc_mod = sys.modules.get("gemini_web_core.thinking_client")
        gemini_client_cls = getattr(tc_mod, "GeminiClient", None)
        if gemini_client_cls is not None and hasattr(gemini_client_cls, "init"):
            await gemini_client_cls.init(self, *args, **kwargs)
        else:
            await super().init(*args, **kwargs)
        self._install_thinking_transport()
        self._finalize_init_postprocess(pre_init_cookies)

    async def generate_content(
        self,
        *args: Any,
        model: Any = None,
        thinking_level: str | None = None,
        learning_mode: str | None = None,
        **kwargs: Any,
    ) -> ModelOutput:
        if _video_generation.get() or _task_generation.get():
            if kwargs.get("deep_research"):
                raise ValueError("A dedicated generation feature cannot start Deep Research")
            kwargs["deep_research"] = True
        token = self._set_web_request(model, thinking_level, learning_mode)
        try:
            self._apply_native_thinking_level(kwargs, thinking_level)
            args, kwargs = self._with_learning_prompt(args, kwargs, learning_mode)
            if model is None:
                return await super().generate_content(*args, **kwargs)
            return await super().generate_content(*args, model=model, **kwargs)
        finally:
            _web_request.reset(token)

    async def generate_content_stream(
        self,
        *args: Any,
        model: Any = None,
        thinking_level: str | None = None,
        learning_mode: str | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[ModelOutput, None]:
        if _video_generation.get() or _task_generation.get():
            if kwargs.get("deep_research"):
                raise ValueError("A dedicated generation feature cannot start Deep Research")
            kwargs["deep_research"] = True
        token = self._set_web_request(model, thinking_level, learning_mode)
        evidence_token = _candidate_evidence.set({})
        try:
            self._apply_native_thinking_level(kwargs, thinking_level)
            args, kwargs = self._with_learning_prompt(args, kwargs, learning_mode)
            if model is None:
                stream = super().generate_content_stream(*args, **kwargs)
            else:
                stream = super().generate_content_stream(*args, model=model, **kwargs)
            async for output in stream:
                evidence = _candidate_evidence.get() or {}
                candidates = getattr(output, "candidates", ())
                if evidence and isinstance(candidates, (list, tuple)):
                    for candidate in candidates:
                        rcid = getattr(candidate, "rcid", None)
                        if isinstance(rcid, str) and rcid in evidence:
                            object.__setattr__(candidate, "_retrieved_sources", evidence.pop(rcid))
                yield output
        finally:
            _candidate_evidence.reset(evidence_token)
            _web_request.reset(token)
