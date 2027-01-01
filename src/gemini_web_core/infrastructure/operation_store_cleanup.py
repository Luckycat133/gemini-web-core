"""Retention, pruning, approval claims, and cleanup reconciliation for OperationStore."""

from __future__ import annotations

import math
import os
import re
import sqlite3
import time
from pathlib import Path

from gemini_web_core.constants import OMNI_VIDEO_API_BACKEND
from .account_identity import account_matches
from .operation_schema import OperationRecord, RETENTION_SECONDS, _UNVERIFIED_WEB_MEDIA, _account_parameters

UNVERIFIED_MEDIA_PROTECTION_SECONDS = 6 * 60 * 60


def unverified_media_protection_seconds() -> float:
    """Bound how long unresolved Web media keeps its remote chat from being deleted."""
    raw = os.environ.get("GEMINI_UNVERIFIED_MEDIA_PROTECTION_SECONDS", "").strip()
    if not raw:
        return UNVERIFIED_MEDIA_PROTECTION_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return UNVERIFIED_MEDIA_PROTECTION_SECONDS
    if not math.isfinite(value):
        return UNVERIFIED_MEDIA_PROTECTION_SECONDS
    return value if value > 0 else 0.0


def prune_expired_operations(
    db: sqlite3.Connection,
    cutoff: float,
    *,
    exclude_operation_id: str | None = None,
) -> None:
    if exclude_operation_id is None:
        db.execute(
            f"DELETE FROM operations WHERE created_at <= ? AND cleanup_protected=0 AND NOT ({_UNVERIFIED_WEB_MEDIA})",
            (cutoff, OMNI_VIDEO_API_BACKEND),
        )
    else:
        db.execute(
            f"""DELETE FROM operations WHERE created_at <= ? AND cleanup_protected=0
                 AND operation_id <> ? AND NOT ({_UNVERIFIED_WEB_MEDIA})""",
            (cutoff, exclude_operation_id, OMNI_VIDEO_API_BACKEND),
        )
    db.execute(
        """DELETE FROM operation_artifacts
           WHERE NOT EXISTS (SELECT 1 FROM operations o WHERE o.operation_id = operation_artifacts.operation_id)"""
    )


def delete_expired(db: sqlite3.Connection, operation_id: str, *, now: float) -> None:
    db.execute(
        f"""DELETE FROM operations WHERE operation_id=? AND created_at <= ? AND cleanup_protected=0
             AND NOT ({_UNVERIFIED_WEB_MEDIA})""",
        (operation_id, now - RETENTION_SECONDS, OMNI_VIDEO_API_BACKEND),
    )
    db.execute(
        "DELETE FROM operation_artifacts WHERE operation_id=? AND NOT EXISTS (SELECT 1 FROM operations WHERE operation_id=?)",
        (operation_id, operation_id),
    )
    db.execute(
        "DELETE FROM task_inputs WHERE operation_id=? AND NOT EXISTS (SELECT 1 FROM operations WHERE operation_id=?)",
        (operation_id, operation_id),
    )


def is_cleanup_protected(
    db: sqlite3.Connection,
    store_path: Path,
    chat_id: str,
    account_key: str | None = None,
    *,
    now: float | None = None,
) -> bool:
    """Protect unresolved Web media and explicitly protected operations from automatic deletion."""
    from .task_schedule_store import TaskScheduleGuardStore

    if TaskScheduleGuardStore(store_path).protects(chat_id):
        return True
    current_now = time.time() if now is None else now
    stale_before = current_now - unverified_media_protection_seconds()
    if account_key:
        return (
            db.execute(
                f"""SELECT 1 FROM operations WHERE upstream_chat_id=?
                 AND account_key IN (?,?)
                 AND (cleanup_protected=1 OR (updated_at >= ? AND {_UNVERIFIED_WEB_MEDIA})) LIMIT 1""",
                (chat_id, *_account_parameters(account_key), stale_before, OMNI_VIDEO_API_BACKEND),
            ).fetchone()
            is not None
        )
    return (
        db.execute(
            f"""SELECT 1 FROM operations WHERE upstream_chat_id=?
             AND (cleanup_protected=1 OR (updated_at >= ? AND {_UNVERIFIED_WEB_MEDIA})) LIMIT 1""",
            (chat_id, stale_before, OMNI_VIDEO_API_BACKEND),
        ).fetchone()
        is not None
    )


