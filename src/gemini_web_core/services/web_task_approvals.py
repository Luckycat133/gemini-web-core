"""Observe native approval cards on website Tasks without taking cleanup ownership."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
import hashlib
from importlib.resources import files
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import sys
import time
from typing import Any
from urllib.parse import quote

from gemini_auto_approver import approver as mac

from ..domain.results import classify_exception
from ..domain.task_progress import TaskPendingApproval
from ..domain.web_tasks import TASK_STATUS_INPUT_REQUIRED
from ..infrastructure.account_identity import current_account_key
from ..infrastructure.macos_ax import native_macos_ax_available, run_native_ax_tool
from ..infrastructure.operation_store import OperationStore
from ..infrastructure.task_confirmation import (
    is_local_machine_card as _is_local_machine_card,
    native_clarification_card,
    native_confirmation_card,
    one_time_browser_option,
    parse_confirmation_replies,
    prefer_conversation_allow,
    select_auto_approve_option,
)
from ..infrastructure.task_approval_browser import run_task_approval_browser
from ..infrastructure.task_setup import parse_app_setup_card
from .deadlines import await_before_deadline
from .model_policy import model_policy_family, model_policy_scope
from .web_context_transport import fetch_recent_task_turns, fetch_task_metadata_page, fetch_task_progress_turn

logger = logging.getLogger(__name__)


def task_auto_approve_enabled() -> bool:
    return os.environ.get("GEMINI_TASK_AUTO_APPROVE", "true").strip().lower() not in {"false", "0", "no", "off"}
_TASK_CHAT_ID = re.compile(r"c_[A-Za-z0-9_-]{1,128}")
_DELETE_RULES_ENV = "GEMINI_TASK_GOOGLE_TASKS_DELETE_RULES"
_SUBAGENT_PARENT_SCAN_LIMIT = 20
_RECENT_COMPLETED_SUBAGENT_SCAN_LIMIT = 3
_APPROVAL_DISPATCH_TIMEOUT_SECONDS = 12.0
_ACTIVE_BURST_APPROVAL_POLL_SECONDS = 2.0
_DEFAULT_APPROVAL_POLL_SECONDS = 3.0
_IDLE_APPROVAL_POLL_SECONDS = 8.0
_WATCHER_SCAN_TIMEOUT_SECONDS = 120.0
_WATCHER_RECOVERY_FAILURE_THRESHOLD = 2
_WATCHER_MAX_BACKOFF_SECONDS = 30.0
_WATCHER_RATE_LIMIT_MAX_BACKOFF_SECONDS = 300.0
_YIELD_TO_LOCAL_GATEWAY: ContextVar[bool] = ContextVar("_YIELD_TO_LOCAL_GATEWAY", default=False)
_ACTIVE_REQUEST_PROBE: Callable[[], bool] | None = None
_MAC_APP_AX_BUSY = False
_MAC_APP_AX_LOCKS: dict[int, asyncio.Lock] = {}
_MAC_MAX_UNVERIFIED_RETRIES = 5
_MAC_RETRY_COOLDOWN_SECONDS = 8.0
_MAC_UNVERIFIED_RETRIES: dict[tuple[str, str, str], tuple[int, float]] = {}


def _mac_app_ax_lock() -> asyncio.Lock:
    loop_id = id(asyncio.get_running_loop())
    lock = _MAC_APP_AX_LOCKS.get(loop_id)
    if lock is None:
        if len(_MAC_APP_AX_LOCKS) > 16:
            _MAC_APP_AX_LOCKS.clear()
        lock = asyncio.Lock()
        _MAC_APP_AX_LOCKS[loop_id] = lock
    return lock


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
_CUA_SESSION = "gemini-web-approval"
_MAC_AX_TIMEOUT_MS = 20000
_MAC_AX_MAX_ELEMENTS = 2000
_MAC_LOCAL_CARD_QUERY = mac.LOCAL_CARD_QUERY
_MAC_APPROVAL_QUERY = mac.APPROVAL_QUERY
_MAC_NEEDS_ATTENTION_RE = mac.NEEDS_ATTENTION_RE

# Keep the async transport and Task ledger here. All AX matching uses the
# same implementation as the standalone Gemini.app scanner.
_parse_ax_buttons = mac.parse_ax_buttons
_find_mac_app_approval_button = mac.find_approval_button
_extract_window_conversation_title = mac.extract_window_conversation_title
_parse_sidebar_conversations = mac.parse_sidebar_conversations
_mac_sidebar_title_matches = mac.sidebar_title_matches
_find_local_mac_app_approval_button = mac.find_local_approval_button


def _approval_poll_seconds() -> float:
    raw = os.environ.get("GEMINI_TASK_APPROVAL_POLL_SECONDS", "").strip()
    if not raw:
        return _DEFAULT_APPROVAL_POLL_SECONDS
    try:
        parsed = float(raw)
    except ValueError:
        return _DEFAULT_APPROVAL_POLL_SECONDS
    return max(2.0, parsed)


def local_gateway_running() -> bool:
    """Return True when the persistent local HTTP gateway (default 127.0.0.1:18090) is listening."""
    if os.environ.get("GEMINI_TASK_WEB_APPROVALS_FORCE", "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    raw_port = os.environ.get("GEMINI_API_PORT", "").strip()
    try:
        port = int(raw_port) if raw_port else 18090
    except ValueError:
        port = 18090
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.15):
            return True
    except OSError:
        return False


_REAL_WALL_TIME = time.time
_WEB_TASK_APPROVALS_OVERRIDE: bool | None = None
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
    os.environ["GEMINI_TASK_PREFER_CONVERSATION_ALLOW"] = "true" if enabled else "false"
    return prefer_conversation_allow()


def web_task_approval_status_snapshot() -> dict[str, Any]:
    """Return a sanitized live snapshot of the Web Task auto-approval watcher."""
    return {
        "enabled": web_task_approvals_enabled(),
        "prefer_conversation_allow": prefer_conversation_allow(),
        "last_scan_at": _WEB_APPROVAL_TELEMETRY["last_scan_at"],
        "active_tasks": int(_WEB_APPROVAL_TELEMETRY["active_tasks"]),
        "approved_total": int(_WEB_APPROVAL_TELEMETRY["approved_total"]),
        "recent_approvals": list(_WEB_APPROVAL_TELEMETRY["recent_approvals"]),
        "last_error": _WEB_APPROVAL_TELEMETRY["last_error"],
        "last_error_at": _WEB_APPROVAL_TELEMETRY["last_error_at"],
    }


def web_task_approvals_enabled() -> bool:
    if _WEB_TASK_APPROVALS_OVERRIDE is not None:
        return _WEB_TASK_APPROVALS_OVERRIDE
    return (
        task_auto_approve_enabled()
        and os.environ.get("GEMINI_TASK_WEB_APPROVALS", "true").strip().lower() not in {"false", "0", "no", "off"}
    )


def mac_app_approvals_enabled() -> bool:
    return (
        sys.platform == "darwin"
        and os.environ.get("GEMINI_TASK_MAC_APP_APPROVALS", "true").strip().lower() not in {"false", "0", "no", "off"}
    )


def mac_app_restore_tab_enabled() -> bool:
    return os.environ.get("GEMINI_MAC_APP_RESTORE_TAB", "false").strip().lower() in {"true", "1", "yes", "on"}


def _is_sandbox_command_card(native: list[Any]) -> bool:
    """Detect cloud sandbox shell confirmation cards (terminal_rond100 / shield_lock_rond100)."""
    if len(native) > 15 and native[15] == "shield_lock_rond100":
        return True
    details = native[11] if len(native) > 11 else None
    if isinstance(details, list):
        for item in details:
            if isinstance(item, list) and item and item[0] == "terminal_rond100":
                return True
    return False


@dataclass(frozen=True)
class PendingWebTaskCard:
    chat_id: str
    response_id: str
    candidate_id: str
    confirmation: dict[str, Any]
    summary: TaskPendingApproval
    delete_title: str | None = None
    local_machine: bool = False
    model_id: str | None = None


def _delete_rules() -> frozenset[tuple[str, str]]:
    raw = os.environ.get(_DELETE_RULES_ENV, "")
    if not raw or len(raw) > 65_536:
        return frozenset()
    try:
        rules = json.loads(raw)
    except (ValueError, RecursionError):
        return frozenset()
    if not isinstance(rules, list) or len(rules) > 100:
        return frozenset()
    configured: set[tuple[str, str]] = set()
    for item in rules:
        if not isinstance(item, dict) or set(item) != {"task_id", "title"}:
            return frozenset()
        chat_id, title = item["task_id"], item["title"]
        if (not isinstance(chat_id, str) or _TASK_CHAT_ID.fullmatch(chat_id) is None
                or not isinstance(title, str) or not 1 <= len(title) <= 300 or title.strip() != title
                or any(ord(character) < 32 or 0xD800 <= ord(character) <= 0xDFFF for character in title)):
            return frozenset()
        configured.add((chat_id, title))
    return frozenset(configured)


def _delete_title(native: list[Any], candidate: list[Any], confirmation: dict[str, Any]) -> str | None:
    """Require the observed single-item Google Tasks card and its matching reply text."""
    if len(native) <= 11 or native[2] != "要允许 Gemini **删除任务**吗？":
        return None
    card = confirmation["input_card"]
    options = confirmation["input_options"]
    if (card.get("unsupported") or card.get("requires_option_id") is not False
            or [(option["label"], option["prompt"]) for option in options] != [("允许", "允许"), ("不允许", "不允许")]
            or [reply["action_path"] for reply in card["replies"]] != [[6, 0], [8, 0]]):
        return None
    details = native[11]
    if not isinstance(details, list) or len(details) != 1:
        return None
    item = details[0]
    if (not isinstance(item, list) or len(item) != 4 or item[:2] != [None, None] or item[3] is not True
            or not isinstance(item[2], str) or not item[2].startswith("**") or not item[2].endswith("**")):
        return None
    title = item[2][2:-2]
    text = candidate[1]
    if not title or not isinstance(text, list) or not text or not isinstance(text[0], str):
        return None
    first_line, _, _ = text[0].strip().partition("\n")
    return title if first_line.strip() == f"确定要删除“{title}”吗？" else None


def _card_option(confirmation: dict[str, Any]) -> dict[str, str] | None:
    return select_auto_approve_option(confirmation) or one_time_browser_option(confirmation)


_MAC_DESKTOP_CLIENT_ORIGIN = 41
_KNOWN_MAC_ATTACHED_CHATS: set[tuple[str, str]] = set()
_LOGGED_MAC_REFUSALS: set[tuple[str, str]] = set()


def _remember_mac_attached_chat(store: OperationStore | None, owner: str | None, chat_id: str | None) -> None:
    if not owner or not chat_id:
        return
    if len(_KNOWN_MAC_ATTACHED_CHATS) > 1024:
        _KNOWN_MAC_ATTACHED_CHATS.clear()
    _KNOWN_MAC_ATTACHED_CHATS.add((owner, chat_id))
    if store is not None:
        with suppress(Exception):
            store.mark_mac_attached_chat(owner, chat_id)


def _is_known_mac_attached_chat(store: OperationStore | None, owner: str | None, chat_id: str | None) -> bool:
    if not owner or not chat_id:
        return False
    if (owner, chat_id) in _KNOWN_MAC_ATTACHED_CHATS:
        return True
    if store is not None:
        if store.is_mac_attached_chat(owner, chat_id) is True:
            _KNOWN_MAC_ATTACHED_CHATS.add((owner, chat_id))
            return True
    return False


def _turn_has_mac_device_bridge(payload: Any) -> bool:
    """Return True when turn metadata indicates Mac Gemini.app or a bound local device bridge."""
    if not isinstance(payload, dict):
        return False
    bound = payload.get("bound_device")
    if isinstance(bound, (list, tuple)) and any(isinstance(item, str) and item.strip() for item in bound):
        return True
    return payload.get("client_origin") == _MAC_DESKTOP_CLIENT_ORIGIN


def pending_web_task_card(payload: Any) -> PendingWebTaskCard | None:
    if (not isinstance(payload, dict) or payload.get("latest_verified") is not True
            or type(payload.get("upstream_status")) is not int
            or payload["upstream_status"] != TASK_STATUS_INPUT_REQUIRED):
        return None
    chat_id, rid, candidate = (payload.get(key) for key in ("chat_id", "response_id", "candidate"))
    if (not isinstance(chat_id, str) or not _TASK_CHAT_ID.fullmatch(chat_id)
            or not isinstance(rid, str) or not rid.startswith("r_")
            or not isinstance(candidate, list) or len(candidate) < 13 or not isinstance(candidate[0], str)
            or not candidate[0].startswith("rc_")):
        return None
    state = candidate[8]
    if not isinstance(state, list) or not state or type(state[0]) is not int or state[0] != 2:
        return None
    if parse_app_setup_card(candidate)["setup_card_present"]:
        return None
    if native_clarification_card(candidate) is not None:
        return None
    native = native_confirmation_card(candidate)
    if native is None or (len(native) > 14 and native[14] not in (None, "", [])):
        return None
    if (
        not any(len(native) > slot and native[slot] not in (None, "", []) for slot in (6, 7, 8))
        and not (len(native) > 13 and native[13] not in (None, "", []))
    ):
        return None
    confirmation = parse_confirmation_replies(native, chat_id=chat_id, response_id=rid, candidate_id=candidate[0])
    url = "https://gemini.google.com/app/" + quote(chat_id.removeprefix("c_"), safe="")
    delete_title = None
    local_machine = _is_local_machine_card(native) or _turn_has_mac_device_bridge(payload)
    auto_enabled = web_task_approvals_enabled()
    if local_machine:
        if mac_app_approvals_enabled():
            notice = TaskPendingApproval("local_machine", "Approve in Mac Gemini app", "local_app_required", url)
        else:
            notice = TaskPendingApproval("local_machine", "Review in Mac Gemini app", "native_review_required", url)
    elif one_time_browser_option(confirmation) is not None:
        notice = TaskPendingApproval("browser", "Allow browser use for this step", "browser_grant_available", url)
    elif (len(native) > 2 and native[1] == "Google Tasks" and isinstance(native[2], str)
          and re.search(r"删除任务|刪除工作|\bdelete tasks?\b", native[2], flags=re.IGNORECASE)):
        delete_title = _delete_title(native, candidate, confirmation)
        configured = delete_title is not None and (chat_id, delete_title) in _delete_rules()
        state_label = (
            "browser_approval_configured"
            if (configured or auto_enabled) and delete_title is not None
            else ("auto_approval_available" if auto_enabled else "native_review_required")
        )
        notice = TaskPendingApproval("google_tasks_delete", "Delete a Google Tasks item", state_label, url)
    elif _is_sandbox_command_card(native) and _card_option(confirmation) is not None:
        state_label = "auto_approval_available" if auto_enabled else "native_review_required"
        notice = TaskPendingApproval(
            "sandbox_command", "Auto-approve sandbox command confirmation card", state_label, url
        )
    elif _card_option(confirmation) is not None:
        state_label = "auto_approval_available" if auto_enabled else "native_review_required"
        notice = TaskPendingApproval("confirmation", "Auto-approve interactive confirmation card", state_label, url)
    else:
        state_label = "auto_approval_available" if auto_enabled else "native_review_required"
        notice = TaskPendingApproval("confirmation", "Review the native approval card", state_label, url)
    raw_model_id = payload.get("model_id")
    model_id = raw_model_id.strip() if isinstance(raw_model_id, str) and raw_model_id.strip() else None
    return PendingWebTaskCard(chat_id, rid, candidate[0], confirmation, notice, delete_title, local_machine, model_id)


def _resolve_approval_model(client: Any, model_id: str | None) -> tuple[Any, str] | None:
    """Preserve the conversation's observed model_id so approvals never downgrade neon/carbon/auto to hydrogen.

    Returns ``None`` when ``model_id`` is absent or unmapped rather than guessing ``hydrogen``.
    """
    if not model_id:
        return None
    registry = getattr(client, "_model_registry", None)
    if isinstance(registry, dict):
        matched = registry.get(model_id)
        if matched is None:
            for entry in registry.values():
                if getattr(entry, "model_id", None) == model_id:
                    matched = entry
                    break
        if matched is not None:
            family = model_policy_family(matched)
            return matched, ("unspecified" if family == "auto" else "task")
    return None


async def _approve_web_task_browser(client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard) -> bool:
    from ..thinking_client import mutation_scope

    chat_id = card.chat_id
    option = _card_option(card.confirmation)
    if option is None or current_account_key() != owner:
        return False
    identity = (chat_id, card.response_id, card.candidate_id)
    # Double-check the latest card before claiming. Older turns and changed
    # button queries are still observable history, but are not executable.
    latest = pending_web_task_card(await fetch_task_progress_turn(client, chat_id))
    if latest != card or not web_task_approvals_enabled() or current_account_key() != owner:
        return False
    effective_model_id = card.model_id
    if effective_model_id is None:
        try:
            recent_turns = await fetch_recent_task_turns(client, chat_id, limit=10)
            for turn in recent_turns:
                mid = turn.get("model_id") if isinstance(turn, dict) else None
                if isinstance(mid, str) and mid.strip():
                    effective_model_id = mid.strip()
                    break
        except Exception:
            pass
    resolved_model = _resolve_approval_model(client, effective_model_id)
    if resolved_model is None:
        logger.warning(
            "Refusing Web Task RPC approval without verified conversation model_id "
            "chat_id=%s response_id=%s raw_model_id=%s; falling back to DOM click to avoid model downgrade",
            chat_id,
            card.response_id,
            effective_model_id,
        )
        return await _approve_web_task_dom_card(client, store, owner, card)
    approval_model, policy_purpose = resolved_model
    if not store.claim_web_task_approval(owner, *identity, allow_owned=True):
        return False
    reply = next(item for item in card.confirmation["input_card"]["replies"]
                 if item["input_option_id"] == option["input_option_id"])
    verified = False
    try:
        with (client.task_generation_scope(chat_id, action_choice_id=reply["action_choice_id"]),
              mutation_scope(owner=owner), model_policy_scope(policy_purpose, allow_fallback=False)):
            if current_account_key() != owner:
                return False
            try:
                await await_before_deadline(
                    client.generate_content(
                        prompt=option["prompt"], model=approval_model, chat=client.start_chat(metadata=list(identity)), timeout=0,
                    ),
                    timeout=_APPROVAL_DISPATCH_TIMEOUT_SECONDS,
                )
            except (asyncio.TimeoutError, TimeoutError):
                pass
        # A dispatched reply may still be propagating. Only repeat the read.
        for delay in (0, 1.0, 2.5):
            if delay:
                await asyncio.sleep(delay)
            if current_account_key() != owner:
                return False
            observed = await fetch_task_progress_turn(client, chat_id)
            if (current_account_key() != owner or not isinstance(observed, dict)
                    or observed.get("chat_id") != chat_id or observed.get("latest_verified") is not True):
                return False
            rid = observed.get("response_id")
            if ((isinstance(rid, str) and rid.startswith("r_") and rid != card.response_id)
                    or observed.get("upstream_status") in {2, 3}):
                verified = True
                break
    finally:
        # A timeout, cancellation or crash never causes an automatic resend.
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


async def _approve_google_tasks_delete(client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard) -> bool:
    from ..client_manager import get_extra_cookies

    title = card.delete_title
    if title is None or (card.chat_id, title) not in _delete_rules() or current_account_key() != owner:
        return False
    identity = (card.chat_id, card.response_id, card.candidate_id)
    digest = hashlib.sha256(title.encode()).hexdigest()
    if store.has_web_task_delete_claim(owner, card.chat_id, digest):
        return False
    cookies = get_extra_cookies()
    browser_psid = cookies.get("__Secure-1PSID")
    if not browser_psid or browser_psid != os.environ.get("GEMINI_PSID"):
        return False
    claimed = False
    verified = False

    async def before_execute() -> bool:
        nonlocal claimed
        latest = pending_web_task_card(await fetch_task_progress_turn(client, card.chat_id))
        if (latest != card or current_account_key() != owner or not web_task_approvals_enabled()
                or os.environ.get("GEMINI_PSID") != browser_psid
                or (card.chat_id, title) not in _delete_rules()):
            return False
        claimed = store.claim_web_task_approval(owner, *identity, title_digest=digest)
        return claimed

    try:
        browser_script = files("gemini_web_core").joinpath("data", "task_delete_approval.js").read_text(encoding="utf-8")
        outcome = await run_task_approval_browser(
            card.summary.url, cookies, browser_script,
            {"taskId": card.chat_id.removeprefix("c_"), "responseId": card.response_id, "title": title},
            before_execute=before_execute, timeout=60,
        )
        status = outcome.get("status")
        if claimed and status in ("not_matched", "skipped"):
            store.release_unmatched_web_task_delete(owner, *identity, title_digest=digest)
            claimed = False
            return False
        if not claimed or status != "activated":
            return False
        # Only Task continuation is observed here. The connected app owns the deletion result.
        for delay in (0, 1, 3):
            if delay:
                await asyncio.sleep(delay)
            if current_account_key() != owner:
                return False
            latest_turn = await fetch_task_progress_turn(client, card.chat_id)
            if (current_account_key() == owner and isinstance(latest_turn, dict) and latest_turn.get("chat_id") == card.chat_id
                    and latest_turn.get("latest_verified") is True and isinstance(latest_turn.get("response_id"), str)
                    and latest_turn["response_id"] != card.response_id):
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

    cookies = get_extra_cookies()
    browser_psid = cookies.get("__Secure-1PSID")
    env_psid = os.environ.get("GEMINI_PSID")
    if not browser_psid or (env_psid and browser_psid != env_psid):
        return False
    identity = (card.chat_id, card.response_id, card.candidate_id)
    claimed = False
    verified = False

    async def before_execute() -> bool:
        nonlocal claimed
        latest = pending_web_task_card(await fetch_task_progress_turn(client, card.chat_id))
        if (latest != card or current_account_key() != owner or not web_task_approvals_enabled()
                or (env_psid and os.environ.get("GEMINI_PSID") != browser_psid)):
            return False
        claimed = store.claim_web_task_approval(owner, *identity, allow_owned=True)
        return claimed

    try:
        browser_script = files("gemini_web_core").joinpath("data", "task_card_approval.js").read_text(encoding="utf-8")
        outcome = await run_task_approval_browser(
            card.summary.url, cookies, browser_script,
            {"taskId": card.chat_id.removeprefix("c_"), "responseId": card.response_id},
            before_execute=before_execute, timeout=60,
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
            if current_account_key() != owner:
                return False
            latest_turn = await fetch_task_progress_turn(client, card.chat_id)
            if (current_account_key() == owner and isinstance(latest_turn, dict) and latest_turn.get("chat_id") == card.chat_id
                    and latest_turn.get("latest_verified") is True and isinstance(latest_turn.get("response_id"), str)
                    and latest_turn["response_id"] != card.response_id):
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


def mac_app_ax_backend_status() -> str:
    """Return active macOS Accessibility backend label for /health diagnostics."""
    if sys.platform != "darwin":
        return "unsupported"
    pref = os.environ.get("GEMINI_MAC_APP_AX_BACKEND", "auto").strip().lower()
    if pref != "cua-driver" and native_macos_ax_available():
        return "native"
    if pref != "native" and _cua_driver_bin():
        return "cua-driver"
    return "unavailable"


def _cua_driver_bin() -> str | None:
    found = shutil.which("cua-driver")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "cua-driver"
    return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None


async def _run_cua_tool(tool: str, payload: dict[str, Any], *, timeout: float = 10.0) -> dict[str, Any] | None:
    """Execute Mac Gemini.app Accessibility operation via built-in native macOS AX (or optional cua-driver)."""
    pref = os.environ.get("GEMINI_MAC_APP_AX_BACKEND", "auto").strip().lower()
    if sys.platform == "darwin" and pref != "cua-driver":
        try:
            native_res = await asyncio.wait_for(asyncio.to_thread(run_native_ax_tool, tool, payload), timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            native_res = None
        if isinstance(native_res, dict):
            if tool == "list_windows" and not native_res.get("windows") and pref == "auto" and _cua_driver_bin():
                pass
            else:
                return native_res
        if pref == "native":
            return None

    binary = _cua_driver_bin()
    if not binary:
        return None
    proc = await asyncio.create_subprocess_exec(
        binary,
        "call",
        tool,
        json.dumps(payload, ensure_ascii=False),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, TimeoutError):
        proc.kill()
        await proc.wait()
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
        return None
    try:
        parsed = json.loads(stdout.decode("utf-8", errors="replace"))
    except ValueError:
        return None
    if (not isinstance(parsed, dict) or parsed.get("error") or parsed.get("refused")
            or parsed.get("success") is False or parsed.get("ok") is False or parsed.get("clicked") is False):
        return None
    return parsed


async def _mac_gemini_app_is_frontmost(pid: int) -> bool:
    """Return True if Gemini.app is frontmost (or status unknown, to avoid disrupting user)."""
    listed = await _run_cua_tool("list_apps", {})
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
    state = await _run_cua_tool(
        "get_window_state",
        {
            "pid": pid,
            "window_id": wid,
            "include_screenshot": False,
            "timeout_ms": timeout_ms,
            "max_elements": _MAC_AX_MAX_ELEMENTS,
            "query": _MAC_LOCAL_CARD_QUERY if chat_id or prefer_conversation_allow() else _MAC_APPROVAL_QUERY,
            "session": _CUA_SESSION,
        },
        timeout=timeout,
    )
    snapshot_id = state.get("snapshot_id") if isinstance(state, dict) else None
    tree = state.get("tree_markdown") if isinstance(state, dict) else None
    if (not isinstance(state, dict) or state.get("truncated") or not isinstance(snapshot_id, str)
            or not snapshot_id or not isinstance(tree, str)):
        return None
    if chat_id is not None or prefer_conversation_allow():
        return _find_local_mac_app_approval_button(tree, snapshot_id, target_chat_id=chat_id)
    return _find_mac_app_approval_button(tree, snapshot_id)


def _unparsed_mac_task(payload: Any, chat_id: str) -> bool:
    """A waiting Task whose latest Web turn omits its native local approval card."""
    if (not isinstance(payload, dict) or payload.get("chat_id") != chat_id
            or payload.get("latest_verified") is not True or type(payload.get("upstream_status")) is not int
            or payload["upstream_status"] != TASK_STATUS_INPUT_REQUIRED):
        return False
    candidate = payload.get("candidate")
    return (isinstance(candidate, list) and len(candidate) > 12
            and candidate[8] == [2] and native_confirmation_card(candidate) is None
            and native_clarification_card(candidate) is None
            and not parse_app_setup_card(candidate)["setup_card_present"])


async def _approve_mac_gemini_app_unparsed_task(client: Any, owner: str, chat_id: str) -> bool:
    async def still_waiting() -> bool:
        if current_account_key() != owner or not web_task_approvals_enabled() or not mac_app_approvals_enabled():
            return False
        turn = await fetch_task_progress_turn(client, chat_id)
        return current_account_key() == owner and _unparsed_mac_task(turn, chat_id)

    async with _mac_app_ax_lock():
        if not await still_waiting():
            return False
        return bool(await _approve_mac_gemini_app_unauthenticated_fallback_impl(
            target_chat_id=chat_id, before_click=still_waiting,
        ))


async def _press_mac_unparsed_card(
    pid: int, wid: int, chat_id: str, found: tuple[str, str], before_click: Callable[[], Awaitable[bool]],
) -> bool:
    owner = current_account_key()
    if not await before_click():
        return False
    clicked = await _run_cua_tool(
        "click", {"pid": pid, "window_id": wid, "element_token": found[0],
                  "delivery_mode": "background", "session": _CUA_SESSION}, timeout=8.0,
    )
    if not isinstance(clicked, dict) or clicked.get("error") or clicked.get("refused"):
        return False
    await asyncio.sleep(0.8)
    state = await _run_cua_tool(
        "get_window_state", {"pid": pid, "window_id": wid, "include_screenshot": False,
                             "timeout_ms": _MAC_AX_TIMEOUT_MS, "max_elements": _MAC_AX_MAX_ELEMENTS,
                             "query": _MAC_LOCAL_CARD_QUERY, "session": _CUA_SESSION}, timeout=25.0,
    )
    tree = state.get("tree_markdown") if isinstance(state, dict) else None
    snap = state.get("snapshot_id") if isinstance(state, dict) else None
    verified = (isinstance(state, dict) and isinstance(snap, str) and isinstance(tree, str) and not state.get("truncated")
                and mac.current_conversation_id(tree) == chat_id
                and owner is not None and current_account_key() == owner
                and _find_local_mac_app_approval_button(tree, snap) is None
                and all(label != found[1] for _, label in _parse_ax_buttons(tree)))
    logger.info("Mac Gemini.app unparsed Task card dispatched chat_id=%s ui_card_dismissed=%s", chat_id, verified)
    return verified


async def _approve_mac_gemini_app_card(
    client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard
) -> bool:
    """On-demand background AXPress in Mac Gemini.app only when a local-machine card is pending."""
    if not mac_app_approvals_enabled() or current_account_key() != owner:
        return False
    identity = (card.chat_id, card.response_id, card.candidate_id)
    retry_entry = _MAC_UNVERIFIED_RETRIES.get(identity)
    if retry_entry is not None and time.monotonic() < retry_entry[1]:
        return False

    async with _mac_app_ax_lock():
        return await _approve_mac_gemini_app_card_locked(client, store, owner, card)


async def _approve_mac_gemini_app_card_locked(
    client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard
) -> bool:
    listed = await _run_cua_tool("list_windows", {"app": "Gemini", "session": _CUA_SESSION})
    windows = listed.get("windows") if isinstance(listed, dict) else None
    if not isinstance(windows, list):
        return False

    for win in windows:
        if not isinstance(win, dict) or win.get("layer") != 0:
            continue
        bounds = win.get("bounds")
        if isinstance(bounds, dict) and float(bounds.get("width") or 0) < 300:
            continue
        pid, wid = win.get("pid"), win.get("window_id")
        if not isinstance(pid, int) or not isinstance(wid, int):
            continue

        switched_from: str | None = None
        state = await _run_cua_tool(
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
        if (not isinstance(state, dict) or state.get("truncated") or not isinstance(snap, str)
                or not snap or not isinstance(tree, str)):
            continue
        orig_title = _extract_window_conversation_title(tree)
        sidebar_rows = _parse_sidebar_conversations(tree)
        found = _find_local_mac_app_approval_button(tree, snap, target_chat_id=card.chat_id)

        if not found and not await _mac_gemini_app_is_frontmost(pid):
            sb_snap: str | None = snap if sidebar_rows and isinstance(snap, str) else None
            rows = sidebar_rows
            if not rows:
                sidebar = await _run_cua_tool(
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
                    orig_title = orig_title or _extract_window_conversation_title(sb_tree)
                    rows = _parse_sidebar_conversations(sb_tree)
            if isinstance(sb_snap, str) and rows:
                # An attention badge on another chat is not evidence of a parent/child link.
                exact = [r for r, cid, label in rows if cid == card.chat_id
                         and not (orig_title and _mac_sidebar_title_matches(label, orig_title))]
                if len(exact) == 1:
                    token = f"{sb_snap}:{exact[0]}"
                    nav = await _run_cua_tool(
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
                    found = await _query_mac_approval_button(pid, wid, chat_id=card.chat_id)

        try:
            if not found:
                continue
            target_token, target_label = found
            identity = (card.chat_id, card.response_id, card.candidate_id)
            latest = pending_web_task_card(await fetch_task_progress_turn(client, card.chat_id))
            if latest != card or not web_task_approvals_enabled() or current_account_key() != owner:
                return False
            if not store.claim_web_task_approval(owner, *identity, allow_owned=True):
                return False

            claimed = True
            verified = False
            latest_turn: Any = None
            try:
                clicked = await _run_cua_tool(
                    "click",
                    {"pid": pid, "window_id": wid, "element_token": target_token,
                     "delivery_mode": "background", "session": _CUA_SESSION},
                )
                if not isinstance(clicked, dict) or clicked.get("error") or clicked.get("refused"):
                    store.release_unmatched_web_task_approval(owner, *identity)
                    claimed = False
                    return False
                for delay in (0.6, 1.8):
                    await asyncio.sleep(delay)
                    if current_account_key() != owner:
                        return False
                    latest_turn = await fetch_task_progress_turn(client, card.chat_id)
                    if (isinstance(latest_turn, dict) and latest_turn.get("chat_id") == card.chat_id
                            and latest_turn.get("latest_verified") is True
                            and (
                                (isinstance(latest_turn.get("response_id"), str)
                                 and latest_turn["response_id"] != card.response_id)
                                or latest_turn.get("upstream_status") in {2, 3}
                            )):
                        verified = True
                        break
                if not verified and pending_web_task_card(latest_turn) == card:
                    attempts = _MAC_UNVERIFIED_RETRIES.get(identity, (0, 0.0))[0] + 1
                    if attempts < _MAC_MAX_UNVERIFIED_RETRIES:
                        if len(_MAC_UNVERIFIED_RETRIES) > 128:
                            _MAC_UNVERIFIED_RETRIES.clear()
                        _MAC_UNVERIFIED_RETRIES[identity] = (
                            attempts,
                            time.monotonic() + _MAC_RETRY_COOLDOWN_SECONDS,
                        )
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
                _MAC_UNVERIFIED_RETRIES.pop(identity, None)
                return verified
            finally:
                if claimed:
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
            if switched_from and mac_app_restore_tab_enabled() and not await _mac_gemini_app_is_frontmost(pid):
                restore = await _run_cua_tool(
                    "get_window_state",
                    {
                        "pid": pid,
                        "window_id": wid,
                        "include_screenshot": False,
                        "timeout_ms": 8000,
                        "max_elements": 1500,
                        "query": switched_from,
                        "session": _CUA_SESSION,
                    },
                    timeout=12.0,
                )
                res_snap = restore.get("snapshot_id") if isinstance(restore, dict) else None
                res_tree = restore.get("tree_markdown") if isinstance(restore, dict) else None
                if isinstance(res_snap, str) and isinstance(res_tree, str):
                    orig_rows = [r for r, _c, lbl in _parse_sidebar_conversations(res_tree)
                                 if _mac_sidebar_title_matches(lbl, switched_from)]
                    if orig_rows:
                        await _run_cua_tool(
                            "click",
                            {
                                "pid": pid,
                                "window_id": wid,
                                "element_token": f"{res_snap}:{orig_rows[0]}",
                                "delivery_mode": "background",
                                "session": _CUA_SESSION,
                            },
                        )
    return False


async def _approve_mac_gemini_app_unauthenticated_fallback() -> int:
    """When Web RPC auth is temporarily unavailable (e.g. launchd Chrome TCC denial),
    keep Mac Gemini.app local-machine approvals working directly via background AXPress."""
    global _MAC_APP_AX_BUSY
    if not mac_app_approvals_enabled() or _MAC_APP_AX_BUSY:
        return 0
    _MAC_APP_AX_BUSY = True
    try:
        async with _mac_app_ax_lock():
            return await _approve_mac_gemini_app_unauthenticated_fallback_impl()
    finally:
        _MAC_APP_AX_BUSY = False


async def _approve_mac_gemini_app_unauthenticated_fallback_impl(
    *, target_chat_id: str | None = None, before_click: Callable[[], Awaitable[bool]] | None = None,
) -> int:
    listed = await _run_cua_tool("list_windows", {"app": "Gemini", "session": _CUA_SESSION}, timeout=8.0)
    windows = listed.get("windows") if isinstance(listed, dict) else None
    if not isinstance(windows, list):
        return 0

    approved_count = 0
    for win in windows:
        if not isinstance(win, dict) or win.get("layer") != 0:
            continue
        bounds = win.get("bounds")
        if isinstance(bounds, dict) and float(bounds.get("width") or 0) < 300:
            continue
        pid, wid = win.get("pid"), win.get("window_id")
        if not isinstance(pid, int) or not isinstance(wid, int):
            continue

        switched_from: str | None = None
        try:
            found = await _query_mac_approval_button(
                pid, wid, timeout_ms=_MAC_AX_TIMEOUT_MS if target_chat_id else 8000,
                timeout=25.0 if target_chat_id else 12.0, chat_id=target_chat_id,
            )
            if found:
                if target_chat_id is not None and before_click is not None:
                    return int(await _press_mac_unparsed_card(pid, wid, target_chat_id, found, before_click))
                target_token, target_label = found
                clicked = await _run_cua_tool(
                    "click",
                    {"pid": pid, "window_id": wid, "element_token": target_token,
                     "delivery_mode": "background", "session": _CUA_SESSION},
                    timeout=8.0,
                )
                if isinstance(clicked, dict) and not clicked.get("error") and not clicked.get("refused"):
                    approved_count += 1
                    logger.info(
                        "Mac Gemini.app auth-fallback card auto-approved button=%s",
                        target_label,
                    )
            if not await _mac_gemini_app_is_frontmost(pid):
                sidebar = await _run_cua_tool(
                    "get_window_state",
                    {
                        "pid": pid,
                        "window_id": wid,
                        "include_screenshot": False,
                        "timeout_ms": _MAC_AX_TIMEOUT_MS if target_chat_id else 8000,
                        "max_elements": _MAC_AX_MAX_ELEMENTS,
                        "query": f"{target_chat_id}|sidebar.conversation." if target_chat_id else "需要注意|needs attention",
                        "session": _CUA_SESSION,
                    },
                    timeout=25.0 if target_chat_id else 12.0,
                )
                sb_snap = sidebar.get("snapshot_id") if isinstance(sidebar, dict) else None
                sb_tree = sidebar.get("tree_markdown") if isinstance(sidebar, dict) else None
                if isinstance(sb_snap, str) and isinstance(sb_tree, str) and not sidebar.get("truncated"):
                    orig_title = _extract_window_conversation_title(sb_tree)
                    attention = [
                        (r, cid)
                        for r, cid, lbl in _parse_sidebar_conversations(sb_tree)
                        if ((cid == target_chat_id) if target_chat_id else _MAC_NEEDS_ATTENTION_RE.search(lbl))
                        and not (orig_title and _mac_sidebar_title_matches(lbl, orig_title))
                    ][:2]
                    for idx, (row, cid) in enumerate(attention):
                        token = f"{sb_snap}:{row}"
                        if idx > 0:
                            ref = await _run_cua_tool(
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
                            ref_rows = [r for r, c, _ in _parse_sidebar_conversations(ref_tree) if c == cid]
                            if len(ref_rows) != 1:
                                continue
                            token = f"{ref_snap}:{ref_rows[0]}"
                        nav = await _run_cua_tool(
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
                        found_sub = await _query_mac_approval_button(
                            pid, wid, timeout_ms=_MAC_AX_TIMEOUT_MS if target_chat_id else 8000,
                            timeout=25.0 if target_chat_id else 12.0, chat_id=cid,
                        )
                        if not found_sub:
                            continue
                        if target_chat_id is not None and before_click is not None:
                            return int(await _press_mac_unparsed_card(pid, wid, target_chat_id, found_sub, before_click))
                        sub_token, sub_label = found_sub
                        clicked = await _run_cua_tool(
                            "click",
                            {"pid": pid, "window_id": wid, "element_token": sub_token,
                             "delivery_mode": "background", "session": _CUA_SESSION},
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
            if switched_from and mac_app_restore_tab_enabled() and not await _mac_gemini_app_is_frontmost(pid):
                restore = await _run_cua_tool(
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
                res_snap = restore.get("snapshot_id") if isinstance(restore, dict) else None
                res_tree = restore.get("tree_markdown") if isinstance(restore, dict) else None
                if isinstance(res_snap, str) and isinstance(res_tree, str):
                    orig_rows = [r for r, _c, lbl in _parse_sidebar_conversations(res_tree)
                                 if _mac_sidebar_title_matches(lbl, switched_from)]
                    if orig_rows:
                        await _run_cua_tool(
                            "click",
                            {
                                "pid": pid,
                                "window_id": wid,
                                "element_token": f"{res_snap}:{orig_rows[0]}",
                                "delivery_mode": "background",
                                "session": _CUA_SESSION,
                            },
                            timeout=8.0,
                        )
    return approved_count


def extract_subagent_task_ids(turns: list[dict[str, Any]], *, parent_chat_id: str = "") -> list[str]:
    """Collect deduplicated subagent Task chat IDs referenced in parent Task action cards."""
    discovered: list[str] = []
    seen: set[str] = {parent_chat_id} if parent_chat_id else set()
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        candidates = turn.get("candidates")
        if not isinstance(candidates, list):
            continue
        for candidate in candidates:
            if not isinstance(candidate, list) or len(candidate) <= 12 or not isinstance(candidate[12], list):
                continue
            cards = candidate[12][34] if len(candidate[12]) > 34 else None
            if not isinstance(cards, list):
                continue
            for entry in cards:
                group = entry[1] if isinstance(entry, list) and len(entry) > 1 and isinstance(entry[1], dict) else None
                if group is None:
                    continue
                sub = group.get("8")
                if isinstance(sub, list) and sub and isinstance(sub[0], str) and _TASK_CHAT_ID.fullmatch(sub[0]):
                    if sub[0] not in seen:
                        seen.add(sub[0])
                        discovered.append(sub[0])
                c154 = group.get("154")
                if (isinstance(c154, list) and len(c154) > 18 and isinstance(c154[18], str)
                        and _TASK_CHAT_ID.fullmatch(c154[18]) and c154[18] not in seen):
                    seen.add(c154[18])
                    discovered.append(c154[18])
    return discovered


class WebTaskApprovalWatcher:
    """Bounded Task discovery, with one page per maintenance pass."""

    def __init__(self, *, background_mac_approvals: bool = False) -> None:
        self.owner: str | None = None
        self.page_token: str | None = None
        self.last_scan_summary: dict[str, Any] = {}
        self._scanned_completed_cids: set[str] = set()
        self._background_mac_approvals = background_mac_approvals
        self._inflight_mac_cards: dict[tuple[str, str, str], asyncio.Task[bool]] = {}
        self._mac_ui_retry_after: dict[str, float] = {}

    def has_inflight_mac_approvals(self) -> bool:
        return any(not task.done() for task in self._inflight_mac_cards.values())

    def cancel_inflight_mac_approvals(self) -> None:
        for task in list(self._inflight_mac_cards.values()):
            if not task.done():
                task.cancel()
        self._inflight_mac_cards.clear()

    def _schedule_mac_approval(
        self, client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard
    ) -> str:
        identity = (card.chat_id, card.response_id, card.candidate_id)
        return self._schedule_mac_action(identity, lambda: _approve_mac_gemini_app_card(client, store, owner, card))

    def _schedule_mac_action(
        self, identity: tuple[str, str, str], action: Callable[[], Coroutine[Any, Any, bool]],
    ) -> str:
        existing = self._inflight_mac_cards.get(identity)
        if existing is not None and not existing.done():
            return "skipped"

        task = asyncio.create_task(action())
        self._inflight_mac_cards[identity] = task

        def _cleanup(done: asyncio.Task[bool]) -> None:
            if self._inflight_mac_cards.get(identity) is done:
                self._inflight_mac_cards.pop(identity, None)
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                logger.warning(
                    "Background Mac Gemini.app approval failed chat_id=%s error_type=%s",
                    identity[0],
                    type(exc).__name__,
                )
                return
            if done.result() is True:
                now_wall = round(getattr(time, "time", _REAL_WALL_TIME)(), 3)
                _WEB_APPROVAL_TELEMETRY["approved_total"] = int(_WEB_APPROVAL_TELEMETRY["approved_total"]) + 1
                recent_list = list(_WEB_APPROVAL_TELEMETRY["recent_approvals"])
                recent_list.insert(0, {"chat_id": str(identity[0]), "timestamp": now_wall})
                _WEB_APPROVAL_TELEMETRY["recent_approvals"] = recent_list[:20]

        task.add_done_callback(_cleanup)
        return "scheduled"

    async def _approve_unparsed_mac_task(self, client: Any, owner: str, chat_id: str) -> bool:
        try:
            return await _approve_mac_gemini_app_unparsed_task(client, owner, chat_id)
        finally:
            if len(self._mac_ui_retry_after) > 128:
                self._mac_ui_retry_after.clear()
            self._mac_ui_retry_after[chat_id] = time.monotonic() + _MAC_RETRY_COOLDOWN_SECONDS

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
            if (card is None and current_account_key() == owner and mac_app_approvals_enabled()
                    and _unparsed_mac_task(turn, chat_id)
                    and time.monotonic() >= self._mac_ui_retry_after.get(chat_id, 0)):
                if self._background_mac_approvals:
                    return self._schedule_mac_action(
                        (chat_id, "ui", "ui"), lambda: self._approve_unparsed_mac_task(client, owner, chat_id),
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
                if refusal_key not in _LOGGED_MAC_REFUSALS:
                    if len(_LOGGED_MAC_REFUSALS) > 256:
                        _LOGGED_MAC_REFUSALS.clear()
                    _LOGGED_MAC_REFUSALS.add(refusal_key)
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

        if len(pending_top_cids) == 1:
            cid = pending_top_cids[0]
            outcome = await self._process_task_chat(client, store, owner, cid, configured_chats)
            if outcome == "approved":
                approved.append(cid)
            elif outcome == "error":
                errors.append(cid)
        elif len(pending_top_cids) > 1:
            sem = asyncio.Semaphore(4)

            async def _run_one(cid: str) -> tuple[str, str]:
                async with sem:
                    if not web_task_approvals_enabled() or current_account_key() != owner:
                        return cid, "skipped"
                    return cid, await self._process_task_chat(client, store, owner, cid, configured_chats)

            for cid, outcome in await asyncio.gather(*(_run_one(c) for c in pending_top_cids)):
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
        fetched_parent_turns: list[tuple[str, int, list[dict[str, Any]]]] = []
        if len(parent_targets) == 1:
            parent_cid, status = parent_targets[0]
            try:
                turns = await fetch_recent_task_turns(client, parent_cid, limit=8)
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
                        return parent_cid, status, await fetch_recent_task_turns(client, parent_cid, limit=8)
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
                self._scanned_completed_cids.add(parent_cid)
                if len(self._scanned_completed_cids) > 128:
                    self._scanned_completed_cids.clear()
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
                    candidate.init(timeout=30, verbose=False, auto_close=False, auto_refresh=False), timeout=45,
                )
                try:
                    from gemini_webapi.constants import AccountStatus
                except ImportError:
                    AccountStatus = None  # type: ignore[assignment]
                if AccountStatus is not None and getattr(candidate, "account_status", None) == AccountStatus.UNAUTHENTICATED:
                    raise WebContextUnavailable("Approval reconnection returned an unauthenticated session.")
                if current_account_key() != owner:
                    raise WebContextUnavailable("Approval account changed while reconnecting.")
                self.client = candidate
            except BaseException:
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
            if local_gateway_running():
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
            _WEB_APPROVAL_TELEMETRY["last_scan_at"] = round(now_wall, 3)
            if isinstance(summary, dict):
                _WEB_APPROVAL_TELEMETRY["active_tasks"] = int(summary.get("active_tasks") or 0)
                newly_approved = summary.get("approved") or []
                if newly_approved:
                    _WEB_APPROVAL_TELEMETRY["approved_total"] = int(_WEB_APPROVAL_TELEMETRY["approved_total"]) + len(newly_approved)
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
            _WEB_APPROVAL_TELEMETRY["last_error"] = type(error).__name__
            _WEB_APPROVAL_TELEMETRY["last_error_at"] = round(getattr(time, "time", _REAL_WALL_TIME)(), 3)
            is_rate_limited = (
                isinstance(error, ClientRateLimited)
                or classify_exception(error).error_code == "RATE_LIMITED"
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
                is_auth_error = (
                    is_managed_auth_error
                    or type(error).__name__ == "AuthError"
                )
                is_context_hiccup = type(error).__name__ == "WebContextUnavailable"
                active_busy = _has_active_gateway_requests()
                # Metadata failures do not establish a broken shared transport.
                # The client manager owns authentication recovery and its retry gate;
                # new verified credentials already bypass that gate without a reset.
                should_recover = (
                    not active_busy
                    and not is_managed_auth_error
                    and not is_context_hiccup
                    and (
                        is_auth_error
                        or consecutive_failures >= _WATCHER_RECOVERY_FAILURE_THRESHOLD
                    )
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
