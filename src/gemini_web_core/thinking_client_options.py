"""Request option assembly and stream decoding helpers for ThinkingLevelGeminiClient."""

from __future__ import annotations

from dataclasses import replace
import re
from typing import Any, Callable

import orjson
from gemini_webapi.constants import MODEL_HEADER_KEY

from .constants import (
    resolve_learning_mode_config,
    resolve_thinking_level_id,
    resolve_thinking_mode_id,
    supported_learning_modes,
)
from .infrastructure.media_companions import MediaCompanionCatalog
from .infrastructure.rpc_parsers import (
    extract_animated_gif_artifacts,
    parse_candidate_attribution_sources,
)
from .services.model_policy import ModelPolicyError
from .thinking_request_options import WebRequestOptions

_THINKING_LEVEL_ALIASES: dict[str, str] = {
    "低": "low",
    "中": "medium",
    "高": "high",
    "标准": "standard",
    "扩展": "extended",
}

_MUSIC_TITLES: dict[tuple[int, str], set[str]] = {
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


def build_web_request_options(
    previous: WebRequestOptions | None,
    model: Any,
    thinking_level: str | None,
    learning_mode: str | None,
    *,
    video_generation: bool,
    video_duration_seconds: int | None,
    video_aspect_ratio: str | None,
    video_format: str | None,
    task_generation: bool,
    task_conversation_id: str | None,
    task_action_choice_id: str | None,
    notebooks: tuple[tuple[str, str], ...],
) -> tuple[bool, WebRequestOptions | None]:
    """Build request options for _set_web_request.

    Returns `(should_set, options)` where `should_set=False` means the caller
    should keep `previous` unchanged (used for passthrough video scopes).
    """
    if thinking_level is None and learning_mode is None and previous:
        if video_generation and previous.learning_mode_id:
            raise ValueError("Video generation cannot use a learning mode")
        if video_generation:
            return True, replace(
                previous,
                video_generation=True,
                video_duration_seconds=video_duration_seconds,
                video_aspect_ratio=video_aspect_ratio,
                video_format=video_format,
            )
        return False, previous

    level_id = resolve_thinking_level_id(thinking_level)
    if thinking_level is not None and level_id is None:
        raise ValueError("thinking_level 仅支持 low/medium/high 或 standard/extended。")

    learning_config = resolve_learning_mode_config(learning_mode)
    if learning_mode is not None and learning_config is None:
        raise ValueError(f"learning_mode 仅支持 {supported_learning_modes()}。")
    if video_generation and learning_config is not None:
        raise ValueError("Video generation cannot use a learning mode")

    mode_id = resolve_thinking_mode_id(model)
    normalized_level_name: str | None = None
    if thinking_level is not None:
        cleaned = thinking_level.strip().lower()
        normalized_level_name = _THINKING_LEVEL_ALIASES.get(cleaned, cleaned)

    options = WebRequestOptions(
        thinking_mode_id=mode_id,
        thinking_level_id=level_id,
        thinking_level_name=normalized_level_name,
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
        video_generation=video_generation,
        video_duration_seconds=video_duration_seconds,
        video_aspect_ratio=video_aspect_ratio,
        video_format=video_format,
        task_generation=task_generation,
        task_conversation_id=task_conversation_id,
        task_action_choice_id=task_action_choice_id,
        notebooks=notebooks,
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
        return True, None
    return True, options


def resolve_media_companion_options(catalog: Any, options: WebRequestOptions) -> tuple[int, ...]:
    """Resolve media companion option IDs from a MediaCompanionCatalog."""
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
                choice for group in formats for choice in group.options if choice.id == wanted_id and choice.available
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
                    selected = [
                        item
                        for item in selected
                        if item not in {choice.id for group in aspects for choice in group.options}
                    ]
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
                choice for choice in group.options if choice.available and choice.title.strip().upper() == target_res
            ]
            if len(matches) != 1:
                raise ModelPolicyError(f"Image resolution '{target_res}' is unavailable in the current Web catalog.")
            selected = [
                item
                for item in selected
                if item not in {choice.id for group in resolutions for choice in group.options}
            ]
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
                item for item in selected if item not in {choice.id for group in formats for choice in group.options}
            ]
            selected.append(video_choices[0].id)
        elif is_video_gif:
            raise ModelPolicyError("GIF video format is unavailable in the current Web catalog.")
        if is_video_gif:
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
            selected = [
                item for item in selected if item not in {choice.id for group in groups for choice in group.options}
            ]
            selected.append(matches[0].id)
        return tuple(dict.fromkeys(selected))
    if mode == 21:
        music_groups = catalog.by_mode.get(21, ())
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
            allowed = _MUSIC_TITLES.get((group_id, requested), {requested.lower()})
            matches = [
                choice for choice in group.options if choice.available and choice.title.strip().lower() in allowed
            ]
            if len(matches) == 1:
                selected = [
                    item for item in selected if item not in {choice.id for group in groups for choice in group.options}
                ]
                selected.append(matches[0].id)
    return tuple(dict.fromkeys(selected))


def decode_candidate_payload(
    result: Any,
    candidate_data: list[Any],
    cid: str,
    rid: str,
    rcid: str,
    *,
    evidence: dict[str, Any] | None,
    options: WebRequestOptions | None,
    build_animated_gif_images: Callable[..., list[Any]],
) -> Any:
    """Enrich parsed candidate tuples with attribution evidence, GIFs, and learning docs."""
    if evidence is not None:
        evidence[rcid] = parse_candidate_attribution_sources(candidate_data)
    if isinstance(result, tuple) and len(result) >= 4 and isinstance(result[3], list):
        candidate_gifs = extract_animated_gif_artifacts(candidate_data)
        if candidate_gifs:
            extra = build_animated_gif_images(
                candidate_gifs,
                result[3],
                cid=cid,
                rid=rid,
                rcid=rcid,
            )
            if extra:
                result = (*result[:3], [*result[3], *extra], *result[4:])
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


def apply_thinking_stream_headers(headers: dict[str, Any], request: WebRequestOptions) -> dict[str, Any]:
    """Apply thinking-level header mutations for stream requests."""
    updated = dict(headers)
    if request.thinking_level_id is not None:
        raw_header = updated.get(MODEL_HEADER_KEY)
        if raw_header is None:
            if request.thinking_level_id == 4:
                raise ValueError("Thinking-level model header is unavailable.")
        else:
            try:
                model_header = orjson.loads(raw_header)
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
                    updated[MODEL_HEADER_KEY] = orjson.dumps(model_header).decode()
            except (ValueError, TypeError):
                raise ValueError("Thinking-level model header has changed.") from None
    updated["x-goog-ext-73010990-jspb"] = "[0,0,0]"
    return updated