def has_owned_task_chat(db: sqlite3.Connection, account_key: str, chat_id: str) -> bool:
    return (
        db.execute(
            """SELECT 1 FROM operations WHERE account_key IN (?,?) AND upstream_chat_id=?
           AND operation='gemini_run_task' LIMIT 1""",
            (*_account_parameters(account_key), chat_id),
        ).fetchone()
        is not None
    )


def task_input_dispatched(
    db: sqlite3.Connection, operation_id: str, input_id: str, *, current_account: str | None
) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM task_inputs WHERE operation_id=? AND input_id=? AND account_key IN (?,?)",
            (operation_id, input_id, *_account_parameters(current_account)),
        ).fetchone()
        is not None
    )


def has_task_input(db: sqlite3.Connection, operation_id: str, *, current_account: str | None) -> bool:
    if not current_account:
        return False
    return (
        db.execute(
            "SELECT 1 FROM task_inputs WHERE operation_id=? AND account_key IN (?,?) LIMIT 1",
            (operation_id, *_account_parameters(current_account)),
        ).fetchone()
        is not None
    )


def mark_mac_attached_chat(db: sqlite3.Connection, account_key: str, chat_id: str, *, now: float) -> None:
    db.execute(
        """INSERT INTO mac_attached_task_chats (account_key, chat_id, seen_at)
           VALUES (?, ?, ?)
           ON CONFLICT(account_key, chat_id) DO UPDATE SET seen_at=excluded.seen_at""",
        (account_key, chat_id, now),
    )


def is_mac_attached_chat(db: sqlite3.Connection, account_key: str, chat_id: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM mac_attached_task_chats WHERE account_key IN (?,?) AND chat_id=?",
            (*_account_parameters(account_key), chat_id),
        ).fetchone()
        is not None
    )


def bind_pending_account(
    db: sqlite3.Connection, operation_id: str, *, worker_token: str, account_key: str, now: float
) -> bool:
    if not re.fullmatch(r"[0-9a-f]{64}", account_key):
        raise ValueError("invalid account key")
    return (
        db.execute(
            """UPDATE operations SET account_key=?, account_binding_pending=0, updated_at=?
           WHERE operation_id=? AND worker_token=? AND account_key IS NULL
             AND account_binding_pending=1 AND upstream_chat_id IS NULL AND phase='created'""",
            (account_key, now, operation_id, worker_token),
        ).rowcount
        == 1
    )


