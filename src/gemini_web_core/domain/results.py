"""Stable, serializable success and failure contracts for agent-facing workflows."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Generic, TypeVar

from .artifacts import ArtifactResultData
from .conversations import CleanupObservation


class DomainErrorCode(str, Enum):
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
    CAPABILITY_UNAVAILABLE = "CAPABILITY_UNAVAILABLE"
    UPSTREAM_REJECTED = "UPSTREAM_REJECTED"
    UPSTREAM_CHANGED = "UPSTREAM_CHANGED"
    NETWORK_ERROR = "NETWORK_ERROR"
    RATE_LIMITED = "RATE_LIMITED"
    TIMED_OUT = "TIMED_OUT"
    CANCELLED = "CANCELLED"
    ARTIFACT_NOT_RETURNED = "ARTIFACT_NOT_RETURNED"
    ARTIFACT_SAVE_FAILED = "ARTIFACT_SAVE_FAILED"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class OperationState(str, Enum):
    ACCEPTED = "accepted"
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    PARTIAL = "partial"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    FAILED = "failed"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class DomainError:
    code: DomainErrorCode
    message: str
    retryable: bool = False
    suggested_action: str | None = None
    diagnostic_id: str | None = None


@dataclass(frozen=True)
class DomainWarning:
    code: str
    message: str
    suggested_action: str | None = None


@dataclass(frozen=True)
class ResultMeta:
    request_id: str
    operation_state: OperationState
    observed_at: str
    requested_backend: str | None = None
    effective_backend: str | None = None
    verification_status: str = "not_applicable"
    diagnostic_id: str | None = None
    details: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        operation_state: OperationState,
        *,
        request_id: str | None = None,
        observed_at: str | None = None,
        requested_backend: str | None = None,
        effective_backend: str | None = None,
        verification_status: str = "not_applicable",
        diagnostic_id: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> ResultMeta:
        return cls(
            request_id=request_id or new_request_id(),
            operation_state=operation_state,
            observed_at=observed_at or datetime.now(timezone.utc).isoformat(),
            requested_backend=requested_backend,
            effective_backend=effective_backend,
            verification_status=verification_status,
            diagnostic_id=diagnostic_id,
            details=dict(details or {}),
        )


@dataclass(frozen=True, kw_only=True)
class InlineMediaArtifactData(ArtifactResultData):
    """A saved media result with its original operation and cleanup evidence."""

    operation_id: str
    cleanup: CleanupObservation | None = None


T = TypeVar("T")
_USE_RESULT_DATA = object()


@dataclass(frozen=True)
class DomainResult(Generic[T]):
    ok: bool
    data: T | None
    error: DomainError | None
    warnings: tuple[DomainWarning, ...]
    meta: ResultMeta

    def __post_init__(self) -> None:
        if self.ok and self.error is not None:
            raise ValueError("successful DomainResult cannot contain an error")
        if not self.ok and self.error is None:
            raise ValueError("failed DomainResult requires an error")
        failed_states = {
            OperationState.FAILED,
            OperationState.TIMED_OUT,
            OperationState.CANCELLED,
            OperationState.UNAVAILABLE,
        }
        if self.ok and self.meta.operation_state in failed_states:
            raise ValueError("successful DomainResult cannot use a failure operation state")
        if not self.ok and self.meta.operation_state not in failed_states:
            raise ValueError("failed DomainResult requires a failure operation state")
        if self.error is not None and self.error.diagnostic_id != self.meta.diagnostic_id:
            raise ValueError("error and result metadata diagnostic IDs must match")

    @classmethod
    def success(
        cls,
        data: T | None = None,
        *,
        operation_state: OperationState = OperationState.COMPLETED,
        warnings: Sequence[DomainWarning] = (),
        request_id: str | None = None,
        requested_backend: str | None = None,
        effective_backend: str | None = None,
        verification_status: str = "not_applicable",
        details: Mapping[str, Any] | None = None,
    ) -> DomainResult[T]:
        return cls(
            ok=True,
            data=data,
            error=None,
            warnings=tuple(warnings),
            meta=ResultMeta.create(
                operation_state,
                request_id=request_id,
                requested_backend=requested_backend,
                effective_backend=effective_backend,
                verification_status=verification_status,
                details=details,
            ),
        )

    @classmethod
    def failure(
        cls,
        code: DomainErrorCode,
        message: str,
        *,
        data: T | None = None,
        retryable: bool = False,
        suggested_action: str | None = None,
        operation_state: OperationState = OperationState.FAILED,
        warnings: Sequence[DomainWarning] = (),
        request_id: str | None = None,
        diagnostic_id: str | None = None,
        requested_backend: str | None = None,
        effective_backend: str | None = None,
        verification_status: str = "not_applicable",
        details: Mapping[str, Any] | None = None,
    ) -> DomainResult[T]:
        error = DomainError(
            code=code,
            message=message,
            retryable=retryable,
            suggested_action=suggested_action,
            diagnostic_id=diagnostic_id,
        )
        return cls(
            ok=False,
            data=data,
            error=error,
            warnings=tuple(warnings),
            meta=ResultMeta.create(
                operation_state,
                request_id=request_id,
                diagnostic_id=diagnostic_id,
                requested_backend=requested_backend,
                effective_backend=effective_backend,
                verification_status=verification_status,
                details=details,
            ),
        )

    @property
    def error_code(self) -> str | None:
        return self.error.code.value if self.error is not None else None

    @property
    def operation_state(self) -> str:
        return self.meta.operation_state.value

    @property
    def retryable(self) -> bool:
        return bool(self.error and self.error.retryable)

    @property
    def suggested_action(self) -> str | None:
        return self.error.suggested_action if self.error is not None else None

    def to_dict(self, *, data: Any = _USE_RESULT_DATA) -> dict[str, Any]:
        public_data = self.data if data is _USE_RESULT_DATA else data
        return {
            "ok": self.ok,
            "data": _json_safe(public_data),
            "error": _json_safe(self.error),
            "warnings": [_json_safe(warning) for warning in self.warnings],
            "meta": _json_safe(self.meta),
        }


def new_request_id() -> str:
    return f"req_{uuid.uuid4().hex}"


def new_diagnostic_id() -> str:
    return f"diag_{uuid.uuid4().hex}"


def new_operation_id() -> str:
    """Return one opaque high-entropy handle for a started long operation."""
    return f"op_{uuid.uuid4().hex}"


_WEB_AUTH_REASONS = {
    "BROWSER_COOKIE_ACCESS_DENIED": (
        "The host denied this process access to the browser's Cookie storage.",
        "Allow the app running MCP to read the intended browser profile, then retry.",
    ),
    "BROWSER_COOKIE_ACCESS_TIMEOUT": (
        "Browser Cookie access timed out while waiting for system authorization.",
        "Complete the browser storage permission prompt, then retry.",
    ),
    "BROWSER_COOKIE_DEPENDENCY_MISSING": (
        "The browser Cookie reader is missing from this MCP installation.",
        "Install gemini-web-mcp with the browser extra, then restart the MCP host.",
    ),
    "BROWSER_COOKIE_AUTO_LOAD_DISABLED": (
        "Browser Cookie autoload is disabled and no Web session is configured.",
        "Enable GEMINI_BROWSER_AUTO_LOAD in the MCP environment or configure a valid Web Cookie.",
    ),
    "BROWSER_COOKIE_NOT_FOUND": (
        "No Gemini Web session Cookie was found in the readable browser profiles.",
        "Check the signed-in browser profile or configure a valid Web Cookie.",
    ),
    "BROWSER_COOKIE_ACCOUNT_MISMATCH": (
        "Browser Cookie discovery did not find the bound Gemini account.",
        "Use the browser profile for the original account.",
    ),
    "BROWSER_COOKIE_AUTH_REJECTED": (
        "Google rejected the Gemini session read from the browser.",
        "Check the Gemini sign-in state in the intended browser profile.",
    ),
    "BROWSER_COOKIE_AUTH_UNVERIFIED": (
        "The browser's Gemini session could not be verified.",
        "Check the connection and the Gemini sign-in state in the intended browser profile.",
    ),
    "BROWSER_COOKIE_ACCESS_FAILED": (
        "The browser's Cookie storage could not be read.",
        "Check browser profile access with gemini_list_browser_cookie_profiles.",
    ),
    "GEMINI_SESSION_REJECTED": (
        "Google did not accept the configured Gemini Web session.",
        "Check the Gemini sign-in state in the intended browser profile.",
    ),
    "GEMINI_SESSION_UNVERIFIED": (
        "The configured Gemini Web session could not be verified.",
        "Check the connection and the Gemini sign-in state in the intended browser profile.",
    ),
}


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
    return bool(_HTTP_RATE_LIMIT.search(str(error)))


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


# Ordered text/legacy-code rules; first match wins, mirroring the original ladder.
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


def _classify_exception(
    error: BaseException,
) -> _Classification:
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

    legacy_code = str(getattr(error, "code", "")).upper()
    error_text = str(error).lower()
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


def _json_safe(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if is_dataclass(value) and not isinstance(value, type):
        output = {}
        for item in fields(value):
            if item.name.startswith("_") or item.metadata.get("domain_exclude"):
                continue
            output[item.name] = _json_safe(getattr(value, item.name))
        return output
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _json_safe(value.to_dict())
    return None
