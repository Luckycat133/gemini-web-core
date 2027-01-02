"""WebChannel batch item processing and SID channel recovery for process_session_stream_reader."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import urllib.parse
from collections.abc import Callable, Coroutine
from typing import Any

from ..infrastructure.account_identity import current_account_key
from .cleanup_scope import observe_upstream_identity
from .process_session_protocol import (
    PROCESS_SESSION_URL,
    ProcessSessionChunk,
    ProcessSessionContinuationRejectedError,
    ProcessSessionUncertainError,
    build_init_frame,
)
from .process_session_shell import _rand_zx, invalidate_shell_config_cache

logger = logging.getLogger("gemini_web_core.services.process_session_stream_reader")


async def recover_process_session_channel(
    original_error: RuntimeError,
    *,
    post_checked_fn: Callable[..., Coroutine[Any, Any, Any]],
    handshake_fn: Callable[..., Coroutine[Any, Any, tuple[str, str]]],
    prompt_ready: asyncio.Event,
    state: dict[str, Any],
    config: dict[str, Any],
    reader_ctx: dict[str, Any],
) -> None:
    """Attempt one-shot SID recovery for an already-submitted turn with verified cid."""
    await prompt_ready.wait()
    if (
        reader_ctx["recovery_attempted"]
        or not state["prompt_submitted"]
        or not state["server_cid_observed"]
        or config["uploaded_files"]
        or not isinstance(state["cid"], str)
        or not re.fullmatch(r"c_[0-9a-f]{16}", state["cid"])
    ):
        raise original_error

    attachment_owner = config["attachment_owner"]
    cookies = config["cookies"]
    time_mod = config["time_mod"]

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
    reader_ctx["recovery_attempted"] = True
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
            model_id=config["model_id"],
            model_number=config["model_number"],
            thinking_level_id=config["level_id"],
            req_uuid=config["req_uuid"],
            temporary=config["temporary"],
            language=config["language"],
            recovery=(state["recovered_cid"], config["prompt"]),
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
                    "req1___data__": config["prompt_b64"],
                }
            ),
            headers={**config["common_headers"], "Content-Type": "application/x-www-form-urlencoded"},
            timeout=network_timeout(),
        )
        verify_owner()
        if response.status_code != 200:
            raise original_error
        state["recovery_identity_confirmed"] = False
        logger.info("process_session sid_recovered request=%s model=%s", config["req_uuid"], config["model"])
    except asyncio.CancelledError:
        raise
    except Exception as error:
        if error is original_error:
            raise
        raise original_error from error


async def handle_stream_batch_item(
    item: Any,
    *,
    queue: asyncio.Queue[Any],
    state: dict[str, Any],
    config: dict[str, Any],
    reader_ctx: dict[str, Any],
) -> bool:
    """Process one WebChannel batch item; return True when the reader should terminate."""
    if not (isinstance(item, list) and len(item) >= 2):
        return False
    sequence = item[0] if isinstance(item[0], int) else None
    if sequence is not None and sequence <= state["last_seq"]:
        return False

    payload = item[1]
    account_key = config["account_key"]
    req_uuid = config["req_uuid"]
    model = config["model"]
    continuation = config["continuation"]
    noop_stall_seconds = config["noop_stall_seconds"]
    parse_frame = config["parse_frame"]
    time_mod = config["time_mod"]

    if payload in (["close"], ["stop"]):
        state["channel_valid"] = False
        await queue.put(None)
        return True
    if isinstance(payload, dict) and "__sm__" in payload:
        if state["recovered_cid"] is not None and not state["recovery_identity_confirmed"]:
            assert state["sid_failure"] is not None
            raise state["sid_failure"]
        state["terminal_observed"] = True
        status_blob = json.dumps(payload["__sm__"], ensure_ascii=False)
        if '"error"' in status_blob:
            from ..infrastructure.redaction import redact_text

            invalidate_shell_config_cache(account_key)
            await queue.put(RuntimeError(f"processSession upstream error: {redact_text(status_blob)[:240]}"))
            return True
        await queue.put(None)
        return True
    if isinstance(payload, list) and payload and isinstance(payload[0], str) and len(payload[0]) > 8:
        b64 = payload[0]
        try:
            raw_pb = base64.b64decode(b64 + "=" * (-len(b64) % 4))
        except Exception:
            return False
        frame = parse_frame(raw_pb)
        if state["recovered_cid"] is not None:
            if (
                (frame.cid is not None and frame.cid != state["recovered_cid"])
                or (
                    frame.rid is not None and state["recovered_rid"] is not None and frame.rid != state["recovered_rid"]
                )
                or (
                    frame.rcid is not None
                    and state["recovered_rcid"] is not None
                    and frame.rcid != state["recovered_rcid"]
                )
            ):
                if frame.cid and frame.cid != state["recovered_cid"]:
                    observe_upstream_identity(ProcessSessionChunk(cid=frame.cid, rid=frame.rid))
                assert state["sid_failure"] is not None
                raise state["sid_failure"]
            if frame.cid == state["recovered_cid"]:
                state["recovery_identity_confirmed"] = True
            if not state["recovery_identity_confirmed"] and (frame.text or frame.thoughts or frame.continuation_token):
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
            reader_ctx["saw_progress"] = True
            reader_ctx["poll_failures"] = 0
        if continuation is not None and state["recovered_cid"] is None and frame.cid and frame.cid != continuation[0]:
            observe_upstream_identity(ProcessSessionChunk(cid=frame.cid, rid=frame.rid, rcid=frame.rcid))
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
            return True
        if frame.cid:
            state["cid"] = frame.cid
            state["server_cid_observed"] = True
        if frame.rid:
            state["r_id"] = frame.rid
        if frame.rcid:
            state["rcid"] = frame.rcid
        prior_content = (state["best_text"], state["best_thoughts"])
        if frame.text and not (state["recovered_cid"] is not None and state["best_text"].startswith(frame.text)):
            state["best_text"] = frame.text
        if frame.thoughts and not (
            state["recovered_cid"] is not None and state["best_thoughts"].startswith(frame.thoughts)
        ):
            state["best_thoughts"] = frame.thoughts
        if frame.continuation_token:
            state["cont_token"] = frame.continuation_token
        if state["cid"] and not state["identity_reported"]:
            state["identity_reported"] = True
            logger.info("process_session identity request=%s model=%s cid=%s", req_uuid, model, state["cid"])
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
            reader_ctx["noop_streak"] = 0
            reader_ctx["noop_started"] = None
        emit = (
            prior_content != (state["best_text"], state["best_thoughts"])
            or bool(frame.continuation_token)
            or (frame.is_final_candidate and not state["emitted_any_chunk"])
        )
        if state["recovered_cid"] is not None:
            emit = prior_content != (state["best_text"], state["best_thoughts"]) or bool(frame.continuation_token)
        if emit:
            state["emitted_any_chunk"] = True
            await queue.put(
                ProcessSessionChunk(
                    text=state["best_text"],
                    thoughts=state["best_thoughts"],
                    cid=state["cid"],
                    rid=state["r_id"],
                    rcid=state["rcid"],
                    continuation_token=state["cont_token"],
                    is_final=bool(frame.continuation_token),
                )
            )
        if frame.continuation_token:
            state["terminal_observed"] = True
            await queue.put(None)
            return True
    elif sequence is not None:
        state["last_seq"] = sequence
        reader_ctx["saw_progress"] = True
        reader_ctx["poll_failures"] = 0
        if payload == ["noop"]:
            reader_ctx["noop_streak"] += 1
            if reader_ctx["noop_started"] is None:
                reader_ctx["noop_started"] = time_mod.monotonic()
            elif (
                noop_stall_seconds > 0
                and reader_ctx["noop_streak"] >= 6
                and (time_mod.monotonic() - reader_ctx["noop_started"]) >= noop_stall_seconds
            ):
                elapsed_noop = time_mod.monotonic() - reader_ctx["noop_started"]
                logger.warning(
                    "process_session noop_stall request=%s cid=%s noops=%d elapsed_s=%.1f",
                    req_uuid,
                    state["cid"],
                    reader_ctx["noop_streak"],
                    elapsed_noop,
                )
                await queue.put(
                    ProcessSessionUncertainError("processSession stalled with noop keepalives and no server activity")
                )
                return True
    return False
