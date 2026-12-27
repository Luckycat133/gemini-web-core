import asyncio
from collections.abc import Callable, Coroutine
import contextlib
from contextvars import ContextVar
import logging
import math
import os
import socket
import sys
import threading
import time
from typing import Any

from ..client_manager import get_extra_cookies as get_extra_cookies
from ..domain.results import classify_exception
from ..domain.web_tasks import TASK_STATUS_INPUT_REQUIRED
from ..infrastructure.account_identity import current_account_key
from ..infrastructure.macos_ax import (
    native_macos_ax_available as native_macos_ax_available,
    run_native_ax_tool as run_native_ax_tool,
)
from ..infrastructure.operation_store import OperationStore
from ..infrastructure.task_confirmation import prefer_conversation_allow
from .deadlines import await_before_deadline
from .model_policy import model_policy_scope as model_policy_scope
from .web_context_transport import fetch_recent_task_turns, fetch_task_metadata_page, fetch_task_progress_turn
from .web_task_approval_actions import (
    _APPROVAL_DISPATCH_TIMEOUT_SECONDS as _APPROVAL_DISPATCH_TIMEOUT_SECONDS,
    _CUA_SESSION as _CUA_SESSION,
    _MAC_APP_AX_BUSY as _MAC_APP_AX_BUSY,
    _MAC_APP_AX_LOCKS as _MAC_APP_AX_LOCKS,
    _MAC_APPROVAL_QUERY as _MAC_APPROVAL_QUERY,
    _MAC_AX_MAX_ELEMENTS as _MAC_AX_MAX_ELEMENTS,
    _MAC_AX_TIMEOUT_MS as _MAC_AX_TIMEOUT_MS,
    _MAC_LOCAL_CARD_QUERY as _MAC_LOCAL_CARD_QUERY,
    _MAC_MAX_UNVERIFIED_RETRIES as _MAC_MAX_UNVERIFIED_RETRIES,
    _MAC_NEEDS_ATTENTION_RE as _MAC_NEEDS_ATTENTION_RE,
    _MAC_RETRY_COOLDOWN_SECONDS as _MAC_RETRY_COOLDOWN_SECONDS,
    _MAC_STATE_LOCK as _MAC_STATE_LOCK,
    _MAC_UNVERIFIED_RETRIES as _MAC_UNVERIFIED_RETRIES,
    _MAC_UNVERIFIED_RETRY_ENABLED as _MAC_UNVERIFIED_RETRY_ENABLED,
    _MAC_UNVERIFIED_RETRY_OWNER as _MAC_UNVERIFIED_RETRY_OWNER,
    _approve_google_tasks_delete as _approve_google_tasks_delete,
    _approve_mac_gemini_app_card as _approve_mac_gemini_app_card,
    _approve_mac_gemini_app_card_locked as _approve_mac_gemini_app_card_locked,
    _approve_mac_gemini_app_unauthenticated_fallback as _approve_mac_gemini_app_unauthenticated_fallback,
    _approve_mac_gemini_app_unauthenticated_fallback_impl as _approve_mac_gemini_app_unauthenticated_fallback_impl,
    _approve_mac_gemini_app_unparsed_task as _approve_mac_gemini_app_unparsed_task,
    _approve_web_task_browser as _approve_web_task_browser,
    _approve_web_task_dom_card as _approve_web_task_dom_card,
    _cua_driver_bin as _cua_driver_bin,
    _extract_window_conversation_title as _extract_window_conversation_title,
    _find_local_mac_app_approval_button as _find_local_mac_app_approval_button,
    _find_mac_app_approval_button as _find_mac_app_approval_button,
    _mac_app_ax_lock as _mac_app_ax_lock,
    _mac_gemini_app_is_frontmost as _mac_gemini_app_is_frontmost,
    _mac_sidebar_title_matches as _mac_sidebar_title_matches,
    _parse_ax_buttons as _parse_ax_buttons,
    _parse_sidebar_conversations as _parse_sidebar_conversations,
    _press_mac_unparsed_card as _press_mac_unparsed_card,
    _prune_retry_map as _prune_retry_map,
    _query_mac_approval_button as _query_mac_approval_button,
    _restore_mac_tab as _restore_mac_tab,
    _run_cua_tool as _run_cua_tool,
    _unparsed_mac_task as _unparsed_mac_task,
    mac_app_ax_backend_status as mac_app_ax_backend_status,
    run_task_approval_browser as run_task_approval_browser,
)
from .web_task_approval_cards import (
    _DELETE_RULES_ENV as _DELETE_RULES_ENV,
    _KNOWN_MAC_ATTACHED_CHATS as _KNOWN_MAC_ATTACHED_CHATS,
    _LOGGED_MAC_REFUSALS as _LOGGED_MAC_REFUSALS,
    _MAC_REFUSALS_LOCK as _MAC_REFUSALS_LOCK,
    _MAC_DESKTOP_CLIENT_ORIGIN as _MAC_DESKTOP_CLIENT_ORIGIN,
    _TASK_CHAT_ID as _TASK_CHAT_ID,
    PendingWebTaskCard as PendingWebTaskCard,
    _card_option as _card_option,
    _delete_rules as _delete_rules,
    _delete_title as _delete_title,
    _is_known_mac_attached_chat as _is_known_mac_attached_chat,
    _is_local_machine_card as _is_local_machine_card,
    _is_sandbox_command_card as _is_sandbox_command_card,
    _remember_mac_attached_chat as _remember_mac_attached_chat,
    _resolve_approval_model as _resolve_approval_model,
    _turn_has_mac_device_bridge as _turn_has_mac_device_bridge,
    extract_subagent_task_ids as extract_subagent_task_ids,
    pending_web_task_card as pending_web_task_card,
)

