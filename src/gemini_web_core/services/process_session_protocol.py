"""Wire constants, protobuf helpers, frame builders, errors, and WebChannel parsers for processSession."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import json
import re
import time
from typing import Any

from ..constants import is_generation_failure_reply

GEMINI_ORIGIN = "https://gemini.google.com"
PROCESS_SESSION_URL = "https://geminiweb-pa.clients6.google.com/v1/processSession"
_DEFAULT_BUILD_LABEL = "boq_gemini-web-uiserver_20261212.10_p0"
_DEFAULT_TIMEZONE = "Asia/Shanghai"
_DEFAULT_CAPABILITY_BYTES = bytes.fromhex("04211605060810131426")
_DEFAULT_CLIENT_FLAGS = bytes.fromhex("041b1c10130c")
_API_KEY_RE = re.compile(r'"d2zJAe":"(AIza[0-9A-Za-z_-]{30,45})"')
_SERVER_TOKEN_RE = re.compile(r'"PI9WOb":"((?:[^"\\]|\\.)*)"')
_SERVER_TOKEN_VALID_RE = re.compile(r"^[A-Za-z0-9_+=/\-]{50,}$")
_LANGUAGE_TAG_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
PS_CONTINUATION_PREFIX = "ps:"


class ProcessSessionAuthError(RuntimeError):
    """Gemini rejected /v1/processSession authentication (HTTP 401/403)."""

    code = "AUTH_EXPIRED"

    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class ProcessSessionFile:
    reference: str
    filename: str
    attachment_id: str
    mime_type: str = "text/plain"


class ProcessSessionAttachmentError(RuntimeError):
    """An unverified attachment must not silently use a different transport."""


class ProcessSessionAttachmentScopeChanged(ProcessSessionAttachmentError):
    """An upload must not continue or fall back using another account/session."""


class ProcessSessionUncertainError(RuntimeError):
    """An accepted turn has no verified terminal result; do not submit it again."""


class ProcessSessionEmptyOutputError(RuntimeError):
    """processSession stream completed without emitting any output."""


class ProcessSessionContinuationRejectedError(RuntimeError):
    """Upstream ignored a sticky continuation and allocated a fresh blank chat."""

    def __init__(self, message: str, *, expected_cid: str, actual_cid: str) -> None:
        super().__init__(message)
        self.expected_cid = expected_cid
        self.actual_cid = actual_cid


# --- Minimal Protobuf wire encoder / decoder ---


def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def pb_varint(field_num: int, value: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(value)


def pb_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def pb_str(field_num: int, text: str) -> bytes:
    return pb_bytes(field_num, text.encode("utf-8"))


def iter_pb_fields(buf: bytes) -> list[tuple[int, int, Any]]:
    """Parse top-level protobuf fields as (field_number, wire_type, value)."""
    fields: list[tuple[int, int, Any]] = []
    i = 0
    n = len(buf)
    while i < n:
        tag = 0
        shift = 0
        while i < n:
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
            if shift > 63:
                return fields
        field_num = tag >> 3
        wire_type = tag & 7
        if field_num == 0:
            break
        if wire_type == 0:
            val = 0
            shift = 0
            while i < n:
                b = buf[i]
                i += 1
                val |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    return fields
            fields.append((field_num, 0, val))
        elif wire_type == 1:
            if i + 8 > n:
                break
            fields.append((field_num, 1, buf[i : i + 8]))
            i += 8
        elif wire_type == 2:
            length = 0
            shift = 0
            while i < n:
                b = buf[i]
                i += 1
                length |= (b & 0x7F) << shift
                if not (b & 0x80):
                    break
                shift += 7
                if shift > 63:
                    return fields
            if i + length > n:
                break
            fields.append((field_num, 2, buf[i : i + length]))
            i += length
        elif wire_type == 5:
            if i + 4 > n:
                break
            fields.append((field_num, 5, buf[i : i + 4]))
            i += 4
        else:
            break
    return fields


def _decode_sub_strings(raw: bytes) -> list[str]:
    return [
        val.decode("utf-8", errors="replace")
        for fn, wt, val in iter_pb_fields(raw)
        if fn == 1 and wt == 2 and isinstance(val, (bytes, bytearray))
    ]


def _extract_candidate(cand_bytes: bytes) -> tuple[str | None, str, str]:
    rcid: str | None = None
    texts: list[str] = []
    thoughts: list[str] = []
    for fn, wt, val in iter_pb_fields(cand_bytes):
        if wt != 2 or not isinstance(val, (bytes, bytearray)):
            continue
        if fn == 1:
            decoded = val.decode("utf-8", errors="replace")
            if decoded.startswith("rc_"):
                rcid = decoded
        elif fn == 2:
            texts.extend(_decode_sub_strings(bytes(val)))
        elif fn == 38 and val:
            for outer_fn, outer_wt, outer_val in iter_pb_fields(bytes(val)):
                if outer_fn == 1 and outer_wt == 2 and isinstance(outer_val, (bytes, bytearray)):
                    thoughts.extend(_decode_sub_strings(bytes(outer_val)))
    non_empty_texts = [part for part in texts if part.strip()]
    if len(non_empty_texts) > 1 and all(is_generation_failure_reply(part) for part in non_empty_texts):
        deduped: list[str] = []
        for part in non_empty_texts:
            normalized = part.strip()
            if not deduped or normalized != deduped[-1].strip():
                deduped.append(normalized)
        texts = deduped
    return rcid, "".join(texts), "".join(thoughts)


# --- Auth & Request builders ---


def compute_sapisidhash_header(
    cookies: dict[str, str] | Any,
    *,
    origin: str = GEMINI_ORIGIN,
    timestamp: int | None = None,
) -> str:
    ts = int(time.time()) if timestamp is None else int(timestamp)
    parts: list[str] = []
    for cookie_name, scheme in (
        ("SAPISID", "SAPISIDHASH"),
        ("__Secure-1PAPISID", "SAPISID1PHASH"),
        ("__Secure-3PAPISID", "SAPISID3PHASH"),
    ):
        secret = cookies.get(cookie_name)
        if secret:
            digest = hashlib.sha1(f"{ts} {secret} {origin}".encode()).hexdigest()
            parts.append(f"{scheme} {ts}_{digest}")
    if not parts:
        raise RuntimeError("Missing SAPISID / __Secure-1PAPISID / __Secure-3PAPISID cookies for processSession.")
    return " ".join(parts)


def extract_process_session_api_key(html: str) -> str | None:
    match = _API_KEY_RE.search(html or "")
    return match.group(1) if match else None


def extract_process_session_server_token(html: str) -> str | None:
    match = _SERVER_TOKEN_RE.search(html or "")
    if not match:
        return None
    raw = match.group(1)
    try:
        decoded = json.loads(f'"{raw}"')
    except json.JSONDecodeError:
        return None
    if not isinstance(decoded, str) or not _SERVER_TOKEN_VALID_RE.fullmatch(decoded):
        return None
    return decoded


def _accept_language_header(language: str) -> str:
    primary = language.split("-")[0].lower()
    if primary == "en":
        return f"{language},en;q=0.9" if language.lower() != "en" else "en-US,en;q=0.9"
    return f"{language},{primary};q=0.9,en;q=0.8"


def build_process_session_headers(*, language: str = "zh-CN") -> dict[str, str | None]:
    """Build Chrome-consistent CORS XHR headers without overriding curl_cffi's matched User-Agent."""
    return {
        "Origin": GEMINI_ORIGIN,
        "Referer": f"{GEMINI_ORIGIN}/",
        "Accept": "*/*",
        "Accept-Language": _accept_language_header(language),
        "Sec-Fetch-Site": "same-site",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-User": None,
        "Upgrade-Insecure-Requests": None,
    }


