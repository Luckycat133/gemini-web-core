"""Protobuf wire codec, WebChannel batch framing, and ProcessSession frame/chunk models."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any

from ..constants import is_generation_failure_reply

PS_CONTINUATION_PREFIX = "ps:"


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
