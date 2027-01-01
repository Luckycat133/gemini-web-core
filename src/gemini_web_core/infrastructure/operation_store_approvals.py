"""Web task approval claim and task input helpers for OperationStore."""

from __future__ import annotations

from collections.abc import Callable
import math
import os
import sqlite3

from .account_identity import account_matches
from .operation_schema import _account_parameters

MAC_ATTACHED_CHAT_RETENTION_SECONDS = 7 * 24 * 60 * 60
MAC_ATTACHED_CHAT_MAX_ROWS = 2000


def mac_attached_chat_retention_seconds() -> float:
    """Bound how long mac_attached_task_chats rows are retained without fresh sightings."""
    raw = os.environ.get("GEMINI_MAC_ATTACHED_CHAT_RETENTION_SECONDS", "").strip()
    if not raw:
        return MAC_ATTACHED_CHAT_RETENTION_SECONDS
    try:
        value = float(raw)
    except ValueError:
        return MAC_ATTACHED_CHAT_RETENTION_SECONDS
    return (value if value > 0 else 0.0) if math.isfinite(value) else MAC_ATTACHED_CHAT_RETENTION_SECONDS


def _resolve_current_account(
    current_account: str | None,
    current_account_fn: Callable[[], str | None] | None,
) -> str | None:
    return current_account_fn() if current_account_fn is not None else current_account


def has_web_task_delete_claim(db: sqlite3.Connection, account: str, chat_id: str, title_digest: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM web_task_delete_claims WHERE account_key IN (?,?) AND chat_id=? AND title_digest=?",
            (*_account_parameters(account), chat_id, title_digest),
        ).fetchone()
        is not None
    )


def claim_web_task_approval(
    db: sqlite3.Connection,
    account: str,
    chat_id: str,
    response_id: str,
    candidate_id: str,
    *,
    owner: str,
    current_account: str | None = None,
    current_account_fn: Callable[[], str | None] | None = None,
    title_digest: str | None = None,
    allow_owned: bool = False,
) -> bool:
    if not account_matches(owner, _resolve_current_account(current_account, current_account_fn)):
        return False
    scope = _account_parameters(owner)
    owned = db.execute(
        """SELECT operation_id FROM operations WHERE account_key IN (?,?) AND upstream_chat_id=?
                          AND operation='gemini_run_task' LIMIT 1""",
        (*scope, chat_id),
    ).fetchone()
    if not allow_owned and title_digest is None and owned is not None:
        return False
    if db.execute(
        """SELECT 1 FROM task_inputs AS input JOIN operations AS op USING (operation_id)
                     WHERE input.account_key IN (?,?) AND op.upstream_chat_id=? AND input.previous_response_id=?
                       AND input.previous_candidate_id=? LIMIT 1""",
        (*scope, chat_id, response_id, candidate_id),
    ).fetchone():
        return False
    if title_digest is not None:
        if db.execute(
            "SELECT 1 FROM web_task_delete_claims WHERE account_key IN (?,?) AND chat_id=? AND title_digest=?",
            (*scope, chat_id, title_digest),
        ).fetchone():
            return False
    if db.execute(
        """SELECT 1 FROM web_task_approval_claims WHERE account_key IN (?,?) AND chat_id=?
                     AND response_id=? AND candidate_id=?""",
        (*scope, chat_id, response_id, candidate_id),
    ).fetchone():
        return False
    if (
        db.execute(
            "INSERT OR IGNORE INTO web_task_approval_claims VALUES (?,?,?,?,'claimed')",
            (owner, chat_id, response_id, candidate_id),
        ).rowcount
        != 1
    ):
        return False
    if title_digest is not None:
        db.execute("INSERT INTO web_task_delete_claims VALUES (?,?,?)", (owner, chat_id, title_digest))
    if not account_matches(owner, _resolve_current_account(current_account, current_account_fn)):
        raise PermissionError("Approval claim account changed")
    return True