def build_ext525_header(
    *,
    model_id: str,
    model_number: int,
    thinking_level_id: int,
    temporary: bool,
    build_label: str,
    session_uuid: str,
    language: str = "zh-CN",
    timezone_name: str = _DEFAULT_TIMEZONE,
) -> str:
    now_s = int(time.time())
    tz_msg = (
        pb_bytes(1, pb_varint(1, 2) + pb_varint(2, 500_000_000))
        + pb_bytes(2, pb_varint(1, now_s) + pb_varint(2, 0))
        + pb_str(3, timezone_name)
    )
    payload = (
        pb_varint(1, 1)
        + pb_str(5, model_id)
        + pb_str(7, language)
        + pb_varint(8, 1 if temporary else 0)
        + pb_bytes(9, _DEFAULT_CAPABILITY_BYTES)
        + pb_varint(12, 3)
        + pb_varint(15, model_number)
        + pb_varint(16, thinking_level_id)
        + pb_str(17, session_uuid)
        + pb_bytes(18, pb_str(1, build_label))
        + pb_bytes(20, tz_msg)
        + pb_str(28, timezone_name)
    )
    return base64.b64encode(payload).decode("ascii")


def build_init_frame(
    *,
    model_id: str,
    model_number: int,
    thinking_level_id: int,
    req_uuid: str,
    temporary: bool = False,
    continuation: tuple[str, str] | None = None,
    language: str = "zh-CN",
    files: tuple[ProcessSessionFile, ...] = (),
    recovery: tuple[str, str] | None = None,
) -> bytes:
    import uuid as _uuid

    from ..infrastructure.rpc_contracts import process_session_file_attachment

    if recovery is not None and (continuation is not None or not re.fullmatch(r"c_[0-9a-f]{16}", recovery[0])):
        raise ValueError("Invalid native Chat recovery identity.")
    is_cont = continuation is not None
    inner = bytearray()
    query = pb_str(1, recovery[1] if recovery is not None else "") + pb_varint(2, 0) + pb_varint(7, 0)
    for attachment in files:
        query += pb_bytes(
            4,
            process_session_file_attachment(
                attachment.reference,
                attachment.filename,
                attachment_id=attachment.attachment_id,
                mime_type=attachment.mime_type,
            ),
        )
    inner += pb_bytes(1, query)
    inner += pb_bytes(2, pb_str(1, language))
    inner += pb_str(5, _uuid.uuid4().hex)
    inner += pb_bytes(7, pb_varint(1, 0))
    inner += pb_varint(8, 1)
    inner += pb_varint(11, 1)
    inner += pb_varint(12, 0)
    inner += pb_bytes(18, pb_bytes(1, pb_varint(1, 1 if is_cont else 0)))
    inner += pb_varint(19, 0)
    inner += pb_varint(28, 1)
    inner += pb_bytes(31, _DEFAULT_CLIENT_FLAGS)
    inner += pb_bytes(42, pb_varint(1, 2))
    if temporary:
        inner += pb_varint(46, 1)
    inner += pb_varint(50, 0)
    inner += pb_varint(54, 0)
    inner += pb_str(60, req_uuid)
    inner += pb_bytes(62, b"")
    inner += pb_varint(68, 0)
    inner += pb_varint(69, 1)
    if continuation is not None:
        cont_cid, cont_token = continuation
        inner += pb_bytes(72, pb_str(1, cont_cid) + pb_str(8, cont_token))
    elif recovery is not None:
        inner += pb_bytes(72, pb_str(1, recovery[0]))
    inner += pb_varint(80, model_number)
    inner += pb_varint(81, thinking_level_id)
    inner += pb_varint(92, 1)
    inner += pb_varint(97, 0 if is_cont or recovery is not None else 1)
    inner += pb_varint(99, 1)
    if recovery is not None:
        inner += pb_varint(100, 2) + pb_varint(104, 1)

    header_msg = pb_varint(1, 1) + pb_str(2, model_id) + pb_str(3, language) + pb_str(4, req_uuid)
    field8 = pb_bytes(5, pb_bytes(1, bytes(inner)) + pb_varint(4, 1))
    return pb_bytes(1, pb_bytes(1, header_msg) + pb_varint(2, 0) + pb_bytes(8, field8))


