"""Native Gemini Web /v1/processSession (WebChannel VER=8 + Protobuf) streaming transport."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
import random
import re
import string
import time
from typing import Any
import urllib.parse
import uuid

from ..constants import resolve_thinking_level_id, resolve_thinking_mode_id
from .cleanup_scope import observe_upstream_identity

logger = logging.getLogger(__name__)

PROCESS_SESSION_URL = "https://geminiweb-pa.clients6.google.com/v1/processSession"
GEMINI_ORIGIN = "https://gemini.google.com"
_DEFAULT_BUILD_LABEL = "boq_gemini-web-uiserver_20261204.08_p0"
_DEFAULT_TIMEZONE = "Asia/Shanghai"
_DEFAULT_CAPABILITY_BYTES = bytes.fromhex("04211605060810131426")
_DEFAULT_CLIENT_FLAGS = bytes.fromhex("041b1c10130c")
_API_KEY_RE = re.compile(r'"d2zJAe":"(AIza[0-9A-Za-z_-]{30,45})"')
_SERVER_TOKEN_RE = re.compile(r'"PI9WOb":"([A-Za-z0-9_=-]{50,})"')
# Hydrogen /v1/processSession is empirically verified stable up to 150 KB; Neon and Carbon
# remain supported and opt-in via GEMINI_API_PROCESS_SESSION_MODELS=hydrogen,neon[,carbon]
# because Google's Pro/Thinking processSession backend frequently stalls or returns canned errors.
_DEFAULT_PS_MODELS = frozenset({"hydrogen"})
_SHELL_CONFIG_TTL_SECONDS = 1800.0

_MODEL_IDS: dict[str, str] = {
    "hydrogen": "56fdd199312815e2",
    "neon": "797f3d0293f288ad",
    "carbon": "95a4c0abcba24364",
}

_API_KEY_CACHE: dict[str, str] = {}
_SHELL_CONFIG_CACHE: dict[str, tuple[str, str | None, float]] = {}
_API_KEY_LOCK = asyncio.Lock()

PS_CONTINUATION_PREFIX = "ps:"


def process_session_enabled() -> bool:
    return os.environ.get("GEMINI_API_PROCESS_SESSION", "1").strip().lower() not in {"0", "false", "no", "off"}


def process_session_models() -> frozenset[str]:
    raw = os.environ.get("GEMINI_API_PROCESS_SESSION_MODELS", "").strip()
    if not raw:
        return _DEFAULT_PS_MODELS
    parsed = frozenset(item.strip().lower() for item in raw.split(",") if item.strip())
    return parsed & frozenset(_MODEL_IDS)


def is_process_session_metadata(metadata: tuple[str, ...] | list[str] | None) -> bool:
    return bool(
        metadata
        and len(metadata) >= 4
        and isinstance(metadata[3], str)
        and metadata[3].startswith(PS_CONTINUATION_PREFIX)
    )


def extract_process_session_continuation(
    metadata: tuple[str, ...] | list[str] | None,
) -> tuple[str, str] | None:
    if not is_process_session_metadata(metadata) or metadata is None:
        return None
    cid = str(metadata[0] or "")
    token = str(metadata[3])[len(PS_CONTINUATION_PREFIX):]
    if cid.startswith("c_") and token:
        return cid, token
    return None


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
    return rcid, "".join(texts), "".join(thoughts)


# --- Auth & Request builders ---


def compute_sapisidhash_header(
    cookies: Mapping[str, str],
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
    return match.group(1) if match else None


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
) -> bytes:
    is_cont = continuation is not None
    inner = bytearray()
    inner += pb_bytes(1, pb_bytes(1, b"") + pb_varint(2, 0) + pb_varint(7, 0))
    inner += pb_bytes(2, pb_str(1, language))
    inner += pb_str(5, uuid.uuid4().hex)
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
    inner += pb_varint(80, model_number)
    inner += pb_varint(81, thinking_level_id)
    inner += pb_varint(92, 1)
    inner += pb_varint(97, 0 if is_cont else 1)
    inner += pb_varint(99, 1)

    header_msg = pb_varint(1, 1) + pb_str(2, model_id) + pb_str(3, language) + pb_str(4, req_uuid)
    field8 = pb_bytes(5, pb_bytes(1, bytes(inner)) + pb_varint(4, 1))
    return pb_bytes(1, pb_bytes(1, header_msg) + pb_varint(2, 0) + pb_bytes(8, field8))


def build_prompt_frame(prompt: str) -> bytes:
    return pb_bytes(2, pb_varint(1, 1) + pb_bytes(9, pb_str(1, prompt)))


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
    images: list[Any] = field(default_factory=list)

    @property
    def metadata(self) -> list[str]:
        if not self.cid:
            return []
        meta = [self.cid, self.rid or "", self.rcid or ""]
        if self.continuation_token:
            meta.append(f"{PS_CONTINUATION_PREFIX}{self.continuation_token}")
        return meta


def _rand_zx() -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=12))


def _resolve_model_id(client: Any, model: str) -> str:
    normalized = (model or "hydrogen").strip().lower()
    if normalized in _MODEL_IDS:
        return _MODEL_IDS[normalized]
    registry = getattr(client, "_model_registry", None)
    if isinstance(registry, dict):
        for item in registry.values():
            name = str(getattr(item, "model_name", "") or "").lower()
            mid = str(getattr(item, "model_id", "") or "")
            if normalized in name and mid:
                return mid
    return _MODEL_IDS["hydrogen"]


async def _ensure_shell_config(
    cookies: Mapping[str, str],
    account_key: str,
    *,
    force_refresh: bool = False,
) -> tuple[str, str | None]:
    now = time.monotonic()
    if not force_refresh:
        cached = _SHELL_CONFIG_CACHE.get(account_key)
        if cached and (now - cached[2]) < _SHELL_CONFIG_TTL_SECONDS:
            return cached[0], cached[1]
    async with _API_KEY_LOCK:
        now = time.monotonic()
        if not force_refresh:
            cached = _SHELL_CONFIG_CACHE.get(account_key)
            if cached and (now - cached[2]) < _SHELL_CONFIG_TTL_SECONDS:
                return cached[0], cached[1]
        from curl_cffi.requests import AsyncSession

        async with AsyncSession(cookies=dict(cookies), impersonate="chrome") as session:
            resp = await session.get(f"{GEMINI_ORIGIN}/app", timeout=20)
            if resp.status_code != 200:
                raise RuntimeError(f"Failed to fetch Gemini web app shell (HTTP {resp.status_code})")
            api_key = extract_process_session_api_key(resp.text)
            if not api_key:
                raise RuntimeError("Could not discover d2zJAe public API key from Gemini web shell.")
            server_token = extract_process_session_server_token(resp.text)
            _API_KEY_CACHE[account_key] = api_key
            _SHELL_CONFIG_CACHE[account_key] = (api_key, server_token, time.monotonic())
            return api_key, server_token


async def _ensure_api_key(cookies: Mapping[str, str], account_key: str) -> str:
    cached = _API_KEY_CACHE.get(account_key)
    if cached:
        return cached
    api_key, _ = await _ensure_shell_config(cookies, account_key)
    return api_key


async def stream_process_session(
    *,
    client: Any,
    prompt: str,
    model: str = "hydrogen",
    thinking_level: str = "medium",
    temporary: bool = False,
    continuation: tuple[str, str] | None = None,
    timeout: float = 60.0,
    first_content_timeout: float | None = None,
) -> AsyncIterator[ProcessSessionChunk]:
    """Stream one Gemini 4 turn via /v1/processSession without triggering Task mode."""
    from curl_cffi.requests import AsyncSession
    from ..client_manager import get_extra_cookies
    from ..infrastructure.account_identity import current_account_key

    cookies = dict(get_extra_cookies() or {})
    if not cookies:
        raw_cookies = getattr(client, "cookies", None)
        if isinstance(raw_cookies, Mapping):
            cookies = {str(k): str(v) for k, v in raw_cookies.items()}
    account_key = current_account_key() or "default"
    api_key, server_token = await _ensure_shell_config(cookies, account_key)
    auth_header = compute_sapisidhash_header(cookies)

    model_id = _resolve_model_id(client, model)
    model_number = resolve_thinking_mode_id(model) or 1
    level_id = resolve_thinking_level_id(thinking_level) or 1
    build_label = str(getattr(client, "build_label", "") or _DEFAULT_BUILD_LABEL)
    req_uuid = str(uuid.uuid4()).upper()
    sess_uuid = str(uuid.uuid4()).upper()

    ext525_b64 = build_ext525_header(
        model_id=model_id,
        model_number=model_number,
        thinking_level_id=level_id,
        temporary=temporary,
        build_label=build_label,
        session_uuid=sess_uuid,
    )
    ext5358_b64 = base64.b64encode(pb_str(1, req_uuid) + pb_varint(2, 1)).decode("ascii")

    http_header_lines = [
        f"Authorization:{auth_header}",
        "X-Goog-AuthUser:0",
        f"X-Goog-Api-Key:{api_key}",
    ]
    if server_token:
        http_header_lines.append(f"X-Server-Token:{server_token}")
    http_header_lines.extend([
        f"x-goog-ext-525001261-bin:{ext525_b64}",
        "x-goog-ext-73010989-bin:CAA=",
        f"x-goog-ext-525005358-bin:{ext5358_b64}",
        "x-goog-ext-73010990-bin:CAAQABgA",
        "X-WebChannel-Content-Type:application/x-protobuf",
        "",
    ])
    http_headers_param = "\r\n".join(http_header_lines)
    common_headers = {
        "Origin": GEMINI_ORIGIN,
        "Referer": f"{GEMINI_ORIGIN}/",
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
        ),
    }

    rid_counter = random.randint(10000, 89999)
    gsessionid = ""
    sid = ""
    last_seq = 0
    cid: str | None = continuation[0] if continuation is not None else None
    r_id: str | None = None
    rcid: str | None = None
    cont_token: str | None = None
    best_text = ""
    best_thoughts = ""
    identity_reported = False

    queue: asyncio.Queue[ProcessSessionChunk | BaseException | None] = asyncio.Queue()

    async with AsyncSession(cookies=cookies, impersonate="chrome") as session:
        # 1. Handshake
        r1 = await session.post(
            PROCESS_SESSION_URL,
            params={
                "VER": "8",
                "RID": str(rid_counter),
                "CVER": "22",
                "X-HTTP-Session-Id": "gsessionid",
                "$httpHeaders": http_headers_param,
                "zx": _rand_zx(),
                "t": "1",
            },
            data="count=0",
            headers={**common_headers, "Content-Type": "application/x-www-form-urlencoded"},
            timeout=min(20.0, timeout),
        )
        if r1.status_code != 200:
            _SHELL_CONFIG_CACHE.pop(account_key, None)
            raise RuntimeError(f"processSession handshake failed (HTTP {r1.status_code})")
        gsessionid = str(r1.headers.get("x-http-session-id") or "")
        batches, _ = drain_webchannel_batches(r1.text)
        for batch in batches:
            for item in batch:
                if isinstance(item, list) and len(item) >= 2 and isinstance(item[1], list) and item[1] and item[1][0] == "c":
                    sid = str(item[1][1])
        if not gsessionid or not sid:
            raise RuntimeError("processSession handshake missing gsessionid or SID")

        # 2. Send InitProto (ofs=0)
        init_b64 = base64.b64encode(
            build_init_frame(
                model_id=model_id,
                model_number=model_number,
                thinking_level_id=level_id,
                req_uuid=req_uuid,
                temporary=temporary,
                continuation=continuation,
            )
        ).decode("ascii")
        rid_counter += 1
        r2 = await session.post(
            PROCESS_SESSION_URL,
            params={
                "VER": "8",
                "gsessionid": gsessionid,
                "SID": sid,
                "RID": str(rid_counter),
                "AID": "0",
                "zx": _rand_zx(),
                "t": "1",
            },
            data=urllib.parse.urlencode({"count": "1", "ofs": "0", "req0___data__": init_b64}),
            headers={**common_headers, "Content-Type": "application/x-www-form-urlencoded"},
            timeout=min(20.0, timeout),
        )
        if r2.status_code != 200:
            raise RuntimeError(f"processSession init failed (HTTP {r2.status_code})")

        reader_deadline = time.monotonic() + timeout + 10.0

        async def _reader() -> None:
            nonlocal last_seq, cid, r_id, rcid, cont_token, best_text, best_thoughts, identity_reported
            try:
                # Google WebChannel VER=8 rotates idle GET long-poll connections every ~60s
                # with a clean HTTP 200 EOF. Re-poll with AID=last_seq until explicit close,
                # __sm__, continuation_token, or total deadline so long Neon/Carbon turns finish.
                while True:
                    remaining = reader_deadline - time.monotonic()
                    if remaining <= 0:
                        await queue.put(asyncio.TimeoutError("processSession GET stream timed out"))
                        return
                    buf = ""
                    saw_any_batch = False
                    async with session.stream(
                        "GET",
                        PROCESS_SESSION_URL,
                        params={
                            "VER": "8",
                            "gsessionid": gsessionid,
                            "SID": sid,
                            "RID": "rpc",
                            "AID": str(last_seq),
                            "CI": "0",
                            "TYPE": "xmlhttp",
                            "zx": _rand_zx(),
                            "t": "1",
                        },
                        headers=common_headers,
                        timeout=min(75.0, max(10.0, remaining)),
                    ) as resp:
                        if resp.status_code != 200:
                            await queue.put(RuntimeError(f"processSession GET stream failed (HTTP {resp.status_code})"))
                            return
                        async for raw_chunk in resp.aiter_content():
                            if not raw_chunk:
                                continue
                            buf += raw_chunk.decode("utf-8", errors="replace")
                            parsed_batches, buf = drain_webchannel_batches(buf)
                            for batch in parsed_batches:
                                saw_any_batch = True
                                for item in batch:
                                    if not (isinstance(item, list) and len(item) >= 2):
                                        continue
                                    if isinstance(item[0], int):
                                        last_seq = max(last_seq, item[0])
                                    payload = item[1]
                                    if payload == ["close"]:
                                        await queue.put(None)
                                        return
                                    if isinstance(payload, dict) and "__sm__" in payload:
                                        status_blob = json.dumps(payload["__sm__"], ensure_ascii=False)
                                        if '"error"' in status_blob:
                                            await queue.put(RuntimeError(f"processSession upstream error: {status_blob[:240]}"))
                                            return
                                        await queue.put(None)
                                        return
                                    if isinstance(payload, list) and payload and isinstance(payload[0], str) and len(payload[0]) > 8:
                                        b64 = payload[0]
                                        try:
                                            raw_pb = base64.b64decode(b64 + "=" * (-len(b64) % 4))
                                        except Exception:
                                            continue
                                        frame = parse_process_session_frame(raw_pb)
                                        if frame.cid:
                                            cid = frame.cid
                                        if frame.rid:
                                            r_id = frame.rid
                                        if frame.rcid:
                                            rcid = frame.rcid
                                        if frame.text:
                                            best_text = frame.text
                                        if frame.thoughts:
                                            best_thoughts = frame.thoughts
                                        if frame.continuation_token:
                                            cont_token = frame.continuation_token
                                        if cid and not identity_reported:
                                            identity_reported = True
                                            observe_upstream_identity(
                                                ProcessSessionChunk(cid=cid, rid=r_id, rcid=rcid, continuation_token=cont_token)
                                            )
                                        if frame.text or frame.thoughts or frame.is_final_candidate or frame.continuation_token:
                                            chunk = ProcessSessionChunk(
                                                text=best_text,
                                                thoughts=best_thoughts,
                                                cid=cid,
                                                rid=r_id,
                                                rcid=rcid,
                                                continuation_token=cont_token,
                                                is_final=bool(frame.continuation_token),
                                            )
                                            await queue.put(chunk)
                                        if frame.continuation_token:
                                            await queue.put(None)
                                            return
                    if not saw_any_batch:
                        await queue.put(None)
                        return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await queue.put(exc)

        reader_task = asyncio.create_task(_reader())
        try:
            await asyncio.sleep(0.05)
            # 3. Send PromptProto (ofs=1)
            prompt_b64 = base64.b64encode(build_prompt_frame(prompt)).decode("ascii")
            rid_counter += 1
            r3 = await session.post(
                PROCESS_SESSION_URL,
                params={
                    "VER": "8",
                    "gsessionid": gsessionid,
                    "SID": sid,
                    "RID": str(rid_counter),
                    "AID": "0",
                    "zx": _rand_zx(),
                    "t": "1",
                },
                data=urllib.parse.urlencode({"count": "1", "ofs": "1", "req0___data__": prompt_b64}),
                headers={**common_headers, "Content-Type": "application/x-www-form-urlencoded"},
                timeout=min(20.0, timeout),
            )
            if r3.status_code != 200:
                raise RuntimeError(f"processSession prompt send failed (HTTP {r3.status_code})")

            now_mono = time.monotonic()
            deadline = now_mono + timeout
            first_deadline = (
                min(deadline, now_mono + first_content_timeout)
                if first_content_timeout is not None and first_content_timeout > 0
                else deadline
            )
            emitted_any_content = False
            while True:
                active_deadline = deadline if emitted_any_content else first_deadline
                remaining = active_deadline - time.monotonic()
                if remaining <= 0:
                    msg = (
                        "processSession response timed out"
                        if emitted_any_content
                        else "processSession first-content timed out"
                    )
                    raise asyncio.TimeoutError(msg)
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=remaining)
                except asyncio.TimeoutError as exc:
                    msg = (
                        "processSession response timed out"
                        if emitted_any_content
                        else "processSession first-content timed out"
                    )
                    raise asyncio.TimeoutError(msg) from exc
                if item is None:
                    break
                if isinstance(item, BaseException):
                    raise item
                if item.text or item.thoughts:
                    emitted_any_content = True
                yield item
            if not emitted_any_content:
                raise RuntimeError("processSession stream completed without output")
        finally:
            if not reader_task.done():
                reader_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(reader_task, timeout=1.0)
            with suppress(Exception):
                rid_counter += 1
                await session.post(
                    PROCESS_SESSION_URL,
                    params={
                        "VER": "8",
                        "gsessionid": gsessionid,
                        "SID": sid,
                        "RID": str(rid_counter),
                        "AID": str(last_seq),
                        "zx": _rand_zx(),
                        "t": "1",
                    },
                    data=urllib.parse.urlencode({
                        "count": "1",
                        "ofs": "2",
                        "req0___data__": base64.b64encode(build_end_frame()).decode("ascii"),
                    }),
                    headers={**common_headers, "Content-Type": "application/x-www-form-urlencoded"},
                    timeout=3.0,
                )
            with suppress(Exception):
                rid_counter += 1
                await session.post(
                    PROCESS_SESSION_URL,
                    params={
                        "VER": "8",
                        "gsessionid": gsessionid,
                        "SID": sid,
                        "RID": str(rid_counter),
                        "TYPE": "terminate",
                        "zx": _rand_zx(),
                    },
                    headers={**common_headers, "Content-Type": "text/plain;charset=UTF-8"},
                    timeout=3.0,
                )
