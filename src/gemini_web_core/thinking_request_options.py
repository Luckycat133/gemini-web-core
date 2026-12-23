"""Request option dataclasses, context scopes, and payload helpers for ThinkingLevelGeminiClient."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from contextlib import contextmanager
from dataclasses import dataclass
import sys
import logging
from typing import Any, Callable, Iterator

import orjson
from gemini_webapi import GeminiClient
from gemini_webapi.types import AvailableModel

from .infrastructure.rpc_contracts import (
    VideoTransportChanged,
    WebWorkflowTransportChanged,
    apply_image_companion_options,
    apply_image_generation_transport,
    apply_music_companion_options,
    apply_music_generation_transport,
    apply_notebook_attachments,
    apply_task_generation_transport,
    apply_video_generation_transport,
)
from .infrastructure.rpc_parsers import (
    AnimatedGifArtifact,
    CandidateSourceEvidence,
)
from .infrastructure.account_identity import current_account_key
from .services.model_policy import (
    model_policy_family,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WebRequestOptions:
    """Gemini Web fields that are not exposed by gemini-webapi yet."""

    thinking_mode_id: int | None = None
    thinking_level_id: int | None = None
    thinking_level_name: str | None = None
    learning_mode_id: int | None = None
    learning_x9b_field: str | None = None
    learning_x9b_value: int | None = None
    image_generation: bool = False
    image_aspect_ratio: str | None = None
    image_resolution: str | None = None
    image_format: str | None = None
    music_generation: bool = False
    music_duration: str | None = None
    music_vocals: str | None = None
    music_genre: str | None = None
    media_option_ids: tuple[int, ...] = ()
    video_generation: bool = False
    video_duration_seconds: int | None = None
    video_aspect_ratio: str | None = None
    video_format: str | None = None
    video_format_code: int | None = None
    video_has_video_attachment: bool = False
    task_generation: bool = False
    task_conversation_id: str | None = None
    task_action_choice_id: str | None = None
    notebooks: tuple[tuple[str, str], ...] = ()
    apply_no_hang: bool = False


@dataclass
class _MediaReadback:
    active: bool = True
    rate_limit: Exception | None = None


_uncapped_generation: ContextVar[tuple[GeminiClient, asyncio.Task[Any] | None] | None] = ContextVar(
    "gemini_uncapped_generation", default=None
)

_scoped_generation_timeout: ContextVar[tuple[GeminiClient, asyncio.Task[Any] | None, float] | None] = ContextVar(
    "gemini_scoped_generation_timeout", default=None
)

_web_request: ContextVar[WebRequestOptions | None] = ContextVar(
    "gemini_web_request",
    default=None,
)

_video_generation: ContextVar[bool] = ContextVar("gemini_video_generation", default=False)

_video_duration_seconds: ContextVar[int | None] = ContextVar("gemini_video_duration_seconds", default=None)

_video_aspect_ratio: ContextVar[str | None] = ContextVar("gemini_video_aspect_ratio", default=None)

_video_format: ContextVar[str | None] = ContextVar("gemini_video_format", default=None)

_task_generation: ContextVar[bool] = ContextVar("gemini_task_generation", default=False)

_task_conversation: ContextVar[str | None] = ContextVar("gemini_task_conversation", default=None)

_task_action_choice: ContextVar[str | None] = ContextVar("gemini_task_action_choice", default=None)

_notebook_context: ContextVar[tuple[tuple[str, str], ...]] = ContextVar("gemini_notebook_context", default=())

_candidate_evidence: ContextVar[dict[str, tuple[CandidateSourceEvidence, ...]] | None] = ContextVar(
    "gemini_candidate_evidence", default=None
)

_read_chat_animated_gifs: ContextVar[dict[str, tuple[AnimatedGifArtifact, ...]] | None] = ContextVar(
    "gemini_read_chat_animated_gifs", default=None
)

_strict_session_recovery: ContextVar[bool] = ContextVar("gemini_strict_session_recovery", default=False)

_initializing_client: ContextVar[GeminiClient | None] = ContextVar("gemini_initializing_client", default=None)

_media_readback: ContextVar[_MediaReadback | None] = ContextVar("gemini_media_readback", default=None)

_mutation_dispatch_owner: ContextVar[tuple[str, Callable[[], str | None]] | None] = ContextVar(
    "gemini_mutation_dispatch_owner", default=None
)

_no_hang_enabled: ContextVar[bool] = ContextVar("gemini_no_hang_enabled", default=False)


@contextmanager
def mutation_scope(
    *, owner: str | None = None, account_key_provider: Callable[[], str | None] | None = None
) -> Iterator[None]:
    """Keep a single account and disable SDK retries during a mutation."""
    tc_mod = sys.modules.get("gemini_web_core.thinking_client")
    default_provider = (
        getattr(tc_mod, "current_account_key", current_account_key) if tc_mod is not None else current_account_key
    )
    provider = account_key_provider or default_provider
    bound = owner or provider()
    if not bound or provider() != bound:
        raise PermissionError("Gemini account changed or is unavailable.")
    token = _mutation_dispatch_owner.set((bound, provider))
    try:
        yield
    finally:
        _mutation_dispatch_owner.reset(token)


gem_mutation_scope = mutation_scope


@contextmanager
def _media_readback_scope() -> Iterator[None]:
    """Let the media observer handle retries and surface rate limits hidden by SDK parsers."""
    readback = _MediaReadback()
    token = _media_readback.set(readback)
    try:
        yield
        if readback.rate_limit is not None:
            raise readback.rate_limit
    finally:
        readback.active = False
        _media_readback.reset(token)


@contextmanager
def strict_session_recovery_scope() -> Iterator[None]:
    """Leave incomplete session streams to identity-bound application recovery."""
    token = _strict_session_recovery.set(True)
    try:
        yield
    finally:
        _strict_session_recovery.reset(token)


_FLASH_COMPAT_NAMES = frozenset(
    {
        "flash",
        "fast",
        "3.5 flash",
        "3.8 flash",
        "gemini-3-flash",
        "gemini-3-flash-thinking",
        "thinking",
        "gemini-flash",
    }
)


def _policy_family(model: AvailableModel) -> str:
    return model_policy_family(model)


def _task_model_supported(model: AvailableModel) -> bool:
    return model_policy_family(model) in {"flash", "argon", "neon", "carbon"}


def _encode_learning_x9b(field_name: str, value: int) -> list[Any]:
    """Encode the frontend X9b companion request field in JSPB array form."""
    if field_name == "zUa":
        return [[[[[value]]]]]
    if field_name == "QLd":
        return [[[None, [value]]]]
    if field_name == "LYd":
        return [[[None, None, [value]]]]
    if field_name == "h5d":
        return [[[None, None, None, [value]]]]
    raise ValueError(f"unsupported Gemini learning transport field: {field_name}")


def _encode_learning_goa(mode_id: int) -> list[Any]:
    """Encode GOa.H4 selected companion ids in JSPB array form."""
    return [[mode_id]]


def _apply_no_hang_slots(
    inner_request: list[Any],
    *,
    mode_id: int | None,
    level_id: int | None,
) -> bool:
    """Apply browser-captured inner-request slots that prevent silent hangs on paid accounts."""
    if len(inner_request) > 49 and inner_request[49] is not None:
        return False
    changed = False
    if mode_id == 8:
        if len(inner_request) < 99:
            inner_request.extend([None] * (99 - len(inner_request)))
        inner_request[6] = [1]
        inner_request[30] = []
        inner_request[49] = 40
        inner_request[68] = 2
        inner_request[91] = 1
        inner_request[96] = 1
        inner_request[98] = 1
        changed = True
    elif mode_id == 3 or (mode_id in {1, 6} and level_id != 2):
        if len(inner_request) < 50:
            inner_request.extend([None] * (50 - len(inner_request)))
        inner_request[49] = 40
        changed = True
    return changed


def inject_thinking_level(
    request_data: dict[str, Any],
    *,
    mode_id: int,
    level_id: int,
) -> dict[str, Any]:
    """Add the Web UI thinking-level fields to a StreamGenerate request."""
    return inject_web_request_options(
        request_data,
        WebRequestOptions(thinking_mode_id=mode_id, thinking_level_id=level_id),
    )


def inject_web_request_options(
    request_data: dict[str, Any],
    options: WebRequestOptions,
) -> dict[str, Any]:
    """Add Web UI-only fields to a StreamGenerate request."""
    f_req = request_data.get("f.req")
    if options.task_action_choice_id is not None and not options.task_generation:
        raise WebWorkflowTransportChanged("Task confirmation choice requires Task continuation.")
    workflow = (
        options.image_generation or options.music_generation or options.task_generation or bool(options.notebooks)
    )
    if not isinstance(f_req, str):
        if workflow:
            raise WebWorkflowTransportChanged("Web workflow request is unavailable.")
        if options.video_generation:
            raise VideoTransportChanged("Video generation transport request is unavailable")
        return request_data

    try:
        outer_request = orjson.loads(f_req)
    except orjson.JSONDecodeError:
        if workflow:
            raise WebWorkflowTransportChanged("Web workflow envelope changed.") from None
        if options.video_generation:
            raise VideoTransportChanged("Video generation transport envelope changed") from None
        raise
    if not isinstance(outer_request, list) or len(outer_request) < 2:
        if workflow:
            raise WebWorkflowTransportChanged("Web workflow envelope changed.")
        if options.video_generation:
            raise VideoTransportChanged("Video generation transport envelope changed")
        return request_data

    inner_payload = outer_request[1]
    if not isinstance(inner_payload, str):
        if workflow:
            raise WebWorkflowTransportChanged("Web workflow payload is unavailable.")
        if options.video_generation:
            raise VideoTransportChanged("Video generation transport payload is unavailable")
        return request_data

    try:
        inner_request = orjson.loads(inner_payload)
    except orjson.JSONDecodeError:
        if workflow:
            raise WebWorkflowTransportChanged("Web workflow payload changed.") from None
        if options.video_generation:
            raise VideoTransportChanged("Video generation transport payload changed") from None
        raise
    if not isinstance(inner_request, list):
        if workflow:
            raise WebWorkflowTransportChanged("Web workflow request changed.")
        if options.video_generation:
            raise VideoTransportChanged("Video generation transport request shape changed")
        return request_data

    if options.music_generation:
        if (
            options.image_generation
            or options.video_generation
            or options.task_generation
            or options.learning_mode_id
            or options.notebooks
        ):
            raise WebWorkflowTransportChanged("Music generation requires an ordinary music request.")
        apply_music_generation_transport(inner_request)

    if options.image_generation:
        if options.video_generation or options.task_generation or options.learning_mode_id or options.notebooks:
            raise WebWorkflowTransportChanged("Image generation requires an ordinary image request.")
        apply_image_generation_transport(inner_request)

    if (
        not options.apply_no_hang
        and len(inner_request) >= 81
        and not (workflow or options.video_generation or options.learning_mode_id)
        and type(inner_request[79]) is int
        and inner_request[79] > 0
        and type(inner_request[80]) is int
        and inner_request[80] == options.thinking_level_id
    ):
        # The SDK already writes low and high to the ordinary request body.
        return request_data
    if len(inner_request) < 81:
        inner_request.extend([None] * (81 - len(inner_request)))

    if options.learning_mode_id:
        if not options.learning_x9b_field or options.learning_x9b_value is None:
            raise ValueError("learning mode transport metadata is incomplete")
        inner_request[54] = _encode_learning_x9b(
            options.learning_x9b_field,
            options.learning_x9b_value,
        )
        inner_request[55] = _encode_learning_goa(options.learning_mode_id)

    if options.thinking_level_id:
        selector = inner_request[79]
        if (type(selector) is not int or selector <= 0) and options.thinking_mode_id:
            inner_request[79] = options.thinking_mode_id
        inner_request[80] = options.thinking_level_id

    if options.video_generation:
        if options.learning_mode_id:
            raise ValueError("Video generation cannot use a learning mode")
        apply_video_generation_transport(
            inner_request,
            duration_seconds=None if options.video_has_video_attachment else options.video_duration_seconds,
            aspect_ratio=None if options.video_has_video_attachment else options.video_aspect_ratio,
            **(
                {"format_code": options.video_format_code}
                if (options.video_format_code is not None and not options.video_has_video_attachment)
                else {}
            ),
            **({"has_video_attachment": True} if options.video_has_video_attachment else {}),
        )

    if options.media_option_ids:
        if not (options.image_generation or options.music_generation or options.video_generation):
            raise WebWorkflowTransportChanged("Media companion choices require a media composer.")
        if options.music_generation:
            apply_music_companion_options(inner_request, options.media_option_ids)
        elif options.image_generation:
            apply_image_companion_options(inner_request, options.media_option_ids)
        else:
            inner_request[55] = [list(options.media_option_ids)]

    if options.task_generation:
        if options.video_generation or options.learning_mode_id:
            raise ValueError("Task mode cannot be combined with another generation feature.")
        apply_task_generation_transport(
            inner_request, conversation_id=options.task_conversation_id, action_choice_id=options.task_action_choice_id
        )
    if options.notebooks:
        apply_notebook_attachments(inner_request, options.notebooks, use_file_reference=not options.task_generation)
    if options.apply_no_hang and not (workflow or options.video_generation or options.learning_mode_id):
        effective_mode = (
            inner_request[79] if type(inner_request[79]) is int and inner_request[79] > 0 else options.thinking_mode_id
        )
        effective_level = (
            options.thinking_level_id
            if options.thinking_level_id is not None
            else (inner_request[80] if type(inner_request[80]) is int else 1)
        )
        _apply_no_hang_slots(inner_request, mode_id=effective_mode, level_id=effective_level)

    patched = dict(request_data)
    outer_request[1] = orjson.dumps(inner_request).decode("utf-8")
    patched["f.req"] = orjson.dumps(outer_request).decode("utf-8")
    return patched
