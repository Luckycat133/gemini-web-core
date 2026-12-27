"""Gemini Web thinking-level transport compatibility."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import replace
import logging
import os
import sys
from typing import Any, AsyncGenerator, Iterator

from gemini_webapi.client import ChatSession, GeminiClient
from gemini_webapi.constants import Model
from gemini_webapi.exceptions import UsageLimitExceededError, TimeoutError as SDKTimeoutError
from gemini_webapi.types import AvailableModel, GeneratedImage, ModelOutput

from .services.cleanup_scope import observe_upstream_identity

from .constants import (
    gemini_4_model_family,
    is_generation_failure_reply,
    resolve_learning_mode_config,
)
from .infrastructure.rpc_contracts import (
    VIDEO_FORMAT_CODES,
)
from .infrastructure.rpc_parsers import (
    AnimatedGifArtifact,
)
from .infrastructure.account_identity import current_account_key
from .infrastructure.model_policy_store import ModelPolicyStore
from .services.model_policy import (
    ModelPolicyError,
    ModelSelection,
    account_model_tier,
    current_model_policy,
    membership_restriction,
)

from .thinking_request_options import (
    _FLASH_COMPAT_NAMES,
    WebRequestOptions,
    _candidate_evidence,
    _no_hang_enabled,
    _notebook_context,
    _policy_family,
    _read_chat_animated_gifs,
    _scoped_generation_timeout,
    _strict_session_recovery,
    _task_action_choice,
    _task_conversation,
    _task_generation,
    _task_model_supported,
    _uncapped_generation,
    _video_aspect_ratio,
    _video_duration_seconds,
    _video_format,
    _video_generation,
    _web_request,
    gem_mutation_scope,
    inject_thinking_level,
    mutation_scope,
    _MediaReadback as _MediaReadback,
    _apply_no_hang_slots as _apply_no_hang_slots,
    _encode_learning_goa as _encode_learning_goa,
    _encode_learning_x9b as _encode_learning_x9b,
    strict_session_recovery_scope as strict_session_recovery_scope,
)

logger = logging.getLogger(__name__)

__all__ = [
    "gem_mutation_scope",
    "inject_thinking_level",
    "mutation_scope",
]


class _ObservedChatSession(ChatSession):
    """Expose SDK metadata as it arrives, including before its first output."""

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name in {"metadata", "cid"}:
            observe_upstream_identity(self)


class AnimatedGeneratedImage(GeneratedImage):
    """GeneratedImage subclass that preserves animated GIF bytes without `-rj` JPEG transcoding."""

    async def _perform_save(
        self,
        req_client: Any,
        path_obj: Any,
        filename: str,
        verbose: bool,
        full_size: bool = True,
    ) -> str:
        from gemini_webapi.types.image import Image as BaseImage

        base_url = str(getattr(self, "url", ""))
        if "=" not in base_url.rsplit("/", 1)[-1]:
            self.url = f"{base_url}=s0"
        try:
            return await BaseImage._perform_save(self, req_client, path_obj, filename, verbose)
        except Exception:
            if self.url != base_url:
                self.url = base_url
                return await BaseImage._perform_save(self, req_client, path_obj, filename, verbose)
            raise


class ThinkingClientGenerationMixin:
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
            # The SDK fallback accepts any latest candidate other than the
            # previous one and then rewrites its RID. Do not let it manufacture
            # a completed session reply from another turn. The caller retains
            # observed identities and performs exact read-only recovery.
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
        # A failed stream can already have created a remote turn. Replaying it
        # inside the SDK retry decorator could start the generation twice.
        kwargs["current_retry"] = 0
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
        requested = kwargs.get("model")
        if requested is None or requested == Model.UNSPECIFIED:
            requested_name = "flash"
            selected = self._resolve_policy_model("flash")
        elif isinstance(requested, str):
            requested_name = requested
            selected = self._resolve_policy_model(requested)
        elif isinstance(requested, Model):
            requested_name = requested.model_name
            resolved = self._resolve_enum_model(requested)
            selected = self._resolve_policy_model(resolved)
        elif isinstance(requested, dict):
            try:
                descriptor = AvailableModel.from_dict(requested)
            except (ValueError, TypeError) as error:
                raise ModelPolicyError("The requested model is unavailable in the discovered registry.") from error
            requested_name = descriptor.model_name
            selected = self._resolve_policy_model(descriptor)
        else:
            requested_name = str(getattr(requested, "model_name", ""))
            selected = self._resolve_policy_model(requested)
        account = current_account_key()
        policy = current_model_policy()
        store = ModelPolicyStore()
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
                # Live PI8Ctf strips jDe/kDe/lDe companions (groups 11, 12, 21) when editing an uploaded video.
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
        # curl's per-request timeout=0 disables its streaming cutoff. The SDK
        # also reads client timeout attributes for its independent watchdog.
        # Scope that override to this generator task so other calls keep their limits.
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
                and current_account_key() == account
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
                and current_account_key() == account
            ):
                store.clear_flash_exhausted(account, observed_before=request_started)

    async def init(self, *args: Any, **kwargs: Any) -> None:
        from contextlib import suppress
        from .browser_session_cache import clear_bootstrap_cache, load_bootstrap_cache, save_bootstrap_cache

        use_bootstrap_cache = bool(kwargs.pop("use_bootstrap_cache", True))
        fresh_env = os.environ.get("GEMINI_API_FRESH_INIT", "").strip().lower() in {"1", "true", "yes"}
        auto_refresh = bool(kwargs.get("auto_refresh", True))
        already_used_cache = bool(getattr(self, "_bootstrap_cache_used", False))
        pre_init_cookies = dict(getattr(self, "cookies", {}) or {})
        if use_bootstrap_cache and not fresh_env and not already_used_cache and not getattr(self, "_running", False):
            cached = load_bootstrap_cache(pre_init_cookies)
            if cached is not None:
                import random
                import uuid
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
                return

        tc_mod = sys.modules.get("gemini_web_core.thinking_client")
        gemini_client_cls = getattr(tc_mod, "GeminiClient", None)
        if gemini_client_cls is not None and hasattr(gemini_client_cls, "init"):
            await gemini_client_cls.init(self, *args, **kwargs)
        else:
            await super().init(*args, **kwargs)
        self._install_thinking_transport()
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
        from .services.resilience import persist_client_quota_snapshot

        with suppress(Exception):
            persist_client_quota_snapshot(self)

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
