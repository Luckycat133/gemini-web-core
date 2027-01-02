"""Card parsing, classification, delete rules, and subagent discovery for Web Task approvals."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import json
import os
import re
import threading
from typing import Any
from urllib.parse import quote

from ..domain.task_progress import TaskPendingApproval
from ..domain.web_tasks import TASK_STATUS_INPUT_REQUIRED
from ..infrastructure.operation_store import OperationStore
from ..infrastructure.task_confirmation import (
    _BROWSER_ALLOW_ONCE,
    _BROWSER_DENY,
    _permission_label,
    extract_elicitation_uris,
    is_local_machine_card as _is_local_machine_card,
    native_clarification_card,
    native_confirmation_card,
    native_elicitation_rejection_reason,
    one_time_browser_option,
    parse_confirmation_replies,
    select_auto_approve_option,
)
from ..infrastructure.task_setup import parse_app_setup_card
from .model_policy import model_policy_family

_TASK_CHAT_ID = re.compile(r"c_[A-Za-z0-9_-]{1,128}")
_GOOGLE_TASKS_DELETE_INTENT_RE = re.compile(
    r"删除任务|刪除工作|刪除任務|\bdelete(?:\s+a)?\s+tasks?\b"
    r"|タスク[をの]削除|작업\s*삭제|\belimin(?:ar|e)(?:\s+una)?\s+tareas?\b"
    r"|\bsupprimer(?:\s+(?:des|une|la|les))?\s+tâches?\b"
    r"|\baufgaben?\s+löschen\b|\bexcluir(?:\s+uma)?\s+tarefas?\b|\bудалить\s+задач[уи]\b",
    flags=re.IGNORECASE,
)
_DELETE_RULES_ENV = "GEMINI_TASK_GOOGLE_TASKS_DELETE_RULES"
_MAC_DESKTOP_CLIENT_ORIGIN = 41
_MAC_ATTACHED_CHATS_LOCK = threading.Lock()
_MAC_REFUSALS_LOCK = threading.Lock()
_KNOWN_MAC_ATTACHED_CHATS: set[tuple[str, str]] = set()
_LOGGED_MAC_REFUSALS: set[tuple[str, str]] = set()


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
        if (
            not isinstance(chat_id, str)
            or _TASK_CHAT_ID.fullmatch(chat_id) is None
            or not isinstance(title, str)
            or not 1 <= len(title) <= 300
            or title.strip() != title
            or any(ord(character) < 32 or 0xD800 <= ord(character) <= 0xDFFF for character in title)
        ):
            return frozenset()
        configured.add((chat_id, title))
    return frozenset(configured)


def _delete_title(native: list[Any], candidate: list[Any], confirmation: dict[str, Any]) -> str | None:
    """Require the observed single-item Google Tasks card and its matching reply text."""
    if (
        len(native) <= 11
        or native[1] != "Google Tasks"
        or not isinstance(native[2], str)
        or _GOOGLE_TASKS_DELETE_INTENT_RE.search(native[2]) is None
    ):
        return None
    card = confirmation["input_card"]
    options = confirmation["input_options"]
    if (
        card.get("unsupported")
        or card.get("requires_option_id") is not False
        or len(options) != 2
        or [reply["action_path"] for reply in card["replies"]] != [[6, 0], [8, 0]]
        or any(
            not isinstance(option.get("label"), str) or option.get("prompt") != option.get("label")
            for option in options
        )
        or _permission_label(options[0]["label"]) not in _BROWSER_ALLOW_ONCE
        or _permission_label(options[1]["label"]) not in _BROWSER_DENY
    ):
        return None
    details = native[11]
    if not isinstance(details, list) or len(details) != 1:
        return None
    item = details[0]
    if (
        not isinstance(item, list)
        or len(item) != 4
        or item[:2] != [None, None]
        or item[3] is not True
        or not isinstance(item[2], str)
        or not item[2].startswith("**")
        or not item[2].endswith("**")
    ):
        return None
    title = item[2][2:-2]
    text = candidate[1] if len(candidate) > 1 else None
    if not title or not title.strip() or not isinstance(text, list) or not text or not isinstance(text[0], str):
        return None
    first_line, _, _ = text[0].strip().partition("\n")
    return title if title in first_line else None


def _card_option(confirmation: dict[str, Any]) -> dict[str, str] | None:
    return select_auto_approve_option(confirmation) or one_time_browser_option(confirmation)


def _remember_mac_attached_chat(store: OperationStore | None, owner: str | None, chat_id: str | None) -> None:
    if not owner or not chat_id:
        return
    key = (owner, chat_id)
    with _MAC_ATTACHED_CHATS_LOCK:
        _KNOWN_MAC_ATTACHED_CHATS.discard(key)
        while len(_KNOWN_MAC_ATTACHED_CHATS) >= 1024:
            oldest = next(iter(_KNOWN_MAC_ATTACHED_CHATS))
            _KNOWN_MAC_ATTACHED_CHATS.discard(oldest)
        _KNOWN_MAC_ATTACHED_CHATS.add(key)
    if store is not None:
        with suppress(Exception):
            store.mark_mac_attached_chat(owner, chat_id)


def _is_known_mac_attached_chat(store: OperationStore | None, owner: str | None, chat_id: str | None) -> bool:
    if not owner or not chat_id:
        return False
    key = (owner, chat_id)
    with _MAC_ATTACHED_CHATS_LOCK:
        if key in _KNOWN_MAC_ATTACHED_CHATS:
            return True
    if store is not None:
        if store.is_mac_attached_chat(owner, chat_id) is True:
            with _MAC_ATTACHED_CHATS_LOCK:
                _KNOWN_MAC_ATTACHED_CHATS.discard(key)
                while len(_KNOWN_MAC_ATTACHED_CHATS) >= 1024:
                    oldest = next(iter(_KNOWN_MAC_ATTACHED_CHATS))
                    _KNOWN_MAC_ATTACHED_CHATS.discard(oldest)
                _KNOWN_MAC_ATTACHED_CHATS.add(key)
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
    from . import web_task_approvals as _parent

    if (
        not isinstance(payload, dict)
        or payload.get("latest_verified") is not True
        or type(payload.get("upstream_status")) is not int
        or payload["upstream_status"] != TASK_STATUS_INPUT_REQUIRED
    ):
        return None
    chat_id, rid, candidate = (payload.get(key) for key in ("chat_id", "response_id", "candidate"))
    if (
        not isinstance(chat_id, str)
        or not _TASK_CHAT_ID.fullmatch(chat_id)
        or not isinstance(rid, str)
        or not rid.startswith("r_")
        or not isinstance(candidate, list)
        or len(candidate) < 13
        or not isinstance(candidate[0], str)
        or not candidate[0].startswith("rc_")
    ):
        return None
    state = candidate[8]
    if not isinstance(state, list) or not state or type(state[0]) is not int or state[0] != 2:
        return None
    if parse_app_setup_card(candidate)["setup_card_present"]:
        return None
    if native_clarification_card(candidate) is not None:
        return None
    url = "https://gemini.google.com/app/" + quote(chat_id.removeprefix("c_"), safe="")
    elicitation_uris = extract_elicitation_uris(candidate)
    rejection = native_elicitation_rejection_reason(candidate)
    if rejection is not None:
        reason_code, reason_message = rejection
        raw_model_id = payload.get("model_id")
        model_id = raw_model_id.strip() if isinstance(raw_model_id, str) and raw_model_id.strip() else None
        rejected_card: dict[str, Any] = {
            "unsupported": True,
            "unsupported_reason": reason_code,
            "replies": [],
        }
        if elicitation_uris:
            rejected_card["elicitation_uris"] = elicitation_uris
            if any(uri.startswith("elicit:remote:") for uri in elicitation_uris):
                rejected_card["remote_elicitation"] = True
        return PendingWebTaskCard(
            chat_id,
            rid,
            candidate[0],
            {"input_options": [], "input_card": rejected_card},
            TaskPendingApproval(reason_code, reason_message, "non_approvable", url),
            None,
            False,
            model_id,
        )
    native = native_confirmation_card(candidate)
    if native is None or (len(native) > 14 and native[14] not in (None, "", [])):
        return None
    if not any(len(native) > slot and native[slot] not in (None, "", []) for slot in (6, 7, 8)) and not (
        len(native) > 13 and native[13] not in (None, "", [])
    ):
        return None
    confirmation = parse_confirmation_replies(native, chat_id=chat_id, response_id=rid, candidate_id=candidate[0])
    if elicitation_uris:
        confirmation["input_card"]["elicitation_uris"] = elicitation_uris
        if any(uri.startswith("elicit:remote:") for uri in elicitation_uris):
            confirmation["input_card"]["remote_elicitation"] = True
    delete_title = None
    local_machine = _is_local_machine_card(native) or _turn_has_mac_device_bridge(payload)
    auto_enabled = _parent.web_task_approvals_enabled()
    if local_machine:
        if _parent.mac_app_approvals_enabled():
            notice = TaskPendingApproval("local_machine", "Approve in Mac Gemini app", "local_app_required", url)
        else:
            notice = TaskPendingApproval("local_machine", "Review in Mac Gemini app", "native_review_required", url)
    elif one_time_browser_option(confirmation) is not None:
        notice = TaskPendingApproval("browser", "Allow browser use for this step", "browser_grant_available", url)
    elif (
        len(native) > 2
        and native[1] == "Google Tasks"
        and isinstance(native[2], str)
        and _GOOGLE_TASKS_DELETE_INTENT_RE.search(native[2])
    ):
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
    """Preserve the conversation's observed model_id so approvals never downgrade neon/carbon/auto to helium.

    Returns ``None`` when ``model_id`` is absent or unmapped rather than guessing ``helium``.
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
            purpose = "unspecified" if family in {"auto", "unknown"} else "task"
            return matched, purpose
    return None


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
                if (
                    isinstance(c154, list)
                    and len(c154) > 18
                    and isinstance(c154[18], str)
                    and _TASK_CHAT_ID.fullmatch(c154[18])
                    and c154[18] not in seen
                ):
                    seen.add(c154[18])
                    discovered.append(c154[18])
    return discovered
