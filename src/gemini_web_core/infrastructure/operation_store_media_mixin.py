"""Worker lease, omni-video, media, and task-artifact methods for OperationStore."""

from __future__ import annotations

import sys
from typing import Any

from ..domain.artifacts import Artifact
from .account_identity import current_account_key, omni_video_api_key, omni_video_owner
from .operation_schema import OperationRecord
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


def _current_account() -> str | None:
    mod = sys.modules.get("gemini_web_core.infrastructure.operation_store")
    fn = getattr(mod, "current_account_key", current_account_key) if mod is not None else current_account_key
    return fn()


class OperationStoreMediaMixin:
    """Worker lease, media artifact, and omni-video persistence methods."""

    def configure_media(
        self: Any,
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

    def claim_worker(self: Any, operation_id: str, worker_token: str, *, stale_after_seconds: float = 60) -> bool:
        now = self.clock()
        with self._connect() as db:
            return _claim_worker_impl(db, operation_id, worker_token, now=now, stale_after_seconds=stale_after_seconds)

    def bind_worker(self: Any, operation_id: str, worker_token: str, pid: int) -> bool:
        with self._connect() as db:
            return _bind_worker_impl(db, operation_id, worker_token, pid)

    def heartbeat_worker(self: Any, operation_id: str, worker_token: str) -> bool:
        with self._connect() as db:
            return _heartbeat_worker_impl(db, operation_id, worker_token, now=self.clock())

    def is_worker_owner(self: Any, operation_id: str, worker_token: str) -> bool:
        with self._connect(read_only=True) as db:
            return _is_worker_owner_impl(db, operation_id, worker_token)

    def retire_worker(self: Any, operation_id: str, worker_token: str) -> None:
        with self._connect() as db:
            _retire_worker_impl(db, operation_id, worker_token)

    def reap_stale_workers(self: Any, *, stale_after_seconds: float = 60.0) -> int:
        cutoff = self.clock() - stale_after_seconds
        with self._connect() as db:
            return _reap_stale_workers_impl(db, cutoff=cutoff)

    def begin_omni_video(self: Any, operation_id: str, *, worker_token: str) -> bool:
        with self._connect() as db:
            return _begin_omni_video_impl(
                db,
                operation_id,
                worker_token=worker_token,
                omni_owner=omni_video_owner(omni_video_api_key()),
                now=self.clock(),
            )

    def checkpoint_omni_interaction(self: Any, operation_id: str, interaction_id: str, *, worker_token: str) -> bool:
        with self._connect() as db:
            return _checkpoint_omni_interaction_impl(
                db,
                operation_id,
                interaction_id,
                worker_token=worker_token,
                omni_owner=omni_video_owner(omni_video_api_key()),
                now=self.clock(),
            )

    def finish_omni_cleanup(self: Any, operation_id: str, state: str, *, worker_token: str) -> bool:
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
        self: Any,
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
        self: Any,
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

    def get_media_artifacts(self: Any, operation_id: str) -> tuple[dict, ...]:
        with self._connect(read_only=True) as db:
            return _get_media_artifacts_impl(db, operation_id)

    def save_research_result_artifact(self: Any, expected: OperationRecord, artifact: Artifact) -> None:
        with self._connect() as db:
            _save_research_result_artifact_impl(
                db, self.path, expected, artifact, current_account=_current_account(), now=self.clock()
            )

    def save_task_result_artifact(self: Any, operation_id: str, artifact: Artifact) -> None:
        with self._connect() as db:
            _save_task_result_artifact_impl(
                db, self.path, operation_id, artifact, current_account=_current_account(), now=self.clock()
            )

    def commit_task_files(
        self: Any, operation_id: str, *, response_id: str, candidate_id: str, artifacts: tuple[Artifact, ...]
    ) -> None:
        with self._connect() as db:
            _commit_task_files_impl(
                db,
                self.path,
                operation_id,
                response_id=response_id,
                candidate_id=candidate_id,
                artifacts=artifacts,
                current_account=_current_account(),
            )

    def task_files_committed(self: Any, operation_id: str) -> bool:
        with self._connect(read_only=True) as db:
            return _task_files_committed_impl(db, operation_id, current_account=_current_account())

    def checkpoint_task_result_state(self: Any, operation_id: str, *, terminal_state: str) -> bool:
        with self._connect() as db:
            return _checkpoint_task_result_state_impl(
                db,
                operation_id,
                terminal_state=terminal_state,
                current_account=_current_account(),
                now=self.clock(),
            )

    def release_task_result_cleanup(self: Any, operation_id: str, *, terminal_state: str = "completed") -> bool:
        with self._connect() as db:
            return _release_task_result_cleanup_impl(
                db,
                operation_id,
                terminal_state=terminal_state,
                current_account=_current_account(),
                now=self.clock(),
            )

    def release_media_cleanup(self: Any, operation_id: str, *, worker_token: str) -> bool:
        with self._connect() as db:
            return _release_media_cleanup_impl(db, operation_id, worker_token=worker_token, now=self.clock())

    def release_completed_media_cleanup(self: Any, operation_id: str) -> bool:
        with self._connect() as db:
            return _release_completed_media_cleanup_impl(db, operation_id, now=self.clock())

    def release_failed_media_cleanup(self: Any, operation_id: str, *, worker_token: str) -> bool:
        with self._connect() as db:
            return _release_failed_media_cleanup_impl(db, operation_id, worker_token=worker_token, now=self.clock())

    def finish_worker(
        self: Any,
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
