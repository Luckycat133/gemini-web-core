"""Static cookie metadata, redaction, and probe helpers for CookieManager."""

from __future__ import annotations

import logging
import os
from typing import Any, Dict

from .cookie_types import (
    _GEMINI_SECURE_SESSION_COOKIE,
    _GEMINI_SESSION_COOKIE,
    _GOOGLE_ACCOUNTS_COOKIE,
    _GOOGLE_CHALLENGE_COOKIE,
)

logger = logging.getLogger(__name__)


def load_extra_cookies_from_env(psid: str = "", psidts: str = "") -> Dict[str, str]:
    cookies: Dict[str, str] = {}
    if psid:
        cookies["__Secure-1PSID"] = psid
    if psidts:
        cookies["__Secure-1PSIDTS"] = psidts
    psidcc = os.environ.get("GEMINI_PSIDCC", "")
    if psidcc:
        cookies["__Secure-1PSIDCC"] = psidcc
    return cookies


def google_cookie_names() -> set[str]:
    return {
        "__Secure-1PSID",
        "__Secure-1PSIDTS",
        "__Secure-1PSIDCC",
        "__Secure-1PAPISID",
        "__Secure-3PSID",
        "__Secure-3PSIDTS",
        "__Secure-3PSIDCC",
        "__Secure-3PAPISID",
        "__Secure-BUCKET",
        "SID",
        "SIDCC",
        "HSID",
        "SSID",
        "APISID",
        "SAPISID",
        "NID",
        "AEC",
        _GOOGLE_CHALLENGE_COOKIE,
        "COMPASS",
        "GCL_AW_P",
        "SEARCH_SAMESITE",
        "_ga",
        "_ga_BF8Q35BMLM",
        "_ga_WC57KJ50ZZ",
        "_gcl_au",
        "S",
        "SNID",
        _GOOGLE_ACCOUNTS_COOKIE,
        _GEMINI_SESSION_COOKIE,
        _GEMINI_SECURE_SESSION_COOKIE,
    }


def redact_log_text(text: str) -> str:
    """Redact raw cookie values before logging."""
    if not text:
        return text
    redacted = text
    for cookie_name in ("__Secure-1PSID", "__Secure-1PSIDTS", "__Secure-1PSIDCC"):
        marker = f"{cookie_name}="
        if marker in redacted:
            parts: list[str] = []
            for segment in redacted.split(marker):
                if not parts:
                    parts.append(segment)
                    continue
                sep_idx = next(
                    (i for i, ch in enumerate(segment) if ch in ";& \t\r\n'\""),
                    len(segment),
                )
                parts.append("<redacted>" + segment[sep_idx:])
            redacted = marker.join(parts)
    return redacted


def browser_auth_reason(client: Any) -> str | None:
    from gemini_webapi.constants import AccountStatus

    status = getattr(client, "account_status", None)
    if status is None:
        return "BROWSER_COOKIE_AUTH_UNVERIFIED"
    if status != AccountStatus.AVAILABLE:
        return "BROWSER_COOKIE_AUTH_REJECTED"
    return None


async def probe_scheduled_registry_count(client: Any) -> int:
    try:
        from gemini_webapi.types import RPCData

        from .infrastructure.rpc_contracts import get_contract
        from .infrastructure.rpc_parsers import extract_rpc_bodies, parse_contract_body
    except ImportError as e:
        logger.warning("gemini_webapi 不可用，无法探测定时操作 registry error_type=%s", type(e).__name__)
        return 0

    previous_language = getattr(client, "language", None)
    try:
        contract = get_contract("scheduled.registry")
        client.language = "zh-CN"
        response = await client._batch_execute(
            [RPCData(contract.rpc_id, contract.build_payload())],
            source_path=contract.source_path,
            close_on_error=False,
        )
        bodies = extract_rpc_bodies(response.text, contract.rpc_id)
        parsed = parse_contract_body(contract, bodies[0] if bodies else [])
        return len(parsed.value) if isinstance(parsed.value, list) else 0
    except Exception as e:
        from .domain.results import classify_exception

        if classify_exception(e).error_code == "RATE_LIMITED":
            raise
        logger.debug("Chrome profile 定时操作 registry 探测失败 error_type=%s", type(e).__name__)
    finally:
        if previous_language:
            client.language = previous_language
    return 0
