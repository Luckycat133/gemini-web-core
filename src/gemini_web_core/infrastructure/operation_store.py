"""Local metadata-only persistence for explicitly addressed long operations."""

from __future__ import annotations

import os
import sqlite3
import stat
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from .account_identity import (  # noqa: F401
    account_matches as account_matches,
    current_account_key as current_account_key,
    omni_video_api_key as omni_video_api_key,
    omni_video_owner as omni_video_owner,
)
from .operation_schema import (  # noqa: F401
    OperationRecord as OperationRecord,
    RETENTION_SECONDS as RETENTION_SECONDS,
    SCHEMA_VERSION,
    _COLUMNS,
    _MEDIA_COLUMNS,
    _MEDIA_TERMINAL as _MEDIA_TERMINAL,
    _TABLES,
    _V1_COLUMNS,
    _V2_COLUMNS,
    _V3_COLUMNS,
    _V4_COLUMNS,
    _V5_COLUMNS,
    _record_from_row,
    account_key_scope as account_key_scope,
    dataclass as dataclass,
    default_operation_db_path as default_operation_db_path,
)
from .operation_store_cleanup import prune_expired_operations as _prune_expired_operations_impl
from .operation_store_lifecycle_mixin import OperationStoreLifecycleMixin
from .operation_store_media_mixin import OperationStoreMediaMixin
from .operation_store_queries import (
    create_operation as _create_operation_impl,
    create_or_get_operation as _create_or_get_operation_impl,
    select_operation as _select_operation_impl,
    update_operation as _update_operation_impl,
)
from .secure_fs import open_sqlite_persistent_nofollow, open_sqlite_regular_nofollow as open_sqlite_regular_nofollow

_ORIGINAL_SQLITE_CONNECT = sqlite3.connect


def _close_cached_connections(conns: set[sqlite3.Connection], lock: threading.Lock) -> None:
    with lock:
        items = list(conns)
        conns.clear()
    for conn in items:
        with suppress(Exception):
            conn.close()


def read_schema_ready(connection: sqlite3.Connection) -> bool:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError("operation database schema is newer than supported")
    if version < SCHEMA_VERSION:
        return False
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not _TABLES.issubset(tables):
        return False
    if not _COLUMNS.issubset({row[1] for row in connection.execute("PRAGMA table_info(operations)")}):
        raise RuntimeError("operation database schema is incompatible")
    return True


