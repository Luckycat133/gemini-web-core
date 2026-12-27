"""Account-scoped, metadata-only durable queue for remote chat cleanup."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .account_identity import account_key_scope, canonical_account_key
from .secure_fs import open_sqlite_regular_nofollow

logger = logging.getLogger(__name__)


def _retry_delay(attempts: int) -> int:
    return int(min(300, 30 * (2 ** min(max(0, attempts - 1), 4))))


def default_cleanup_db_path() -> Path:
    configured = os.environ.get("GEMINI_CLEANUP_DB_PATH")
    if configured:
        return Path(configured).expanduser()
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return root / "gemini-web-mcp" / "cleanup.sqlite3"


class CleanupStore:
    """Only store account hash, opaque chat IDs and cleanup state."""

    _MAX_INITIALIZED_PATHS = 256

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else default_cleanup_db_path()
        self._initialized_paths: OrderedDict[Path, tuple[int, int] | None] = OrderedDict()
        self._init_lock = threading.Lock()

    @staticmethod
    def _scoped_rows(db: sqlite3.Connection, account: str, cid: str | None = None) -> list[sqlite3.Row]:
        scope = account_key_scope(account)
        if not scope:
            return []
        placeholders = ",".join("?" for _ in scope)
        query = f"SELECT * FROM cleanup WHERE account_key IN ({placeholders})"
        parameters: tuple[object, ...] = scope
        if cid is not None:
            query += " AND chat_id=?"
            parameters += (cid,)
        return db.execute(query, parameters).fetchall()

    @staticmethod
    def _preferred_row(rows: list[sqlite3.Row], *, now: float | None = None) -> sqlite3.Row | None:
        # Conflicting aliases never authorize a new deletion. Preserve the most
        # conservative real row for reads; mutations separately reject ambiguity.
        if not rows:
            return None
        current_time = time.time() if now is None else now

        def priority(row: sqlite3.Row) -> tuple[int, str]:
            state = row["state"]
            leased = row["lease_token"] and (row["lease_until"] or 0) > current_time
            return (0 if state == "retained" else 1 if leased else 2 if state == "completed" else 3, row["account_key"])

        return min(rows, key=priority)

    @classmethod
    def _resolve_account(
        cls,
        db: sqlite3.Connection,
        account: str,
        cid: str,
        *,
        token: str | None = None,
        caller: str | None = None,
        warn_on_unresolved: bool = False,
    ) -> str | None:
        # Serialize resolving an existing alias and writing its exact row, so
        # concurrent new builds cannot create a second alias for the same chat.
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        rows = cls._scoped_rows(db, account, cid)
        log_prefix = f"CleanupStore.{caller}" if caller else "CleanupStore._resolve_account"
        if token is not None:
            rows = [row for row in rows if row["lease_token"] == token]
            if len(rows) > 1:
                logger.warning(
                    "%s token conflict for account=%s cid=%s rows=%d",
                    log_prefix,
                    account,
                    cid,
                    len(rows),
                )
                return None
            return str(rows[0]["account_key"]) if len(rows) == 1 else None
        if len(rows) > 1:
            logger.warning(
                "%s alias conflict for account=%s cid=%s rows=%d",
                log_prefix,
                account,
                cid,
                len(rows),
            )
            return None
        if rows:
            return str(rows[0]["account_key"])
        canonical = canonical_account_key(account)
        if canonical:
            return canonical
        if account:
            return account
        if warn_on_unresolved:
            logger.warning(
                "%s rejected ambiguous/unresolved account=%s cid=%s",
                log_prefix,
                account,
                cid,
            )
        else:
            logger.debug("%s unresolved account=%r cid=%s", log_prefix, account, cid)
        return None

    @staticmethod
    def _resolve_db_path(db: sqlite3.Connection, fallback: Path) -> tuple[Path, tuple[int, int] | None]:
        db_file = db.execute("PRAGMA database_list").fetchone()["file"] or str(fallback)
        resolved_path = Path(os.path.realpath(db_file))
        try:
            st = os.stat(db_file)
        except FileNotFoundError:
            return resolved_path, None
        return resolved_path, (st.st_dev, st.st_ino)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with open_sqlite_regular_nofollow(self.path, timeout=10) as db:
            db.row_factory = sqlite3.Row
            try:
                expected_columns = {
                    "account_key",
                    "chat_id",
                    "state",
                    "delete_at",
                    "source",
                    "attempts",
                    "diagnostic_id",
                    "lease_token",
                    "lease_until",
                }
                resolved_path, stat_sig = self._resolve_db_path(db, self.path)
                with self._init_lock:
                    cached_sig = self._initialized_paths.get(resolved_path)
                    if stat_sig is not None and cached_sig == stat_sig:
                        self._initialized_paths.move_to_end(resolved_path)
                needs_init = stat_sig is None or cached_sig != stat_sig
                if not needs_init:
                    table_info = db.execute("PRAGMA table_info(cleanup)").fetchall()
                    columns = {row["name"] for row in table_info}
                    needs_init = not expected_columns.issubset(columns)
                if needs_init:
                    if not db.in_transaction:
                        db.execute("BEGIN IMMEDIATE")
                    try:
                        db.execute("""CREATE TABLE IF NOT EXISTS cleanup (
                            account_key TEXT NOT NULL, chat_id TEXT NOT NULL, state TEXT NOT NULL,
                            delete_at REAL NOT NULL, source TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                            diagnostic_id TEXT, lease_token TEXT, lease_until REAL,
                            PRIMARY KEY (account_key, chat_id))""")
                        db.execute(
                            "CREATE INDEX IF NOT EXISTS idx_cleanup_state_delete_at ON cleanup(state, delete_at)"
                        )
                        columns = {row["name"] for row in db.execute("PRAGMA table_info(cleanup)").fetchall()}
                        if not expected_columns.issubset(columns):
                            raise sqlite3.OperationalError("cleanup table schema mismatch")
                        db.commit()
                    except Exception:
                        if db.in_transaction:
                            db.rollback()
                        raise
                    resolved_path, stat_sig = self._resolve_db_path(db, self.path)
                    if stat_sig is not None:
                        with self._init_lock:
                            if (
                                len(self._initialized_paths) >= self._MAX_INITIALIZED_PATHS
                                and resolved_path not in self._initialized_paths
                            ):
                                self._initialized_paths.popitem(last=False)
                            self._initialized_paths[resolved_path] = stat_sig
                            self._initialized_paths.move_to_end(resolved_path)
                with db:
                    yield db
            finally:
                db.close()

    def schedule(
        self,
        account: str,
        cid: str,
        delete_at: float,
        source: str,
        *,
        retain: bool,
        override_retained: bool = False,
        reschedule_pending: bool = False,
        now: float | None = None,
    ) -> bool:
        current_time = time.time() if now is None else now
        with self._connect() as db:
            resolved = self._resolve_account(
                db,
                account,
                cid,
                caller="schedule",
                warn_on_unresolved=True,
            )
            if resolved is None:
                return False
            account = resolved
            if retain:
                cursor = db.execute(
                    """INSERT INTO cleanup (account_key,chat_id,state,delete_at,source)
                    VALUES (?,?,'retained',?,?) ON CONFLICT(account_key,chat_id) DO UPDATE SET
                    state='retained', lease_token=NULL, lease_until=NULL
                    WHERE cleanup.state != 'completed'
                    AND (cleanup.lease_token IS NULL OR cleanup.lease_until <= ?)""",
                    (account, cid, delete_at, source, current_time),
                )
                if cursor.rowcount == 0:
                    existing = db.execute(
                        "SELECT state, lease_until FROM cleanup WHERE account_key=? AND chat_id=?",
                        (account, cid),
                    ).fetchone()
                    if existing is not None and existing["state"] != "completed":
                        logger.warning(
                            "CleanupStore.schedule retain skipped due to active lease account=%s cid=%s lease_until=%s",
                            account,
                            cid,
                            existing["lease_until"],
                        )
                        return False
            elif override_retained and reschedule_pending:
                db.execute(
                    """INSERT INTO cleanup
                    (account_key,chat_id,state,delete_at,source) VALUES (?,?,'pending',?,?)
                    ON CONFLICT(account_key,chat_id) DO UPDATE SET state='pending',
                    delete_at=CASE WHEN cleanup.state='pending' AND cleanup.diagnostic_id IS NOT NULL
                        THEN MAX(cleanup.delete_at, excluded.delete_at) ELSE excluded.delete_at END,
                    source=excluded.source,
                    diagnostic_id=CASE WHEN cleanup.state='retained' THEN NULL ELSE cleanup.diagnostic_id END,
                    lease_token=CASE WHEN cleanup.state='retained' THEN NULL ELSE cleanup.lease_token END,
                    lease_until=CASE WHEN cleanup.state='retained' THEN NULL ELSE cleanup.lease_until END
                    WHERE cleanup.state IN ('retained','pending')
                    AND (cleanup.lease_token IS NULL OR cleanup.lease_until <= ?)""",
                    (account, cid, delete_at, source, current_time),
                )
            elif override_retained:
                db.execute(
                    """INSERT INTO cleanup
                    (account_key,chat_id,state,delete_at,source) VALUES (?,?,'pending',?,?)
                    ON CONFLICT(account_key,chat_id) DO UPDATE SET state='pending',
                    delete_at=excluded.delete_at, source=excluded.source, diagnostic_id=NULL,
                    lease_token=NULL, lease_until=NULL
                    WHERE cleanup.state='retained'
                    AND (cleanup.lease_token IS NULL OR cleanup.lease_until <= ?)""",
                    (account, cid, delete_at, source, current_time),
                )
            else:
                db.execute(
                    """INSERT INTO cleanup
                    (account_key,chat_id,state,delete_at,source) VALUES (?,?,'pending',?,?)
                    ON CONFLICT(account_key,chat_id) DO UPDATE SET delete_at=excluded.delete_at, source=excluded.source
                    WHERE cleanup.state='pending'
                    AND (cleanup.lease_token IS NULL OR cleanup.lease_until <= ?)
                    AND cleanup.delete_at > excluded.delete_at""",
                    (account, cid, delete_at, source, current_time),
                )
            return True

    def get(self, account: str, cid: str) -> dict | None:
        with self._connect() as db:
            row = self._preferred_row(self._scoped_rows(db, account, cid))
        return dict(row) if row else None

    def reopen_verified_present(self, account: str, cid: str) -> None:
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

    def record_verified_absence(self, account: str, cid: str) -> bool:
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

    def record_explicit_verified_absence(self, account: str, cid: str) -> bool:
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

    def pending(self, account: str) -> list[dict]:
        with self._connect() as db:
            rows = self._scoped_rows(db, account)
        grouped: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            grouped.setdefault(row["chat_id"], []).append(row)
        return [
            dict(preferred)
            for group in grouped.values()
            if (preferred := self._preferred_row(group)) is not None and preferred["state"] == "pending"
        ]

    def expedite_pending(self, account: str, cid: str) -> None:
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

    def all_records(self, account: str) -> list[dict]:
        with self._connect() as db:
            rows = self._scoped_rows(db, account)
        grouped: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            grouped.setdefault(row["chat_id"], []).append(row)
        return [dict(preferred) for group in grouped.values() if (preferred := self._preferred_row(group)) is not None]

    def record_failure(self, account: str, cid: str, diagnostic_id: str) -> None:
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
            retry_at = now + _retry_delay(row["attempts"] + 1)
            db.execute(
                """UPDATE cleanup SET diagnostic_id=?
                , delete_at=MAX(delete_at, ?) WHERE account_key=? AND chat_id=?
                AND state='pending' AND (lease_token IS NULL OR lease_until <= ?)""",
                (diagnostic_id, retry_at, account, cid, now),
            )

    def claim(self, account: str, cid: str, *, force: bool = False, lease_seconds: int = 600) -> str | None:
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

    def defer_protected(self, account: str, cid: str, *, token: str | None = None) -> None:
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

    def renew(self, account: str, cid: str, token: str, *, lease_seconds: int = 600) -> bool:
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

    def finish(self, account: str, cid: str, token: str, *, verified: bool, diagnostic_id: str | None) -> None:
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
            retry_at = 0.0 if verified else time.time() + _retry_delay(row["attempts"])
            db.execute(
                """UPDATE cleanup SET state=?, diagnostic_id=?, lease_token=NULL, lease_until=NULL,
                delete_at=MAX(delete_at, ?)
                WHERE account_key=? AND chat_id=? AND lease_token=?""",
                ("completed" if verified else "pending", diagnostic_id, retry_at, account, cid, token),
            )

    def prune_completed(self, keep_recent: int = 5000, *, batch_limit: int = 10000) -> int:
        """Prune oldest completed rows when total completed count exceeds keep_recent * 2."""
        keep = max(0, int(keep_recent))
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
