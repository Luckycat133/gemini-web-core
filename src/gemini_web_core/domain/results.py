"""Stable, serializable success and failure contracts for agent-facing workflows."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from typing import Any

from ..infrastructure.bard_error_codes import (
    classify_bard_error_code,
    extract_bard_error_code,
    strip_traceback_code_lines,
)
from .result_types import (  # noqa: F401
    DomainError as DomainError,
    DomainErrorCode as DomainErrorCode,
    DomainResult as DomainResult,
    DomainWarning as DomainWarning,
    InlineMediaArtifactData as InlineMediaArtifactData,
    OperationState as OperationState,
    ResultMeta as ResultMeta,
    T as T,
    _USE_RESULT_DATA as _USE_RESULT_DATA,
    _WEB_AUTH_REASONS as _WEB_AUTH_REASONS,
    _json_safe as _json_safe,
    new_diagnostic_id as new_diagnostic_id,
    new_operation_id as new_operation_id,
    new_request_id as new_request_id,
)


def result_from_exception(
    error: BaseException,
    *,
    logger: logging.Logger,
    operation: str,
    request_id: str | None = None,
) -> DomainResult[Any]:
    """Classify one exception and correlate failures without logging private text."""
    request_id = request_id or new_request_id()
    diagnostic_id = new_diagnostic_id()
    code, message, retryable, suggested_action, state = _classify_exception(error)
    details: dict[str, Any] = {"operation": operation}
    bard_code = extract_bard_error_code(error)
    if bard_code is not None:
        bard_info = classify_bard_error_code(bard_code)
        details["bard_error_code"] = bard_code
        details["bard_error_name"] = bard_info.name
        details["bard_error_bucket"] = bard_info.bucket
    if code == DomainErrorCode.RATE_LIMITED:
        try:
            from ..services.resilience import format_rate_limit_guidance, resolve_rate_limit_reset

            reset_info = resolve_rate_limit_reset(error)
            details.update({k: v for k, v in reset_info.items() if v is not None})
            legacy_code = str(getattr(error, "code", "")).upper()
            message, suggested_action = format_rate_limit_guidance(
                reset_info,
                generation_limited=legacy_code == "UPSTREAM_LIMIT_EXCEEDED",
            )
        except Exception:
            pass
    if code == DomainErrorCode.AUTH_REQUIRED:
        for attr_name in ("auth_reason", "browser_auth_reason"):
            reason = getattr(error, attr_name, None)
            if isinstance(reason, str) and reason in _WEB_AUTH_REASONS:
                details[attr_name] = reason
                description, suggested_action = _WEB_AUTH_REASONS[reason]
                message = description if attr_name == "auth_reason" else f"{message} {description}"
    logger.error(
        "Domain operation failed operation=%s request_id=%s diagnostic_id=%s error_type=%s code=%s",
        operation,
        request_id,
        diagnostic_id,
        type(error).__name__,
        code.value,
    )
    return DomainResult.failure(
        code,
        message,
        retryable=retryable,
        suggested_action=suggested_action,
        operation_state=state,
        request_id=request_id,
        diagnostic_id=diagnostic_id,
        verification_status="exception_classified",
        details=details,
    )


_Classification = tuple[DomainErrorCode, str, bool, str | None, OperationState]
_TextRule = tuple[Callable[[str, str], bool], _Classification]
_HTTP_RATE_LIMIT = re.compile(
    r"\b(?:http(?:/\d(?:\.\d)?)?\s*(?:status(?:\s+code)?\s*[:=]?\s*)?|status(?:\s+code)?\s*[:=]?\s*)429\b",
    re.IGNORECASE,
)


def _is_http_rate_limit(error: BaseException) -> bool:
    if any(
        cls.__name__ == "TemporarilyBlockedError" and cls.__module__.startswith("gemini_webapi.")
        for cls in type(error).__mro__
    ):
        return True
    for value in (getattr(error, "status_code", None), getattr(getattr(error, "response", None), "status_code", None)):
        if isinstance(value, int) and not isinstance(value, bool) and value == 429:
            return True
    return bool(_HTTP_RATE_LIMIT.search(strip_traceback_code_lines(str(error))))


def _exception_type_classification(error: BaseException) -> _Classification | None:
    if isinstance(error, asyncio.CancelledError):
        return (
            DomainErrorCode.CANCELLED,
            "The operation was cancelled.",
            True,
            "Retry the operation if it is still needed.",
            OperationState.CANCELLED,
        )
    if isinstance(error, TimeoutError):
        return (
            DomainErrorCode.TIMED_OUT,
            "The upstream operation timed out.",
            True,
            "Retry later if the request is still needed.",
            OperationState.TIMED_OUT,
        )
    if isinstance(error, PermissionError):
        return (
            DomainErrorCode.AUTH_REQUIRED,
            "Authentication is required for this operation.",
            False,
            "Load a valid Gemini Web cookie and retry.",
            OperationState.FAILED,
        )
    if isinstance(error, ValueError):
        return (
            DomainErrorCode.INVALID_ARGUMENT,
            "One or more arguments are invalid.",
            False,
            "Correct the arguments and retry.",
            OperationState.FAILED,
        )
    if isinstance(error, ConnectionError):
        return (
            DomainErrorCode.NETWORK_ERROR,
            "The upstream service could not be reached.",
            True,
            "Check network or proxy settings and retry.",
            OperationState.FAILED,
        )
    if _is_http_transport_error(error):
        return (
            DomainErrorCode.NETWORK_ERROR,
            "The upstream service could not be reached.",
            True,
            "Check network or proxy settings and retry.",
            OperationState.FAILED,
        )
    return None


def _is_http_transport_error(error: BaseException) -> bool:
    """Match transient HTTP/curl transport exceptions without masking 4xx or timeouts."""
    error_text = str(error).lower()
    if "timeout" in error_text or "timed out" in error_text:
        return False
    status_code = getattr(error, "status_code", None)
    if status_code is None:
        status_code = getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(status_code, int) and not isinstance(status_code, bool) and 400 <= status_code < 500:
        return False
    for cls in type(error).__mro__:
        mod = getattr(cls, "__module__", "") or ""
        if cls.__name__ in {"HTTPError", "RequestsError", "RequestError", "TransportError", "CurlError"} and (
            mod.startswith(("curl_cffi", "httpx", "httpx2", "urllib3", "aiohttp"))
        ):
            return True
    return False


def _matches_no_cookie(legacy_code: str, error_text: str) -> bool:
    return legacy_code == "NO_COOKIE" or (
        ("psid" in error_text or "cookie" in error_text) and ("not set" in error_text or "missing" in error_text)
    )


def _matches_invalid_cookie(legacy_code: str, error_text: str) -> bool:
    return legacy_code in {"INVALID_COOKIE", "AUTH_EXPIRED"} or (
        ("cookie" in error_text or "psid" in error_text)
        and any(marker in error_text for marker in ("invalid", "expired", "rejected"))
    )


def _matches_session_not_found(legacy_code: str, error_text: str) -> bool:
    return legacy_code == "SESSION_NOT_FOUND" or (
        "session" in error_text and ("not found" in error_text or "不存在" in error_text)
    )


def _matches_network_error(legacy_code: str, error_text: str) -> bool:
    return legacy_code == "NETWORK_ERROR" or any(
        marker in error_text
        for marker in (
            "network",
            "connection refused",
            "connection reset",
            "ssl_connect",
            "connection closed abruptly",
            "curl:",
            "empty reply",
            "recv failure",
            "send failure",
            "broken pipe",
            "could not resolve",
            "remote protocol",
            "proxy error",
        )
    )


def _matches_model_unavailable(legacy_code: str, error_text: str) -> bool:
    return legacy_code in {"MODEL_UNAVAILABLE", "CAPABILITY_UNAVAILABLE"} or (
        "model" in error_text and any(marker in error_text for marker in ("unavailable", "not available"))
    )


def _contains_any(error_text: str, *markers: str) -> bool:
    return any(marker in error_text for marker in markers)


_TEXT_CLASSIFICATION_RULES: tuple[_TextRule, ...] = (
    (
        (lambda code, text: code == "UPSTREAM_LIMIT_EXCEEDED"),
        (
            DomainErrorCode.RATE_LIMITED,
            "Gemini Web limited this request.",
            False,
            "Do not replay this request; quota fallback is considered for new queries only.",
            OperationState.FAILED,
        ),
    ),
    (
        _matches_no_cookie,
        (
            DomainErrorCode.AUTH_REQUIRED,
            "Gemini Web authentication is not configured.",
            False,
            "Use gemini_get_cookie_from_browser or configure GEMINI_PSID, then retry.",
            OperationState.FAILED,
        ),
    ),
    (
        (
            lambda code, text: (
                code in {"AUTH_REQUIRED", "UNAUTHORIZED"}
                or _contains_any(text, "authentication required", "not authenticated")
            )
        ),
        (
            DomainErrorCode.AUTH_REQUIRED,
            "Authentication is required for this operation.",
            False,
            "Load a valid Gemini Web cookie and retry.",
            OperationState.FAILED,
        ),
    ),
    (
        _matches_invalid_cookie,
        (
            DomainErrorCode.AUTH_EXPIRED,
            "Gemini Web authentication is invalid or expired.",
            False,
            "Restore access to the same Gemini Web account. Check any existing operation handle before resubmitting.",
            OperationState.FAILED,
        ),
    ),
    (
        _matches_session_not_found,
        (
            DomainErrorCode.SESSION_NOT_FOUND,
            "The requested session does not exist.",
            False,
            "Create a session with gemini_start_chat and use the returned ID.",
            OperationState.FAILED,
        ),
    ),
    (
        (lambda code, text: code in {"RATE_LIMIT", "RATE_LIMITED"} or "rate limit" in text),
        (
            DomainErrorCode.RATE_LIMITED,
            "The upstream service rate limit was reached.",
            True,
            "Wait before retrying or use a lower-cost model.",
            OperationState.FAILED,
        ),
    ),
    (
        (lambda code, text: "timeout" in text or "timed out" in text),
        (
            DomainErrorCode.TIMED_OUT,
            "The upstream operation timed out.",
            True,
            "Retry later or increase the operation timeout.",
            OperationState.TIMED_OUT,
        ),
    ),
    (
        _matches_network_error,
        (
            DomainErrorCode.NETWORK_ERROR,
            "The upstream service could not be reached.",
            True,
            "Check network or proxy settings and retry.",
            OperationState.FAILED,
        ),
    ),
    (
        _matches_model_unavailable,
        (
            DomainErrorCode.CAPABILITY_UNAVAILABLE,
            "The requested model or capability is unavailable.",
            False,
            "Choose an available model or inspect account capabilities.",
            OperationState.UNAVAILABLE,
        ),
    ),
    (
        (
            lambda code, text: (
                code == "UPSTREAM_CHANGED"
                or _contains_any(text, "upstream response changed", "response shape changed", "parse drift")
            )
        ),
        (
            DomainErrorCode.UPSTREAM_CHANGED,
            "The upstream response no longer matches the supported contract.",
            False,
            "Update the adapter or report the diagnostic ID.",
            OperationState.FAILED,
        ),
    ),
    (
        (lambda code, text: _contains_any(text, "upstream rejected", "forbidden", "permission denied")),
        (
            DomainErrorCode.UPSTREAM_REJECTED,
            "The upstream service rejected the operation.",
            False,
            "Check account permissions and request parameters before retrying.",
            OperationState.FAILED,
        ),
    ),
)


_BARD_BUCKET_TO_DOMAIN: dict[str, tuple[DomainErrorCode, str, OperationState]] = {
    "throttle_overload": (DomainErrorCode.RATE_LIMITED, "Gemini Web throttled this request", OperationState.FAILED),
    "transient_service": (
        DomainErrorCode.NETWORK_ERROR,
        "Gemini Web had a transient backend error",
        OperationState.FAILED,
    ),
    "quota_exhausted": (DomainErrorCode.RATE_LIMITED, "Gemini Web quota limit reached", OperationState.FAILED),
    "auth_expired": (
        DomainErrorCode.AUTH_EXPIRED,
        "Gemini Web authentication is invalid or expired",
        OperationState.FAILED,
    ),
    "activity_required": (
        DomainErrorCode.CAPABILITY_UNAVAILABLE,
        "Gemini Apps Activity must be enabled",
        OperationState.UNAVAILABLE,
    ),
    "session_evict": (
        DomainErrorCode.SESSION_NOT_FOUND,
        "Gemini Web session state expired or mismatched",
        OperationState.FAILED,
    ),
    "account_gate": (
        DomainErrorCode.UPSTREAM_REJECTED,
        "Account policy restricts this Gemini capability",
        OperationState.FAILED,
    ),
    "remy_runtime_error": (DomainErrorCode.INTERNAL_ERROR, "Gemini agent runtime failed", OperationState.FAILED),
}


def _bard_code_classification(error: BaseException) -> _Classification | None:
    bard_code = extract_bard_error_code(error)
    if bard_code is None:
        return None
    info = classify_bard_error_code(bard_code)
    mapped = _BARD_BUCKET_TO_DOMAIN.get(info.bucket)
    if mapped is None:
        return None
    domain_code, summary, op_state = mapped
    return (domain_code, f"{summary} ({info.name}).", info.retryable, info.action_hint, op_state)


def _classify_exception(error: BaseException) -> _Classification:
    if _is_http_rate_limit(error):
        return (
            DomainErrorCode.RATE_LIMITED,
            "The upstream service temporarily limited requests.",
            True,
            "Wait before retrying; keep the current account credentials.",
            OperationState.FAILED,
        )
    type_classification = _exception_type_classification(error)
    if type_classification is not None:
        return type_classification

    bard_classification = _bard_code_classification(error)
    if bard_classification is not None:
        return bard_classification

    legacy_code = str(getattr(error, "code", "")).upper()
    error_text = strip_traceback_code_lines(str(error)).lower()
    for matches, classification in _TEXT_CLASSIFICATION_RULES:
        if matches(legacy_code, error_text):
            return classification
    return (
        DomainErrorCode.INTERNAL_ERROR,
        "An internal error prevented the operation from completing.",
        False,
        "Retry once; if it persists, report the diagnostic ID.",
        OperationState.FAILED,
    )


def classify_exception(error: BaseException) -> DomainResult[None]:
    """Inspect the shared error taxonomy without logging or starting any request."""
    code, message, retryable, suggested_action, state = _classify_exception(error)
    return DomainResult.failure(
        code,
        message,
        retryable=retryable,
        suggested_action=suggested_action,
        operation_state=state,
        verification_status="exception_classified",
    )
