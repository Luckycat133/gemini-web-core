"""Workflow turn, music card, and completed empty-media RPC parsers."""

from __future__ import annotations

from typing import Any

from ..domain.conversations import is_valid_remote_chat_id
from .rpc_parsers_base import RPCParseResult, _nested
from .task_confirmation import native_clarification_card, native_confirmation_card, parse_confirmation_replies
from .task_setup import parse_app_setup_card


def parse_music_chat_turn_evidence(body: Any, *, rid: str, rcid: str) -> RPCParseResult:
    """Require one completed exact candidate before interpreting absent music cards."""
    if not rid or not rcid or not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape")
    matches = []
    for turn in body[0]:
        if not isinstance(turn, list):
            return RPCParseResult("changed_shape")
        if _nested(turn, [0, 1]) != rid:
            continue
        candidates = _nested(turn, [3, 0])
        if not isinstance(candidates, list):
            return RPCParseResult("changed_shape")
        for candidate in candidates:
            if not isinstance(candidate, list):
                return RPCParseResult("changed_shape")
            if _nested(candidate, [0]) == rcid:
                matches.append(candidate)
    if len(matches) != 1 or _nested(matches[0], [8, 0]) != 2:
        return RPCParseResult("changed_shape")
    rich = _nested(matches[0], [12])
    if rich is not None and not isinstance(rich, list):
        return RPCParseResult("changed_shape")
    group = _nested(matches[0], [12, 0])
    if group is None:
        return RPCParseResult("empty", value=[])
    if not isinstance(group, dict) or not isinstance(group.get("87", []), list):
        return RPCParseResult("changed_shape")
    if "73" in group:
        card = group["73"]
        ok = isinstance(rich, list) and len(rich) == 1 and set(group) == {"8", "73"} and group["8"] == []
        if ok and isinstance(card, list) and card == [None, "Generating your track", None, 3] and type(card[3]) is int:
            return RPCParseResult("rejected")
        return RPCParseResult("changed_shape")
    cards = group.get("87", [])
    if any(not isinstance(_nested(card, [1, 7, 1]), str) or not _nested(card, [1, 7, 1]).strip() for card in cards):
        return RPCParseResult("changed_shape")
    candidate = matches[0]
    target_turn = [[None, rid], None, None, [[candidate]]]
    return parse_music_chat([[target_turn]])


def parse_music_chat(body: Any, **_: Any) -> RPCParseResult:
    """Extract generated music cards from one read-back chat body."""
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    turns = body[0]
    media: list[dict[str, str]] = []
    for turn in turns:
        if not isinstance(turn, list):
            return RPCParseResult("changed_shape", raw_type=type(turn).__name__)
        rid = _nested(turn, [0, 1])
        candidates = _nested(turn, [3, 0])
        if candidates is None:
            continue
        if not isinstance(candidates, list):
            return RPCParseResult("changed_shape", raw_type=type(candidates).__name__)
        for candidate in candidates:
            if not isinstance(candidate, list):
                return RPCParseResult("changed_shape", raw_type=type(candidate).__name__)
            rcid = _nested(candidate, [0])
            card_group = _nested(candidate, [12, 0])
            if card_group is None:
                continue
            if not isinstance(card_group, dict):
                return RPCParseResult("changed_shape", raw_type=type(card_group).__name__)
            cards = card_group.get("87", [])
            if not isinstance(cards, list):
                return RPCParseResult("changed_shape", raw_type=type(cards).__name__)
            for card in cards:
                title = _nested(card, [1, 2])
                url = _nested(card, [1, 7, 1])
                if not isinstance(url, str) or not url.strip():
                    continue
                media.append(
                    {
                        "title": title if isinstance(title, str) else "[Media]",
                        "url": url.strip(),
                        "rid": rid if isinstance(rid, str) else "",
                        "rcid": rcid if isinstance(rcid, str) else "",
                    }
                )
    return RPCParseResult("success" if media else "empty", value=media)


