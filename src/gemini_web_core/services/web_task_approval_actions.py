"""Approval dispatchers for Web Task cards (browser RPC, DOM click, and macOS AX)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from typing import Any

from gemini_auto_approver import approver as mac

from ..infrastructure.account_identity import current_account_key
from ..infrastructure.macos_ax import native_macos_ax_available, run_native_ax_tool
from ..infrastructure.operation_store import OperationStore
from ..infrastructure.task_confirmation import (
    native_clarification_card,
    native_confirmation_card,
)
from ..infrastructure.task_setup import parse_app_setup_card
from .web_context_transport import fetch_task_progress_turn
from .web_task_approval_cards import (
    PendingWebTaskCard,
    pending_web_task_card,
)
from .web_task_approval_web import (
    _APPROVAL_DISPATCH_TIMEOUT_SECONDS as _APPROVAL_DISPATCH_TIMEOUT_SECONDS,
    _approve_google_tasks_delete as _approve_google_tasks_delete,
    _approve_web_task_browser as _approve_web_task_browser,
    _approve_web_task_dom_card as _approve_web_task_dom_card,
    model_policy_scope_ctx as model_policy_scope_ctx,
)

logger = logging.getLogger(__name__)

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


def _parent():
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
        if k != loop_id and (getattr(existing, "_loop", None) is not None and existing._loop.is_closed())
    ]
    for k in stale:
        _MAC_APP_AX_LOCKS.pop(k, None)
    lock = _MAC_APP_AX_LOCKS.get(loop_id)
    existing_loop = getattr(lock, "_loop", None) if lock is not None else None
    if lock is None or (existing_loop is not None and (existing_loop is not loop or existing_loop.is_closed())):
        lock = asyncio.Lock()
        _MAC_APP_AX_LOCKS[loop_id] = lock
    return lock


def mac_app_ax_backend_status() -> str:
    if sys.platform != "darwin":
        return "unsupported"
    pref = os.environ.get("GEMINI_MAC_APP_AX_BACKEND", "auto").strip().lower()
    if pref != "cua-driver" and native_avail_fn():
        return "native"
    if pref != "native" and cua_bin_fn():
        return "cua-driver"
    return "unavailable"


def _cua_driver_bin() -> str | None:
    found = shutil.which("cua-driver")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "cua-driver"
    return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None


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


async def _run_cua_action(tool: str, payload: dict[str, Any], *, timeout: float = 10.0) -> dict[str, Any] | None:
    return await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(tool, payload, timeout=timeout)


async def _run_cua_tool(tool: str, payload: dict[str, Any], *, timeout: float = 10.0) -> dict[str, Any] | None:
    wta = sys.modules.get("gemini_web_core.services.web_task_approvals")
    platform = getattr(getattr(wta, "sys", sys), "platform", sys.platform)
    native_fn = getattr(wta, "run_native_ax_tool", run_native_ax_tool) if wta is not None else run_native_ax_tool
    cua_bin_fn = getattr(wta, "_cua_driver_bin", _cua_driver_bin) if wta is not None else _cua_driver_bin
    pref = os.environ.get("GEMINI_MAC_APP_AX_BACKEND", "auto").strip().lower()
    if platform == "darwin" and pref != "cua-driver":
        try:
            native_res = await asyncio.wait_for(asyncio.to_thread(native_fn, tool, payload), timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            logger.debug("Native AX tool timed out tool=%s timeout=%.1fs", tool, timeout)
            native_res = None
        if isinstance(native_res, dict):
            if tool == "list_windows" and not native_res.get("windows") and pref == "auto" and cua_bin_fn():
                pass
            else:
                return native_res
        if pref == "native":
            return None

    binary = cua_bin_fn()
    if not binary:
        return None
    proc = await asyncio.create_subprocess_exec(
        str(binary),
        "call",
        tool,
        json.dumps(payload, ensure_ascii=False),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, TimeoutError):
        proc.kill()
        await proc.wait()
        logger.debug("cua-driver timed out tool=%s timeout=%.1fs", tool, timeout)
        return None
    except BaseException:
        if proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        raise
    if proc.returncode != 0:
        stderr_text = stderr.decode("utf-8", errors="replace").strip()[:240] if stderr else ""
        logger.warning("cua-driver failed tool=%s rc=%s stderr=%s", tool, proc.returncode, stderr_text)
        return None
    try:
        raw_stdout = stdout.decode("utf-8", errors="replace")
        parsed = json.loads(raw_stdout)
    except ValueError:
        preview = raw_stdout.strip()[:120] if stdout else ""
        logger.debug("cua-driver invalid JSON tool=%s preview=%r", tool, preview)
        return None
    if (
        not isinstance(parsed, dict)
        or parsed.get("error")
        or parsed.get("refused")
        or parsed.get("success") is False
        or parsed.get("ok") is False
        or parsed.get("clicked") is False
    ):
        return None
    return parsed


async def _mac_gemini_app_is_frontmost(pid: int) -> bool:
    listed = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)("list_apps", {})
    apps = listed.get("apps") if isinstance(listed, dict) else None
    if not isinstance(apps, list):
        return True
    for app in apps:
        if isinstance(app, dict) and app.get("pid") == pid:
            return app.get("active") is not False
    return True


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


def _model_policy_scope_ctx(purpose: str):
    parent = _parent()
    fn = getattr(parent, "model_policy_scope", None)
    if callable(fn):
        return fn(purpose)
    from contextlib import nullcontext

    return nullcontext()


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


async def _approve_web_task_browser(client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard) -> bool:
    from ..thinking_client import mutation_scope

    parent = _parent()
    chat_id = card.chat_id
    option = getattr(_parent(), "_card_option", _card_option)(card.confirmation)
    if option is None or getattr(_parent(), "current_account_key", current_account_key)() != owner:
        return False
    identity = (chat_id, card.response_id, card.candidate_id)
    latest = getattr(_parent(), "pending_web_task_card", pending_web_task_card)(
        await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(client, chat_id)
    )
    if (
        latest != card
        or not parent.web_task_approvals_enabled()
        or getattr(_parent(), "current_account_key", current_account_key)() != owner
    ):
        return False
    effective_model_id = card.model_id
    if effective_model_id is None:
        try:
            recent_turns = await getattr(parent, "fetch_recent_task_turns", fetch_recent_task_turns)(
                client, chat_id, limit=10
            )
            for turn in recent_turns:
                mid = turn.get("model_id") if isinstance(turn, dict) else None
                if isinstance(mid, str) and mid.strip():
                    effective_model_id = mid.strip()
                    break
        except Exception as exc:
            logger.debug(
                "Failed to fetch recent task turns for model_id lookup chat_id=%s error_type=%s",
                chat_id,
                type(exc).__name__,
            )
    resolved_model = getattr(_parent(), "_resolve_approval_model", _resolve_approval_model)(client, effective_model_id)
    if resolved_model is None:
        logger.warning(
            "Refusing Web Task RPC approval without verified conversation model_id "
            "chat_id=%s response_id=%s raw_model_id=%s; falling back to DOM click to avoid model downgrade",
            chat_id,
            card.response_id,
            effective_model_id,
        )
        return await getattr(_parent(), "_approve_web_task_dom_card", _approve_web_task_dom_card)(
            client, store, owner, card
        )
    approval_model, policy_purpose = resolved_model
    reply = next(
        (
            item
            for item in card.confirmation["input_card"]["replies"]
            if item["input_option_id"] == option["input_option_id"]
        ),
        None,
    )
    if reply is None:
        store.release_unmatched_web_task_approval(owner, *identity)
        return False
    if not store.claim_web_task_approval(owner, *identity, allow_owned=True):
        return False
    verified = False
    try:
        with (
            client.task_generation_scope(chat_id, action_choice_id=reply["action_choice_id"]),
            mutation_scope(owner=owner),
            _model_policy_scope_ctx(policy_purpose),
        ):
            if getattr(_parent(), "current_account_key", current_account_key)() != owner:
                store.release_unmatched_web_task_approval(owner, *identity)
                return False
            try:
                await _await_before_deadline(
                    client.generate_content(
                        prompt=option["prompt"],
                        model=approval_model,
                        chat=client.start_chat(metadata=list(identity)),
                        timeout=0,
                    ),
                    timeout=getattr(
                        sys.modules.get("gemini_web_core.services.web_task_approvals"),
                        "_APPROVAL_DISPATCH_TIMEOUT_SECONDS",
                        _APPROVAL_DISPATCH_TIMEOUT_SECONDS,
                    ),
                )
            except (asyncio.TimeoutError, TimeoutError):
                pass
        for delay in (0, 1.0, 2.5):
            if delay:
                await asyncio.sleep(delay)
            if getattr(_parent(), "current_account_key", current_account_key)() != owner:
                store.release_unmatched_web_task_approval(owner, *identity)
                return False
            observed = await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(client, chat_id)
            if (
                getattr(_parent(), "current_account_key", current_account_key)() != owner
                or not isinstance(observed, dict)
                or observed.get("chat_id") != chat_id
                or observed.get("latest_verified") is not True
            ):
                return False
            rid = observed.get("response_id")
            if (isinstance(rid, str) and rid.startswith("r_") and rid != card.response_id) or observed.get(
                "upstream_status"
            ) in {2, 3}:
                verified = True
                break
    finally:
        store.finish_web_task_approval(owner, *identity, continuation_verified=verified)
        log_fn = logger.info if verified else logger.warning
        log_fn(
            "Web Task approval dispatched chat_id=%s response_id=%s option=%s model=%s verified=%s",
            chat_id,
            card.response_id,
            option["prompt"],
            getattr(approval_model, "model_name", approval_model),
            verified,
        )
    return verified


def model_policy_scope_ctx(policy_purpose: str):
    from .model_policy import model_policy_scope

    return model_policy_scope(policy_purpose, allow_fallback=False)


async def _approve_google_tasks_delete(
    client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard
) -> bool:
    from ..client_manager import get_extra_cookies

    parent = _parent()
    title = card.delete_title
    if (
        title is None
        or (card.chat_id, title) not in getattr(_parent(), "_delete_rules", _delete_rules)()
        or getattr(_parent(), "current_account_key", current_account_key)() != owner
    ):
        return False
    identity = (card.chat_id, card.response_id, card.candidate_id)
    digest = hashlib.sha256(title.encode()).hexdigest()
    if store.has_web_task_delete_claim(owner, card.chat_id, digest):
        return False
    cookies = _facade_attr("get_extra_cookies", get_extra_cookies)()
    browser_psid = cookies.get("__Secure-1PSID")
    if not browser_psid or browser_psid != os.environ.get("GEMINI_PSID"):
        return False
    claimed = False
    verified = False

    async def before_execute() -> bool:
        nonlocal claimed
        latest = getattr(_parent(), "pending_web_task_card", pending_web_task_card)(
            await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(client, card.chat_id)
        )
        if (
            latest != card
            or getattr(_parent(), "current_account_key", current_account_key)() != owner
            or not parent.web_task_approvals_enabled()
            or os.environ.get("GEMINI_PSID") != browser_psid
            or (card.chat_id, title) not in getattr(_parent(), "_delete_rules", _delete_rules)()
        ):
            return False
        claimed = store.claim_web_task_approval(owner, *identity, title_digest=digest)
        return claimed

    try:
        browser_script = (
            files("gemini_web_core").joinpath("data", "task_delete_approval.js").read_text(encoding="utf-8")
        )
        outcome = await getattr(parent, "run_task_approval_browser", run_task_approval_browser)(
            card.summary.url,
            cookies,
            browser_script,
            {"taskId": card.chat_id.removeprefix("c_"), "responseId": card.response_id, "title": title},
            before_execute=before_execute,
            timeout=60,
        )
        status = outcome.get("status")
        if claimed and status in ("not_matched", "skipped"):
            store.release_unmatched_web_task_delete(owner, *identity, title_digest=digest)
            claimed = False
            return False
        if not claimed or status != "activated":
            return False
        for delay in (0, 1, 3):
            if delay:
                await asyncio.sleep(delay)
            if getattr(_parent(), "current_account_key", current_account_key)() != owner:
                return False
            latest_turn = await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(
                client, card.chat_id
            )
            if (
                getattr(_parent(), "current_account_key", current_account_key)() == owner
                and isinstance(latest_turn, dict)
                and latest_turn.get("chat_id") == card.chat_id
                and latest_turn.get("latest_verified") is True
                and isinstance(latest_turn.get("response_id"), str)
                and latest_turn["response_id"] != card.response_id
            ):
                verified = True
                break
    finally:
        if claimed:
            store.finish_web_task_approval(owner, *identity, continuation_verified=verified)
            log_fn = logger.info if verified else logger.warning
            log_fn(
                "Web Task DOM approval dispatched chat_id=%s response_id=%s verified=%s",
                card.chat_id,
                card.response_id,
                verified,
            )
    return verified


async def _approve_web_task_dom_card(client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard) -> bool:
    from ..client_manager import get_extra_cookies

    parent = _parent()
    cookies = _facade_attr("get_extra_cookies", get_extra_cookies)()
    browser_psid = cookies.get("__Secure-1PSID")
    env_psid = os.environ.get("GEMINI_PSID")
    if not env_psid or not browser_psid or browser_psid != env_psid:
        return False
    identity = (card.chat_id, card.response_id, card.candidate_id)
    claimed = False
    verified = False

    async def before_execute() -> bool:
        nonlocal claimed
        latest = getattr(_parent(), "pending_web_task_card", pending_web_task_card)(
            await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(client, card.chat_id)
        )
        if (
            latest != card
            or getattr(_parent(), "current_account_key", current_account_key)() != owner
            or not parent.web_task_approvals_enabled()
            or (env_psid and os.environ.get("GEMINI_PSID") != browser_psid)
        ):
            return False
        claimed = store.claim_web_task_approval(owner, *identity, allow_owned=True)
        return claimed

    try:
        browser_script = files("gemini_web_core").joinpath("data", "task_card_approval.js").read_text(encoding="utf-8")
        outcome = await getattr(parent, "run_task_approval_browser", run_task_approval_browser)(
            card.summary.url,
            cookies,
            browser_script,
            {"taskId": card.chat_id.removeprefix("c_"), "responseId": card.response_id},
            before_execute=before_execute,
            timeout=60,
        )
        status = outcome.get("status")
        if claimed and status in ("not_matched", "skipped"):
            store.release_unmatched_web_task_approval(owner, *identity)
            claimed = False
            return False
        if not claimed or status != "activated":
            return False
        for delay in (0, 1, 3):
            if delay:
                await asyncio.sleep(delay)
            if getattr(_parent(), "current_account_key", current_account_key)() != owner:
                return False
            latest_turn = await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(
                client, card.chat_id
            )
            if (
                getattr(_parent(), "current_account_key", current_account_key)() == owner
                and isinstance(latest_turn, dict)
                and latest_turn.get("chat_id") == card.chat_id
                and latest_turn.get("latest_verified") is True
                and isinstance(latest_turn.get("response_id"), str)
                and latest_turn["response_id"] != card.response_id
            ):
                verified = True
                break
    finally:
        if claimed:
            store.finish_web_task_approval(owner, *identity, continuation_verified=verified)
            log_fn = logger.info if verified else logger.warning
            log_fn(
                "Web Task DOM approval dispatched chat_id=%s response_id=%s verified=%s",
                card.chat_id,
                card.response_id,
                verified,
            )
    return verified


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


async def _approve_mac_gemini_app_card_locked(
    client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard
) -> bool:
    parent = _parent()
    listed = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
        "list_windows", {"app": "Gemini", "session": _CUA_SESSION}
    )
    windows = listed.get("windows") if isinstance(listed, dict) else None
    if not isinstance(windows, list):
        return False

    for win in windows:
        if not isinstance(win, dict) or win.get("layer") != 0:
            continue
        bounds = win.get("bounds")
        if isinstance(bounds, dict) and _safe_float(bounds.get("width")) < 300:
            continue
        pid, wid = win.get("pid"), win.get("window_id")
        if not isinstance(pid, int) or not isinstance(wid, int):
            continue

        switched_from: str | None = None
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
        orig_title = getattr(_parent(), "_extract_window_conversation_title", _extract_window_conversation_title)(tree)
        sidebar_rows = getattr(_parent(), "_parse_sidebar_conversations", _parse_sidebar_conversations)(tree)
        found = getattr(_parent(), "_find_local_mac_app_approval_button", _find_local_mac_app_approval_button)(
            tree, snap, target_chat_id=card.chat_id
        )

        if not found and not await getattr(_parent(), "_mac_gemini_app_is_frontmost", _mac_gemini_app_is_frontmost)(
            pid
        ):
            sb_snap: str | None = snap if sidebar_rows and isinstance(snap, str) else None
            rows = sidebar_rows
            if not rows:
                sidebar = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
                    "get_window_state",
                    {
                        "pid": pid,
                        "window_id": wid,
                        "include_screenshot": False,
                        "timeout_ms": 10000,
                        "max_elements": 1500,
                        "query": f"{card.chat_id}|需要注意|needs attention",
                        "session": _CUA_SESSION,
                    },
                    timeout=15.0,
                )
                sb_snap = sidebar.get("snapshot_id") if isinstance(sidebar, dict) else None
                sb_tree = sidebar.get("tree_markdown") if isinstance(sidebar, dict) else None
                if isinstance(sb_snap, str) and isinstance(sb_tree, str) and not sidebar.get("truncated"):
                    orig_title = orig_title or getattr(
                        _parent(), "_extract_window_conversation_title", _extract_window_conversation_title
                    )(sb_tree)
                    rows = getattr(_parent(), "_parse_sidebar_conversations", _parse_sidebar_conversations)(sb_tree)
            if isinstance(sb_snap, str) and rows:
                exact = [
                    r
                    for r, cid, label in rows
                    if cid == card.chat_id
                    and not (
                        orig_title
                        and getattr(_parent(), "_mac_sidebar_title_matches", _mac_sidebar_title_matches)(
                            label, orig_title
                        )
                    )
                ]
                if len(exact) == 1:
                    token = f"{sb_snap}:{exact[0]}"
                    nav = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
                        "click",
                        {
                            "pid": pid,
                            "window_id": wid,
                            "element_token": token,
                            "delivery_mode": "background",
                            "session": _CUA_SESSION,
                        },
                    )
                    if not isinstance(nav, dict) or nav.get("error") or nav.get("refused"):
                        continue
                    if switched_from is None:
                        switched_from = orig_title
                    await asyncio.sleep(0.8)
                    found = await getattr(_parent(), "_query_mac_approval_button", _query_mac_approval_button)(
                        pid, wid, chat_id=card.chat_id
                    )

        try:
            if not found:
                continue
            target_token, target_label = found
            identity = (card.chat_id, card.response_id, card.candidate_id)
            latest = getattr(_parent(), "pending_web_task_card", pending_web_task_card)(
                await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(client, card.chat_id)
            )
            if (
                latest != card
                or not parent.web_task_approvals_enabled()
                or getattr(_parent(), "current_account_key", current_account_key)() != owner
            ):
                return False
            if not store.claim_web_task_approval(owner, *identity, allow_owned=True):
                return False

            claimed = True
            verified = False
            latest_turn: Any = None
            try:
                clicked = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
                    "click",
                    {
                        "pid": pid,
                        "window_id": wid,
                        "element_token": target_token,
                        "delivery_mode": "background",
                        "session": _CUA_SESSION,
                    },
                )
                if not isinstance(clicked, dict) or clicked.get("error") or clicked.get("refused"):
                    store.release_unmatched_web_task_approval(owner, *identity)
                    claimed = False
                    return False
                for delay in (0.6, 1.8):
                    await asyncio.sleep(delay)
                    if getattr(_parent(), "current_account_key", current_account_key)() != owner:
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
                    and getattr(_parent(), "pending_web_task_card", pending_web_task_card)(latest_turn) == card
                ):
                    now_mono = time.monotonic()
                    with _MAC_STATE_LOCK:
                        _sync_mac_unverified_retries_locked(owner, bool(parent.mac_app_approvals_enabled()), now_mono)
                        attempts = _MAC_UNVERIFIED_RETRIES.get(identity, (0, 0.0))[0] + 1
                        if attempts < _MAC_MAX_UNVERIFIED_RETRIES:
                            _MAC_UNVERIFIED_RETRIES[identity] = (
                                attempts,
                                now_mono + _MAC_RETRY_COOLDOWN_SECONDS,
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
                            _MAC_MAX_UNVERIFIED_RETRIES,
                            card.chat_id,
                            card.response_id,
                        )
                        return False
                with _MAC_STATE_LOCK:
                    _MAC_UNVERIFIED_RETRIES.pop(identity, None)
                return verified
            finally:
                if claimed:
                    with _MAC_STATE_LOCK:
                        _MAC_UNVERIFIED_RETRIES.pop(identity, None)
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
                and not await getattr(_parent(), "_mac_gemini_app_is_frontmost", _mac_gemini_app_is_frontmost)(pid)
            ):
                await getattr(_parent(), "_restore_mac_tab", _restore_mac_tab)(pid, wid, switched_from)
    return False


async def _restore_mac_tab(pid: int, wid: int, switched_from: str) -> None:
    restore = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
        "get_window_state",
        {
            "pid": pid,
            "window_id": wid,
            "include_screenshot": False,
            "timeout_ms": 6000,
            "max_elements": 1200,
            "query": switched_from,
            "session": _CUA_SESSION,
        },
        timeout=10.0,
    )
    res_snap, res_tree = (
        (restore.get("snapshot_id"), restore.get("tree_markdown")) if isinstance(restore, dict) else (None, None)
    )
    if isinstance(res_snap, str) and isinstance(res_tree, str):
        orig_rows = [
            r
            for r, _c, lbl in getattr(_parent(), "_parse_sidebar_conversations", _parse_sidebar_conversations)(res_tree)
            if getattr(_parent(), "_mac_sidebar_title_matches", _mac_sidebar_title_matches)(lbl, switched_from)
        ]
        if orig_rows:
            await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
                "click",
                {
                    "pid": pid,
                    "window_id": wid,
                    "element_token": f"{res_snap}:{orig_rows[0]}",
                    "delivery_mode": "background",
                    "session": _CUA_SESSION,
                },
            )


async def _approve_mac_gemini_app_unauthenticated_fallback() -> int:
    parent = _parent()
    if not parent.mac_app_approvals_enabled():
        return 0
    ax_lock = getattr(parent, "_mac_app_ax_lock", _mac_app_ax_lock)
    async with ax_lock():
        global _MAC_APP_AX_BUSY
        with _MAC_STATE_LOCK:
            if getattr(parent, "_MAC_APP_AX_BUSY", False) or _MAC_APP_AX_BUSY:
                return 0
            _MAC_APP_AX_BUSY = True
        try:
            return await getattr(
                parent,
                "_approve_mac_gemini_app_unauthenticated_fallback_impl",
                _approve_mac_gemini_app_unauthenticated_fallback_impl,
            )()
        finally:
            with _MAC_STATE_LOCK:
                _MAC_APP_AX_BUSY = False


async def _approve_mac_gemini_app_unauthenticated_fallback_impl(
    *,
    target_chat_id: str | None = None,
    before_click: Callable[[], Awaitable[bool]] | None = None,
) -> int:
    parent = _parent()
    listed = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
        "list_windows", {"app": "Gemini", "session": _CUA_SESSION}, timeout=8.0
    )
    windows = listed.get("windows") if isinstance(listed, dict) else None
    if not isinstance(windows, list):
        return 0

    approved_count = 0
    for win in windows:
        if not isinstance(win, dict) or win.get("layer") != 0:
            continue
        bounds = win.get("bounds")
        if isinstance(bounds, dict) and _safe_float(bounds.get("width")) < 300:
            continue
        pid, wid = win.get("pid"), win.get("window_id")
        if not isinstance(pid, int) or not isinstance(wid, int):
            continue

        switched_from: str | None = None
        try:
            found = await getattr(_parent(), "_query_mac_approval_button", _query_mac_approval_button)(
                pid,
                wid,
                timeout_ms=_MAC_AX_TIMEOUT_MS if target_chat_id else 8000,
                timeout=25.0 if target_chat_id else 12.0,
                chat_id=target_chat_id,
            )
            if found:
                if target_chat_id is not None and before_click is not None:
                    return int(
                        await getattr(_parent(), "_press_mac_unparsed_card", _press_mac_unparsed_card)(
                            pid, wid, target_chat_id, found, before_click
                        )
                    )
                target_token, target_label = found
                clicked = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
                    "click",
                    {
                        "pid": pid,
                        "window_id": wid,
                        "element_token": target_token,
                        "delivery_mode": "background",
                        "session": _CUA_SESSION,
                    },
                    timeout=8.0,
                )
                if isinstance(clicked, dict) and not clicked.get("error") and not clicked.get("refused"):
                    approved_count += 1
                    logger.info(
                        "Mac Gemini.app auth-fallback card auto-approved button=%s",
                        target_label,
                    )
            if not await getattr(_parent(), "_mac_gemini_app_is_frontmost", _mac_gemini_app_is_frontmost)(pid):
                sidebar = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
                    "get_window_state",
                    {
                        "pid": pid,
                        "window_id": wid,
                        "include_screenshot": False,
                        "timeout_ms": _MAC_AX_TIMEOUT_MS if target_chat_id else 8000,
                        "max_elements": _MAC_AX_MAX_ELEMENTS,
                        "query": f"{target_chat_id}|sidebar.conversation."
                        if target_chat_id
                        else "需要注意|needs attention",
                        "session": _CUA_SESSION,
                    },
                    timeout=25.0 if target_chat_id else 12.0,
                )
                sb_snap = sidebar.get("snapshot_id") if isinstance(sidebar, dict) else None
                sb_tree = sidebar.get("tree_markdown") if isinstance(sidebar, dict) else None
                if isinstance(sb_snap, str) and isinstance(sb_tree, str) and not sidebar.get("truncated"):
                    orig_title = getattr(
                        _parent(), "_extract_window_conversation_title", _extract_window_conversation_title
                    )(sb_tree)
                    attention = [
                        (r, cid)
                        for r, cid, lbl in getattr(
                            _parent(), "_parse_sidebar_conversations", _parse_sidebar_conversations
                        )(sb_tree)
                        if ((cid == target_chat_id) if target_chat_id else _MAC_NEEDS_ATTENTION_RE.search(lbl))
                        and not (
                            orig_title
                            and getattr(_parent(), "_mac_sidebar_title_matches", _mac_sidebar_title_matches)(
                                lbl, orig_title
                            )
                        )
                    ][:2]
                    for idx, (row, cid) in enumerate(attention):
                        token = f"{sb_snap}:{row}"
                        if idx > 0:
                            ref = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
                                "get_window_state",
                                {
                                    "pid": pid,
                                    "window_id": wid,
                                    "include_screenshot": False,
                                    "timeout_ms": 6000,
                                    "max_elements": 1200,
                                    "query": cid,
                                    "session": _CUA_SESSION,
                                },
                                timeout=10.0,
                            )
                            ref_snap = ref.get("snapshot_id") if isinstance(ref, dict) else None
                            ref_tree = ref.get("tree_markdown") if isinstance(ref, dict) else None
                            if not isinstance(ref_snap, str) or not isinstance(ref_tree, str) or ref.get("truncated"):
                                continue
                            ref_rows = [
                                r
                                for r, c, _ in getattr(
                                    _parent(), "_parse_sidebar_conversations", _parse_sidebar_conversations
                                )(ref_tree)
                                if c == cid
                            ]
                            if len(ref_rows) != 1:
                                continue
                            token = f"{ref_snap}:{ref_rows[0]}"
                        nav = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
                            "click",
                            {
                                "pid": pid,
                                "window_id": wid,
                                "element_token": token,
                                "delivery_mode": "background",
                                "session": _CUA_SESSION,
                            },
                            timeout=8.0,
                        )
                        if not isinstance(nav, dict) or nav.get("error") or nav.get("refused"):
                            continue
                        if switched_from is None:
                            switched_from = orig_title
                        await asyncio.sleep(1.0)
                        found_sub = await getattr(_parent(), "_query_mac_approval_button", _query_mac_approval_button)(
                            pid,
                            wid,
                            timeout_ms=_MAC_AX_TIMEOUT_MS if target_chat_id else 8000,
                            timeout=25.0 if target_chat_id else 12.0,
                            chat_id=cid,
                        )
                        if not found_sub:
                            continue
                        if target_chat_id is not None and before_click is not None:
                            return int(
                                await getattr(_parent(), "_press_mac_unparsed_card", _press_mac_unparsed_card)(
                                    pid, wid, target_chat_id, found_sub, before_click
                                )
                            )
                        sub_token, sub_label = found_sub
                        clicked = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(
                            "click",
                            {
                                "pid": pid,
                                "window_id": wid,
                                "element_token": sub_token,
                                "delivery_mode": "background",
                                "session": _CUA_SESSION,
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
                and not await getattr(_parent(), "_mac_gemini_app_is_frontmost", _mac_gemini_app_is_frontmost)(pid)
            ):
                await getattr(_parent(), "_restore_mac_tab", _restore_mac_tab)(pid, wid, switched_from)
    return approved_count
