"""Shell config caching, attachment uploads, and model helpers for processSession."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import hashlib
import logging
import math
import os
import random
import string
import time
from pathlib import Path
from typing import Any
import uuid
import weakref

from ..constants import (
    resolve_thinking_level_id,
    resolve_thinking_mode_id,
)
from ..infrastructure.rpc_contracts import process_session_file_attachment
from .process_session_http_pool import (
    borrow_process_session_http,
    invalidate_process_session_http_pool,
)
from .process_session_protocol import (
    GEMINI_ORIGIN,
    PS_CONTINUATION_PREFIX,
    ProcessSessionAttachmentError,
    ProcessSessionAttachmentScopeChanged,
    ProcessSessionAuthError,
    ProcessSessionFile,
    _LANGUAGE_TAG_RE,
    _accept_language_header,
    extract_process_session_api_key,
    extract_process_session_server_token,
)

logger = logging.getLogger(__name__)
_sdk_upload_file: Any = None


def _get_sdk_upload_file() -> Any:
    if _sdk_upload_file is not None:
        return _sdk_upload_file
    from gemini_webapi.utils.upload_file import upload_file

    return upload_file


_DEFAULT_PS_MODELS = frozenset({"auto", "helium", "neon", "carbon"})
_SHELL_CONFIG_TTL_SECONDS = 1800.0
_TRANSIENT_TRANSPORT_CODES = frozenset({5, 6, 7, 18, 28, 35, 52, 55, 56, 92})

_MODEL_IDS: dict[str, str] = {
    "auto": "1d44b34bcaa1c04d",
    "helium": "56fdd199312815e2",
    "hydrogen": "56fdd199312815e2",
    "neon": "797f3d0293f288ad",
    "carbon": "95a4c0abcba24364",
}

_SHELL_CONFIG_CACHE: dict[str, tuple[str, str | None, float]] = {}
_API_KEY_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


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


_PROCESS_SESSION_ATTACHMENT_MIME_TYPES: dict[str, str] = {
    ".txt": "text/plain",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".pdf": "application/pdf",
}
_HELIUM_ALIASES = frozenset(
    "helium hydrogen gemini-4-helium gemini-4-hydrogen gemini-helium gemini-hydrogen 氦 gemini-氦 氢 gemini-氢".split()
)


def _process_session_attachment_mime_type(path: str | Path) -> str | None:
    """Resolve supported MIME type for processSession attachments."""
    return _PROCESS_SESSION_ATTACHMENT_MIME_TYPES.get(Path(path).suffix.lower())


def supports_process_session_files(files: list[str]) -> bool:
    """Check whether all files use MIME types supported by native Chat."""
    return all(_process_session_attachment_mime_type(path) is not None for path in files)


def _expected_psid_hash() -> str | None:
    psid = (os.environ.get("GEMINI_PSID") or "").strip()
    return hashlib.sha256(psid.encode("utf-8")).hexdigest() if psid else None


def _client_psid_hash(client: Any) -> str | None:
    cookies = getattr(client, "cookies", None)
    if not isinstance(cookies, Mapping):
        return None
    psid = str(cookies.get("__Secure-1PSID") or "").strip()
    return hashlib.sha256(psid.encode("utf-8")).hexdigest() if psid else None


def _assert_attachment_scope(
    client: Any,
    *,
    expected_account: str | None = None,
    expected_session: Any = None,
    expected_push_id: Any = None,
) -> None:
    if getattr(client, "_running", True) is False:
        raise ProcessSessionAttachmentScopeChanged("Chat session closed before dispatch.")
    if expected_session is not None and getattr(client, "_live_client", None) is not expected_session:
        raise ProcessSessionAttachmentScopeChanged("Chat session changed before dispatch.")
    if expected_push_id is not None and getattr(client, "push_id", None) != expected_push_id:
        raise ProcessSessionAttachmentScopeChanged("Chat push_id changed before dispatch.")
    actual_hash = _client_psid_hash(client)
    if expected_account and (not actual_hash or actual_hash != expected_account):
        raise ProcessSessionAttachmentScopeChanged("Chat account changed before dispatch.")
    expected_env_hash = _expected_psid_hash()
    if expected_env_hash and (not actual_hash or actual_hash != expected_env_hash):
        raise ProcessSessionAttachmentScopeChanged("Chat account changed before dispatch.")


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
        if (
            not owner
            or current_account_key() != owner
            or not getattr(client, "_running", False)
            or not isinstance(push_id, str)
            or not push_id
            or len(push_id) > 512
            or any(c.isspace() or ord(c) < 32 for c in push_id)
        ):
            raise ProcessSessionAttachmentScopeChanged("Chat attachment account or client changed.")
        _assert_attachment_scope(
            client,
            expected_account=owner,
            expected_session=session,
            expected_push_id=push_id,
        )
        try:
            from gemini_webapi.constants import AccountStatus
        except ImportError:
            AccountStatus = None  # type: ignore[assignment]
        if AccountStatus is not None and getattr(client, "account_status", None) == AccountStatus.UNAUTHENTICATED:
            raise ProcessSessionAttachmentError("Chat attachment upload requires an authenticated Gemini session.")

    upload_fn = _get_sdk_upload_file()
    uploaded = []
    for path in files:
        verify_owner()
        try:
            reference = await upload_fn(Path(path), client=session, push_id=push_id)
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
        mime_type = _process_session_attachment_mime_type(path) or "text/plain"
        attachment_id = str(uuid.uuid4())
        try:
            process_session_file_attachment(
                reference,
                filename,
                attachment_id=attachment_id,
                mime_type=mime_type,
            )
        except ValueError:
            raise ProcessSessionAttachmentError("Chat attachment upload could not be verified.") from None
        uploaded.append(ProcessSessionFile(reference, filename, attachment_id, mime_type=mime_type))
    return tuple(uploaded)


def process_session_enabled() -> bool:
    return os.environ.get("GEMINI_API_PROCESS_SESSION", "1").strip().lower() not in {"0", "false", "no", "off"}


def process_session_models() -> frozenset[str]:
    raw = os.environ.get("GEMINI_API_PROCESS_SESSION_MODELS", "").strip()
    if not raw:
        return _DEFAULT_PS_MODELS
    alias_map = {"hydrogen": "helium", "argon": "carbon"}
    parsed = frozenset(
        alias_map.get(item.strip().lower(), item.strip().lower()) for item in raw.split(",") if item.strip()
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
    token = str(metadata[3])[len(PS_CONTINUATION_PREFIX) :]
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
            if normalized in _HELIUM_ALIASES and any(
                token in name or token in desc for token in ("helium", "hydrogen", "氦", "氢")
            ):
                return mid
            if normalized in {"neon", "carbon", "argon"} and (normalized in name or normalized in desc):
                return mid
    if normalized in _MODEL_IDS:
        return _MODEL_IDS[normalized]
    if normalized in _HELIUM_ALIASES:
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
        from curl_cffi.requests.exceptions import RequestException
        from ..client_manager import get_configured_proxy

        pool_key = f"{account_key}:{_cookie_fingerprint(cookies)}:{get_configured_proxy() or ''}"
        max_attempts = 3
        resp: Any = None
        for attempt in range(max_attempts):
            retry_cause = ""
            async with borrow_process_session_http(
                AsyncSession, lambda: _session_kwargs(cookies), pool_key=pool_key
            ) as (session, mark_unhealthy):
                try:
                    resp = await session.get(
                        f"{GEMINI_ORIGIN}/app",
                        headers={"Accept-Language": _accept_language_header(language)},
                        timeout=20,
                    )
                except Exception as error:
                    mark_unhealthy()
                    is_transient = isinstance(error, (TimeoutError, ConnectionError)) or (
                        isinstance(error, RequestException)
                        and int(getattr(error, "code", 0)) in _TRANSIENT_TRANSPORT_CODES
                    )
                    if not is_transient or attempt == max_attempts - 1:
                        raise
                    retry_cause = f"error_type={type(error).__name__} code={int(getattr(error, 'code', 0))}"
                else:
                    if resp.status_code in {401, 403}:
                        mark_unhealthy()
                        invalidate_shell_config_cache(account_key)
                        raise ProcessSessionAuthError(
                            f"Gemini web app shell rejected authentication (HTTP {resp.status_code})",
                            status_code=resp.status_code,
                        )
                    if resp.status_code in {500, 502, 503, 504}:
                        mark_unhealthy()
                        if attempt == max_attempts - 1:
                            raise RuntimeError(f"Failed to fetch Gemini web app shell (HTTP {resp.status_code})")
                        retry_cause = f"status={resp.status_code}"
                    elif resp.status_code != 200:
                        mark_unhealthy()
                        raise RuntimeError(f"Failed to fetch Gemini web app shell (HTTP {resp.status_code})")
                    else:
                        break
            delay = (
                0.0
                if os.environ.get("PYTEST_CURRENT_TEST")
                else min(0.4 * (2**attempt) + random.uniform(0.0, 0.2), 2.0)
            )
            logger.warning(
                "process_session shell_config_retry attempt=%d %s backoff_s=%.3f",
                attempt + 1,
                retry_cause,
                delay,
            )
            if delay > 0:
                await asyncio.sleep(delay)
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


def _resolve_model_params(
    client: Any,
    model: str,
    thinking_level: str,
) -> tuple[str, int, int]:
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
    return model_id, model_number, level_id
