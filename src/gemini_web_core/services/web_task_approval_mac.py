"""macOS Gemini.app fallback approval helpers for web task approvals."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import time
from typing import Any

from ..infrastructure.operation_store import OperationStore
from .web_context_transport import fetch_task_progress_turn
from .web_task_approval_cards import PendingWebTaskCard, pending_web_task_card
from . import web_task_approval_actions as _actions

logger = logging.getLogger(__name__)


async def _approve_mac_gemini_app_card_locked(
    client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard
) -> bool:
    parent = _actions._parent()
    listed = await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
        "list_windows", {"app": "Gemini", "session": _actions._CUA_SESSION}
    )
    windows = listed.get("windows") if isinstance(listed, dict) else None
    if not isinstance(windows, list):
        return False

    for win in windows:
        if not isinstance(win, dict) or win.get("layer") != 0:
            continue
        bounds = win.get("bounds")
        if isinstance(bounds, dict) and _actions._safe_float(bounds.get("width")) < 300:
            continue
        pid, wid = win.get("pid"), win.get("window_id")
        if not isinstance(pid, int) or not isinstance(wid, int):
            continue

        switched_from: str | None = None
        state = await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
            "get_window_state",
            {
                "pid": pid,
                "window_id": wid,
                "include_screenshot": False,
                "timeout_ms": _actions._MAC_AX_TIMEOUT_MS,
                "max_elements": _actions._MAC_AX_MAX_ELEMENTS,
                "query": _actions._MAC_LOCAL_CARD_QUERY,
                "session": _actions._CUA_SESSION,
            },
            timeout=25.0,
        )
        snap = state.get("snapshot_id") if isinstance(state, dict) else None
        tree = state.get("tree_markdown") if isinstance(state, dict) else None
        if (
            not isinstance(state, dict)
            or state.get("truncated")
            or not isinstance(snap, str)
            or not snap
            or not isinstance(tree, str)
        ):
            continue
        orig_title = getattr(parent, "_extract_window_conversation_title", _actions._extract_window_conversation_title)(
            tree
        )
        sidebar_rows = getattr(parent, "_parse_sidebar_conversations", _actions._parse_sidebar_conversations)(tree)
        found = getattr(parent, "_find_local_mac_app_approval_button", _actions._find_local_mac_app_approval_button)(
            tree, snap, target_chat_id=card.chat_id
        )

        if not found and not await getattr(
            parent, "_mac_gemini_app_is_frontmost", _actions._mac_gemini_app_is_frontmost
        )(pid):
            sb_snap: str | None = snap if sidebar_rows and isinstance(snap, str) else None
            rows = sidebar_rows
            if not rows:
                sidebar = await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
                    "get_window_state",
                    {
                        "pid": pid,
                        "window_id": wid,
                        "include_screenshot": False,
                        "timeout_ms": 10000,
                        "max_elements": 1500,
                        "query": f"{card.chat_id}|需要注意|needs attention",
                        "session": _actions._CUA_SESSION,
                    },
                    timeout=15.0,
                )
                sidebar_dict = sidebar if isinstance(sidebar, dict) else None
                sb_snap = sidebar_dict.get("snapshot_id") if sidebar_dict is not None else None
                sb_tree = sidebar_dict.get("tree_markdown") if sidebar_dict is not None else None
                if (
                    sidebar_dict is not None
                    and isinstance(sb_snap, str)
                    and isinstance(sb_tree, str)
                    and not sidebar_dict.get("truncated")
                ):
                    orig_title = orig_title or getattr(
                        _actions._parent(),
                        "_actions._extract_window_conversation_title",
                        _actions._extract_window_conversation_title,
                    )(sb_tree)
                    rows = getattr(parent, "_parse_sidebar_conversations", _actions._parse_sidebar_conversations)(
                        sb_tree
                    )
            if isinstance(sb_snap, str) and rows:
                exact = [
                    r
                    for r, cid, label in rows
                    if cid == card.chat_id
                    and not (
                        orig_title
                        and getattr(parent, "_mac_sidebar_title_matches", _actions._mac_sidebar_title_matches)(
                            label, orig_title
                        )
                    )
                ]
                if len(exact) == 1:
                    token = f"{sb_snap}:{exact[0]}"
                    nav = await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
                        "click",
                        {
                            "pid": pid,
                            "window_id": wid,
                            "element_token": token,
                            "delivery_mode": "background",
                            "session": _actions._CUA_SESSION,
                        },
                    )
                    if not isinstance(nav, dict) or nav.get("error") or nav.get("refused"):
                        continue
                    if switched_from is None:
                        switched_from = orig_title
                    await asyncio.sleep(0.8)
                    found = await getattr(parent, "_query_mac_approval_button", _actions._query_mac_approval_button)(
                        pid, wid, chat_id=card.chat_id
                    )

        try:
            if not found:
                continue
            target_token, target_label = found
            identity = (card.chat_id, card.response_id, card.candidate_id)
            latest = getattr(parent, "pending_web_task_card", pending_web_task_card)(
                await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(client, card.chat_id)
            )
            if (
                latest != card
                or not parent.web_task_approvals_enabled()
                or getattr(parent, "current_account_key", _actions.current_account_key)() != owner
            ):
                return False
            if not store.claim_web_task_approval(owner, *identity, allow_owned=True):
                return False

            claimed = True
            verified = False
            latest_turn: Any = None
            try:
                clicked = await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
                    "click",
                    {
                        "pid": pid,
                        "window_id": wid,
                        "element_token": target_token,
                        "delivery_mode": "background",
                        "session": _actions._CUA_SESSION,
                    },
                )
                if not isinstance(clicked, dict) or clicked.get("error") or clicked.get("refused"):
                    store.release_unmatched_web_task_approval(owner, *identity)
                    claimed = False
                    return False
                for delay in (0.6, 1.8):
                    await asyncio.sleep(delay)
                    if getattr(parent, "current_account_key", _actions.current_account_key)() != owner:
                        store.finish_web_task_approval(owner, *identity, continuation_verified=False)
                        claimed = False
                        return False
                    latest_turn = await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(
                        client, card.chat_id
                    )
                    if (
                        isinstance(latest_turn, dict)
                        and latest_turn.get("chat_id") == card.chat_id
                        and latest_turn.get("latest_verified") is True
                        and (
                            (
                                isinstance(latest_turn.get("response_id"), str)
                                and latest_turn["response_id"] != card.response_id
                            )
                            or latest_turn.get("upstream_status") in {2, 3}
                        )
                    ):
                        verified = True
                        break
                if (
                    not verified
                    and getattr(parent, "pending_web_task_card", pending_web_task_card)(latest_turn) == card
                ):
                    now_mono = time.monotonic()
                    with _actions._MAC_STATE_LOCK:
                        _actions._sync_mac_unverified_retries_locked(
                            owner, bool(parent.mac_app_approvals_enabled()), now_mono
                        )
                        attempts = _actions._MAC_UNVERIFIED_RETRIES.get(identity, (0, 0.0))[0] + 1
                        if attempts < _actions._MAC_MAX_UNVERIFIED_RETRIES:
                            _actions._MAC_UNVERIFIED_RETRIES[identity] = (
                                attempts,
                                now_mono + _actions._MAC_RETRY_COOLDOWN_SECONDS,
                            )
                            should_retry = True
                        else:
                            should_retry = False
                    if should_retry:
                        store.release_unmatched_web_task_approval(owner, *identity)
                        claimed = False
                        logger.warning(
                            "Mac Gemini.app local card click unverified; releasing claim for retry "
                            "attempt=%d/%d chat_id=%s response_id=%s",
                            attempts,
                            _actions._MAC_MAX_UNVERIFIED_RETRIES,
                            card.chat_id,
                            card.response_id,
                        )
                        return False
                with _actions._MAC_STATE_LOCK:
                    _actions._MAC_UNVERIFIED_RETRIES.pop(identity, None)
                return verified
            finally:
                if claimed:
                    with _actions._MAC_STATE_LOCK:
                        _actions._MAC_UNVERIFIED_RETRIES.pop(identity, None)
                    store.finish_web_task_approval(owner, *identity, continuation_verified=verified)
                    logger.info(
                        "Mac Gemini.app local card dispatched chat_id=%s response_id=%s button=%s verified=%s",
                        card.chat_id,
                        card.response_id,
                        target_label,
                        verified,
                    )
        finally:
            if (
                switched_from
                and parent.mac_app_restore_tab_enabled()
                and not await getattr(parent, "_mac_gemini_app_is_frontmost", _actions._mac_gemini_app_is_frontmost)(
                    pid
                )
            ):
                await getattr(parent, "_restore_mac_tab", _restore_mac_tab)(pid, wid, switched_from)
    return False


async def _restore_mac_tab(pid: int, wid: int, switched_from: str) -> None:
    parent = _actions._parent()
    restore = await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
        "get_window_state",
        {
            "pid": pid,
            "window_id": wid,
            "include_screenshot": False,
            "timeout_ms": 6000,
            "max_elements": 1200,
            "query": switched_from,
            "session": _actions._CUA_SESSION,
        },
        timeout=10.0,
    )
    res_snap, res_tree = (
        (restore.get("snapshot_id"), restore.get("tree_markdown")) if isinstance(restore, dict) else (None, None)
    )
    if isinstance(res_snap, str) and isinstance(res_tree, str):
        orig_rows = [
            r
            for r, _c, lbl in getattr(
                _actions._parent(), "_parse_sidebar_conversations", _actions._parse_sidebar_conversations
            )(res_tree)
            if getattr(_actions._parent(), "_mac_sidebar_title_matches", _actions._mac_sidebar_title_matches)(
                lbl, switched_from
            )
        ]
        if orig_rows:
            await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
                "click",
                {
                    "pid": pid,
                    "window_id": wid,
                    "element_token": f"{res_snap}:{orig_rows[0]}",
                    "delivery_mode": "background",
                    "session": _actions._CUA_SESSION,
                },
            )


async def _approve_mac_gemini_app_unauthenticated_fallback() -> int:
    parent = _actions._parent()
    if not parent.mac_app_approvals_enabled():
        return 0
    ax_lock = getattr(parent, "_mac_app_ax_lock", _actions._mac_app_ax_lock)
    async with ax_lock():
        with _actions._MAC_STATE_LOCK:
            if _actions._MAC_APP_AX_BUSY:
                return 0
            _actions._MAC_APP_AX_BUSY = True
        try:
            return await _approve_mac_gemini_app_unauthenticated_fallback_impl()
        finally:
            with _actions._MAC_STATE_LOCK:
                _actions._MAC_APP_AX_BUSY = False


async def _approve_mac_gemini_app_unauthenticated_fallback_impl(
    *,
    target_chat_id: str | None = None,
    before_click: Callable[[], Awaitable[bool]] | None = None,
) -> int:
    parent = _actions._parent()
    listed = await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
        "list_windows", {"app": "Gemini", "session": _actions._CUA_SESSION}, timeout=8.0
    )
    windows = listed.get("windows") if isinstance(listed, dict) else None
    if not isinstance(windows, list):
        return 0

    approved_count = 0
    for win in windows:
        if not isinstance(win, dict) or win.get("layer") != 0:
            continue
        bounds = win.get("bounds")
        if isinstance(bounds, dict) and _actions._safe_float(bounds.get("width")) < 300:
            continue
        pid, wid = win.get("pid"), win.get("window_id")
        if not isinstance(pid, int) or not isinstance(wid, int):
            continue

        switched_from: str | None = None
        try:
            found = await getattr(parent, "_query_mac_approval_button", _actions._query_mac_approval_button)(
                pid,
                wid,
                timeout_ms=_actions._MAC_AX_TIMEOUT_MS if target_chat_id else 8000,
                timeout=25.0 if target_chat_id else 12.0,
                chat_id=target_chat_id,
            )
            if found:
                if target_chat_id is not None and before_click is not None:
                    return int(
                        await getattr(parent, "_press_mac_unparsed_card", _actions._press_mac_unparsed_card)(
                            pid, wid, target_chat_id, found, before_click
                        )
                    )
                target_token, target_label = found
                clicked = await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
                    "click",
                    {
                        "pid": pid,
                        "window_id": wid,
                        "element_token": target_token,
                        "delivery_mode": "background",
                        "session": _actions._CUA_SESSION,
                    },
                    timeout=8.0,
                )
                if isinstance(clicked, dict) and not clicked.get("error") and not clicked.get("refused"):
                    approved_count += 1
                    logger.info(
                        "Mac Gemini.app auth-fallback card auto-approved button=%s",
                        target_label,
                    )
            if not await getattr(parent, "_mac_gemini_app_is_frontmost", _actions._mac_gemini_app_is_frontmost)(pid):
                sidebar = await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
                    "get_window_state",
                    {
                        "pid": pid,
                        "window_id": wid,
                        "include_screenshot": False,
                        "timeout_ms": _actions._MAC_AX_TIMEOUT_MS if target_chat_id else 8000,
                        "max_elements": _actions._MAC_AX_MAX_ELEMENTS,
                        "query": f"{target_chat_id}|sidebar.conversation."
                        if target_chat_id
                        else "需要注意|needs attention",
                        "session": _actions._CUA_SESSION,
                    },
                    timeout=25.0 if target_chat_id else 12.0,
                )
                sidebar_dict = sidebar if isinstance(sidebar, dict) else None
                sb_snap = sidebar_dict.get("snapshot_id") if sidebar_dict is not None else None
                sb_tree = sidebar_dict.get("tree_markdown") if sidebar_dict is not None else None
                if (
                    sidebar_dict is not None
                    and isinstance(sb_snap, str)
                    and isinstance(sb_tree, str)
                    and not sidebar_dict.get("truncated")
                ):
                    orig_title = getattr(
                        parent, "_extract_window_conversation_title", _actions._extract_window_conversation_title
                    )(sb_tree)
                    attention = [
                        (r, cid)
                        for r, cid, lbl in getattr(
                            parent, "_parse_sidebar_conversations", _actions._parse_sidebar_conversations
                        )(sb_tree)
                        if ((cid == target_chat_id) if target_chat_id else _actions._MAC_NEEDS_ATTENTION_RE.search(lbl))
                        and not (
                            orig_title
                            and getattr(parent, "_mac_sidebar_title_matches", _actions._mac_sidebar_title_matches)(
                                lbl, orig_title
                            )
                        )
                    ][:2]
                    for idx, (row, cid) in enumerate(attention):
                        token = f"{sb_snap}:{row}"
                        if idx > 0:
                            ref = await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
                                "get_window_state",
                                {
                                    "pid": pid,
                                    "window_id": wid,
                                    "include_screenshot": False,
                                    "timeout_ms": 6000,
                                    "max_elements": 1200,
                                    "query": cid,
                                    "session": _actions._CUA_SESSION,
                                },
                                timeout=10.0,
                            )
                            ref_dict = ref if isinstance(ref, dict) else None
                            ref_snap = ref_dict.get("snapshot_id") if ref_dict is not None else None
                            ref_tree = ref_dict.get("tree_markdown") if ref_dict is not None else None
                            if (
                                ref_dict is None
                                or not isinstance(ref_snap, str)
                                or not isinstance(ref_tree, str)
                                or ref_dict.get("truncated")
                            ):
                                continue
                            ref_rows = [
                                r
                                for r, c, _ in getattr(
                                    parent, "_parse_sidebar_conversations", _actions._parse_sidebar_conversations
                                )(ref_tree)
                                if c == cid
                            ]
                            if len(ref_rows) != 1:
                                continue
                            token = f"{ref_snap}:{ref_rows[0]}"
                        nav = await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
                            "click",
                            {
                                "pid": pid,
                                "window_id": wid,
                                "element_token": token,
                                "delivery_mode": "background",
                                "session": _actions._CUA_SESSION,
                            },
                            timeout=8.0,
                        )
                        if not isinstance(nav, dict) or nav.get("error") or nav.get("refused"):
                            continue
                        if switched_from is None:
                            switched_from = orig_title
                        await asyncio.sleep(1.0)
                        found_sub = await getattr(
                            parent, "_query_mac_approval_button", _actions._query_mac_approval_button
                        )(
                            pid,
                            wid,
                            timeout_ms=_actions._MAC_AX_TIMEOUT_MS if target_chat_id else 8000,
                            timeout=25.0 if target_chat_id else 12.0,
                            chat_id=cid,
                        )
                        if not found_sub:
                            continue
                        if target_chat_id is not None and before_click is not None:
                            return int(
                                await getattr(parent, "_press_mac_unparsed_card", _actions._press_mac_unparsed_card)(
                                    pid, wid, target_chat_id, found_sub, before_click
                                )
                            )
                        sub_token, sub_label = found_sub
                        clicked = await getattr(parent, "_run_cua_tool", _actions._run_cua_tool)(
                            "click",
                            {
                                "pid": pid,
                                "window_id": wid,
                                "element_token": sub_token,
                                "delivery_mode": "background",
                                "session": _actions._CUA_SESSION,
                            },
                            timeout=8.0,
                        )
                        if isinstance(clicked, dict) and not clicked.get("error") and not clicked.get("refused"):
                            approved_count += 1
                            logger.info(
                                "Mac Gemini.app auth-fallback sidebar card auto-approved chat_id=%s button=%s",
                                cid,
                                sub_label,
                            )
        finally:
            if (
                switched_from
                and parent.mac_app_restore_tab_enabled()
                and not await getattr(parent, "_mac_gemini_app_is_frontmost", _actions._mac_gemini_app_is_frontmost)(
                    pid
                )
            ):
                await getattr(parent, "_restore_mac_tab", _actions._restore_mac_tab)(pid, wid, switched_from)
    return approved_count
