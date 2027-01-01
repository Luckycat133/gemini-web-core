"""Account-scoped, metadata-only durable queue for remote chat cleanup."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .account_identity import account_key_scope, canonical_account_key
from .cleanup_store_ops import CleanupStoreLeaseMixin, retry_delay as _retry_delay
from .secure_fs import open_sqlite_regular_nofollow

logger = logging.getLogger(__name__)


def default_cleanup_db_path() -> Path:
    configured = os.environ.get("GEMINI_CLEANUP_DB_PATH")
    if configured:
        return Path(configured).expanduser()
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return root / "gemini-web-mcp" / "cleanup.sqlite3"


class CleanupStore(CleanupStoreLeaseMixin):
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

    def all_records(self, account: str) -> list[dict]:
        with self._connect() as db:
            rows = self._scoped_rows(db, account)
        grouped: dict[str, list[sqlite3.Row]] = {}
        for row in rows:
            grouped.setdefault(row["chat_id"], []).append(row)
        return [dict(preferred) for group in grouped.values() if (preferred := self._preferred_row(group)) is not None]


__all__ = ["CleanupStore", "_retry_delay", "default_cleanup_db_path"]