def initialize_schema(connection: sqlite3.Connection, *, read_only: bool = False) -> None:
    _ = read_only
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.OperationalError:
        pass
    connection.execute("BEGIN IMMEDIATE")
    try:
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
        column_migrations: tuple[tuple[int, frozenset[str], frozenset[str], tuple[tuple[str, str], ...]], ...] = (
            (
                2,
                frozenset(_V1_COLUMNS),
                frozenset(_V2_COLUMNS),
                (
                    ("retain_chat", "INTEGER NOT NULL DEFAULT 1"),
                    ("delete_after_seconds", "INTEGER"),
                    ("cleanup_state", "TEXT NOT NULL DEFAULT 'not_scheduled'"),
                ),
            ),
            (3, frozenset(_V2_COLUMNS), frozenset(_V3_COLUMNS), (("cleanup_protected", "INTEGER NOT NULL DEFAULT 1"),)),
            (
                4,
                frozenset(_V3_COLUMNS),
                frozenset(_V4_COLUMNS),
                (("requested_model", "TEXT"), ("thinking_level", "TEXT")),
            ),
            (
                5,
                frozenset(_V4_COLUMNS),
                frozenset(_V5_COLUMNS),
                tuple(
                    (column, "INTEGER" if column == "worker_pid" else "REAL" if column == "heartbeat_at" else "TEXT")
                    for column in sorted(_MEDIA_COLUMNS)
                ),
            ),
            (
                6,
                frozenset(_V5_COLUMNS),
                frozenset(_COLUMNS),
                (("account_key", "TEXT"), ("account_binding_pending", "INTEGER NOT NULL DEFAULT 0")),
            ),
        )
        for target_version, expected_before, expected_after, additions in column_migrations:
            if version < target_version and columns == expected_before:
                for column_name, column_spec in additions:
                    connection.execute(f"ALTER TABLE operations ADD COLUMN {column_name} {column_spec}")
                columns = set(expected_after)
        if columns != _COLUMNS:
            raise RuntimeError("operation database schema is incompatible")
        if version < SCHEMA_VERSION:
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        for ddl in (
            """CREATE TABLE IF NOT EXISTS task_schedule_guards (
                account_key TEXT NOT NULL, schedule_id TEXT NOT NULL, chat_id TEXT NOT NULL,
                observed_at REAL NOT NULL, PRIMARY KEY(account_key,schedule_id))""",
            """CREATE TABLE IF NOT EXISTS operation_artifacts (
                operation_id TEXT NOT NULL, artifact_id TEXT NOT NULL,
                kind TEXT NOT NULL, mime_type TEXT NOT NULL, local_path TEXT NOT NULL,
                size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL,
                PRIMARY KEY (operation_id, artifact_id))""",
            """CREATE TABLE IF NOT EXISTS task_file_manifests (
                operation_id TEXT PRIMARY KEY, account_key TEXT NOT NULL,
                response_id TEXT NOT NULL, candidate_id TEXT NOT NULL, file_count INTEGER NOT NULL)""",
            """CREATE TABLE IF NOT EXISTS task_inputs (
                operation_id TEXT NOT NULL, input_id TEXT NOT NULL, account_key TEXT NOT NULL,
                previous_response_id TEXT NOT NULL, previous_candidate_id TEXT NOT NULL,
                created_at REAL NOT NULL, PRIMARY KEY (operation_id,input_id))""",
            """CREATE TABLE IF NOT EXISTS web_task_approval_claims (
                account_key TEXT NOT NULL, chat_id TEXT NOT NULL, response_id TEXT NOT NULL,
                candidate_id TEXT NOT NULL, state TEXT NOT NULL,
                PRIMARY KEY (account_key,chat_id,response_id,candidate_id))""",
            """CREATE TABLE IF NOT EXISTS web_task_delete_claims (
                account_key TEXT NOT NULL, chat_id TEXT NOT NULL, title_digest TEXT NOT NULL,
                PRIMARY KEY (account_key,chat_id,title_digest))""",
            """CREATE TABLE IF NOT EXISTS mac_attached_task_chats (
                account_key TEXT NOT NULL, chat_id TEXT NOT NULL, seen_at REAL NOT NULL,
                PRIMARY KEY (account_key,chat_id))""",
            "CREATE INDEX IF NOT EXISTS idx_mac_attached_seen_at ON mac_attached_task_chats(seen_at)",
            """CREATE TABLE IF NOT EXISTS operation_image_sources (
                operation_id TEXT PRIMARY KEY, source_operation_id TEXT NOT NULL, source_artifact_id TEXT NOT NULL)""",
            """CREATE TRIGGER IF NOT EXISTS operation_image_sources_delete AFTER DELETE ON operations
                BEGIN DELETE FROM operation_image_sources WHERE operation_id=OLD.operation_id; END""",
        ):
            connection.execute(ddl)
        connection.commit()
    except BaseException:
        with suppress(Exception):
            connection.rollback()
        raise


