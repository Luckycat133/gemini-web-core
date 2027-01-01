"""Detached-session and unverified-turn cleanup mixin for ConversationLifecycleService."""

from __future__ import annotations

import logging
import sys
from collections.abc import Awaitable, Callable
from typing import Any

from ..constants import DEFAULT_SESSION_MAX_AGE_SECONDS
from ..domain import (
    CleanupObservation,
    CleanupState,
    DomainWarning,
    OperationState,
    is_valid_remote_chat_id,
    new_diagnostic_id,
)
from ..infrastructure.account_identity import current_account_key
from ..remote_chat_cleanup_manager import RemoteChatCleanupManager, extract_remote_chat_id
from ..session_manager import SessionData, SessionService

logger = logging.getLogger("gemini_web_core.services.lifecycle")

DeleteCallback = Callable[[str], Awaitable[bool | CleanupObservation]]


def _current_account() -> str | None:
    mod = sys.modules.get("gemini_web_core.services.lifecycle")
    fn = getattr(mod, "current_account_key", current_account_key) if mod is not None else current_account_key
    return fn()


class LifecycleCleanupMixin:
    """Detached-session cleanup, expiration draining, and cleanup warning synthesis."""

    async def _cleanup_detached_state(
        self: Any,
        state: SessionData,
        *,
        delete_callback: DeleteCallback,
        source: str,
    ) -> CleanupObservation:
        if state.unverified_chat_ids or state.pending_turn is not None:
            return self._schedule_unverified_state(state, source=source)
        cid = extract_remote_chat_id(state.session) or state.upstream_chat_id
        if cid is None or cid == "":
            return CleanupObservation(source=source)
        if not is_valid_remote_chat_id(cid):
            return CleanupObservation(state=CleanupState.INVALID_ID, source=source)
        if not state.account_key:
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)
        cleanup = self._cleanup()
        current = cleanup._account() if isinstance(cleanup, RemoteChatCleanupManager) else _current_account()
        if current != state.account_key:
            if isinstance(cleanup, RemoteChatCleanupManager):
                return cleanup.schedule_cleanup_result(
                    cid,
                    retain_chat=state.retain_chat,
                    delete_after_seconds=state.delete_after_seconds,
                    source=source,
                    _owner_account=state.account_key,
                )
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)
        if state.retain_chat:
            return self._schedule_detached_state(state, source=source)

        try:
            deleted = await delete_callback(cid)
        except Exception as error:  # noqa: BLE001 - preserve cleanup evidence from adapter failures
            cleanup = self._cleanup()
            current = cleanup._account() if isinstance(cleanup, RemoteChatCleanupManager) else _current_account()
            if current != state.account_key:
                return self._schedule_detached_state(state, source=source)
            if isinstance(cleanup, RemoteChatCleanupManager):
                return cleanup.record_cleanup_failure(
                    cid,
                    error,
                    source=source,
                    expected_account=state.account_key,
                )
            diagnostic_id = new_diagnostic_id()
            logger.warning(
                "Remote cleanup callback failed cid=%s diagnostic_id=%s error_type=%s error=%r",
                cid,
                diagnostic_id,
                type(error).__name__,
                error,
            )
            return CleanupObservation(
                state=CleanupState.FAILED,
                upstream_chat_id=cid,
                attempts=1,
                diagnostic_id=diagnostic_id,
                source=source,
            )
        cleanup = self._cleanup()
        current = cleanup._account() if isinstance(cleanup, RemoteChatCleanupManager) else _current_account()
        if current != state.account_key:
            return self._schedule_detached_state(state, source=source)
        if isinstance(deleted, CleanupObservation):
            return deleted
        observed = self.observe_cleanup(cid)
        if observed is not None:
            return observed
        if deleted:
            return CleanupObservation(
                state=CleanupState.COMPLETED,
                upstream_chat_id=cid,
                attempts=1,
                source=source,
            )

        diagnostic_id = new_diagnostic_id()
        logger.warning(
            "Remote cleanup failed without manager evidence cid=%s diagnostic_id=%s",
            cid,
            diagnostic_id,
        )
        return CleanupObservation(
            state=CleanupState.FAILED,
            upstream_chat_id=cid,
            attempts=1,
            diagnostic_id=diagnostic_id,
            source=source,
        )

    def _schedule_expired_sessions(self: Any) -> None:
        sessions = self._sessions()
        if not isinstance(sessions, SessionService):
            return
        for state in sessions.drain_expired_sessions():
            self._schedule_detached_state(state, source="session_expired")

    def _schedule_detached_state(
        self: Any,
        state: SessionData,
        *,
        source: str,
    ) -> CleanupObservation:
        if state.unverified_chat_ids or state.pending_turn is not None:
            return self._schedule_unverified_state(state, source=source)
        cid = extract_remote_chat_id(state.session) or state.upstream_chat_id
        if cid is None or cid == "":
            return CleanupObservation(source=source)
        if not is_valid_remote_chat_id(cid):
            return CleanupObservation(state=CleanupState.INVALID_ID, source=source)
        if not state.account_key:
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)
        cleanup = self._cleanup()
        if isinstance(cleanup, RemoteChatCleanupManager):
            return cleanup.schedule_cleanup_result(
                cid,
                retain_chat=state.retain_chat,
                delete_after_seconds=state.delete_after_seconds,
                source=source,
                _owner_account=state.account_key,
            )
        if _current_account() != state.account_key:
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)
        return self.schedule_cleanup(
            cid,
            retain_chat=state.retain_chat,
            delete_after_seconds=state.delete_after_seconds,
            source=source,
        )

    def _schedule_unverified_state(self: Any, state: SessionData, *, source: str) -> CleanupObservation:
        """Keep uncertain in-flight turns queued rather than deleting them at reset."""
        results: list[CleanupObservation] = []
        identities = set(state.unverified_chat_ids)
        if state.pending_turn and is_valid_remote_chat_id(state.pending_turn[0]):
            identities.add(state.pending_turn[0])
        for cid in sorted(identities):
            if not state.account_key:
                results.append(CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source))
                continue
            cleanup = self._cleanup()
            delay = (
                state.delete_after_seconds
                if state.retain_chat
                else max(
                    DEFAULT_SESSION_MAX_AGE_SECONDS,
                    state.delete_after_seconds or 0,
                )
            )
            if isinstance(cleanup, RemoteChatCleanupManager):
                result = cleanup.schedule_cleanup_result(
                    cid,
                    retain_chat=state.retain_chat,
                    delete_after_seconds=delay,
                    source=source,
                    _owner_account=state.account_key,
                    reschedule_pending=True,
                )
            elif _current_account() == state.account_key:
                result = self.schedule_cleanup(
                    cid,
                    retain_chat=state.retain_chat,
                    delete_after_seconds=delay,
                    source=source,
                    reschedule_pending=True,
                )
            else:
                result = CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)
            results.append(result)
        for status in (CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.PENDING, CleanupState.RETAINED):
            for result in results:
                if result.state is status:
                    return result
        return results[0] if results else CleanupObservation(state=CleanupState.PENDING, source=source)

    @staticmethod
    def _cleanup_summary(
        cleanup: CleanupObservation,
        *,
        success_status: str,
    ) -> tuple[OperationState, tuple[DomainWarning, ...], str]:
        if cleanup.state not in {CleanupState.FAILED, CleanupState.INVALID_ID, CleanupState.PENDING}:
            return OperationState.COMPLETED, (), success_status
        return (
            OperationState.PARTIAL,
            (LifecycleCleanupMixin._cleanup_warning(cleanup),),
            "local_state_removed_cleanup_pending"
            if cleanup.state is CleanupState.PENDING
            else "local_state_removed_cleanup_failed",
        )

    @staticmethod
    def _cleanup_warning(cleanup: CleanupObservation) -> DomainWarning:
        diagnostic_suffix = f" Diagnostic ID: {cleanup.diagnostic_id}." if cleanup.diagnostic_id else ""
        return DomainWarning(
            code="REMOTE_CHAT_CLEANUP_FAILED",
            message=(
                f"The local session was removed, but its upstream chat cleanup did not complete.{diagnostic_suffix}"
            ),
            suggested_action="Retry cleanup or inspect the diagnostic ID.",
        )
