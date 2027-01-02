"""Core domain result dataclasses, error codes, ID generators, and JSON serialization."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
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


_WEB_AUTH_REASONS: dict[str, tuple[str, str]] = {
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
