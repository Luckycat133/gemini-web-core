"""Official Google Gemini API (Dec 2026) model catalog and opt-in REST adapters.

These helpers are strictly opt-in and require an explicit ``GEMINI_API_KEY``
(or ``api_key`` argument). Free Gemini Web sessions never fall back here
automatically.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import os
from typing import Any

GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com"


@dataclass(frozen=True)
class GeminiApiModelSpec:
    """Metadata for an official Google Gemini API model."""

    id: str
    display_name: str
    modality: str
    api_version: str = "v1beta"
    aliases: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    context_length: int | None = None
    max_output_tokens: int | None = None
    effort_levels: tuple[str, ...] = ()
    restricted: bool = False
    access_program: str | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "name": self.display_name,
            "object": "model",
            "owned_by": "google-gemini-api",
            "channel": "gemini-api",
            "requires_api_key": True,
            "modality": self.modality,
            "api_version": self.api_version,
            "aliases": list(self.aliases),
            "capabilities": list(self.capabilities),
            "restricted": self.restricted,
        }
        if self.context_length is not None:
            payload["context_length"] = self.context_length
        if self.max_output_tokens is not None:
            payload["max_output_tokens"] = self.max_output_tokens
        if self.effort_levels:
            payload["effort_levels"] = list(self.effort_levels)
        if self.access_program:
            payload["access_program"] = self.access_program
        if self.notes:
            payload["notes"] = self.notes
        return payload


GEMINI_API_MODEL_CATALOG: tuple[GeminiApiModelSpec, ...] = (
    GeminiApiModelSpec(
        id="gemini-4-hydrogen",
        display_name="Gemini 4 Hydrogen",
        modality="chat",
        aliases=("hydrogen", "4-hydrogen"),
        capabilities=("text", "vision", "tools", "thinking"),
        context_length=1_048_576,
        max_output_tokens=128_000,
        effort_levels=("low", "medium", "high", "xhigh"),
        notes="Fast everyday Gemini 4 tier.",
    ),
    GeminiApiModelSpec(
        id="gemini-4-neon",
        display_name="Gemini 4 Neon",
        modality="chat",
        aliases=("neon", "4-neon"),
        capabilities=("text", "vision", "tools", "thinking", "coding"),
        context_length=1_048_576,
        max_output_tokens=128_000,
        effort_levels=("low", "medium", "high", "xhigh"),
        notes="Balanced coding and analytical reasoning tier.",
    ),
    GeminiApiModelSpec(
        id="gemini-4-carbon",
        display_name="Gemini 4 Carbon",
        modality="chat",
        aliases=("carbon", "4-carbon", "argon", "gemini-4-argon", "gemini-argon"),
        capabilities=("text", "vision", "tools", "thinking", "deep_reasoning"),
        context_length=1_048_576,
        max_output_tokens=128_000,
        effort_levels=("low", "medium", "high"),
        notes="Flagship reasoning tier; Google migrated gemini-4-argon routes to gemini-4-carbon on 2026-12-15.",
    ),
    GeminiApiModelSpec(
        id="gemini-nano-banana-3",
        display_name="Nano Banana 3",
        modality="image",
        aliases=("nano-banana-3", "nano-banana", "nanobanana-3"),
        capabilities=("image_generation", "image_editing", "transparent_rgba", "layer_decomposition", "8k"),
        notes="Dec 2026 image generation & multi-turn editing model (RGBA transparency, layered editing, up to 8K).",
    ),
    GeminiApiModelSpec(
        id="nano-banana-2",
        display_name="Nano Banana 2",
        modality="image",
        aliases=("gemini-nano-banana-2",),
        capabilities=("image_generation", "image_editing"),
        notes="Previous-generation Nano Banana image model.",
    ),
    GeminiApiModelSpec(
        id="lyria-4",
        display_name="Lyria 4",
        modality="music",
        api_version="v1beta",
        aliases=("lyria", "gemini-lyria-4"),
        capabilities=("music_generation", "music_editing", "48khz_stereo", "stems", "vocals", "instrumental"),
        notes="Dec 2026 music generation & stem editing model (45s–5m, 48 kHz stereo, v1beta).",
    ),
    GeminiApiModelSpec(
        id="gemini-omni-1.2-flash",
        display_name="Gemini Omni 1.2 Flash",
        modality="video",
        aliases=("omni-1.2-flash",),
        capabilities=("video_generation",),
        notes="Explicit Gemini API video generation route.",
    ),
    GeminiApiModelSpec(
        id="veo-3.1",
        display_name="Veo 3.1",
        modality="video",
        aliases=("veo-3.1-generate",),
        capabilities=("video_generation", "10s", "15s", "16:9", "9:16"),
        notes="High-fidelity video generation model.",
    ),
    GeminiApiModelSpec(
        id="veo-3.1-fast",
        display_name="Veo 3.1 Fast",
        modality="video",
        aliases=("veo-3.1-fast-generate",),
        capabilities=("video_generation", "fast", "10s", "15s", "16:9", "9:16"),
        notes="Low-latency Veo 3.1 video generation tier.",
    ),
    GeminiApiModelSpec(
        id="gemini-decision-2",
        display_name="Gemini Decision 2",
        modality="decision",
        aliases=("decision-2",),
        capabilities=("boolean_probability", "multi_select", "rubric_scoring", "zero_output_tokens"),
        notes="Dec 2026 multimodal decision/scoring model evaluating structured questions without prose generation.",
    ),
    GeminiApiModelSpec(
        id="gemini-live-1",
        display_name="Gemini Live 1",
        modality="live",
        aliases=("live-1", "gemini-4-live"),
        capabilities=("realtime_audio", "multilingual_70plus", "tool_calling", "websocket", "webrtc"),
        notes="Dec 2026 GA realtime speech-to-speech conversational model.",
    ),
    GeminiApiModelSpec(
        id="gemini-live-duplex-1",
        display_name="Gemini Live Duplex 1",
        modality="live",
        aliases=("live-duplex-1", "duplex-1"),
        capabilities=("full_duplex_audio", "live_vision_1fps", "barge_in", "websocket", "webrtc"),
        notes="Dec 2026 GA full-duplex audio-visual model (concurrent see/listen/speak).",
    ),
    GeminiApiModelSpec(
        id="gemini-4-live-translate",
        display_name="Gemini 4 Live Translate",
        modality="live",
        aliases=("live-translate",),
        capabilities=("realtime_speech_translation", "websocket"),
        notes="Low-latency streaming speech translation model.",
    ),
    GeminiApiModelSpec(
        id="gemini-transcribe-1",
        display_name="Gemini Transcribe 1",
        modality="transcription",
        aliases=("transcribe-1",),
        capabilities=("batch_stt", "long_form_8h", "word_timestamps", "speaker_diarization"),
        notes="Dec 2026 long-form audio transcription model (up to 8h, 93 languages, speaker diarization).",
    ),
    GeminiApiModelSpec(
        id="gemini-transcribe-live-1",
        display_name="Gemini Transcribe Live 1",
        modality="transcription",
        aliases=("transcribe-live-1",),
        capabilities=("streaming_stt", "websocket", "word_timestamps"),
        notes="Dec 2026 streaming speech-to-text transcription model.",
    ),
    GeminiApiModelSpec(
        id="gemini-titanium",
        display_name="Gemini Titanium",
        modality="security",
        aliases=("titanium",),
        capabilities=("vulnerability_discovery", "reverse_engineering", "automated_patching"),
        restricted=True,
        access_program="Fairwind Beacon",
        notes="Restricted cybersecurity model requiring Fairwind Beacon authorization.",
    ),
)

_CATALOG_INDEX: dict[str, GeminiApiModelSpec] = {}
for _spec in GEMINI_API_MODEL_CATALOG:
    _CATALOG_INDEX[_spec.id.lower()] = _spec
    for _alias in _spec.aliases:
        _CATALOG_INDEX[_alias.lower()] = _spec


def gemini_api_key(explicit_key: str | None = None) -> str:
    """Resolve an explicit Gemini API key without falling back to Web cookies."""
    key = (explicit_key if explicit_key is not None else os.environ.get("GEMINI_API_KEY", "")).strip()
    if not key:
        raise ValueError(
            "Official Gemini API models require GEMINI_API_KEY (or explicit api_key). "
            "Set GEMINI_API_KEY to opt in; free Gemini Web sessions do not use paid API routes."
        )
    return key


def resolve_gemini_api_model(name: str | None) -> GeminiApiModelSpec | None:
    """Look up a Gemini API model spec by canonical ID or alias."""
    if not name or not isinstance(name, str):
        return None
    normalized = name.strip().lower().replace("_", "-")
    return _CATALOG_INDEX.get(normalized)


def list_gemini_api_models(
    *,
    modality: str | None = None,
    include_restricted: bool = False,
) -> list[dict[str, Any]]:
    """Return JSON-serializable specs for the Dec 2026 official Gemini API catalog."""
    mod_filter = modality.strip().lower() if isinstance(modality, str) and modality.strip() else None
    results: list[dict[str, Any]] = []
    for spec in GEMINI_API_MODEL_CATALOG:
        if spec.restricted and not include_restricted:
            continue
        if mod_filter and spec.modality != mod_filter:
            continue
        results.append(spec.to_dict())
    return results


def _api_endpoint(model_id: str, action: str, *, api_version: str = "v1beta") -> str:
    base = os.environ.get("GEMINI_API_BASE_URL", GEMINI_API_BASE_URL).strip().rstrip("/")
    return f"{base}/{api_version}/models/{model_id}:{action}"


async def _post_gemini_api(
    *,
    model_id: str,
    action: str,
    payload: dict[str, Any],
    api_key: str,
    api_version: str = "v1beta",
    timeout: float = 120.0,
) -> dict[str, Any]:
    from curl_cffi.requests import AsyncSession

    url = _api_endpoint(model_id, action, api_version=api_version)
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    async with AsyncSession() as session:
        resp = await session.post(url, json=payload, headers=headers, timeout=timeout)
    if resp.status_code >= 400:
        detail = (resp.text or "").replace(api_key, "[REDACTED]")[:300]
        raise RuntimeError(f"Gemini API {model_id}:{action} failed (HTTP {resp.status_code}): {detail}")
    data = resp.json()
    if not isinstance(data, dict):
        raise RuntimeError(f"Gemini API {model_id}:{action} returned unexpected non-object response")
    return data


async def call_gemini_image_api(
    prompt: str,
    *,
    model: str = "gemini-nano-banana-3",
    aspect_ratio: str | None = None,
    resolution: str | None = None,
    transparent: bool = False,
    reference_images: list[tuple[bytes, str]] | None = None,
    api_key: str | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Opt-in image generation/editing via official Gemini API (Nano Banana 3 / 2)."""
    key = gemini_api_key(api_key)
    spec = resolve_gemini_api_model(model)
    model_id = spec.id if spec is not None and spec.modality == "image" else model.strip()
    parts: list[dict[str, Any]] = [{"text": prompt}]
    for raw_bytes, mime_type in reference_images or ():
        parts.append({
            "inlineData": {
                "mimeType": mime_type or "image/png",
                "data": base64.b64encode(raw_bytes).decode("ascii"),
            }
        })
    image_cfg: dict[str, Any] = {}
    if aspect_ratio:
        image_cfg["aspectRatio"] = aspect_ratio
    if resolution:
        image_cfg["imageSize"] = resolution
    if transparent:
        image_cfg["transparentBackground"] = True
    gen_cfg: dict[str, Any] = {"responseModalities": ["IMAGE", "TEXT"]}
    if image_cfg:
        gen_cfg["imageConfig"] = image_cfg
    raw = await _post_gemini_api(
        model_id=model_id,
        action="generateContent",
        payload={"contents": [{"role": "user", "parts": parts}], "generationConfig": gen_cfg},
        api_key=key,
        api_version=spec.api_version if spec is not None else "v1beta",
        timeout=timeout,
    )
    images: list[tuple[bytes, str]] = []
    texts: list[str] = []
    for cand in raw.get("candidates") or ():
        content = cand.get("content") if isinstance(cand, dict) else None
        for part in (content.get("parts") if isinstance(content, dict) else None) or ():
            if not isinstance(part, dict):
                continue
            if isinstance(part.get("text"), str) and part["text"]:
                texts.append(part["text"])
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and isinstance(inline.get("data"), str):
                images.append((
                    base64.b64decode(inline["data"]),
                    str(inline.get("mimeType") or inline.get("mime_type") or "image/png"),
                ))
    return {"model": model_id, "images": images, "text": "\n".join(texts).strip(), "raw": raw}


