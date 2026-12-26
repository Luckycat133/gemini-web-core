"""Native Gemini Web /v1/processSession (WebChannel VER=8 + Protobuf) streaming transport."""

from __future__ import annotations

import asyncio
import base64
import codecs
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
import hashlib
import json
import logging
import math
import os
import random
import re
import string
import time
from pathlib import Path
from typing import Any
import urllib.parse
import uuid
import weakref

from gemini_webapi.utils.upload_file import upload_file as _sdk_upload_file


from ..constants import (
    resolve_thinking_level_id,
    resolve_thinking_mode_id,
)
from ..infrastructure.rpc_contracts import process_session_file_attachment
from .cleanup_scope import observe_upstream_identity
from .process_session_http_pool import (
    borrow_process_session_http,
    invalidate_process_session_http_pool,
)
from .process_session_protocol import (
    GEMINI_ORIGIN,
    _DEFAULT_BUILD_LABEL,
    _accept_language_header,
    _LANGUAGE_TAG_RE,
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
from .resilience import parse_retry_after_seconds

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


_DEFAULT_PS_MODELS = frozenset({"auto", "helium", "neon", "carbon"})
_SHELL_CONFIG_TTL_SECONDS = 1800.0

_MODEL_IDS: dict[str, str] = {
    "auto": "1d44b34bcaa1c04d",
    "helium": "56fdd199312815e2",
    "hydrogen": "56fdd199312815e2",
    "neon": "797f3d0293f288ad",
    "carbon": "95a4c0abcba24364",
}

_SHELL_CONFIG_CACHE: dict[str, tuple[str, str | None, float]] = {}
_API_KEY_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()
_MAX_CONSECUTIVE_POLL_FAILURES = 8
_GET_STREAM_IDLE_TIMEOUT_SECONDS = 75.0
_GET_STREAM_MAX_DURATION_SECONDS = 180.0


def _get_api_key_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _API_KEY_LOCKS.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _API_KEY_LOCKS[loop] = lock
    return lock


def _cookie_fingerprint(cookies: Mapping[str, str]) -> str:
    parts = "|".join(
        f"{name}={cookies.get(name, '')}"
        for name in ("__Secure-1PSID", "__Secure-1PSIDTS", "SAPISID", "__Secure-1PAPISID", "SIDCC")
    )
    return hashlib.sha256(parts.encode("utf-8")).hexdigest()[:16]


def invalidate_shell_config_cache(account_key: str | None = None) -> None:
    """Drop cached shell config (API key + X-Server-Token) for one or all accounts."""
    if account_key is None:
        _SHELL_CONFIG_CACHE.clear()
        invalidate_process_session_http_pool()
        return
    prefix = f"{account_key}:"
    for key in [k for k in _SHELL_CONFIG_CACHE if k == account_key or k.startswith(prefix)]:
        _SHELL_CONFIG_CACHE.pop(key, None)
    invalidate_process_session_http_pool(prefix)


def _session_kwargs(cookies: Mapping[str, str]) -> dict[str, Any]:
    from ..client_manager import get_configured_proxy
    from ..cookie_manager import gemini_cookie_jar

    kwargs: dict[str, Any] = {
        "cookies": gemini_cookie_jar(dict(cookies)),
        "impersonate": "chrome",
    }
    proxy = get_configured_proxy()
    if proxy:
        kwargs["proxy"] = proxy
    return kwargs


def supports_process_session_files(files: list[str]) -> bool:
    """Only enable the ordinary text-file path verified against native Chat."""
    return all(Path(path).suffix.lower() == ".txt" for path in files)


async def _upload_process_session_files(
    client: Any,
    files: list[str],
    *,
    expected_account: str | None,
    expected_session: Any,
) -> tuple[ProcessSessionFile, ...]:
    if not files:
        return ()
    if not supports_process_session_files(files):
        raise ProcessSessionAttachmentError("Native Chat currently supports text-file attachments only.")
    from ..infrastructure.account_identity import current_account_key

    owner = expected_account
    session = expected_session
    push_id = getattr(client, "push_id", None)

    def verify_owner() -> None:
        if (not owner or current_account_key() != owner
                or not getattr(client, "_running", False)
                or client._live_client is not session
                or hashlib.sha256(str(client.cookies.get("__Secure-1PSID", "")).encode()).hexdigest() != owner
                or not isinstance(push_id, str) or not push_id
                or len(push_id) > 512 or any(c.isspace() or ord(c) < 32 for c in push_id)
                or getattr(client, "push_id", None) != push_id):
            raise ProcessSessionAttachmentScopeChanged("Chat attachment account or client changed.")
        try:
            from gemini_webapi.constants import AccountStatus
        except ImportError:
            AccountStatus = None  # type: ignore[assignment]
        if AccountStatus is not None and getattr(client, "account_status", None) == AccountStatus.UNAUTHENTICATED:
            raise ProcessSessionAttachmentError("Chat attachment upload requires an authenticated Gemini session.")

    uploaded = []
    for path in files:
        verify_owner()
        try:
            reference = await _sdk_upload_file(Path(path), client=session, push_id=push_id)
        except Exception as error:
            verify_owner()
            raise ProcessSessionAttachmentError(
                f"Chat attachment upload failed before dispatch ({type(error).__name__})."
            ) from error
        verify_owner()
        if not isinstance(reference, str):
            raise ProcessSessionAttachmentError("Chat attachment upload could not be verified.")
        reference = reference.strip()
        filename = Path(path).name
        attachment_id = str(uuid.uuid4())
        try:
            process_session_file_attachment(reference, filename, attachment_id=attachment_id)
        except ValueError:
            raise ProcessSessionAttachmentError("Chat attachment upload could not be verified.") from None
        uploaded.append(ProcessSessionFile(reference, filename, attachment_id))
    return tuple(uploaded)


def process_session_enabled() -> bool:
    return os.environ.get("GEMINI_API_PROCESS_SESSION", "1").strip().lower() not in {"0", "false", "no", "off"}


def process_session_models() -> frozenset[str]:
    raw = os.environ.get("GEMINI_API_PROCESS_SESSION_MODELS", "").strip()
    if not raw:
        return _DEFAULT_PS_MODELS
    alias_map = {"hydrogen": "helium", "argon": "carbon"}
    parsed = frozenset(
        alias_map.get(item.strip().lower(), item.strip().lower())
        for item in raw.split(",")
        if item.strip()
    )
    return parsed & _DEFAULT_PS_MODELS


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


def _noop_stall_timeout_seconds() -> float:
    """Optional watchdog to abort silent ['noop']-only stalls (0 disables by default so slow turns never cut off)."""
    raw = os.environ.get("GEMINI_API_PS_NOOP_STALL_SECONDS", "").strip()
    if not raw:
        return 0.0
    try:
        parsed = float(raw)
    except ValueError:
        return 0.0
    return max(0.0, parsed) if math.isfinite(parsed) else 0.0


def _rand_zx() -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=12))


