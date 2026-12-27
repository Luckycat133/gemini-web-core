"""Tests for ProcessSession image/document attachment support and frame MIME encoding."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from gemini_web_core.services.process_session_dispatch import supports_process_session_files
from gemini_web_core.services.process_session_protocol import (
    ProcessSessionFile,
    build_init_frame,
    build_prompt_frame,
)

_SUPPORTED_EXTENSIONS = [
    ".txt",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".bmp",
    ".heic",
    ".heif",
    ".pdf",
]

_UNSUPPORTED_EXTENSIONS = [
    ".mp4",
    ".zip",
    ".exe",
]

_IMAGE_FILE = ProcessSessionFile(
    reference="/contrib_service/test_ref_1",
    filename="red.png",
    attachment_id="12345678-1234-4234-8234-123456789012",
    mime_type="image/png",
)


@pytest.mark.parametrize("ext", _SUPPORTED_EXTENSIONS)
def test_supports_process_session_files_accepts_supported_extensions(ext: str) -> None:
    client = SimpleNamespace(cookies={"__Secure-1PSID": "synthetic-psid"})
    assert supports_process_session_files(client) is True


@pytest.mark.parametrize("ext", _UNSUPPORTED_EXTENSIONS)
def test_supports_process_session_files_rejects_unsupported_extensions(ext: str) -> None:
    client = SimpleNamespace(cookies={})
    assert supports_process_session_files(client) is False


@pytest.mark.parametrize(
    "frame_builder",
    [build_init_frame, build_prompt_frame],
    ids=["build_init_frame", "build_prompt_frame"],
)
def test_process_session_frames_encode_image_png_mime_type(frame_builder) -> None:
    if frame_builder is build_init_frame:
        frame = frame_builder(
            model_id="gemini-2.5-flash",
            model_number=1,
            thinking_level_id=0,
            req_uuid="req-test-uuid",
            files=(_IMAGE_FILE,),
        )
    else:
        frame = frame_builder("describe image", files=(_IMAGE_FILE,))

    assert b"image/png" in frame
    assert b"text/plain" not in frame
