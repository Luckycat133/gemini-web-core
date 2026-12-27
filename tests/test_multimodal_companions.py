"""Tests for Gemini Web multimodal companion options (Image 1K/2K/GIF, Video GIF, Music custom genre)."""

from __future__ import annotations

from copy import deepcopy
from types import MappingProxyType

import pytest

from gemini_web_core.infrastructure.media_companions import (
    MediaCompanion,
    MediaCompanionCatalog,
    MediaCompanionOption,
)
from gemini_web_core.infrastructure.rpc_contracts import (
    VIDEO_FORMAT_CODES,
    WebWorkflowTransportChanged,
    apply_image_companion_options,
    apply_music_companion_options,
    apply_video_generation_transport,
)
from gemini_web_core.services.model_policy import ModelPolicyError
from gemini_web_core.thinking_client import ThinkingLevelGeminiClient, WebRequestOptions


def _image_request() -> list:
    body = [None] * 81
    body[0] = ["prompt", 0, None, None, None, None, 0]
    body[49] = 14
    return body


def _video_request() -> list:
    body = [None] * 56
    body[0] = ["prompt", None, None, None, None, None, None]
    body[3] = "!nonce"
    body[4] = "context"
    body[49] = 1
    body[54] = [[[[[1]]]]]
    body[55] = [[1]]
    return body


def _music_request() -> list:
    body = [None] * 81
    body[0] = ["prompt", 0, None, None, None, None, 0]
    body[49] = 21
    return body


def _live_catalog() -> MediaCompanionCatalog:
    mode_14 = (
        MediaCompanion(
            id=19,
            mode=14,
            title="宽高比",
            selection_mode=1,
            available=True,
            options=(
                MediaCompanionOption(61, "1:1", False, True, 248),
                MediaCompanionOption(59, "9:16", False, True, 248),
                MediaCompanionOption(60, "3:4", False, True, 248),
                MediaCompanionOption(62, "4:3", False, True, 248),
                MediaCompanionOption(63, "16:9", False, True, 248),
            ),
            required_capability=248,
        ),
        MediaCompanion(
            id=20,
            mode=14,
            title="格式",
            selection_mode=1,
            available=True,
            options=(
                MediaCompanionOption(65, "图片", False, True, 247),
                MediaCompanionOption(64, "GIF", False, True, 247),
            ),
            required_capability=247,
        ),
        MediaCompanion(
            id=23,
            mode=14,
            title="分辨率",
            selection_mode=1,
            available=True,
            options=(
                MediaCompanionOption(80, "1K", False, True, 248),
                MediaCompanionOption(81, "2K", False, True, 248),
            ),
            required_capability=248,
        ),
    )
    mode_11 = (
        MediaCompanion(
            id=11,
            mode=11,
            title="时长",
            selection_mode=1,
            available=True,
            options=(
                MediaCompanionOption(13, "10 秒", True, True, 185),
                MediaCompanionOption(14, "15 秒", False, True, 185),
            ),
            required_capability=185,
        ),
        MediaCompanion(
            id=12,
            mode=11,
            title="宽高比",
            selection_mode=1,
            available=True,
            options=(
                MediaCompanionOption(16, "横向 (16:9)", True, True, 185),
                MediaCompanionOption(17, "纵向 (9:16)", False, True, 185),
            ),
            required_capability=185,
        ),
        MediaCompanion(
            id=21,
            mode=11,
            title="格式",
            selection_mode=1,
            available=True,
            options=(
                MediaCompanionOption(67, "视频", False, True, 246),
                MediaCompanionOption(66, "GIF", False, True, 246),
            ),
            required_capability=246,
        ),
    )
    return MediaCompanionCatalog(
        by_mode=MappingProxyType({11: mode_11, 14: mode_14, 21: ()}),
        capabilities=frozenset({185, 246, 247, 248}),
    )


def test_image_resolution_1k_and_2k_encode_to_field_five():
    body = _image_request()
    apply_image_companion_options(body, (65, 63, 81))
    assert body[55] == [[65, 63, 81]]
    assert body[0][9][6][1] == [None, "16:9", 2, None, "2K"]

    body_1k = _image_request()
    apply_image_companion_options(body_1k, (80,))
    assert body_1k[55] == [[80]]
    assert body_1k[0][9][6][1] == [None, None, None, None, "1K"]


def test_image_gif_rejects_resolution_and_non_widescreen_aspect():
    for bad_ids in ((64, 80), (64, 81), (64, 61), (64, 60), (64, 62), (64, 70)):
        body = _image_request()
        original = deepcopy(body)
        with pytest.raises(WebWorkflowTransportChanged):
            apply_image_companion_options(body, bad_ids)
        assert body == original

    body_ok = _image_request()
    apply_image_companion_options(body_ok, (64, 59))
    assert body_ok[0][9][6][1] == [None, "9:16", 1]


