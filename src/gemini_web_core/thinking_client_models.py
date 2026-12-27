"""Gemini Web thinking-level transport compatibility."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

from gemini_webapi.client import ChatSession
from gemini_webapi.types import AvailableModel, GeneratedImage

from .services.cleanup_scope import observe_upstream_identity

from .constants import (
    gemini_4_model_family,
    is_auto_model_name,
)
from .services.model_policy import (
    ModelPolicyError,
    current_model_policy,
    model_policy_family,
)

from .thinking_request_options import (
    _FLASH_COMPAT_NAMES,
    _video_generation,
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



class ThinkingClientModelsMixin:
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

