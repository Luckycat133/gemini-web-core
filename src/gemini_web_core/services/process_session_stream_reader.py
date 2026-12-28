"""WebChannel GET stream reader and recovery logic for process_session_transport."""

from __future__ import annotations

import asyncio
import base64
import codecs
import hashlib
import json
import logging
import math
import re
import time
import urllib.parse
from collections.abc import Callable, Coroutine
from typing import Any

from ..infrastructure.account_identity import current_account_key
from .cleanup_scope import observe_upstream_identity
from .process_session_protocol import (
    build_init_frame,
    PROCESS_SESSION_URL,
    ProcessSessionAttachmentScopeChanged,
    ProcessSessionAuthError,
    ProcessSessionChunk,
    ProcessSessionContinuationRejectedError,
    ProcessSessionUncertainError,
    drain_webchannel_batches,
    parse_process_session_frame,
)
from .process_session_shell import (
    _rand_zx,
    invalidate_shell_config_cache,
)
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
    noop_stall_seconds = config["noop_stall_seconds"]
    req_uuid = config["req_uuid"]
    model = config["model"]
    account_key = config["account_key"]
    attachment_owner = config["attachment_owner"]
    cookies = config["cookies"]
    uploaded_files = config["uploaded_files"]
    continuation = config["continuation"]
    prompt_b64 = config["prompt_b64"]
    common_headers = config["common_headers"]
    model_id = config["model_id"]
    model_number = config["model_number"]
    level_id = config["level_id"]
    temporary = config["temporary"]
    language = config["language"]
    prompt = config["prompt"]
    parse_frame = config.get("parse_process_session_frame", parse_process_session_frame)
    time_mod = config.get("time_mod", time)

    poll_failures = 0
    recovery_attempted = False

    def verify_recovery_owner() -> None:
        if state["recovered_cid"] is not None and (
            not attachment_owner
            or current_account_key() != attachment_owner
            or hashlib.sha256(cookies.get("__Secure-1PSID", "").encode()).hexdigest() != attachment_owner
        ):
            assert state["sid_failure"] is not None
            raise state["sid_failure"]

    async def recover_channel(original_error: RuntimeError) -> None:
        nonlocal recovery_attempted
        await prompt_ready.wait()
        if (
            recovery_attempted
            or not state["prompt_submitted"]
            or not state["server_cid_observed"]
            or uploaded_files
            or not isinstance(state["cid"], str)
            or not re.fullmatch(r"c_[0-9a-f]{16}", state["cid"])
        ):
            raise original_error

        def verify_owner() -> None:
            if (
                not attachment_owner
                or current_account_key() != attachment_owner
                or hashlib.sha256(cookies.get("__Secure-1PSID", "").encode()).hexdigest() != attachment_owner
            ):
                raise original_error

        def network_timeout() -> float:
            remaining = state["generation_deadline"] - time_mod.monotonic()
            if remaining <= 0:
                raise original_error
            return min(20.0, remaining)

        verify_owner()
        recovery_attempted = True
        state["recovered_cid"] = state["cid"]
        state["recovered_rid"] = state["r_id"]
        state["recovered_rcid"] = state["rcid"]
        try:
            state["rid_counter"] += 1
            new_gsessionid, new_sid = await handshake_fn(network_timeout())
            verify_owner()
            state["gsessionid"] = new_gsessionid
            state["sid"] = new_sid
            state["last_seq"] = 0
            state["channel_valid"] = True
            resume = build_init_frame(
                model_id=model_id,
                model_number=model_number,
                thinking_level_id=level_id,
                req_uuid=req_uuid,
                temporary=temporary,
                language=language,
                recovery=(state["recovered_cid"], prompt),
            )
            state["rid_counter"] += 1
            verify_owner()
            response = await post_checked_fn(
                PROCESS_SESSION_URL,
                params={
                    "VER": "8",
                    "gsessionid": state["gsessionid"],
                    "SID": state["sid"],
                    "RID": str(state["rid_counter"]),
                    "AID": "0",
                    "zx": _rand_zx(),
                    "t": "1",
                },
                data=urllib.parse.urlencode(
                    {
                        "count": "2",
                        "ofs": "0",
                        "req0___data__": base64.b64encode(resume).decode("ascii"),
                        "req1___data__": prompt_b64,
                    }
                ),
                headers={**common_headers, "Content-Type": "application/x-www-form-urlencoded"},
                timeout=network_timeout(),
            )
            verify_owner()
            if response.status_code != 200:
                raise original_error
            state["recovery_identity_confirmed"] = False
            logger.info("process_session sid_recovered request=%s model=%s", req_uuid, model)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if error is original_error:
                raise
            raise original_error from error

    async def retry_poll(retry_after: str | None = None) -> None:
        nonlocal poll_failures
        poll_failures += 1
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
        noop_streak = 0
        noop_started: float | None = None
        while True:
            verify_attachment_account()
            verify_recovery_owner()
            remaining = reader_deadline - time_mod.monotonic()
            if remaining <= 0:
                await queue.put(asyncio.TimeoutError("processSession GET stream timed out"))
                return
            buf = ""
            utf8_decoder = codecs.getincrementaldecoder("utf-8")("replace")
            saw_progress = False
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
                        await recover_channel(state["sid_failure"])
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
                            saw_progress = False
                            break
                        verify_attachment_account()
                        verify_recovery_owner()
                        if not raw_chunk:
                            continue
                        buf += utf8_decoder.decode(raw_chunk)
                        parsed_batches, buf = drain_webchannel_batches(buf)
                        for batch in parsed_batches:
                            for item in batch:
                                if not (isinstance(item, list) and len(item) >= 2):
                                    continue
                                sequence = item[0] if isinstance(item[0], int) else None
                                if sequence is not None and sequence <= state["last_seq"]:
                                    continue
                                payload = item[1]
                                if payload in (["close"], ["stop"]):
                                    state["channel_valid"] = False
                                    await queue.put(None)
                                    return
                                if isinstance(payload, dict) and "__sm__" in payload:
                                    if state["recovered_cid"] is not None and not state["recovery_identity_confirmed"]:
                                        assert state["sid_failure"] is not None
                                        raise state["sid_failure"]
                                    state["terminal_observed"] = True
                                    status_blob = json.dumps(payload["__sm__"], ensure_ascii=False)
                                    if '"error"' in status_blob:
                                        invalidate_shell_config_cache(account_key)
                                        await queue.put(
                                            RuntimeError(f"processSession upstream error: {status_blob[:240]}")
                                        )
                                        return
                                    await queue.put(None)
                                    return
                                if (
                                    isinstance(payload, list)
                                    and payload
                                    and isinstance(payload[0], str)
                                    and len(payload[0]) > 8
                                ):
                                    b64 = payload[0]
                                    try:
                                        raw_pb = base64.b64decode(b64 + "=" * (-len(b64) % 4))
                                    except Exception:
                                        continue
                                    frame = parse_frame(raw_pb)
                                    if state["recovered_cid"] is not None:
                                        if (
                                            (frame.cid is not None and frame.cid != state["recovered_cid"])
                                            or (
                                                frame.rid is not None
                                                and state["recovered_rid"] is not None
                                                and frame.rid != state["recovered_rid"]
                                            )
                                            or (
                                                frame.rcid is not None
                                                and state["recovered_rcid"] is not None
                                                and frame.rcid != state["recovered_rcid"]
                                            )
                                        ):
                                            if frame.cid and frame.cid != state["recovered_cid"]:
                                                observe_upstream_identity(
                                                    ProcessSessionChunk(cid=frame.cid, rid=frame.rid)
                                                )
                                            assert state["sid_failure"] is not None
                                            raise state["sid_failure"]
                                        if frame.cid == state["recovered_cid"]:
                                            state["recovery_identity_confirmed"] = True
                                        if not state["recovery_identity_confirmed"] and (
                                            frame.text or frame.thoughts or frame.continuation_token
                                        ):
                                            assert state["sid_failure"] is not None
                                            raise state["sid_failure"]
                                        if frame.rid is not None:
                                            state["recovered_rid"] = frame.rid
                                        if frame.rcid is not None:
                                            state["recovered_rcid"] = frame.rcid
                                        for previous, incoming in (
                                            (state["best_text"], frame.text),
                                            (state["best_thoughts"], frame.thoughts),
                                        ):
                                            if (
                                                previous
                                                and incoming
                                                and (
                                                    not (incoming.startswith(previous) or previous.startswith(incoming))
                                                    or (frame.continuation_token and len(incoming) < len(previous))
                                                )
                                            ):
                                                assert state["sid_failure"] is not None
                                                raise state["sid_failure"]
                                    if sequence is not None:
                                        state["last_seq"] = sequence
                                        saw_progress = True
                                        poll_failures = 0
                                    if (
                                        continuation is not None
                                        and state["recovered_cid"] is None
                                        and frame.cid
                                        and frame.cid != continuation[0]
                                    ):
                                        observe_upstream_identity(
                                            ProcessSessionChunk(cid=frame.cid, rid=frame.rid, rcid=frame.rcid)
                                        )
                                        logger.warning(
                                            "process_session continuation_rejected request=%s expected_cid=%s actual_cid=%s",
                                            req_uuid,
                                            continuation[0],
                                            frame.cid,
                                        )
                                        await queue.put(
                                            ProcessSessionContinuationRejectedError(
                                                f"processSession continuation rejected (expected {continuation[0]}, got {frame.cid})",
                                                expected_cid=continuation[0],
                                                actual_cid=frame.cid,
                                            )
                                        )
                                        return
                                    if frame.cid:
                                        state["cid"] = frame.cid
                                        state["server_cid_observed"] = True
                                    if frame.rid:
                                        state["r_id"] = frame.rid
                                    if frame.rcid:
                                        state["rcid"] = frame.rcid
                                    prior_content = (state["best_text"], state["best_thoughts"])
                                    if frame.text and not (
                                        state["recovered_cid"] is not None and state["best_text"].startswith(frame.text)
                                    ):
                                        state["best_text"] = frame.text
                                    if frame.thoughts and not (
                                        state["recovered_cid"] is not None
                                        and state["best_thoughts"].startswith(frame.thoughts)
                                    ):
                                        state["best_thoughts"] = frame.thoughts
                                    if frame.continuation_token:
                                        state["cont_token"] = frame.continuation_token
                                    if state["cid"] and not state["identity_reported"]:
                                        state["identity_reported"] = True
                                        logger.info(
                                            "process_session identity request=%s model=%s cid=%s",
                                            req_uuid,
                                            model,
                                            state["cid"],
                                        )
                                        observe_upstream_identity(
                                            ProcessSessionChunk(
                                                cid=state["cid"],
                                                rid=state["r_id"],
                                                rcid=state["rcid"],
                                                continuation_token=state["cont_token"],
                                            )
                                        )
                                    if (
                                        frame.text
                                        or frame.thoughts
                                        or frame.has_status_update
                                        or frame.is_final_candidate
                                        or frame.continuation_token
                                    ):
                                        noop_streak = 0
                                        noop_started = None
                                    emit = (
                                        prior_content != (state["best_text"], state["best_thoughts"])
                                        or bool(frame.continuation_token)
                                        or (frame.is_final_candidate and not state["emitted_any_chunk"])
                                    )
                                    if state["recovered_cid"] is not None:
                                        emit = prior_content != (state["best_text"], state["best_thoughts"]) or bool(
                                            frame.continuation_token
                                        )
                                    if emit:
                                        state["emitted_any_chunk"] = True
                                        chunk = ProcessSessionChunk(
                                            text=state["best_text"],
                                            thoughts=state["best_thoughts"],
                                            cid=state["cid"],
                                            rid=state["r_id"],
                                            rcid=state["rcid"],
                                            continuation_token=state["cont_token"],
                                            is_final=bool(frame.continuation_token),
                                        )
                                        await queue.put(chunk)
                                    if frame.continuation_token:
                                        state["terminal_observed"] = True
                                        await queue.put(None)
                                        return
                                elif sequence is not None:
                                    state["last_seq"] = sequence
                                    saw_progress = True
                                    poll_failures = 0
                                    if payload == ["noop"]:
                                        noop_streak += 1
                                        if noop_started is None:
                                            noop_started = time_mod.monotonic()
                                        elif (
                                            noop_stall_seconds > 0
                                            and noop_streak >= 6
                                            and (time_mod.monotonic() - noop_started) >= noop_stall_seconds
                                        ):
                                            elapsed_noop = time_mod.monotonic() - noop_started
                                            logger.warning(
                                                "process_session noop_stall request=%s cid=%s noops=%d elapsed_s=%.1f",
                                                req_uuid,
                                                state["cid"],
                                                noop_streak,
                                                elapsed_noop,
                                            )
                                            await queue.put(
                                                ProcessSessionUncertainError(
                                                    "processSession stalled with noop keepalives and no server activity"
                                                )
                                            )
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
            if not saw_progress:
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
