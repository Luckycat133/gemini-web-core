"""CRUD and record lookup helpers for OperationStore."""

from __future__ import annotations

import sqlite3
import sys

from gemini_web_core.constants import OMNI_VIDEO_API_BACKEND
from .account_identity import current_account_key, omni_video_api_key, omni_video_owner
from .operation_schema import OperationRecord, _account_parameters, _record_from_row


def _current_account_key() -> str | None:
    facade = sys.modules.get("gemini_web_core.infrastructure.operation_store")
    fn = getattr(facade, "current_account_key", current_account_key) if facade is not None else current_account_key
    return fn()


def select_operation(db: sqlite3.Connection, operation_id: str) -> sqlite3.Row | None:
    row: sqlite3.Row | None = db.execute(
        """SELECT operations.*, source_operation_id, source_artifact_id
           FROM operations LEFT JOIN operation_image_sources USING (operation_id)
           WHERE operation_id=?""",
        (operation_id,),
    ).fetchone()
    return row


def create_operation(
    db: sqlite3.Connection,
    operation_id: str,
    operation: str,
    *,
    retain_chat: bool = False,
    delete_after_seconds: int | None = None,
    requested_model: str | None = None,
    thinking_level: str | None = None,
    now: float,
) -> None:
    account = _current_account_key()
    db.execute(
        """INSERT INTO operations
        (operation_id, operation, state, phase, created_at, updated_at, verification_status,
         retain_chat, delete_after_seconds, cleanup_state, cleanup_protected, requested_model, thinking_level,
         account_key, account_binding_pending)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            operation_id,
            operation,
            "accepted",
            "created",
            now,
            now,
            "not_observed",
            int(retain_chat),
            delete_after_seconds,
            "not_scheduled",
            1,
            requested_model,
            thinking_level,
            account,
            int(account is None),
        ),
    )


def create_or_get_operation(
    db: sqlite3.Connection,
    operation_id: str,
    operation: str,
    *,
    retain_chat: bool = False,
    delete_after_seconds: int | None = None,
    requested_model: str | None = None,
    thinking_level: str | None = None,
    media_type: str | None = None,
    output_dir: str | None = None,
    filename: str | None = None,
    request_model: str | None = None,
    effective_backend: str | None = None,
    source_operation_id: str | None = None,
    source_artifact_id: str | None = None,
    now: float,
) -> tuple[OperationRecord, bool]:
    """Atomically claim a caller handle; never replace an existing claim."""
    account = (
        omni_video_owner(omni_video_api_key())
        if effective_backend == OMNI_VIDEO_API_BACKEND
        else _current_account_key()
    )
    if (source_operation_id is None) != (source_artifact_id is None):
        raise ValueError("image lineage requires both source operation and artifact IDs")
    cursor = db.execute(
        """INSERT OR IGNORE INTO operations
        (operation_id, operation, state, phase, created_at, updated_at, verification_status,
         retain_chat, delete_after_seconds, cleanup_state, cleanup_protected, requested_model, thinking_level,
         media_type, output_dir, filename, request_model, effective_backend, account_key, account_binding_pending)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            operation_id,
            operation,
            "accepted",
            "created",
            now,
            now,
            "not_observed",
            int(retain_chat),
            delete_after_seconds,
            "not_scheduled",
            1,
            requested_model,
            thinking_level,
            media_type,
            output_dir,
            filename,
            request_model,
            effective_backend,
            account,
            int(account is None),
        ),
    )
    created = cursor.rowcount == 1
    if created and source_operation_id is not None:
        saved = db.execute(
            """INSERT INTO operation_image_sources
               SELECT ?, parent.operation_id, image.artifact_id
               FROM operations AS parent JOIN operation_artifacts AS image USING (operation_id)
               WHERE parent.operation_id=? AND parent.account_key IN (?,?) AND parent.media_type='image'
                 AND parent.state='completed' AND image.artifact_id=? AND image.kind='image'""",
            (operation_id, source_operation_id, *_account_parameters(account), source_artifact_id),
        )
        if saved.rowcount != 1:
            raise PermissionError("source image operation is unavailable")
    row = select_operation(db, operation_id)
    if row is None:
        raise RuntimeError("operation record missing after claim")
    return _record_from_row(row), created


def update_operation(
    db: sqlite3.Connection,
    operation_id: str,
    *,
    state: str,
    phase: str,
    upstream_chat_id: str | None = None,
    upstream_operation_id: str | None = None,
    verification_status: str = "not_observed",
    now: float,
) -> None:
    cursor = db.execute(
        """UPDATE operations SET state=?, phase=?, updated_at=?,
        upstream_chat_id=COALESCE(?, upstream_chat_id),
        upstream_operation_id=COALESCE(?, upstream_operation_id),
        verification_status=? WHERE operation_id=? AND (state != 'completed' OR ? = 'completed')""",
        (
            state,
            phase,
            now,
            upstream_chat_id,
            upstream_operation_id,
            verification_status,
            operation_id,
            state,
        ),
    )
    if cursor.rowcount != 1:
        if db.execute("SELECT 1 FROM operations WHERE operation_id=?", (operation_id,)).fetchone() is None:
            raise LookupError("operation not found")
