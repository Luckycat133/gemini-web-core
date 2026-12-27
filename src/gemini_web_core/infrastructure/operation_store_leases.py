"""Worker lease, heartbeat, and media/omni checkpoint helpers for OperationStore."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from gemini_web_core.constants import NATIVE_MEDIA_BROWSER_BACKEND, OMNI_VIDEO_API_BACKEND


def claim_worker(
    db: sqlite3.Connection,
    operation_id: str,
    worker_token: str,
    *,
    now: float,
    stale_after_seconds: float = 60,
) -> bool:
    """Claim a worker lease without changing the saved upstream workflow phase."""
    cursor = db.execute(
        """UPDATE operations SET worker_token=?, worker_pid=NULL, heartbeat_at=?, updated_at=?
           WHERE operation_id=? AND (state NOT IN ('completed','failed','unavailable','cancelled')
             OR (state='completed' AND media_type IS NOT NULL
                 AND (retain_chat=0 OR (effective_backend=? AND cleanup_protected=1))
                 AND cleanup_state NOT IN ('completed','already_completed')
                 AND EXISTS (SELECT 1 FROM operation_artifacts WHERE operation_id=?))
             OR (state='failed' AND effective_backend=? AND phase='omni_rejected'
                 AND (retain_chat=0 OR cleanup_protected=1) AND upstream_operation_id IS NOT NULL
                 AND cleanup_state NOT IN ('completed','already_completed'))
             OR (state='completed' AND operation IN ('gemini_research','gemini_deep_research')
                 AND retain_chat=0 AND cleanup_state NOT IN ('completed','already_completed')
                 AND (cleanup_protected=1 OR verification_status='research_artifact_verified'))
             OR (state IN ('completed','failed') AND operation IN ('gemini_run_task','gemini_notebook_chat')
                 AND (state != 'failed' OR phase IN ('task_failed','task_failure_saved'))
                 AND (cleanup_protected=1 OR (retain_chat=0 AND cleanup_state NOT IN ('completed','already_completed')))))
             AND (worker_token IS NULL OR heartbeat_at IS NULL OR heartbeat_at < ?)""",
        (
            worker_token,
            now,
            now,
            operation_id,
            OMNI_VIDEO_API_BACKEND,
            operation_id,
            OMNI_VIDEO_API_BACKEND,
            now - stale_after_seconds,
        ),
    )
    return cursor.rowcount == 1


def bind_worker(db: sqlite3.Connection, operation_id: str, worker_token: str, pid: int) -> bool:
    return (
        db.execute(
            "UPDATE operations SET worker_pid=? WHERE operation_id=? AND worker_token=?",
            (pid, operation_id, worker_token),
        ).rowcount
        == 1
    )


def heartbeat_worker(db: sqlite3.Connection, operation_id: str, worker_token: str, *, now: float) -> bool:
    return (
        db.execute(
            "UPDATE operations SET heartbeat_at=? WHERE operation_id=? AND worker_token=?",
            (now, operation_id, worker_token),
        ).rowcount
        == 1
    )


def is_worker_owner(db: sqlite3.Connection, operation_id: str, worker_token: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM operations WHERE operation_id=? AND worker_token=?",
            (operation_id, worker_token),
        ).fetchone()
        is not None
    )


def retire_worker(db: sqlite3.Connection, operation_id: str, worker_token: str) -> None:
    db.execute(
        """UPDATE operations SET worker_token=NULL, worker_pid=NULL, heartbeat_at=NULL
           WHERE operation_id=? AND worker_token=?""",
        (operation_id, worker_token),
    )


def reap_stale_workers(db: sqlite3.Connection, *, cutoff: float) -> int:
    """Clear expired worker leases on non-terminal rows so dead operations can be reclaimed."""
    cursor = db.execute(
        """UPDATE operations SET worker_token=NULL, worker_pid=NULL, heartbeat_at=NULL
           WHERE state IN ('queued', 'running', 'partial')
             AND worker_token IS NOT NULL
             AND (heartbeat_at IS NULL OR heartbeat_at < ?)""",
        (cutoff,),
    )
    return cursor.rowcount


def begin_omni_video(
    db: sqlite3.Connection,
    operation_id: str,
    *,
    worker_token: str,
    omni_owner: str | None,
    now: float,
) -> bool:
    """Durably claim the one paid submission before sending it."""
    return (
        db.execute(
            """UPDATE operations SET state='running',phase='omni_dispatching',updated_at=?
           WHERE operation_id=? AND worker_token=? AND account_key=? AND effective_backend=?
             AND phase='created' AND upstream_operation_id IS NULL""",
            (now, operation_id, worker_token, omni_owner, OMNI_VIDEO_API_BACKEND),
        ).rowcount
        == 1
    )


def checkpoint_omni_interaction(
    db: sqlite3.Connection,
    operation_id: str,
    interaction_id: str,
    *,
    worker_token: str,
    omni_owner: str | None,
    now: float,
) -> bool:
    """Save the first accepted interaction, so recovery can only read it."""
    return (
        db.execute(
            """UPDATE operations SET upstream_operation_id=?,state='queued',phase='omni_observing',
           verification_status='upstream_identity_observed',updated_at=?
           WHERE operation_id=? AND worker_token=? AND account_key=? AND effective_backend=?
             AND phase='omni_dispatching' AND upstream_operation_id IS NULL""",
            (interaction_id, now, operation_id, worker_token, omni_owner, OMNI_VIDEO_API_BACKEND),
        ).rowcount
        == 1
    )


def finish_omni_cleanup(
    db: sqlite3.Connection,
    operation_id: str,
    state: str,
    *,
    worker_token: str,
    omni_owner: str | None,
    now: float,
) -> bool:
    """Record an explicit retention decision or verified interaction absence."""
    if state not in {"pending", "completed", "retained"}:
        raise ValueError("unsupported Omni cleanup state")
    return (
        db.execute(
            """UPDATE operations SET cleanup_state=?,cleanup_protected=?,updated_at=?
           WHERE operation_id=? AND worker_token=? AND account_key=? AND effective_backend=?
             AND (state='completed' OR (state='failed' AND phase='omni_rejected'))""",
            (state, int(state == "pending"), now, operation_id, worker_token, omni_owner, OMNI_VIDEO_API_BACKEND),
        ).rowcount
        == 1
    )


def configure_media(
    db: sqlite3.Connection,
    operation_id: str,
    media_type: str,
    output_dir: str,
    filename: str,
    request_model: str | None,
    effective_backend: str | None,
    *,
    worker_token: str | None = None,
    now: float,
) -> bool:
    """Persist only modality, model metadata and the requested Artifact destination."""
    if media_type not in {"image", "video", "music"}:
        raise ValueError("unsupported media type")
    if not filename or Path(filename).name != filename or filename in {".", ".."}:
        raise ValueError("invalid artifact filename")
    destination = str(Path(output_dir).expanduser().resolve())
    values = (media_type, destination, filename, request_model, effective_backend)
    row = db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
    if row is None:
        raise LookupError("operation not found")
    if worker_token is not None and row["worker_token"] != worker_token:
        return False
    if row["media_type"] is not None:
        saved = tuple(
            row[key] for key in ("media_type", "output_dir", "filename", "request_model", "effective_backend")
        )
        if saved != values:
            raise ValueError("media operation configuration cannot be replaced")
        return True
    db.execute(
        """UPDATE operations SET media_type=?, output_dir=?, filename=?, request_model=?,
           effective_backend=?, updated_at=? WHERE operation_id=?""",
        (*values, now, operation_id),
    )
    return True


def checkpoint_media(
    db: sqlite3.Connection,
    operation_id: str,
    *,
    worker_token: str,
    chat_id: str,
    response_id: str | None = None,
    candidate_id: str | None = None,
    selected_model: str | None = None,
    native_submission: bool = False,
    now: float,
) -> bool:
    """Protect one turn and save its dispatched selector when observed."""
    if not chat_id:
        raise ValueError("chat ID must not be blank")
    row = db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
    if row is None or row["worker_token"] != worker_token or not row["cleanup_protected"]:
        return False
    for field, value in (
        ("upstream_chat_id", chat_id),
        ("upstream_response_id", response_id),
        ("upstream_candidate_id", candidate_id),
    ):
        if value and row[field] and row[field] != value:
            raise ValueError("media response identity conflicts with saved operation")
    native_submitted = native_submission or row["phase"] == "native_media_submitted"
    phase = (
        "native_media_submitted"
        if native_submitted and not (response_id or row["upstream_response_id"])
        else "generation_observed"
    )
    db.execute(
        """UPDATE operations SET upstream_chat_id=?,
           upstream_response_id=COALESCE(upstream_response_id, ?),
           upstream_candidate_id=COALESCE(upstream_candidate_id, ?),
           request_model=COALESCE(?, request_model),
           effective_backend=CASE WHEN ? THEN ? ELSE effective_backend END,
           state='running', phase=?, verification_status='upstream_identity_observed',
           updated_at=? WHERE operation_id=? AND worker_token=?""",
        (
            chat_id,
            response_id,
            candidate_id,
            selected_model,
            native_submission,
            NATIVE_MEDIA_BROWSER_BACKEND,
            phase,
            now,
            operation_id,
            worker_token,
        ),
    )
    return True


def finish_worker(
    db: sqlite3.Connection,
    operation_id: str,
    *,
    worker_token: str,
    state: str,
    phase: str,
    verification_status: str,
    error_code: str | None = None,
    now: float,
) -> bool:
    if state not in {"accepted", "queued", "running", "partial", "timed_out", "completed", "failed", "unavailable"}:
        raise ValueError("unsupported worker state")
    if error_code is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", error_code):
        raise ValueError("error code must be a stable identifier")
    return (
        db.execute(
            """UPDATE operations SET state=?,phase=?,verification_status=?,error_code=?,updated_at=?
           WHERE operation_id=? AND worker_token=?
             AND (state NOT IN ('completed','failed','unavailable','cancelled') OR state=?)
             AND verification_status != 'task_artifact_verified'""",
            (state, phase, verification_status, error_code, now, operation_id, worker_token, state),
        ).rowcount
        == 1
    )
