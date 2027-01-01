"""Native Gemini Web /v1/processSession (WebChannel VER=8 + Protobuf) streaming transport."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Mapping
import hashlib
import logging
import math
import random
import time
from typing import Any
import uuid

from ..infrastructure.account_identity import current_account_key
from .process_session_init import build_process_session_http_headers, initialize_process_session_channel
from .process_session_protocol import (
    GEMINI_ORIGIN,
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
    _API_KEY_RE as _API_KEY_RE,  # noqa: F401
    _DEFAULT_BUILD_LABEL,
    _DEFAULT_CAPABILITY_BYTES as _DEFAULT_CAPABILITY_BYTES,  # noqa: F401
    _DEFAULT_CLIENT_FLAGS as _DEFAULT_CLIENT_FLAGS,  # noqa: F401
    _DEFAULT_TIMEZONE as _DEFAULT_TIMEZONE,  # noqa: F401
    _SERVER_TOKEN_RE as _SERVER_TOKEN_RE,  # noqa: F401
    _SERVER_TOKEN_VALID_RE as _SERVER_TOKEN_VALID_RE,  # noqa: F401
    _decode_sub_strings as _decode_sub_strings,  # noqa: F401
    _encode_varint as _encode_varint,  # noqa: F401
    _extract_candidate,  # noqa: F401
    build_end_frame,
    build_ext525_header,
    build_init_frame,
    build_process_session_headers,
    build_prompt_frame,
    compute_sapisidhash_header,
    dataclass as dataclass,  # noqa: F401
    drain_webchannel_batches,
    extract_process_session_api_key,
    extract_process_session_server_token,
    field as field,  # noqa: F401
    is_generation_failure_reply as is_generation_failure_reply,  # noqa: F401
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
    _rand_zx as _rand_zx,  # noqa: F401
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
    _TRANSIENT_TRANSPORT_CODES as _TRANSIENT_TRANSPORT_CODES,  # noqa: F401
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

    http_headers_param, common_headers = build_process_session_http_headers(
        auth_header=auth_header,
        api_key=api_key,
        server_token=server_token,
        model_id=model_id,
        model_number=model_number,
        level_id=level_id,
        temporary=temporary,
        build_label=build_label,
        sess_uuid=sess_uuid,
        req_uuid=req_uuid,
        language=language,
    )

    rid_counter = random.randint(10000, 89999)
    cid: str | None = continuation[0] if continuation is not None else None
    queue: asyncio.Queue[ProcessSessionChunk | BaseException | None] = asyncio.Queue()
    prompt_submitted = False
    terminal_observed = False
    prompt_ready = asyncio.Event()
    get_connected = asyncio.Event()
    noop_stall_seconds = _noop_stall_timeout_seconds()
    generation_deadline = started + timeout if math.isfinite(timeout) else math.inf
    shared_state: dict[str, Any] | None = None

    async with AsyncSession(**_session_kwargs(cookies)) as session:

        def mark_http_unhealthy() -> None:
            return None

        def _next_rid() -> int:
            nonlocal rid_counter
            rid_counter += 1
            return rid_counter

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
                if shared_state is not None:
                    shared_state["prompt_submitted"] = val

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
            init_payload.update({"count": "2", "req1___data__": prompt_b64})

        try:
            gsessionid, sid, channel_valid = await initialize_process_session_channel(
                handshake_fn=handshake,
                post_checked=post_checked,
                post_prompt=post_prompt,
                request_exception_cls=RequestException,
                next_rid=_next_rid,
                init_payload=init_payload,
                common_headers=common_headers,
                uploaded_files=uploaded_files,
                account_key=account_key,
                req_uuid=req_uuid,
                started=started,
                timeout=timeout,
                time_mod=time,
            )
            reader_deadline = time.monotonic() + timeout + 10.0
            shared_state = {
                "gsessionid": gsessionid,
                "sid": sid,
                "rid_counter": rid_counter,
                "last_seq": 0,
                "cid": cid,
                "r_id": None,
                "rcid": None,
                "cont_token": None,
                "best_text": "",
                "best_thoughts": "",
                "identity_reported": False,
                "server_cid_observed": False,
                "emitted_any_chunk": False,
                "terminal_observed": terminal_observed,
                "channel_valid": channel_valid,
                "sid_failure": None,
                "early_auth_error": None,
                "recovered_cid": None,
                "recovered_rid": None,
                "recovered_rcid": None,
                "recovery_identity_confirmed": False,
                "prompt_submitted": prompt_submitted,
                "generation_deadline": generation_deadline,
            }
        except asyncio.CancelledError as error:
            if prompt_submitted and not terminal_observed:
                error.process_session_uncertain = True  # type: ignore[attr-defined]
                error.process_session_cid = cid  # type: ignore[attr-defined]
            raise
        except Exception as error:
            if (
                prompt_submitted
                and not terminal_observed
                and not isinstance(
                    error,
                    (
                        ProcessSessionAttachmentError,
                        ProcessSessionContinuationRejectedError,
                        ProcessSessionUncertainError,
                    ),
                )
            ):
                raise ProcessSessionUncertainError(str(error)) from error
            raise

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
            "parse_process_session_frame": parse_process_session_frame,
            "time_mod": time,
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
