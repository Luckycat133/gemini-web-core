"""WebChannel GET stream reader and recovery logic for process_session_transport."""

from __future__ import annotations

import asyncio
import codecs
import hashlib
import logging
import math
import time
from collections.abc import Callable, Coroutine
from typing import Any

from ..infrastructure.account_identity import current_account_key
from .process_session_frame_handler import handle_stream_batch_item, recover_process_session_channel
from .process_session_protocol import (
    PROCESS_SESSION_URL,
    ProcessSessionAttachmentScopeChanged,
    ProcessSessionAuthError,
    drain_webchannel_batches,
    parse_process_session_frame,
)
from .process_session_shell import _rand_zx, invalidate_shell_config_cache
from .resilience import parse_retry_after_seconds

logger = logging.getLogger(__name__)


async def run_stream_reader(
    session: Any,
    request_exception_cls: type[BaseException],
    post_checked_fn: Callable[..., Coroutine[Any, Any, Any]],
    handshake_fn: Callable[..., Coroutine[Any, Any, tuple[str, str]]],
    verify_attachment_account: Callable[[], None],
    mark_http_unhealthy: Callable[[], None],
    queue: asyncio.Queue[Any],
    prompt_ready: asyncio.Event,
    get_connected: asyncio.Event,
    state: dict[str, Any],
    config: dict[str, Any],
) -> None:
    reader_deadline = config["reader_deadline"]
    max_poll_failures = config["max_poll_failures"]
    idle_timeout_seconds = config["idle_timeout_seconds"]
    max_duration_seconds = config["max_duration_seconds"]
    req_uuid = config["req_uuid"]
    account_key = config["account_key"]
    attachment_owner = config["attachment_owner"]
    cookies = config["cookies"]
    common_headers = config["common_headers"]
    time_mod = config.get("time_mod", time)
    handler_config = {
        **config,
        "parse_frame": config.get("parse_process_session_frame", parse_process_session_frame),
        "time_mod": time_mod,
    }
    reader_ctx: dict[str, Any] = {
        "poll_failures": 0,
        "recovery_attempted": False,
        "saw_progress": False,
        "noop_streak": 0,
        "noop_started": None,
    }

    def verify_recovery_owner() -> None:
        if state["recovered_cid"] is not None and (
            not attachment_owner
            or current_account_key() != attachment_owner
            or hashlib.sha256(cookies.get("__Secure-1PSID", "").encode()).hexdigest() != attachment_owner
        ):
            assert state["sid_failure"] is not None
            raise state["sid_failure"]

    async def retry_poll(retry_after: str | None = None) -> None:
        reader_ctx["poll_failures"] += 1
        poll_failures = reader_ctx["poll_failures"]
        if poll_failures > max_poll_failures:
            raise RuntimeError(f"processSession GET stream failed after {poll_failures} consecutive retries")
        delay = min(15.0, 0.5 * 2 ** min(poll_failures - 1, 5))
        server_delay = parse_retry_after_seconds(retry_after, now=time_mod.time())
        if server_delay is not None:
            delay = max(delay, server_delay)
        remaining_wait = reader_deadline - time_mod.monotonic()
        if remaining_wait <= 0:
            raise asyncio.TimeoutError("processSession GET stream timed out")
        await asyncio.sleep(min(delay, remaining_wait))

    try:
        while True:
            verify_attachment_account()
            verify_recovery_owner()
            remaining = reader_deadline - time_mod.monotonic()
            if remaining <= 0:
                await queue.put(asyncio.TimeoutError("processSession GET stream timed out"))
                return
            buf = ""
            utf8_decoder = codecs.getincrementaldecoder("utf-8")("replace")
            reader_ctx["saw_progress"] = False
            stream_timeout = (
                max_duration_seconds if math.isinf(remaining) else max(1.0, min(max_duration_seconds, remaining))
            )
            try:
                async with session.stream(
                    "GET",
                    PROCESS_SESSION_URL,
                    params={
                        "VER": "8",
                        "gsessionid": state["gsessionid"],
                        "SID": state["sid"],
                        "RID": "rpc",
                        "AID": str(state["last_seq"]),
                        "CI": "0",
                        "TYPE": "xmlhttp",
                        "zx": _rand_zx(),
                        "t": "1",
                    },
                    headers=common_headers,
                    timeout=stream_timeout,
                ) as resp:
                    verify_attachment_account()
                    verify_recovery_owner()
                    if resp.status_code in {401, 403}:
                        state["channel_valid"] = False
                        mark_http_unhealthy()
                        invalidate_shell_config_cache(account_key)
                        auth_err = ProcessSessionAuthError(
                            f"processSession GET stream rejected authentication (HTTP {resp.status_code})",
                            status_code=resp.status_code,
                        )
                        state["early_auth_error"] = auth_err
                        await queue.put(auth_err)
                        return
                    if resp.status_code == 400:
                        state["channel_valid"] = False
                        mark_http_unhealthy()
                        invalidate_shell_config_cache(account_key)
                        if state["sid_failure"] is None:
                            state["sid_failure"] = RuntimeError("processSession GET stream failed (HTTP 400)")
                        await recover_process_session_channel(
                            state["sid_failure"],
                            post_checked_fn=post_checked_fn,
                            handshake_fn=handshake_fn,
                            prompt_ready=prompt_ready,
                            state=state,
                            config=handler_config,
                            reader_ctx=reader_ctx,
                        )
                        continue
                    if resp.status_code in {408, 429, 500, 502, 503, 504}:
                        logger.warning(
                            "process_session poll_retry request=%s status=%d aid=%d",
                            req_uuid,
                            resp.status_code,
                            state["last_seq"],
                        )
                        await retry_poll(resp.headers.get("Retry-After"))
                        continue
                    if resp.status_code != 200:
                        state["channel_valid"] = False
                        await queue.put(RuntimeError(f"processSession GET stream failed (HTTP {resp.status_code})"))
                        return
                    get_connected.set()
                    chunk_iter = resp.aiter_content().__aiter__()
                    while True:
                        rem_chunk = reader_deadline - time_mod.monotonic()
                        if rem_chunk <= 0:
                            await queue.put(asyncio.TimeoutError("processSession GET stream timed out"))
                            return
                        idle_timeout = (
                            idle_timeout_seconds
                            if math.isinf(rem_chunk)
                            else max(1.0, min(idle_timeout_seconds, rem_chunk))
                        )
                        try:
                            raw_chunk = await asyncio.wait_for(chunk_iter.__anext__(), timeout=idle_timeout)
                        except StopAsyncIteration:
                            break
                        except asyncio.TimeoutError:
                            logger.warning(
                                "process_session poll_idle_reconnect request=%s aid=%d",
                                req_uuid,
                                state["last_seq"],
                            )
                            reader_ctx["saw_progress"] = False
                            break
                        verify_attachment_account()
                        verify_recovery_owner()
                        if not raw_chunk:
                            continue
                        buf += utf8_decoder.decode(raw_chunk)
                        parsed_batches, buf = drain_webchannel_batches(buf)
                        for batch in parsed_batches:
                            for item in batch:
                                if await handle_stream_batch_item(
                                    item,
                                    queue=queue,
                                    state=state,
                                    config=handler_config,
                                    reader_ctx=reader_ctx,
                                ):
                                    return
                    verify_attachment_account()
                    verify_recovery_owner()
                verify_attachment_account()
                verify_recovery_owner()
            except Exception as error:
                if not isinstance(error, request_exception_cls):
                    raise
                mark_http_unhealthy()
                verify_attachment_account()
                if int(getattr(error, "code", 0)) not in {5, 6, 7, 18, 28, 35, 52, 55, 56, 92}:
                    raise
                logger.warning(
                    "process_session poll_reconnect request=%s code=%d aid=%d",
                    req_uuid,
                    getattr(error, "code", 0),
                    state["last_seq"],
                )
                await retry_poll()
                continue
            if not reader_ctx["saw_progress"]:
                await retry_poll()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        try:
            verify_attachment_account()
        except ProcessSessionAttachmentScopeChanged as scope_error:
            await queue.put(scope_error)
        else:
            await queue.put(exc)
