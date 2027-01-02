"""Remote chat cleanup facade helpers for client_wrapper."""

from __future__ import annotations

import logging
import sys
from typing import Any, Dict, Optional

from .client_manager import get_default_chat_retention_seconds
from .client_wrapper_compat import ScheduledCleanupChatId
from .domain import (
    CleanupObservation,
    CleanupState,
    is_valid_remote_chat_id,
    new_diagnostic_id,
)
from .infrastructure.account_identity import account_matches
from .remote_chat_cleanup_manager import RemoteChatCleanupManager

logger = logging.getLogger("gemini_web_core.client_wrapper")


def _cw_mod() -> Any:
    mod = sys.modules.get("gemini_web_core.client_wrapper")
    if mod is not None:
        return mod
    from . import client_wrapper as _mod

    return _mod


def schedule_remote_chat_cleanup_from_response(
    response: Any,
    retain_chat: bool = False,
    delete_after_seconds: Optional[int] = None,
    source: str = "",
) -> Optional[str]:
    """登记 response 产生的远端 chat，默认稍后自动删除。"""
    cw = _cw_mod()
    if getattr(response, "_mcp_native_media", False) is True:
        source += ":native_media_browser"
    observation = cw._lifecycle_service.schedule_cleanup_from_response(
        response,
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
        source=source,
    )
    if observation.upstream_chat_id is None:
        return None
    return ScheduledCleanupChatId(observation.upstream_chat_id, observation)


def schedule_remote_chat_cleanup(
    cid: Optional[str],
    retain_chat: bool = False,
    delete_after_seconds: Optional[int] = None,
    source: str = "",
    reschedule_pending: bool = False,
    _owner_account: str | None = None,
) -> CleanupObservation:
    """登记远端 Gemini chat 的自动删除任务。"""
    cw = _cw_mod()
    if _owner_account is not None:
        return cw._cleanup_manager.schedule_cleanup_result(
            cid,
            retain_chat=retain_chat,
            delete_after_seconds=delete_after_seconds,
            source=source,
            reschedule_pending=reschedule_pending,
            _owner_account=_owner_account,
        )
    return cw._lifecycle_service.schedule_cleanup(
        cid,
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
        source=source,
        reschedule_pending=reschedule_pending,
    )


async def delete_remote_chat(cid: Optional[str], client: Any = None) -> bool:
    """立即删除远端 Gemini chat。"""
    observation = await _cw_mod().delete_remote_chat_result(cid, client=client)
    return observation.state in {
        CleanupState.COMPLETED,
        CleanupState.ALREADY_COMPLETED,
    }


async def finalize_remote_chat_cleanup(
    cid: Optional[str],
    retain_chat: bool = False,
    delete_after_seconds: Optional[int] = None,
    source: str = "",
    client: Any = None,
    *,
    expected_account: str | None = None,
) -> CleanupObservation:
    """Apply explicit retention or await the default immediate verified deletion."""
    cw = _cw_mod()
    delay = get_default_chat_retention_seconds() if delete_after_seconds is None else max(0, delete_after_seconds)
    owner = expected_account or cw._cleanup_manager._account()
    if not owner and is_valid_remote_chat_id(cid):
        return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)
    try:
        if retain_chat or delay > 0 or not is_valid_remote_chat_id(cid):
            return cw.schedule_remote_chat_cleanup(
                cid,
                retain_chat=retain_chat,
                delete_after_seconds=delete_after_seconds,
                source=source,
                reschedule_pending=True,
                _owner_account=owner,
            )
        observation = cw._cleanup_manager.schedule_cleanup_result(
            cid,
            retain_chat=False,
            delete_after_seconds=0,
            source=source,
            dispatch=False,
            reschedule_pending=True,
            _owner_account=owner,
        )
        if not account_matches(owner, cw._cleanup_manager._account_key_provider()):
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid, source=source)
        if observation.state in {CleanupState.COMPLETED, CleanupState.ALREADY_COMPLETED, CleanupState.FAILED}:
            return observation
        return await cw.delete_remote_chat_result(cid, client=client, expected_account=owner)
    except Exception as error:
        try:
            return cw._cleanup_manager.record_cleanup_failure(cid, error, source=source, expected_account=owner)
        except Exception as persistence_error:
            diagnostic = new_diagnostic_id()
            logger.warning(
                "Cleanup metadata not persisted diagnostic_id=%s error_type=%s",
                diagnostic,
                type(persistence_error).__name__,
            )
            return CleanupObservation(
                state=CleanupState.FAILED, upstream_chat_id=cid, attempts=1, diagnostic_id=diagnostic, source=source
            )


