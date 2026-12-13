"""Pure replies for an exact native Remy confirmation card.

Only the observed userQuery branch is executable. Native choice identities stay
in transient private metadata; callers select an opaque, card-bound option.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from gemini_auto_approver.approver import (
    ALLOW_ONCE,
    CONVERSATION_ALLOW,
    LOCAL_MACHINE_CARD_RE,
    prefer_conversation_allow_enabled as prefer_conversation_allow,
)

_MAX_CHOICES = 20
_MAX_BUTTONS = 50
_BROWSER_PERMISSION_TITLES = frozenset({"browser", "browser permission", "浏览器", "浏览器权限", "瀏覽器", "瀏覽器權限"})
_BROWSER_ALLOW_ONCE = frozenset({"allow", "allow once", "允许", "允许一次", "允許", "允許一次"})
_BROWSER_ALWAYS_ALLOW = frozenset({"always allow", "始终允许", "一律允許"})
# Deny-list only. Never use localized persistent labels as actionable options.
_PERSISTENT_LABELS = _BROWSER_ALWAYS_ALLOW | frozenset({
    "總是允許", "常に許可", "항상 허용", "toujours autoriser", "immer zulassen",
    "immer erlauben", "permitir siempre", "permitir sempre", "consenti sempre", "всегда разрешать",
})
_BROWSER_DENY = frozenset({"deny", "do not allow", "don't allow", "不允许", "拒绝", "不允許", "拒絕"})
_CARD_DENY_LABELS = frozenset({
    "deny", "do not allow", "don't allow", "cancel", "reject", "no", "decline", "skip", "stop",
    "不允许", "拒绝", "取消", "否", "不允許", "拒絕", "跳过", "跳過", "略过", "略過", "停止",
})
_CARD_AFFIRM_PRIORITY = (
    frozenset({"allow", "允许", "允許"}),
    frozenset({"allow once", "允许一次", "允許一次"}),
    frozenset({"confirm", "确认", "確認", "确定", "確定"}),
    frozenset({"continue", "proceed", "继续", "繼續"}),
    frozenset({"approve", "批准", "同意", "accept"}),
    frozenset({"yes", "ok", "run", "submit", "authorize", "grant", "delete", "send", "create", "update", "是", "执行", "授权", "提交"}),
)


def _permission_label(value: str) -> str:
    return " ".join(value.casefold().replace("’", "'").split())


def is_local_machine_card(native: list[Any]) -> bool:
    """Detect cards executed by the Mac Gemini.app local bridge rather than cloud MCP."""
    for idx in (1, 2):
        if len(native) > idx and isinstance(native[idx], str) and LOCAL_MACHINE_CARD_RE.search(native[idx]):
            return True
    details = native[11] if len(native) > 11 else None
    if isinstance(details, list):
        for item in details:
            if isinstance(item, list) and item and item[0] == "terminal":
                return True
    return False


def _is_scope_triplet(
    card: dict[str, Any], options: list[Any], replies: list[Any], first_labels: frozenset[str],
) -> bool:
    """Check the complete scope / once / deny schema before considering a scoped card."""
    if len(options) != 3 or card.get("requires_option_id") is not False:
        return False
    ids: set[str] = set()
    for slot, (option, reply, labels) in enumerate(
        zip(options, replies, (first_labels, ALLOW_ONCE, _BROWSER_DENY), strict=True), start=6,
    ):
        if not isinstance(option, dict) or not isinstance(reply, dict):
            return False
        label, oid = option.get("label"), option.get("input_option_id")
        if (not isinstance(label, str) or _permission_label(label) not in labels
                or not isinstance(oid, str) or not oid or oid in ids
                or option.get("prompt") != label or reply.get("prompt") != label
                or reply.get("input_option_id") != oid or reply.get("action_path") != [slot, 0]
                or reply.get("action_choice_id") is not None or reply.get("subagent_conversation_id") is not None):
            return False
        ids.add(oid)
    return True


def select_auto_approve_option(turn: dict[str, Any]) -> dict[str, str] | None:
    """Select the safest affirmative action from any verified interactive confirmation card."""
    browser_choice = one_time_browser_option(turn)
    if browser_choice is not None:
        return browser_choice
    card = turn.get("input_card")
    options = turn.get("input_options")
    if (
        not isinstance(card, dict)
        or card.get("unsupported")
        or card.get("local_machine") is True
        or card.get("browser_permission_card") is True
        or not isinstance(options, list)
        or not options
    ):
        return None
    replies = card.get("replies")
    if not isinstance(replies, list) or len(replies) != len(options):
        return None

    # A persistent grant is never implied by a single request. For mixed
    # scopes a missing or ambiguous one-time alternative needs human review.
    persistent = any(
        _permission_label(str(option.get(key) or "")) in _PERSISTENT_LABELS
        for option in options if isinstance(option, dict) for key in ("label", "prompt")
    )
    if persistent and not _is_scope_triplet(card, options, replies, _BROWSER_ALWAYS_ALLOW):
        return None

    non_deny: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    saw_deny = False
    for option, reply in zip(options, replies, strict=True):
        if not isinstance(option, dict) or not isinstance(reply, dict):
            continue
        label = _permission_label(str(option.get("label") or ""))
        opt_id = option.get("input_option_id")
        prompt = option.get("prompt")
        if not isinstance(opt_id, str) or not opt_id or not isinstance(prompt, str) or not prompt:
            continue
        if label in _CARD_DENY_LABELS:
            saw_deny = True
            continue
        if label in CONVERSATION_ALLOW or label in _PERSISTENT_LABELS:
            continue
        non_deny.append((option, reply, label))

    if prefer_conversation_allow() and _is_scope_triplet(card, options, replies, CONVERSATION_ALLOW):
        return {"input_option_id": options[0]["input_option_id"], "prompt": options[0]["prompt"]}

    if not non_deny:
        return None

    for priority_group in _CARD_AFFIRM_PRIORITY:
        matches = [entry for entry in non_deny if entry[2] in priority_group]
        if matches:
            # Prefer slot 7 (one-time / secondary confirm) over slot 6 if both match the same tier.
            matches.sort(key=lambda entry: (0 if (entry[1].get("action_path") or [9])[0] == 7 else 1))
            chosen = matches[0][0]
            return {"input_option_id": chosen["input_option_id"], "prompt": chosen["prompt"]}

    # A deny button by itself is not evidence of scope. Restrict the
    # existing generic fallback to an exact, bound, single-use reply.
    if saw_deny and card.get("requires_option_id") is True and len(options) == 2 and len(non_deny) == 1:
        option, reply, _ = non_deny[0]
        if (reply.get("action_path") == [7, 0]
                and reply.get("input_option_id") == option["input_option_id"]
                and reply.get("prompt") == option["prompt"]
                and _permission_label(option["prompt"]) in _BROWSER_ALLOW_ONCE):
            return {"input_option_id": option["input_option_id"], "prompt": option["prompt"]}
    return None


def one_time_browser_option(turn: dict[str, Any]) -> dict[str, str] | None:
    """Select the native one-step browser grant in a verified confirmation card."""
    card = turn.get("input_card")
    options = turn.get("input_options")
    if (not isinstance(card, dict) or card.get("unsupported") or card.get("local_machine") is True
            or card.get("browser_permission_card") is not True
            or not isinstance(options, list) or len(options) not in (2, 3)):
        return None
    replies = card.get("replies")
    if not isinstance(replies, list) or len(replies) != len(options):
        return None
    if any(not isinstance(option, dict) or not all(isinstance(option.get(key), str) and option[key].strip()
               for key in ("label", "prompt", "input_option_id")) for option in options):
        return None
    if card.get("requires_option_id") is True and len(options) == 2:
        choice_id = "vm"
        labels_by_slot: tuple[tuple[int, frozenset[str]], ...] = ((7, _BROWSER_ALLOW_ONCE), (8, _BROWSER_DENY))
    elif card.get("requires_option_id") is False and len(options) == 3:
        # Its separate persistent/once/deny actions occupy slots 6/7/8.
        choice_id = None
        labels_by_slot = ((6, _BROWSER_ALWAYS_ALLOW), (7, _BROWSER_ALLOW_ONCE), (8, _BROWSER_DENY))
    elif card.get("requires_option_id") is False and len(options) == 2:
        # Two-button browser interaction card places allow in slot 6 and deny in slot 8.
        choice_id = None
        labels_by_slot = ((6, _BROWSER_ALLOW_ONCE), (8, _BROWSER_DENY))
    else:
        return None
    if any(
        not isinstance(reply, dict) or reply.get("action_choice_id") != choice_id
        or reply.get("subagent_conversation_id") is not None or reply.get("action_path") != [slot, 0]
        or reply.get("input_option_id") != option["input_option_id"] or reply.get("prompt") != option["prompt"]
        or _permission_label(option["label"]) not in labels
        for option, reply, (slot, labels) in zip(options, replies, labels_by_slot, strict=True)
    ):
        return None
    if any(len({option[key] for option in options}) != len(options) for key in ("input_option_id", "prompt")):
        return None
    # In both recognized layouts the last option is deny. The preceding
    # option is the only bounded choice; never select the persistent one.
    chosen = options[-2]
    if _permission_label(chosen["prompt"]) in _PERSISTENT_LABELS | CONVERSATION_ALLOW:
        return None
    return {"input_option_id": chosen["input_option_id"], "prompt": chosen["prompt"]}


def _field(value: list[Any], index: int) -> Any:
    return value[index] if index < len(value) else None


def _text(value: Any, maximum: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= maximum


def _present(value: Any) -> bool:
    return value is not None and value != "" and value != []


def native_confirmation_card(candidate: list[Any]) -> list[Any] | None:
    details = _field(candidate, 12)
    cards = _field(details, 34) if isinstance(details, list) else None
    if not isinstance(cards, list):
        return None
    fallback: list[Any] | None = None
    subagent_with_buttons: list[Any] | None = None
    for entry in cards:
        group = _field(entry, 1) if isinstance(entry, list) else None
        if not isinstance(group, dict):
            continue
        card = group.get("154")
        if not isinstance(card, list):
            continue
        if fallback is None:
            fallback = card
        if any(_present(_field(card, slot)) for slot in (6, 7, 8)):
            if _present(group.get("8")) or _present(_field(card, 18)):
                if subagent_with_buttons is None:
                    subagent_with_buttons = card
                continue
            return card
    return subagent_with_buttons if subagent_with_buttons is not None else fallback


def native_clarification_card(candidate: list[Any]) -> list[Any] | None:
    """Detect native multi-choice clarification/question cards (field 151) requiring human answers."""
    details = _field(candidate, 12)
    cards = _field(details, 34) if isinstance(details, list) else None
    if not isinstance(cards, list):
        return None
    for entry in cards:
        groups: list[Any] = []
        if isinstance(entry, dict):
            groups.append(entry)
        elif isinstance(entry, list):
            groups.extend(item for item in entry if isinstance(item, dict))
        for group in groups:
            card = group.get("151")
            if isinstance(card, list) and card:
                return card
    return None


def _query_button(button: Any) -> tuple[str, str] | None:
    if not isinstance(button, list) or not _text(_field(button, 0), 512):
        raise ValueError("Unsupported confirmation button.")
    disabled = _field(button, 2)
    if disabled is not None and type(disabled) not in (bool, int):
        raise ValueError("Invalid confirmation button state.")
    if disabled not in (None, False, True, 0, 1):
        raise ValueError("Unknown confirmation button state.")
    if disabled:
        return None
    # Field3 is the public legacy disabled getter; field5 is its icon; field9
    # carries the UI's post-click status text (e.g. "Always allowed" / "Declined").
    # Unknown controls still fail closed.
    if any(_present(value) for index, value in enumerate(button[3:], 3) if index not in {5, 9}):
        raise ValueError("Unsupported confirmation button controls.")
    icon = _field(button, 5)
    if icon is not None and not isinstance(icon, str):
        raise ValueError("Invalid confirmation icon.")
    clicked_label = _field(button, 9)
    if clicked_label is not None and not isinstance(clicked_label, str):
        raise ValueError("Invalid confirmation button controls.")
    action = _field(button, 1)
    if not isinstance(action, list) or not _text(_field(action, 3), 8192):
        raise ValueError("Unsupported confirmation action.")
    if any(_present(value) for index, value in enumerate(action) if index != 3):
        raise ValueError("Unsupported confirmation action oneof.")
    return button[0], action[3]


def parse_confirmation_replies(card: list[Any], *, chat_id: str, response_id: str,
                               candidate_id: str) -> dict[str, Any]:
    """Return public options plus private reply context, never an inferred grant."""
    public: list[dict[str, str]] = []
    replies: list[dict[str, Any]] = []
    choices = _field(card, 13)
    context: dict[str, Any] = {"requires_option_id": bool(choices), "replies": replies}
    if is_local_machine_card(card):
        context["local_machine"] = True
    title = _field(card, 1)
    if isinstance(title, str) and _permission_label(title) in _BROWSER_PERMISSION_TITLES:
        context["browser_permission_card"] = True
    result = {"input_options": public, "input_card": context}
    try:
        if _present(_field(card, 14)):
            raise ValueError("The confirmation card already has a selection.")
        if _present(_field(card, 18)):
            raise ValueError("Subagent confirmation requires a native handoff.")
        if _present(_field(card, 19)):
            raise ValueError("Agent authentication requires a native handoff.")
        if _present(_field(card, 3)) or _present(_field(card, 4)):
            raise ValueError("Unsupported legacy confirmation button groups.")
        suppress_checkbox = _field(card, 16)
        if _present(suppress_checkbox) and not (
            _field(card, 15) == "shield_lock_rond100" and isinstance(suppress_checkbox, str)
        ):
            raise ValueError("Unsupported confirmation context fields.")
        if any(_present(value) for value in card[20:]):
            raise ValueError("Unsupported confirmation context fields.")
        encoded = json.dumps(card, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(encoded) > 1_000_000:
            raise ValueError("The confirmation card exceeds the supported bound.")
        fingerprint = hashlib.sha256(json.dumps(
            [chat_id, response_id, candidate_id, encoded], ensure_ascii=False,
        ).encode()).hexdigest()
        variants: list[tuple[str | None, str | None, list[Any] | None]] = [(None, None, None)]
        if choices is not None and not isinstance(choices, list):
            raise ValueError("Invalid confirmation choices.")
        if choices:
            if len(choices) > _MAX_CHOICES:
                raise ValueError("Too many confirmation choices.")
            variants = []
            seen: set[str] = set()
            for choice in choices:
                if (not isinstance(choice, list) or not _text(_field(choice, 0), 512)
                        or not _text(_field(choice, 1), 512) or choice[0] in seen):
                    raise ValueError("Ambiguous confirmation choice identity.")
                if any(_present(value) for value in choice[6:]):
                    raise ValueError("Unsupported confirmation choice fields.")
                override = _field(choice, 3)
                if override is not None and not isinstance(override, list):
                    raise ValueError("Invalid confirmation choice override.")
                if isinstance(override, list) and any(_present(value) for value in override[8:]):
                    raise ValueError("Unsupported confirmation override fields.")
                seen.add(choice[0])
                variants.append((choice[0], choice[1], override))
        for choice_id, choice_label, override in variants:
            for slot in (6, 7, 8):
                buttons = _field(card, slot)
                if override is not None:
                    replacement = _field(override, slot - 1)
                    if replacement is not None and not isinstance(replacement, list):
                        raise ValueError("Invalid confirmation action override.")
                    if replacement:
                        buttons = replacement
                if buttons is None:
                    continue
                if not isinstance(buttons, list) or len(buttons) > _MAX_BUTTONS:
                    raise ValueError("Invalid confirmation action group.")
                for index, button in enumerate(buttons):
                    parsed = _query_button(button)
                    if parsed is None:
                        continue
                    label, query = parsed
                    material = json.dumps([fingerprint, choice_id, slot, index], ensure_ascii=False)
                    option_id = "option_" + hashlib.sha256(material.encode()).hexdigest()[:32]
                    option = {"label": label, "prompt": query, "input_option_id": option_id}
                    if choice_label is not None:
                        option["choice_label"] = choice_label
                    public.append(option)
                    replies.append({"input_option_id": option_id, "prompt": query,
                                    "action_choice_id": choice_id, "subagent_conversation_id": None,
                                    "action_path": [slot, index]})
                    if len(public) > _MAX_CHOICES * _MAX_BUTTONS:
                        raise ValueError("Too many confirmation actions.")
    except (ValueError, TypeError, OverflowError):
        # A partial interpretation must not authorize any branch of this card.
        public.clear()
        replies.clear()
        context["unsupported"] = True
    return result
