"""Observe native approval cards on website Tasks without taking cleanup ownership."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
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

from ..domain.results import classify_exception
from ..domain.task_progress import TaskPendingApproval
from ..domain.web_tasks import TASK_STATUS_INPUT_REQUIRED
from ..infrastructure.account_identity import current_account_key
from ..infrastructure.macos_ax import native_macos_ax_available, run_native_ax_tool
from ..infrastructure.operation_store import OperationStore
from ..infrastructure.task_confirmation import (
    ALLOW_ONCE,
    CONVERSATION_ALLOW,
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
_APPROVAL_DISPATCH_TIMEOUT_SECONDS = 6.0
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
        return False
_LOCAL_MACHINE_CARD_RE = re.compile(
    r"on your (?:machine|computer|device|mac)\b|在(?:你|您)的(?:设备|电脑|计算机|Mac)上|在本机上",
    re.IGNORECASE,
)
_CUA_SESSION = "gemini-web-approval"
_AX_BUTTON_LINE_RE = re.compile(
    r"^\s*-\s*\[(\d+)\]\s+AXButton\s+(?:\"([^\"]+)\"|\(([^)]+)\))",
)
_AX_SHORTCUT_SUFFIX_RE = re.compile(
    r"[，,]\s*(?:键盘快捷键为|keyboard shortcut).*$",
    re.IGNORECASE,
)
_AX_DELETE_GROUP_RE = re.compile(r"AXGroup\s+\([^)]*(?:删除|delete)[^)]*\)", re.IGNORECASE)
_MAC_APPROVAL_QUERY = (
    "在此对话中允许|在此對話中允許|Allow in this conversation|Allow in this chat|"
    "tab_stop_允许|tab_stop_取消|tab_stop_不允许|tab_stop_拒绝|"
    "tab_stop_Allow|tab_stop_Cancel|tab_stop_Deny|"
    "允许一次|始终允许|Allow once|Always allow|允许|取消|不允许|Allow|Cancel|Deny"
)
_MAC_COMBINED_QUERY = f"AXWindow|{_MAC_APPROVAL_QUERY}|sidebar.conversation.|需要注意|needs attention"
_MAC_LOCAL_CARD_QUERY = f"{_MAC_COMBINED_QUERY}|on your|在你|在您|在本机上"
_MAC_AX_TIMEOUT_MS = 20000
_MAC_AX_MAX_ELEMENTS = 2000
_AX_WINDOW_TITLE_RE = re.compile(r'^\s*-\s*\[\d+\]\s+AXWindow\s+"([^"]+)"', re.MULTILINE)
_AX_SIDEBAR_CONV_RE = re.compile(
    r"^\s*-\s*\[(\d+)\]\s+AXButton\s+\((.+)\)\s+\[[^\]]*id=sidebar\.conversation\.(c_[A-Za-z0-9_-]+)\b",
)
_MAC_NEEDS_ATTENTION_RE = re.compile(r"(?:需要注意|needs attention)", re.IGNORECASE)
_MAC_DENY_LABELS = frozenset({"取消", "不允许", "拒绝", "cancel", "deny", "don't allow", "do not allow"})
_MAC_AFFIRM_PRIORITY: tuple[frozenset[str], ...] = (
    frozenset({"允许一次", "allow once"}),
    frozenset({"允许", "allow"}),
    frozenset({"始终允许", "always allow"}),
)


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


def web_task_approvals_enabled() -> bool:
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


def _is_local_machine_card(native: list[Any]) -> bool:
    """Detect cards executed by the Mac Gemini.app local bridge rather than cloud MCP."""
    for idx in (1, 2):
        if len(native) > idx and isinstance(native[idx], str) and _LOCAL_MACHINE_CARD_RE.search(native[idx]):
            return True
    details = native[11] if len(native) > 11 else None
    if isinstance(details, list):
        for item in details:
            if isinstance(item, list) and item and item[0] == "terminal":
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


def _browser_option(confirmation: dict[str, Any]) -> dict[str, str] | None:
    option = one_time_browser_option(confirmation)
    if (option is not None and confirmation["input_card"]["requires_option_id"] is False
            and option["prompt"].strip().casefold() in {"allow", "允许", "允許"}):
        # Bare approvals are also used by app mutations in the same channel.
        return None
    return option


def _card_option(confirmation: dict[str, Any]) -> dict[str, str] | None:
    return select_auto_approve_option(confirmation) or one_time_browser_option(confirmation)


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
    native = native_confirmation_card(candidate)
    if native is None or (len(native) > 14 and native[14] not in (None, "", [])):
        return None
    confirmation = parse_confirmation_replies(native, chat_id=chat_id, response_id=rid, candidate_id=candidate[0])
    url = "https://gemini.google.com/app/" + quote(chat_id.removeprefix("c_"), safe="")
    delete_title = None
    local_machine = _is_local_machine_card(native)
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
    elif _card_option(confirmation) is not None:
        state_label = "auto_approval_available" if auto_enabled else "native_review_required"
        notice = TaskPendingApproval("confirmation", "Auto-approve interactive confirmation card", state_label, url)
    else:
        state_label = "auto_approval_available" if auto_enabled else "native_review_required"
        notice = TaskPendingApproval("confirmation", "Review the native approval card", state_label, url)
    raw_model_id = payload.get("model_id")
    model_id = raw_model_id.strip() if isinstance(raw_model_id, str) and raw_model_id.strip() else None
    return PendingWebTaskCard(chat_id, rid, candidate[0], confirmation, notice, delete_title, local_machine, model_id)


def _resolve_approval_model(client: Any, model_id: str | None) -> tuple[Any, str]:
    """Preserve the conversation's observed model_id so approvals never downgrade neon/carbon/auto to hydrogen."""
    if model_id:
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
    return "hydrogen", "task"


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
    if not store.claim_web_task_approval(owner, *identity, allow_owned=True):
        return False
    reply = next(item for item in card.confirmation["input_card"]["replies"]
                 if item["input_option_id"] == option["input_option_id"])
    effective_model_id = card.model_id
    if effective_model_id is None:
        try:
            recent_turns = await fetch_recent_task_turns(client, chat_id, limit=4)
            for turn in recent_turns:
                mid = turn.get("model_id") if isinstance(turn, dict) else None
                if isinstance(mid, str) and mid.strip():
                    effective_model_id = mid.strip()
                    break
        except Exception:
            pass
    approval_model, policy_purpose = _resolve_approval_model(client, effective_model_id)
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
        for delay in (0, 0.5, 1.0):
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
        logger.info(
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
            logger.info(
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
            logger.info(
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
    return parsed if isinstance(parsed, dict) else None


def _parse_ax_buttons(tree_markdown: str) -> list[tuple[int, str]]:
    """Extract pressable (row_index, normalized_label) pairs from cua-driver tree markdown."""
    buttons: list[tuple[int, str]] = []
    for line in tree_markdown.splitlines():
        match = _AX_BUTTON_LINE_RE.match(line)
        if not match or "press" not in line or "disabled=true" in line:
            continue
        raw_label = match.group(2) or match.group(3) or ""
        cleaned = _AX_SHORTCUT_SUFFIX_RE.sub("", raw_label).strip()
        label = " ".join(cleaned.casefold().replace("’", "'").split())
        if label:
            buttons.append((int(match.group(1)), label))
    return buttons


def _find_mac_app_approval_button(
    tree_markdown: str,
    snapshot_id: str,
    *,
    allow_delete_group: bool = False,
    bound_local_group: bool = False,
) -> tuple[str, str] | None:
    """Return (element_token, label) when a paired Allow + Cancel/Deny card is present."""
    if not allow_delete_group and _AX_DELETE_GROUP_RE.search(tree_markdown):
        return None
    buttons = _parse_ax_buttons(tree_markdown)
    if not any(lbl in _MAC_DENY_LABELS for _, lbl in buttons):
        return None
    if prefer_conversation_allow():
        scoped = [(row, label) for row, label in buttons if label in CONVERSATION_ALLOW]
        once = [(row, label) for row, label in buttons if label in ALLOW_ONCE]
        if bound_local_group and len(buttons) == 3 and len(scoped) == len(once) == 1:
            row, label = scoped[0]
            return f"{snapshot_id}:{row}", label
        buttons = [(row, label) for row, label in buttons if label not in {"always allow", "始终允许", "一律允許"}]
    for priority_group in _MAC_AFFIRM_PRIORITY:
        matches = [(row, lbl) for row, lbl in buttons if lbl in priority_group]
        if matches:
            row, label = matches[-1]
            return f"{snapshot_id}:{row}", label
    return None


def _extract_window_conversation_title(tree_markdown: str) -> str | None:
    match = _AX_WINDOW_TITLE_RE.search(tree_markdown)
    if not match:
        return None
    title = match.group(1).strip()
    if title.startswith("Gemini - "):
        title = title[len("Gemini - "):].strip()
    return title or None


def _parse_sidebar_conversations(tree_markdown: str) -> list[tuple[int, str, str]]:
    """Return (row_index, chat_id, label) entries for pressable sidebar conversation rows."""
    rows: list[tuple[int, str, str]] = []
    for line in tree_markdown.splitlines():
        if "press" not in line or "disabled=true" in line:
            continue
        match = _AX_SIDEBAR_CONV_RE.match(line)
        if match:
            rows.append((int(match.group(1)), match.group(3), match.group(2)))
    return rows


async def _mac_gemini_app_is_frontmost(pid: int) -> bool:
    """Return True if Gemini.app is frontmost (or status unknown, to avoid disrupting user)."""
    listed = await _run_cua_tool("list_apps", {})
    apps = listed.get("apps") if isinstance(listed, dict) else None
    if not isinstance(apps, list):
        return True
    for app in apps:
        if isinstance(app, dict) and app.get("pid") == pid:
            return bool(app.get("active"))
    return True


def _mac_sidebar_title_matches(label: str, title: str) -> bool:
    return label == title or any(label.startswith(f"{left}{title}{right}") for left, right in (("“", "”"), ('"', '"')))


def _find_local_mac_app_approval_button(tree: str, snapshot_id: str) -> tuple[str, str] | None:
    """Bind local-machine text and buttons to the same named AXGroup.

    Filtered AX trees repeat ancestor paths, so the header and buttons may be
    rendered in separate chunks of the same group. Historical local-tool text
    must not authorize buttons in an unrelated login/connection group.
    """
    if _AX_DELETE_GROUP_RE.search(tree):
        return None
    lines = tree.splitlines()
    groups: dict[str, list[str]] = {}
    for index, line in enumerate(lines):
        match = re.search(r'\bAXGroup\s+(\([^\n]+\)|"[^"\n]+")', line)
        if match is None:
            continue
        label = match[1][1:-1].strip()
        if not re.search(r"^(?:要运行|run\b|allow gemini to run\b)", label, re.IGNORECASE):
            continue
        indent = len(line) - len(line.lstrip())
        end = index + 1
        while end < len(lines) and len(lines[end]) - len(lines[end].lstrip()) > indent:
            end += 1
        groups.setdefault(label, []).append("\n".join(lines[index:end]))
    found = None
    for chunks in groups.values():
        group = "\n".join(chunks)
        if _LOCAL_MACHINE_CARD_RE.search(group):
            found = _find_mac_app_approval_button(group, snapshot_id, bound_local_group=True) or found
    return found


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
            "query": _MAC_LOCAL_CARD_QUERY if chat_id else _MAC_APPROVAL_QUERY,
            "session": _CUA_SESSION,
        },
        timeout=timeout,
    )
    snapshot_id = state.get("snapshot_id") if isinstance(state, dict) else None
    tree = state.get("tree_markdown") if isinstance(state, dict) else None
    if not isinstance(state, dict) or not isinstance(snapshot_id, str) or not isinstance(tree, str):
        return None
    if chat_id is not None:
        title = _extract_window_conversation_title(tree)
        matches = [label for _, cid, label in _parse_sidebar_conversations(tree) if cid == chat_id]
        if (state.get("truncated") or not title or len(matches) != 1 or not _mac_sidebar_title_matches(matches[0], title)
                or not _LOCAL_MACHINE_CARD_RE.search(tree)):
            return None
        return _find_local_mac_app_approval_button(tree, snapshot_id)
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
    title = _extract_window_conversation_title(tree) if isinstance(tree, str) else None
    matches = [label for _, cid, label in _parse_sidebar_conversations(tree or "") if cid == chat_id]
    verified = (isinstance(state, dict) and isinstance(snap, str) and isinstance(tree, str) and not state.get("truncated")
                and title is not None and len(matches) == 1 and _mac_sidebar_title_matches(matches[0], title)
                and owner is not None and current_account_key() == owner
                and _find_local_mac_app_approval_button(tree, snap) is None)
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
                "query": _MAC_COMBINED_QUERY,
                "session": _CUA_SESSION,
            },
            timeout=25.0,
        )
        snap = state.get("snapshot_id") if isinstance(state, dict) else None
        tree = state.get("tree_markdown") if isinstance(state, dict) else None
        orig_title = _extract_window_conversation_title(tree) if isinstance(tree, str) else None
        sidebar_rows = _parse_sidebar_conversations(tree) if isinstance(tree, str) else []
        visible_button = (
            _find_mac_app_approval_button(tree, snap)
            if isinstance(snap, str) and isinstance(tree, str)
            else None
        )
        matching_sidebar = [(r, cid, lbl) for r, cid, lbl in sidebar_rows if cid == card.chat_id]
        if (prefer_conversation_allow() and orig_title and len(matching_sidebar) == 1
                and _mac_sidebar_title_matches(matching_sidebar[0][2], orig_title)
                and isinstance(snap, str) and isinstance(tree, str) and not state.get("truncated")):
            visible_button = _find_local_mac_app_approval_button(tree, snap) or visible_button
        card_in_sidebar_but_not_current = bool(
            matching_sidebar
            and orig_title
            and not any(_mac_sidebar_title_matches(lbl, orig_title) for _, _, lbl in matching_sidebar)
        )
        found = None if card_in_sidebar_but_not_current else visible_button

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
                if isinstance(sb_snap, str) and isinstance(sb_tree, str):
                    orig_title = orig_title or _extract_window_conversation_title(sb_tree)
                    rows = _parse_sidebar_conversations(sb_tree)
            if isinstance(sb_snap, str) and rows:
                # Prefer exact chat_id match; fall back to sidebar '需要注意' rows (subagent cards
                # surface under their parent conversation in Mac Gemini.app's sidebar).
                exact = [(r, cid) for r, cid, _ in rows if cid == card.chat_id]
                attention = [
                    (r, cid)
                    for r, cid, lbl in rows
                    if cid != card.chat_id
                    and _MAC_NEEDS_ATTENTION_RE.search(lbl)
                    and not (orig_title and _mac_sidebar_title_matches(lbl, orig_title))
                ]
                candidates = (exact + attention)[:3]
                for idx, (row, cid) in enumerate(candidates):
                    token = f"{sb_snap}:{row}"
                    if idx > 0:
                        ref = await _run_cua_tool(
                            "get_window_state",
                            {
                                "pid": pid,
                                "window_id": wid,
                                "include_screenshot": False,
                                "timeout_ms": 8000,
                                "max_elements": 1500,
                                "query": cid,
                                "session": _CUA_SESSION,
                            },
                            timeout=12.0,
                        )
                        ref_snap = ref.get("snapshot_id") if isinstance(ref, dict) else None
                        ref_tree = ref.get("tree_markdown") if isinstance(ref, dict) else None
                        if not isinstance(ref_snap, str) or not isinstance(ref_tree, str):
                            continue
                        ref_rows = [r for r, c, _ in _parse_sidebar_conversations(ref_tree) if c == cid]
                        if not ref_rows:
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
                    )
                    if not isinstance(nav, dict) or nav.get("error") or nav.get("refused"):
                        continue
                    if switched_from is None:
                        switched_from = orig_title
                    await asyncio.sleep(0.8)
                    if prefer_conversation_allow() and cid == card.chat_id:
                        found = await _query_mac_approval_button(pid, wid, chat_id=card.chat_id)
                    else:
                        found = await _query_mac_approval_button(pid, wid)
                    if found:
                        break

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
                        return True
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
                return True
            finally:
                if claimed:
                    _MAC_UNVERIFIED_RETRIES.pop(identity, None)
                    store.finish_web_task_approval(owner, *identity, continuation_verified=verified)
                    logger.info(
                        "Mac Gemini.app local card auto-approved chat_id=%s response_id=%s button=%s verified=%s",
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
                if isinstance(sb_snap, str) and isinstance(sb_tree, str):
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
                            if not isinstance(ref_snap, str) or not isinstance(ref_tree, str):
                                continue
                            ref_rows = [r for r, c, _ in _parse_sidebar_conversations(ref_tree) if c == cid]
                            if not ref_rows:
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
                            timeout=25.0 if target_chat_id else 12.0, chat_id=target_chat_id,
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
        store.has_owned_task_chat(owner, chat_id)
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
            await await_before_deadline(initialize_client(), timeout=60)
            scan_start = time.monotonic()
            await await_before_deadline(
                connection.scan(watcher, get_gemini_client(), OperationStore()),
                timeout=_WATCHER_SCAN_TIMEOUT_SECONDS,
            )
            consecutive_failures = 0
            consecutive_rate_limits = 0
            summary = watcher.last_scan_summary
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
                is_auth_error = (
                    isinstance(error, ClientAuthenticationRequired)
                    or type(error).__name__ == "AuthError"
                )
                is_tcc_stale = (
                    isinstance(error, ClientAuthenticationRequired)
                    and (
                        getattr(error, "auth_reason", None) == "BROWSER_COOKIE_ACCESS_DENIED"
                        or getattr(error, "browser_auth_reason", None) == "BROWSER_COOKIE_ACCESS_DENIED"
                    )
                )
                is_context_hiccup = type(error).__name__ == "WebContextUnavailable"
                active_busy = _has_active_gateway_requests()
                # Never destroy the shared GeminiClient while live HTTP requests are in flight,
                # on transient Task-metadata WebContextUnavailable hiccups, or repeatedly when
                # macOS TCC blocks Chrome reads until the shared cache file updates on disk.
                should_recover = (
                    not active_busy
                    and not is_context_hiccup
                    and not is_tcc_stale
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
                    try:
                        await await_before_deadline(
                            recover_client_connection(
                                refresh_browser_cookie=is_auth_error,
                            ),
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
