"""Local metadata-only persistence for explicitly addressed long operations."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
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
    _MEDIA_TERMINAL as _MEDIA_TERMINAL,
    _record_from_row,
    account_key_scope as account_key_scope,
    dataclass as dataclass,
    default_operation_db_path as default_operation_db_path,
)
from .operation_store_cleanup import prune_expired_operations as _prune_expired_operations_impl
from .operation_store_crud import (
    create_operation as _create_operation_impl,
    create_or_get_operation as _create_or_get_operation_impl,
    select_operation as _select_operation_impl,
    update_operation as _update_operation_impl,
)
from .operation_store_lifecycle_mixin import OperationStoreLifecycleMixin
from .operation_store_media_mixin import OperationStoreMediaMixin
from .operation_store_migrations import (
    initialize_schema as _initialize_schema_impl,
    read_schema_ready as _read_schema_ready_impl,
)
from .secure_fs import open_sqlite_regular_nofollow


class OperationStore(OperationStoreLifecycleMixin, OperationStoreMediaMixin):
    """Store identifiers and state only, never prompts, reports or credentials."""

    _PRUNE_INTERVAL_SECONDS = 60.0

    def __init__(self, path: Path | str | None = None, *, clock: Callable[[], float] = time.time):
        self.path = Path(path) if path is not None else default_operation_db_path()
        self.clock = clock
        self._last_prune_at: float | None = None

    @contextmanager
    def _connect(self, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        with open_sqlite_regular_nofollow(self.path, timeout=30.0) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 30000")
            try:
                if read_only:
                    connection.execute("BEGIN")
                    if not self._read_schema_ready(connection):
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
        return _read_schema_ready_impl(connection)

    @staticmethod
    def _initialize_schema(connection: sqlite3.Connection, *, read_only: bool = False) -> None:
        _initialize_schema_impl(connection, read_only=read_only)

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
