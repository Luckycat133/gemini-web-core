"""Header construction and WebChannel init retry helpers for process_session_transport."""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import time
import urllib.parse
from collections.abc import Callable, Coroutine
from typing import Any

from .process_session_protocol import (
    PROCESS_SESSION_URL,
    ProcessSessionAuthError,
    build_ext525_header,
    build_process_session_headers,
    pb_str,
    pb_varint,
)
from .process_session_shell import _rand_zx, invalidate_shell_config_cache
from .process_session_stream_io import _TRANSIENT_TRANSPORT_CODES

logger = logging.getLogger("gemini_web_core.services.process_session_transport")


def build_process_session_http_headers(
    *,
    auth_header: str,
    api_key: str,
    server_token: str | None,
    model_id: str,
    model_number: int,
    level_id: int,
    temporary: bool,
    build_label: str,
    sess_uuid: str,
    req_uuid: str,
    language: str,
) -> tuple[str, dict[str, str]]:
    """Build the WebChannel $httpHeaders parameter and common CORS XHR headers."""
    ext525_b64 = build_ext525_header(
        model_id=model_id,
        model_number=model_number,
        thinking_level_id=level_id,
        temporary=temporary,
        build_label=build_label,
        session_uuid=sess_uuid,
        language=language,
    )
    ext5358_b64 = base64.b64encode(pb_str(1, req_uuid) + pb_varint(2, 1)).decode("ascii")
    http_header_lines = [
        f"Authorization:{auth_header}",
        "X-Goog-AuthUser:0",
        f"X-Goog-Api-Key:{api_key}",
    ]
    if server_token:
        http_header_lines.append(f"X-Server-Token:{server_token}")
    http_header_lines.extend(
        [
            f"x-goog-ext-525001261-bin:{ext525_b64}",
            "x-goog-ext-73010989-bin:CAA=",
            f"x-goog-ext-525005358-bin:{ext5358_b64}",
            "x-goog-ext-73010990-bin:CAAQABgA",
            "X-WebChannel-Content-Type:application/x-protobuf",
            "",
        ]
    )
    http_headers_param = "\r\n".join(http_header_lines)
    common_headers: dict[str, str] = {
        k: v for k, v in build_process_session_headers(language=language).items() if v is not None
    }
    return http_headers_param, common_headers


async def initialize_process_session_channel(
    *,
    handshake_fn: Callable[..., Coroutine[Any, Any, tuple[str, str]]],
    post_checked: Callable[..., Coroutine[Any, Any, Any]],
    post_prompt: Callable[..., Coroutine[Any, Any, Any]],
    request_exception_cls: type[BaseException],
    next_rid: Callable[[], int],
    init_payload: dict[str, str],
    common_headers: dict[str, str],
    uploaded_files: tuple[Any, ...],
    account_key: str,
    req_uuid: str,
    started: float,
    timeout: float,
    time_mod: Any = time,
) -> tuple[str, str, bool]:
    """Perform handshake and ofs=0 InitProto submission with bounded transient retries."""
    max_init_attempts = 1 if uploaded_files else 3
    r2 = None
    gsessionid = ""
    sid = ""
    channel_valid = False
    for init_attempt in range(max_init_attempts):
        gsessionid, sid = await handshake_fn(min(20.0, timeout), retry_transient=True)
        channel_valid = True
        rid_val = next_rid()
        init_cause = ""
        try:
            r2 = await (post_prompt if uploaded_files else post_checked)(
                PROCESS_SESSION_URL,
                params={
                    "VER": "8",
                    "gsessionid": gsessionid,
                    "SID": sid,
                    "RID": str(rid_val),
                    "AID": "0",
                    "zx": _rand_zx(),
                    "t": "1",
                },
                data=urllib.parse.urlencode(init_payload),
                headers={**common_headers, "Content-Type": "application/x-www-form-urlencoded"},
                timeout=min(20.0, timeout),
            )
        except Exception as error:
            if not isinstance(error, request_exception_cls):
                raise
            if (
                uploaded_files
                or init_attempt == max_init_attempts - 1
                or int(getattr(error, "code", 0)) not in _TRANSIENT_TRANSPORT_CODES
            ):
                raise
            channel_valid = False
            init_cause = f"error_type={type(error).__name__} code={int(getattr(error, 'code', 0))}"
        else:
            if (
                uploaded_files
                or r2 is None
                or init_attempt == max_init_attempts - 1
                or r2.status_code not in {500, 502, 503, 504}
            ):
                break
            channel_valid = False
            init_cause = f"status={r2.status_code}"
        invalidate_shell_config_cache(account_key)
        remaining = started + timeout - time_mod.monotonic()
        if remaining <= 0.2:
            raise asyncio.TimeoutError("processSession init timed out")
        delay = min(0.5 * (2**init_attempt) + random.uniform(0.0, 0.25), remaining)
        logger.warning(
            "process_session init_retry request=%s attempt=%d %s backoff_s=%.3f",
            req_uuid,
            init_attempt + 1,
            init_cause,
            delay,
        )
        next_rid()
        await asyncio.sleep(delay)
    if r2 is not None and r2.status_code in {401, 403}:
        invalidate_shell_config_cache(account_key)
        raise ProcessSessionAuthError(
            f"processSession init rejected authentication (HTTP {r2.status_code})",
            status_code=r2.status_code,
        )
    if r2 is not None and r2.status_code != 200:
        if r2.status_code == 400:
            invalidate_shell_config_cache(account_key)
        raise RuntimeError(f"processSession init failed (HTTP {r2.status_code})")
    return gsessionid, sid, channel_valid