async def finalize_remote_chat_cleanup_from_response(
    response: Any,
    retain_chat: bool = False,
    delete_after_seconds: Optional[int] = None,
    source: str = "",
    client: Any = None,
    *,
    expected_account: str | None = None,
) -> CleanupObservation:
    """Finish a one-shot workflow only after its artifacts have been consumed."""
    from .remote_chat_cleanup_manager import extract_remote_chat_id

    if getattr(response, "_mcp_native_media", False) is True:
        source += ":native_media_browser"
    return await _cw_mod().finalize_remote_chat_cleanup(
        extract_remote_chat_id(response),
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
        source=source,
        client=client,
        expected_account=expected_account,
    )


async def delete_remote_chat_result(
    cid: Optional[str],
    client: Any = None,
    *,
    expected_account: str | None = None,
) -> CleanupObservation:
    """Immediately delete a chat and retain structured lifecycle evidence."""
    cw = _cw_mod()
    if not is_valid_remote_chat_id(cid):
        return CleanupObservation(
            state=(CleanupState.INVALID_ID if cid is not None else CleanupState.NOT_APPLICABLE),
        )
    manager = cw._cleanup_manager
    if isinstance(manager, RemoteChatCleanupManager):
        expected_account = expected_account or manager._account()
        if expected_account is not None and not account_matches(expected_account, manager._account_key_provider()):
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
    if client is None:
        await cw.initialize_client()
        if (
            isinstance(manager, RemoteChatCleanupManager)
            and expected_account is not None
            and not account_matches(expected_account, manager._account_key_provider())
        ):
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
        client = cw.get_gemini_client()
    return await cw._lifecycle_service.delete_chat_result(cid, client=client, expected_account=expected_account)


async def cleanup_due_remote_chats(
    client: Any = None,
    *,
    max_items: int | None = None,
    time_budget_seconds: float | None = None,
    allow_init: bool = True,
) -> int:
    """清理已经到期的远端 Gemini chat。"""
    cw = _cw_mod()
    if client is None and allow_init:
        await cw.initialize_client()
        client = cw.get_gemini_client()
    return await cw._lifecycle_service.cleanup_due_chats(
        client=client,
        max_items=max_items,
        time_budget_seconds=time_budget_seconds,
        allow_init=allow_init,
    )


def list_pending_remote_chat_cleanup() -> Dict[str, Dict[str, Any]]:
    """返回待自动删除的远端 chat。"""
    pending = _cw_mod()._cleanup_manager.list_pending_cleanup()
    return {
        cid: {
            "delete_at": data.delete_at,
            "source": data.source,
            "attempts": data.attempts,
            "diagnostic_id": data.last_diagnostic_id,
        }
        for cid, data in pending.items()
    }


def release_retained_chats_by_source(source: str, *, delete_at: float | None = None) -> int:
    """Release orphaned retained chats for the active account matching an exact source."""
    return _cw_mod()._cleanup_manager.release_retained_by_source(source, delete_at=delete_at)


async def batch_delete_remote_chats(
    chat_ids: list[str],
    client: Any = None,
    *,
    chunk_size: int = 25,
    expected_account: str | None = None,
) -> tuple[CleanupObservation, ...]:
    """Batch-delete remote Gemini chats via BU8M4c with per-chat fallback."""
    cw = _cw_mod()
    if client is None:
        await cw.initialize_client()
        client = cw.get_gemini_client()
    return await cw._cleanup_manager.batch_delete_conversations(
        chat_ids,
        client=client,
        chunk_size=chunk_size,
        _expected_account=expected_account,
    )


async def abort_generation(
    chat_id: str,
    response_id: str | None = None,
    *,
    client: Any = None,
    timeout: float = 3.0,
) -> bool:
    """Best-effort NkpXw AbortGeneration call on the active or provided client."""
    from .infrastructure.extended_rpcs import abort_generation as _abort_generation_rpc

    target = client
    if target is None:
        cw = _cw_mod()
        target = cw._client_manager.get_client()
    if target is None:
        return False
    return await _abort_generation_rpc(target, chat_id, response_id, timeout=timeout)