def build_prompt_frame(prompt: str, *, files: tuple[ProcessSessionFile, ...] = ()) -> bytes:
    from ..infrastructure.rpc_contracts import process_session_file_attachment

    query = pb_str(1, prompt)
    if files:
        query += pb_bytes(
            3,
            b"".join(
                pb_bytes(
                    3,
                    process_session_file_attachment(
                        attachment.reference,
                        attachment.filename,
                        attachment_id=attachment.attachment_id,
                        mime_type=attachment.mime_type,
                    ),
                )
                for attachment in files
            ),
        )
    return pb_bytes(2, pb_varint(1, 1) + pb_bytes(9, query))


def build_end_frame() -> bytes:
    return pb_bytes(4, pb_varint(1, 1))


# --- WebChannel framing + response parsing ---


def drain_webchannel_batches(buffer: str) -> tuple[list[list[Any]], str]:
    """Consume complete length-prefixed JSON batches from a WebChannel stream buffer."""
    batches: list[list[Any]] = []
    pos = 0
    n = len(buffer)
    while pos < n:
        while pos < n and buffer[pos] in " \r\n\t":
            pos += 1
        if pos >= n:
            return batches, ""
        nl = buffer.find("\n", pos)
        if nl == -1:
            return batches, buffer[pos:]
        size_token = buffer[pos:nl].strip()
        if not size_token.isdigit():
            pos = nl + 1
            continue
        size = int(size_token)
        if nl + 1 + size > n:
            return batches, buffer[pos:]
        chunk = buffer[nl + 1 : nl + 1 + size]
        pos = nl + 1 + size
        try:
            parsed = json.loads(chunk)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, list):
            batches.append(parsed)
    return batches, ""


