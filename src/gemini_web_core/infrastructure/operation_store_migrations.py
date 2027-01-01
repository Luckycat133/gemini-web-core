"""Schema verification, migration, and guarded SQLite helpers for OperationStore."""

from __future__ import annotations

import sqlite3

from .operation_schema import (
    SCHEMA_VERSION,
    _COLUMNS,
    _MEDIA_COLUMNS,
    _TABLES,
    _V1_COLUMNS,
    _V2_COLUMNS,
    _V3_COLUMNS,
    _V4_COLUMNS,
    _V5_COLUMNS,
)


def read_schema_ready(connection: sqlite3.Connection) -> bool:
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError("operation database schema is newer than supported")
    if version < SCHEMA_VERSION:
        return False
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not _TABLES.issubset(tables):
        # Repair missing auxiliary tables before serving a read.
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
        (
            3,
            frozenset(_V2_COLUMNS),
            frozenset(_V3_COLUMNS),
            (("cleanup_protected", "INTEGER NOT NULL DEFAULT 1"),),
        ),
        (
            4,
            frozenset(_V3_COLUMNS),
            frozenset(_V4_COLUMNS),
            (
                ("requested_model", "TEXT"),
                ("thinking_level", "TEXT"),
            ),
        ),
        (
            5,
            frozenset(_V4_COLUMNS),
            frozenset(_V5_COLUMNS),
            tuple(
                (
                    column,
                    "INTEGER" if column == "worker_pid" else "REAL" if column == "heartbeat_at" else "TEXT",
                )
                for column in sorted(_MEDIA_COLUMNS)
            ),
        ),
        (
            6,
            frozenset(_V5_COLUMNS),
            frozenset(_COLUMNS),
            (
                ("account_key", "TEXT"),
                ("account_binding_pending", "INTEGER NOT NULL DEFAULT 0"),
            ),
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
    connection.execute("CREATE INDEX IF NOT EXISTS idx_mac_attached_seen_at ON mac_attached_task_chats(seen_at)")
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
    connection.commit()