def release_unmatched_web_task_approval(
    db: sqlite3.Connection,
    chat_id: str,
    response_id: str,
    candidate_id: str,
    *,
    owner: str,
    current_account: str | None = None,
    current_account_fn: Callable[[], str | None] | None = None,
) -> None:
    if not account_matches(owner, _resolve_current_account(current_account, current_account_fn)):
        return
    claims = db.execute(
        """SELECT account_key,state FROM web_task_approval_claims
        WHERE account_key IN (?,?) AND chat_id=? AND response_id=? AND candidate_id=?""",
        (*_account_parameters(owner), chat_id, response_id, candidate_id),
    ).fetchall()
    if len(claims) != 1 or claims[0]["state"] != "claimed":
        return
    db.execute(
        """DELETE FROM web_task_approval_claims WHERE account_key=? AND chat_id=? AND response_id=?
                  AND candidate_id=? AND state='claimed'""",
        (claims[0]["account_key"], chat_id, response_id, candidate_id),
    )
    if not account_matches(owner, _resolve_current_account(current_account, current_account_fn)):
        raise PermissionError("Approval release account changed")


def release_unmatched_web_task_delete(
    db: sqlite3.Connection,
    chat_id: str,
    response_id: str,
    candidate_id: str,
    *,
    title_digest: str,
    owner: str,
    current_account: str | None = None,
    current_account_fn: Callable[[], str | None] | None = None,
) -> None:
    if not account_matches(owner, _resolve_current_account(current_account, current_account_fn)):
        return
    scope = _account_parameters(owner)
    claims = db.execute(
        """SELECT account_key,state FROM web_task_approval_claims
        WHERE account_key IN (?,?) AND chat_id=? AND response_id=? AND candidate_id=?""",
        (*scope, chat_id, response_id, candidate_id),
    ).fetchall()
    rules = db.execute(
        """SELECT account_key FROM web_task_delete_claims
        WHERE account_key IN (?,?) AND chat_id=? AND title_digest=?""",
        (*scope, chat_id, title_digest),
    ).fetchall()
    if (
        len(claims) != 1
        or claims[0]["state"] != "claimed"
        or len(rules) > 1
        or (rules and rules[0]["account_key"] != claims[0]["account_key"])
    ):
        return
    stored_owner = claims[0]["account_key"]
    if db.execute(
        """DELETE FROM web_task_approval_claims WHERE account_key=? AND chat_id=? AND response_id=?
                     AND candidate_id=? AND state='claimed'""",
        (stored_owner, chat_id, response_id, candidate_id),
    ).rowcount:
        db.execute(
            "DELETE FROM web_task_delete_claims WHERE account_key=? AND chat_id=? AND title_digest=?",
            (stored_owner, chat_id, title_digest),
        )
    if not account_matches(owner, _resolve_current_account(current_account, current_account_fn)):
        raise PermissionError("Approval release account changed")


def finish_web_task_approval(
    db: sqlite3.Connection,
    chat_id: str,
    response_id: str,
    candidate_id: str,
    *,
    continuation_verified: bool,
    owner: str,
    current_account: str | None = None,
    current_account_fn: Callable[[], str | None] | None = None,
) -> None:
    if not account_matches(owner, _resolve_current_account(current_account, current_account_fn)):
        return
    state = "continuation_observed" if continuation_verified else "dispatch_unverified"
    claims = db.execute(
        """SELECT account_key,state FROM web_task_approval_claims
        WHERE account_key IN (?,?) AND chat_id=? AND response_id=? AND candidate_id=?""",
        (*_account_parameters(owner), chat_id, response_id, candidate_id),
    ).fetchall()
    if len(claims) != 1 or claims[0]["state"] != "claimed":
        return
    db.execute(
        """UPDATE web_task_approval_claims SET state=? WHERE account_key=? AND chat_id=?
                  AND response_id=? AND candidate_id=? AND state='claimed'""",
        (state, claims[0]["account_key"], chat_id, response_id, candidate_id),
    )
    if not account_matches(owner, _resolve_current_account(current_account, current_account_fn)):
        raise PermissionError("Approval finish account changed")