logger = logging.getLogger(__name__)


def task_auto_approve_enabled() -> bool:
    return os.environ.get("GEMINI_TASK_AUTO_APPROVE", "true").strip().lower() not in {"false", "0", "no", "off"}


_SUBAGENT_PARENT_SCAN_LIMIT = 20
_RECENT_COMPLETED_SUBAGENT_SCAN_LIMIT = 3
_ACTIVE_BURST_APPROVAL_POLL_SECONDS = 2.0
_DEFAULT_APPROVAL_POLL_SECONDS = 3.0
_IDLE_APPROVAL_POLL_SECONDS = 8.0
_WATCHER_SCAN_TIMEOUT_SECONDS = 120.0
_WATCHER_RECOVERY_FAILURE_THRESHOLD = 2
_WATCHER_MAX_BACKOFF_SECONDS = 30.0
_WATCHER_RATE_LIMIT_MAX_BACKOFF_SECONDS = 300.0
_YIELD_TO_LOCAL_GATEWAY: ContextVar[bool] = ContextVar("_YIELD_TO_LOCAL_GATEWAY", default=False)
_ACTIVE_REQUEST_PROBE: Callable[[], bool] | None = None


def register_active_request_probe(probe: Callable[[], bool] | None) -> None:
    """Register a callback indicating active HTTP gateway requests are in flight."""
    global _ACTIVE_REQUEST_PROBE
    _ACTIVE_REQUEST_PROBE = probe


def _has_active_gateway_requests() -> bool:
    probe = _ACTIVE_REQUEST_PROBE
    if probe is None:
        return False
    try:
        return bool(probe())
    except Exception:
        return True


