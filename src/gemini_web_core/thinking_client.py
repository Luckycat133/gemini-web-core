"""Gemini Web thinking-level transport compatibility."""

from __future__ import annotations

import logging

from gemini_webapi import GeminiClient

from . import _install_gemini_webapi_compatibility_aliases

from .infrastructure.account_identity import current_account_key as current_account_key  # noqa: F401
from .infrastructure.model_policy_store import ModelPolicyStore as ModelPolicyStore  # noqa: F401
from .thinking_client_generation import ThinkingClientGenerationMixin
from .thinking_client_media import ThinkingClientMediaMixin
from .thinking_client_models import (
    AnimatedGeneratedImage as AnimatedGeneratedImage,
    ThinkingClientModelsMixin,
    _ObservedChatSession as _ObservedChatSession,
)
from .thinking_client_scopes import ThinkingClientScopesMixin
from .thinking_client_transport import ThinkingClientTransportMixin


from .thinking_request_options import (
    WebRequestOptions as WebRequestOptions,
    _candidate_evidence as _candidate_evidence,
    _media_readback_scope,
    _web_request as _web_request,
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
_install_gemini_webapi_compatibility_aliases()

__all__ = [
    "gem_mutation_scope",
    "inject_thinking_level",
    "mutation_scope",
]


class ThinkingLevelGeminiClient(
    ThinkingClientGenerationMixin,
    ThinkingClientScopesMixin,
    ThinkingClientMediaMixin,
    ThinkingClientModelsMixin,
    ThinkingClientTransportMixin,
    GeminiClient,
):
    """Gemini client that carries the current Web UI thinking-level selector."""

    media_readback_scope = staticmethod(_media_readback_scope)


for _mixin in (
    ThinkingClientGenerationMixin,
    ThinkingClientScopesMixin,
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
