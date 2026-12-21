"""Local metadata-only persistence for explicitly addressed long operations."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .account_identity import account_matches, current_account_key, omni_video_api_key, omni_video_owner
from ..constants import NATIVE_MEDIA_BROWSER_BACKEND, OMNI_VIDEO_API_BACKEND
from ..domain.artifacts import Artifact

from .operation_schema import (
    OperationRecord,
    RETENTION_SECONDS,
    SCHEMA_VERSION,
    _COLUMNS,
    _MEDIA_COLUMNS,
    _TABLES,
    _UNVERIFIED_WEB_MEDIA,
    _V1_COLUMNS,
    _V2_COLUMNS,
    _V3_COLUMNS,
    _V4_COLUMNS,
    _V5_COLUMNS,
    _account_parameters,
    _record_from_row,
    default_operation_db_path,
)


# Legacy workers could clear the bit after exhausting read-back. An owned Web
# conversation still needs protection until there is durable outcome evidence.

from .secure_fs import open_sqlite_regular_nofollow
from .operation_store_queries import (
    query_cleanup_repair_candidates,
    query_disposable_task_records,
    query_has_active_worker,
    query_recoverable_media,
    query_recoverable_research,
    query_recoverable_web_workflows,
)


class OperationStore:
    """Store identifiers and state only, never prompts, reports or credentials."""

    def __init__(self, path: Path | str | None = None, *, clock: Callable[[], float] = time.time):
        self.path = Path(path) if path is not None else default_operation_db_path()
        self.clock = clock

    @contextmanager
    def _connect(self, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        with open_sqlite_regular_nofollow(self.path, timeout=30.0) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 30000")
            try:
                if read_only:
                    connection.execute("BEGIN")
                    if not self._read_schema_ready(connection):
                        # Release the read snapshot before requesting the migration lock.
                        connection.rollback()
                        self._initialize_schema(connection, read_only=True)
                else:
                    self._initialize_schema(connection, read_only=False)
                with connection:
                    yield connection
            finally:
                connection.close()

    @staticmethod
    def _read_schema_ready(connection: sqlite3.Connection) -> bool:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError("operation database schema is newer than supported")
        if version < SCHEMA_VERSION:
            return False
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not _TABLES.issubset(tables):
            # Repair missing auxiliary tables before serving a read.
            return False
        cols = {row[1] for row in connection.execute("PRAGMA table_info(operations)")}
        if not _COLUMNS.issubset(cols):
            raise RuntimeError("operation database schema is incompatible")
        return True

    @staticmethod
    def _initialize_schema(connection: sqlite3.Connection, *, read_only: bool = False) -> None:
        if not read_only:
            try:
                connection.execute("PRAGMA journal_mode = WAL")
                connection.execute("PRAGMA synchronous = NORMAL")
            except sqlite3.OperationalError:
                # :memory: or read-only filesystems cannot switch journal mode.
                pass
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError("operation database schema is newer than supported")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS operations (
                operation_id TEXT PRIMARY KEY, operation TEXT NOT NULL,
                state TEXT NOT NULL, phase TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL,
                upstream_chat_id TEXT, upstream_operation_id TEXT,
                verification_status TEXT NOT NULL,
                retain_chat INTEGER NOT NULL DEFAULT 1, delete_after_seconds INTEGER,
                cleanup_state TEXT NOT NULL DEFAULT 'not_scheduled',
                cleanup_protected INTEGER NOT NULL DEFAULT 1,
                requested_model TEXT, thinking_level TEXT
            )"""
        )
        columns = {row[1] for row in connection.execute("PRAGMA table_info(operations)")}
        if version < 2 and _V1_COLUMNS.issubset(columns):
            for col, ddl in (
                ("retain_chat", "INTEGER NOT NULL DEFAULT 1"),
                ("delete_after_seconds", "INTEGER"),
                ("cleanup_state", "TEXT NOT NULL DEFAULT 'not_scheduled'"),
            ):
                if col not in columns:
                    connection.execute(f"ALTER TABLE operations ADD COLUMN {col} {ddl}")
                    columns.add(col)
        if version < 3 and _V2_COLUMNS.issubset(columns) and "cleanup_protected" not in columns:
            connection.execute("ALTER TABLE operations ADD COLUMN cleanup_protected INTEGER NOT NULL DEFAULT 1")
            columns.add("cleanup_protected")
        if version < 4 and _V3_COLUMNS.issubset(columns):
            for col, ddl in (("requested_model", "TEXT"), ("thinking_level", "TEXT")):
                if col not in columns:
                    connection.execute(f"ALTER TABLE operations ADD COLUMN {col} {ddl}")
                    columns.add(col)
        if version < 5 and _V4_COLUMNS.issubset(columns):
            for column in sorted(_MEDIA_COLUMNS):
                if column not in columns:
                    sql_type = "INTEGER" if column == "worker_pid" else "REAL" if column == "heartbeat_at" else "TEXT"
                    connection.execute(f"ALTER TABLE operations ADD COLUMN {column} {sql_type}")
                    columns.add(column)
        if version < 6 and _V5_COLUMNS.issubset(columns):
            for col, ddl in (
                ("account_key", "TEXT"),
                ("account_binding_pending", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if col not in columns:
                    connection.execute(f"ALTER TABLE operations ADD COLUMN {col} {ddl}")
                    columns.add(col)
        missing = _COLUMNS - columns
        if missing:
            raise RuntimeError("operation database schema is incompatible")
        # Allow additive future columns while rejecting schemas missing required contracts.
        if version < SCHEMA_VERSION:
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS task_schedule_guards (
                account_key TEXT NOT NULL, schedule_id TEXT NOT NULL, chat_id TEXT NOT NULL,
                observed_at REAL NOT NULL, PRIMARY KEY(account_key,schedule_id))"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS operation_artifacts (
                operation_id TEXT NOT NULL, artifact_id TEXT NOT NULL,
                kind TEXT NOT NULL, mime_type TEXT NOT NULL, local_path TEXT NOT NULL,
                size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL,
                PRIMARY KEY (operation_id, artifact_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS task_file_manifests (
                operation_id TEXT PRIMARY KEY, account_key TEXT NOT NULL,
                response_id TEXT NOT NULL, candidate_id TEXT NOT NULL, file_count INTEGER NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS task_inputs (
                operation_id TEXT NOT NULL, input_id TEXT NOT NULL, account_key TEXT NOT NULL,
                previous_response_id TEXT NOT NULL, previous_candidate_id TEXT NOT NULL,
                created_at REAL NOT NULL, PRIMARY KEY (operation_id,input_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS web_task_approval_claims (
                account_key TEXT NOT NULL, chat_id TEXT NOT NULL, response_id TEXT NOT NULL,
                candidate_id TEXT NOT NULL, state TEXT NOT NULL,
                PRIMARY KEY (account_key,chat_id,response_id,candidate_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS web_task_delete_claims (
                account_key TEXT NOT NULL, chat_id TEXT NOT NULL, title_digest TEXT NOT NULL,
                PRIMARY KEY (account_key,chat_id,title_digest)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS mac_attached_task_chats (
                account_key TEXT NOT NULL, chat_id TEXT NOT NULL, seen_at REAL NOT NULL,
                PRIMARY KEY (account_key,chat_id)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS operation_image_sources (
                operation_id TEXT PRIMARY KEY, source_operation_id TEXT NOT NULL, source_artifact_id TEXT NOT NULL
            )"""
        )
        # Older v6 writers can expire a child operation too.
        connection.execute(
            """CREATE TRIGGER IF NOT EXISTS operation_image_sources_delete AFTER DELETE ON operations
                BEGIN DELETE FROM operation_image_sources WHERE operation_id=OLD.operation_id; END"""
        )

    def create(
        self,
        operation_id: str,
        operation: str,
        *,
        retain_chat: bool = False,
        delete_after_seconds: int | None = None,
        requested_model: str | None = None,
        thinking_level: str | None = None,
    ) -> None:
        now = self.clock()
        account = current_account_key()
        with self._connect() as db:
            db.execute(
                f"DELETE FROM operations WHERE created_at <= ? AND cleanup_protected=0 AND NOT ({_UNVERIFIED_WEB_MEDIA})",
                (now - RETENTION_SECONDS, OMNI_VIDEO_API_BACKEND),
            )
            db.execute(
                "DELETE FROM operation_artifacts WHERE operation_id NOT IN (SELECT operation_id FROM operations)"
            )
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

    def create_or_get(
        self,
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
    ) -> tuple[OperationRecord, bool]:
        """Atomically claim a caller handle; never replace an existing claim."""
        now = self.clock()
        account = (
            omni_video_owner(omni_video_api_key())
            if effective_backend == OMNI_VIDEO_API_BACKEND
            else current_account_key()
        )
        if (source_operation_id is None) != (source_artifact_id is None):
            raise ValueError("image lineage requires both source operation and artifact IDs")
        with self._connect() as db:
            db.execute(
                f"""DELETE FROM operations WHERE created_at <= ? AND cleanup_protected=0
                     AND operation_id <> ? AND NOT ({_UNVERIFIED_WEB_MEDIA})""",
                (now - RETENTION_SECONDS, operation_id, OMNI_VIDEO_API_BACKEND),
            )
            db.execute(
                "DELETE FROM operation_artifacts WHERE operation_id NOT IN (SELECT operation_id FROM operations)"
            )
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
            row = self._select_operation(db, operation_id)
            if row is None:
                raise RuntimeError("operation record missing after claim")
            return _record_from_row(row), created

    @staticmethod
    def _select_operation(db: sqlite3.Connection, operation_id: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = db.execute(
            """SELECT operations.*, source_operation_id, source_artifact_id
               FROM operations LEFT JOIN operation_image_sources USING (operation_id)
               WHERE operation_id=?""",
            (operation_id,),
        ).fetchone()
        return row

    def get(self, operation_id: str) -> OperationRecord | None:
        with self._connect(read_only=True) as db:
            row = self._select_operation(db, operation_id)
        return _record_from_row(row) if row is not None else None

    def task_input_dispatched(self, operation_id: str, input_id: str) -> bool:
        with self._connect(read_only=True) as db:
            return (
                db.execute(
                    "SELECT 1 FROM task_inputs WHERE operation_id=? AND input_id=? AND account_key IN (?,?)",
                    (operation_id, input_id, *_account_parameters(current_account_key())),
                ).fetchone()
                is not None
            )

    def has_task_input(self, operation_id: str) -> bool:
        """Whether this account has consumed any exact card on this operation."""
        account = current_account_key()
        if not account:
            return False
        with self._connect(read_only=True) as db:
            return (
                db.execute(
                    "SELECT 1 FROM task_inputs WHERE operation_id=? AND account_key IN (?,?) LIMIT 1",
                    (operation_id, *_account_parameters(account)),
                ).fetchone()
                is not None
            )

    def has_web_task_delete_claim(self, account: str, chat_id: str, title_digest: str) -> bool:
        with self._connect(read_only=True) as db:
            return (
                db.execute(
                    "SELECT 1 FROM web_task_delete_claims WHERE account_key IN (?,?) AND chat_id=? AND title_digest=?",
                    (*_account_parameters(account), chat_id, title_digest),
                ).fetchone()
                is not None
            )

    def claim_web_task_approval(
        self,
        account: str,
        chat_id: str,
        response_id: str,
        candidate_id: str,
        *,
        title_digest: str | None = None,
        allow_owned: bool = False,
    ) -> bool:
        """Claim the card and any one-use deletion rule without taking cleanup ownership."""
        owner = current_account_key()
        if not owner or not account_matches(account, owner):
            return False
        scope = _account_parameters(owner)
        with self._connect() as db:
            if not account_matches(owner, current_account_key()):
                return False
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
            if not account_matches(owner, current_account_key()):
                raise PermissionError("Approval claim account changed")
            return True

    def release_unmatched_web_task_approval(
        self, account: str, chat_id: str, response_id: str, candidate_id: str
    ) -> None:
        """Release a claim only when the browser positively confirmed it did not click."""
        owner = current_account_key()
        if not owner or not account_matches(account, owner):
            return
        with self._connect() as db:
            if not account_matches(owner, current_account_key()):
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
            if not account_matches(owner, current_account_key()):
                raise PermissionError("Approval release account changed")

    def release_unmatched_web_task_delete(
        self, account: str, chat_id: str, response_id: str, candidate_id: str, *, title_digest: str
    ) -> None:
        """Return the rule only when the browser reports positively that it did not click."""
        owner = current_account_key()
        if not owner or not account_matches(account, owner):
            return
        scope = _account_parameters(owner)
        with self._connect() as db:
            if not account_matches(owner, current_account_key()):
                return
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
            if not account_matches(owner, current_account_key()):
                raise PermissionError("Approval release account changed")

    def finish_web_task_approval(
        self, account: str, chat_id: str, response_id: str, candidate_id: str, *, continuation_verified: bool
    ) -> None:
        owner = current_account_key()
        if not owner or not account_matches(account, owner):
            return
        state = "continuation_observed" if continuation_verified else "dispatch_unverified"
        with self._connect() as db:
            if not account_matches(owner, current_account_key()):
                return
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
            if not account_matches(owner, current_account_key()):
                raise PermissionError("Approval finish account changed")

    def begin_task_input(
        self,
        operation_id: str,
        input_id: str,
        *,
        response_id: str,
        candidate_id: str,
        worker_token: str,
        expected_worker_token: str | None = None,
    ) -> bool:
        """Claim one reply to an observed card; workers also prove current ownership."""
        account = current_account_key()
        if not account or not all((input_id, response_id, candidate_id, worker_token)):
            return False
        with self._connect() as db:
            if db.execute(
                "SELECT 1 FROM task_inputs WHERE operation_id=? AND input_id=?", (operation_id, input_id)
            ).fetchone():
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
                (operation_id, input_id, row["account_key"], response_id, candidate_id, self.clock()),
            )
            db.execute(
                """UPDATE operations SET state='queued',phase='task_input_dispatched',
                          upstream_response_id=NULL,upstream_candidate_id=NULL,worker_token=?,worker_pid=NULL,
                          heartbeat_at=?,updated_at=?,verification_status=?,error_code=NULL WHERE operation_id=?""",
                (
                    worker_token,
                    self.clock(),
                    self.clock(),
                    "automatic_input_dispatched" if expected_worker_token is not None else "explicit_input_dispatched",
                    operation_id,
                ),
            )
            return True

    def mark_mac_attached_chat(self, account_key: str | None, chat_id: str) -> None:
        """Persistently record a Task chat observed on Mac Gemini.app or bound to a local device."""
        if not account_key or not chat_id:
            return
        with self._connect() as db:
            db.execute(
                """INSERT INTO mac_attached_task_chats (account_key, chat_id, seen_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(account_key, chat_id) DO UPDATE SET seen_at=excluded.seen_at""",
                (account_key, chat_id, self.clock()),
            )

    def is_mac_attached_chat(self, account_key: str | None, chat_id: str) -> bool:
        """Return True if this chat was previously observed with a Mac Gemini.app bridge."""
        if not account_key or not chat_id:
            return False
        with self._connect(read_only=True) as db:
            return (
                db.execute(
                    "SELECT 1 FROM mac_attached_task_chats WHERE account_key IN (?,?) AND chat_id=?",
                    (*_account_parameters(account_key), chat_id),
                ).fetchone()
                is not None
            )

    def bind_pending_account(self, operation_id: str, *, worker_token: str, account_key: str) -> bool:
        """Bind only a newly created, unobserved operation held by this worker."""
        if not re.fullmatch(r"[0-9a-f]{64}", account_key):
            raise ValueError("invalid account key")
        with self._connect() as db:
            return (
                db.execute(
                    """UPDATE operations SET account_key=?, account_binding_pending=0, updated_at=?
                   WHERE operation_id=? AND worker_token=? AND account_key IS NULL
                     AND account_binding_pending=1 AND upstream_chat_id IS NULL AND phase='created'""",
                    (account_key, self.clock(), operation_id, worker_token),
                ).rowcount
                == 1
            )

    def delete_expired(self, operation_id: str) -> None:
        with self._connect() as db:
            db.execute(
                f"""DELETE FROM operations WHERE operation_id=? AND created_at <= ? AND cleanup_protected=0
                     AND NOT ({_UNVERIFIED_WEB_MEDIA})""",
                (operation_id, self.clock() - RETENTION_SECONDS, OMNI_VIDEO_API_BACKEND),
            )
            db.execute(
                "DELETE FROM operation_artifacts WHERE operation_id=? AND NOT EXISTS (SELECT 1 FROM operations WHERE operation_id=?)",
                (operation_id, operation_id),
            )
            db.execute(
                "DELETE FROM task_inputs WHERE operation_id=? AND NOT EXISTS (SELECT 1 FROM operations WHERE operation_id=?)",
                (operation_id, operation_id),
            )

    def is_cleanup_protected(self, chat_id: str, account_key: str | None = None) -> bool:
        """Protect unresolved Web media and explicitly protected operations from automatic deletion."""
        from .task_schedule_store import TaskScheduleGuardStore

        if TaskScheduleGuardStore(self.path).protects(chat_id):
            return True
        with self._connect(read_only=True) as db:
            if account_key:
                return (
                    db.execute(
                        f"""SELECT 1 FROM operations WHERE upstream_chat_id=?
                         AND account_key IN (?,?)
                         AND (cleanup_protected=1 OR ({_UNVERIFIED_WEB_MEDIA})) LIMIT 1""",
                        (chat_id, *_account_parameters(account_key), OMNI_VIDEO_API_BACKEND),
                    ).fetchone()
                    is not None
                )
            return (
                db.execute(
                    f"""SELECT 1 FROM operations WHERE upstream_chat_id=?
                     AND (cleanup_protected=1 OR ({_UNVERIFIED_WEB_MEDIA})) LIMIT 1""",
                    (chat_id, OMNI_VIDEO_API_BACKEND),
                ).fetchone()
                is not None
            )

    def has_owned_task_chat(self, account_key: str, chat_id: str) -> bool:
        """Distinguish a known Task from Notebook-backed Chat in cleanup."""
        with self._connect(read_only=True) as db:
            return (
                db.execute(
                    """SELECT 1 FROM operations WHERE account_key IN (?,?) AND upstream_chat_id=?
                   AND operation='gemini_run_task' LIMIT 1""",
                    (*_account_parameters(account_key), chat_id),
                ).fetchone()
                is not None
            )

    def attach_late_chat(self, operation_id: str, chat_id: str) -> bool:
        """Atomically attach a late ID without changing status or reopening cleanup."""
        if not chat_id:
            raise ValueError("chat ID must not be empty")
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE operations SET upstream_chat_id=COALESCE(upstream_chat_id, ?)
                   WHERE operation_id=? AND cleanup_protected=1
                     AND cleanup_state NOT IN ('completed', 'already_completed')
                     AND (upstream_chat_id IS NULL OR upstream_chat_id=?)""",
                (chat_id, operation_id, chat_id),
            )
            if cursor.rowcount:
                return True
            row = db.execute(
                "SELECT upstream_chat_id FROM operations WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
            if row is None:
                raise LookupError("operation not found")
            if row["upstream_chat_id"] is not None and row["upstream_chat_id"] != chat_id:
                raise ValueError("late chat ID conflicts with the saved operation")
            return False

    def attach_research_observation(
        self,
        operation_id: str,
        chat_id: str,
        *,
        account_key: str,
        response_id: str | None = None,
        candidate_id: str | None = None,
    ) -> bool:
        """Bind an early/late research identity without reopening or replacing work.

        Observation belongs to the recorded account even after its worker loses
        the lease or the caller switches accounts. This only stores metadata;
        the caller must verify the current account before scheduling cleanup.
        """
        if not all(isinstance(value, str) and value.strip() for value in (operation_id, chat_id, account_key)) or any(
            value is not None and (not isinstance(value, str) or not value.strip())
            for value in (response_id, candidate_id)
        ):
            return False
        with self._connect() as db:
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
                        self.clock(),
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
        self, operation_id: str, *, account_key: str, chat_id: str, response_id: str, candidate_id: str
    ) -> bool:
        """Bind an observed plan turn once, without replacing a different identity."""
        if not all((account_key, chat_id, response_id, candidate_id)):
            return False
        with self._connect() as db:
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
                        self.clock(),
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
        self, operation_id: str, *, account_key: str, chat_id: str, response_id: str, candidate_id: str
    ) -> bool:
        """Commit definite rejection only while confirmation remains unclaimed."""
        if not all((account_key, chat_id, response_id, candidate_id)):
            return False
        with self._connect() as db:
            return (
                db.execute(
                    """UPDATE operations SET state='failed',phase='plan_rejected',cleanup_protected=0,
                   error_code='UPSTREAM_REJECTED',verification_status='research_rejection_observed',updated_at=?
                   WHERE operation_id=? AND account_key IN (?,?) AND upstream_chat_id=? AND upstream_response_id=?
                     AND upstream_candidate_id=? AND phase='plan_outcome_unverified' AND cleanup_protected=1""",
                    (self.clock(), operation_id, *_account_parameters(account_key), chat_id, response_id, candidate_id),
                ).rowcount
                == 1
            )

    def claim_research_confirmation(self, operation_id: str, *, expected_phase: str) -> bool:
        """Claim exactly one confirmation before any upstream confirmation request."""
        if expected_phase not in {"plan_created", "plan_outcome_unverified"}:
            raise ValueError("invalid confirmation claim phase")
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE operations SET phase='confirmation_requested', updated_at=?
                   WHERE operation_id=? AND phase=? AND cleanup_protected=1
                     AND upstream_chat_id IS NOT NULL
                     AND cleanup_state NOT IN ('completed', 'already_completed')""",
                (self.clock(), operation_id, expected_phase),
            )
            return bool(cursor.rowcount)

    def release_cleanup(self, operation_id: str) -> None:
        """Release only after a report was obtained or a definite pre-start failure."""
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE operations SET cleanup_protected=0, updated_at=? WHERE operation_id=?",
                (self.clock(), operation_id),
            )
            if cursor.rowcount != 1:
                raise LookupError("operation not found")

    def observe_task_deletion(self, chat_id: str) -> None:
        """Reconcile local Task ownership and cleanup state after verified deletion."""
        if not chat_id:
            return
        account = current_account_key()
        if not account:
            return
        scope = _account_parameters(account)
        now = self.clock()
        with self._connect() as db:
            db.execute(
                f"DELETE FROM task_schedule_guards WHERE account_key IN ({','.join('?' for _ in scope)}) AND chat_id=?",
                (*scope, chat_id),
            )
            rows = db.execute(
                f"""SELECT operation_id, operation, state, phase, retain_chat, cleanup_state
                   FROM operations
                   WHERE upstream_chat_id=? AND account_key IN ({','.join('?' for _ in scope)})""",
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

    def update_cleanup(self, operation_id: str, state: str) -> None:
        with self._connect() as db:
            cursor = db.execute(
                "UPDATE operations SET cleanup_state=?, updated_at=? WHERE operation_id=?",
                (state, self.clock(), operation_id),
            )
            if cursor.rowcount != 1:
                raise LookupError("operation not found")

    def reconcile_media_cleanup(self, expected: OperationRecord) -> bool:
        """Apply verified cleanup to one unchanged Web media snapshot."""
        with self._connect() as db:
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
            if row is None or not account_matches(expected.account_key, current_account_key()):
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
                    (self.clock(), state, phase, verification, error, expected.operation_id),
                ).rowcount
                == 1
            )

    def update(
        self,
        operation_id: str,
        *,
        state: str,
        phase: str,
        upstream_chat_id: str | None = None,
        upstream_operation_id: str | None = None,
        verification_status: str = "not_observed",
    ) -> None:
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE operations SET state=?, phase=?, updated_at=?,
                upstream_chat_id=COALESCE(?, upstream_chat_id),
                upstream_operation_id=COALESCE(?, upstream_operation_id),
                verification_status=? WHERE operation_id=? AND (state != 'completed' OR ? = 'completed')""",
                (
                    state,
                    phase,
                    self.clock(),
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

    def configure_media(
        self,
        operation_id: str,
        media_type: str,
        output_dir: str,
        filename: str,
        request_model: str | None,
        effective_backend: str | None,
        *,
        worker_token: str | None = None,
    ) -> bool:
        """Persist only modality, model metadata and the requested Artifact destination."""
        if media_type not in {"image", "video", "music"}:
            raise ValueError("unsupported media type")
        if not filename or Path(filename).name != filename or filename in {".", ".."}:
            raise ValueError("invalid artifact filename")
        destination = str(Path(output_dir).expanduser().resolve())
        values = (media_type, destination, filename, request_model, effective_backend)
        with self._connect() as db:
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
                (*values, self.clock(), operation_id),
            )
            return True

    def claim_worker(self, operation_id: str, worker_token: str, *, stale_after_seconds: float = 60) -> bool:
        """Claim a worker lease without changing the saved upstream workflow phase."""
        now = self.clock()
        with self._connect() as db:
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

    def bind_worker(self, operation_id: str, worker_token: str, pid: int) -> bool:
        with self._connect() as db:
            return (
                db.execute(
                    "UPDATE operations SET worker_pid=? WHERE operation_id=? AND worker_token=?",
                    (pid, operation_id, worker_token),
                ).rowcount
                == 1
            )

    def heartbeat_worker(self, operation_id: str, worker_token: str) -> bool:
        with self._connect() as db:
            return (
                db.execute(
                    "UPDATE operations SET heartbeat_at=? WHERE operation_id=? AND worker_token=?",
                    (self.clock(), operation_id, worker_token),
                ).rowcount
                == 1
            )

    def is_worker_owner(self, operation_id: str, worker_token: str) -> bool:
        with self._connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM operations WHERE operation_id=? AND worker_token=?",
                    (operation_id, worker_token),
                ).fetchone()
                is not None
            )

    def retire_worker(self, operation_id: str, worker_token: str) -> None:
        with self._connect() as db:
            db.execute(
                """UPDATE operations SET worker_token=NULL, worker_pid=NULL, heartbeat_at=NULL
                   WHERE operation_id=? AND worker_token=?""",
                (operation_id, worker_token),
            )

    def reap_stale_workers(self, *, stale_after_seconds: float = 60.0) -> int:
        """Clear expired worker leases on non-terminal rows so dead operations can be reclaimed.

        Only heartbeats older than ``stale_after_seconds`` (or missing heartbeats on
        leased rows) are reaped; actively heartbeating workers are left untouched, so
        cross-host and mock PIDs behave deterministically.
        """
        cutoff = self.clock() - stale_after_seconds
        with self._connect() as db:
            cursor = db.execute(
                """UPDATE operations SET worker_token=NULL, worker_pid=NULL, heartbeat_at=NULL
                   WHERE state IN ('queued', 'running', 'partial')
                     AND worker_token IS NOT NULL
                     AND (heartbeat_at IS NULL OR heartbeat_at < ?)""",
                (cutoff,),
            )
            return cursor.rowcount

    def begin_omni_video(self, operation_id: str, *, worker_token: str) -> bool:
        """Durably claim the one paid submission before sending it."""
        with self._connect() as db:
            return (
                db.execute(
                    """UPDATE operations SET state='running',phase='omni_dispatching',updated_at=?
                   WHERE operation_id=? AND worker_token=? AND account_key=? AND effective_backend=?
                     AND phase='created' AND upstream_operation_id IS NULL""",
                    (
                        self.clock(),
                        operation_id,
                        worker_token,
                        omni_video_owner(omni_video_api_key()),
                        OMNI_VIDEO_API_BACKEND,
                    ),
                ).rowcount
                == 1
            )

    def checkpoint_omni_interaction(self, operation_id: str, interaction_id: str, *, worker_token: str) -> bool:
        """Save the first accepted interaction, so recovery can only read it."""
        with self._connect() as db:
            return (
                db.execute(
                    """UPDATE operations SET upstream_operation_id=?,state='queued',phase='omni_observing',
                   verification_status='upstream_identity_observed',updated_at=?
                   WHERE operation_id=? AND worker_token=? AND account_key=? AND effective_backend=?
                     AND phase='omni_dispatching' AND upstream_operation_id IS NULL""",
                    (
                        interaction_id,
                        self.clock(),
                        operation_id,
                        worker_token,
                        omni_video_owner(omni_video_api_key()),
                        OMNI_VIDEO_API_BACKEND,
                    ),
                ).rowcount
                == 1
            )

    def finish_omni_cleanup(self, operation_id: str, state: str, *, worker_token: str) -> bool:
        """Record an explicit retention decision or verified interaction absence."""
        if state not in {"pending", "completed", "retained"}:
            raise ValueError("unsupported Omni cleanup state")
        with self._connect() as db:
            return (
                db.execute(
                    """UPDATE operations SET cleanup_state=?,cleanup_protected=?,updated_at=?
                   WHERE operation_id=? AND worker_token=? AND account_key=? AND effective_backend=?
                     AND (state='completed' OR (state='failed' AND phase='omni_rejected'))""",
                    (
                        state,
                        int(state == "pending"),
                        self.clock(),
                        operation_id,
                        worker_token,
                        omni_video_owner(omni_video_api_key()),
                        OMNI_VIDEO_API_BACKEND,
                    ),
                ).rowcount
                == 1
            )

    def checkpoint_media(
        self,
        operation_id: str,
        *,
        worker_token: str,
        chat_id: str,
        response_id: str | None = None,
        candidate_id: str | None = None,
        selected_model: str | None = None,
        native_submission: bool = False,
    ) -> bool:
        """Protect one turn and save its dispatched selector when observed.

        ``selected_model`` comes from client selection metadata, independently
        of the caller's ``requested_model``. Missing metadata on later identity
        frames keeps the saved selector intact, including for Task workflows.
        """
        if not chat_id:
            raise ValueError("chat ID must not be blank")
        with self._connect() as db:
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
                    self.clock(),
                    operation_id,
                    worker_token,
                ),
            )
            return True

    def save_media_artifacts(
        self,
        operation_id: str,
        artifacts: tuple,
        *,
        worker_token: str,
        artifact_state: str,
        verification_status: str = "local_artifacts_verified",
    ) -> bool:
        """Atomically checkpoint completed local files, excluding URLs and response text."""
        record = self.get(operation_id)
        if record is None or not record.output_dir:
            raise ValueError("missing media destination")
        destination = Path(record.output_dir).resolve()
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
        with self._connect() as db:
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
                (artifact_state, verification_status, self.clock(), operation_id),
            )
            return True

    def get_media_artifacts(self, operation_id: str) -> tuple[dict, ...]:
        with self._connect(read_only=True) as db:
            return tuple(
                dict(row)
                for row in db.execute(
                    "SELECT artifact_id,kind,mime_type,local_path,size_bytes,sha256 FROM operation_artifacts WHERE operation_id=?",
                    (operation_id,),
                )
            )

    def save_research_result_artifact(self, expected: OperationRecord, artifact: Artifact) -> None:
        """Checkpoint one full Research report without storing its body or URLs."""
        import stat

        if (
            expected.operation not in {"gemini_research", "gemini_deep_research"}
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", expected.operation_id)
            or not expected.upstream_chat_id
            or not expected.account_key
            or not account_matches(expected.account_key, current_account_key())
        ):
            raise ValueError("Research report ownership could not be verified")
        root = self.path.resolve().parent / "artifacts"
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
        with self._connect() as db:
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
                or not account_matches(expected.account_key, current_account_key())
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
                (self.clock(), expected.operation_id),
            )

    def save_task_result_artifact(self, operation_id: str, artifact: Artifact) -> None:
        """Save a verified Task output locator and digest; never its text."""
        if not re.fullmatch(r"op_[A-Za-z0-9_-]{1,128}", operation_id):
            raise ValueError("invalid Task handle")
        destination = (self.path.resolve().parent / "artifacts" / operation_id / "task-result.md").resolve()
        if not artifact.local_path or Path(artifact.local_path).resolve() != destination:
            raise ValueError("Task result is outside its operation directory")
        content = destination.read_bytes()
        if not content or len(content) != artifact.size_bytes:
            raise ValueError("Task result was not saved")
        digest = hashlib.sha256(content).hexdigest()
        with self._connect() as db:
            record = db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if (
                record is None
                or record["operation"] not in {"gemini_run_task", "gemini_notebook_chat"}
                or not account_matches(record["account_key"], current_account_key())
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
                (str(destination.parent), self.clock(), operation_id),
            )

    def commit_task_files(
        self, operation_id: str, *, response_id: str, candidate_id: str, artifacts: tuple[Artifact, ...]
    ) -> None:
        """Atomically publish the complete same-turn file set after verifying local bytes."""
        root = (self.path.resolve().parent / "artifacts" / operation_id).resolve()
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
        with self._connect() as db:
            record = db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone()
            if (
                record is None
                or record["operation"] != "gemini_run_task"
                or not record["cleanup_protected"]
                or not account_matches(record["account_key"], current_account_key())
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

    def task_files_committed(self, operation_id: str) -> bool:
        with self._connect(read_only=True) as db:
            row = db.execute(
                """SELECT m.file_count FROM task_file_manifests m JOIN operations o USING(operation_id)
                WHERE m.operation_id=? AND m.account_key IN (?,?) AND m.account_key=o.account_key
                  AND m.response_id=o.upstream_response_id AND m.candidate_id=o.upstream_candidate_id""",
                (operation_id, *_account_parameters(current_account_key())),
            ).fetchone()
            if row is None:
                return False
            count = db.execute(
                "SELECT count(*) FROM operation_artifacts WHERE operation_id=? AND kind='file'", (operation_id,)
            ).fetchone()[0]
            return bool(count == row["file_count"])

    def checkpoint_task_result_state(self, operation_id: str, *, terminal_state: str) -> bool:
        """Persist verified answer state independently from the later cleanup decision."""
        if terminal_state not in {"completed", "failed"}:
            raise ValueError("Unsupported Task result state")
        with self._connect() as db:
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
                        self.clock(),
                        operation_id,
                        *_account_parameters(current_account_key()),
                        operation_id,
                    ),
                ).rowcount
                == 1
            )

    def release_task_result_cleanup(self, operation_id: str, *, terminal_state: str = "completed") -> bool:
        """Publish verified terminal Task output without turning failure into success."""
        if terminal_state not in {"completed", "failed"}:
            raise ValueError("Task result must have an observed terminal state")
        with self._connect() as db:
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
                        self.clock(),
                        "UPSTREAM_REJECTED" if terminal_state == "failed" else None,
                        operation_id,
                        *_account_parameters(current_account_key()),
                        operation_id,
                    ),
                ).rowcount
                == 1
            )

    def release_media_cleanup(self, operation_id: str, *, worker_token: str) -> bool:
        with self._connect() as db:
            return (
                db.execute(
                    """UPDATE operations SET cleanup_protected=0,updated_at=?
                   WHERE operation_id=? AND worker_token=? AND state='completed'
                     AND EXISTS (SELECT 1 FROM operation_artifacts WHERE operation_id=?)""",
                    (self.clock(), operation_id, worker_token, operation_id),
                ).rowcount
                == 1
            )

    def release_completed_media_cleanup(self, operation_id: str) -> bool:
        """Allow an explicit verified result read to recover an interrupted finalization."""
        with self._connect() as db:
            return (
                db.execute(
                    """UPDATE operations SET cleanup_protected=0,updated_at=? WHERE operation_id=?
                   AND media_type IS NOT NULL AND state='completed'
                   AND EXISTS (SELECT 1 FROM operation_artifacts WHERE operation_id=?)""",
                    (self.clock(), operation_id, operation_id),
                ).rowcount
                == 1
            )

    def release_failed_media_cleanup(self, operation_id: str, *, worker_token: str) -> bool:
        """Release only after the worker recorded an explicitly observed rejection."""
        with self._connect() as db:
            return (
                db.execute(
                    """UPDATE operations SET cleanup_protected=0,updated_at=? WHERE operation_id=?
                   AND worker_token=? AND media_type IS NOT NULL AND phase='media_rejected'
                   AND error_code IN ('UPSTREAM_LIMIT_EXCEEDED','ARTIFACT_NOT_RETURNED','UPSTREAM_REJECTED')""",
                    (self.clock(), operation_id, worker_token),
                ).rowcount
                == 1
            )

    def cleanup_repair_candidates(self, account_key: str) -> tuple[OperationRecord, ...]:
        """Find observed conversations belonging to this account for queue reconciliation."""
        with self._connect() as db:
            return query_cleanup_repair_candidates(db, account_key)

    def has_active_worker(self, *, now: float | None = None) -> bool:
        """Return True when any operation currently holds a live worker heartbeat."""
        cutoff = (self.clock() if now is None else now) - 60
        with self._connect(read_only=True) as db:
            return query_has_active_worker(db, cutoff)

    def recoverable_media(self, *, limit: int = 20) -> tuple[OperationRecord, ...]:
        self.reap_stale_workers()
        now = self.clock()
        with self._connect() as db:
            return query_recoverable_media(db, now=now, limit=limit)

    def recoverable_web_workflows(self, *, limit: int = 20) -> tuple[OperationRecord, ...]:
        """Resume exact reply observation or result cleanup; prompts are never replayed."""
        now = self.clock()
        with self._connect() as db:
            return query_recoverable_web_workflows(db, now=now, limit=limit)

    def recoverable_research(self, *, limit: int = 20) -> tuple[OperationRecord, ...]:
        """Original owned CIDs eligible for read-only report observation, never submission."""
        now = self.clock()
        with self._connect() as db:
            return query_recoverable_research(db, now=now, limit=limit)

    def disposable_task_records(self, chat_id: str) -> tuple[OperationRecord, ...]:
        """Only MCP-owned Tasks whose verified answer already permits cleanup."""
        with self._connect() as db:
            return query_disposable_task_records(db, chat_id, account_key=current_account_key())

    def finish_worker(
        self,
        operation_id: str,
        *,
        worker_token: str,
        state: str,
        phase: str,
        verification_status: str,
        error_code: str | None = None,
    ) -> bool:
        if state not in {"accepted", "queued", "running", "partial", "timed_out", "completed", "failed", "unavailable"}:
            raise ValueError("unsupported worker state")
        if error_code is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", error_code):
            raise ValueError("error code must be a stable identifier")
        with self._connect() as db:
            return (
                db.execute(
                    """UPDATE operations SET state=?,phase=?,verification_status=?,error_code=?,updated_at=?
                   WHERE operation_id=? AND worker_token=?
                     AND (state NOT IN ('completed','failed','unavailable','cancelled') OR state=?)
                     AND verification_status != 'task_artifact_verified'""",
                    (state, phase, verification_status, error_code, self.clock(), operation_id, worker_token, state),
                ).rowcount
                == 1
            )


from .operation_schema import (  # noqa: F401, E402
    _MEDIA_TERMINAL as _MEDIA_TERMINAL,
    account_key_scope as account_key_scope,
    dataclass as dataclass,
)
