"""Header construction, init retry, streaming loop, and teardown for process_session_transport."""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import os
import random
import time
import urllib.parse
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import suppress
from typing import Any

from .process_session_protocol import (
    PROCESS_SESSION_URL,
    ProcessSessionAttachmentError,
    ProcessSessionAuthError,
    ProcessSessionChunk,
    ProcessSessionContinuationRejectedError,
    ProcessSessionEmptyOutputError,
    ProcessSessionUncertainError,
    build_end_frame,
    build_ext525_header,
    build_process_session_headers,
    pb_str,
    pb_varint,
)
from .process_session_shell import (
    _rand_zx,
    invalidate_shell_config_cache,
)
from .process_session_stream_io import _TRANSIENT_TRANSPORT_CODES

logger = logging.getLogger(__name__)
_transport_logger = logging.getLogger("gemini_web_core.services.process_session_transport")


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
        _transport_logger.warning(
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


async def run_stream_turn(
    session: Any,
    post_prompt_fn: Callable[..., Coroutine[Any, Any, Any]],
    queue: asyncio.Queue[Any],
    prompt_ready: asyncio.Event,
    get_connected: asyncio.Event,
    reader_task: asyncio.Task[None] | None,
    state: dict[str, Any],
    config: dict[str, Any],
) -> AsyncIterator[ProcessSessionChunk]:
    uploaded_files = config["uploaded_files"]
    account_key = config["account_key"]
    prompt_b64 = config["prompt_b64"]
    common_headers = config["common_headers"]
    timeout = config["timeout"]
    first_content_timeout = config["first_content_timeout"]
    req_uuid = config["req_uuid"]
    started = config["started"]
    time_mod = config.get("time_mod", time)

    try:
        if not uploaded_files:
            connect_wait = 0.35 if os.environ.get("PYTEST_CURRENT_TEST") else 1.5
            connected_waiter = asyncio.create_task(get_connected.wait())
            waiters: set[asyncio.Task[Any]] = {connected_waiter}
            if reader_task is not None:
                waiters.add(reader_task)
            try:
                await asyncio.wait(
                    waiters,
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
            if state["early_auth_error"] is not None:
                if get_connected.is_set() or state["prompt_submitted"]:
                    raise ProcessSessionUncertainError(str(state["early_auth_error"])) from state["early_auth_error"]
                raise state["early_auth_error"]
            if not get_connected.is_set() and reader_task is not None and reader_task.done():
                while not queue.empty():
                    queued = queue.get_nowait()
                    if isinstance(queued, BaseException):
                        raise queued
                if not reader_task.cancelled():
                    reader_exc = reader_task.exception()
                    if reader_exc is not None:
                        raise reader_exc
                if not state["channel_valid"]:
                    raise RuntimeError("processSession GET stream closed before prompt dispatch")
            state["rid_counter"] += 1
            r3 = await post_prompt_fn(
                PROCESS_SESSION_URL,
                params={
                    "VER": "8",
                    "gsessionid": state["gsessionid"],
                    "SID": state["sid"],
                    "RID": str(state["rid_counter"]),
                    "AID": str(state["last_seq"]),
                    "zx": _rand_zx(),
                    "t": "1",
                },
                data=urllib.parse.urlencode({"count": "1", "ofs": "1", "req0___data__": prompt_b64}),
                headers={**common_headers, "Content-Type": "application/x-www-form-urlencoded"},
                timeout=min(20.0, timeout),
            )
            if r3 is not None and r3.status_code in {401, 403}:
                state["channel_valid"] = False
                invalidate_shell_config_cache(account_key)
                raise ProcessSessionAuthError(
                    f"processSession prompt rejected authentication (HTTP {r3.status_code})",
                    status_code=r3.status_code,
                )
            if r3 is not None and r3.status_code != 200:
                if r3.status_code == 400:
                    state["channel_valid"] = False
                    invalidate_shell_config_cache(account_key)
                raise RuntimeError(f"processSession prompt send failed (HTTP {r3.status_code})")

        now_mono = time_mod.monotonic()
        deadline = now_mono + timeout
        state["generation_deadline"] = deadline
        prompt_ready.set()
        first_deadline = (
            min(deadline, now_mono + first_content_timeout)
            if first_content_timeout is not None and first_content_timeout > 0
            else deadline
        )
        emitted_any_content = False
        while True:
            active_deadline = deadline if emitted_any_content else first_deadline
            remaining = active_deadline - time_mod.monotonic()
            if remaining <= 0:
                msg = (
                    "processSession response timed out"
                    if emitted_any_content
                    else "processSession first-content timed out"
                )
                raise asyncio.TimeoutError(msg)
            try:
                item = (
                    await queue.get()
                    if math.isinf(remaining)
                    else await asyncio.wait_for(queue.get(), timeout=remaining)
                )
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
                if not emitted_any_content:
                    logger.info(
                        "process_session first_content request=%s elapsed_ms=%d",
                        req_uuid,
                        (time_mod.monotonic() - started) * 1000,
                    )
                emitted_any_content = True
            yield item
        if not state["terminal_observed"]:
            raise ProcessSessionUncertainError("processSession response ended before verified completion")
        if not emitted_any_content:
            raise ProcessSessionEmptyOutputError("processSession stream completed without output")
        logger.info(
            "process_session completed request=%s elapsed_ms=%d", req_uuid, (time_mod.monotonic() - started) * 1000
        )
    except asyncio.CancelledError as error:
        if state["prompt_submitted"] and not state["terminal_observed"]:
            setattr(error, "process_session_uncertain", True)
            setattr(error, "process_session_cid", state["cid"])
        raise
    except Exception as error:
        _passthrough: tuple[type[BaseException], ...] = (
            ProcessSessionAttachmentError,
            ProcessSessionContinuationRejectedError,
        )
        if not state["prompt_submitted"]:
            _passthrough = (*_passthrough, ProcessSessionAuthError)
        if state["sid_failure"] is not None and not state["terminal_observed"] and not isinstance(error, _passthrough):
            raise ProcessSessionUncertainError(str(state["sid_failure"])) from error
        if (
            state["prompt_submitted"]
            and not state["terminal_observed"]
            and not isinstance(error, (*_passthrough, ProcessSessionUncertainError))
        ):
            raise ProcessSessionUncertainError(str(error)) from error
        raise
    finally:
        if reader_task is not None and not reader_task.done():
            reader_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(reader_task, timeout=1.0)
        if state["channel_valid"] and (state["terminal_observed"] or not state["prompt_submitted"]):
            end_ofs = "2" if (uploaded_files or state["prompt_submitted"]) else "1"
            for terminate in (False, True):
                with suppress(Exception):
                    state["rid_counter"] += 1
                    params: dict[str, str] = {
                        "VER": "8",
                        "gsessionid": state["gsessionid"],
                        "SID": state["sid"],
                        "RID": str(state["rid_counter"]),
                        "zx": _rand_zx(),
                    }
                    options: dict[str, Any] = {"params": params, "timeout": 1.5}
                    if terminate:
                        params["TYPE"] = "terminate"
                        content_type = "text/plain;charset=UTF-8"
                    else:
                        params.update({"AID": str(state["last_seq"]), "t": "1"})
                        content_type = "application/x-www-form-urlencoded"
                        options["data"] = urllib.parse.urlencode(
                            {
                                "count": "1",
                                "ofs": end_ofs,
                                "req0___data__": base64.b64encode(build_end_frame()).decode("ascii"),
                            }
                        )
                    options["headers"] = {**common_headers, "Content-Type": content_type}
                    await session.post(PROCESS_SESSION_URL, **options)
