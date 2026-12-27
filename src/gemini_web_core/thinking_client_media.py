"""Gemini Web thinking-level transport compatibility."""

from __future__ import annotations

import logging
import re
from typing import Any

from gemini_webapi.client import ChatSession
from gemini_webapi.types import GeneratedImage

from .services.cleanup_scope import observe_upstream_identity

from .infrastructure.rpc_parsers import (
    AnimatedGifArtifact,
    extract_animated_gif_artifacts,
    parse_candidate_attribution_sources,
)
from .infrastructure.media_companions import MediaCompanionCatalog
from .services.model_policy import (
    ModelPolicyError,
)

from .thinking_request_options import (
    WebRequestOptions,
    _candidate_evidence,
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



class ThinkingClientMediaMixin:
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

    def _media_companion_options(self, options: WebRequestOptions) -> tuple[int, ...]:
        catalog = getattr(self, "_mcp_media_companions", None)
        if not isinstance(catalog, MediaCompanionCatalog):
            return ()
        mode = 11 if options.video_generation else 14 if options.image_generation else 21
        selected = list(catalog.default_option_ids(mode))
        if mode == 14:
            groups_14 = catalog.by_mode.get(14, ())
            is_gif = (options.image_format or "").strip().lower() == "gif"
            if is_gif:
                if options.image_resolution:
                    raise ModelPolicyError("Image resolution is not supported for GIF format.")
                if options.image_aspect_ratio and options.image_aspect_ratio.strip() not in {"9:16", "16:9"}:
                    raise ModelPolicyError("GIF image format only supports '9:16' or '16:9' aspect_ratio.")
            formats = [group for group in groups_14 if group.id == 20 and group.available]
            if formats:
                wanted_id = 64 if is_gif else 65
                img_choices = [
                    choice
                    for group in formats
                    for choice in group.options
                    if choice.id == wanted_id and choice.available
                ]
                if len(img_choices) == 1:
                    selected = [
                        item
                        for item in selected
                        if item not in {choice.id for group in formats for choice in group.options}
                    ]
                    selected.append(wanted_id)
                elif wanted_id == 64:
                    raise ModelPolicyError("GIF image format is unavailable in the current Web catalog.")
            elif is_gif:
                raise ModelPolicyError("GIF image format is unavailable in the current Web catalog.")
            if is_gif:
                # Live GetUserStatus option 64 disables groups 22/23 and non-9:16/16:9 ratios (61, 60, 62).
                disabled_group_option_ids = {
                    choice.id for group in groups_14 if group.id in {22, 23} for choice in group.options
                } | {61, 60, 62}
                selected = [item for item in selected if item not in disabled_group_option_ids]
            if options.image_aspect_ratio:
                aspects = [group for group in groups_14 if group.id == 19 and group.available]
                if len(aspects) == 1:
                    group = aspects[0]
                    target_ratio = options.image_aspect_ratio.strip()
                    matches = [
                        choice
                        for choice in group.options
                        if choice.available and (choice.title.strip() == target_ratio or target_ratio in choice.title)
                    ]
                    if len(matches) == 1:
                        selected = [item for item in selected if item not in {choice.id for choice in group.options}]
                        selected.append(matches[0].id)
            if options.image_resolution:
                target_res = options.image_resolution.strip().upper()
                if target_res not in {"1K", "2K"}:
                    raise ModelPolicyError("Image resolution must be '1K' or '2K'.")
                resolutions = [group for group in groups_14 if group.id == 23 and group.available]
                if len(resolutions) != 1:
                    raise ModelPolicyError("Image resolution is unavailable in the current Web catalog.")
                group = resolutions[0]
                matches = [
                    choice
                    for choice in group.options
                    if choice.available and choice.title.strip().upper() == target_res
                ]
                if len(matches) != 1:
                    raise ModelPolicyError(
                        f"Image resolution '{target_res}' is unavailable in the current Web catalog."
                    )
                selected = [item for item in selected if item not in {choice.id for choice in group.options}]
                selected.append(matches[0].id)
            return tuple(dict.fromkeys(selected))
        if mode == 11:
            is_video_gif = (options.video_format or "").strip().lower() == "gif"
            if is_video_gif and options.video_duration_seconds is not None:
                raise ModelPolicyError("Video duration_seconds is not supported for GIF format.")
            groups_11 = catalog.by_mode.get(mode, ())
            formats = [group for group in groups_11 if group.id == 21 and group.available]
            if formats:
                wanted_video_id = 66 if is_video_gif else 67
                video_choices = [
                    choice
                    for group in formats
                    for choice in group.options
                    if choice.id == wanted_video_id and choice.available
                ]
                if len(video_choices) != 1:
                    label = "GIF video format" if wanted_video_id == 66 else "Video format"
                    raise ModelPolicyError(f"{label} is unavailable in the current Web catalog.")
                selected = [
                    item
                    for item in selected
                    if item not in {choice.id for group in formats for choice in group.options}
                ]
                selected.append(video_choices[0].id)
            elif is_video_gif:
                raise ModelPolicyError("GIF video format is unavailable in the current Web catalog.")
            if is_video_gif:
                # Live GetUserStatus option 66 disables duration group 11.
                duration_ids = {choice.id for group in groups_11 if group.id == 11 for choice in group.options}
                selected = [item for item in selected if item not in duration_ids]
            for group_id, requested in ((11, options.video_duration_seconds), (12, options.video_aspect_ratio)):
                if requested is None:
                    continue
                groups = [group for group in groups_11 if group.id == group_id and group.available]
                if len(groups) != 1:
                    raise ModelPolicyError("The requested video option is unavailable in the current Web catalog.")
                group = groups[0]
                matches = [
                    choice
                    for choice in group.options
                    if choice.available
                    and (
                        re.search(rf"(?<![0-9]){requested}(?![0-9])", choice.title)
                        if group_id == 11
                        else str(requested) in choice.title
                    )
                ]
                if len(matches) != 1:
                    raise ModelPolicyError("The requested video option is unavailable in the current Web catalog.")
                selected = [item for item in selected if item not in {choice.id for choice in group.options}]
                selected.append(matches[0].id)
            return tuple(dict.fromkeys(selected))
        if mode == 21:
            music_groups = catalog.by_mode.get(21, ())
            _music_titles = {
                (16, "short"): {"短版", "short"},
                (16, "standard"): {"标准", "standard"},
                (17, "instrumental"): {"纯音乐", "instrumental"},
                (17, "vocals"): {"开启人声", "人声", "vocals", "with vocals"},
                (17, "auto"): {"自定义", "auto", "custom"},
                (18, "auto"): {"自定义", "auto", "custom"},
                (18, "pop"): {"流行", "pop"},
                (18, "hip_hop"): {"嘻哈与说唱", "hip hop & rap", "hip-hop & rap", "hip hop"},
                (18, "rock"): {"摇滚", "rock"},
                (18, "kpop"): {"韩国流行音乐", "k-pop", "kpop"},
                (18, "latin"): {"拉丁", "latin"},
                (18, "electronic"): {"电子", "electronic"},
                (18, "rnb"): {"r&b", "r & b"},
                (18, "country"): {"乡村", "country"},
                (18, "afrobeats"): {"非洲节拍", "afrobeats"},
                (18, "reggae"): {"雷鬼", "reggae"},
                (18, "jazz_blues"): {"爵士与布鲁斯", "jazz & blues", "jazz and blues"},
                (18, "classical"): {"古典", "classical"},
                (18, "folk"): {"民谣", "folk"},
                (18, "lofi"): {"低保真", "lo-fi", "lofi"},
                (18, "acoustic"): {"原声", "acoustic"},
                (18, "cinematic"): {"电影配乐", "cinematic"},
                (18, "ambient"): {"氛围音乐", "ambient"},
            }
            for group_id, requested in (
                (16, options.music_duration),
                (17, options.music_vocals),
                (18, options.music_genre),
            ):
                if not requested:
                    continue
                groups = [group for group in music_groups if group.id == group_id and group.available]
                if len(groups) != 1:
                    continue
                group = groups[0]
                allowed = _music_titles.get((group_id, requested), {requested.lower()})
                matches = [
                    choice for choice in group.options if choice.available and choice.title.strip().lower() in allowed
                ]
                if len(matches) == 1:
                    selected = [item for item in selected if item not in {choice.id for choice in group.options}]
                    selected.append(matches[0].id)
        return tuple(dict.fromkeys(selected))

    def _parse_candidate(self, candidate_data: list[Any], cid: str, rid: str, rcid: str) -> Any:
        result = super()._parse_candidate(candidate_data, cid, rid, rcid)
        evidence = _candidate_evidence.get()
        if evidence is not None:
            evidence[rcid] = parse_candidate_attribution_sources(candidate_data)
        if isinstance(result, tuple) and len(result) >= 4 and isinstance(result[3], list):
            candidate_gifs = extract_animated_gif_artifacts(candidate_data)
            if candidate_gifs:
                extra = self._build_animated_gif_images(
                    candidate_gifs,
                    result[3],
                    cid=cid,
                    rid=rid,
                    rcid=rcid,
                )
                if extra:
                    result = (*result[:3], [*result[3], *extra], *result[4:])
        options = _web_request.get()
        if (
            options
            and options.learning_mode_id == 8
            and isinstance(candidate_data, list)
            and len(candidate_data) > 30
            and isinstance(candidate_data[30], list)
            and candidate_data[30]
            and isinstance(candidate_data[30][0], list)
            and isinstance(result, tuple)
            and len(result) >= 1
            and isinstance(result[0], str)
        ):
            doc = candidate_data[30][0]
            if len(doc) <= 3 or not doc[3]:
                doc_title = doc[2] if len(doc) > 2 and isinstance(doc[2], str) else ""
                doc_body = ""
                if len(doc) > 4 and isinstance(doc[4], str) and doc[4].strip():
                    doc_body = doc[4]
                elif len(doc) > 17 and isinstance(doc[17], list) and doc[17] and isinstance(doc[17][0], str):
                    doc_body = doc[17][0]
                if doc_body.strip() and doc_body.strip() not in result[0]:
                    header = f"## {doc_title.strip()}\n\n" if doc_title.strip() else ""
                    merged = f"{result[0].rstrip()}\n\n{header}{doc_body}".strip()
                    result = (merged, *result[1:])
        return result

