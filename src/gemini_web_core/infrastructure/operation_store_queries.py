"""CRUD, lookup, and ledger query helpers for OperationStore."""

from __future__ import annotations

import sqlite3
import sys

from ..constants import OMNI_VIDEO_API_BACKEND
from .account_identity import _UNSET, _UnsetType, current_account_key, omni_video_api_key, omni_video_owner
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
        (state, phase, now, upstream_chat_id, upstream_operation_id, verification_status, operation_id, state),
    )
    if cursor.rowcount != 1:
        if db.execute("SELECT 1 FROM operations WHERE operation_id=?", (operation_id,)).fetchone() is None:
            raise LookupError("operation not found")


def query_cleanup_repair_candidates(db: sqlite3.Connection, account_key: str) -> tuple[OperationRecord, ...]:
    """Find observed conversations belonging to this account for queue reconciliation."""
    if not account_key:
        return ()
    return tuple(
        _record_from_row(row)
        for row in db.execute(
            """SELECT * FROM operations WHERE upstream_chat_id IS NOT NULL
               AND ((effective_backend=? AND account_key=?) OR (effective_backend IS NOT ? AND account_key IN (?,?)))
               AND cleanup_state NOT IN ('completed','already_completed')""",
            (OMNI_VIDEO_API_BACKEND, account_key, OMNI_VIDEO_API_BACKEND, *_account_parameters(account_key)),
        )
    )


def query_has_active_worker(db: sqlite3.Connection, cutoff: float) -> bool:
    """Return True when any operation currently holds a live worker heartbeat."""
    row = db.execute(
        """SELECT 1 FROM operations
           WHERE worker_token IS NOT NULL AND heartbeat_at IS NOT NULL AND heartbeat_at >= ?
           LIMIT 1""",
        (cutoff,),
    ).fetchone()
    return row is not None


def query_recoverable_media(
    db: sqlite3.Connection,
    *,
    now: float,
    limit: int = 20,
    api_owner: str | None | _UnsetType = _UNSET,
    web_owner: str | None | _UnsetType = _UNSET,
) -> tuple[OperationRecord, ...]:
    resolved_api = omni_video_owner(omni_video_api_key()) if isinstance(api_owner, _UnsetType) else api_owner
    resolved_web = current_account_key() if isinstance(web_owner, _UnsetType) else web_owner
    cutoff = now - 60
    return tuple(
        _record_from_row(row)
        for row in db.execute(
            """SELECT * FROM operations WHERE media_type IS NOT NULL
               AND ((effective_backend=? AND account_key=?) OR (effective_backend IS NOT ? AND account_key IN (?,?)))
               AND (worker_token IS NULL OR heartbeat_at IS NULL OR heartbeat_at < ?)
               AND updated_at <= ?
               AND ((state NOT IN ('completed','failed','unavailable','cancelled') AND upstream_chat_id IS NOT NULL
                     AND phase != 'media_readback_paused'
                     AND (cleanup_state NOT IN ('completed','already_completed') OR cleanup_protected=1 OR retain_chat=1)
                     AND ((upstream_response_id IS NOT NULL AND upstream_candidate_id IS NOT NULL)
                          OR (phase='native_media_submitted' AND media_type IN ('music','video')
                              AND upstream_response_id IS NULL AND upstream_candidate_id IS NULL)))
                 OR (effective_backend=? AND upstream_operation_id IS NOT NULL
                     AND (state NOT IN ('completed','failed','unavailable','cancelled')
                          OR (state='failed' AND phase='omni_rejected' AND (retain_chat=0 OR cleanup_protected=1)
                              AND cleanup_state NOT IN ('completed','already_completed'))))
                 OR (state='completed' AND (retain_chat=0 OR (effective_backend=? AND cleanup_protected=1))
                     AND cleanup_state NOT IN ('completed','already_completed')))
               ORDER BY updated_at LIMIT ?""",
            (
                OMNI_VIDEO_API_BACKEND,
                resolved_api,
                OMNI_VIDEO_API_BACKEND,
                *_account_parameters(resolved_web),
                cutoff,
                cutoff,
                OMNI_VIDEO_API_BACKEND,
                OMNI_VIDEO_API_BACKEND,
                limit,
            ),
        )
    )