def attach_late_chat(db: sqlite3.Connection, operation_id: str, chat_id: str) -> bool:
    if not chat_id:
        raise ValueError("chat ID must not be empty")
    cursor = db.execute(
        """UPDATE operations SET upstream_chat_id=COALESCE(upstream_chat_id, ?)
           WHERE operation_id=? AND cleanup_protected=1
             AND cleanup_state NOT IN ('completed', 'already_completed')
             AND (upstream_chat_id IS NULL OR upstream_chat_id=?)""",
        (chat_id, operation_id, chat_id),
    )
    if cursor.rowcount:
        return True
    row = db.execute("SELECT upstream_chat_id FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
    if row is None:
        raise LookupError("operation not found")
    if row["upstream_chat_id"] is not None and row["upstream_chat_id"] != chat_id:
        raise ValueError("late chat ID conflicts with the saved operation")
    return False


def attach_research_observation(
    db: sqlite3.Connection,
    operation_id: str,
    chat_id: str,
    *,
    account_key: str,
    response_id: str | None = None,
    candidate_id: str | None = None,
    now: float,
) -> bool:
    return (
        db.execute(
            """UPDATE operations SET upstream_chat_id=COALESCE(upstream_chat_id,?),
           upstream_response_id=COALESCE(upstream_response_id,?),
           upstream_candidate_id=COALESCE(upstream_candidate_id,?),
           state=CASE WHEN phase IN ('created','chat_observed') THEN 'partial' ELSE state END,
           verification_status=CASE WHEN phase IN ('created','chat_observed')
             THEN 'start_outcome_unverified' ELSE verification_status END,
           phase=CASE WHEN phase IN ('created','chat_observed')
             THEN 'plan_outcome_unverified' ELSE phase END, updated_at=?
           WHERE operation_id=? AND account_key IN (?,?) AND media_type IS NULL AND cleanup_protected=1
             AND cleanup_state NOT IN ('completed','already_completed')
             AND (upstream_chat_id IS NULL OR upstream_chat_id=?)
             AND (? IS NULL OR upstream_response_id IS NULL OR upstream_response_id=?)
             AND (? IS NULL OR upstream_candidate_id IS NULL OR upstream_candidate_id=?)""",
            (
                chat_id,
                response_id,
                candidate_id,
                now,
                operation_id,
                *_account_parameters(account_key),
                chat_id,
                response_id,
                response_id,
                candidate_id,
                candidate_id,
            ),
        ).rowcount
        == 1
    )


def bind_research_turn(
    db: sqlite3.Connection,
    operation_id: str,
    *,
    account_key: str,
    chat_id: str,
    response_id: str,
    candidate_id: str,
    now: float,
) -> bool:
    return (
        db.execute(
            """UPDATE operations SET upstream_response_id=?, upstream_candidate_id=?, updated_at=?
           WHERE operation_id=? AND account_key IN (?,?) AND upstream_chat_id=? AND cleanup_protected=1
             AND phase IN ('created','chat_observed','plan_created','plan_outcome_unverified')
             AND (upstream_response_id IS NULL OR upstream_response_id=?)
             AND (upstream_candidate_id IS NULL OR upstream_candidate_id=?)""",
            (
                response_id,
                candidate_id,
                now,
                operation_id,
                *_account_parameters(account_key),
                chat_id,
                response_id,
                candidate_id,
            ),
        ).rowcount
        == 1
    )


def reject_research_turn(
    db: sqlite3.Connection,
    operation_id: str,
    *,
    account_key: str,
    chat_id: str,
    response_id: str,
    candidate_id: str,
    now: float,
) -> bool:
    return (
        db.execute(
            """UPDATE operations SET state='failed',phase='plan_rejected',cleanup_protected=0,
           error_code='UPSTREAM_REJECTED',verification_status='research_rejection_observed',updated_at=?
           WHERE operation_id=? AND account_key IN (?,?) AND upstream_chat_id=? AND upstream_response_id=?
             AND upstream_candidate_id=? AND phase='plan_outcome_unverified' AND cleanup_protected=1""",
            (now, operation_id, *_account_parameters(account_key), chat_id, response_id, candidate_id),
        ).rowcount
        == 1
    )


def claim_research_confirmation(db: sqlite3.Connection, operation_id: str, *, expected_phase: str, now: float) -> bool:
    if expected_phase not in {"plan_created", "plan_outcome_unverified"}:
        raise ValueError("invalid confirmation claim phase")
    cursor = db.execute(
        """UPDATE operations SET phase='confirmation_requested', updated_at=?
           WHERE operation_id=? AND phase=? AND cleanup_protected=1
             AND upstream_chat_id IS NOT NULL
             AND cleanup_state NOT IN ('completed', 'already_completed')""",
        (now, operation_id, expected_phase),
    )
    return bool(cursor.rowcount)


def release_cleanup(db: sqlite3.Connection, operation_id: str, *, now: float) -> None:
    cursor = db.execute(
        "UPDATE operations SET cleanup_protected=0, updated_at=? WHERE operation_id=?",
        (now, operation_id),
    )
    if cursor.rowcount != 1:
        raise LookupError("operation not found")


def observe_task_deletion(db: sqlite3.Connection, chat_id: str, *, account: str, now: float) -> int:
    scope = _account_parameters(account)
    reconciled = 0
    db.execute(
        f"DELETE FROM task_schedule_guards WHERE account_key IN ({','.join('?' for _ in scope)}) AND chat_id=?",
        (*scope, chat_id),
    )
    rows = db.execute(
        f"""SELECT operation_id, operation, state, phase, retain_chat, cleanup_state
           FROM operations
           WHERE upstream_chat_id=? AND account_key IN ({",".join("?" for _ in scope)})""",
        (chat_id, *scope),
    ).fetchall()
    for row in rows:
        op_id = row["operation_id"]
        operation = row["operation"]
        retain_chat = bool(row["retain_chat"])
        if operation == "gemini_run_task":
            has_artifact = (
                db.execute(
                    "SELECT 1 FROM operation_artifacts WHERE operation_id=? LIMIT 1",
                    (op_id,),
                ).fetchone()
                is not None
            )
            if retain_chat and has_artifact:
                db.execute(
                    """UPDATE operations
                       SET state='completed', phase='task_answer_saved',
                           cleanup_state='completed', cleanup_protected=0,
                           worker_token=NULL, worker_pid=NULL, heartbeat_at=NULL,
                           updated_at=?
                       WHERE operation_id=?""",
                    (now, op_id),
                )
                reconciled += 1
            else:
                db.execute(
                    """UPDATE operations
                       SET state='unavailable', phase='task_deleted',
                           cleanup_state='completed', cleanup_protected=0,
                           worker_token=NULL, worker_pid=NULL, heartbeat_at=NULL,
                           updated_at=?
                       WHERE operation_id=?""",
                    (now, op_id),
                )
                reconciled += 1
    return reconciled


def update_cleanup(db: sqlite3.Connection, operation_id: str, state: str, *, now: float) -> None:
    cursor = db.execute(
        "UPDATE operations SET cleanup_state=?, updated_at=? WHERE operation_id=?",
        (state, now, operation_id),
    )
    if cursor.rowcount != 1:
        raise LookupError("operation not found")


def reconcile_media_cleanup(
    db: sqlite3.Connection, expected: OperationRecord, *, current_account: str | None, now: float
) -> bool:
    row = db.execute(
        """SELECT state, phase, verification_status, error_code, cleanup_state, worker_pid, heartbeat_at,
                  EXISTS(SELECT 1 FROM operation_artifacts a WHERE a.operation_id=operations.operation_id)
                      AS has_local_artifact
           FROM operations WHERE operation_id=? AND account_key=? AND upstream_chat_id=?
             AND media_type=? AND effective_backend IS NOT ? AND retain_chat=0 AND cleanup_protected=0
             AND worker_token IS ? AND updated_at=?""",
        (
            expected.operation_id,
            expected.account_key,
            expected.upstream_chat_id,
            expected.media_type,
            OMNI_VIDEO_API_BACKEND,
            expected.worker_token,
            expected.updated_at,
        ),
    ).fetchone()
    if row is None or not account_matches(expected.account_key, current_account):
        return False
    state, phase = row["state"], row["phase"]
    verification, error = row["verification_status"], row["error_code"]
    if state not in {"completed", "failed", "unavailable", "cancelled"}:
        if phase == "media_rejected" and error in {
            "UPSTREAM_LIMIT_EXCEEDED",
            "ARTIFACT_NOT_RETURNED",
            "UPSTREAM_REJECTED",
        }:
            state = "failed"
        elif not row["has_local_artifact"]:
            state, phase = "unavailable", "remote_media_already_cleaned"
            verification, error = phase, "CAPABILITY_UNAVAILABLE"
    if (
        expected.worker_token is None
        and row["worker_pid"] is None
        and row["heartbeat_at"] is None
        and row["cleanup_state"] == "completed"
        and state == row["state"]
    ):
        return True
    return (
        db.execute(
            """UPDATE operations SET cleanup_state='completed',worker_token=NULL,worker_pid=NULL,
                  heartbeat_at=NULL,updated_at=?,state=?,phase=?,verification_status=?,error_code=?
           WHERE operation_id=?""",
            (now, state, phase, verification, error, expected.operation_id),
        ).rowcount
        == 1
    )
