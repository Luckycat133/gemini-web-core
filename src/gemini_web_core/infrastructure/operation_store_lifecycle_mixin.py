"""Approval claims, cleanup protection, research binding, and recovery queries for OperationStore."""

from __future__ import annotations

import sys
from typing import Any

from .account_identity import account_matches, current_account_key, omni_video_api_key, omni_video_owner
from .operation_schema import OperationRecord
from .operation_store_approvals import (
    begin_task_input as _begin_task_input_impl,
    claim_web_task_approval as _claim_web_task_approval_impl,
    finish_web_task_approval as _finish_web_task_approval_impl,
    has_web_task_delete_claim as _has_web_task_delete_claim_impl,
    latest_task_input_previous_turn as _latest_task_input_previous_turn_impl,
    release_unmatched_web_task_approval as _release_unmatched_web_task_approval_impl,
    release_unmatched_web_task_delete as _release_unmatched_web_task_delete_impl,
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
    reconcile_media_cleanup as _reconcile_media_cleanup_impl,
    reject_research_turn as _reject_research_turn_impl,
    release_cleanup as _release_cleanup_impl,
    task_input_dispatched as _task_input_dispatched_impl,
    update_cleanup as _update_cleanup_impl,
)
from .operation_store_queries import (
    query_cleanup_repair_candidates,
    query_disposable_task_records,
    query_has_active_worker,
    query_recoverable_media,
    query_recoverable_research,
    query_recoverable_web_workflows,
)


def _current_account() -> str | None:
    mod = sys.modules.get("gemini_web_core.infrastructure.operation_store")
    fn = getattr(mod, "current_account_key", current_account_key) if mod is not None else current_account_key
    return fn()


