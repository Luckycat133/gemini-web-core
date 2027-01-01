"""Framing, continuation, and model-resolution helpers for processSession."""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Mapping
from typing import Any

from curl_cffi.requests import Cookies

from ..client_manager import get_configured_proxy
from .process_session_protocol import (
    PS_CONTINUATION_PREFIX,
    _LANGUAGE_TAG_RE,
    _accept_language_header,
)

logger = logging.getLogger(__name__)

_DEFAULT_PS_MODELS = frozenset({"auto", "helium", "neon", "carbon"})

_MODEL_IDS: dict[str, str] = {
    "auto": "1d44b34bcaa1c04d",
    "helium": "56fdd199312815e2",
    "hydrogen": "56fdd199312815e2",
    "neon": "797f3d0293f288ad",
    "carbon": "95a4c0abcba24364",
}


def process_session_enabled() -> bool:
    return os.environ.get("GEMINI_API_PROCESS_SESSION", "").strip().lower() in {"1", "true", "yes", "on"}


def process_session_models() -> frozenset[str]:
    raw = os.environ.get("GEMINI_API_PS_MODELS", "").strip()
    if not raw:
        return _DEFAULT_PS_MODELS
    models = {item.strip().lower() for item in raw.split(",") if item.strip()}
    return frozenset(models) if models else _DEFAULT_PS_MODELS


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
    if not cid or not token:
        return None
    return (cid, token)


def _noop_stall_timeout_seconds() -> float:
    raw = os.environ.get("GEMINI_API_PS_NOOP_STALL_SECONDS", "").strip()
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    if not math.isfinite(value):
        return 0.0
    return value if value > 0 else 0.0


def _resolve_process_session_language() -> str:
    raw = _accept_language_header("en-US")
    primary = raw.split(",", 1)[0].split(";", 1)[0].strip()
    return primary if _LANGUAGE_TAG_RE.match(primary) else "en-US"


def _resolve_model_id(client: Any, model: str | None) -> str:
    normalized = (model or "helium").strip().lower()
    if normalized in {"argon", "gemini-argon", "gemini-4-argon"}:
        normalized = "carbon"
    elif normalized in {"hydrogen", "氢", "gemini-4-hydrogen", "gemini-氢"}:
        normalized = "helium"

    registry = getattr(client, "_model_registry", None) if client is not None else None
    if isinstance(registry, Mapping):
        for key, entry in registry.items():
            key_norm = str(key or "").strip().lower()
            entry_name = str(getattr(entry, "model_name", "") or "").strip().lower()
            entry_display = str(getattr(entry, "display_name", "") or "").strip().lower()
            entry_id = str(getattr(entry, "model_id", "") or "").strip()
            if entry_id and normalized in {key_norm, entry_name, entry_display}:
                return entry_id

    if normalized in _MODEL_IDS:
        return _MODEL_IDS[normalized]
    for family in ("helium", "neon", "carbon", "auto"):
        if normalized == f"gemini-4-{family}" or normalized.endswith(f"-{family}"):
            return _MODEL_IDS[family]
    if normalized.startswith("gemini-"):
        return _MODEL_IDS["neon"]
    return _MODEL_IDS["auto"]


def _session_kwargs(client: Any, *, timeout: float | None = None) -> dict[str, Any]:
    from .. import client_manager

    kwargs: dict[str, Any] = {"impersonate": "chrome"}
    if isinstance(client, Mapping):
        kwargs["cookies"] = Cookies(dict(client))
        proxy = None
    else:
        cookies = getattr(client, "cookies", None)
        if isinstance(cookies, Mapping):
            kwargs["cookies"] = Cookies(dict(cookies))
        proxy = getattr(client, "proxy", None)
    if not proxy:
        try:
            resolver = getattr(client_manager, "get_configured_proxy", get_configured_proxy)
            proxy = resolver()
        except Exception as exc:
            logger.debug("Failed to resolve configured proxy for processSession: %s", exc)
            proxy = None
    if proxy:
        kwargs["proxy"] = proxy
    if timeout is not None and timeout > 0:
        kwargs["timeout"] = timeout
    return kwargs