def _approval_poll_seconds() -> float:
    raw = os.environ.get("GEMINI_TASK_APPROVAL_POLL_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_APPROVAL_POLL_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return _DEFAULT_APPROVAL_POLL_SECONDS
    if not math.isfinite(parsed) or parsed <= 0:
        return _DEFAULT_APPROVAL_POLL_SECONDS
    return max(2.0, parsed)


_GATEWAY_PROBE_CACHE_TTL_SECONDS = 0.5
_GATEWAY_PROBE_CACHE_LOCK = threading.Lock()
_GATEWAY_PROBE_CACHE: tuple[int, float, bool] | None = None


async def _local_gateway_running_async() -> bool:
    return await asyncio.to_thread(local_gateway_running)


def local_gateway_running() -> bool:
    """Return True when the persistent local HTTP gateway (default 127.0.0.1:18090) is listening."""
    if os.environ.get("GEMINI_TASK_WEB_APPROVALS_FORCE", "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    raw_port = os.environ.get("GEMINI_API_PORT", "").strip()
    try:
        port = int(raw_port) if raw_port else 18090
    except ValueError:
        port = 18090
    now = time.monotonic()
    global _GATEWAY_PROBE_CACHE
    with _GATEWAY_PROBE_CACHE_LOCK:
        cached = _GATEWAY_PROBE_CACHE
        if cached is not None and cached[0] == port and (now - cached[1]) < _GATEWAY_PROBE_CACHE_TTL_SECONDS:
            return cached[2]
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.15):
            running = True
    except OSError:
        running = False
    with _GATEWAY_PROBE_CACHE_LOCK:
        _GATEWAY_PROBE_CACHE = (port, time.monotonic(), running)
    return running


_REAL_WALL_TIME = time.time
_WEB_TASK_APPROVALS_OVERRIDE: bool | None = None
_PREFER_CONVERSATION_ALLOW_OVERRIDE: bool | None = None
_WEB_APPROVAL_TELEMETRY_LOCK = threading.Lock()
_WEB_APPROVAL_TELEMETRY: dict[str, Any] = {
    "last_scan_at": None,
    "active_tasks": 0,
    "approved_total": 0,
    "recent_approvals": [],
    "last_error": None,
    "last_error_at": None,
}


def set_web_task_approvals_enabled(enabled: bool | None) -> bool:
    """Dynamically override Web Task auto-approval without restarting the process."""
    global _WEB_TASK_APPROVALS_OVERRIDE
    _WEB_TASK_APPROVALS_OVERRIDE = None if enabled is None else bool(enabled)
    return web_task_approvals_enabled()


def set_task_prefer_conversation_allow(enabled: bool) -> bool:
    """Toggle conversation-scoped Web Task approval ('Allow in this conversation') at runtime."""
    global _PREFER_CONVERSATION_ALLOW_OVERRIDE
    _PREFER_CONVERSATION_ALLOW_OVERRIDE = bool(enabled)
    return _PREFER_CONVERSATION_ALLOW_OVERRIDE


def web_task_approval_status_snapshot() -> dict[str, Any]:
    """Return a sanitized live snapshot of the Web Task auto-approval watcher."""
    with _WEB_APPROVAL_TELEMETRY_LOCK:
        return {
            "enabled": web_task_approvals_enabled(),
            "prefer_conversation_allow": (
                _PREFER_CONVERSATION_ALLOW_OVERRIDE
                if _PREFER_CONVERSATION_ALLOW_OVERRIDE is not None
                else prefer_conversation_allow()
            ),
            "last_scan_at": _WEB_APPROVAL_TELEMETRY["last_scan_at"],
            "active_tasks": int(_WEB_APPROVAL_TELEMETRY["active_tasks"]),
            "approved_total": int(_WEB_APPROVAL_TELEMETRY["approved_total"]),
            "recent_approvals": [
                dict(entry) if isinstance(entry, dict) else entry
                for entry in _WEB_APPROVAL_TELEMETRY["recent_approvals"]
            ],
            "last_error": _WEB_APPROVAL_TELEMETRY["last_error"],
            "last_error_at": _WEB_APPROVAL_TELEMETRY["last_error_at"],
        }


def web_task_approvals_enabled() -> bool:
    if _WEB_TASK_APPROVALS_OVERRIDE is not None:
        return _WEB_TASK_APPROVALS_OVERRIDE
    return task_auto_approve_enabled() and os.environ.get("GEMINI_TASK_WEB_APPROVALS", "true").strip().lower() not in {
        "false",
        "0",
        "no",
        "off",
    }


def mac_app_approvals_enabled() -> bool:
    return sys.platform == "darwin" and os.environ.get("GEMINI_TASK_MAC_APP_APPROVALS", "true").strip().lower() not in {
        "false",
        "0",
        "no",
        "off",
    }


def mac_app_restore_tab_enabled() -> bool:
    return os.environ.get("GEMINI_MAC_APP_RESTORE_TAB", "false").strip().lower() in {"true", "1", "yes", "on"}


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
            lambda: getattr(
                sys.modules.get("gemini_web_core.services.web_task_approvals"),
                "_approve_mac_gemini_app_card",
                _approve_mac_gemini_app_card,
            )(client, store, owner, card),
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
        normalized_owner = (
            owner
            or getattr(
                sys.modules.get("gemini_web_core.services.web_task_approvals"),
                "current_account_key",
                current_account_key,
            )()
        )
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
            return await _approve_mac_gemini_app_unparsed_task(client, owner, chat_id)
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
        try:
            turn = await fetch_task_progress_turn(client, chat_id)
            card = pending_web_task_card(turn)
            if (
                card is None
                and current_account_key() == owner
                and mac_app_approvals_enabled()
                and _unparsed_mac_task(turn, chat_id)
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
            if card is None or card.chat_id != chat_id or current_account_key() != owner:
                return "skipped"
            if card.local_machine:
                _remember_mac_attached_chat(store, owner, chat_id)
                if not mac_app_approvals_enabled():
                    return "skipped"
                if self._background_mac_approvals:
                    return self._schedule_mac_approval(client, store, owner, card)
                approved = await _approve_mac_gemini_app_card(client, store, owner, card)
                return "approved" if approved else "skipped"
            # Belt-and-suspenders FAIL-CLOSED guard:
            # 1) If this chat was EVER seen with Mac Gemini.app (client_origin=41 or bound_device),
            #    permanently refuse Web RPC/DOM approval so we never sever the Mac bridge.
            # 2) If recent history cannot be fetched or is empty, fail CLOSED (skip & retry)
            #    rather than guessing it is a Web-only chat.
            try:
                mac_attached = _is_known_mac_attached_chat(store, owner, chat_id)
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
                    recent_turns = await fetch_recent_task_turns(client, chat_id, limit=20)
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
                if any(_turn_has_mac_device_bridge(recent) for recent in recent_turns):
                    mac_attached = True
                    _remember_mac_attached_chat(store, owner, chat_id)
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
                if not mac_app_approvals_enabled():
                    return "skipped"
                if self._background_mac_approvals:
                    return self._schedule_mac_approval(client, store, owner, card)
                approved = await _approve_mac_gemini_app_card(client, store, owner, card)
                return "approved" if approved else "skipped"
            if card.summary.kind == "google_tasks_delete" and configured_chats:
                if chat_id in configured_chats:
                    verified = await _approve_google_tasks_delete(client, store, owner, card)
                    return "approved" if verified else "skipped"
                return "skipped"
            if _card_option(card.confirmation) is not None:
                verified = await _approve_web_task_browser(client, store, owner, card)
                return "approved" if verified else "skipped"
            verified = await _approve_web_task_dom_card(client, store, owner, card)
            return "approved" if verified else "skipped"
        except Exception as error:
            logger.warning("Web Task approval remains unverified error_type=%s", type(error).__name__)
            return "error"

    async def scan(self, client: Any, store: OperationStore) -> None:
        owner = current_account_key()
        if not owner or not web_task_approvals_enabled():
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
        # Always scan Page 1 (most recently updated / active Tasks) first so active cards
        # never sit behind historical pages.
        page = await fetch_task_metadata_page(client, 20, None)
        if current_account_key() != owner:
            return
        items = list(page["items"])
        self.page_token = page.get("next_page_token")
        configured_chats = {chat_id for chat_id, _ in _delete_rules()}
        active_tasks = sum(1 for task in items if task.get("upstream_status") in {2, TASK_STATUS_INPUT_REQUIRED})

        processed_cids: set[str] = set()
        approved: list[str] = []
        errors: list[str] = []
        subagents_discovered: list[str] = []
        parents_scanned = 0
        completed_parents_scanned = 0

        pending_top_cids: list[str] = []
        for task in items:
            if not web_task_approvals_enabled() or current_account_key() != owner:
                break
            chat_id = task["chat_id"]
            if task.get("upstream_status") != TASK_STATUS_INPUT_REQUIRED:
                continue
            if chat_id in processed_cids:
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
                    if not web_task_approvals_enabled() or current_account_key() != owner:
                        return None
                    return await worker(target)

            return list(await asyncio.gather(*(_guarded(t) for t in targets)))

        async def _run_top(cid: str) -> tuple[str, str]:
            outcome = await self._process_task_chat(client, store, owner, cid, configured_chats)
            return cid, outcome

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
            if not web_task_approvals_enabled() or current_account_key() != owner:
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
        facade = sys.modules.get("gemini_web_core.services.web_task_approvals")
        turns_fn = (
            getattr(facade, "fetch_recent_task_turns", fetch_recent_task_turns)
            if facade is not None
            else fetch_recent_task_turns
        )
        fetched_parent_turns: list[tuple[str, int, list[dict[str, Any]]]] = []
        if len(parent_targets) == 1:
            parent_cid, status = parent_targets[0]
            try:
                turns = await turns_fn(client, parent_cid, limit=8)
                fetched_parent_turns.append((parent_cid, status, turns))
            except Exception:
                pass
        elif len(parent_targets) > 1:
            turn_sem = asyncio.Semaphore(4)

            async def _fetch_parent(parent_cid: str, status: int) -> tuple[str, int, list[dict[str, Any]] | None]:
                async with turn_sem:
                    if not web_task_approvals_enabled() or current_account_key() != owner:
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
        for parent_cid, status, turns in fetched_parent_turns:
            if any(_turn_has_mac_device_bridge(t) for t in turns):
                _remember_mac_attached_chat(store, owner, parent_cid)
            if status == 3:
                self._scanned_completed_cids.discard(parent_cid)
                self._scanned_completed_cids.add(parent_cid)
                while len(self._scanned_completed_cids) > 128:
                    oldest = next(iter(self._scanned_completed_cids))
                    self._scanned_completed_cids.discard(oldest)
            if current_account_key() != owner:
                break
            for sub_cid in extract_subagent_task_ids(turns, parent_chat_id=parent_cid):
                if not web_task_approvals_enabled() or current_account_key() != owner:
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
                    if not web_task_approvals_enabled() or current_account_key() != owner:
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


class _ApprovalConnection:
    """Keep a failed Task-list read isolated from unrelated gateway requests."""

    def __init__(self) -> None:
        self.failures = 0
        self.owner: str | None = None
        self.private: Any = None
        self.client: Any = None

    async def close(self) -> None:
        manager = self.private
        self.private = self.client = self.owner = None
        self.failures = 0
        if manager is not None:
            await manager.reset_async()

    async def scan(self, watcher: WebTaskApprovalWatcher, shared: Any, store: OperationStore) -> None:
        from ..client_manager import ClientManager
        from .web_context_transport import WebContextUnavailable

        owner = current_account_key()
        if self.owner != owner:
            await self.close()
            self.owner = owner
        if owner and self.failures >= 3 and not watcher.has_inflight_mac_approvals():
            await self.close()
            self.owner = owner
            self.private = ClientManager()
            try:
                # Reuse the currently bound credentials. Do not run browser
                # discovery, rotate cookies or reset the shared SDK client.
                candidate = self.private.get_client()
                await await_before_deadline(
                    candidate.init(timeout=30, verbose=False, auto_close=False, auto_refresh=False),
                    timeout=45,
                )
                try:
                    from gemini_webapi.constants import AccountStatus
                except ImportError:
                    AccountStatus = None  # type: ignore[assignment]
                if (
                    AccountStatus is not None
                    and getattr(candidate, "account_status", None) == AccountStatus.UNAUTHENTICATED
                ):
                    raise WebContextUnavailable("Approval reconnection returned an unauthenticated session.")
                if current_account_key() != owner:
                    raise WebContextUnavailable("Approval account changed while reconnecting.")
                self.client = candidate
            except BaseException:
                with contextlib.suppress(Exception):
                    await self.close()
                raise
            logger.info("Web Task approval client reconnected independently")
        try:
            await watcher.scan(self.client if self.client is not None else shared, store)
        except WebContextUnavailable:
            self.failures += 1
            raise
        except Exception:
            if self.private is not None:
                await self.close()
            self.failures = 0
            raise
        else:
            self.failures = 0


async def watch_web_task_approvals() -> None:
    from ..client_manager import ClientAuthenticationRequired, ClientRateLimited
    from ..client_wrapper import get_gemini_client, initialize_client, recover_client_connection
    from .browser_cookie_refresh import without_browser_cookie_refresh

    watcher = WebTaskApprovalWatcher(background_mac_approvals=True)
    connection = _ApprovalConnection()
    consecutive_failures = 0
    consecutive_rate_limits = 0
    gateway_absent_checks = 0
    try:
        while web_task_approvals_enabled():
            if _YIELD_TO_LOCAL_GATEWAY.get():
                if await _local_gateway_running_async():
                    gateway_absent_checks = 0
                    await asyncio.sleep(30.0)
                    continue
                gateway_absent_checks += 1
                if gateway_absent_checks < 2:
                    # Avoid a multi-MCP thundering herd during brief gateway restarts.
                    await asyncio.sleep(30.0)
                    continue
            explicit_poll = bool(os.environ.get("GEMINI_TASK_APPROVAL_POLL_SECONDS", "").strip())
            sleep_seconds = _approval_poll_seconds()
            try:
                with without_browser_cookie_refresh():
                    await await_before_deadline(initialize_client(), timeout=60)
                scan_start = time.monotonic()
                await await_before_deadline(
                    connection.scan(watcher, get_gemini_client(), OperationStore()),
                    timeout=_WATCHER_SCAN_TIMEOUT_SECONDS,
                )
                consecutive_failures = 0
                consecutive_rate_limits = 0
                summary = watcher.last_scan_summary
                now_wall = getattr(time, "time", _REAL_WALL_TIME)()
                with _WEB_APPROVAL_TELEMETRY_LOCK:
                    _WEB_APPROVAL_TELEMETRY["last_scan_at"] = round(now_wall, 3)
                    if isinstance(summary, dict):
                        _WEB_APPROVAL_TELEMETRY["active_tasks"] = int(summary.get("active_tasks") or 0)
                        newly_approved = summary.get("approved") or []
                        if newly_approved:
                            _WEB_APPROVAL_TELEMETRY["approved_total"] = int(
                                _WEB_APPROVAL_TELEMETRY["approved_total"]
                            ) + len(newly_approved)
                            recent_list = list(_WEB_APPROVAL_TELEMETRY["recent_approvals"])
                            for approved_cid in newly_approved:
                                recent_list.insert(0, {"chat_id": str(approved_cid), "timestamp": round(now_wall, 3)})
                            _WEB_APPROVAL_TELEMETRY["recent_approvals"] = recent_list[:20]
                        if not summary.get("errors"):
                            _WEB_APPROVAL_TELEMETRY["last_error"] = None
                            _WEB_APPROVAL_TELEMETRY["last_error_at"] = None
                        else:
                            _WEB_APPROVAL_TELEMETRY["last_error"] = f"unverified:{len(summary['errors'])}"
                            _WEB_APPROVAL_TELEMETRY["last_error_at"] = round(now_wall, 3)
                if (
                    not explicit_poll
                    and isinstance(summary, dict)
                    and not summary.get("errors")
                    and (summary.get("active_tasks") or summary.get("approved") or watcher.has_inflight_mac_approvals())
                ):
                    # Count discovery time towards the target interval. Keep a
                    # pause even after a slow pass, and never overlap scans.
                    elapsed = time.monotonic() - scan_start
                    sleep_seconds = max(1.0, _ACTIVE_BURST_APPROVAL_POLL_SECONDS - elapsed)
                elif (
                    isinstance(summary, dict)
                    and summary.get("active_tasks") == 0
                    and not summary.get("approved")
                    and not summary.get("errors")
                    and not watcher.has_inflight_mac_approvals()
                ):
                    sleep_seconds = max(sleep_seconds, _IDLE_APPROVAL_POLL_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                with _WEB_APPROVAL_TELEMETRY_LOCK:
                    _WEB_APPROVAL_TELEMETRY["last_error"] = type(error).__name__
                    _WEB_APPROVAL_TELEMETRY["last_error_at"] = round(getattr(time, "time", _REAL_WALL_TIME)(), 3)
                is_rate_limited = (
                    isinstance(error, ClientRateLimited) or classify_exception(error).error_code == "RATE_LIMITED"
                )
                if is_rate_limited:
                    consecutive_failures += 1
                    consecutive_rate_limits += 1
                    retry_after = getattr(error, "retry_after_seconds", None)
                    base = (
                        max(sleep_seconds, float(retry_after))
                        if isinstance(retry_after, (int, float)) and retry_after > 0
                        else max(sleep_seconds, 30.0)
                    )
                    sleep_seconds = min(
                        base * (2 ** min(consecutive_rate_limits - 1, 4)),
                        _WATCHER_RATE_LIMIT_MAX_BACKOFF_SECONDS,
                    )
                    logger.warning("Web Task approval scan rate-limited retry_in=%.1fs", sleep_seconds)
                else:
                    consecutive_failures += 1
                    consecutive_rate_limits = 0
                    is_managed_auth_error = isinstance(error, ClientAuthenticationRequired)
                    is_auth_error = is_managed_auth_error or type(error).__name__ == "AuthError"
                    is_context_hiccup = type(error).__name__ == "WebContextUnavailable"
                    is_transient_timeout = isinstance(error, TimeoutError)
                    active_busy = _has_active_gateway_requests()
                    # Metadata failures do not establish a broken shared transport.
                    # Transient background scan timeouts also should back off rather
                    # than resetting the shared client connection.
                    # The client manager owns authentication recovery and its retry gate;
                    # new verified credentials already bypass that gate without a reset.
                    should_recover = (
                        not active_busy
                        and not is_managed_auth_error
                        and not is_context_hiccup
                        and not is_transient_timeout
                        and (is_auth_error or consecutive_failures >= _WATCHER_RECOVERY_FAILURE_THRESHOLD)
                    )
                    logger.warning(
                        "Web Task approval scan unavailable error_type=%s failures=%d recover=%s",
                        type(error).__name__,
                        consecutive_failures,
                        should_recover,
                    )
                    if should_recover:

                        async def recover_if_idle() -> None:
                            # The deadline helper schedules a task. A request may
                            # become active after the first probe but before it runs.
                            if not _has_active_gateway_requests():
                                await recover_client_connection(refresh_browser_cookie=is_auth_error)

                        try:
                            await await_before_deadline(
                                recover_if_idle(),
                                timeout=15,
                            )
                        except Exception as recover_error:
                            logger.warning(
                                "Web Task approval client recovery failed error_type=%s",
                                type(recover_error).__name__,
                            )
                    mac_approved = 0
                    if is_auth_error and mac_app_approvals_enabled():
                        try:
                            mac_approved = int(
                                await await_before_deadline(
                                    _approve_mac_gemini_app_unauthenticated_fallback(),
                                    timeout=60,
                                )
                                or 0
                            )
                        except Exception as mac_error:
                            logger.warning(
                                "Mac Gemini.app auth-fallback approval failed error_type=%s",
                                type(mac_error).__name__,
                            )
                    if mac_approved > 0 or (is_context_hiccup and connection.failures == consecutive_failures == 3):
                        sleep_seconds = _approval_poll_seconds()
                    elif is_auth_error and mac_app_approvals_enabled():
                        sleep_seconds = min(
                            sleep_seconds * (2 ** min(consecutive_failures - 1, 1)),
                            10.0,
                        )
                    else:
                        sleep_seconds = min(
                            sleep_seconds * (2 ** min(consecutive_failures - 1, 3)),
                            _WATCHER_MAX_BACKOFF_SECONDS,
                        )
            await asyncio.sleep(sleep_seconds)
    finally:
        watcher.cancel_inflight_mac_approvals()
        await connection.close()
