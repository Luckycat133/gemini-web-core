"""Approval dispatchers for Web Task cards (browser RPC, DOM click, and macOS AX)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import sys
import threading
import time
from typing import Any

from gemini_auto_approver import approver as mac

from ..infrastructure.account_identity import current_account_key
from ..infrastructure.operation_store import OperationStore
from ..infrastructure.task_approval_browser import run_task_approval_browser as run_task_approval_browser  # noqa: F401
from ..infrastructure.task_confirmation import (
    native_clarification_card,
    native_confirmation_card,
)
from ..infrastructure.task_setup import parse_app_setup_card
from .deadlines import await_before_deadline
from .web_context_transport import fetch_task_progress_turn
from .web_task_approval_cards import (
    PendingWebTaskCard,
    _is_known_mac_attached_chat,
    _remember_mac_attached_chat,
    _turn_has_mac_device_bridge,
)
from .web_task_approval_cua import (  # noqa: F401
    _cua_driver_bin as _cua_driver_bin,
    _mac_gemini_app_is_frontmost as _mac_gemini_app_is_frontmost,
    _run_cua_action as _run_cua_action,
    _run_cua_tool as _run_cua_tool,
    mac_app_ax_backend_status as mac_app_ax_backend_status,
    native_macos_ax_available as native_macos_ax_available,
    run_native_ax_tool as run_native_ax_tool,
)
from .web_task_approval_dom import (  # noqa: F401
    _approve_google_tasks_delete as _approve_google_tasks_delete,
    _approve_web_task_browser as _approve_web_task_browser,
    _approve_web_task_dom_card as _approve_web_task_dom_card,
    model_policy_scope_ctx as model_policy_scope_ctx,
)
from .web_task_approval_mac import (  # noqa: F401
    _approve_mac_gemini_app_card_locked as _approve_mac_gemini_app_card_locked,
    _approve_mac_gemini_app_unauthenticated_fallback as _approve_mac_gemini_app_unauthenticated_fallback,
    _approve_mac_gemini_app_unauthenticated_fallback_impl as _approve_mac_gemini_app_unauthenticated_fallback_impl,
    _restore_mac_tab as _restore_mac_tab,
)

logger = logging.getLogger(__name__)


def _is_known_mac_attached_fail_closed(parent: Any, store: OperationStore, owner: str, chat_id: str) -> bool:
    checker = getattr(parent, "_is_known_mac_attached_chat", _is_known_mac_attached_chat)
    try:
        return bool(checker(store, owner, chat_id))
    except Exception:
        logger.warning(
            "Refusing Web Task approval (fail-closed) chat_id=%s because Mac-bridge lookup raised",
            chat_id,
        )
        return True


def _turn_has_mac_bridge_fail_closed(
    parent: Any, payload: Any, store: OperationStore, owner: str, chat_id: str
) -> bool:
    detector = getattr(parent, "_turn_has_mac_device_bridge", _turn_has_mac_device_bridge)
    if detector(payload):
        remember = getattr(parent, "_remember_mac_attached_chat", _remember_mac_attached_chat)
        remember(store, owner, chat_id)
        logger.warning(
            "Refusing Web Task approval chat_id=%s because turn metadata indicates Mac device bridge",
            chat_id,
        )
        return True
    return False


_APPROVAL_DISPATCH_TIMEOUT_SECONDS = 12.0
_CUA_SESSION = "gemini-web-approval"
_MAC_AX_TIMEOUT_MS = 20000
_MAC_AX_MAX_ELEMENTS = 2000
_MAC_LOCAL_CARD_QUERY = mac.LOCAL_CARD_QUERY
_MAC_APPROVAL_QUERY = mac.APPROVAL_QUERY
_MAC_NEEDS_ATTENTION_RE = mac.NEEDS_ATTENTION_RE

_parse_ax_buttons = mac.parse_ax_buttons
_find_mac_app_approval_button = mac.find_approval_button
_extract_window_conversation_title = mac.extract_window_conversation_title
_parse_sidebar_conversations = mac.parse_sidebar_conversations
_mac_sidebar_title_matches = mac.sidebar_title_matches
_find_local_mac_app_approval_button = mac.find_local_approval_button

_MAC_APP_AX_BUSY = False
_MAC_APP_AX_LOCKS: dict[int, asyncio.Lock] = {}
_MAC_MAX_UNVERIFIED_RETRIES = 5
_MAC_RETRY_COOLDOWN_SECONDS = 8.0
_MAC_STATE_LOCK = threading.Lock()
_MAC_UNVERIFIED_RETRIES: dict[tuple[str, str, str], tuple[int, float]] = {}
_MAC_UNVERIFIED_RETRY_OWNER: str | None = None
_MAC_UNVERIFIED_RETRY_ENABLED: bool = True


def _parent() -> Any:
    from . import web_task_approvals as parent

    return parent


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed == parsed and abs(parsed) != float("inf") else default


def _facade_attr(name: str, fallback: Any) -> Any:
    return getattr(sys.modules.get("gemini_web_core.services.web_task_approvals"), name, fallback)


def _current_owner() -> str | None:
    return _facade_attr("current_account_key", current_account_key)()


def _get_extra_cookies() -> dict[str, str]:
    from ..client_manager import get_extra_cookies

    return _facade_attr("get_extra_cookies", get_extra_cookies)()


async def _await_before_deadline(deadline: float | None, *args: Any, **kwargs: Any) -> None:
    await _facade_attr("await_before_deadline", await_before_deadline)(deadline, *args, **kwargs)


def _mac_app_ax_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    stale = [
        k
        for k, existing in _MAC_APP_AX_LOCKS.items()
        if k != loop_id and (getattr(existing, "_loop", None) is not None and getattr(existing, "_loop").is_closed())
    ]
    for k in stale:
        _MAC_APP_AX_LOCKS.pop(k, None)
    lock = _MAC_APP_AX_LOCKS.get(loop_id)
    existing_loop = getattr(lock, "_loop", None) if lock is not None else None
    if lock is None or (existing_loop is not None and (existing_loop is not loop or existing_loop.is_closed())):
        lock = asyncio.Lock()
        _MAC_APP_AX_LOCKS[loop_id] = lock
    return lock


def _prune_retry_map(retry_map: dict[Any, float], now: float, *, max_entries: int = 128) -> None:
    expired = [key for key, deadline in retry_map.items() if deadline <= now]
    for key in expired:
        retry_map.pop(key, None)
    if len(retry_map) <= max_entries:
        return
    ordered = sorted(retry_map.items(), key=lambda item: item[1])
    for key, _ in ordered[: len(retry_map) - max_entries]:
        retry_map.pop(key, None)


def _sync_mac_unverified_retries_locked(owner: str | None, enabled: bool, now: float) -> None:
    global _MAC_UNVERIFIED_RETRY_OWNER, _MAC_UNVERIFIED_RETRY_ENABLED
    if owner != _MAC_UNVERIFIED_RETRY_OWNER or enabled != _MAC_UNVERIFIED_RETRY_ENABLED:
        _MAC_UNVERIFIED_RETRIES.clear()
        _MAC_UNVERIFIED_RETRY_OWNER = owner
        _MAC_UNVERIFIED_RETRY_ENABLED = enabled
        return
    deadlines = {k: v[1] for k, v in _MAC_UNVERIFIED_RETRIES.items()}
    _prune_retry_map(deadlines, now, max_entries=128)
    _MAC_UNVERIFIED_RETRIES.update({k: (_MAC_UNVERIFIED_RETRIES[k][0], v) for k, v in deadlines.items()})
    for k in [k for k in _MAC_UNVERIFIED_RETRIES if k not in deadlines]:
        del _MAC_UNVERIFIED_RETRIES[k]


async def _query_mac_approval_button(
    pid: int,
    wid: int,
    *,
    timeout_ms: int = _MAC_AX_TIMEOUT_MS,
    timeout: float = 25.0,
    chat_id: str | None = None,
) -> tuple[str, str] | None:
    parent = _parent()
    state = await getattr(parent, "_run_cua_tool", _run_cua_tool)(
        "get_window_state",
        {
            "pid": pid,
            "window_id": wid,
            "include_screenshot": False,
            "timeout_ms": timeout_ms,
            "max_elements": _MAC_AX_MAX_ELEMENTS,
            "query": _MAC_LOCAL_CARD_QUERY if chat_id or parent.prefer_conversation_allow() else _MAC_APPROVAL_QUERY,
            "session": _CUA_SESSION,
        },
        timeout=timeout,
    )
    snapshot_id = state.get("snapshot_id") if isinstance(state, dict) else None
    tree = state.get("tree_markdown") if isinstance(state, dict) else None
    if (
        not isinstance(state, dict)
        or state.get("truncated")
        or not isinstance(snapshot_id, str)
        or not snapshot_id
        or not isinstance(tree, str)
    ):
        return None
    if chat_id is not None or parent.prefer_conversation_allow():
        return getattr(parent, "_find_local_mac_app_approval_button", _find_local_mac_app_approval_button)(
            tree, snapshot_id, target_chat_id=chat_id
        )
    return getattr(parent, "_find_mac_app_approval_button", _find_mac_app_approval_button)(tree, snapshot_id)


def _model_policy_scope_ctx(purpose: str) -> Any:
    parent = _parent()
    fn = getattr(parent, "model_policy_scope", None)
    if callable(fn):
        return fn(purpose, allow_fallback=False)
    from .model_policy import model_policy_scope as _model_policy_scope

    return _model_policy_scope(purpose)


def _unparsed_mac_task(payload: Any, chat_id: str) -> bool:
    if (
        not isinstance(payload, dict)
        or payload.get("chat_id") != chat_id
        or payload.get("latest_verified") is not True
        or type(payload.get("upstream_status")) is not int
        or payload["upstream_status"] != 5
    ):
        return False
    candidate = payload.get("candidate")
    return (
        isinstance(candidate, list)
        and len(candidate) > 12
        and candidate[8] == [2]
        and native_confirmation_card(candidate) is None
        and native_clarification_card(candidate) is None
        and not parse_app_setup_card(candidate)["setup_card_present"]
    )


async def _approve_mac_gemini_app_unparsed_task(client: Any, owner: str, chat_id: str) -> bool:
    parent = _parent()

    async def still_waiting() -> bool:
        if (
            getattr(_parent(), "current_account_key", current_account_key)() != owner
            or not parent.web_task_approvals_enabled()
            or not parent.mac_app_approvals_enabled()
        ):
            return False
        turn = await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(client, chat_id)
        return getattr(_parent(), "current_account_key", current_account_key)() == owner and getattr(
            _parent(), "_unparsed_mac_task", _unparsed_mac_task
        )(turn, chat_id)

    ax_lock_fn = getattr(parent, "_mac_app_ax_lock", _mac_app_ax_lock)
    async with ax_lock_fn():
        global _MAC_APP_AX_BUSY
        with _MAC_STATE_LOCK:
            if getattr(parent, "_MAC_APP_AX_BUSY", False) or _MAC_APP_AX_BUSY:
                return False
            _MAC_APP_AX_BUSY = True
            if hasattr(parent, "_MAC_APP_AX_BUSY"):
                setattr(parent, "_MAC_APP_AX_BUSY", True)
        try:
            if not await still_waiting():
                return False
            return bool(
                await getattr(
                    parent,
                    "_approve_mac_gemini_app_unauthenticated_fallback_impl",
                    _approve_mac_gemini_app_unauthenticated_fallback_impl,
                )(target_chat_id=chat_id, before_click=still_waiting)
            )
        finally:
            with _MAC_STATE_LOCK:
                _MAC_APP_AX_BUSY = False
                if hasattr(parent, "_MAC_APP_AX_BUSY"):
                    setattr(parent, "_MAC_APP_AX_BUSY", False)


async def _press_mac_unparsed_card(
    pid: int,
    wid: int,
    chat_id: str,
    found: tuple[str, str],
    before_click: Callable[[], Awaitable[bool]],
) -> bool:
    owner = getattr(_parent(), "current_account_key", current_account_key)()
    if not await before_click():
        return False
    clicked = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
        "click",
        {
            "pid": pid,
            "window_id": wid,
            "element_token": found[0],
            "delivery_mode": "background",
            "session": _CUA_SESSION,
        },
        timeout=8.0,
    )
    if not isinstance(clicked, dict) or clicked.get("error") or clicked.get("refused"):
        return False
    await asyncio.sleep(0.8)
    state = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
        "get_window_state",
        {
            "pid": pid,
            "window_id": wid,
            "include_screenshot": False,
            "timeout_ms": _MAC_AX_TIMEOUT_MS,
            "max_elements": _MAC_AX_MAX_ELEMENTS,
            "query": _MAC_LOCAL_CARD_QUERY,
            "session": _CUA_SESSION,
        },
        timeout=25.0,
    )
    tree = state.get("tree_markdown") if isinstance(state, dict) else None
    snap = state.get("snapshot_id") if isinstance(state, dict) else None
    verified = (
        isinstance(state, dict)
        and isinstance(snap, str)
        and isinstance(tree, str)
        and not state.get("truncated")
        and mac.current_conversation_id(tree) == chat_id
        and owner is not None
        and getattr(_parent(), "current_account_key", current_account_key)() == owner
        and getattr(_parent(), "_find_local_mac_app_approval_button", _find_local_mac_app_approval_button)(tree, snap)
        is None
        and all(label != found[1] for _, label in getattr(_parent(), "_parse_ax_buttons", _parse_ax_buttons)(tree))
    )
    logger.info("Mac Gemini.app unparsed Task card dispatched chat_id=%s ui_card_dismissed=%s", chat_id, verified)
    return verified


async def _approve_mac_gemini_app_card(
    client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard
) -> bool:
    parent = _parent()
    enabled = bool(parent.mac_app_approvals_enabled())
    now = time.monotonic()
    with _MAC_STATE_LOCK:
        _sync_mac_unverified_retries_locked(owner, enabled, now)
        if not enabled or getattr(_parent(), "current_account_key", current_account_key)() != owner:
            return False
        identity = (card.chat_id, card.response_id, card.candidate_id)
        retry_entry = _MAC_UNVERIFIED_RETRIES.get(identity)
        if retry_entry is not None and now < retry_entry[1]:
            return False

    async with getattr(_parent(), "_mac_app_ax_lock", _mac_app_ax_lock)():
        return await getattr(_parent(), "_approve_mac_gemini_app_card_locked", _approve_mac_gemini_app_card_locked)(
            client, store, owner, card
        )