class OperationStoreLifecycleMixin:
    """Approval claims, research/cleanup state transitions, and recovery queries."""

    def task_input_dispatched(self: Any, operation_id: str, input_id: str) -> bool:
        with self._connect(read_only=True) as db:
            return _task_input_dispatched_impl(db, operation_id, input_id, current_account=_current_account())

    def has_task_input(self: Any, operation_id: str) -> bool:
        with self._connect(read_only=True) as db:
            return _has_task_input_impl(db, operation_id, current_account=_current_account())

    def latest_task_input_previous_turn(self: Any, operation_id: str) -> tuple[str, str] | None:
        with self._connect(read_only=True) as db:
            return _latest_task_input_previous_turn_impl(db, operation_id, current_account=_current_account())

    def has_web_task_delete_claim(self: Any, account: str, chat_id: str, title_digest: str) -> bool:
        with self._connect(read_only=True) as db:
            return _has_web_task_delete_claim_impl(db, account, chat_id, title_digest)

    def claim_web_task_approval(
        self: Any,
        account: str,
        chat_id: str,
        response_id: str,
        candidate_id: str,
        *,
        title_digest: str | None = None,
        allow_owned: bool = False,
    ) -> bool:
        owner = _current_account()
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
                current_account_fn=_current_account,
                title_digest=title_digest,
                allow_owned=allow_owned,
            )

    def release_unmatched_web_task_approval(
        self: Any, account: str, chat_id: str, response_id: str, candidate_id: str
    ) -> None:
        owner = _current_account()
        if not owner or not account_matches(account, owner):
            return
        with self._connect() as db:
            _release_unmatched_web_task_approval_impl(
                db, chat_id, response_id, candidate_id, owner=owner, current_account_fn=_current_account
            )

    def release_unmatched_web_task_delete(
        self: Any, account: str, chat_id: str, response_id: str, candidate_id: str, *, title_digest: str
    ) -> None:
        owner = _current_account()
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
                current_account_fn=_current_account,
            )

    def finish_web_task_approval(
        self: Any, account: str, chat_id: str, response_id: str, candidate_id: str, *, continuation_verified: bool
    ) -> None:
        owner = _current_account()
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
                current_account_fn=_current_account,
            )

    def begin_task_input(
        self: Any,
        operation_id: str,
        input_id: str,
        *,
        response_id: str,
        candidate_id: str,
        worker_token: str,
        expected_worker_token: str | None = None,
    ) -> bool:
        account = _current_account()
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

    def mark_mac_attached_chat(self: Any, account_key: str | None, chat_id: str) -> None:
        if not account_key or not chat_id:
            return
        now = self.clock()
        with self._connect() as db:
            self._maybe_prune_expired_operations(db, now)
            _mark_mac_attached_chat_impl(db, account_key, chat_id, now=now)

    def is_mac_attached_chat(self: Any, account_key: str | None, chat_id: str) -> bool:
        if not account_key or not chat_id:
            return False
        with self._connect(read_only=True) as db:
            return _is_mac_attached_chat_impl(db, account_key, chat_id)

    def bind_pending_account(self: Any, operation_id: str, *, worker_token: str, account_key: str) -> bool:
        with self._connect() as db:
            return _bind_pending_account_impl(
                db, operation_id, worker_token=worker_token, account_key=account_key, now=self.clock()
            )

    def delete_expired(self: Any, operation_id: str) -> None:
        with self._connect() as db:
            _delete_expired_impl(db, operation_id, now=self.clock())

    def is_cleanup_protected(self: Any, chat_id: str, account_key: str | None = None) -> bool:
        with self._connect(read_only=True) as db:
            return _is_cleanup_protected_impl(db, self.path, chat_id, account_key, now=self.clock())

    def has_owned_task_chat(self: Any, account_key: str, chat_id: str) -> bool:
        with self._connect(read_only=True) as db:
            return _has_owned_task_chat_impl(db, account_key, chat_id)

    def attach_late_chat(self: Any, operation_id: str, chat_id: str) -> bool:
        with self._connect() as db:
            return _attach_late_chat_impl(db, operation_id, chat_id)

    def attach_research_observation(
        self: Any,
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
        self: Any, operation_id: str, *, account_key: str, chat_id: str, response_id: str, candidate_id: str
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
        self: Any, operation_id: str, *, account_key: str, chat_id: str, response_id: str, candidate_id: str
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

    def claim_research_confirmation(self: Any, operation_id: str, *, expected_phase: str) -> bool:
        with self._connect() as db:
            return _claim_research_confirmation_impl(db, operation_id, expected_phase=expected_phase, now=self.clock())

    def release_cleanup(self: Any, operation_id: str) -> None:
        with self._connect() as db:
            _release_cleanup_impl(db, operation_id, now=self.clock())

    def observe_task_deletion(self: Any, chat_id: str) -> int:
        if not chat_id:
            return 0
        account = _current_account()
        if not account:
            return 0
        with self._connect() as db:
            return _observe_task_deletion_impl(db, chat_id, account=account, now=self.clock())

    def update_cleanup(self: Any, operation_id: str, state: str) -> None:
        with self._connect() as db:
            _update_cleanup_impl(db, operation_id, state, now=self.clock())

    def reconcile_media_cleanup(self: Any, expected: OperationRecord) -> bool:
        with self._connect() as db:
            return _reconcile_media_cleanup_impl(db, expected, current_account=_current_account(), now=self.clock())

    def cleanup_repair_candidates(self: Any, account_key: str) -> tuple[OperationRecord, ...]:
        if not account_key:
            return ()
        with self._connect() as db:
            return query_cleanup_repair_candidates(db, account_key)

    def has_active_worker(self: Any, *, now: float | None = None) -> bool:
        cutoff = (self.clock() if now is None else now) - 60
        with self._connect(read_only=True) as db:
            return query_has_active_worker(db, cutoff)

    def recoverable_media(self: Any, *, limit: int = 20) -> tuple[OperationRecord, ...]:
        self.reap_stale_workers()
        api_owner = omni_video_owner(omni_video_api_key())
        web_owner = _current_account()
        now = self.clock()
        with self._connect() as db:
            return query_recoverable_media(db, now=now, limit=limit, api_owner=api_owner, web_owner=web_owner)

    def recoverable_web_workflows(self: Any, *, limit: int = 20) -> tuple[OperationRecord, ...]:
        account = _current_account()
        now = self.clock()
        with self._connect() as db:
            return query_recoverable_web_workflows(db, now=now, limit=limit, account_key=account)

    def recoverable_research(self: Any, *, limit: int = 20) -> tuple[OperationRecord, ...]:
        account = _current_account()
        if not account:
            return ()
        now = self.clock()
        with self._connect() as db:
            return query_recoverable_research(db, now=now, limit=limit, account_key=account)

    def disposable_task_records(self: Any, chat_id: str) -> tuple[OperationRecord, ...]:
        with self._connect() as db:
            return query_disposable_task_records(db, chat_id, account_key=_current_account())