def _resolve_process_session_language(client: Any, default: str = "zh-CN") -> str:
    candidate = str(getattr(client, "language", "") or "").strip()
    if candidate and _LANGUAGE_TAG_RE.fullmatch(candidate):
        return candidate
    return default


def _resolve_model_id(client: Any, model: str) -> str:
    normalized = (model or "helium").strip().lower()
    registry = getattr(client, "_model_registry", None)
    if isinstance(registry, dict):
        for item in registry.values():
            mid = str(getattr(item, "model_id", "") or "")
            name = str(getattr(item, "model_name", "") or "").lower()
            desc = str(getattr(item, "description", "") or "").lower()
            if not mid:
                continue
            if normalized == mid.lower() or normalized == name:
                return mid
            if normalized == "auto" and (name in {"gemini-自动", "gemini-auto", "auto", "自动"} or "自动" in name):
                return mid
            if normalized in {"helium", "hydrogen", "gemini-4-helium", "gemini-4-hydrogen", "氦", "gemini-氦", "氢", "gemini-氢"} and (
                any(token in name or token in desc for token in ("helium", "hydrogen", "氦", "氢"))
            ):
                return mid
            if normalized in {"neon", "carbon", "argon"} and (normalized in name or normalized in desc):
                return mid
    if normalized in _MODEL_IDS:
        return _MODEL_IDS[normalized]
    if normalized in {"gemini-4-helium", "gemini-helium", "氦", "gemini-氦", "gemini-4-hydrogen", "gemini-hydrogen", "氢", "gemini-氢"}:
        return _MODEL_IDS["helium"]
    if normalized in {"argon", "gemini-argon", "gemini-4-argon"}:
        return _MODEL_IDS["carbon"]
    if normalized in {"auto", "自动", "gemini-auto", "gemini-4-auto", "gemini-自动"}:
        return _MODEL_IDS["auto"]
    if isinstance(registry, dict):
        for item in registry.values():
            name = str(getattr(item, "model_name", "") or "").lower()
            mid = str(getattr(item, "model_id", "") or "")
            if normalized in name and mid:
                return mid
    return _MODEL_IDS["helium"]


