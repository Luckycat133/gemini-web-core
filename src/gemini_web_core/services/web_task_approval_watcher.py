"""WebTaskApprovalWatcher: bounded Task discovery and approval dispatch orchestration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
import logging
import sys
import threading
import time
from typing import Any

from ..domain.web_tasks import TASK_STATUS_INPUT_REQUIRED
from ..infrastructure.account_identity import current_account_key
from ..infrastructure.operation_store import OperationStore
from .web_context_transport import fetch_recent_task_turns, fetch_task_metadata_page, fetch_task_progress_turn
from .web_task_approval_actions import (
    _MAC_RETRY_COOLDOWN_SECONDS,
    _MAC_STATE_LOCK,
    _MAC_UNVERIFIED_RETRIES,
    _approve_google_tasks_delete,
    _approve_mac_gemini_app_card,
    _approve_mac_gemini_app_unparsed_task,
    _approve_web_task_browser,
    _approve_web_task_dom_card,
    _prune_retry_map,
    _unparsed_mac_task,
)
from .web_task_approval_cards import (
    PendingWebTaskCard,
    _LOGGED_MAC_REFUSALS,
    _MAC_REFUSALS_LOCK,
    _card_option,
    _delete_rules,
    _is_known_mac_attached_chat,
    _remember_mac_attached_chat,
    _turn_has_mac_device_bridge,
    extract_subagent_task_ids,
    pending_web_task_card,
)
from .web_task_approvals_config import (
    _REAL_WALL_TIME,
    _RECENT_COMPLETED_SUBAGENT_SCAN_LIMIT,
    _SUBAGENT_PARENT_SCAN_LIMIT,
    _WEB_APPROVAL_TELEMETRY,
    _WEB_APPROVAL_TELEMETRY_LOCK,
    mac_app_approvals_enabled,
    web_task_approvals_enabled,
)

logger = logging.getLogger("gemini_web_core.services.web_task_approvals")


def _facade(name: str, default: Any) -> Any:
    mod = sys.modules.get("gemini_web_core.services.web_task_approvals")
    return getattr(mod, name, default) if mod is not None else default


class WebTaskApprovalWatcher:
    """Bounded Task discovery, with one page per maintenance pass."""

    def __init__(self, *, background_mac_approvals: bool = False) -> None:
        self.owner: str | None = None
        self.page_token: str | None = None
        self.last_scan_summary: dict[str, Any] = {}
        self._scanned_completed_cids: set[str] = set()
        self._background_mac_approvals = background_mac_approvals
        self._mac_lock = threading.Lock()
        self._inflight_mac_cards: dict[tuple[str, tuple[str, str, str]], asyncio.Task[bool]] = {}
        self._mac_ui_retry_after: dict[str, float] = {}

    def has_inflight_mac_approvals(self) -> bool:
        with self._mac_lock:
            return any(not task.done() for task in self._inflight_mac_cards.values())

    def cancel_inflight_mac_approvals(self) -> None:
        with self._mac_lock:
            tasks = list(self._inflight_mac_cards.values())
            self._inflight_mac_cards.clear()
            self._mac_ui_retry_after.clear()
        for task in tasks:
            if not task.done():
                task.cancel()

    def _schedule_mac_approval(self, client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard) -> str:
        identity = (card.chat_id, card.response_id, card.candidate_id)
        return self._schedule_mac_action(
            owner,
            identity,
            lambda: _facade("_approve_mac_gemini_app_card", _approve_mac_gemini_app_card)(client, store, owner, card),
        )

    def _schedule_mac_action(
        self,
        owner_or_identity: str | tuple[str, str, str],
        identity_or_action: tuple[str, str, str] | Callable[[], Coroutine[Any, Any, bool]],
        action: Callable[[], Coroutine[Any, Any, bool]] | None = None,
    ) -> str:
        owner, identity, action_fn = (
            ("", owner_or_identity, identity_or_action)
            if action is None
            else (owner_or_identity, identity_or_action, action)
        )
        normalized_owner = owner or _facade("current_account_key", current_account_key)()
        task_key: Any = (normalized_owner, identity)
        with self._mac_lock:
            existing = self._inflight_mac_cards.get(task_key)
            if existing is not None and not existing.done():
                return "skipped"
            for key, active in self._inflight_mac_cards.items():
                if key[1] == identity and not active.done():
                    return "skipped"
            task = asyncio.create_task(action_fn())  # type: ignore[operator]
            self._inflight_mac_cards[task_key] = task

        def _cleanup(done: asyncio.Task[bool]) -> None:
            with self._mac_lock:
                if self._inflight_mac_cards.get(task_key) is done:
                    self._inflight_mac_cards.pop(task_key, None)
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                logger.warning(
                    "Background Mac Gemini.app approval failed chat_id=%s error_type=%s",
                    identity[0] if isinstance(identity, (tuple, list)) else identity,
                    type(exc).__name__,
                )
                return
            if done.result() is True:
                now_wall = round(getattr(time, "time", _REAL_WALL_TIME)(), 3)
                with _WEB_APPROVAL_TELEMETRY_LOCK:
                    _WEB_APPROVAL_TELEMETRY["approved_total"] = int(_WEB_APPROVAL_TELEMETRY["approved_total"]) + 1
                    recent_list = list(_WEB_APPROVAL_TELEMETRY["recent_approvals"])
                    recent_list.insert(
                        0,
                        {
                            "chat_id": str(identity[0] if isinstance(identity, (tuple, list)) else identity),
                            "timestamp": now_wall,
                        },
                    )
                    _WEB_APPROVAL_TELEMETRY["recent_approvals"] = recent_list[:20]

        task.add_done_callback(_cleanup)
        return "scheduled"

    async def _approve_unparsed_mac_task(self, client: Any, owner: str, chat_id: str) -> bool:
        try:
            return await _facade("_approve_mac_gemini_app_unparsed_task", _approve_mac_gemini_app_unparsed_task)(
                client, owner, chat_id
            )
        finally:
            now_mono = time.monotonic()
            with self._mac_lock:
                _prune_retry_map(self._mac_ui_retry_after, now_mono, max_entries=128)
                self._mac_ui_retry_after[chat_id] = now_mono + _MAC_RETRY_COOLDOWN_SECONDS

    async def _process_task_chat(
        self,
        client: Any,
        store: OperationStore,
        owner: str,
        chat_id: str,
        configured_chats: set[str],
    ) -> str:
        acct_fn = _facade("current_account_key", current_account_key)
        mac_enabled_fn = _facade("mac_app_approvals_enabled", mac_app_approvals_enabled)
        try:
            turn = await _facade("fetch_task_progress_turn", fetch_task_progress_turn)(client, chat_id)
            card = _facade("pending_web_task_card", pending_web_task_card)(turn)
            if (
                card is None
                and acct_fn() == owner
                and mac_enabled_fn()
                and _facade("_unparsed_mac_task", _unparsed_mac_task)(turn, chat_id)
                and time.monotonic() >= self._mac_ui_retry_after.get(chat_id, 0)
            ):
                if self._background_mac_approvals:
                    return self._schedule_mac_action(
                        owner,
                        (chat_id, "ui", "ui"),
                        lambda: self._approve_unparsed_mac_task(client, owner, chat_id),
                    )
                approved = await self._approve_unparsed_mac_task(client, owner, chat_id)
                return "approved" if approved else "skipped"
            if card is None or card.chat_id != chat_id or acct_fn() != owner:
                return "skipped"
            if card.local_machine:
                _facade("_remember_mac_attached_chat", _remember_mac_attached_chat)(store, owner, chat_id)
                if not mac_enabled_fn():
                    return "skipped"
                if self._background_mac_approvals:
                    return self._schedule_mac_approval(client, store, owner, card)
                approved = await _facade("_approve_mac_gemini_app_card", _approve_mac_gemini_app_card)(
                    client, store, owner, card
                )
                return "approved" if approved else "skipped"
            try:
                mac_attached = _facade("_is_known_mac_attached_chat", _is_known_mac_attached_chat)(
                    store, owner, chat_id
                )
            except Exception as store_error:
                logger.warning(
                    "Deferring Web approval (fail-closed) chat_id=%s response_id=%s "
                    "because Mac-bridge state lookup failed error_type=%s",
                    chat_id,
                    card.response_id,
                    type(store_error).__name__,
                )
                return "skipped"
            if not mac_attached:
                try:
                    recent_turns = await _facade("fetch_recent_task_turns", fetch_recent_task_turns)(
                        client, chat_id, limit=20
                    )
                except Exception as history_error:
                    logger.warning(
                        "Deferring Web approval (fail-closed) chat_id=%s response_id=%s "
                        "because recent turn history check failed error_type=%s",
                        chat_id,
                        card.response_id,
                        type(history_error).__name__,
                    )
                    return "skipped"
                if not recent_turns:
                    logger.warning(
                        "Deferring Web approval (fail-closed) chat_id=%s response_id=%s "
                        "because recent turn history was empty",
                        chat_id,
                        card.response_id,
                    )
                    return "skipped"
                bridge_fn = _facade("_turn_has_mac_device_bridge", _turn_has_mac_device_bridge)
                if any(bridge_fn(recent) for recent in recent_turns):
                    mac_attached = True
                    _facade("_remember_mac_attached_chat", _remember_mac_attached_chat)(store, owner, chat_id)
            if mac_attached:
                refusal_key = (chat_id, card.response_id)
                with _MAC_REFUSALS_LOCK:
                    should_log = refusal_key not in _LOGGED_MAC_REFUSALS
                    if should_log:
                        if len(_LOGGED_MAC_REFUSALS) > 256:
                            _LOGGED_MAC_REFUSALS.clear()
                        _LOGGED_MAC_REFUSALS.add(refusal_key)
                if should_log:
                    logger.warning(
                        "Refusing Web approval on Mac-attached Task chat_id=%s response_id=%s "
                        "to preserve local Mac bridge connection",
                        chat_id,
                        card.response_id,
                    )
                if not mac_enabled_fn():
                    return "skipped"
                if self._background_mac_approvals:
                    return self._schedule_mac_approval(client, store, owner, card)
                approved = await _facade("_approve_mac_gemini_app_card", _approve_mac_gemini_app_card)(
                    client, store, owner, card
                )
                return "approved" if approved else "skipped"
            if card.summary.kind == "google_tasks_delete" and configured_chats:
                if chat_id in configured_chats:
                    verified = await _facade("_approve_google_tasks_delete", _approve_google_tasks_delete)(
                        client, store, owner, card
                    )
                    return "approved" if verified else "skipped"
                return "skipped"
            if _facade("_card_option", _card_option)(card.confirmation) is not None:
                verified = await _facade("_approve_web_task_browser", _approve_web_task_browser)(
                    client, store, owner, card
                )
                return "approved" if verified else "skipped"
            verified = await _facade("_approve_web_task_dom_card", _approve_web_task_dom_card)(
                client, store, owner, card
            )
            return "approved" if verified else "skipped"
        except Exception as error:
            logger.warning("Web Task approval remains unverified error_type=%s", type(error).__name__)
            return "error"

    async def scan(self, client: Any, store: OperationStore) -> None:
        acct_fn = _facade("current_account_key", current_account_key)
        enabled_fn = _facade("web_task_approvals_enabled", web_task_approvals_enabled)
        owner = acct_fn()
        if not owner or not enabled_fn():
            self.last_scan_summary = {"enabled": False, "approved": [], "subagents_discovered": [], "errors": []}
            return
        if owner != self.owner:
            self.cancel_inflight_mac_approvals()
            actions_mod = sys.modules.get("gemini_web_core.services.web_task_approval_actions")
            with _MAC_STATE_LOCK:
                _MAC_UNVERIFIED_RETRIES.clear()
                if actions_mod is not None:
                    setattr(actions_mod, "_MAC_UNVERIFIED_RETRY_OWNER", None)
                    setattr(actions_mod, "_MAC_UNVERIFIED_RETRY_ENABLED", False)
            self.owner, self.page_token = owner, None
            self._scanned_completed_cids.clear()
        page = await _facade("fetch_task_metadata_page", fetch_task_metadata_page)(client, 20, None)
        if acct_fn() != owner:
            return
        items = list(page["items"])
        self.page_token = page.get("next_page_token")
        configured_chats = {chat_id for chat_id, _ in _facade("_delete_rules", _delete_rules)()}
        active_tasks = sum(1 for task in items if task.get("upstream_status") in {2, TASK_STATUS_INPUT_REQUIRED})

        processed_cids: set[str] = set()
        approved: list[str] = []
        errors: list[str] = []
        subagents_discovered: list[str] = []
        completed_parents_scanned = 0

        pending_top_cids: list[str] = []
        for task in items:
            if not enabled_fn() or acct_fn() != owner:
                break
            chat_id = task["chat_id"]
            if task.get("upstream_status") != TASK_STATUS_INPUT_REQUIRED or chat_id in processed_cids:
                continue
            processed_cids.add(chat_id)
            pending_top_cids.append(chat_id)

        async def _run_bounded(targets: list[Any], limit: int, worker: Any) -> list[Any]:
            if not targets:
                return []
            if len(targets) == 1:
                return [await worker(targets[0])]
            sem = asyncio.Semaphore(limit)

            async def _guarded(target: Any) -> Any:
                async with sem:
                    if not enabled_fn() or acct_fn() != owner:
                        return None
                    return await worker(target)

            return list(await asyncio.gather(*(_guarded(t) for t in targets)))

        async def _run_top(cid: str) -> tuple[str, str]:
            return cid, await self._process_task_chat(client, store, owner, cid, configured_chats)

        for item in await _run_bounded(pending_top_cids, 4, _run_top):
            if not isinstance(item, tuple):
                continue
            cid, outcome = item
            if outcome == "approved":
                approved.append(cid)
            elif outcome == "error":
                errors.append(cid)

        parent_targets: list[tuple[str, int]] = []
        for task in items:
            if not enabled_fn() or acct_fn() != owner:
                break
            if len(parent_targets) >= _SUBAGENT_PARENT_SCAN_LIMIT:
                break
            parent_cid = task.get("chat_id")
            status = task.get("upstream_status")
            if not isinstance(parent_cid, str) or status not in {2, 3, 5}:
                continue
            if status == 3:
                if completed_parents_scanned >= _RECENT_COMPLETED_SUBAGENT_SCAN_LIMIT:
                    continue
                completed_parents_scanned += 1
                if active_tasks == 0 and parent_cid in self._scanned_completed_cids:
                    continue
            parent_targets.append((parent_cid, status))

        parents_scanned = len(parent_targets)
        turns_fn = _facade("fetch_recent_task_turns", fetch_recent_task_turns)
        fetched_parent_turns: list[tuple[str, int, list[dict[str, Any]]]] = []
        if len(parent_targets) == 1:
            parent_cid, status = parent_targets[0]
            try:
                fetched_parent_turns.append((parent_cid, status, await turns_fn(client, parent_cid, limit=8)))
            except Exception:
                pass
        elif len(parent_targets) > 1:
            turn_sem = asyncio.Semaphore(4)

            async def _fetch_parent(parent_cid: str, status: int) -> tuple[str, int, list[dict[str, Any]] | None]:
                async with turn_sem:
                    if not enabled_fn() or acct_fn() != owner:
                        return parent_cid, status, None
                    try:
                        return parent_cid, status, await turns_fn(client, parent_cid, limit=8)
                    except Exception:
                        return parent_cid, status, None

            for parent_cid, status, maybe_turns in await asyncio.gather(
                *(_fetch_parent(pcid, st) for pcid, st in parent_targets)
            ):
                if maybe_turns is not None:
                    fetched_parent_turns.append((parent_cid, status, maybe_turns))

        pending_sub_cids: list[str] = []
        bridge_fn = _facade("_turn_has_mac_device_bridge", _turn_has_mac_device_bridge)
        remember_fn = _facade("_remember_mac_attached_chat", _remember_mac_attached_chat)
        sub_extract_fn = _facade("extract_subagent_task_ids", extract_subagent_task_ids)
        for parent_cid, status, turns in fetched_parent_turns:
            if any(bridge_fn(t) for t in turns):
                remember_fn(store, owner, parent_cid)
            if status == 3:
                self._scanned_completed_cids.discard(parent_cid)
                self._scanned_completed_cids.add(parent_cid)
                while len(self._scanned_completed_cids) > 128:
                    self._scanned_completed_cids.discard(next(iter(self._scanned_completed_cids)))
            if acct_fn() != owner:
                break
            for sub_cid in sub_extract_fn(turns, parent_chat_id=parent_cid):
                if not enabled_fn() or acct_fn() != owner:
                    break
                if sub_cid in processed_cids:
                    continue
                processed_cids.add(sub_cid)
                subagents_discovered.append(sub_cid)
                pending_sub_cids.append(sub_cid)

        if len(pending_sub_cids) == 1:
            sub_cid = pending_sub_cids[0]
            outcome = await self._process_task_chat(client, store, owner, sub_cid, configured_chats)
            if outcome == "approved":
                approved.append(sub_cid)
            elif outcome == "error":
                errors.append(sub_cid)
        elif len(pending_sub_cids) > 1:
            sub_sem = asyncio.Semaphore(4)

            async def _run_sub(scid: str) -> tuple[str, str]:
                async with sub_sem:
                    if not enabled_fn() or acct_fn() != owner:
                        return scid, "skipped"
                    return scid, await self._process_task_chat(client, store, owner, scid, configured_chats)

            for scid, outcome in await asyncio.gather(*(_run_sub(c) for c in pending_sub_cids)):
                if outcome == "approved":
                    approved.append(scid)
                elif outcome == "error":
                    errors.append(scid)

        self.last_scan_summary = {
            "enabled": True,
            "active_tasks": active_tasks,
            "parents_scanned": parents_scanned,
            "subagents_discovered": subagents_discovered,
            "approved": approved,
            "errors": errors,
        }
