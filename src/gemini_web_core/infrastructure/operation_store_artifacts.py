"""Artifact persistence and checkpoint helpers for OperationStore."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
from pathlib import Path

from gemini_web_core.domain.artifacts import Artifact
from .account_identity import account_matches
from .operation_schema import OperationRecord, _account_parameters


def save_media_artifacts(
    db: sqlite3.Connection,
    operation_id: str,
    output_dir: str | None,
    artifacts: tuple,
    *,
    worker_token: str,
    artifact_state: str,
    verification_status: str = "local_artifacts_verified",
    now: float,
) -> bool:
    """Atomically checkpoint completed local files, excluding URLs and response text."""
    if not output_dir:
        raise ValueError("missing media destination")
    destination = Path(output_dir).resolve()
    rows = []
    for artifact in artifacts:
        if not artifact.local_path:
            continue
        path = Path(artifact.local_path).resolve()
        if not path.is_relative_to(destination) or not path.is_file() or path.stat().st_size <= 0:
            raise ValueError("artifact is not a nonempty file in the requested destination")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        kind = getattr(artifact.kind, "value", artifact.kind)
        rows.append((operation_id, artifact.id, kind, artifact.mime_type, str(path), path.stat().st_size, digest))
    if not rows:
        raise ValueError("completed media requires a saved local artifact")
    if (
        db.execute(
            "SELECT 1 FROM operations WHERE operation_id=? AND worker_token=?", (operation_id, worker_token)
        ).fetchone()
        is None
    ):
        return False
    db.execute("DELETE FROM operation_artifacts WHERE operation_id=?", (operation_id,))
    db.executemany("INSERT INTO operation_artifacts VALUES (?,?,?,?,?,?,?)", rows)
    db.execute(
        """UPDATE operations SET state='completed',phase='artifacts_saved',artifact_state=?,error_code=NULL,
           verification_status=?,updated_at=? WHERE operation_id=?""",
        (artifact_state, verification_status, now, operation_id),
    )
    return True


def get_media_artifacts(db: sqlite3.Connection, operation_id: str) -> tuple[dict, ...]:
    return tuple(
        dict(row)
        for row in db.execute(
            "SELECT artifact_id,kind,mime_type,local_path,size_bytes,sha256 FROM operation_artifacts WHERE operation_id=?",
            (operation_id,),
        )
    )


def save_research_result_artifact(
    db: sqlite3.Connection,
    store_path: Path,
    expected: OperationRecord,
    artifact: Artifact,
    *,
    current_account: str | None,
    now: float,
) -> None:
    """Checkpoint one full Research report without storing its body or URLs."""
    if (
        expected.operation not in {"gemini_research", "gemini_deep_research"}
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", expected.operation_id)
        or not expected.upstream_chat_id
        or not expected.account_key
        or not account_matches(expected.account_key, current_account)
    ):
        raise ValueError("Research report ownership could not be verified")
    root = store_path.resolve().parent / "artifacts"
    directory = root / expected.operation_id
    destination = directory / "research-report.md"
    if (
        root.is_symlink()
        or directory.is_symlink()
        or destination.is_symlink()
        or artifact.local_path != str(destination)
        or artifact.kind.value != "report"
        or artifact.mime_type != "text/markdown"
    ):
        raise ValueError("Invalid research report location")
    fd = os.open(destination, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        content = stream.read(50_000_001)
    if (
        not stat.S_ISREG(info.st_mode)
        or not content
        or len(content) > 50_000_000
        or len(content) != artifact.size_bytes
        or not content.decode("utf-8").strip()
    ):
        raise ValueError("Research report bytes were not saved")
    digest = hashlib.sha256(content).hexdigest()
    identity_material = "\0".join(
        (
            str(destination),
            expected.account_key,
            expected.upstream_chat_id,
            expected.upstream_response_id or "",
            expected.upstream_candidate_id or "",
        )
    )
    identity = "artifact_" + hashlib.sha256(identity_material.encode()).hexdigest()[:24]
    if digest != artifact.verification.details.get("sha256") or artifact.id != identity:
        raise ValueError("Research report digest changed")
    row = db.execute("SELECT * FROM operations WHERE operation_id=?", (expected.operation_id,)).fetchone()
    identity_fields = (
        "operation",
        "account_key",
        "upstream_chat_id",
        "upstream_response_id",
        "upstream_candidate_id",
    )
    if (
        row is None
        or not account_matches(expected.account_key, current_account)
        or any(row[key] != getattr(expected, key) for key in identity_fields)
        or row["state"] in {"failed", "unavailable", "cancelled"}
    ):
        raise ValueError("Research report identity changed")
    previous = db.execute(
        "SELECT artifact_id,sha256 FROM operation_artifacts WHERE operation_id=?", (expected.operation_id,)
    ).fetchall()
    if previous and (
        len(previous) != 1 or previous[0]["artifact_id"] != artifact.id or previous[0]["sha256"] != digest
    ):
        raise ValueError("The original report cannot be replaced")
    db.execute(
        "INSERT OR REPLACE INTO operation_artifacts VALUES (?,?,?,?,?,?,?)",
        (expected.operation_id, artifact.id, "report", "text/markdown", str(destination), len(content), digest),
    )
    db.execute(
        """UPDATE operations SET state='completed',phase='research_report_saved',
        verification_status='research_artifact_verified',artifact_state='local',error_code=NULL,updated_at=?
        WHERE operation_id=?""",
        (now, expected.operation_id),
    )


def save_task_result_artifact(
    db: sqlite3.Connection,
    store_path: Path,
    operation_id: str,
    artifact: Artifact,
    *,
    current_account: str | None,
    now: float,
) -> None:
    """Save a verified Task output locator and digest; never its text."""
    if not re.fullmatch(r"op_[A-Za-z0-9_-]{1,128}", operation_id):
        raise ValueError("invalid Task handle")
    destination = (store_path.resolve().parent / "artifacts" / operation_id / "task-result.md").resolve()
    if not artifact.local_path or Path(artifact.local_path).resolve() != destination:
        raise ValueError("Task result is outside its operation directory")
    content = destination.read_bytes()
    if not content or len(content) != artifact.size_bytes:
        raise ValueError("Task result was not saved")
    digest = hashlib.sha256(content).hexdigest()
    record = db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
    if (
        record is None
        or record["operation"] not in {"gemini_run_task", "gemini_notebook_chat"}
        or not account_matches(record["account_key"], current_account)
        or not record["cleanup_protected"]
    ):
        raise ValueError("Task result ownership could not be verified")
    previous = db.execute(
        "SELECT sha256 FROM operation_artifacts WHERE operation_id=? AND kind='report'", (operation_id,)
    ).fetchone()
    if previous is not None and previous["sha256"] != digest:
        raise ValueError("The saved Task result changed")
    db.execute(
        """INSERT OR REPLACE INTO operation_artifacts
           (operation_id,artifact_id,kind,mime_type,local_path,size_bytes,sha256) VALUES (?,?,?,?,?,?,?)""",
        (operation_id, artifact.id, "report", "text/markdown", str(destination), len(content), digest),
    )
    db.execute(
        "UPDATE operations SET output_dir=?,artifact_state='local',updated_at=? WHERE operation_id=?",
        (str(destination.parent), now, operation_id),
    )


def commit_task_files(
    db: sqlite3.Connection,
    store_path: Path,
    operation_id: str,
    *,
    response_id: str,
    candidate_id: str,
    artifacts: tuple[Artifact, ...],
    current_account: str | None,
) -> None:
    """Atomically publish the complete same-turn file set after verifying local bytes."""
    root = (store_path.resolve().parent / "artifacts" / operation_id).resolve()
    rows = []
    for artifact in artifacts:
        if not artifact.local_path or artifact.kind.value != "file":
            raise ValueError("Invalid Task file artifact")
        path = Path(artifact.local_path).resolve()
        if path.parent != root or not path.name.startswith("task-file-"):
            raise ValueError("Invalid Task file location")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if (
            not path.is_file()
            or path.stat().st_size != artifact.size_bytes
            or digest != artifact.verification.details.get("sha256")
        ):
            raise ValueError("Task file failed readback")
        rows.append((operation_id, artifact.id, "file", artifact.mime_type, str(path), artifact.size_bytes, digest))
    if len({r[1] for r in rows}) != len(rows):
        raise ValueError("Duplicate Task file identity")
    record = db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
    if (
        record is None
        or record["operation"] != "gemini_run_task"
        or not record["cleanup_protected"]
        or not account_matches(record["account_key"], current_account)
        or record["upstream_response_id"] != response_id
        or record["upstream_candidate_id"] != candidate_id
        or not db.execute(
            "SELECT 1 FROM operation_artifacts WHERE operation_id=? AND kind='report'", (operation_id,)
        ).fetchone()
    ):
        raise ValueError("Task file ownership or identity changed")
    db.execute("DELETE FROM operation_artifacts WHERE operation_id=? AND kind='file'", (operation_id,))
    db.executemany("INSERT INTO operation_artifacts VALUES (?,?,?,?,?,?,?)", rows)
    db.execute(
        "INSERT OR REPLACE INTO task_file_manifests VALUES (?,?,?,?,?)",
        (operation_id, record["account_key"], response_id, candidate_id, len(rows)),
    )


def task_files_committed(db: sqlite3.Connection, operation_id: str, *, current_account: str | None) -> bool:
    row = db.execute(
        """SELECT m.file_count FROM task_file_manifests m JOIN operations o USING(operation_id)
        WHERE m.operation_id=? AND m.account_key IN (?,?) AND m.account_key=o.account_key
          AND m.response_id=o.upstream_response_id AND m.candidate_id=o.upstream_candidate_id""",
        (operation_id, *_account_parameters(current_account)),
    ).fetchone()
    if row is None:
        return False
    count = db.execute(
        "SELECT count(*) FROM operation_artifacts WHERE operation_id=? AND kind='file'", (operation_id,)
    ).fetchone()[0]
    return bool(count == row["file_count"])


def checkpoint_task_result_state(
    db: sqlite3.Connection,
    operation_id: str,
    *,
    terminal_state: str,
    current_account: str | None,
    now: float,
) -> bool:
    """Persist verified answer state independently from the later cleanup decision."""
    if terminal_state not in {"completed", "failed"}:
        raise ValueError("Unsupported Task result state")
    return (
        db.execute(
            """UPDATE operations SET state=?,phase=?,verification_status='task_artifact_verified',
           artifact_state='local',error_code=?,updated_at=? WHERE operation_id=? AND account_key IN (?,?)
           AND operation IN ('gemini_run_task','gemini_notebook_chat')
           AND EXISTS (SELECT 1 FROM operation_artifacts WHERE operation_id=? AND kind='report')
           AND (operation='gemini_notebook_chat' OR EXISTS (
                SELECT 1 FROM task_file_manifests m WHERE m.operation_id=operations.operation_id
                  AND m.account_key=operations.account_key AND m.response_id=operations.upstream_response_id
                  AND m.candidate_id=operations.upstream_candidate_id
                  AND m.file_count=(SELECT count(*) FROM operation_artifacts a
                                    WHERE a.operation_id=operations.operation_id AND a.kind='file')))""",
            (
                terminal_state,
                "task_failure_saved" if terminal_state == "failed" else "task_result_saved",
                "UPSTREAM_REJECTED" if terminal_state == "failed" else None,
                now,
                operation_id,
                *_account_parameters(current_account),
                operation_id,
            ),
        ).rowcount
        == 1
    )


def release_task_result_cleanup(
    db: sqlite3.Connection,
    operation_id: str,
    *,
    terminal_state: str = "completed",
    current_account: str | None,
    now: float,
) -> bool:
    """Publish verified terminal Task output without turning failure into success."""
    if terminal_state not in {"completed", "failed"}:
        raise ValueError("Task result must have an observed terminal state")
    return (
        db.execute(
            """UPDATE operations SET state=?,phase=?,
           verification_status='task_artifact_verified',cleanup_protected=0,updated_at=?,error_code=?
           WHERE operation_id=? AND operation IN ('gemini_run_task','gemini_notebook_chat') AND account_key IN (?,?)
           AND EXISTS (SELECT 1 FROM operation_artifacts WHERE operation_id=? AND kind='report')
           AND (operation='gemini_notebook_chat' OR EXISTS (
                SELECT 1 FROM task_file_manifests m WHERE m.operation_id=operations.operation_id
                  AND m.account_key=operations.account_key AND m.response_id=operations.upstream_response_id
                  AND m.candidate_id=operations.upstream_candidate_id
                  AND m.file_count=(SELECT count(*) FROM operation_artifacts a
                                    WHERE a.operation_id=operations.operation_id AND a.kind='file')))""",
            (
                terminal_state,
                "task_failure_saved" if terminal_state == "failed" else "task_answer_saved",
                now,
                "UPSTREAM_REJECTED" if terminal_state == "failed" else None,
                operation_id,
                *_account_parameters(current_account),
                operation_id,
            ),
        ).rowcount
        == 1
    )


def release_media_cleanup(
    db: sqlite3.Connection,
    operation_id: str,
    *,
    worker_token: str,
    now: float,
) -> bool:
    return (
        db.execute(
            """UPDATE operations SET cleanup_protected=0,updated_at=?
           WHERE operation_id=? AND worker_token=? AND state='completed'
             AND EXISTS (SELECT 1 FROM operation_artifacts WHERE operation_id=?)""",
            (now, operation_id, worker_token, operation_id),
        ).rowcount
        == 1
    )


def release_completed_media_cleanup(db: sqlite3.Connection, operation_id: str, *, now: float) -> bool:
    """Allow an explicit verified result read to recover an interrupted finalization."""
    return (
        db.execute(
            """UPDATE operations SET cleanup_protected=0,updated_at=? WHERE operation_id=?
           AND media_type IS NOT NULL AND state='completed'
           AND EXISTS (SELECT 1 FROM operation_artifacts WHERE operation_id=?)""",
            (now, operation_id, operation_id),
        ).rowcount
        == 1
    )


def release_failed_media_cleanup(
    db: sqlite3.Connection,
    operation_id: str,
    *,
    worker_token: str,
    now: float,
) -> bool:
    """Release only after the worker recorded an explicitly observed rejection."""
    return (
        db.execute(
            """UPDATE operations SET cleanup_protected=0,updated_at=? WHERE operation_id=?
           AND worker_token=? AND media_type IS NOT NULL AND phase='media_rejected'
           AND error_code IN ('UPSTREAM_LIMIT_EXCEEDED','ARTIFACT_NOT_RETURNED','UPSTREAM_REJECTED')""",
            (now, operation_id, worker_token),
        ).rowcount
        == 1
    )
