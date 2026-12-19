"""Tests for Gemini Web auto processSession routing, argon->carbon fallback, and GIF media options."""

from __future__ import annotations

from types import SimpleNamespace

from gemini_web_core import constants
from gemini_web_core.infrastructure.media_companions import MediaCompanion, MediaCompanionCatalog, MediaCompanionOption
from gemini_web_core.services import process_session_transport as ps
from gemini_web_core.thinking_client import ThinkingLevelGeminiClient, WebRequestOptions


def test_auto_model_enabled_in_process_session_and_thinking_mode():
    assert "auto" in ps.process_session_models()
    assert ps._MODEL_IDS["auto"] == "1d44b34bcaa1c04d"
    assert constants.resolve_thinking_mode_id("auto") == 6
    assert constants.resolve_thinking_mode_id("gemini-4-auto") == 6
    assert constants.is_auto_model_name("gemini-4-auto") is True

    # Live _model_registry IDs take priority, and retired argon falls back to carbon.
    client = SimpleNamespace(
        _model_registry={
            "custom-auto": SimpleNamespace(model_id="1d44b34bcaa1c04d", model_name="gemini-自动", description="自动"),
            "carbon": SimpleNamespace(model_id="95a4c0abcba24364", model_name="gemini-carbon", description="4 Carbon"),
        }
    )
    assert ps._resolve_model_id(client, "auto") == "1d44b34bcaa1c04d"
    assert ps._resolve_model_id(client, "argon") == "95a4c0abcba24364"
    assert ps._resolve_model_id(client, "gemini-4-argon") == "95a4c0abcba24364"


def test_web_media_companion_supports_gif_for_image_and_video():
    client = ThinkingLevelGeminiClient.__new__(ThinkingLevelGeminiClient)
    client._mcp_media_companions = MediaCompanionCatalog(
        by_mode={
            14: (
                MediaCompanion(
                    id=20,
                    mode=14,
                    title="格式",
                    selection_mode=1,
                    available=True,
                    options=(
                        MediaCompanionOption(id=65, title="图片", is_default=True, available=True),
                        MediaCompanionOption(id=64, title="GIF", is_default=False, available=True),
                    ),
                ),
            ),
            11: (
                MediaCompanion(
                    id=21,
                    mode=11,
                    title="格式",
                    selection_mode=1,
                    available=True,
                    options=(
                        MediaCompanionOption(id=67, title="视频", is_default=True, available=True),
                        MediaCompanionOption(id=66, title="GIF", is_default=False, available=True),
                    ),
                ),
            ),
        },
        capabilities=frozenset(),
    )

    assert 65 in client._media_companion_options(WebRequestOptions(image_generation=True))
    assert 64 in client._media_companion_options(WebRequestOptions(image_generation=True, image_format="gif"))
    assert 67 in client._media_companion_options(WebRequestOptions(video_generation=True))
    assert 66 in client._media_companion_options(WebRequestOptions(video_generation=True, video_format="gif"))


def test_helium_aliases_and_process_session_resolution():
    assert "helium" in ps.process_session_models()
    assert ps._MODEL_IDS["helium"] == "56fdd199312815e2"
    assert ps._MODEL_IDS["hydrogen"] == "56fdd199312815e2"
    assert constants.DEPRECATED_MODEL_MIGRATIONS["hydrogen"] == "helium"
    assert constants.DEPRECATED_MODEL_MIGRATIONS["氢"] == "helium"
    assert constants.GEMINI_4_MODEL_NAMES["helium"] == "gemini-4-helium"
    assert constants.gemini_4_model_family("helium") == "helium"
    assert constants.gemini_4_model_family("gemini-4-helium") == "helium"
    assert constants.gemini_4_model_family("gemini-氦") == "helium"
    assert constants.gemini_4_model_family("hydrogen") == "helium"
    assert constants.gemini_4_model_family("氢") == "helium"
    assert constants.resolve_thinking_mode_id("helium") == 1
    assert constants.resolve_thinking_mode_id("gemini-4-helium") == 1
    assert constants.resolve_thinking_mode_id("gemini-氦") == 1
    assert constants.resolve_thinking_mode_id("hydrogen") == 1
    assert constants.resolve_media_request(None, "video")["effective_alias"] == "helium"

    client = SimpleNamespace(
        _model_registry={
            "helium": SimpleNamespace(
                model_id="56fdd199312815e2",
                model_name="gemini-氦",
                display_name="Gemini 4 Helium",
                description="Helium",
            ),
        }
    )
    assert ps._resolve_model_id(client, "helium") == "56fdd199312815e2"
    assert ps._resolve_model_id(client, "gemini-4-helium") == "56fdd199312815e2"
    assert ps._resolve_model_id(client, "gemini-氦") == "56fdd199312815e2"
    assert ps._resolve_model_id(client, "hydrogen") == "56fdd199312815e2"
    assert ps._resolve_model_id(client, "gemini-4-hydrogen") == "56fdd199312815e2"
