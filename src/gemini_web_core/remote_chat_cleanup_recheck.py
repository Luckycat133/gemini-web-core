"""Delayed delete timer and verified-absence recheck helpers for RemoteChatCleanupManager."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import Any

from .domain import CleanupObservation, CleanupState
from .infrastructure.account_identity import account_matches


async def delete_after_delay(
    manager: Any,
    cid: str,
    delete_at: float,
    *,
    account: str | None = None,
    generation: int = 0,
) -> None:
    """延迟删除任务"""
    try:
        remaining = max(0.0, delete_at - time.time())
        deadline = time.monotonic() + remaining
        while True:
            now_mono = time.monotonic()
            if now_mono >= deadline:
                break
            await asyncio.sleep(min(remaining, deadline - now_mono))
            remaining = max(0.0, delete_at - time.time())
            if remaining <= 0:
                break
            deadline = time.monotonic() + remaining
    except asyncio.CancelledError:
        return

    with manager._lock:
        entry = manager._scheduled_timers.get((account, cid))
        if generation and (entry is None or entry[0] != generation):
            return
        pending = manager._pending_cleanup.get(cid)
        if not pending or pending.delete_at != delete_at:
            return

    if account is not None and not account_matches(manager._account_key_provider(), account):
        return
    await manager.delete_chat_result(cid, _expected_account=account)


async def recheck_cleanup_result(manager: Any, cid: str, *, client: Any) -> CleanupObservation:
    """Freshly verify a known owned record; never select targets by title."""
    from .services.history import observe_chat_absence

    account = manager._account()
    record = manager._store.get(account, cid) if account else None
    if record is None:
        return CleanupObservation(state=CleanupState.NOT_APPLICABLE, upstream_chat_id=cid)
    if record["state"] == "retained":
        return CleanupObservation(state=CleanupState.RETAINED, upstream_chat_id=cid)
    assert account is not None
    deferred = manager._defer_if_protected(account, cid, source=record["source"])
    if deferred is not None:
        return replace(deferred, state=CleanupState.PENDING)
    try:
        known_task = manager._is_known_task(account, cid, record["source"])
        absent: bool | None
        if known_task and await manager._task_is_present(client, account, cid):
            absent = False
        else:
            absent, _details = await observe_chat_absence(
                client,
                cid,
                expected_account=account,
                account_key_provider=manager._account_key_provider,
            )
    except Exception:
        return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
    if not account_matches(manager._account_key_provider(), account):
        return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
    deferred = manager._defer_if_protected(account, cid, source=record["source"])
    if deferred is not None:
        return replace(deferred, state=CleanupState.PENDING)
    if absent is True:
        updated = manager._store.record_verified_absence(account, cid)
        current = manager._store.get(account, cid)
        if not updated or current is None or current["state"] != "completed":
            state = CleanupState.RETAINED if current and current["state"] == "retained" else CleanupState.PENDING
            return CleanupObservation(state=state, upstream_chat_id=cid)
        if not account_matches(manager._account_key_provider(), account):
            return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
        observation = CleanupObservation(state=CleanupState.ALREADY_COMPLETED, upstream_chat_id=cid, idempotent=True)
        with manager._lock:
            if account_matches(manager._active_account, account):
                manager._completed_cleanup[cid] = observation
        return observation
    if absent is not False:
        return CleanupObservation(state=CleanupState.FAILED, upstream_chat_id=cid)
    if record["state"] == "completed":
        manager._store.reopen_verified_present(account, cid)
        with manager._lock:
            manager._completed_cleanup.pop(cid, None)
            manager._cleanup_observations.pop(cid, None)
    return await manager.delete_chat_result(cid, client=client, _expected_account=account)
