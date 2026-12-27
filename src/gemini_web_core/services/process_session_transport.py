"""Native Gemini Web /v1/processSession (WebChannel VER=8 + Protobuf) streaming transport."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
import hashlib
import logging
import math
import os
import random
import time
from typing import Any
import urllib.parse
import uuid


from ..infrastructure.account_identity import current_account_key
from .process_session_protocol import (
    GEMINI_ORIGIN,
    _DEFAULT_BUILD_LABEL,
    PROCESS_SESSION_URL,
    PS_CONTINUATION_PREFIX,
    ProcessSessionAttachmentError,
    ProcessSessionAttachmentScopeChanged,
    ProcessSessionAuthError,
    ProcessSessionChunk,
    ProcessSessionContinuationRejectedError,
    ProcessSessionEmptyOutputError,
    ProcessSessionFile,
    ProcessSessionFrame,
    ProcessSessionUncertainError,
    build_end_frame,
    build_ext525_header,
    build_init_frame,
    build_process_session_headers,
    build_prompt_frame,
    compute_sapisidhash_header,
    drain_webchannel_batches,
    _extract_candidate,  # noqa: F401
    extract_process_session_api_key,
    extract_process_session_server_token,
    iter_pb_fields,
    parse_process_session_frame,
    pb_bytes,
    pb_str,
    pb_varint,
)
from .process_session_shell import (
    _DEFAULT_PS_MODELS as _DEFAULT_PS_MODELS,
    _MODEL_IDS as _MODEL_IDS,
    _SHELL_CONFIG_CACHE as _SHELL_CONFIG_CACHE,
    _SHELL_CONFIG_TTL_SECONDS as _SHELL_CONFIG_TTL_SECONDS,
    _cookie_fingerprint as _cookie_fingerprint,
    _ensure_shell_config,
    _get_api_key_lock as _get_api_key_lock,
    _noop_stall_timeout_seconds,
    _rand_zx,
    _resolve_model_id as _resolve_model_id,
    _resolve_model_params,
    _resolve_process_session_language,
    _session_kwargs as _session_kwargs,
    _upload_process_session_files,
    extract_process_session_continuation,
    invalidate_shell_config_cache,
    is_process_session_metadata,
    process_session_enabled,
    process_session_models,
    supports_process_session_files,
)
from .process_session_stream_io import (
    _TRANSIENT_TRANSPORT_CODES,
    perform_handshake,
    post_checked_request,
    post_prompt_with_retry,
)
from .process_session_stream_loop import run_stream_turn
from .process_session_stream_reader import run_stream_reader

logger = logging.getLogger(__name__)

__all__ = [
    "GEMINI_ORIGIN",
    "PROCESS_SESSION_URL",
    "PS_CONTINUATION_PREFIX",
    "ProcessSessionAttachmentError",
    "ProcessSessionAttachmentScopeChanged",
    "ProcessSessionAuthError",
    "ProcessSessionChunk",
    "ProcessSessionContinuationRejectedError",
    "ProcessSessionEmptyOutputError",
    "ProcessSessionFile",
    "ProcessSessionFrame",
    "ProcessSessionUncertainError",
    "build_end_frame",
    "build_ext525_header",
    "build_init_frame",
    "build_process_session_headers",
    "build_prompt_frame",
    "compute_sapisidhash_header",
    "drain_webchannel_batches",
    "extract_process_session_api_key",
    "extract_process_session_server_token",
    "iter_pb_fields",
    "parse_process_session_frame",
    "pb_bytes",
    "pb_str",
    "pb_varint",
    "invalidate_shell_config_cache",
    "supports_process_session_files",
    "process_session_enabled",
    "process_session_models",
    "is_process_session_metadata",
    "extract_process_session_continuation",
    "stream_process_session",
]


_MAX_CONSECUTIVE_POLL_FAILURES = 8
_GET_STREAM_IDLE_TIMEOUT_SECONDS = 75.0
_GET_STREAM_MAX_DURATION_SECONDS = 180.0


async def stream_process_session(
    *,
    client: Any,
    prompt: str,
    model: str = "helium",
    thinking_level: str = "medium",
    temporary: bool = False,
    continuation: tuple[str, str] | None = None,
    timeout: float = 0.0,
    first_content_timeout: float | None = None,
    files: list[str] | None = None,
) -> AsyncIterator[ProcessSessionChunk]:
    """Stream one Gemini 4 turn via /v1/processSession without triggering Task mode."""
    from curl_cffi.requests import AsyncSession
    from curl_cffi.requests.exceptions import RequestException
    from ..client_manager import get_extra_cookies

    if math.isnan(timeout):
        raise ValueError("Chat generation timeout must be a number.")
    if timeout <= 0:
        timeout = math.inf
    started = time.monotonic()
    attachment_owner = current_account_key()
    attachment_session = client._live_client if files else None
    cookies = dict(get_extra_cookies() or {})
    if not cookies:
        raw_cookies = getattr(client, "cookies", None)
        if isinstance(raw_cookies, Mapping):
            cookies = {str(k): str(v) for k, v in raw_cookies.items()}

    def verify_attachment_account() -> None:
        if files and (
            not attachment_owner
            or current_account_key() != attachment_owner
            or hashlib.sha256(cookies.get("__Secure-1PSID", "").encode()).hexdigest() != attachment_owner
        ):
            raise ProcessSessionAttachmentScopeChanged("Chat attachment account changed during transport.")

    language = _resolve_process_session_language(client)
    account_key = current_account_key() or "default"
    try:
        api_key, server_token = await _ensure_shell_config(cookies, account_key)
    except Exception:
        verify_attachment_account()
        raise
    verify_attachment_account()
    uploaded_files = await _upload_process_session_files(
        client,
        files or [],
        expected_account=attachment_owner,
        expected_session=attachment_session,
    )
    auth_header = compute_sapisidhash_header(cookies)

    model_id, model_number, level_id = _resolve_model_params(client, model, thinking_level)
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
    server_cid_observed = False
    emitted_any_chunk = False

    queue: asyncio.Queue[ProcessSessionChunk | BaseException | None] = asyncio.Queue()
    prompt_submitted = False
    terminal_observed = False
    prompt_ready = asyncio.Event()
    get_connected = asyncio.Event()
    noop_stall_seconds = _noop_stall_timeout_seconds()
    generation_deadline = math.inf
    channel_valid = False
    sid_failure: RuntimeError | None = None
    early_auth_error: ProcessSessionAuthError | None = None
    recovered_cid: str | None = None
    recovered_rid: str | None = None
    recovered_rcid: str | None = None
    recovery_identity_confirmed = False

    async with AsyncSession(**_session_kwargs(cookies)) as session:

        def mark_http_unhealthy() -> None:
            return None

        async def post_checked(*args: Any, **kwargs: Any) -> Any:
            return await post_checked_request(
                session,
                RequestException,
                verify_attachment_account,
                mark_http_unhealthy,
                *args,
                **kwargs,
            )

        async def post_prompt(*args: Any, **kwargs: Any) -> Any:
            def _set_submitted(val: bool) -> None:
                nonlocal prompt_submitted
                prompt_submitted = val

            return await post_prompt_with_retry(
                post_checked,
                RequestException,
                verify_attachment_account,
                _set_submitted,
                req_uuid=req_uuid,
                model=model,
                thinking_level=thinking_level,
                has_continuation=continuation is not None,
                uploaded_count=len(uploaded_files),
                started=started,
                timeout=timeout,
                args=args,
                kwargs=kwargs,
            )

        async def handshake(network_timeout: float, *, retry_transient: bool = False) -> tuple[str, str]:
            def _next_rid() -> int:
                nonlocal rid_counter
                rid_counter += 1
                return rid_counter

            return await perform_handshake(
                post_checked,
                RequestException,
                cookies,
                http_headers_param,
                common_headers,
                req_uuid=req_uuid,
                account_key=account_key,
                started=started,
                timeout=timeout,
                next_rid=_next_rid,
                network_timeout=network_timeout,
                retry_transient=retry_transient,
            )

        # 1. Handshake + 2. Send InitProto (ofs=0)
        init_b64 = base64.b64encode(
            build_init_frame(
                model_id=model_id,
                model_number=model_number,
                thinking_level_id=level_id,
                req_uuid=req_uuid,
                temporary=temporary,
                continuation=continuation,
                language=language,
                files=uploaded_files,
            )
        ).decode("ascii")
        prompt_b64 = base64.b64encode(build_prompt_frame(prompt, files=uploaded_files)).decode("ascii")
        init_payload = {"count": "1", "ofs": "0", "req0___data__": init_b64}
        if uploaded_files:
            # Native Chat binds attachments to both frames and submits them together.
            init_payload.update({"count": "2", "req1___data__": prompt_b64})
        reader_task: asyncio.Task[None] | None = None
        try:
            max_init_attempts = 1 if uploaded_files else 3
            r2 = None
            gsessionid = ""
            sid = ""
            for init_attempt in range(max_init_attempts):
                gsessionid, sid = await handshake(min(20.0, timeout), retry_transient=True)
                channel_valid = True
                rid_counter += 1
                init_cause = ""
                try:
                    r2 = await (post_prompt if uploaded_files else post_checked)(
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
                        data=urllib.parse.urlencode(init_payload),
                        headers={**common_headers, "Content-Type": "application/x-www-form-urlencoded"},
                        timeout=min(20.0, timeout),
                    )
                except RequestException as error:
                    if (
                        uploaded_files
                        or init_attempt == max_init_attempts - 1
                        or int(error.code) not in _TRANSIENT_TRANSPORT_CODES
                    ):
                        raise
                    channel_valid = False
                    init_cause = f"error_type={type(error).__name__} code={int(error.code)}"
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
                remaining = started + timeout - time.monotonic()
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
                rid_counter += 1
                await asyncio.sleep(delay)
            if r2 is not None and r2.status_code in {401, 403}:
                channel_valid = False
                invalidate_shell_config_cache(account_key)
                raise ProcessSessionAuthError(
                    f"processSession init rejected authentication (HTTP {r2.status_code})",
                    status_code=r2.status_code,
                )
            if r2 is not None and r2.status_code != 200:
                if r2.status_code == 400:
                    channel_valid = False
                    invalidate_shell_config_cache(account_key)
                raise RuntimeError(f"processSession init failed (HTTP {r2.status_code})")

            reader_deadline = time.monotonic() + timeout + 10.0

            async def _reader() -> None:
                await run_stream_reader(
                    session,
                    RequestException,
                    post_checked,
                    handshake,
                    verify_attachment_account,
                    mark_http_unhealthy,
                    queue,
                    prompt_ready,
                    get_connected,
                    shared_state,
                    shared_config,
                )

            reader_task = asyncio.create_task(_reader())
            if not uploaded_files:
                connect_wait = 0.35 if os.environ.get("PYTEST_CURRENT_TEST") else 1.5
                connected_waiter = asyncio.create_task(get_connected.wait())
                try:
                    await asyncio.wait(
                        {connected_waiter, reader_task},
                        timeout=connect_wait,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    if not connected_waiter.done():
                        connected_waiter.cancel()
                        with suppress(asyncio.CancelledError):
                            await connected_waiter
            # 3. Send PromptProto (ofs=1)
            if not uploaded_files:
                if early_auth_error is not None:
                    raise early_auth_error
                if not get_connected.is_set() and reader_task.done():
                    while not queue.empty():
                        queued = queue.get_nowait()
                        if isinstance(queued, BaseException):
                            raise queued
                    if not reader_task.cancelled():
                        reader_exc = reader_task.exception()
                        if reader_exc is not None:
                            raise reader_exc
                    if not channel_valid:
                        raise RuntimeError("processSession GET stream closed before prompt dispatch")
                rid_counter += 1
                r3 = await post_prompt(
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
                    data=urllib.parse.urlencode({"count": "1", "ofs": "1", "req0___data__": prompt_b64}),
                    headers={**common_headers, "Content-Type": "application/x-www-form-urlencoded"},
                    timeout=min(20.0, timeout),
                )
                if r3 is not None and r3.status_code in {401, 403}:
                    channel_valid = False
                    invalidate_shell_config_cache(account_key)
                    raise ProcessSessionAuthError(
                        f"processSession prompt rejected authentication (HTTP {r3.status_code})",
                        status_code=r3.status_code,
                    )
                if r3 is not None and r3.status_code != 200:
                    if r3.status_code == 400:
                        channel_valid = False
                        invalidate_shell_config_cache(account_key)
                    raise RuntimeError(f"processSession prompt send failed (HTTP {r3.status_code})")

            shared_state: dict[str, Any] = {
                "gsessionid": gsessionid,
                "sid": sid,
                "rid_counter": rid_counter,
                "last_seq": last_seq,
                "cid": cid,
                "r_id": r_id,
                "rcid": rcid,
                "cont_token": cont_token,
                "best_text": best_text,
                "best_thoughts": best_thoughts,
                "identity_reported": identity_reported,
                "server_cid_observed": server_cid_observed,
                "emitted_any_chunk": emitted_any_chunk,
                "terminal_observed": terminal_observed,
                "channel_valid": channel_valid,
                "sid_failure": sid_failure,
                "early_auth_error": early_auth_error,
                "recovered_cid": recovered_cid,
                "recovered_rid": recovered_rid,
                "recovered_rcid": recovered_rcid,
                "recovery_identity_confirmed": recovery_identity_confirmed,
                "prompt_submitted": prompt_submitted,
                "generation_deadline": generation_deadline,
            }
            shared_config: dict[str, Any] = {
                "reader_deadline": reader_deadline,
                "max_poll_failures": _MAX_CONSECUTIVE_POLL_FAILURES,
                "idle_timeout_seconds": _GET_STREAM_IDLE_TIMEOUT_SECONDS,
                "max_duration_seconds": _GET_STREAM_MAX_DURATION_SECONDS,
                "noop_stall_seconds": noop_stall_seconds,
                "req_uuid": req_uuid,
                "model": model,
                "account_key": account_key,
                "attachment_owner": attachment_owner,
                "cookies": cookies,
                "uploaded_files": uploaded_files,
                "continuation": continuation,
                "prompt_b64": prompt_b64,
                "common_headers": common_headers,
                "model_id": model_id,
                "model_number": model_number,
                "level_id": level_id,
                "temporary": temporary,
                "language": language,
                "prompt": prompt,
                "timeout": timeout,
                "first_content_timeout": first_content_timeout,
                "started": started,
            }

            async def _reader() -> None:
                await run_stream_reader(
                    session,
                    RequestException,
                    post_checked,
                    handshake,
                    verify_attachment_account,
                    mark_http_unhealthy,
                    queue,
                    prompt_ready,
                    get_connected,
                    shared_state,
                    shared_config,
                )

            reader_task = asyncio.create_task(_reader())
            async for chunk in run_stream_turn(
                session,
                post_prompt,
                queue,
                prompt_ready,
                get_connected,
                reader_task,
                shared_state,
                shared_config,
            ):
                yield chunk
        finally:
            pass


from .process_session_protocol import (  # noqa: F401, E402
    _API_KEY_RE as _API_KEY_RE,
    _DEFAULT_CAPABILITY_BYTES as _DEFAULT_CAPABILITY_BYTES,
    _DEFAULT_CLIENT_FLAGS as _DEFAULT_CLIENT_FLAGS,
    _DEFAULT_TIMEZONE as _DEFAULT_TIMEZONE,
    _SERVER_TOKEN_RE as _SERVER_TOKEN_RE,
    _SERVER_TOKEN_VALID_RE as _SERVER_TOKEN_VALID_RE,
    _decode_sub_strings as _decode_sub_strings,
    _encode_varint as _encode_varint,
    dataclass as dataclass,
    field as field,
    is_generation_failure_reply as is_generation_failure_reply,
)