@dataclass
class ProcessSessionFrame:
    cid: str | None = None
    rid: str | None = None
    rcid: str | None = None
    text: str = ""
    thoughts: str = ""
    continuation_token: str | None = None
    is_final_candidate: bool = False
    has_status_update: bool = False


def parse_process_session_frame(raw_pb: bytes) -> ProcessSessionFrame:
    frame = ProcessSessionFrame()
    for f2, wt2, b2 in iter_pb_fields(raw_pb):
        if f2 != 2 or wt2 != 2 or not isinstance(b2, (bytes, bytearray)):
            continue
        for f7, wt7, b7 in iter_pb_fields(bytes(b2)):
            if f7 != 7 or wt7 != 2 or not isinstance(b7, (bytes, bytearray)):
                continue
            for f71, wt71, b71 in iter_pb_fields(bytes(b7)):
                if f71 != 1 or wt71 != 2 or not isinstance(b71, (bytes, bytearray)):
                    continue
                for fa, wta, ba in iter_pb_fields(bytes(b71)):
                    if fa == 1 and wta == 0 and ba == 1:
                        frame.is_final_candidate = True
                    elif fa == 4 and wta == 2 and isinstance(ba, (bytes, bytearray)):
                        for fb, wtb, bb in iter_pb_fields(bytes(ba)):
                            if fb != 4 or wtb != 2 or not isinstance(bb, (bytes, bytearray)):
                                continue
                            for fc, wtc, bc in iter_pb_fields(bytes(bb)):
                                if wtc != 2 or not isinstance(bc, (bytes, bytearray)):
                                    continue
                                if fc == 2:
                                    for fi, wti, bi in iter_pb_fields(bytes(bc)):
                                        if wti != 2 or not isinstance(bi, (bytes, bytearray)) or not bi:
                                            continue
                                        val = bi.decode("utf-8", errors="replace")
                                        if fi == 1 and val.startswith("c_"):
                                            frame.cid = val
                                        elif fi == 2 and val.startswith("r_"):
                                            frame.rid = val
                                elif fc == 5:
                                    rcid, text, thoughts = _extract_candidate(bytes(bc))
                                    if rcid:
                                        frame.rcid = rcid
                                    if text:
                                        frame.text = text
                                    if thoughts:
                                        frame.thoughts = thoughts
                                elif fc == 7 and bc:
                                    frame.has_status_update = True
                                elif fc == 26 and bc:
                                    frame.continuation_token = bytes(bc).decode("utf-8", errors="replace")
    return frame


@dataclass
class ProcessSessionChunk:
    """Duck-typed ModelOutput chunk emitted by stream_process_session."""

    text: str = ""
    thoughts: str = ""
    cid: str | None = None
    rid: str | None = None
    rcid: str | None = None
    continuation_token: str | None = None
    is_final: bool = False
    is_cumulative: bool = True
    images: list[Any] = field(default_factory=list)

    @property
    def metadata(self) -> list[str]:
        if not self.cid:
            return []
        meta = [self.cid, self.rid or "", self.rcid or ""]
        if self.continuation_token:
            meta.append(f"{PS_CONTINUATION_PREFIX}{self.continuation_token}")
        return meta
