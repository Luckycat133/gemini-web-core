"""Media generation transport encoders (image, music, video) for Gemini Web RPC requests."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any


class WebWorkflowTransportChanged(RuntimeError):
    code = "UPSTREAM_CHANGED"


@dataclass(frozen=True, slots=True)
class GenerationTransportContract:
    """Observed StreamGenerate mode fields, separate from batch RPC probes."""

    key: str
    mode_index: int
    mode_value: int
    content_options_index: int
    observed: str


VIDEO_GENERATION_TRANSPORT = GenerationTransportContract(
    key="media.video_generation",
    mode_index=49,
    mode_value=11,
    content_options_index=9,
    observed="2026-10-31 Web request and video artifact; 2026-11-06 public Create video route confirms mode 11",
)


class VideoTransportChanged(RuntimeError):
    """The observed video request contract cannot be safely applied."""

    code = "UPSTREAM_CHANGED"


def apply_image_generation_transport(inner_request: Any) -> None:
    """Select the image tool in the legacy Web generation request."""
    if (
        not isinstance(inner_request, list)
        or len(inner_request) <= 49
        or not isinstance(inner_request[0], list)
        or len(inner_request[0]) < 7
        or inner_request[49] not in (None, 14)
    ):
        raise WebWorkflowTransportChanged("Image generation request shape changed.")
    inner_request[49] = 14


_IMAGE_FORMAT_OPTIONS = {64: 1, 65: 2}
_IMAGE_ASPECT_OPTIONS = {61: "1:1", 59: "9:16", 60: "3:4", 62: "4:3", 63: "16:9"}
_IMAGE_STYLE_OPTIONS = {70: 1, 71: 2, 72: 3, 73: 4, 74: 5, 75: 6, 76: 7, 77: 8, 78: 9, 79: 10}
_IMAGE_RESOLUTION_OPTIONS = {80: "1K", 81: "2K"}
_IMAGE_GIF_ALLOWED_ASPECT_OPTIONS = frozenset({59, 63})


def apply_image_companion_options(inner_request: Any, option_ids: tuple[int, ...]) -> None:
    """Encode confirmed Image companion options in query[55] and query[0][9][6][1]."""
    if (
        not isinstance(inner_request, list)
        or len(inner_request) <= 55
        or inner_request[49] != 14
        or not isinstance(inner_request[0], list)
        or len(inner_request[0]) < 7
        or not isinstance(option_ids, tuple)
        or not option_ids
    ):
        raise WebWorkflowTransportChanged("Image companion request shape changed.")
    if any(type(value) is not int for value in option_ids) or len(set(option_ids)) != len(option_ids):
        raise WebWorkflowTransportChanged("Image companion choices are invalid.")
    aspect_value: str | None = None
    aspect_option_id: int | None = None
    format_value: int | None = None
    style_value: int | None = None
    resolution_value: str | None = None
    for option_id in option_ids:
        if option_id in _IMAGE_ASPECT_OPTIONS:
            if aspect_value is not None:
                raise WebWorkflowTransportChanged("Image companion aspect ratio choices conflict.")
            aspect_value = _IMAGE_ASPECT_OPTIONS[option_id]
            aspect_option_id = option_id
        elif option_id in _IMAGE_FORMAT_OPTIONS:
            if format_value is not None:
                raise WebWorkflowTransportChanged("Image companion format choices conflict.")
            format_value = _IMAGE_FORMAT_OPTIONS[option_id]
        elif option_id in _IMAGE_STYLE_OPTIONS:
            if style_value is not None:
                raise WebWorkflowTransportChanged("Image companion style choices conflict.")
            style_value = _IMAGE_STYLE_OPTIONS[option_id]
        elif option_id in _IMAGE_RESOLUTION_OPTIONS:
            if resolution_value is not None:
                raise WebWorkflowTransportChanged("Image companion resolution choices conflict.")
            resolution_value = _IMAGE_RESOLUTION_OPTIONS[option_id]
        else:
            raise WebWorkflowTransportChanged("Image companion option is not in the observed transport contract.")
    if format_value == 1:
        if resolution_value is not None or style_value is not None:
            raise WebWorkflowTransportChanged("Image GIF format disables resolution and style companions.")
        if aspect_option_id is not None and aspect_option_id not in _IMAGE_GIF_ALLOWED_ASPECT_OPTIONS:
            raise WebWorkflowTransportChanged("Image GIF format only supports 9:16 or 16:9 aspect ratios.")
    parameters: list[Any] = [None, aspect_value, format_value, style_value, resolution_value]
    while parameters and parameters[-1] is None:
        parameters.pop()
    if not parameters:
        raise WebWorkflowTransportChanged("Image companion choices contain no observed native parameters.")
    selection = [list(option_ids)]
    if inner_request[55] not in (None, [], selection):
        raise WebWorkflowTransportChanged("Image companion selection metadata conflicts with the request.")
    content = deepcopy(inner_request[0])
    content.extend([None] * max(0, 10 - len(content)))
    context = content[9]
    if context is None:
        context = []
    if not isinstance(context, list):
        raise WebWorkflowTransportChanged("Image content context shape changed.")
    context.extend([None] * max(0, 7 - len(context)))
    media = context[6]
    if media is None:
        media = []
    if not isinstance(media, list):
        raise WebWorkflowTransportChanged("Image content options shape changed.")
    media.extend([None] * max(0, 2 - len(media)))
    if media[0] not in (None, []) or any(value not in (None, []) for value in media[2:]):
        raise WebWorkflowTransportChanged("Image content conflicts with another media type.")
    existing = media[1]
    if existing not in (None, []):
        if not isinstance(existing, list):
            raise WebWorkflowTransportChanged("Image native parameter shape changed.")
        comparable = existing.copy()
        while comparable and comparable[-1] is None:
            comparable.pop()
        if comparable != parameters:
            raise WebWorkflowTransportChanged("Image native parameters conflict with the selected choices.")
    media[1] = parameters
    context[6] = media
    content[9] = context
    inner_request[0] = content
    inner_request[55] = selection


def apply_music_generation_transport(inner_request: Any) -> None:
    """Select the current official Web Create music composer feature."""
    if (
        not isinstance(inner_request, list)
        or len(inner_request) <= 49
        or not isinstance(inner_request[0], list)
        or len(inner_request[0]) < 7
        or inner_request[49] not in (None, 21)
    ):
        raise WebWorkflowTransportChanged("Music generation request shape changed.")
    inner_request[49] = 21


_MUSIC_DURATION_OPTIONS = {23: 1, 24: 2, 25: 3, 42: 4, 43: 5}
_MUSIC_VOCAL_OPTIONS = {26: 1, 27: 2, 69: 3}
_MUSIC_GENRE_OPTIONS = {option_id: option_id - 27 for option_id in range(28, 41)}
_MUSIC_CUSTOM_GENRE_OPTIONS = frozenset({41, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 56, 57, 68})


def apply_music_companion_options(inner_request: Any, option_ids: tuple[int, ...]) -> None:
    """Encode the same confirmed choices in selection metadata and music input."""
    if (
        not isinstance(inner_request, list)
        or len(inner_request) <= 55
        or inner_request[49] != 21
        or not isinstance(inner_request[0], list)
        or len(inner_request[0]) < 7
        or not isinstance(option_ids, tuple)
        or not option_ids
    ):
        raise WebWorkflowTransportChanged("Music companion request shape changed.")
    if any(type(value) is not int for value in option_ids) or len(set(option_ids)) != len(option_ids):
        raise WebWorkflowTransportChanged("Music companion choices are invalid.")
    parameters: list[int | None] = [None, None, None]
    chosen_categories: set[int] = set()
    value: int | None
    for option_id in option_ids:
        if option_id in _MUSIC_DURATION_OPTIONS:
            category, value = 0, _MUSIC_DURATION_OPTIONS[option_id]
        elif option_id in _MUSIC_VOCAL_OPTIONS:
            category, value = 1, _MUSIC_VOCAL_OPTIONS[option_id]
        elif option_id in _MUSIC_GENRE_OPTIONS or option_id in _MUSIC_CUSTOM_GENRE_OPTIONS:
            category, value = 2, _MUSIC_GENRE_OPTIONS.get(option_id)
        else:
            raise WebWorkflowTransportChanged("Music companion option is not in the observed transport contract.")
        if category in chosen_categories:
            raise WebWorkflowTransportChanged("Music companion choices conflict.")
        chosen_categories.add(category)
        parameters[category] = value
    while parameters and parameters[-1] is None:
        parameters.pop()
    has_only_custom_genre = (
        not parameters and len(option_ids) == 1 and option_ids[0] in _MUSIC_CUSTOM_GENRE_OPTIONS and option_ids[0] != 41
    )
    if not parameters and not has_only_custom_genre:
        raise WebWorkflowTransportChanged("Music companion choices contain no observed native parameters.")
    selection = [list(option_ids)]
    if inner_request[55] not in (None, [], selection):
        raise WebWorkflowTransportChanged("Music companion selection metadata conflicts with the request.")
    if not parameters:
        inner_request[55] = selection
        return
    content = deepcopy(inner_request[0])
    content.extend([None] * max(0, 10 - len(content)))
    context = content[9]
    if context is None:
        context = []
    if not isinstance(context, list):
        raise WebWorkflowTransportChanged("Music content context shape changed.")
    context.extend([None] * max(0, 7 - len(context)))
    media = context[6]
    if media is None:
        media = []
    if not isinstance(media, list):
        raise WebWorkflowTransportChanged("Music content options shape changed.")
    media.extend([None] * max(0, 3 - len(media)))
    if any(value not in (None, []) for value in media[:2]):
        raise WebWorkflowTransportChanged("Music content conflicts with another media type.")
    existing = media[2]
    if existing not in (None, []):
        if not isinstance(existing, list):
            raise WebWorkflowTransportChanged("Music native parameter shape changed.")
        comparable = existing.copy()
        while comparable and comparable[-1] is None:
            comparable.pop()
        if comparable != parameters:
            raise WebWorkflowTransportChanged("Music native parameters conflict with the selected choices.")
    media[2] = parameters
    context[6] = media
    content[9] = context
    inner_request[0] = content
    inner_request[55] = selection


VIDEO_DURATION_CODES: dict[int, int] = {10: 1, 15: 2}
VIDEO_ASPECT_RATIO_CODES: dict[str, int] = {"16:9": 1, "9:16": 2}
VIDEO_FORMAT_CODES: dict[int, int] = {66: 1, 67: 2}


def apply_video_generation_transport(
    inner_request: Any,
    *,
    duration_seconds: int | None = None,
    aspect_ratio: str | None = None,
    format_code: int | None = None,
    has_video_attachment: bool = False,
) -> None:
    """Apply observed video fields only to a validated SDK nonce/context request."""
    if has_video_attachment:
        if duration_seconds is not None or aspect_ratio is not None or format_code is not None:
            raise ValueError(
                "duration_seconds, aspect_ratio, and format_code cannot be set when editing an uploaded video"
            )
    if duration_seconds is not None and (
        isinstance(duration_seconds, bool) or duration_seconds not in VIDEO_DURATION_CODES
    ):
        raise ValueError("duration_seconds must be 10 or 15")
    if aspect_ratio is not None and (
        not isinstance(aspect_ratio, str) or aspect_ratio.strip() not in VIDEO_ASPECT_RATIO_CODES
    ):
        raise ValueError("aspect_ratio must be '16:9' or '9:16'")
    if format_code is not None and (type(format_code) is not int or format_code not in VIDEO_FORMAT_CODES.values()):
        raise ValueError("format_code must be an observed video format code (1 for GIF or 2 for video)")
    if format_code == VIDEO_FORMAT_CODES[66] and duration_seconds is not None:
        raise ValueError("duration_seconds is not supported for GIF video format")
    if not isinstance(inner_request, list) or len(inner_request) <= 55:
        raise VideoTransportChanged("Video generation transport request shape changed")
    content = inner_request[0]
    if not isinstance(content, list) or len(content) < 7:
        raise VideoTransportChanged("Video generation content request shape changed")
    if not isinstance(inner_request[3], str) or not inner_request[3].startswith("!"):
        raise VideoTransportChanged("Video generation transport nonce is unavailable")
    if not isinstance(inner_request[4], str) or not inner_request[4]:
        raise VideoTransportChanged("Video generation transport context is unavailable")
    if inner_request[49] != 1 or inner_request[54] != [[[[[1]]]]] or inner_request[55] != [[1]]:
        raise VideoTransportChanged("Video generation transport scaffolding changed")
    if len(content) > VIDEO_GENERATION_TRANSPORT.content_options_index and content[9] is not None:
        raise VideoTransportChanged("Video generation content options already present")
    while len(content) <= VIDEO_GENERATION_TRANSPORT.content_options_index:
        content.append(None)
    inner_request[VIDEO_GENERATION_TRANSPORT.mode_index] = VIDEO_GENERATION_TRANSPORT.mode_value
    inner_request[54] = []
    inner_request[55] = [[1]]
    if has_video_attachment:
        return
    duration_code = VIDEO_DURATION_CODES[duration_seconds] if duration_seconds is not None else None
    aspect_code = VIDEO_ASPECT_RATIO_CODES[aspect_ratio.strip()] if aspect_ratio is not None else 1
    video_options = [None, None, duration_code, aspect_code]
    if format_code is not None:
        video_options.append(format_code)
    content[VIDEO_GENERATION_TRANSPORT.content_options_index] = [None] * 6 + [[video_options]]
