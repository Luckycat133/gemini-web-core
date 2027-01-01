"""Local metadata-only persistence for explicitly addressed long operations."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from ..domain.artifacts import Artifact
from .account_identity import account_matches, current_account_key, omni_video_api_key, omni_video_owner
from .operation_schema import (
    OperationRecord,
    RETENTION_SECONDS,
    _record_from_row,
    default_operation_db_path,
)
from .operation_store_approvals import (
    begin_task_input as _begin_task_input_impl,
    claim_web_task_approval as _claim_web_task_approval_impl,
    finish_web_task_approval as _finish_web_task_approval_impl,
    has_web_task_delete_claim as _has_web_task_delete_claim_impl,
    latest_task_input_previous_turn as _latest_task_input_previous_turn_impl,
    release_unmatched_web_task_approval as _release_unmatched_web_task_approval_impl,
    release_unmatched_web_task_delete as _release_unmatched_web_task_delete_impl,
)
from .operation_store_artifacts import (
    checkpoint_task_result_state as _checkpoint_task_result_state_impl,
    commit_task_files as _commit_task_files_impl,
    get_media_artifacts as _get_media_artifacts_impl,
    release_completed_media_cleanup as _release_completed_media_cleanup_impl,
    release_failed_media_cleanup as _release_failed_media_cleanup_impl,
    release_media_cleanup as _release_media_cleanup_impl,
    release_task_result_cleanup as _release_task_result_cleanup_impl,
    save_media_artifacts as _save_media_artifacts_impl,
    save_research_result_artifact as _save_research_result_artifact_impl,
    save_task_result_artifact as _save_task_result_artifact_impl,
    task_files_committed as _task_files_committed_impl,
)
from .operation_store_cleanup import (
    attach_late_chat as _attach_late_chat_impl,
    attach_research_observation as _attach_research_observation_impl,
    bind_pending_account as _bind_pending_account_impl,
    bind_research_turn as _bind_research_turn_impl,
    claim_research_confirmation as _claim_research_confirmation_impl,
    delete_expired as _delete_expired_impl,
    has_owned_task_chat as _has_owned_task_chat_impl,
    has_task_input as _has_task_input_impl,
    is_cleanup_protected as _is_cleanup_protected_impl,
    is_mac_attached_chat as _is_mac_attached_chat_impl,
    mark_mac_attached_chat as _mark_mac_attached_chat_impl,
    observe_task_deletion as _observe_task_deletion_impl,
    prune_expired_operations as _prune_expired_operations_impl,
    reconcile_media_cleanup as _reconcile_media_cleanup_impl,
    reject_research_turn as _reject_research_turn_impl,
    release_cleanup as _release_cleanup_impl,
    task_input_dispatched as _task_input_dispatched_impl,
    update_cleanup as _update_cleanup_impl,
)
from .operation_store_crud import (
    create_operation as _create_operation_impl,
    create_or_get_operation as _create_or_get_operation_impl,
    select_operation as _select_operation_impl,
    update_operation as _update_operation_impl,
)
from .operation_store_leases import (
    begin_omni_video as _begin_omni_video_impl,
    bind_worker as _bind_worker_impl,
    checkpoint_media as _checkpoint_media_impl,
    checkpoint_omni_interaction as _checkpoint_omni_interaction_impl,
    claim_worker as _claim_worker_impl,
    configure_media as _configure_media_impl,
    finish_omni_cleanup as _finish_omni_cleanup_impl,
    finish_worker as _finish_worker_impl,
    heartbeat_worker as _heartbeat_worker_impl,
    is_worker_owner as _is_worker_owner_impl,
    reap_stale_workers as _reap_stale_workers_impl,
    retire_worker as _retire_worker_impl,
)
from .operation_store_migrations import (
    initialize_schema as _initialize_schema_impl,
    read_schema_ready as _read_schema_ready_impl,
)
from .operation_store_queries import (
    query_cleanup_repair_candidates,
    query_disposable_task_records,
    query_has_active_worker,
    query_recoverable_media,
    query_recoverable_research,
    query_recoverable_web_workflows,
)
from .secure_fs import open_sqlite_regular_nofollow


class OperationStore:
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

    def task_input_dispatched(self, operation_id: str, input_id: str) -> bool:
        with self._connect(read_only=True) as db:
            return _task_input_dispatched_impl(db, operation_id, input_id, current_account=current_account_key())

    def has_task_input(self, operation_id: str) -> bool:
        with self._connect(read_only=True) as db:
            return _has_task_input_impl(db, operation_id, current_account=current_account_key())

    def latest_task_input_previous_turn(self, operation_id: str) -> tuple[str, str] | None:
        with self._connect(read_only=True) as db:
            return _latest_task_input_previous_turn_impl(db, operation_id, current_account=current_account_key())

    def has_web_task_delete_claim(self, account: str, chat_id: str, title_digest: str) -> bool:
        with self._connect(read_only=True) as db:
            return _has_web_task_delete_claim_impl(db, account, chat_id, title_digest)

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
        owner = current_account_key()
        if not owner or not account_matches(account, owner):
            return False
        with self._connect() as db:
            return _claim_web_task_approval_impl(
                db,
                account,
                chat_id,
                response_id,
                candidate_id,
                owner=owner,
                current_account_fn=lambda: current_account_key(),
                title_digest=title_digest,
                allow_owned=allow_owned,
            )

    def release_unmatched_web_task_approval(
        self, account: str, chat_id: str, response_id: str, candidate_id: str
    ) -> None:
        owner = current_account_key()
        if not owner or not account_matches(account, owner):
            return
        with self._connect() as db:
            _release_unmatched_web_task_approval_impl(
                db, chat_id, response_id, candidate_id, owner=owner, current_account_fn=lambda: current_account_key()
            )

    def release_unmatched_web_task_delete(
        self, account: str, chat_id: str, response_id: str, candidate_id: str, *, title_digest: str
    ) -> None:
        owner = current_account_key()
        if not owner or not account_matches(account, owner):
            return
        with self._connect() as db:
            _release_unmatched_web_task_delete_impl(
                db,
                chat_id,
                response_id,
                candidate_id,
                title_digest=title_digest,
                owner=owner,
                current_account_fn=lambda: current_account_key(),
            )

    def finish_web_task_approval(
        self, account: str, chat_id: str, response_id: str, candidate_id: str, *, continuation_verified: bool
    ) -> None:
        owner = current_account_key()
        if not owner or not account_matches(account, owner):
            return
        with self._connect() as db:
            _finish_web_task_approval_impl(
                db,
                chat_id,
                response_id,
                candidate_id,
                continuation_verified=continuation_verified,
                owner=owner,
                current_account_fn=lambda: current_account_key(),
            )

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
        account = current_account_key()
        if not account or not all((input_id, response_id, candidate_id, worker_token)):
            return False
        with self._connect() as db:
            return _begin_task_input_impl(
                db,
                operation_id,
                input_id,
                response_id=response_id,
                candidate_id=candidate_id,
                worker_token=worker_token,
                expected_worker_token=expected_worker_token,
                account=account,
                now=self.clock(),
            )

    def mark_mac_attached_chat(self, account_key: str | None, chat_id: str) -> None:
        if not account_key or not chat_id:
            return
        with self._connect() as db:
            _mark_mac_attached_chat_impl(db, account_key, chat_id, now=self.clock())

    def is_mac_attached_chat(self, account_key: str | None, chat_id: str) -> bool:
        if not account_key or not chat_id:
            return False
        with self._connect(read_only=True) as db:
            return _is_mac_attached_chat_impl(db, account_key, chat_id)

    def bind_pending_account(self, operation_id: str, *, worker_token: str, account_key: str) -> bool:
        with self._connect() as db:
            return _bind_pending_account_impl(
                db, operation_id, worker_token=worker_token, account_key=account_key, now=self.clock()
            )

    def delete_expired(self, operation_id: str) -> None:
        with self._connect() as db:
            _delete_expired_impl(db, operation_id, now=self.clock())

    def is_cleanup_protected(self, chat_id: str, account_key: str | None = None) -> bool:
        with self._connect(read_only=True) as db:
            return _is_cleanup_protected_impl(db, self.path, chat_id, account_key, now=self.clock())

    def has_owned_task_chat(self, account_key: str, chat_id: str) -> bool:
        with self._connect(read_only=True) as db:
            return _has_owned_task_chat_impl(db, account_key, chat_id)

    def attach_late_chat(self, operation_id: str, chat_id: str) -> bool:
        with self._connect() as db:
            return _attach_late_chat_impl(db, operation_id, chat_id)

    def attach_research_observation(
        self,
        operation_id: str,
        chat_id: str,
        *,
        account_key: str,
        response_id: str | None = None,
        candidate_id: str | None = None,
    ) -> bool:
        if not all(isinstance(v, str) and v.strip() for v in (operation_id, chat_id, account_key)) or any(
            v is not None and (not isinstance(v, str) or not v.strip()) for v in (response_id, candidate_id)
        ):
            return False
        with self._connect() as db:
            return _attach_research_observation_impl(
                db,
                operation_id,
                chat_id,
                account_key=account_key,
                response_id=response_id,
                candidate_id=candidate_id,
                now=self.clock(),
            )

    def bind_research_turn(
        self, operation_id: str, *, account_key: str, chat_id: str, response_id: str, candidate_id: str
    ) -> bool:
        if not all((account_key, chat_id, response_id, candidate_id)):
            return False
        with self._connect() as db:
            return _bind_research_turn_impl(
                db,
                operation_id,
                account_key=account_key,
                chat_id=chat_id,
                response_id=response_id,
                candidate_id=candidate_id,
                now=self.clock(),
            )

    def reject_research_turn(
        self, operation_id: str, *, account_key: str, chat_id: str, response_id: str, candidate_id: str
    ) -> bool:
        if not all((account_key, chat_id, response_id, candidate_id)):
            return False
        with self._connect() as db:
            return _reject_research_turn_impl(
                db,
                operation_id,
                account_key=account_key,
                chat_id=chat_id,
                response_id=response_id,
                candidate_id=candidate_id,
                now=self.clock(),
            )

    def claim_research_confirmation(self, operation_id: str, *, expected_phase: str) -> bool:
        with self._connect() as db:
            return _claim_research_confirmation_impl(db, operation_id, expected_phase=expected_phase, now=self.clock())

    def release_cleanup(self, operation_id: str) -> None:
        with self._connect() as db:
            _release_cleanup_impl(db, operation_id, now=self.clock())

    def observe_task_deletion(self, chat_id: str) -> int:
        if not chat_id:
            return 0
        account = current_account_key()
        if not account:
            return 0
        with self._connect() as db:
            return _observe_task_deletion_impl(db, chat_id, account=account, now=self.clock())

    def update_cleanup(self, operation_id: str, state: str) -> None:
        with self._connect() as db:
            _update_cleanup_impl(db, operation_id, state, now=self.clock())

    def reconcile_media_cleanup(self, expected: OperationRecord) -> bool:
        with self._connect() as db:
            return _reconcile_media_cleanup_impl(db, expected, current_account=current_account_key(), now=self.clock())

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
        with self._connect() as db:
            return _configure_media_impl(
                db,
                operation_id,
                media_type,
                output_dir,
                filename,
                request_model,
                effective_backend,
                worker_token=worker_token,
                now=self.clock(),
            )

    def claim_worker(self, operation_id: str, worker_token: str, *, stale_after_seconds: float = 60) -> bool:
        now = self.clock()
        with self._connect() as db:
            return _claim_worker_impl(db, operation_id, worker_token, now=now, stale_after_seconds=stale_after_seconds)

    def bind_worker(self, operation_id: str, worker_token: str, pid: int) -> bool:
        with self._connect() as db:
            return _bind_worker_impl(db, operation_id, worker_token, pid)

    def heartbeat_worker(self, operation_id: str, worker_token: str) -> bool:
        with self._connect() as db:
            return _heartbeat_worker_impl(db, operation_id, worker_token, now=self.clock())

    def is_worker_owner(self, operation_id: str, worker_token: str) -> bool:
        with self._connect(read_only=True) as db:
            return _is_worker_owner_impl(db, operation_id, worker_token)

    def retire_worker(self, operation_id: str, worker_token: str) -> None:
        with self._connect() as db:
            _retire_worker_impl(db, operation_id, worker_token)

    def reap_stale_workers(self, *, stale_after_seconds: float = 60.0) -> int:
        cutoff = self.clock() - stale_after_seconds
        with self._connect() as db:
            return _reap_stale_workers_impl(db, cutoff=cutoff)

    def begin_omni_video(self, operation_id: str, *, worker_token: str) -> bool:
        with self._connect() as db:
            return _begin_omni_video_impl(
                db,
                operation_id,
                worker_token=worker_token,
                omni_owner=omni_video_owner(omni_video_api_key()),
                now=self.clock(),
            )

    def checkpoint_omni_interaction(self, operation_id: str, interaction_id: str, *, worker_token: str) -> bool:
        with self._connect() as db:
            return _checkpoint_omni_interaction_impl(
                db,
                operation_id,
                interaction_id,
                worker_token=worker_token,
                omni_owner=omni_video_owner(omni_video_api_key()),
                now=self.clock(),
            )

    def finish_omni_cleanup(self, operation_id: str, state: str, *, worker_token: str) -> bool:
        with self._connect() as db:
            return _finish_omni_cleanup_impl(
                db,
                operation_id,
                state,
                worker_token=worker_token,
                omni_owner=omni_video_owner(omni_video_api_key()),
                now=self.clock(),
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
        with self._connect() as db:
            return _checkpoint_media_impl(
                db,
                operation_id,
                worker_token=worker_token,
                chat_id=chat_id,
                response_id=response_id,
                candidate_id=candidate_id,
                selected_model=selected_model,
                native_submission=native_submission,
                now=self.clock(),
            )

    def save_media_artifacts(
        self,
        operation_id: str,
        artifacts: tuple,
        *,
        worker_token: str,
        artifact_state: str,
        verification_status: str = "local_artifacts_verified",
    ) -> bool:
        record = self.get(operation_id)
        output_dir = record.output_dir if record is not None else None
        with self._connect() as db:
            return _save_media_artifacts_impl(
                db,
                operation_id,
                output_dir,
                artifacts,
                worker_token=worker_token,
                artifact_state=artifact_state,
                verification_status=verification_status,
                now=self.clock(),
            )

    def get_media_artifacts(self, operation_id: str) -> tuple[dict, ...]:
        with self._connect(read_only=True) as db:
            return _get_media_artifacts_impl(db, operation_id)

    def save_research_result_artifact(self, expected: OperationRecord, artifact: Artifact) -> None:
        with self._connect() as db:
            _save_research_result_artifact_impl(
                db, self.path, expected, artifact, current_account=current_account_key(), now=self.clock()
            )

    def save_task_result_artifact(self, operation_id: str, artifact: Artifact) -> None:
        with self._connect() as db:
            _save_task_result_artifact_impl(
                db, self.path, operation_id, artifact, current_account=current_account_key(), now=self.clock()
            )

    def commit_task_files(
        self, operation_id: str, *, response_id: str, candidate_id: str, artifacts: tuple[Artifact, ...]
    ) -> None:
        with self._connect() as db:
            _commit_task_files_impl(
                db,
                self.path,
                operation_id,
                response_id=response_id,
                candidate_id=candidate_id,
                artifacts=artifacts,
                current_account=current_account_key(),
            )

    def task_files_committed(self, operation_id: str) -> bool:
        with self._connect(read_only=True) as db:
            return _task_files_committed_impl(db, operation_id, current_account=current_account_key())

    def checkpoint_task_result_state(self, operation_id: str, *, terminal_state: str) -> bool:
        with self._connect() as db:
            return _checkpoint_task_result_state_impl(
                db,
                operation_id,
                terminal_state=terminal_state,
                current_account=current_account_key(),
                now=self.clock(),
            )

    def release_task_result_cleanup(self, operation_id: str, *, terminal_state: str = "completed") -> bool:
        with self._connect() as db:
            return _release_task_result_cleanup_impl(
                db,
                operation_id,
                terminal_state=terminal_state,
                current_account=current_account_key(),
                now=self.clock(),
            )

    def release_media_cleanup(self, operation_id: str, *, worker_token: str) -> bool:
        with self._connect() as db:
            return _release_media_cleanup_impl(db, operation_id, worker_token=worker_token, now=self.clock())

    def release_completed_media_cleanup(self, operation_id: str) -> bool:
        with self._connect() as db:
            return _release_completed_media_cleanup_impl(db, operation_id, now=self.clock())

    def release_failed_media_cleanup(self, operation_id: str, *, worker_token: str) -> bool:
        with self._connect() as db:
            return _release_failed_media_cleanup_impl(db, operation_id, worker_token=worker_token, now=self.clock())

    def cleanup_repair_candidates(self, account_key: str) -> tuple[OperationRecord, ...]:
        if not account_key:
            return ()
        with self._connect() as db:
            return query_cleanup_repair_candidates(db, account_key)

    def has_active_worker(self, *, now: float | None = None) -> bool:
        cutoff = (self.clock() if now is None else now) - 60
        with self._connect(read_only=True) as db:
            return query_has_active_worker(db, cutoff)

    def recoverable_media(self, *, limit: int = 20) -> tuple[OperationRecord, ...]:
        self.reap_stale_workers()
        api_owner = omni_video_owner(omni_video_api_key())
        web_owner = current_account_key()
        now = self.clock()
        with self._connect() as db:
            return query_recoverable_media(db, now=now, limit=limit, api_owner=api_owner, web_owner=web_owner)

    def recoverable_web_workflows(self, *, limit: int = 20) -> tuple[OperationRecord, ...]:
        account = current_account_key()
        now = self.clock()
        with self._connect() as db:
            return query_recoverable_web_workflows(db, now=now, limit=limit, account_key=account)

    def recoverable_research(self, *, limit: int = 20) -> tuple[OperationRecord, ...]:
        account = current_account_key()
        if not account:
            return ()
        now = self.clock()
        with self._connect() as db:
            return query_recoverable_research(db, now=now, limit=limit, account_key=account)

    def disposable_task_records(self, chat_id: str) -> tuple[OperationRecord, ...]:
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
        with self._connect() as db:
            return _finish_worker_impl(
                db,
                operation_id,
                worker_token=worker_token,
                state=state,
                phase=phase,
                verification_status=verification_status,
                error_code=error_code,
                now=self.clock(),
            )


from .operation_schema import (  # noqa: F401, E402
    _MEDIA_TERMINAL as _MEDIA_TERMINAL,
    account_key_scope as account_key_scope,
    dataclass as dataclass,
)
