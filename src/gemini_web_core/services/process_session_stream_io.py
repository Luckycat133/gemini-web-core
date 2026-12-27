"""WebChannel POST and handshake helpers for process_session_transport."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable, Coroutine
from typing import Any

from ..infrastructure.account_identity import current_account_key
from .process_session_protocol import (
    compute_sapisidhash_header,
    PROCESS_SESSION_URL,
    ProcessSessionAttachmentScopeChanged,
    ProcessSessionAuthError,
    drain_webchannel_batches,
)
from .process_session_shell import (
    _rand_zx,
    invalidate_shell_config_cache,
)
from .resilience import parse_retry_after_seconds

logger = logging.getLogger(__name__)

_PRE_DISPATCH_CONNECT_CODES = frozenset({5, 6, 7, 35})
_TRANSIENT_TRANSPORT_CODES = frozenset({5, 6, 7, 18, 28, 35, 52, 55, 56, 92})


async def post_checked_request(
    session: Any,
    request_exception_cls: type[BaseException],
    verify_attachment_account: Callable[[], None],
    mark_http_unhealthy: Callable[[], None],
    *args: Any,
    **kwargs: Any,
) -> Any:
    verify_attachment_account()
    try:
        response = await session.post(*args, **kwargs)
    except Exception as err:
        if not isinstance(err, request_exception_cls):
            verify_attachment_account()
            raise
        if int(getattr(err, "code", 0)) in _TRANSIENT_TRANSPORT_CODES:
            mark_http_unhealthy()
        verify_attachment_account()
        raise
    if response.status_code in {401, 403}:
        mark_http_unhealthy()
    verify_attachment_account()
    return response


async def post_prompt_with_retry(
    post_checked_fn: Callable[..., Coroutine[Any, Any, Any]],
    request_exception_cls: type[BaseException],
    verify_attachment_account: Callable[[], None],
    on_prompt_submitted: Callable[[bool], None],
    *,
    req_uuid: str,
    model: str,
    thinking_level: str,
    has_continuation: bool,
    uploaded_count: int,
    started: float,
    timeout: float,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> Any:
    max_connect_attempts = 2
    for attempt in range(max_connect_attempts):
        verify_attachment_account()
        if attempt == 0:
            on_prompt_submitted(True)
            logger.info(
                "process_session prompt_dispatch request=%s model=%s thinking=%s continuation=%d files=%d",
                req_uuid,
                model,
                thinking_level,
                int(has_continuation),
                uploaded_count,
            )
        try:
            response = await post_checked_fn(*args, **kwargs)
        except Exception as error:
            if not isinstance(error, request_exception_cls):
                raise
            verify_attachment_account()
            code = int(getattr(error, "code", 0))
            if code in _PRE_DISPATCH_CONNECT_CODES:
                on_prompt_submitted(False)
                if attempt < max_connect_attempts - 1:
                    remaining = started + timeout - time.monotonic()
                    if remaining > 0.2:
                        delay = min(0.35 * (2**attempt) + random.uniform(0.0, 0.2), remaining)
                        logger.warning(
                            "process_session prompt_connect_retry request=%s attempt=%d error_type=%s code=%d backoff_s=%.3f",
                            req_uuid,
                            attempt + 1,
                            type(error).__name__,
                            code,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                logger.warning(
                    "process_session prompt_connect_failed request=%s error_type=%s code=%d",
                    req_uuid,
                    type(error).__name__,
                    code,
                )
                raise
            logger.warning("process_session prompt_response_missing request=%s code=%d", req_uuid, code)
            return None
        if response.status_code in {400, 401, 403}:
            on_prompt_submitted(False)
        if response.status_code >= 500 or response.status_code == 408:
            logger.warning(
                "process_session prompt_response_uncertain request=%s status=%d", req_uuid, response.status_code
            )
            return None
        return response
    return None


async def perform_handshake(
    post_checked_fn: Callable[..., Coroutine[Any, Any, Any]],
    request_exception_cls: type[BaseException],
    cookies: dict[str, str],
    http_headers_param: str,
    common_headers: dict[str, str],
    *,
    req_uuid: str,
    account_key: str,
    started: float,
    timeout: float,
    next_rid: Callable[[], int],
    network_timeout: float,
    retry_transient: bool = False,
) -> tuple[str, str]:
    headers_param = "\r\n".join(
        [
            f"Authorization:{compute_sapisidhash_header(cookies)}",
            *http_headers_param.split("\r\n")[1:],
        ]
    )
    response = None
    max_attempts = 5 if retry_transient else 1
    for attempt in range(max_attempts):
        if retry_transient:
            if (current_account_key() or "default") != account_key:
                raise ProcessSessionAttachmentScopeChanged("Chat account changed before dispatch.")
            remaining = started + timeout - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError("processSession initial handshake timed out")
            network_timeout = min(network_timeout, remaining)
        server_delay = None
        cause = ""
        try:
            response = await post_checked_fn(
                PROCESS_SESSION_URL,
                params={
                    "VER": "8",
                    "RID": str(next_rid()),
                    "CVER": "22",
                    "X-HTTP-Session-Id": "gsessionid",
                    "$httpHeaders": headers_param,
                    "zx": _rand_zx(),
                    "t": "1",
                },
                data="count=0",
                headers={**common_headers, "Content-Type": "application/x-www-form-urlencoded"},
                timeout=network_timeout,
            )
        except Exception as error:
            if not isinstance(error, request_exception_cls):
                raise
            if not retry_transient:
                raise
            if (current_account_key() or "default") != account_key:
                raise ProcessSessionAttachmentScopeChanged("Chat account changed before dispatch.") from error
            if attempt == max_attempts - 1 or int(getattr(error, "code", 0)) not in _TRANSIENT_TRANSPORT_CODES:
                raise
            err_code = int(getattr(error, "code", 0))
            cause = f"error_type={type(error).__name__} code={err_code}"
        else:
            if retry_transient and (current_account_key() or "default") != account_key:
                raise ProcessSessionAttachmentScopeChanged("Chat account changed before dispatch.")
            if not retry_transient or attempt == max_attempts - 1 or response.status_code not in {500, 502, 503, 504}:
                break
            server_delay = parse_retry_after_seconds(response.headers.get("Retry-After"), now=time.time())
            cause = f"status={response.status_code}"
        invalidate_shell_config_cache(account_key)
        remaining = started + timeout - time.monotonic()
        if remaining <= 0 or (server_delay is not None and server_delay >= remaining):
            raise asyncio.TimeoutError("processSession initial handshake timed out")
        jitter = random.uniform(0.0, 0.25 * (2 ** min(attempt, 3)))
        backoff = min(4.0, 0.5 * (2**attempt)) + jitter
        delay = min(max(backoff, server_delay or 0.0), remaining)
        logger.warning(
            "process_session handshake_retry request=%s attempt=%d %s backoff_s=%.3f",
            req_uuid,
            attempt + 1,
            cause,
            delay,
        )
        await asyncio.sleep(delay)
    assert response is not None
    if response.status_code in {401, 403}:
        invalidate_shell_config_cache(account_key)
        raise ProcessSessionAuthError(
            f"processSession handshake rejected authentication (HTTP {response.status_code})",
            status_code=response.status_code,
        )
    if response.status_code != 200:
        invalidate_shell_config_cache(account_key)
        raise RuntimeError(f"processSession handshake failed (HTTP {response.status_code})")
    new_gsessionid = str(response.headers.get("x-http-session-id") or "")
    new_sid = ""
    batches, _ = drain_webchannel_batches(response.text)
    for batch in batches:
        for item in batch:
            if (
                isinstance(item, list)
                and len(item) >= 2
                and isinstance(item[1], list)
                and len(item[1]) >= 2
                and item[1][0] == "c"
                and isinstance(item[1][1], str)
            ):
                new_sid = item[1][1]
    if not new_gsessionid or not new_sid:
        raise RuntimeError("processSession handshake missing gsessionid or SID")
    return new_gsessionid, new_sid
