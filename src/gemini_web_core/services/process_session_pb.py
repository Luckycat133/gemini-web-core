"""Protobuf wire codec, WebChannel batch framing, and ProcessSession frame/chunk models."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any

from ..constants import is_generation_failure_reply

PS_CONTINUATION_PREFIX = "ps:"
_WEBCHANNEL_LEN_RE = re.compile(r"[ \r\n\t]*(\d+)[ \r\n\t]*\n")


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


def iter_pb_fields(buf: bytes | bytearray | memoryview) -> list[tuple[int, int, Any]]:
    """Parse top-level protobuf fields as (field_number, wire_type, value)."""
    fields: list[tuple[int, int, Any]] = []
    append = fields.append
    i = 0
    n = len(buf)
    while i < n:
        b = buf[i]
        i += 1
        if b < 0x80:
            tag = b
        else:
            tag = b & 0x7F
            shift = 7
            while i < n:
                b = buf[i]
                i += 1
                tag |= (b & 0x7F) << shift
                if b < 0x80:
                    break
                shift += 7
                if shift > 63:
                    return fields
        field_num = tag >> 3
        wire_type = tag & 7
        if field_num == 0:
            break
        if wire_type == 0:
            if i >= n:
                break
            b = buf[i]
            i += 1
            if b < 0x80:
                val = b
            else:
                val = b & 0x7F
                shift = 7
                while i < n:
                    b = buf[i]
                    i += 1
                    val |= (b & 0x7F) << shift
                    if b < 0x80:
                        break
                    shift += 7
                    if shift > 63:
                        return fields
            append((field_num, 0, val))
        elif wire_type == 2:
            if i >= n:
                break
            b = buf[i]
            i += 1
            if b < 0x80:
                length = b
            else:
                length = b & 0x7F
                shift = 7
                while i < n:
                    b = buf[i]
                    i += 1
                    length |= (b & 0x7F) << shift
                    if b < 0x80:
                        break
                    shift += 7
                    if shift > 63:
                        return fields
            end = i + length
            if end > n:
                break
            append((field_num, 2, buf[i:end]))
            i = end
        elif wire_type == 1:
            end = i + 8
            if end > n:
                break
            append((field_num, 1, buf[i:end]))
            i = end
        elif wire_type == 5:
            end = i + 4
            if end > n:
                break
            append((field_num, 5, buf[i:end]))
            i = end
        else:
            break
    return fields


def _decode_sub_strings(raw: bytes | bytearray | memoryview) -> list[str]:
    return [
        bytes(val).decode("utf-8", errors="replace")
        if isinstance(val, memoryview)
        else val.decode("utf-8", errors="replace")
        for fn, wt, val in iter_pb_fields(raw)
        if fn == 1 and wt == 2 and isinstance(val, (bytes, bytearray, memoryview))
    ]


def _extract_candidate(cand_bytes: bytes | bytearray | memoryview) -> tuple[str | None, str, str]:
    rcid: str | None = None
    texts: list[str] = []
    thoughts: list[str] = []
    for fn, wt, val in iter_pb_fields(cand_bytes):
        if wt != 2 or not isinstance(val, (bytes, bytearray, memoryview)):
            continue
        if fn == 1:
            decoded = (
                bytes(val).decode("utf-8", errors="replace")
                if isinstance(val, memoryview)
                else val.decode("utf-8", errors="replace")
            )
            if decoded.startswith("rc_"):
                rcid = decoded
        elif fn == 2:
            texts.extend(_decode_sub_strings(val))
        elif fn == 38 and val:
            for outer_fn, outer_wt, outer_val in iter_pb_fields(val):
                if outer_fn == 1 and outer_wt == 2 and isinstance(outer_val, (bytes, bytearray, memoryview)):
                    thoughts.extend(_decode_sub_strings(outer_val))
    non_empty_texts = [part for part in texts if part.strip()]
    if len(non_empty_texts) > 1 and all(is_generation_failure_reply(part) for part in non_empty_texts):
        deduped: list[str] = []
        for part in non_empty_texts:
            normalized = part.strip()
            if not deduped or normalized != deduped[-1].strip():
                deduped.append(normalized)
        texts = deduped
    return rcid, "".join(texts), "".join(thoughts)


def drain_webchannel_batches(buffer: str) -> tuple[list[list[Any]], str]:
    """Consume complete length-prefixed JSON batches from a WebChannel stream buffer."""
    batches: list[list[Any]] = []
    append = batches.append
    loads = json.loads
    match_len = _WEBCHANNEL_LEN_RE.match
    pos = 0
    n = len(buffer)
    while pos < n:
        m = match_len(buffer, pos)
        if m is not None:
            size = int(m.group(1))
            chunk_start = m.end()
            chunk_end = chunk_start + size
            if chunk_end > n:
                return batches, buffer[pos:].lstrip(" \r\n\t")
            pos = chunk_end
            try:
                parsed = loads(buffer[chunk_start:chunk_end])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, list):
                append(parsed)
            continue
        while pos < n and buffer[pos] in " \r\n\t":
            pos += 1
        if pos >= n:
            return batches, ""
        nl = buffer.find("\n", pos)
        if nl == -1:
            return batches, buffer[pos:]
        pos = nl + 1
    return batches, ""


@dataclass(slots=True)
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
        if f2 != 2 or wt2 != 2 or not isinstance(b2, (bytes, bytearray, memoryview)):
            continue
        for f7, wt7, b7 in iter_pb_fields(b2):
            if f7 != 7 or wt7 != 2 or not isinstance(b7, (bytes, bytearray, memoryview)):
                continue
            for f71, wt71, b71 in iter_pb_fields(b7):
                if f71 != 1 or wt71 != 2 or not isinstance(b71, (bytes, bytearray, memoryview)):
                    continue
                for fa, wta, ba in iter_pb_fields(b71):
                    if fa == 1 and wta == 0 and ba == 1:
                        frame.is_final_candidate = True
                    elif fa == 4 and wta == 2 and isinstance(ba, (bytes, bytearray, memoryview)):
                        for fb, wtb, bb in iter_pb_fields(ba):
                            if fb != 4 or wtb != 2 or not isinstance(bb, (bytes, bytearray, memoryview)):
                                continue
                            for fc, wtc, bc in iter_pb_fields(bb):
                                if wtc != 2 or not isinstance(bc, (bytes, bytearray, memoryview)):
                                    continue
                                if fc == 2:
                                    for fi, wti, bi in iter_pb_fields(bc):
                                        if wti != 2 or not isinstance(bi, (bytes, bytearray, memoryview)) or not bi:
                                            continue
                                        val = (
                                            bytes(bi).decode("utf-8", errors="replace")
                                            if isinstance(bi, memoryview)
                                            else bi.decode("utf-8", errors="replace")
                                        )
                                        if fi == 1 and val.startswith("c_"):
                                            frame.cid = val
                                        elif fi == 2 and val.startswith("r_"):
                                            frame.rid = val
                                elif fc == 5:
                                    rcid, text, thoughts = _extract_candidate(bc)
                                    if rcid:
                                        frame.rcid = rcid
                                    if text:
                                        frame.text = text
                                    if thoughts:
                                        frame.thoughts = thoughts
                                elif fc == 7 and bc:
                                    frame.has_status_update = True
                                elif fc == 26 and bc:
                                    frame.continuation_token = (
                                        bytes(bc).decode("utf-8", errors="replace")
                                        if isinstance(bc, memoryview)
                                        else bc.decode("utf-8", errors="replace")
                                    )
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