def parse_workflow_turn(
    body: Any, *, chat_id: str = "", rid: str = "", rcid: str | None = None, **_: Any
) -> RPCParseResult:
    """Read one explicit reply; missing identity or alternative candidates are not completion."""
    if (
        not isinstance(body, list)
        or not body
        or not isinstance(body[0], list)
        or not isinstance(chat_id, str)
        or not chat_id.startswith("c_")
        or not isinstance(rid, str)
        or not rid
    ):
        return RPCParseResult("changed_shape")
    turns = [turn for turn in body[0] if _nested(turn, [0, 1]) == rid]
    if not turns:
        return RPCParseResult("empty", value=None)
    if len(turns) != 1:
        return RPCParseResult("changed_shape")
    candidates = _nested(turns[0], [3, 0])
    if not isinstance(candidates, list):
        return RPCParseResult("changed_shape")
    selected = [candidate for candidate in candidates if not rcid or _nested(candidate, [0]) == rcid]
    if len(selected) != 1:
        return RPCParseResult("empty" if rcid and not selected else "changed_shape", value=None)
    candidate = selected[0]
    candidate_id, text, state = _nested(candidate, [0]), _nested(candidate, [1, 0]), _nested(candidate, [8, 0])
    if not isinstance(candidate_id, str) or not candidate_id or (text is not None and not isinstance(text, str)):
        return RPCParseResult("changed_shape")
    complete = type(state) is int and state == 2 and isinstance(text, str) and bool(text.strip())
    input_required = complete and isinstance(text, str) and "googleusercontent.com/action_card_content/" in text
    confirmation: dict[str, Any] = {"input_options": []}
    clarification = native_clarification_card(candidate) if isinstance(candidate, list) else None
    card = native_confirmation_card(candidate) if isinstance(candidate, list) else None
    if isinstance(clarification, list):
        input_required = complete
        if complete:
            confirmation = {"input_options": [], "input_card": {"unsupported": True, "clarification_required": True}}
    elif isinstance(card, list):
        input_required = complete
        if complete:
            confirmation = parse_confirmation_replies(card, chat_id=chat_id, response_id=rid, candidate_id=candidate_id)
    setup = parse_app_setup_card(candidate)
    if setup["setup_card_present"]:
        input_required = False
        confirmation = {"input_options": []}
    return RPCParseResult(
        "success",
        value={
            "chat_id": chat_id,
            "rid": rid,
            "rcid": candidate_id,
            "completed": complete and not input_required and not setup["setup_card_present"],
            "text": text if complete and not input_required and not setup["setup_card_present"] else None,
            "input_required": input_required,
            **confirmation,
            **setup,
            "input_prompt": text if input_required else None,
        },
    )


def parse_completed_empty_media_turn(
    body: Any,
    *,
    chat_id: str,
    rid: str,
    rcid: str,
    text: str,
    reject_code: int | None = None,
) -> RPCParseResult:
    """Prove one exact completed reply has only empty rich-content containers."""
    return _parse_completed_media_turn(body, chat_id=chat_id, rid=rid, rcid=rcid, text=text, reject_code=reject_code)


def parse_completed_music_failure_turn(
    body: Any,
    *,
    chat_id: str,
    rid: str,
    rcid: str,
    text: str,
    reject_code: int | None = None,
) -> RPCParseResult:
    """Prove the observed technical music failure card accompanies known NoTool text."""
    from ..constants import is_music_tool_unavailable_reply

    if reject_code is not None:
        return RPCParseResult("rejected", reject_code=reject_code)
    if not is_music_tool_unavailable_reply(text):
        return RPCParseResult("changed_shape")
    return _parse_completed_media_turn(body, chat_id=chat_id, rid=rid, rcid=rcid, text=text, music_error_card=True)


def _parse_completed_media_turn(
    body: Any,
    *,
    chat_id: str,
    rid: str,
    rcid: str,
    text: str,
    reject_code: int | None = None,
    music_error_card: bool = False,
) -> RPCParseResult:
    """Share exact completion/identity/URI guards without widening the empty-media proof."""
    if reject_code is not None:
        return RPCParseResult("rejected", reject_code=reject_code)
    if (
        not is_valid_remote_chat_id(chat_id)
        or not rid
        or not rcid
        or not isinstance(text, str)
        or not text.strip()
        or not isinstance(body, list)
        or not body
        or not isinstance(body[0], list)
    ):
        return RPCParseResult("changed_shape")
    turns = []
    for turn in body[0]:
        if not isinstance(turn, list) or not turn or not isinstance(turn[0], list) or len(turn[0]) < 2:
            return RPCParseResult("changed_shape")
        if turn[0][1] == rid:
            if turn[0][0] != chat_id:
                return RPCParseResult("changed_shape")
            turns.append(turn)
    if not turns:
        return RPCParseResult("empty")
    if len(turns) != 1:
        return RPCParseResult("changed_shape")
    candidates = _nested(turns[0], [3, 0])
    if not isinstance(candidates, list):
        return RPCParseResult("changed_shape")
    if any(not isinstance(candidate, list) or not candidate for candidate in candidates):
        return RPCParseResult("changed_shape")
    selected = [candidate for candidate in candidates if candidate[0] == rcid]
    if not selected:
        return RPCParseResult("empty")
    if len(selected) != 1 or len(selected[0]) <= 12:
        return RPCParseResult("changed_shape")
    observed = parse_workflow_turn(body, chat_id=chat_id, rid=rid, rcid=rcid)
    value = observed.value
    if (
        not observed.ok
        or not isinstance(value, dict)
        or value.get("completed") is not True
        or value.get("text") != text
        or type(_nested(selected[0], [8, 0])) is not int
    ):
        return RPCParseResult("changed_shape")

    def empty_rich(item: Any) -> bool:
        return item is None or isinstance(item, list) and all(empty_rich(child) for child in item)

    def has_location(item: Any) -> bool:
        if isinstance(item, str):
            return any(p in item.lower() for p in ("https://", "http://", "blob:", "data:"))
        vals = item.values() if isinstance(item, dict) else (item if isinstance(item, (list, tuple)) else ())
        return any(has_location(child) for child in vals)

    rich_verified = (
        parse_music_chat_turn_evidence(body, rid=rid, rcid=rcid).status == "rejected"
        if music_error_card
        else empty_rich(selected[0][12])
    )
    if not rich_verified or has_location(selected[0]):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success", value=value)