async def call_gemini_music_api(
    prompt: str,
    *,
    model: str = "lyria-4",
    duration_seconds: int | None = None,
    instrumental: bool = False,
    api_key: str | None = None,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Opt-in music generation via official Gemini API (Lyria 4, v1beta)."""
    key = gemini_api_key(api_key)
    spec = resolve_gemini_api_model(model)
    model_id = spec.id if spec is not None and spec.modality == "music" else model.strip()
    gen_cfg: dict[str, Any] = {"responseModalities": ["AUDIO"]}
    music_cfg: dict[str, Any] = {}
    if duration_seconds is not None:
        music_cfg["durationSeconds"] = int(duration_seconds)
    if instrumental:
        music_cfg["instrumental"] = True
    if music_cfg:
        gen_cfg["audioConfig"] = music_cfg
    raw = await _post_gemini_api(
        model_id=model_id,
        action="generateContent",
        payload={"contents": [{"role": "user", "parts": [{"text": prompt}]}], "generationConfig": gen_cfg},
        api_key=key,
        api_version="v1beta",
        timeout=timeout,
    )
    tracks: list[tuple[bytes, str]] = []
    for cand in raw.get("candidates") or ():
        content = cand.get("content") if isinstance(cand, dict) else None
        for part in (content.get("parts") if isinstance(content, dict) else None) or ():
            if not isinstance(part, dict):
                continue
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and isinstance(inline.get("data"), str):
                tracks.append((
                    base64.b64decode(inline["data"]),
                    str(inline.get("mimeType") or inline.get("mime_type") or "audio/mpeg"),
                ))
    return {"model": model_id, "audio": tracks, "raw": raw}


async def call_gemini_decision_api(
    content: str,
    *,
    questions: list[dict[str, Any]],
    model: str = "gemini-decision-2",
    api_key: str | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Opt-in multimodal decision/rubric evaluation via Gemini Decision 2."""
    key = gemini_api_key(api_key)
    spec = resolve_gemini_api_model(model)
    model_id = spec.id if spec is not None and spec.modality == "decision" else model.strip()
    return await _post_gemini_api(
        model_id=model_id,
        action="evaluateDecisions",
        payload={
            "contents": [{"role": "user", "parts": [{"text": content}]}],
            "questions": list(questions),
        },
        api_key=key,
        api_version="v1beta",
        timeout=timeout,
    )


async def call_gemini_transcribe_api(
    audio_bytes: bytes,
    *,
    mime_type: str = "audio/mpeg",
    model: str = "gemini-transcribe-1",
    diarize: bool = False,
    timestamps: bool = True,
    api_key: str | None = None,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Opt-in long-form speech-to-text transcription via Gemini Transcribe 1."""
    key = gemini_api_key(api_key)
    spec = resolve_gemini_api_model(model)
    model_id = spec.id if spec is not None and spec.modality == "transcription" else model.strip()
    payload: dict[str, Any] = {
        "contents": [{
            "role": "user",
            "parts": [{
                "inlineData": {
                    "mimeType": mime_type,
                    "data": base64.b64encode(audio_bytes).decode("ascii"),
                }
            }],
        }],
        "transcriptionConfig": {
            "enableWordTimeOffsets": bool(timestamps),
            "enableSpeakerDiarization": bool(diarize),
        },
    }
    return await _post_gemini_api(
        model_id=model_id,
        action="generateContent",
        payload=payload,
        api_key=key,
        api_version="v1beta",
        timeout=timeout,
    )