class OperationStore(OperationStoreLifecycleMixin, OperationStoreMediaMixin):
    """Store identifiers and state only, never prompts, reports or credentials."""

    _PRUNE_INTERVAL_SECONDS = 60.0

    def __init__(self, path: Path | str | None = None, *, clock: Callable[[], float] = time.time):
        self.path = Path(path) if path is not None else default_operation_db_path()
        self.clock = clock
        self._last_prune_at: float | None = None
        self._local = threading.local()
        self._conns_lock = threading.Lock()
        self._open_conns: set[sqlite3.Connection] = set()
        self._finalizer = weakref.finalize(self, _close_cached_connections, self._open_conns, self._conns_lock)

    def close(self) -> None:
        """Close all cached thread-local SQLite connections for this store."""
        self._local = threading.local()
        _close_cached_connections(self._open_conns, self._conns_lock)

    def _evict_local_conn(self) -> None:
        entry = getattr(self._local, "entry", None)
        self._local.entry = None
        if entry is not None:
            conn = entry[0]
            with self._conns_lock:
                self._open_conns.discard(conn)
            with suppress(Exception):
                conn.close()

    def _acquire_connection(self, *, read_only: bool) -> sqlite3.Connection:
        entry = getattr(self._local, "entry", None)
        if entry is not None:
            conn, cached_path, file_id, parent_id, data_ver = entry
            if cached_path == self.path:
                try:
                    st = os.lstat(self.path)
                    pst = os.lstat(self.path.parent)
                    if (
                        stat.S_ISREG(st.st_mode)
                        and stat.S_ISDIR(pst.st_mode)
                        and (st.st_dev, st.st_ino) == file_id
                        and (pst.st_dev, pst.st_ino) == parent_id
                    ):
                        if st.st_mode & 0o077:
                            with suppress(OSError):
                                os.chmod(self.path, 0o600)
                        if pst.st_mode & 0o077:
                            with suppress(OSError):
                                os.chmod(self.path.parent, 0o700)
                        cur_ver = conn.execute("PRAGMA data_version").fetchone()[0]
                        if cur_ver != data_ver:
                            try:
                                if read_only:
                                    if not self._read_schema_ready(conn):
                                        self._initialize_schema(conn, read_only=True)
                                else:
                                    self._initialize_schema(conn, read_only=False)
                            except BaseException:
                                self._evict_local_conn()
                                raise
                            self._local.entry = (conn, cached_path, file_id, parent_id, cur_ver)
                        return conn
                except (OSError, sqlite3.Error):
                    pass
            self._evict_local_conn()

        conn, file_id, parent_id = open_sqlite_persistent_nofollow(self.path, timeout=30.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 30000")
            if read_only:
                conn.execute("BEGIN")
                if not self._read_schema_ready(conn):
                    conn.rollback()
                    self._initialize_schema(conn, read_only=True)
                else:
                    conn.rollback()
            else:
                self._initialize_schema(conn, read_only=False)
            data_ver = conn.execute("PRAGMA data_version").fetchone()[0]
        except BaseException:
            with suppress(Exception):
                conn.close()
            raise
        with self._conns_lock:
            self._open_conns.add(conn)
        self._local.entry = (conn, self.path, file_id, parent_id, data_ver)
        return conn

    @contextmanager
    def _connect(self, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        if sqlite3.connect is not _ORIGINAL_SQLITE_CONNECT:
            with open_sqlite_regular_nofollow(self.path, timeout=30.0) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA busy_timeout = 30000")
                if read_only:
                    connection.execute("BEGIN")
                    if not self._read_schema_ready(connection):
                        connection.rollback()
                        self._initialize_schema(connection, read_only=True)
                else:
                    self._initialize_schema(connection, read_only=False)
                with connection:
                    yield connection
            return
        connection = self._acquire_connection(read_only=read_only)
        try:
            if read_only:
                yield connection
            else:
                with connection:
                    yield connection
        except sqlite3.OperationalError:
            self._evict_local_conn()
            raise

    @staticmethod
    def _read_schema_ready(connection: sqlite3.Connection) -> bool:
        return read_schema_ready(connection)

    @staticmethod
    def _initialize_schema(connection: sqlite3.Connection, *, read_only: bool = False) -> None:
        initialize_schema(connection, read_only=read_only)

    def _maybe_prune_expired_operations(
        self, db: sqlite3.Connection, now: float, *, exclude_operation_id: str | None = None
    ) -> None:
        if self._last_prune_at is not None and (now - self._last_prune_at) < self._PRUNE_INTERVAL_SECONDS:
            return
        self._prune_expired_operations(db, now - RETENTION_SECONDS, exclude_operation_id=exclude_operation_id)
        self._last_prune_at = now

    @staticmethod
    def _prune_expired_operations(
        db: sqlite3.Connection, cutoff: float, *, exclude_operation_id: str | None = None
    ) -> None:
        _prune_expired_operations_impl(db, cutoff, exclude_operation_id=exclude_operation_id)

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
        with self._connect() as db:
            self._maybe_prune_expired_operations(db, now)
            _create_operation_impl(
                db,
                operation_id,
                operation,
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
                requested_model=requested_model,
                thinking_level=thinking_level,
                now=now,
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
        now = self.clock()
        with self._connect() as db:
            self._maybe_prune_expired_operations(db, now, exclude_operation_id=operation_id)
            return _create_or_get_operation_impl(
                db,
                operation_id,
                operation,
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
                requested_model=requested_model,
                thinking_level=thinking_level,
                media_type=media_type,
                output_dir=output_dir,
                filename=filename,
                request_model=request_model,
                effective_backend=effective_backend,
                source_operation_id=source_operation_id,
                source_artifact_id=source_artifact_id,
                now=now,
            )

    @staticmethod
    def _select_operation(db: sqlite3.Connection, operation_id: str) -> sqlite3.Row | None:
        return _select_operation_impl(db, operation_id)

    def get(self, operation_id: str) -> OperationRecord | None:
        with self._connect(read_only=True) as db:
            row = self._select_operation(db, operation_id)
        return _record_from_row(row) if row is not None else None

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
            _update_operation_impl(
                db,
                operation_id,
                state=state,
                phase=phase,
                upstream_chat_id=upstream_chat_id,
                upstream_operation_id=upstream_operation_id,
                verification_status=verification_status,
                now=self.clock(),
            )
