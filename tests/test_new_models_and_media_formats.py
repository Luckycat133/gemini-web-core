"""Tests for Dec 2026 Gemini Web auto/GIF/media options and official Gemini API catalog."""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace

import pytest

from gemini_web_core import constants
from gemini_web_core.infrastructure.media_companions import MediaCompanion, MediaCompanionCatalog, MediaCompanionOption
from gemini_web_core.services import gemini_api_models as api_models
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


def test_gemini_api_catalog_resolution_and_opt_in_guards(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    assert api_models.resolve_gemini_api_model("nano-banana-3").id == "gemini-nano-banana-3"
    assert api_models.resolve_gemini_api_model("gemini-4-argon").id == "gemini-4-carbon"
    assert api_models.resolve_gemini_api_model("lyria-4").modality == "music"
    assert api_models.resolve_gemini_api_model("gemini-decision-2").modality == "decision"
    assert api_models.resolve_gemini_api_model("gemini-live-duplex-1").modality == "live"
    assert api_models.resolve_gemini_api_model("gemini-transcribe-1").modality == "transcription"

    public_ids = {item["id"] for item in api_models.list_gemini_api_models()}
    assert "gemini-nano-banana-3" in public_ids
    assert "lyria-4" in public_ids
    assert "gemini-decision-2" in public_ids
    assert "gemini-live-1" in public_ids
    assert "gemini-live-duplex-1" in public_ids
    assert "gemini-transcribe-1" in public_ids
    assert "gemini-titanium" not in public_ids  # restricted by default

    all_ids = {item["id"] for item in api_models.list_gemini_api_models(include_restricted=True)}
    assert "gemini-titanium" in all_ids

    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        asyncio.run(api_models.call_gemini_image_api("a cat"))


def test_gemini_api_opt_in_calls_build_expected_payloads_and_redact_key(monkeypatch):
    from curl_cffi import requests as curl_requests

    captured: list[tuple[str, dict, dict]] = []

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, url, *, json=None, headers=None, timeout=None):
            captured.append((url, json, headers))
            if "evaluateDecisions" in url:
                return SimpleNamespace(status_code=200, json=lambda: {"scores": [{"yes": 0.92}]})
            if "lyria-4" in url:
                raw_mp3 = base64.b64encode(b"ID3-fake-mp3").decode("ascii")
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "audio/mpeg", "data": raw_mp3}}]}}]},
                )
            if "fail-model" in url:
                return SimpleNamespace(status_code=403, text="denied key=SECRET-KEY-999")
            raw_png = base64.b64encode(b"\x89PNG-fake").decode("ascii")
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": raw_png}}]}}]},
            )

    monkeypatch.setattr(curl_requests, "AsyncSession", FakeSession)

    async def run():
        img = await api_models.call_gemini_image_api(
            "studio icon",
            aspect_ratio="1:1",
            resolution="2K",
            transparent=True,
            api_key="SECRET-KEY-999",
        )
        assert img["model"] == "gemini-nano-banana-3"
        assert img["images"] == [(b"\x89PNG-fake", "image/png")]

        mus = await api_models.call_gemini_music_api("calm piano", duration_seconds=60, instrumental=True, api_key="SECRET-KEY-999")
        assert mus["model"] == "lyria-4"
        assert mus["audio"] == [(b"ID3-fake-mp3", "audio/mpeg")]

        dec = await api_models.call_gemini_decision_api(
            "Is this safe?",
            questions=[{"id": "q1", "type": "boolean"}],
            api_key="SECRET-KEY-999",
        )
        assert dec["scores"] == [{"yes": 0.92}]

        with pytest.raises(RuntimeError) as exc_info:
            await api_models._post_gemini_api(
                model_id="fail-model",
                action="generateContent",
                payload={},
                api_key="SECRET-KEY-999",
            )
        assert "SECRET-KEY-999" not in str(exc_info.value)
        assert "[REDACTED]" in str(exc_info.value)

    asyncio.run(run())
    assert captured[0][0].endswith("/v1beta/models/gemini-nano-banana-3:generateContent")
    assert captured[0][1]["generationConfig"]["imageConfig"]["transparentBackground"] is True
    assert captured[1][0].endswith("/v1beta/models/lyria-4:generateContent")
    assert captured[2][0].endswith("/v1beta/models/gemini-decision-2:evaluateDecisions")