async def _ensure_shell_config(
    cookies: Mapping[str, str],
    account_key: str,
    *,
    force_refresh: bool = False,
    language: str = "zh-CN",
) -> tuple[str, str | None]:
    cache_key = f"{account_key}:{_cookie_fingerprint(cookies)}"
    now = time.monotonic()
    if not force_refresh:
        cached = _SHELL_CONFIG_CACHE.get(cache_key)
        if cached and (now - cached[2]) < _SHELL_CONFIG_TTL_SECONDS:
            return cached[0], cached[1]
    async with _get_api_key_lock():
        now = time.monotonic()
        if not force_refresh:
            cached = _SHELL_CONFIG_CACHE.get(cache_key)
            if cached and (now - cached[2]) < _SHELL_CONFIG_TTL_SECONDS:
                return cached[0], cached[1]
        from curl_cffi.requests import AsyncSession
        from ..client_manager import get_configured_proxy

        pool_key = f"{account_key}:{_cookie_fingerprint(cookies)}:{get_configured_proxy() or ''}"
        async with borrow_process_session_http(
            AsyncSession, lambda: _session_kwargs(cookies), pool_key=pool_key
        ) as (session, mark_unhealthy):
            try:
                resp = await session.get(
                    f"{GEMINI_ORIGIN}/app",
                    headers={"Accept-Language": _accept_language_header(language)},
                    timeout=20,
                )
            except Exception:
                mark_unhealthy()
                raise
            if resp.status_code in {401, 403}:
                mark_unhealthy()
                invalidate_shell_config_cache(account_key)
                raise ProcessSessionAuthError(
                    f"Gemini web app shell rejected authentication (HTTP {resp.status_code})",
                    status_code=resp.status_code,
                )
            if resp.status_code != 200:
                raise RuntimeError(f"Failed to fetch Gemini web app shell (HTTP {resp.status_code})")
            api_key = extract_process_session_api_key(resp.text)
            if not api_key:
                raise RuntimeError("Could not discover d2zJAe public API key from Gemini web shell.")
            server_token = extract_process_session_server_token(resp.text)
            if not server_token:
                logger.warning("process_session shell_config missing PI9WOb X-Server-Token")
            prefix = f"{account_key}:"
            for stale_key in [k for k in _SHELL_CONFIG_CACHE if k.startswith(prefix) and k != cache_key]:
                _SHELL_CONFIG_CACHE.pop(stale_key, None)
            _SHELL_CONFIG_CACHE[cache_key] = (api_key, server_token, time.monotonic())
            return api_key, server_token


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
    from ..infrastructure.account_identity import current_account_key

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

    model_id = _resolve_model_id(client, model)
    normalized_model = (model or "helium").strip().lower()
    if normalized_model in {"argon", "gemini-argon", "gemini-4-argon"}:
        model_number = resolve_thinking_mode_id("carbon") or 8
    else:
        model_number = resolve_thinking_mode_id(model) or 1
    level_id = (
        1
        if normalized_model in {"auto", "自动", "gemini-auto", "gemini-4-auto", "gemini-自动"}
        else (resolve_thinking_level_id(thinking_level) or 1)
    )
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
    common_headers = build_process_session_headers(language=language)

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

    def mark_http_unhealthy() -> None:
        return None

    async with AsyncSession(**_session_kwargs(cookies)) as session:

        async def post_checked(*args: Any, **kwargs: Any) -> Any:
            verify_attachment_account()
            try:
                response = await session.post(*args, **kwargs)
            except RequestException as err:
                if int(err.code) in {5, 6, 7, 18, 28, 35, 52, 55, 56, 92}:
                    mark_http_unhealthy()
                verify_attachment_account()
                raise
            except Exception:
                verify_attachment_account()
                raise
            if response.status_code in {401, 403}:
                mark_http_unhealthy()
            verify_attachment_account()
            return response

        _PRE_DISPATCH_CONNECT_CODES = frozenset({5, 6, 7, 35})
        _TRANSIENT_TRANSPORT_CODES = frozenset({5, 6, 7, 18, 28, 35, 52, 55, 56, 92})

        async def post_prompt(*args: Any, **kwargs: Any) -> Any:
            nonlocal prompt_submitted
            # The server may accept a POST even if its HTTP response is lost.
            # Observe this SID instead of dispatching another generation.
            # Exception: pre-send connect/TLS errors (curl 5/6/7/35) fail before
            # any HTTP bytes reach Google, so retrying is safe and non-duplicating.
            max_connect_attempts = 3
            for attempt in range(max_connect_attempts):
                verify_attachment_account()
                prompt_submitted = True
                if attempt == 0:
                    logger.info(
                        "process_session prompt_dispatch request=%s model=%s thinking=%s continuation=%d files=%d",
                        req_uuid,
                        model,
                        thinking_level,
                        int(continuation is not None),
                        len(uploaded_files),
                    )
                try:
                    response = await post_checked(*args, **kwargs)
                except RequestException as error:
                    verify_attachment_account()
                    code = int(error.code)
                    if code in _PRE_DISPATCH_CONNECT_CODES:
                        prompt_submitted = False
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
                    # Deterministic client/auth rejection: the prompt was NOT accepted.
                    prompt_submitted = False
                if response.status_code >= 500 or response.status_code == 408:
                    logger.warning(
                        "process_session prompt_response_uncertain request=%s status=%d", req_uuid, response.status_code
                    )
                    return None
                return response
            return None

        async def handshake(network_timeout: float, *, retry_transient: bool = False) -> tuple[str, str]:
            # Refresh authentication timing while keeping the original request,
            # model and temporary-Chat headers across a WebChannel replacement.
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
                    response = await post_checked(
                        PROCESS_SESSION_URL,
                        params={
                            "VER": "8",
                            "RID": str(rid_counter),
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
                except RequestException as error:
                    if not retry_transient:
                        raise
                    if (current_account_key() or "default") != account_key:
                        raise ProcessSessionAttachmentScopeChanged("Chat account changed before dispatch.") from error
                    if attempt == max_attempts - 1 or int(error.code) not in {5, 6, 7, 18, 28, 35, 52, 55, 56, 92}:
                        raise
                    cause = f"error_type={type(error).__name__} code={int(error.code)}"
                else:
                    if retry_transient and (current_account_key() or "default") != account_key:
                        raise ProcessSessionAttachmentScopeChanged("Chat account changed before dispatch.")
                    if (
                        not retry_transient
                        or attempt == max_attempts - 1
                        or response.status_code not in {500, 502, 503, 504}
                    ):
                        break
                    server_delay = parse_retry_after_seconds(response.headers.get("Retry-After"), now=time.time())
                    cause = f"status={response.status_code}"
                # Only count=0 setup is retried. No Init or Prompt has been sent.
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
                nonlocal \
                    last_seq, \
                    cid, \
                    r_id, \
                    rcid, \
                    cont_token, \
                    best_text, \
                    best_thoughts, \
                    identity_reported, \
                    terminal_observed
                nonlocal server_cid_observed, emitted_any_chunk
                nonlocal \
                    sid_failure, \
                    channel_valid, \
                    recovered_cid, \
                    recovered_rid, \
                    recovered_rcid, \
                    recovery_identity_confirmed, \
                    early_auth_error
                poll_failures = 0
                recovery_attempted = False

                def verify_recovery_owner() -> None:
                    if recovered_cid is not None and (
                        not attachment_owner
                        or current_account_key() != attachment_owner
                        or hashlib.sha256(cookies.get("__Secure-1PSID", "").encode()).hexdigest() != attachment_owner
                    ):
                        assert sid_failure is not None
                        raise sid_failure

                async def recover_channel(original_error: RuntimeError) -> None:
                    nonlocal recovery_attempted, sid, gsessionid, rid_counter, last_seq, channel_valid
                    nonlocal recovered_cid, recovered_rid, recovered_rcid, recovery_identity_confirmed
                    await prompt_ready.wait()
                    if (
                        recovery_attempted
                        or not prompt_submitted
                        or not server_cid_observed
                        or uploaded_files
                        or not isinstance(cid, str)
                        or not re.fullmatch(r"c_[0-9a-f]{16}", cid)
                    ):
                        raise original_error

                    def verify_owner() -> None:
                        if (
                            not attachment_owner
                            or current_account_key() != attachment_owner
                            or hashlib.sha256(cookies.get("__Secure-1PSID", "").encode()).hexdigest()
                            != attachment_owner
                        ):
                            raise original_error

                    def network_timeout() -> float:
                        remaining = generation_deadline - time.monotonic()
                        if remaining <= 0:
                            raise original_error
                        return min(20.0, remaining)

                    verify_owner()
                    recovery_attempted = True
                    recovered_cid, recovered_rid, recovered_rcid = cid, r_id, rcid
                    try:
                        rid_counter += 1
                        new_gsessionid, new_sid = await handshake(network_timeout())
                        verify_owner()
                        gsessionid, sid, last_seq = new_gsessionid, new_sid, 0
                        channel_valid = True
                        resume = build_init_frame(
                            model_id=model_id,
                            model_number=model_number,
                            thinking_level_id=level_id,
                            req_uuid=req_uuid,
                            temporary=temporary,
                            language=language,
                            recovery=(recovered_cid, prompt),
                        )
                        rid_counter += 1
                        verify_owner()
                        response = await post_checked(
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
                        recovery_identity_confirmed = False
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
                    if poll_failures > _MAX_CONSECUTIVE_POLL_FAILURES:
                        raise RuntimeError(
                            f"processSession GET stream failed after {poll_failures} consecutive retries"
                        )
                    delay = min(15.0, 0.5 * 2 ** min(poll_failures - 1, 5))
                    server_delay = parse_retry_after_seconds(retry_after, now=time.time())
                    if server_delay is not None:
                        delay = max(delay, server_delay)
                    remaining_wait = reader_deadline - time.monotonic()
                    if remaining_wait <= 0:
                        raise asyncio.TimeoutError("processSession GET stream timed out")
                    await asyncio.sleep(min(delay, remaining_wait))

                try:
                    # Google WebChannel VER=8 rotates idle GET long-poll connections every ~60s
                    # with a clean HTTP 200 EOF. Re-poll with AID=last_seq until explicit close,
                    # __sm__, continuation_token, or total deadline so long Neon/Carbon turns finish.
                    noop_streak = 0
                    noop_started: float | None = None
                    while True:
                        verify_attachment_account()
                        verify_recovery_owner()
                        remaining = reader_deadline - time.monotonic()
                        if remaining <= 0:
                            await queue.put(asyncio.TimeoutError("processSession GET stream timed out"))
                            return
                        buf = ""
                        utf8_decoder = codecs.getincrementaldecoder("utf-8")("replace")
                        saw_progress = False
                        stream_timeout = (
                            _GET_STREAM_MAX_DURATION_SECONDS
                            if math.isinf(remaining)
                            else max(1.0, min(_GET_STREAM_MAX_DURATION_SECONDS, remaining))
                        )
                        try:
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
                                timeout=stream_timeout,
                            ) as resp:
                                verify_attachment_account()
                                verify_recovery_owner()
                                if resp.status_code in {401, 403}:
                                    channel_valid = False
                                    mark_http_unhealthy()
                                    invalidate_shell_config_cache(account_key)
                                    auth_err = ProcessSessionAuthError(
                                        f"processSession GET stream rejected authentication (HTTP {resp.status_code})",
                                        status_code=resp.status_code,
                                    )
                                    early_auth_error = auth_err
                                    await queue.put(auth_err)
                                    return
                                if resp.status_code == 400:
                                    channel_valid = False
                                    mark_http_unhealthy()
                                    invalidate_shell_config_cache(account_key)
                                    if sid_failure is None:
                                        sid_failure = RuntimeError("processSession GET stream failed (HTTP 400)")
                                    await recover_channel(sid_failure)
                                    continue
                                if resp.status_code in {408, 429, 500, 502, 503, 504}:
                                    logger.warning(
                                        "process_session poll_retry request=%s status=%d aid=%d",
                                        req_uuid,
                                        resp.status_code,
                                        last_seq,
                                    )
                                    await retry_poll(resp.headers.get("Retry-After"))
                                    continue
                                if resp.status_code != 200:
                                    channel_valid = False
                                    await queue.put(
                                        RuntimeError(f"processSession GET stream failed (HTTP {resp.status_code})")
                                    )
                                    return
                                get_connected.set()
                                chunk_iter = resp.aiter_content().__aiter__()
                                while True:
                                    rem_chunk = reader_deadline - time.monotonic()
                                    if rem_chunk <= 0:
                                        await queue.put(asyncio.TimeoutError("processSession GET stream timed out"))
                                        return
                                    idle_timeout = (
                                        _GET_STREAM_IDLE_TIMEOUT_SECONDS
                                        if math.isinf(rem_chunk)
                                        else max(1.0, min(_GET_STREAM_IDLE_TIMEOUT_SECONDS, rem_chunk))
                                    )
                                    try:
                                        raw_chunk = await asyncio.wait_for(chunk_iter.__anext__(), timeout=idle_timeout)
                                    except StopAsyncIteration:
                                        break
                                    except asyncio.TimeoutError:
                                        logger.warning(
                                            "process_session poll_idle_reconnect request=%s aid=%d",
                                            req_uuid,
                                            last_seq,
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
                                            if sequence is not None and sequence <= last_seq:
                                                continue
                                            payload = item[1]
                                            if payload in (["close"], ["stop"]):
                                                channel_valid = False
                                                await queue.put(None)
                                                return
                                            if isinstance(payload, dict) and "__sm__" in payload:
                                                if recovered_cid is not None and not recovery_identity_confirmed:
                                                    assert sid_failure is not None
                                                    raise sid_failure
                                                terminal_observed = True
                                                status_blob = json.dumps(payload["__sm__"], ensure_ascii=False)
                                                if '"error"' in status_blob:
                                                    invalidate_shell_config_cache(account_key)
                                                    await queue.put(
                                                        RuntimeError(
                                                            f"processSession upstream error: {status_blob[:240]}"
                                                        )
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
                                                frame = parse_process_session_frame(raw_pb)
                                                if recovered_cid is not None:
                                                    if (
                                                        (frame.cid is not None and frame.cid != recovered_cid)
                                                        or (
                                                            frame.rid is not None
                                                            and recovered_rid is not None
                                                            and frame.rid != recovered_rid
                                                        )
                                                        or (
                                                            frame.rcid is not None
                                                            and recovered_rcid is not None
                                                            and frame.rcid != recovered_rcid
                                                        )
                                                    ):
                                                        if frame.cid and frame.cid != recovered_cid:
                                                            observe_upstream_identity(
                                                                ProcessSessionChunk(cid=frame.cid, rid=frame.rid)
                                                            )
                                                        assert sid_failure is not None
                                                        raise sid_failure
                                                    if frame.cid == recovered_cid:
                                                        recovery_identity_confirmed = True
                                                    if not recovery_identity_confirmed and (
                                                        frame.text or frame.thoughts or frame.continuation_token
                                                    ):
                                                        assert sid_failure is not None
                                                        raise sid_failure
                                                    if frame.rid is not None:
                                                        recovered_rid = frame.rid
                                                    if frame.rcid is not None:
                                                        recovered_rcid = frame.rcid
                                                    for previous, incoming in (
                                                        (best_text, frame.text),
                                                        (best_thoughts, frame.thoughts),
                                                    ):
                                                        if (
                                                            previous
                                                            and incoming
                                                            and (
                                                                not (
                                                                    incoming.startswith(previous)
                                                                    or previous.startswith(incoming)
                                                                )
                                                                or (
                                                                    frame.continuation_token
                                                                    and len(incoming) < len(previous)
                                                                )
                                                            )
                                                        ):
                                                            assert sid_failure is not None
                                                            raise sid_failure
                                                # Acknowledge only a decoded frame, not partial bytes.
                                                if sequence is not None:
                                                    last_seq = sequence
                                                    saw_progress = True
                                                    poll_failures = 0
                                                if (
                                                    continuation is not None
                                                    and recovered_cid is None
                                                    and frame.cid
                                                    and frame.cid != continuation[0]
                                                ):
                                                    observe_upstream_identity(
                                                        ProcessSessionChunk(
                                                            cid=frame.cid, rid=frame.rid, rcid=frame.rcid
                                                        )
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
                                                    cid = frame.cid
                                                    server_cid_observed = True
                                                if frame.rid:
                                                    r_id = frame.rid
                                                if frame.rcid:
                                                    rcid = frame.rcid
                                                prior_content = (best_text, best_thoughts)
                                                if frame.text and not (
                                                    recovered_cid is not None and best_text.startswith(frame.text)
                                                ):
                                                    best_text = frame.text
                                                if frame.thoughts and not (
                                                    recovered_cid is not None
                                                    and best_thoughts.startswith(frame.thoughts)
                                                ):
                                                    best_thoughts = frame.thoughts
                                                if frame.continuation_token:
                                                    cont_token = frame.continuation_token
                                                if cid and not identity_reported:
                                                    identity_reported = True
                                                    logger.info(
                                                        "process_session identity request=%s model=%s cid=%s",
                                                        req_uuid,
                                                        model,
                                                        cid,
                                                    )
                                                    observe_upstream_identity(
                                                        ProcessSessionChunk(
                                                            cid=cid, rid=r_id, rcid=rcid, continuation_token=cont_token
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
                                                    prior_content != (best_text, best_thoughts)
                                                    or bool(frame.continuation_token)
                                                    or (frame.is_final_candidate and not emitted_any_chunk)
                                                )
                                                if recovered_cid is not None:
                                                    emit = prior_content != (best_text, best_thoughts) or bool(
                                                        frame.continuation_token
                                                    )
                                                if emit:
                                                    emitted_any_chunk = True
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
                                                    terminal_observed = True
                                                    await queue.put(None)
                                                    return
                                            elif sequence is not None:
                                                last_seq = sequence
                                                saw_progress = True
                                                poll_failures = 0
                                                if payload == ["noop"]:
                                                    noop_streak += 1
                                                    if noop_started is None:
                                                        noop_started = time.monotonic()
                                                    elif (
                                                        noop_stall_seconds > 0
                                                        and noop_streak >= 6
                                                        and (time.monotonic() - noop_started) >= noop_stall_seconds
                                                    ):
                                                        elapsed_noop = time.monotonic() - noop_started
                                                        logger.warning(
                                                            "process_session noop_stall request=%s cid=%s noops=%d elapsed_s=%.1f",
                                                            req_uuid,
                                                            cid,
                                                            noop_streak,
                                                            elapsed_noop,
                                                        )
                                                        await queue.put(
                                                            asyncio.TimeoutError(
                                                                "processSession stalled with noop keepalives and no server activity"
                                                            )
                                                        )
                                                        return
                                verify_attachment_account()
                                verify_recovery_owner()
                            verify_attachment_account()
                            verify_recovery_owner()
                        except RequestException as error:
                            mark_http_unhealthy()
                            verify_attachment_account()
                            # GET observes the accepted turn. Reconnect the same SID/AID;
                            # neither a poll timeout nor a reset justifies a new Prompt.
                            if int(error.code) not in {5, 6, 7, 18, 28, 35, 52, 55, 56, 92}:
                                raise
                            logger.warning(
                                "process_session poll_reconnect request=%s code=%d aid=%d",
                                req_uuid,
                                error.code,
                                last_seq,
                            )
                            await retry_poll()
                            continue
                        if not saw_progress:
                            # A successful empty poll/partial batch does not close the turn.
                            # Only an explicit close, terminal status, or continuation does.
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

            now_mono = time.monotonic()
            deadline = now_mono + timeout
            generation_deadline = deadline
            prompt_ready.set()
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
                            (time.monotonic() - started) * 1000,
                        )
                    emitted_any_content = True
                yield item
            if not terminal_observed:
                raise ProcessSessionUncertainError("processSession response ended before verified completion")
            if not emitted_any_content:
                raise ProcessSessionEmptyOutputError("processSession stream completed without output")
            logger.info(
                "process_session completed request=%s elapsed_ms=%d", req_uuid, (time.monotonic() - started) * 1000
            )
        except asyncio.CancelledError as error:
            if prompt_submitted and not terminal_observed:
                setattr(error, "process_session_uncertain", True)
                setattr(error, "process_session_cid", cid)
            raise
        except Exception as error:
            _passthrough: tuple[type[BaseException], ...] = (
                ProcessSessionAttachmentError,
                ProcessSessionContinuationRejectedError,
            )
            if not prompt_submitted:
                _passthrough = (*_passthrough, ProcessSessionAuthError)
            if sid_failure is not None and not terminal_observed and not isinstance(error, _passthrough):
                raise ProcessSessionUncertainError(str(sid_failure)) from error
            if (
                prompt_submitted
                and not terminal_observed
                and not isinstance(error, (*_passthrough, ProcessSessionUncertainError))
            ):
                raise ProcessSessionUncertainError(str(error)) from error
            raise
        finally:
            if reader_task is not None and not reader_task.done():
                reader_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait_for(reader_task, timeout=1.0)
            # Closing an observation must not cancel an accepted generation
            # whose terminal outcome remains unknown, including after recovery.
            if channel_valid and (terminal_observed or not prompt_submitted):
                end_ofs = "2" if (uploaded_files or prompt_submitted) else "1"
                for terminate in (False, True):
                    with suppress(Exception):
                        rid_counter += 1
                        params = {
                            "VER": "8",
                            "gsessionid": gsessionid,
                            "SID": sid,
                            "RID": str(rid_counter),
                            "zx": _rand_zx(),
                        }
                        options: dict[str, Any] = {"params": params, "timeout": 1.5}
                        if terminate:
                            params["TYPE"] = "terminate"
                            content_type = "text/plain;charset=UTF-8"
                        else:
                            params.update({"AID": str(last_seq), "t": "1"})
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
