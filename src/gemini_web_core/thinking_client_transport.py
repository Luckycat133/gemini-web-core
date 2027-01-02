"""Gemini Web thinking-level transport compatibility."""

from __future__ import annotations

from dataclasses import replace
import logging
import sys
from typing import Any, Iterator

import orjson
from gemini_webapi.constants import Endpoint, GRPC, MODEL_HEADER_KEY

from .thinking_client_models import (
    AnimatedGeneratedImage as AnimatedGeneratedImage,
    _ObservedChatSession as _ObservedChatSession,
)

from .constants import (
    resolve_learning_mode_config,
    resolve_thinking_level_id,
    resolve_thinking_mode_id,
    supported_learning_modes,
)
from .domain.results import classify_exception
from .infrastructure.rpc_contracts import (
    VideoTransportChanged,
    WebWorkflowTransportChanged,
)
from .infrastructure.rpc_parsers import (
    extract_turn_animated_gifs_from_rpc,
)
from .infrastructure.media_companions import parse_media_companions
from .infrastructure.account_identity import current_account_key

from .thinking_request_options import (
    WebRequestOptions,
    _initializing_client,
    _media_readback,
    _mutation_dispatch_owner,
    _notebook_context,
    _read_chat_animated_gifs,
    _task_action_choice,
    _task_conversation,
    _task_generation,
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


def _tc_current_account_key() -> str | None:
    tc = sys.modules.get("gemini_web_core.thinking_client")
    fn = getattr(tc, "current_account_key", current_account_key) if tc is not None else current_account_key
    return fn()


class ThinkingClientTransportMixin:
    async def _init_rpc(self) -> None:
        token = _initializing_client.set(self)
        try:
            await super()._init_rpc()
        finally:
            _initializing_client.reset(token)

    async def _batch_execute(self, *args: Any, **kwargs: Any) -> Any:
        scoped = _mutation_dispatch_owner.get()
        owner, provider = scoped if scoped else (None, _tc_current_account_key)
        readback = _media_readback.get()
        if readback is not None and not readback.active:
            readback = None
        if owner and provider() != owner:
            raise PermissionError("Gemini account changed or is unavailable.")
        if owner or readback is not None or _initializing_client.get() is self:
            # Scoped mutations and media observers own retries. During init,
            # the SDK could close and reenter init while holding the same lock.
            kwargs["current_retry"] = 0
        kwargs.setdefault("close_on_error", False)
        if readback is not None:
            kwargs["close_on_error"] = False
        else:
            kwargs["close_on_error"] = False
        _gc = getattr(sys.modules.get("gemini_web_core.thinking_client"), "GeminiClient", None)
        try:
            if _gc is not None and hasattr(_gc, "_batch_execute"):
                result = await _gc._batch_execute(self, *args, **kwargs)
            else:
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

    def _parse_rpc_results(self, response_text: str, target_id: str) -> Iterator[Any]:
        _gc = getattr(sys.modules.get("gemini_web_core.thinking_client"), "GeminiClient", None)
        _base_iter = (
            _gc._parse_rpc_results(self, response_text, target_id)
            if (_gc is not None and hasattr(_gc, "_parse_rpc_results"))
            else super()._parse_rpc_results(response_text, target_id)
        )
        for body in _base_iter:
            if target_id == GRPC.GET_USER_STATUS:
                parsed = parse_media_companions(body)
                self._mcp_media_companions = parsed.value
            yield body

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
        if thinking_level is None and learning_mode is None and previous:
            if _video_generation.get() and previous.learning_mode_id:
                raise ValueError("Video generation cannot use a learning mode")
            if _video_generation.get():
                return _web_request.set(
                    replace(
                        previous,
                        video_generation=True,
                        video_duration_seconds=_video_duration_seconds.get(),
                        video_aspect_ratio=_video_aspect_ratio.get(),
                        video_format=_video_format.get(),
                    )
                )
            return _web_request.set(previous)

        level_id = resolve_thinking_level_id(thinking_level)
        if thinking_level is not None and level_id is None:
            raise ValueError("thinking_level 仅支持 low/medium/high 或 standard/extended。")

        learning_config = resolve_learning_mode_config(learning_mode)
        if learning_mode is not None and learning_config is None:
            raise ValueError(f"learning_mode 仅支持 {supported_learning_modes()}。")
        if _video_generation.get() and learning_config is not None:
            raise ValueError("Video generation cannot use a learning mode")

        mode_id = resolve_thinking_mode_id(model)
        options = WebRequestOptions(
            thinking_mode_id=mode_id,
            thinking_level_id=level_id,
            thinking_level_name=(
                {"低": "low", "中": "medium", "高": "high", "标准": "standard", "扩展": "extended"}.get(
                    thinking_level.strip().lower(), thinking_level.strip().lower()
                )
                if thinking_level is not None
                else None
            ),
            learning_mode_id=(
                int(learning_config["id"]) if learning_config is not None else None  # type: ignore[call-overload]
            ),
            learning_x9b_field=(str(learning_config["x9b_field"]) if learning_config is not None else None),
            learning_x9b_value=(
                int(learning_config["x9b_value"]) if learning_config is not None else None  # type: ignore[call-overload]
            ),
            image_generation=bool(previous and previous.image_generation),
            image_aspect_ratio=(previous.image_aspect_ratio if previous else None),
            image_resolution=(previous.image_resolution if previous else None),
            image_format=(previous.image_format if previous else None),
            music_generation=bool(previous and previous.music_generation),
            music_duration=(previous.music_duration if previous else None),
            music_vocals=(previous.music_vocals if previous else None),
            music_genre=(previous.music_genre if previous else None),
            video_generation=_video_generation.get(),
            video_duration_seconds=_video_duration_seconds.get(),
            video_aspect_ratio=_video_aspect_ratio.get(),
            video_format=_video_format.get(),
            task_generation=_task_generation.get(),
            task_conversation_id=_task_conversation.get(),
            task_action_choice_id=_task_action_choice.get(),
            notebooks=_notebook_context.get(),
        )
        if not any(
            (
                options.thinking_level_id,
                options.learning_mode_id,
                options.image_generation,
                options.music_generation,
                options.video_generation,
                options.task_generation,
                options.notebooks,
            )
        ):
            return _web_request.set(None)
        return _web_request.set(options)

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
                headers = dict(kwargs.get("headers") or {})
                if request.thinking_level_id is not None:
                    raw_header = headers.get(MODEL_HEADER_KEY)
                    if raw_header is None:
                        if request.thinking_level_id == 4:
                            raise ValueError("Thinking-level model header is unavailable.")
                    else:
                        try:
                            model_header = orjson.loads(raw_header)
                            # The SDK appends thinking level and session ID to
                            # model headers with either capacity layout.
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
            return stream(method, url, *args, **kwargs)  # type: ignore[arg-type,no-any-return]

        session.stream = stream_with_thinking  # type: ignore[method-assign]
        setattr(session, "_mcp_thinking_stream", True)

    async def create_gem(self, name: str, prompt: str, description: str = "") -> Any:
        """Create a custom Gem using the live 17-element oMH3Zd schema (field 17 = [1])."""
        from gemini_webapi.types import Gem

        from .infrastructure.extended_rpcs import create_custom_gem

        created = await create_custom_gem(self, name=name, prompt=prompt, description=description)
        return Gem(
            id=created["id"],
            name=created["name"],
            description=created["description"],
            prompt=created["prompt"],
            predefined=False,
        )

    async def abort_generation(
        self,
        chat_id: str,
        response_id: str | None = None,
        *,
        timeout: float = 3.0,
    ) -> bool:
        """Best-effort NkpXw AbortGeneration call; non-fatal and bounded by timeout."""
        from .infrastructure.extended_rpcs import abort_generation as _abort_generation_rpc

        return await _abort_generation_rpc(self, chat_id, response_id, timeout=timeout)
