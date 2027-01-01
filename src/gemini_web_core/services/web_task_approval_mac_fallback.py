"""macOS Gemini.app tab restore and unauthenticated AX fallback approval helpers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import sys
from typing import Any

logger = logging.getLogger("gemini_web_core.services.web_task_approval_mac")


def _actions_mod() -> Any:
    mod = sys.modules.get("gemini_web_core.services.web_task_approval_actions")
    if mod is None:
        from . import web_task_approval_actions as mod
    return mod


async def _restore_mac_tab(pid: int, wid: int, switched_from: str) -> None:
    _actions = _actions_mod()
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
    _actions = _actions_mod()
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
    _actions = _actions_mod()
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
                await getattr(parent, "_restore_mac_tab", _restore_mac_tab)(pid, wid, switched_from)
    return approved_count
