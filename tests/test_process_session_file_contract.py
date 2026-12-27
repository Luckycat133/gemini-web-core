"""Sanitized File contracts for browser resumable and SDK multipart uploads.

On 2026-12-11 a native 110055-byte TXT request used identical type-3 File bytes
at Init Query path 1.8.5.1.1.4 and Prompt path 2.9.3.3. Init and Prompt were sent
in one count=2, ofs=0 POST. A controlled formal-transport Carbon read recovered
all three hidden markers from a 276167-byte SDK multipart upload with type 1;
using type 3 with that uploader had returned an error reply without the markers.
Both the reference and UUID below are synthetic; neither is an observed account,
upload or attachment identity.
"""

import pytest

from gemini_web_core.infrastructure.rpc_contracts import process_session_file_attachment
from gemini_web_core.infrastructure.webchannel import parse_protobuf


_REFERENCE = "/contrib_service/f"
_ATTACHMENT_ID = "12345678-1234-4234-8234-123456789abc"


def test_native_browser_resumable_file_matches_observed_type_three_wire_shape():
    encoded = process_session_file_attachment(_REFERENCE, "message.txt", attachment_id=_ATTACHMENT_ID, upload_type=3)
    assert encoded == (
        b"\x0a\x48\x0a\x12/contrib_service/f\x10\x03\x22\x0atext/plain"
        b"\x2a\x2412345678-1234-4234-8234-123456789abc"
        b"\x12\x0bmessage.txt\x4a\x02\x08\x00"
    )
    fields = {field.number: field.value for field in parse_protobuf(encoded)}
    assert set(fields) == {1, 2, 9}
    assert fields[2] == b"message.txt"
    upload = {field.number: field.value for field in parse_protobuf(fields[1])}
    assert upload == {1: _REFERENCE.encode(), 2: 3, 4: b"text/plain", 5: _ATTACHMENT_ID.encode()}
    assert {field.number: field.value for field in parse_protobuf(fields[9])} == {1: 0}


def test_sdk_multipart_upload_defaults_to_verified_type_one_wire_shape():
    encoded = process_session_file_attachment(_REFERENCE, "message.txt", attachment_id=_ATTACHMENT_ID)
    assert encoded == (
        b"\x0a\x48\x0a\x12/contrib_service/f\x10\x01\x22\x0atext/plain"
        b"\x2a\x2412345678-1234-4234-8234-123456789abc"
        b"\x12\x0bmessage.txt\x4a\x02\x08\x00"
    )


@pytest.mark.parametrize(
    "reference",
    [
        None,
        "",
        "https://example.test/file",
        "/contrib_service/",
        "/other/file",
        "/contrib_service/../file",
        "/contrib_service/file?token=synthetic",
        "/contrib_service/file\n",
        "/contrib_service/" + "x" * 8192,
    ],
)
def test_rejects_unverified_upload_reference_without_echoing_it(reference):
    with pytest.raises(ValueError, match="^Invalid ProcessSession upload reference\\.$"):
        process_session_file_attachment(reference, "message.txt", attachment_id=_ATTACHMENT_ID)


@pytest.mark.parametrize(
    "filename",
    [
        None,
        "",
        " ",
        ".",
        "..",
        "../message.txt",
        "nested/message.txt",
        "nested\\message.txt",
        "message..txt",
        "message\x00.txt",
        "message\n.txt",
        "message\x7f.txt",
        "message\x85.txt",
        "message\u202e.txt",
        "x" * 257,
    ],
)
def test_rejects_non_basename_or_control_bearing_filename(filename):
    with pytest.raises(ValueError, match="^Invalid ProcessSession attachment filename\\.$"):
        process_session_file_attachment(_REFERENCE, filename, attachment_id=_ATTACHMENT_ID)


@pytest.mark.parametrize(
    "attachment_id",
    [
        None,
        "",
        "not-a-uuid",
        "12345678123442348234123456789abc",
        "{12345678-1234-4234-8234-123456789abc}",
        "urn:uuid:12345678-1234-4234-8234-123456789abc",
        "12345678-1234-4234-8234-123456789abg",
        "12345678-1234-4234-8234-123456789abc\n",
        " 12345678-1234-4234-8234-123456789abc",
        "12345678/1234/4234/8234/123456789abc",
    ],
)
def test_rejects_nonstandard_attachment_id_without_echoing_it(attachment_id):
    with pytest.raises(ValueError, match="^Invalid ProcessSession attachment ID\\.$"):
        process_session_file_attachment(_REFERENCE, "message.txt", attachment_id=attachment_id)


def test_attachment_id_is_required_as_a_keyword():
    with pytest.raises(TypeError):
        process_session_file_attachment(_REFERENCE, "message.txt")
    with pytest.raises(TypeError):
        process_session_file_attachment(_REFERENCE, "message.txt", _ATTACHMENT_ID)


@pytest.mark.parametrize("upload_type", [None, True, False, 0, 2, 4, "1", 1.0, 3.0, b"1"])
def test_rejects_non_integer_or_unobserved_upload_types(upload_type):
    with pytest.raises(ValueError, match="^Invalid ProcessSession attachment upload type\\.$"):
        process_session_file_attachment(
            _REFERENCE,
            "message.txt",
            attachment_id=_ATTACHMENT_ID,
            upload_type=upload_type,
        )


@pytest.mark.parametrize(
    "mime_type",
    [
        None,
        "",
        "text",
        "/plain",
        "text/",
        "text//plain",
        "text/plain; charset=utf-8",
        "text/plain\nX-Test: injected",
        "*/*",
        "text/pl ain",
    ],
)
def test_rejects_malformed_or_parameterized_mime_type(mime_type):
    with pytest.raises(ValueError, match="^Invalid ProcessSession attachment MIME type\\.$"):
        process_session_file_attachment(_REFERENCE, "message.txt", attachment_id=_ATTACHMENT_ID, mime_type=mime_type)


@pytest.mark.parametrize("filename", ["message.txt", "上下文 说明.txt", "x" * 256])
@pytest.mark.parametrize("mime_type", ["text/plain", "text/markdown", "application/vnd.example+json"])
def test_encodes_valid_basename_and_mime_metadata_without_changing_them(filename, mime_type):
    fields = {
        field.number: field.value
        for field in parse_protobuf(
            process_session_file_attachment(
                _REFERENCE,
                filename,
                attachment_id=_ATTACHMENT_ID,
                mime_type=mime_type,
            )
        )
    }
    upload = {field.number: field.value for field in parse_protobuf(fields[1])}
    assert fields[2].decode("utf-8") == filename
    assert upload[4].decode("ascii") == mime_type


def test_accepts_upload_reference_at_declared_length_boundary():
    reference = "/contrib_service/" + "x" * (8192 - len("/contrib_service/"))
    fields = {
        field.number: field.value
        for field in parse_protobuf(
            process_session_file_attachment(
                reference,
                "message.txt",
                attachment_id=_ATTACHMENT_ID,
            )
        )
    }
    upload = {field.number: field.value for field in parse_protobuf(fields[1])}
    assert upload[1].decode() == reference


@pytest.mark.parametrize("attachment_id", [_ATTACHMENT_ID, _ATTACHMENT_ID.upper()])
def test_preserves_exact_uuid_spelling_in_file_metadata(attachment_id):
    encoded = process_session_file_attachment(_REFERENCE, "message.txt", attachment_id=attachment_id)
    fields = {field.number: field.value for field in parse_protobuf(encoded)}
    upload = {field.number: field.value for field in parse_protobuf(fields[1])}
    assert upload[5].decode() == attachment_id
