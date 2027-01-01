"""Session state models, cleanup protection registry, and result wrappers."""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import weakref
from dataclasses import dataclass, field
from typing import Any

from .domain import (
    CleanupObservation,
    ConversationLifecycleMetadata,
    DomainError,
    DomainErrorCode,
    DomainResult,
    DomainWarning,
    OperationState,
    ResultMeta,
    SessionLifecycleState,
)
from .infrastructure.account_identity import current_account_key

_session_guard_states: weakref.WeakValueDictionary[int, Any] = weakref.WeakValueDictionary()
_session_guard_lock = threading.RLock()

SESSION_NOT_FOUND = DomainErrorCode.SESSION_NOT_FOUND.value
SESSION_RESET_WAIT_SECONDS = 30.0


def _resolve_current_account_key() -> str | None:
    sm_mod = sys.modules.get("gemini_web_core.session_manager")
    fn = getattr(sm_mod, "current_account_key", None) if sm_mod is not None else None
    if callable(fn):
        return fn()
    return current_account_key()


@dataclass
class SessionState:
    """Typed local handle and mutable lifecycle state for one upstream session."""

    session: Any = field(metadata={"domain_exclude": True})
    session_id: str = ""
    model: str = "flash"
    thinking_level: str = "standard"
    learning_mode: str | None = None
    temporary: bool = False
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    upstream_chat_id: str | None = None
    unverified_chat_ids: set[str] = field(default_factory=set, repr=False, metadata={"domain_exclude": True})
    pending_turn: tuple[str, str, str | None] | None = field(
        default=None, repr=False, metadata={"domain_exclude": True}
    )
    account_key: str | None = field(
        default_factory=_resolve_current_account_key, repr=False, metadata={"domain_exclude": True}
    )
    retain_chat: bool = False
    delete_after_seconds: int | None = None
    lifecycle_state: SessionLifecycleState = SessionLifecycleState.ACTIVE
    _send_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
        compare=False,
        metadata={"domain_exclude": True},
    )
    _policy_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
        compare=False,
        metadata={"domain_exclude": True},
    )

    def __post_init__(self) -> None:
        # Weak references neither keep reset sessions nor their responses alive.
        # A late frame can still protect its original owner while its state is
        # held by the in-flight send or pending session.
        with _session_guard_lock:
            _session_guard_states[id(self)] = self


def session_cleanup_protected(cid: str, *, account_key: str | None = None) -> bool:
    """Protect same-account in-flight or unverified sessions from automatic deletion."""
    owner = account_key or _resolve_current_account_key()
    if not owner:
        return False
    with _session_guard_lock:
        states = tuple(_session_guard_states.values())
    for state in states:
        if state.account_key != owner:
            continue
        pending = state.pending_turn
        identities = {
            value for value in (state.upstream_chat_id, getattr(state.session, "cid", None)) if isinstance(value, str)
        }
        if pending:
            identities.add(pending[0])
        identities.update(state.unverified_chat_ids)
        if cid not in identities:
            continue
        if (
            state._policy_lock.locked()
            or state._send_lock.locked()
            or cid in state.unverified_chat_ids
            or (pending and pending[0] == cid)
        ):
            return True
    return False


# Public target names plus the existing import name used by older callers.
SessionHandle = SessionState
SessionData = SessionState


@dataclass(frozen=True)
class SessionOperationData:
    """Public session state plus an adapter-only upstream response."""

    state: SessionData | None = None
    response: Any = field(default=None, metadata={"domain_exclude": True})


class SessionOperationResult(DomainResult[SessionOperationData]):
    """Domain result specialized for shared session lifecycle operations.

    ``session`` and ``response`` remain as compatibility properties for callers
    written against the pre-P0.3 contract. New callers can consume the generic
    ``data``, ``error`` and ``meta`` fields.
    """

    @classmethod
    def success(  # type: ignore[override]  # compatibility factory predates DomainResult
        cls,
        session: SessionData | None = None,
        response: Any = None,
        *,
        verification_status: str = "not_applicable",
        cleanup: CleanupObservation | None = None,
        lifecycle_state: SessionLifecycleState | None = None,
        operation_state: OperationState = OperationState.COMPLETED,
        warnings: tuple[DomainWarning, ...] = (),
        request_id: str | None = None,
    ) -> "SessionOperationResult":
        observed_state = lifecycle_state or (
            session.lifecycle_state if session is not None else SessionLifecycleState.STATELESS
        )
        lifecycle = ConversationLifecycleMetadata(
            session_id=session.session_id if session is not None else None,
            upstream_chat_id=(
                (getattr(session.session, "cid", None) or session.upstream_chat_id or None)
                if session is not None
                else None
            ),
            session_state=observed_state,
            retain_chat=session.retain_chat if session is not None else False,
            delete_after_seconds=(session.delete_after_seconds if session is not None else None),
            cleanup=cleanup or CleanupObservation(),
        )
        return cls(
            ok=True,
            data=SessionOperationData(state=session, response=response),
            error=None,
            warnings=warnings,
            meta=ResultMeta.create(
                operation_state,
                request_id=request_id,
                requested_backend=session.model if session is not None else None,
                verification_status=verification_status,
                details={"lifecycle": lifecycle},
            ),
        )

    @classmethod
    def not_found(cls, session_id: str | None = None) -> "SessionOperationResult":
        message = "The requested session does not exist."
        lifecycle = ConversationLifecycleMetadata(
            session_id=session_id,
            session_state=SessionLifecycleState.ABSENT,
        )
        return cls(
            ok=False,
            data=None,
            error=DomainError(
                code=DomainErrorCode.SESSION_NOT_FOUND,
                message=message,
                retryable=False,
                suggested_action=("Create a session with gemini_start_chat and use the returned ID."),
            ),
            warnings=(),
            meta=ResultMeta.create(
                OperationState.FAILED,
                verification_status="local_state_absent",
                details={"lifecycle": lifecycle},
            ),
        )

    @property
    def session(self) -> SessionData | None:
        return self.data.state if self.data is not None else None

    @property
    def response(self) -> Any:
        return self.data.response if self.data is not None else None
