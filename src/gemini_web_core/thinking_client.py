"""Gemini Web thinking-level transport compatibility."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import replace
import logging
import os
import re
from typing import Any, AsyncGenerator, Iterator

from gemini_webapi import GeminiClient
from gemini_webapi.client import ChatSession
from gemini_webapi.constants import Endpoint, GRPC, Model
from gemini_webapi.exceptions import UsageLimitExceededError, TimeoutError as SDKTimeoutError
from gemini_webapi.types import AvailableModel, GeneratedImage, ModelOutput

from .services.cleanup_scope import observe_upstream_identity

from .constants import (
    gemini_4_model_family,
    is_auto_model_name,
    is_generation_failure_reply,
    resolve_learning_mode_config,
    resolve_thinking_level_id,
)
from .domain.results import classify_exception
from .infrastructure.rpc_contracts import (
    VIDEO_FORMAT_CODES,
    VideoTransportChanged,
    WebWorkflowTransportChanged,
)
from .infrastructure.rpc_parsers import (
    AnimatedGifArtifact,
    extract_turn_animated_gifs_from_rpc,
)
from .infrastructure.media_companions import parse_media_companions
from .infrastructure.account_identity import current_account_key
from .infrastructure.model_policy_store import ModelPolicyStore
from .services.model_policy import (
    ModelPolicyError,
    ModelSelection,
    account_model_tier,
    current_model_policy,
    membership_restriction,
    model_policy_family,
)
from .thinking_client_options import (
    apply_thinking_stream_headers,
    build_web_request_options,
    decode_candidate_payload,
    resolve_media_companion_options,
)

from .thinking_request_options import (
    _FLASH_COMPAT_NAMES,
    WebRequestOptions,
    _candidate_evidence,
    _initializing_client,
    _media_readback,
    _media_readback_scope,
    _mutation_dispatch_owner,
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
    inject_web_request_options,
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

        base_url: str = getattr(self, "url")
        if "=" not in base_url.rsplit("/", 1)[-1]:
            setattr(self, "url", f"{base_url}=s0")
        try:
            return await BaseImage._perform_save(self, req_client, path_obj, filename, verbose)
        except Exception:
            if getattr(self, "url") != base_url:
                setattr(self, "url", base_url)
                return await BaseImage._perform_save(self, req_client, path_obj, filename, verbose)
            raise


class ThinkingLevelGeminiClient(GeminiClient):
    """Gemini client that carries the current Web UI thinking-level selector."""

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

    async def _init_rpc(self) -> None:
        token = _initializing_client.set(self)
        try:
            await super()._init_rpc()
        finally:
            _initializing_client.reset(token)

    async def _batch_execute(self, *args: Any, **kwargs: Any) -> Any:
        scoped = _mutation_dispatch_owner.get()
        owner, provider = scoped if scoped else (None, current_account_key)
        readback = _media_readback.get()
        if readback is not None and not readback.active:
            readback = None
        if owner and provider() != owner:
            raise PermissionError("Gemini account changed or is unavailable.")
        if owner or readback is not None or _initializing_client.get() is self:
            # Scoped mutations and media observers own retries. During init,
            # the SDK could close and reenter init while holding the same lock.
            kwargs["current_retry"] = 0
        if readback is not None:
            kwargs["close_on_error"] = False
        try:
            result = await super()._batch_execute(*args, **kwargs)
        except Exception as error:
            if owner and provider() != owner:
                raise PermissionError("Gemini account changed or is unavailable.") from None
            if readback is not None and readback.active and classify_exception(error).error_code == "RATE_LIMITED":
                readback.rate_limit = error
            raise
        if owner and provider() != owner:
            raise PermissionError("Gemini account changed or is unavailable.")
        gif_sink = _read_chat_animated_gifs.get()
        if gif_sink is not None and isinstance(getattr(result, "text", None), str):
            rpc_id = getattr(GRPC, "LIST_CONVERSATION_TURNS", "hNvQHb")
            parsed_gifs = extract_turn_animated_gifs_from_rpc(result.text, rpc_id)
            if parsed_gifs:
                gif_sink.update(parsed_gifs)
        return result

    def start_chat(self, **kwargs: Any) -> ChatSession:
        return _ObservedChatSession(geminiclient=self, **kwargs)

    def create_cleanup_chat(self) -> ChatSession:
        return self.start_chat()

    def _build_animated_gif_images(
        self,
        gifs: tuple[AnimatedGifArtifact, ...],
        existing: list[Any],
        *,
        cid: str,
        rid: str,
        rcid: str,
    ) -> list[GeneratedImage]:
        seen = {getattr(item, "url", None) for item in existing}
        added: list[GeneratedImage] = []
        for gif in gifs:
            if gif.url in seen:
                continue
            seen.add(gif.url)
            added.append(
                AnimatedGeneratedImage(
                    url=gif.url,
                    title=gif.title,
                    alt="",
                    proxy=self.proxy,
                    client=self.client,
                    client_ref=self,
                    cid=cid,
                    rid=rid,
                    rcid=rcid,
                    image_id=gif.image_id,
                )
            )
        return added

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
                meta: tuple[Any, ...] = tuple(getattr(output, "metadata", None) or ())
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

    media_readback_scope = staticmethod(_media_readback_scope)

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
                await self.init(
                    timeout=self.timeout,
                    auto_close=self.auto_close,
                    close_delay=self.close_delay,
                    auto_refresh=self.auto_refresh,
                    refresh_interval=self.refresh_interval,
                    verbose=self.verbose,
                    watchdog_timeout=self.watchdog_timeout,
                )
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
            async for response in super()._generate(*args, **kwargs):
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

    @staticmethod
    def _has_video_file_attachment(kwargs: dict[str, Any]) -> bool:
        video_exts = (".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v")
        raw_files = kwargs.get("files") or ()
        if isinstance(raw_files, (str, os.PathLike)):
            raw_files = (raw_files,)
        for item in raw_files:
            if str(item).strip().lower().endswith(video_exts):
                return True
        for entry in kwargs.get("req_file_data") or ():
            if isinstance(entry, (list, tuple)) and len(entry) >= 2 and isinstance(entry[1], str):
                if entry[1].strip().lower().endswith(video_exts):
                    return True
        return False

    def _resolve_policy_model(self, value: Any) -> AvailableModel:
        try:
            selected = self._resolve_model_by_name(value) if isinstance(value, str) else value
        except (ValueError, LookupError) as error:
            raise ModelPolicyError("The requested model is unavailable in the discovered registry.") from error
        registry = getattr(self, "_model_registry", {})
        if not isinstance(selected, AvailableModel) or not isinstance(registry, dict):
            raise ModelPolicyError("The requested model is unavailable in the discovered registry.")
        matches = [
            model
            for model in registry.values()
            if isinstance(model, AvailableModel) and model.model_id == selected.model_id
        ]
        if len(matches) != 1 or not matches[0].is_available:
            raise ModelPolicyError("The requested model is unavailable in the discovered registry.")
        return matches[0]

    def _resolve_model_by_name(self, name: str) -> AvailableModel:
        """Resolve known model families without the SDK's ambiguous token fallback.

        SDK 2.1.1 can match ``gemini-3-flash`` to ``gemini-flash-lite``
        before it reaches ``gemini-flash``. Only select a discovered model
        whose exact name or explicit alias identifies the requested family.
        """
        normalized = name.strip().lower()
        families = {
            **dict.fromkeys(_FLASH_COMPAT_NAMES, "gemini-flash"),
            "pro": "gemini-pro",
            "3.1 pro": "gemini-pro",
            "gemini-3-pro": "gemini-pro",
            "gemini-pro": "gemini-pro",
            "lite": "gemini-flash-lite",
            "3.1 flash-lite": "gemini-flash-lite",
            "3.5 flash-lite": "gemini-flash-lite",
            "flash-lite": "gemini-flash-lite",
            "gemini-flash-lite": "gemini-flash-lite",
            "gemini-3-flash-lite": "gemini-flash-lite",
        }
        canonical = families.get(normalized)
        models = list(getattr(self, "_model_registry", {}).values())
        if canonical == "gemini-flash":
            models = [model for model in models if model.is_available]
            policy = current_model_policy()
            media_default = policy.purpose == "media" and normalized in _FLASH_COMPAT_NAMES
            if normalized in {"flash", "fast"} or policy.requested_alias == "flash" or media_default:
                helium = self._gemini_4_family_models(models, "helium")
                if helium:
                    return self._unique_discovered_model(helium, "helium")
                if media_default and _video_generation.get():
                    raise ModelPolicyError(
                        "Helium is required for Gemini Web video generation and is unavailable in the discovered registry."
                    )
        if canonical is None:
            if is_auto_model_name(normalized):
                return self._unique_discovered_model(
                    [model for model in models if model.is_available and model_policy_family(model) == "auto"], name
                )
            family = gemini_4_model_family(normalized)
            if family:
                return self._resolve_gemini_4_family(models, family)
            exact_matches = [
                model
                for model in models
                if normalized
                in {
                    model.model_id.lower(),
                    model.model_name.lower(),
                    model.display_name.lower(),
                }
            ]
            aliases = [model for model in models if normalized in {alias.lower() for alias in model.aliases}]
            return self._unique_discovered_model(exact_matches or aliases, name)
        for exact in (normalized, canonical):
            matches = [model for model in models if model.model_name.lower() == exact]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise ValueError(f"Ambiguous discovered model: {name}")
        alias_matches = [
            model
            for model in models
            if normalized in {str(alias).lower() for alias in model.aliases}
            and re.sub(r"^gemini-(?:\d+(?:\.\d+)?-)?", "", model.model_name.lower())
            == canonical.removeprefix("gemini-")
        ]
        if len(alias_matches) == 1:
            return alias_matches[0]
        if len(alias_matches) > 1:
            raise ValueError(f"Ambiguous discovered model: {name}")
        if canonical == "gemini-flash":
            return self._resolve_gemini_4_family(models, "helium")
        if canonical == "gemini-pro":
            neon = self._gemini_4_family_models([model for model in models if model.is_available], "neon")
            if neon:
                return self._unique_discovered_model(neon, "neon")
        raise ValueError(f"Requested model is not available in the discovered registry: {name}")

    @staticmethod
    def _unique_discovered_model(models: list[AvailableModel], name: str) -> AvailableModel:
        if len(models) == 1:
            return models[0]
        if models:
            raise ValueError(f"Ambiguous discovered model: {name}")
        raise ValueError(f"Requested model is not available in the discovered registry: {name}")

    @staticmethod
    def _gemini_4_family_models(models: list[AvailableModel], family: str) -> list[AvailableModel]:
        matches = []
        for model in models:
            names = {gemini_4_model_family(label) for label in (model.model_name, model.display_name)}
            if names - {None} == {family} and model_policy_family(model) != "lite":
                matches.append(model)
        return matches

    def _resolve_gemini_4_family(self, models: list[AvailableModel], family: str) -> AvailableModel:
        return self._unique_discovered_model(self._gemini_4_family_models(models, family), family)

    def _parse_rpc_results(self, response_text: str, target_id: str) -> Iterator[Any]:
        for body in super()._parse_rpc_results(response_text, target_id):
            if target_id == GRPC.GET_USER_STATUS:
                parsed = parse_media_companions(body)
                self._mcp_media_companions = parsed.value
            yield body

    def _media_companion_options(self, options: WebRequestOptions) -> tuple[int, ...]:
        catalog = getattr(self, "_mcp_media_companions", None)
        return resolve_media_companion_options(catalog, options)

    def _parse_candidate(self, candidate_data: list[Any], cid: str, rid: str, rcid: str) -> Any:
        result = super()._parse_candidate(candidate_data, cid, rid, rcid)
        return decode_candidate_payload(
            result,
            candidate_data,
            cid,
            rid,
            rcid,
            evidence=_candidate_evidence.get(),
            options=_web_request.get(),
            build_animated_gif_images=self._build_animated_gif_images,
        )

    async def init(self, *args: Any, **kwargs: Any) -> None:
        from contextlib import suppress

        from .browser_session_cache import persist_or_clear_bootstrap_session, try_restore_bootstrap_session
        from .services.resilience import persist_client_quota_snapshot

        pre_init_cookies = dict(getattr(self, "cookies", {}) or {})
        if try_restore_bootstrap_session(self, kwargs, pre_init_cookies):
            self._install_thinking_transport()
            logger.info("Reused warm bootstrap session cache (skipped redundant homepage/bootstrap RPCs).")
            return

        await super().init(*args, **kwargs)
        self._install_thinking_transport()
        persist_or_clear_bootstrap_session(self, pre_init_cookies)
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

    @staticmethod
    def _apply_native_thinking_level(kwargs: dict[str, Any], thinking_level: str | None) -> None:
        """Keep the SDK model-header selector aligned with the active project level."""
        options = _web_request.get()
        level = (
            resolve_thinking_level_id(thinking_level)
            if thinking_level is not None
            else (options.thinking_level_id if options else None)
        )
        if level is not None:
            kwargs["extended_thinking"] = level == 2

    def _set_web_request(
        self,
        model: Any,
        thinking_level: str | None,
        learning_mode: str | None,
    ):
        previous = _web_request.get()
        should_set, options = build_web_request_options(
            previous,
            model,
            thinking_level,
            learning_mode,
            video_generation=_video_generation.get(),
            video_duration_seconds=_video_duration_seconds.get(),
            video_aspect_ratio=_video_aspect_ratio.get(),
            video_format=_video_format.get(),
            task_generation=_task_generation.get(),
            task_conversation_id=_task_conversation.get(),
            task_action_choice_id=_task_action_choice.get(),
            notebooks=_notebook_context.get(),
        )
        if not should_set:
            return _web_request.set(previous)
        return _web_request.set(options)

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

    def _install_thinking_transport(self) -> None:
        session = self.client
        if not session or getattr(session, "_mcp_thinking_stream", False):
            return

        stream = session.stream

        def stream_with_thinking(method: str, url: str, *args: Any, **kwargs: Any):
            request = _web_request.get()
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
                kwargs["data"] = inject_web_request_options(data, request)
                kwargs["headers"] = apply_thinking_stream_headers(kwargs.get("headers") or {}, request)
            return stream(method, url, *args, **kwargs)

        session.stream = stream_with_thinking
        session._mcp_thinking_stream = True


from .thinking_request_options import (  # noqa: F401, E402
    Callable as Callable,
    CandidateSourceEvidence as CandidateSourceEvidence,
    ContextVar as ContextVar,
    apply_image_companion_options as apply_image_companion_options,
    apply_image_generation_transport as apply_image_generation_transport,
    apply_music_companion_options as apply_music_companion_options,
    apply_music_generation_transport as apply_music_generation_transport,
    apply_notebook_attachments as apply_notebook_attachments,
    apply_task_generation_transport as apply_task_generation_transport,
    apply_video_generation_transport as apply_video_generation_transport,
    dataclass as dataclass,
)