def test_video_gif_format_code_1_and_duration_exclusion():
    assert VIDEO_FORMAT_CODES == {66: 1, 67: 2}
    req = _video_request()
    apply_video_generation_transport(req, aspect_ratio="9:16", format_code=VIDEO_FORMAT_CODES[66])
    assert req[49] == 11
    assert req[0][9] == [None] * 6 + [[[None, None, None, 2, 1]]]

    req_bad = _video_request()
    original = deepcopy(req_bad)
    with pytest.raises(ValueError, match="duration_seconds"):
        apply_video_generation_transport(req_bad, duration_seconds=10, format_code=VIDEO_FORMAT_CODES[66])
    assert req_bad == original


def test_music_custom_genre_only_sets_selection_without_crash():
    body = _music_request()
    apply_music_companion_options(body, (44,))
    assert body[55] == [[44]]
    assert len(body[0]) == 7

    # Option 41 ("custom/auto" alone) still carries no explicit genre choice.
    body_41 = _music_request()
    with pytest.raises(WebWorkflowTransportChanged):
        apply_music_companion_options(body_41, (41,))


def test_thinking_client_companion_options_image_resolution_and_gif_constraints():
    client = ThinkingLevelGeminiClient.__new__(ThinkingLevelGeminiClient)
    client._mcp_media_companions = _live_catalog()

    assert client._media_companion_options(
        WebRequestOptions(image_generation=True, image_aspect_ratio="16:9", image_resolution="2k")
    ) == (65, 63, 81)
    assert client._media_companion_options(
        WebRequestOptions(image_generation=True, image_format="gif", image_aspect_ratio="9:16")
    ) == (64, 59)

    with pytest.raises(ModelPolicyError, match="resolution"):
        client._media_companion_options(
            WebRequestOptions(image_generation=True, image_format="gif", image_resolution="2K")
        )
    with pytest.raises(ModelPolicyError, match="aspect_ratio"):
        client._media_companion_options(
            WebRequestOptions(image_generation=True, image_format="gif", image_aspect_ratio="1:1")
        )


def test_thinking_client_video_gif_strips_default_duration():
    client = ThinkingLevelGeminiClient.__new__(ThinkingLevelGeminiClient)
    client._mcp_media_companions = _live_catalog()

    # Default video keeps duration 13 + aspect 16 + format 67.
    assert client._media_companion_options(WebRequestOptions(video_generation=True)) == (13, 16, 67)
    # Video GIF strips default duration 13 and selects aspect 16 + format 66.
    assert client._media_companion_options(WebRequestOptions(video_generation=True, video_format="gif")) == (16, 66)
    with pytest.raises(ModelPolicyError, match="duration_seconds"):
        client._media_companion_options(
            WebRequestOptions(video_generation=True, video_format="gif", video_duration_seconds=10)
        )


def test_extract_animated_gif_artifacts_from_live_turn_shape():
    import json
    from gemini_web_core.infrastructure.rpc_parsers import (
        extract_animated_gif_artifacts,
        extract_turn_animated_gifs_from_rpc,
    )

    gif_url = "https://lh3.googleusercontent.com/gg/AATV_T6j2l-test"
    gif_id = "http://googleusercontent.com/generated_animated_image/4454522144351402217"
    gif_asset = [None, None, "animated_image.gif", gif_url, None, None, None, None, None, None, None, "image/gif"]
    gif_entry = [None, None, [gif_id], None, None, None, None, None, None, [gif_asset]]
    turn_payload = [
        ["c_0123456789abcdef", "r_0123456789abcdef"],
        None,
        None,
        [
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            [[[[None, [gif_entry]]]]],
        ],
    ]
    extracted = extract_animated_gif_artifacts(turn_payload[3])
    assert len(extracted) == 1
    assert extracted[0].url == gif_url
    assert extracted[0].image_id == gif_id
    assert extracted[0].title == "animated_image.gif"

    rpc_text = ")]}'\n" + json.dumps([["wrb.fr", "hNvQHb", json.dumps([[turn_payload]])]])
    by_rid = extract_turn_animated_gifs_from_rpc(rpc_text, "hNvQHb")
    assert list(by_rid.keys()) == ["r_0123456789abcdef"]
    assert by_rid["r_0123456789abcdef"][0].url == gif_url


def test_video_transport_with_uploaded_video_strips_options():
    req = _video_request()
    apply_video_generation_transport(req, has_video_attachment=True)
    assert req[49] == 11
    assert req[54] == []
    assert req[55] == [[1]]
    assert req[0][9] is None

    req_bad = _video_request()
    with pytest.raises(ValueError, match="uploaded video"):
        apply_video_generation_transport(req_bad, duration_seconds=10, has_video_attachment=True)

    assert ThinkingLevelGeminiClient._has_video_file_attachment({"files": ["/tmp/clip.mp4"]}) is True
    assert ThinkingLevelGeminiClient._has_video_file_attachment({"files": ["/tmp/frame.png"]}) is False
