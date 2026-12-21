"""Schema constants, record types, and DB path helpers for OperationStore."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .account_identity import account_key_scope

RETENTION_SECONDS = 7 * 24 * 60 * 60

SCHEMA_VERSION = 6

_V1_COLUMNS = {
    "operation_id",
    "operation",
    "state",
    "phase",
    "created_at",
    "updated_at",
    "upstream_chat_id",
    "upstream_operation_id",
    "verification_status",
}

_V2_COLUMNS = _V1_COLUMNS | {"retain_chat", "delete_after_seconds", "cleanup_state"}

_V3_COLUMNS = _V2_COLUMNS | {"cleanup_protected"}

_V4_COLUMNS = _V3_COLUMNS | {"requested_model", "thinking_level"}

_MEDIA_COLUMNS = {
    "media_type",
    "request_model",
    "effective_backend",
    "output_dir",
    "filename",
    "upstream_response_id",
    "upstream_candidate_id",
    "worker_token",
    "worker_pid",
    "heartbeat_at",
    "error_code",
    "artifact_state",
}

_V5_COLUMNS = _V4_COLUMNS | _MEDIA_COLUMNS

_COLUMNS = _V5_COLUMNS | {"account_key", "account_binding_pending"}

_TABLES = {
    "operations",
    "task_schedule_guards",
    "operation_artifacts",
    "task_file_manifests",
    "task_inputs",
    "operation_image_sources",
    "web_task_approval_claims",
    "web_task_delete_claims",
    "mac_attached_task_chats",
}

_MEDIA_TERMINAL = {"completed", "failed", "unavailable", "cancelled"}

_UNVERIFIED_WEB_MEDIA = """
    media_type IS NOT NULL AND upstream_chat_id IS NOT NULL
    AND effective_backend IS NOT ?
    AND cleanup_state NOT IN ('completed', 'already_completed')
    AND NOT (
        (state='completed' AND artifact_state IS 'local' AND EXISTS (
            SELECT 1 FROM operation_artifacts a WHERE a.operation_id=operations.operation_id
        ))
        OR (phase='media_rejected' AND COALESCE(error_code, '') IN
            ('UPSTREAM_LIMIT_EXCEEDED', 'ARTIFACT_NOT_RETURNED', 'UPSTREAM_REJECTED'))
    )
"""


def _account_parameters(account: str | None) -> tuple[str | None, str | None]:
    """Bind a fixed-size SQL IN clause without weakening a missing scope."""
    keys = account_key_scope(account)
    return (keys[0], keys[-1]) if keys else (None, None)


@dataclass(frozen=True)
class OperationRecord:
    operation_id: str
    operation: str
    state: str
    phase: str
    created_at: float
    updated_at: float
    upstream_chat_id: str | None = None
    upstream_operation_id: str | None = None
    verification_status: str = "not_observed"
    retain_chat: bool = True
    delete_after_seconds: int | None = None
    cleanup_state: str = "not_scheduled"
    cleanup_protected: bool = True
    requested_model: str | None = None
    thinking_level: str | None = None
    media_type: str | None = None
    request_model: str | None = None
    effective_backend: str | None = None
    output_dir: str | None = None
    filename: str | None = None
    upstream_response_id: str | None = None
    upstream_candidate_id: str | None = None
    worker_token: str | None = None
    worker_pid: int | None = None
    heartbeat_at: float | None = None
    error_code: str | None = None
    artifact_state: str | None = None
    account_key: str | None = None
    account_binding_pending: bool = False
    source_operation_id: str | None = None
    source_artifact_id: str | None = None


def _record_from_row(row: sqlite3.Row) -> OperationRecord:
    data = {k: v for k, v in dict(row).items() if k in OperationRecord.__dataclass_fields__}
    for key, default in (
        ("retain_chat", True),
        ("cleanup_protected", True),
        ("account_binding_pending", False),
    ):
        val = data.get(key)
        if val is None:
            data[key] = default
        elif isinstance(val, bool):
            data[key] = val
        elif isinstance(val, (int, float)):
            data[key] = bool(val)
        else:
            data[key] = default
    return OperationRecord(**data)


def default_operation_db_path() -> Path:
    configured = os.environ.get("GEMINI_OPERATION_DB_PATH")
    if configured:
        return Path(configured).expanduser()
    state_root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return state_root / "gemini-web-mcp" / "operations.sqlite3"
