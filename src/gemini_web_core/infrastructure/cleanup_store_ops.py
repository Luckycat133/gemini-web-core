"""Lease, state transition, failure recording, and pruning operations for CleanupStore."""

from __future__ import annotations

import logging
import os
import time
import uuid
from typing import Any

from .account_identity import account_key_scope

logger = logging.getLogger("gemini_web_core.infrastructure.cleanup_store")

_DEFAULT_CLEANUP_KEEP_COMPLETED = 1000


def _default_keep_completed() -> int:
    raw = os.environ.get("GEMINI_CLEANUP_KEEP_COMPLETED", "").strip()
    if not raw:
        return _DEFAULT_CLEANUP_KEEP_COMPLETED
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_CLEANUP_KEEP_COMPLETED
    return value if value > 0 else _DEFAULT_CLEANUP_KEEP_COMPLETED


def retry_delay(attempts: int) -> int:
    return int(min(300, 30 * (2 ** min(max(0, attempts - 1), 4))))


class CleanupStoreLeaseMixin:
    """Lease claim/renew/finish, verified-absence transitions, and pruning for CleanupStore."""

    def reopen_verified_present(self: Any, account: str, cid: str) -> None:
        """Only a caller with fresh positive presence evidence may reopen a completed record."""
        with self._connect() as db:
            resolved = self._resolve_account(db, account, cid, caller="reopen_verified_present")
            if resolved is None:
                logger.debug(
                    "CleanupStore.reopen_verified_present skipped ambiguous/unresolved account=%s cid=%s", account, cid
                )
                return
            account = resolved
            db.execute(
                """UPDATE cleanup SET state='pending',delete_at=?,diagnostic_id=NULL,
                lease_token=NULL,lease_until=NULL WHERE account_key=? AND chat_id=? AND state='completed'""",
                (time.time(), account, cid),
            )

    def record_verified_absence(self: Any, account: str, cid: str) -> bool:
        with self._connect() as db:
            resolved = self._resolve_account(db, account, cid, caller="record_verified_absence")
            if resolved is None:
                logger.debug(
                    "CleanupStore.record_verified_absence skipped ambiguous/unresolved account=%s cid=%s", account, cid
                )
                return False
            account = resolved
            now = time.time()
            updated = db.execute(
                """UPDATE cleanup SET state='completed',diagnostic_id=NULL,lease_token=NULL,lease_until=NULL
                WHERE account_key=? AND chat_id=? AND state!='retained'
                AND (lease_token IS NULL OR lease_until<=?)""",
                (account, cid, now),
            )
            return updated.rowcount > 0

    def record_explicit_verified_absence(self: Any, account: str, cid: str) -> bool:
        """An explicit, independently verified deletion supersedes prior retention."""
        with self._connect() as db:
            resolved = self._resolve_account(db, account, cid, caller="record_explicit_verified_absence")
            if resolved is None:
                logger.debug(
                    "CleanupStore.record_explicit_verified_absence skipped ambiguous/unresolved account=%s cid=%s",
                    account,
                    cid,
                )
                return False
            account = resolved
            return (
                db.execute(
                    """UPDATE cleanup SET state='completed',diagnostic_id=NULL,
                lease_token=NULL,lease_until=NULL WHERE account_key=? AND chat_id=?""",
                    (account, cid),
                ).rowcount
                > 0
            )

    def expedite_pending(self: Any, account: str, cid: str) -> None:
        """Make an explicit immediate deletion recoverable without disturbing a lease."""
        with self._connect() as db:
            resolved = self._resolve_account(db, account, cid, caller="expedite_pending")
            if resolved is None:
                logger.debug(
                    "CleanupStore.expedite_pending skipped ambiguous/unresolved account=%s cid=%s", account, cid
                )
                return
            account = resolved
            db.execute(
                """UPDATE cleanup SET delete_at=MIN(delete_at, ?)
                WHERE account_key=? AND chat_id=? AND state='pending'""",
                (time.time(), account, cid),
            )

    def record_failure(self: Any, account: str, cid: str, diagnostic_id: str) -> None:
        with self._connect() as db:
            resolved = self._resolve_account(db, account, cid, caller="record_failure")
            if resolved is None:
                logger.debug("CleanupStore.record_failure skipped ambiguous/unresolved account=%s cid=%s", account, cid)
                return
            account = resolved
            now = time.time()
            row = db.execute(
                """SELECT attempts FROM cleanup WHERE account_key=? AND chat_id=?
                AND state='pending' AND (lease_token IS NULL OR lease_until <= ?)""",
                (account, cid, now),
            ).fetchone()
            if row is None:
                return
            retry_at = now + retry_delay(row["attempts"] + 1)
            db.execute(
                """UPDATE cleanup SET diagnostic_id=?
                , delete_at=MAX(delete_at, ?) WHERE account_key=? AND chat_id=?
                AND state='pending' AND (lease_token IS NULL OR lease_until <= ?)""",
                (diagnostic_id, retry_at, account, cid, now),
            )

    def claim(self: Any, account: str, cid: str, *, force: bool = False, lease_seconds: int = 600) -> str | None:
        now = time.time()
        token = uuid.uuid4().hex
        with self._connect() as db:
            resolved = self._resolve_account(db, account, cid, caller="claim")
            if resolved is None:
                logger.debug("CleanupStore.claim skipped ambiguous/unresolved account=%s cid=%s", account, cid)
                return None
            account = resolved
            result = db.execute(
                """UPDATE cleanup SET lease_token=?, lease_until=?, attempts=attempts+1
                WHERE account_key=? AND chat_id=? AND state='pending'
                AND (lease_token IS NULL OR lease_until <= ?) AND (delete_at <= ? OR ?)""",
                (token, now + lease_seconds, account, cid, now, now, force),
            )
            return token if result.rowcount == 1 else None

    def defer_protected(self: Any, account: str, cid: str, *, token: str | None = None) -> None:
        """Defer a protected operation without recording a failed delete attempt."""
        now = time.time()
        with self._connect() as db:
            resolved = self._resolve_account(db, account, cid, token=token, caller="defer_protected")
            if resolved is None:
                return
            account = resolved
            if token is None:
                result = db.execute(
                    """UPDATE cleanup SET delete_at=MAX(delete_at, ?)
                    WHERE account_key=? AND chat_id=? AND state='pending'
                    AND (lease_token IS NULL OR lease_until<=?)""",
                    (now + 60, account, cid, now),
                )
                if result.rowcount == 0:
                    existing = db.execute(
                        "SELECT state, lease_token, lease_until FROM cleanup WHERE account_key=? AND chat_id=?",
                        (account, cid),
                    ).fetchone()
                    if existing is None:
                        db.execute(
                            """INSERT OR IGNORE INTO cleanup
                            (account_key, chat_id, state, source, attempts, delete_at, lease_token, lease_until)
                            VALUES (?, ?, 'pending', 'defer_protected', 0, ?, NULL, NULL)""",
                            (account, cid, now + 60),
                        )
                    elif existing["state"] == "pending" and (
                        existing["lease_token"] is None or (existing["lease_until"] or 0) <= now
                    ):
                        db.execute(
                            """UPDATE cleanup SET delete_at=MAX(delete_at, ?)
                            WHERE account_key=? AND chat_id=? AND state='pending'
                            AND (lease_token IS NULL OR lease_until<=?)""",
                            (now + 60, account, cid, now),
                        )
            else:
                db.execute(
                    """UPDATE cleanup SET delete_at=MAX(delete_at, ?),
                    attempts=MAX(attempts-1, 0), lease_token=NULL, lease_until=NULL
                    WHERE account_key=? AND chat_id=? AND state='pending' AND lease_token=?""",
                    (now + 60, account, cid, token),
                )

    def renew(self: Any, account: str, cid: str, token: str, *, lease_seconds: int = 600) -> bool:
        with self._connect() as db:
            resolved = self._resolve_account(db, account, cid, token=token, caller="renew")
            if resolved is None:
                return False
            account = resolved
            result = db.execute(
                """UPDATE cleanup SET lease_until=? WHERE account_key=? AND chat_id=?
                AND state='pending' AND lease_token=?""",
                (time.time() + lease_seconds, account, cid, token),
            )
            return result.rowcount == 1

    def finish(self: Any, account: str, cid: str, token: str, *, verified: bool, diagnostic_id: str | None) -> None:
        with self._connect() as db:
            resolved = self._resolve_account(db, account, cid, token=token, caller="finish")
            if resolved is None:
                return
            account = resolved
            row = db.execute(
                "SELECT attempts FROM cleanup WHERE account_key=? AND chat_id=? AND lease_token=?",
                (account, cid, token),
            ).fetchone()
            if row is None:
                return
            retry_at = 0.0 if verified else time.time() + retry_delay(row["attempts"])
            db.execute(
                """UPDATE cleanup SET state=?, diagnostic_id=?, lease_token=NULL, lease_until=NULL,
                delete_at=MAX(delete_at, ?)
                WHERE account_key=? AND chat_id=? AND lease_token=?""",
                ("completed" if verified else "pending", diagnostic_id, retry_at, account, cid, token),
            )

    def release_retained_by_source(
        self: Any,
        account: str,
        source: str,
        *,
        delete_at: float | None = None,
        now: float | None = None,
    ) -> int:
        """Transition orphaned retained rows matching (account, source) into pending cleanup."""
        if not source or not source.strip():
            return 0
        scope = account_key_scope(account)
        if not scope:
            return 0
        current_time = time.time() if now is None else now
        target_delete_at = current_time if delete_at is None else float(delete_at)
        placeholders = ",".join("?" for _ in scope)
        with self._connect() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                f"""UPDATE cleanup
                SET state='pending', delete_at=?, diagnostic_id=NULL, lease_token=NULL, lease_until=NULL
                WHERE account_key IN ({placeholders})
                  AND state='retained'
                  AND source=?
                  AND (lease_token IS NULL OR lease_until <= ?)""",
                (target_delete_at, *scope, source, current_time),
            )
            return max(0, cursor.rowcount)

    def prune_completed(self: Any, keep_recent: int | None = None, *, batch_limit: int = 10000) -> int:
        """Prune oldest completed rows when total completed count exceeds keep_recent * 2."""
        keep = _default_keep_completed() if keep_recent is None else max(0, int(keep_recent))
        limit = max(1, int(batch_limit))
        with self._connect() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            total = db.execute("SELECT COUNT(*) AS cnt FROM cleanup WHERE state='completed'").fetchone()["cnt"]
            if total <= keep * 2:
                return 0
            to_delete = min(total - keep, limit)
            cursor = db.execute(
                """DELETE FROM cleanup WHERE rowid IN (
                    SELECT rowid FROM cleanup WHERE state='completed'
                    ORDER BY delete_at ASC, rowid ASC
                    LIMIT ?
                )""",
                (to_delete,),
            )
            return max(0, cursor.rowcount)