def begin_task_input(
    db: sqlite3.Connection,
    operation_id: str,
    input_id: str,
    *,
    response_id: str,
    candidate_id: str,
    worker_token: str,
    expected_worker_token: str | None = None,
    account: str,
    now: float,
) -> bool:
    if db.execute("SELECT 1 FROM task_inputs WHERE operation_id=? AND input_id=?", (operation_id, input_id)).fetchone():
        return False
    row = db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
    if (
        row is None
        or not account_matches(row["account_key"], account)
        or row["operation"] != "gemini_run_task"
        or not row["cleanup_protected"]
        or row["upstream_response_id"] != response_id
        or row["upstream_candidate_id"] != candidate_id
        or not row["upstream_chat_id"]
        or (expected_worker_token is not None and row["worker_token"] != expected_worker_token)
        or row["state"] in {"completed", "failed", "unavailable", "cancelled"}
        or db.execute("SELECT 1 FROM operation_artifacts WHERE operation_id=?", (operation_id,)).fetchone()
    ):
        return False
    if db.execute(
        """SELECT 1 FROM web_task_approval_claims WHERE account_key IN (?,?) AND chat_id=?
                     AND response_id=? AND candidate_id=?""",
        (*_account_parameters(account), row["upstream_chat_id"], response_id, candidate_id),
    ).fetchone():
        return False
    db.execute(
        "INSERT INTO task_inputs VALUES (?,?,?,?,?,?)",
        (operation_id, input_id, row["account_key"], response_id, candidate_id, now),
    )
    db.execute(
        """UPDATE operations SET state='queued',phase='task_input_dispatched',
                  upstream_response_id=NULL,upstream_candidate_id=NULL,worker_token=?,worker_pid=NULL,
                  heartbeat_at=?,updated_at=?,verification_status=?,error_code=NULL WHERE operation_id=?""",
        (
            worker_token,
            now,
            now,
            "automatic_input_dispatched" if expected_worker_token is not None else "explicit_input_dispatched",
            operation_id,
        ),
    )
    return True


def latest_task_input_previous_turn(
    db: sqlite3.Connection, operation_id: str, *, current_account: str | None
) -> tuple[str, str] | None:
    if not current_account:
        return None
    row = db.execute(
        """SELECT previous_response_id, previous_candidate_id FROM task_inputs
           WHERE operation_id=? AND account_key IN (?,?)
           ORDER BY created_at DESC, rowid DESC LIMIT 1""",
        (operation_id, *_account_parameters(current_account)),
    ).fetchone()
    if row is None:
        return None
    previous_response_id = row["previous_response_id"]
    previous_candidate_id = row["previous_candidate_id"]
    if not isinstance(previous_response_id, str) or not previous_response_id:
        return None
    if not isinstance(previous_candidate_id, str) or not previous_candidate_id:
        return None
    return (previous_response_id, previous_candidate_id)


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


def prune_mac_attached_chats(
    db: sqlite3.Connection,
    *,
    now: float,
    retention_seconds: float | None = None,
    max_rows: int = MAC_ATTACHED_CHAT_MAX_ROWS,
) -> int:
    ttl = mac_attached_chat_retention_seconds() if retention_seconds is None else max(0.0, float(retention_seconds))
    deleted = db.execute("DELETE FROM mac_attached_task_chats WHERE seen_at <= ?", (now - ttl,)).rowcount
    cap = max(0, int(max_rows))
    total = db.execute("SELECT COUNT(*) FROM mac_attached_task_chats").fetchone()[0]
    if total > cap:
        deleted += db.execute(
            """DELETE FROM mac_attached_task_chats WHERE rowid IN (
                SELECT rowid FROM mac_attached_task_chats ORDER BY seen_at ASC, rowid ASC LIMIT ?
            )""",
            (total - cap,),
        ).rowcount
    return max(0, deleted)
