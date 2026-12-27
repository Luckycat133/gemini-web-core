"""Gemini Web thinking-level transport compatibility."""

from __future__ import annotations

import logging
from typing import Any

from gemini_webapi import GeminiClient
from gemini_webapi.client import ChatSession
from gemini_webapi.types import GeneratedImage

from .infrastructure.account_identity import current_account_key as current_account_key  # noqa: F401
from .services.cleanup_scope import observe_upstream_identity
from .thinking_client_generation import ThinkingClientGenerationMixin
from .thinking_client_media import ThinkingClientMediaMixin
from .thinking_client_models import ThinkingClientModelsMixin
from .thinking_client_transport import ThinkingClientTransportMixin


from .thinking_request_options import (
    WebRequestOptions as WebRequestOptions,
    _media_readback_scope,
    gem_mutation_scope,
    inject_thinking_level,
    inject_web_request_options as inject_web_request_options,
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


class ThinkingLevelGeminiClient(
    GeminiClient,
    ThinkingClientGenerationMixin,
    ThinkingClientMediaMixin,
    ThinkingClientModelsMixin,
    ThinkingClientTransportMixin,
):
    """Gemini client that carries the current Web UI thinking-level selector."""

    media_readback_scope = staticmethod(_media_readback_scope)


for _mixin in (
    ThinkingClientGenerationMixin,
    ThinkingClientMediaMixin,
    ThinkingClientModelsMixin,
    ThinkingClientTransportMixin,
):
    for _attr, _value in _mixin.__dict__.items():
        if not _attr.startswith("__") and _attr not in ThinkingLevelGeminiClient.__dict__:
            setattr(ThinkingLevelGeminiClient, _attr, _value)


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
