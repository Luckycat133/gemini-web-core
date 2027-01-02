"""Canonical Gemini Web BardErrorCode catalog and traceback-safe error extraction.

Mirrors live gemini.google.com frontend error-code buckets (boq104 WZb & 028_shared).
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

THROTTLE_OVERLOAD_CODES: frozenset[int] = frozenset({1088, 1095, 1155, 1159})
TRANSIENT_SERVICE_CODES: frozenset[int] = frozenset({1162, 1186})
QUOTA_EXHAUSTED_CODES: frozenset[int] = frozenset(
    {
        1023,
        1030,
        1031,
        1032,
        1036,
        1037,
        1053,
        1055,
        1056,
        1068,
        1069,
        1071,
        1075,
        1087,
        1093,
        1173,
    }
)
AUTH_EXPIRED_CODES: frozenset[int] = frozenset({1016})
ACTIVITY_REQUIRED_CODES: frozenset[int] = frozenset({1041})
SESSION_EVICT_CODES: frozenset[int] = frozenset({1050, 1097, 1156, 1157, 1174, 1181, 1185, 1196, 1281})
ACCOUNT_GATE_CODES: frozenset[int] = frozenset(
    {
        1033,
        1034,
        1035,
        1040,
        1042,
        1043,
        1044,
        1054,
        1057,
        1060,
        1061,
        1062,
        1063,
        1064,
        1065,
        1070,
        1214,
    }
)
REMY_RUNTIME_ERROR_CODES: frozenset[int] = frozenset({1171, 1208, 1209, 1211, 1285})

BARD_ERROR_NAMES: dict[int, str] = {
    1016: "UNAUTHENTICATED",
    1023: "AGENT_MODE_QUOTA_EXCEEDED",
    1030: "GENERATION_QUOTA_EXCEEDED",
    1031: "STORAGE_QUOTA_EXCEEDED",
    1032: "DRIVE_QUOTA_EXCEEDED",
    1033: "NOT_AVAILABLE_UNTRUSTED",
    1034: "SUPERVISED_ACCOUNT_RESTRICTED",
    1035: "MINOR_ACCOUNT_RESTRICTED",
    1036: "FILE_UPLOAD_QUOTA_EXCEEDED",
    1037: "THINKING_PROMPT_QUOTA_EXCEEDED",
    1040: "TOS_NOT_ACCEPTED",
    1041: "REQUIRES_ACTIVITY_ON",
    1042: "REQUIRES_ADVANCED",
    1043: "REQUIRES_ACTIVITY_OFF",
    1044: "REQUIRES_DMA52",
    1050: "MISMATCHED_BARD_MODE",
    1053: "VIDEO_QUOTA_EXCEEDED",
    1054: "SUPERVISED_FEATURE_RESTRICTED",
    1055: "STRUCTURED_THINKING_QUOTA_EXCEEDED",
    1056: "IMAGE_QUOTA_EXCEEDED",
    1057: "MINOR_FEATURE_RESTRICTED",
    1060: "NOT_AVAILABLE_IN_LOCATION",
    1061: "DASHER_NOT_ENABLED",
    1062: "DASHER_POLICY_BLOCKED",
    1063: "DASHER_ADMIN_DISABLED",
    1064: "DASHER_AGE_RESTRICTED",
    1065: "DASHER_HIPAA_RESTRICTED",
    1068: "UI_GENERATION_QUOTA_EXCEEDED",
    1069: "FAST_DYNAMIC_THINKING_QUOTA_EXCEEDED",
    1070: "DASHER_WORKSPACE_RESTRICTED",
    1071: "CONVERSATION_IMPORT_QUOTA_EXCEEDED",
    1075: "ROBIN_AUTOMATION_QUOTA_EXCEEDED",
    1087: "QUERIES_QUOTA_EXCEEDED",
    1088: "OVERLOADED_TOO_MANY_RETRIES",
    1093: "DEVICE_ASSISTANCE_QUOTA_EXCEEDED",
    1095: "BAS_THROTTLE_OVER_LIMIT",
    1097: "REQUESTED_PARENT_ID_NOT_IN_HISTORY",
    1155: "TPU_OVERLOAD",
    1156: "INVALID_REQUEST_ID",
    1157: "INVALID_RESPONSE_ID",
    1159: "BARD_FE_THROTTLE_OVER_LIMIT",
    1162: "BARD_TOOL_SERVICE_INTERNAL",
    1171: "REMY_TEMPORARILY_DISABLED",
    1173: "REMY_QUOTA_EXCEEDED",
    1174: "AGENCY_SESSION_EXPIRED",
    1181: "RECONNECT_SESSION_UNKNOWN",
    1185: "AGENCY_CONNECTION_FAILED",
    1186: "GEMINI_QUOTA_SERVICE_INTERNAL",
    1196: "RECONNECT_TURN_ALREADY_EXISTS",
    1208: "PLANNER_FAILED_TO_HANDLE_SUB_AGENT_ERROR",
    1209: "PLANNER_EXECUTION_ERROR",
    1211: "BEYOND_GENERATE_CONTENT_ERROR",
    1214: "SUPERVISED_MINOR_RESTRICTED",
    1281: "BLUEDOG_TURN_ALREADY_COMPLETED",
    1285: "REMY_BROWSER_AGENT_FAILED",
}

ALL_KNOWN_BARD_ERROR_CODES: frozenset[int] = frozenset(BARD_ERROR_NAMES)

_QUOTED_CODE_LINE_RE = re.compile(r"(?m)^[ \t]+(?!.*\bE[A-Z]{4,}\b).*$")
_JS_STACK_RE = re.compile(r"(?m)^ +at .*:\d+:\d+\)?$")
_CODE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)\b(?:bard[_\s-]?error(?:[_\s-]?code)?|error[_\s-]?code|status[_\s-]?code|code)\s*[:=#(]\s*(\d{4})\b"
    ),
    re.compile(r"(?i)\berror\s*\(\s*(\d{4})\s*\)"),
    re.compile(r'"wrb\.fr"[^\n]{0,120}\[\s*(\d{4})\s*\]'),
    re.compile(r"(?<!\d)\[\s*(\d{4})\s*\](?!\d)"),
    re.compile(r"(?i)\bcode\s+(\d{4})\b"),
)


@dataclass(frozen=True)
class BardErrorClassification:
    """Structured classification for a numeric Gemini Web BardErrorCode."""

    code: int
    name: str
    bucket: str
    http_status: int
    retryable: bool
    evict_sticky: bool
    action_hint: str


def strip_traceback_code_lines(text: str) -> str:
    """Remove indented source-code lines quoted inside tracebacks before error matching."""
    if not text:
        return ""
    if "Traceback (most recent call last)" in text or _JS_STACK_RE.search(text):
        return _QUOTED_CODE_LINE_RE.sub("", text)
    return text


def extract_bard_error_code(exc_or_text: Any) -> int | None:
    """Extract a known numeric Gemini Web BardErrorCode from an exception or message."""
    if isinstance(exc_or_text, int) and not isinstance(exc_or_text, bool):
        return exc_or_text if exc_or_text in ALL_KNOWN_BARD_ERROR_CODES else None

    if isinstance(exc_or_text, BaseException):
        for attr in ("bard_error_code", "error_code", "code"):
            raw = getattr(exc_or_text, attr, None)
            if isinstance(raw, int) and not isinstance(raw, bool) and raw in ALL_KNOWN_BARD_ERROR_CODES:
                return raw
            if isinstance(raw, str) and raw.isdigit():
                parsed = int(raw)
                if parsed in ALL_KNOWN_BARD_ERROR_CODES:
                    return parsed
        text = str(exc_or_text)
    else:
        text = str(exc_or_text or "")

    cleaned = strip_traceback_code_lines(text)
    for pattern in _CODE_PATTERNS:
        for match in pattern.finditer(cleaned):
            candidate = int(match.group(1))
            if candidate in ALL_KNOWN_BARD_ERROR_CODES:
                return candidate
    return None


def classify_bard_error_code(code: int) -> BardErrorClassification:
    """Map a numeric BardErrorCode into its canonical recovery bucket and HTTP status."""
    name = BARD_ERROR_NAMES.get(code, f"BARD_ERROR_{code}")
    if code in THROTTLE_OVERLOAD_CODES:
        return BardErrorClassification(
            code=code,
            name=name,
            bucket="throttle_overload",
            http_status=429,
            retryable=True,
            evict_sticky=False,
            action_hint="Upstream Gemini capacity/throttle limit hit; retry with exponential backoff.",
        )
    if code in TRANSIENT_SERVICE_CODES:
        return BardErrorClassification(
            code=code,
            name=name,
            bucket="transient_service",
            http_status=503,
            retryable=True,
            evict_sticky=False,
            action_hint="Transient Gemini backend service error; retry after a short backoff.",
        )
    if code in QUOTA_EXHAUSTED_CODES:
        return BardErrorClassification(
            code=code,
            name=name,
            bucket="quota_exhausted",
            http_status=429,
            retryable=False,
            evict_sticky=False,
            action_hint=f"Gemini quota exhausted ({name}); wait for quota reset or switch to a lighter model.",
        )
    if code in AUTH_EXPIRED_CODES:
        return BardErrorClassification(
            code=code,
            name=name,
            bucket="auth_expired",
            http_status=401,
            retryable=False,
            evict_sticky=True,
            action_hint="Gemini Web session is unauthenticated (1016); refresh browser cookies and retry.",
        )
    if code in ACTIVITY_REQUIRED_CODES:
        return BardErrorClassification(
            code=code,
            name=name,
            bucket="activity_required",
            http_status=403,
            retryable=False,
            evict_sticky=False,
            action_hint="Enable Gemini Apps Activity at myactivity.google.com/product/gemini and retry.",
        )
    if code in SESSION_EVICT_CODES:
        return BardErrorClassification(
            code=code,
            name=name,
            bucket="session_evict",
            http_status=409,
            retryable=True,
            evict_sticky=True,
            action_hint=f"Upstream session/parent turn invalid ({name}); evict sticky chat and retry fresh.",
        )
    if code in ACCOUNT_GATE_CODES:
        return BardErrorClassification(
            code=code,
            name=name,
            bucket="account_gate",
            http_status=403,
            retryable=False,
            evict_sticky=False,
            action_hint=f"Account or Workspace policy restricts this feature ({name}).",
        )
    if code in REMY_RUNTIME_ERROR_CODES:
        return BardErrorClassification(
            code=code,
            name=name,
            bucket="remy_runtime_error",
            http_status=502,
            retryable=True,
            evict_sticky=True,
            action_hint=f"Gemini agent/Remy runtime error ({name}); retry in a fresh session if safe.",
        )
    return BardErrorClassification(
        code=code,
        name=name,
        bucket="unknown",
        http_status=502,
        retryable=False,
        evict_sticky=False,
        action_hint=f"Unknown Gemini Web error code {code}.",
    )


__all__ = [
    "ACCOUNT_GATE_CODES",
    "ACTIVITY_REQUIRED_CODES",
    "ALL_KNOWN_BARD_ERROR_CODES",
    "AUTH_EXPIRED_CODES",
    "BARD_ERROR_NAMES",
    "BardErrorClassification",
    "QUOTA_EXHAUSTED_CODES",
    "REMY_RUNTIME_ERROR_CODES",
    "SESSION_EVICT_CODES",
    "THROTTLE_OVERLOAD_CODES",
    "TRANSIENT_SERVICE_CODES",
    "classify_bard_error_code",
    "extract_bard_error_code",
    "strip_traceback_code_lines",
]