def query_recoverable_web_workflows(
    db: sqlite3.Connection,
    *,
    now: float,
    limit: int = 20,
    account_key: str | None | _UnsetType = _UNSET,
) -> tuple[OperationRecord, ...]:
    """Resume exact reply observation or result cleanup; prompts are never replayed."""
    resolved_account = current_account_key() if isinstance(account_key, _UnsetType) else account_key
    if not resolved_account:
        return ()
    scope = _account_parameters(resolved_account)
    cutoff = now - 60
    return tuple(
        _record_from_row(row)
        for row in db.execute(
            """SELECT * FROM operations WHERE operation IN ('gemini_run_task','gemini_notebook_chat')
               AND account_key IN (?,?)
               AND (worker_token IS NULL OR heartbeat_at IS NULL OR heartbeat_at < ?)
               AND updated_at <= ? AND upstream_chat_id IS NOT NULL
               AND upstream_response_id IS NOT NULL
               AND state NOT IN ('unavailable','cancelled')
               AND (state != 'failed' OR phase IN ('task_failed','task_failure_saved'))
               AND NOT EXISTS (SELECT 1 FROM task_schedule_guards AS g
                               WHERE g.account_key IN (?,?) AND g.chat_id=operations.upstream_chat_id)
               AND (cleanup_protected=1 OR (retain_chat=0 AND cleanup_state NOT IN ('completed','already_completed')))
               ORDER BY updated_at LIMIT ?""",
            (*scope, cutoff, cutoff, *scope, limit),
        )
    )


def query_recoverable_research(
    db: sqlite3.Connection,
    *,
    now: float,
    limit: int = 20,
    account_key: str | None | _UnsetType = _UNSET,
) -> tuple[OperationRecord, ...]:
    """Original owned CIDs eligible for read-only report observation, never submission."""
    account = current_account_key() if isinstance(account_key, _UnsetType) else account_key
    if not account:
        return ()
    cutoff = now - 60
    return tuple(
        _record_from_row(row)
        for row in db.execute(
            """SELECT * FROM operations WHERE operation IN ('gemini_research','gemini_deep_research')
               AND account_key IN (?,?) AND upstream_chat_id IS NOT NULL
               AND (worker_token IS NULL OR heartbeat_at IS NULL OR heartbeat_at < ?)
               AND updated_at <= ? AND state NOT IN ('failed','unavailable','cancelled')
               AND cleanup_state NOT IN ('completed','already_completed')
               AND (cleanup_protected=1 OR (state='completed' AND retain_chat=0
                    AND verification_status='research_artifact_verified'))
               AND NOT (state='completed' AND retain_chat=1 AND verification_status='research_artifact_verified')
               ORDER BY updated_at LIMIT ?""",
            (*_account_parameters(account), cutoff, cutoff, limit),
        )
    )


def query_disposable_task_records(
    db: sqlite3.Connection,
    chat_id: str,
    account_key: str | None | _UnsetType = _UNSET,
) -> tuple[OperationRecord, ...]:
    """Only MCP-owned Tasks whose verified answer already permits cleanup."""
    resolved_account = current_account_key() if isinstance(account_key, _UnsetType) else account_key
    return tuple(
        _record_from_row(row)
        for row in db.execute(
            """SELECT * FROM operations WHERE upstream_chat_id=? AND account_key IN (?,?)
               AND operation='gemini_run_task' AND retain_chat=0 AND cleanup_protected=0
               AND verification_status='task_artifact_verified'
               AND cleanup_state NOT IN ('completed','already_completed')""",
            (chat_id, *_account_parameters(resolved_account)),
        )
    )


def execute_observe_task_deletion(
    db: sqlite3.Connection,
    chat_id: str,
    *,
    owner: str,
    now: float,
) -> int:
    """Reconcile exact verified Task absence without removing saved answer files."""
    scope = _account_parameters(owner)
    db.execute("DELETE FROM task_schedule_guards WHERE account_key IN (?,?) AND chat_id=?", (*scope, chat_id))
    cursor = db.execute(
        """UPDATE operations SET cleanup_state='completed',cleanup_protected=0,worker_token=NULL,
           worker_pid=NULL,heartbeat_at=NULL,updated_at=?,
           state=CASE WHEN EXISTS(SELECT 1 FROM operation_artifacts a WHERE a.operation_id=operations.operation_id)
                      THEN state ELSE 'unavailable' END,
           phase=CASE WHEN EXISTS(SELECT 1 FROM operation_artifacts a WHERE a.operation_id=operations.operation_id)
                      THEN phase ELSE 'task_deleted' END,
           error_code=CASE WHEN EXISTS(SELECT 1 FROM operation_artifacts a WHERE a.operation_id=operations.operation_id)
                      THEN error_code ELSE 'CAPABILITY_UNAVAILABLE' END
           WHERE operation='gemini_run_task' AND account_key IN (?,?) AND upstream_chat_id=?""",
        (now, *scope, chat_id),
    )
    return cursor.rowcount
