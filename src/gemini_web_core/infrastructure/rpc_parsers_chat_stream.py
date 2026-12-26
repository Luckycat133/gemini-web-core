"""Stream, turn, media, task, and Remy schedule parsers for Gemini Web RPC responses."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any

from ..domain.conversations import is_valid_remote_chat_id
from .rpc_parsers_chat import RPCParseResult, _nested, _upstream_utils
from .rpc_parsers_chat_chunks import _format_timestamp
from .task_confirmation import native_clarification_card, native_confirmation_card, parse_confirmation_replies
from .task_setup import parse_app_setup_card


def parse_conversation_presence(body: Any, *, chat_id: str = "", **_: Any) -> RPCParseResult:
    """Verify the identity of one exact turn without returning its content."""
    raw_type = type(body).__name__
    turns = _nested(body, [0])
    if not chat_id.startswith("c_") or not isinstance(turns, list):
        return RPCParseResult("changed_shape", raw_type=raw_type)
    if not turns:
        return RPCParseResult("empty", raw_type=raw_type)
    if len(turns) != 1 or _nested(turns[0], [0, 0]) != chat_id:
        return RPCParseResult("changed_shape", raw_type=raw_type)
    return RPCParseResult("success", raw_type=raw_type)


def parse_research_chat_progress(body: Any, **_: Any) -> RPCParseResult:
    """Recognize a live research document on the newest model turn only."""
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    if _upstream_utils is None:
        return RPCParseResult("changed_shape", warnings=("research_parser_unavailable",))
    for turn in body[0]:
        if not isinstance(turn, list):
            return RPCParseResult("changed_shape", raw_type=type(turn).__name__)
        candidates = _nested(turn, [3, 0])
        if candidates is None:
            continue
        if not isinstance(candidates, list) or not candidates:
            return RPCParseResult("changed_shape", raw_type=type(candidates).__name__)
        for candidate in candidates:
            if not isinstance(candidate, list):
                return RPCParseResult("changed_shape", raw_type=type(candidate).__name__)
            document = _upstream_utils.extract_deep_research_document(candidate)
            status = _nested(candidate, [8, 0])
            if status == 1 and document is not None and not str(document.get("content") or "").strip():
                return RPCParseResult("success", value=True)
        return RPCParseResult("empty", value=False)
    return RPCParseResult("empty", value=False)


def parse_research_chat_plan(body: Any, *, chat_id: str = "", **_: Any) -> RPCParseResult:
    """Read a completed plan from the selected candidate of the newest model turn."""
    if not isinstance(chat_id, str) or not chat_id.strip():
        return RPCParseResult("changed_shape", warnings=("chat_id_missing",))
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    if _upstream_utils is None:
        return RPCParseResult("changed_shape", warnings=("research_parser_unavailable",))
    for turn in body[0]:
        if not isinstance(turn, list):
            return RPCParseResult("changed_shape", raw_type=type(turn).__name__)
        candidates = _nested(turn, [3, 0])
        if candidates is None:
            continue
        if not isinstance(candidates, list) or not candidates:
            return RPCParseResult("changed_shape", raw_type=type(candidates).__name__)
        candidate = candidates[0]
        if not isinstance(candidate, list):
            return RPCParseResult("changed_shape", raw_type=type(candidate).__name__)
        rid, rcid = _nested(turn, [0, 1]), _nested(candidate, [0])
        if not isinstance(rid, str) or not rid.strip() or not isinstance(rcid, str) or not rcid.strip():
            return RPCParseResult("changed_shape", warnings=("model_turn_identity_missing",))
        if _nested(candidate, [8, 0]) != 2:
            return RPCParseResult("empty", value=None)
        text = _nested(candidate, [1, 0])
        plan = _upstream_utils.extract_deep_research_plan(
            candidate, fallback_text=text if isinstance(text, str) else ""
        )
        if plan is None:
            from ..constants import is_research_refusal_reply

            document = _upstream_utils.extract_deep_research_document(candidate)
            if is_research_refusal_reply(text) and document is None:
                return RPCParseResult("rejected", value={"metadata": [chat_id, rid, rcid]})
            return RPCParseResult("empty", value=None)
        return RPCParseResult("success", value={"plan": plan, "metadata": [chat_id, rid, rcid]})
    return RPCParseResult("empty", value=None)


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
        if (
            isinstance(rich, list)
            and len(rich) == 1
            and set(group) == {"8", "73"}
            and group["8"] == []
            and isinstance(card, list)
            and len(card) == 4
            and card[0] is None
            and card[1] == "Generating your track"
            and card[2] is None
            and type(card[3]) is int
            and card[3] == 3
        ):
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


def _task_goal_metadata(entry: Any) -> dict[str, Any] | None:
    """Project only fields evidenced by the public RemyGoal schema."""
    if not isinstance(entry, list) or len(entry) < 14:
        return None
    identifier = entry[13]
    if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 256:
        return None
    description = entry[1] if len(entry) > 1 else None
    status = entry[2] if len(entry) > 2 else None
    pinned = entry[19] if len(entry) > 19 else None
    if description is not None and not isinstance(description, str):
        return None
    if status is not None and (type(status) is not int or status < 0):
        return None
    if type(pinned) is int and pinned in {0, 1}:
        pinned = bool(pinned)
    if pinned is not None and type(pinned) is not bool:
        return None
    return {
        "chat_id": identifier,
        "description": description,
        "upstream_status": status,
        "is_pinned": pinned,
        "created_at": _task_timestamp(_nested(entry, [16, 0])),
        "updated_at": _task_timestamp(_nested(entry, [17, 0])),
    }


def _task_timestamp(value: Any) -> str | None:
    if type(value) not in {int, float}:
        return None
    try:
        return _format_timestamp(value) or None
    except (ValueError, OverflowError, OSError):
        return None


def parse_task_goal(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list):
        return RPCParseResult("changed_shape")
    if not body or body[0] is None:
        return RPCParseResult("empty", value=None)
    goal = _task_goal_metadata(body[0])
    if goal is None or not is_valid_remote_chat_id(goal["chat_id"]):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success", value=goal)


def parse_task_goal_page(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape")
    token = body[1] if len(body) > 1 else None
    if token is not None and not isinstance(token, str):
        return RPCParseResult("changed_shape")
    goals = [_task_goal_metadata(entry) for entry in body[0]]
    if any(goal is None for goal in goals):
        return RPCParseResult("changed_shape")
    goals_with_metadata = [goal for goal in goals if goal is not None]
    identifiers = {goal["chat_id"] for goal in goals_with_metadata}
    if len(identifiers) != len(goals_with_metadata) or (token and not goals_with_metadata):
        return RPCParseResult("changed_shape")
    items = [goal for goal in goals_with_metadata if is_valid_remote_chat_id(goal["chat_id"])]
    return RPCParseResult(
        "success" if goals_with_metadata else "empty",
        value={
            "items": items,
            "next_page_token": token or None,
            "unaddressable_count": len(goals_with_metadata) - len(items),
        },
    )


def parse_task_schedule_refs(body: Any, **_: Any) -> RPCParseResult:
    goal = parse_task_goal(body)
    if not goal.ok or goal.value is None:
        return goal
    rows = body[1] if len(body) > 1 and body[1] is not None else []
    if not isinstance(rows, list):
        return RPCParseResult("changed_shape")
    ids: list[str] = []
    for row in rows:
        parsed = parse_remy_schedule_object(row)
        if not parsed.ok:
            return RPCParseResult("changed_shape")
        associated = parsed.value["conversation_id"]
        if associated and associated != goal.value["chat_id"]:
            return RPCParseResult("changed_shape")
        ids.append(parsed.value["schedule_id"])
    if len(set(ids)) != len(ids):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success", value={"chat_id": goal.value["chat_id"], "schedule_ids": ids})


def _task_progress_turn(turn: Any) -> dict[str, Any] | None:
    if not isinstance(turn, list) or len(turn) < 4:
        return None
    metadata = turn[0]
    if (
        not isinstance(metadata, list)
        or len(metadata) < 2
        or not isinstance(metadata[0], str)
        or not metadata[0].startswith("c_")
        or not isinstance(metadata[1], str)
        or not metadata[1].startswith("r_")
    ):
        return None
    response = turn[3]
    if not isinstance(response, list) or not response or not isinstance(response[0], list):
        return None
    candidates = response[0]
    ids = []
    for candidate in candidates:
        if (
            not isinstance(candidate, list)
            or not candidate
            or not isinstance(candidate[0], str)
            or not candidate[0].startswith("rc_")
        ):
            return None
        ids.append(candidate[0])
    if len(set(ids)) != len(ids):
        return None
    result: dict[str, Any] = {"chat_id": metadata[0], "response_id": metadata[1], "candidates": candidates}
    turn_meta = turn[2]
    if isinstance(turn_meta, list):
        if len(turn_meta) > 4 and isinstance(turn_meta[4], str) and turn_meta[4].strip():
            result["model_id"] = turn_meta[4].strip()
        if len(turn_meta) > 6 and type(turn_meta[6]) is int:
            result["client_origin"] = turn_meta[6]
        if len(turn_meta) > 12 and isinstance(turn_meta[12], list):
            device = [item.strip() for item in turn_meta[12] if isinstance(item, str) and item.strip()]
            if device:
                result["bound_device"] = device
    return result


def parse_task_progress_turn(body: Any, **_: Any) -> RPCParseResult:
    if body == [] or body == [None]:
        return RPCParseResult("empty", value=None)
    if not isinstance(body, list) or not body:
        return RPCParseResult("changed_shape")
    turn = _task_progress_turn(body[0])
    return RPCParseResult("success", value=turn) if turn is not None else RPCParseResult("changed_shape")


def parse_task_progress_turn_list(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape")
    items = [_task_progress_turn(turn) for turn in body[0]]
    if any(item is None for item in items):
        return RPCParseResult("changed_shape")
    ids = [item["response_id"] for item in items if item is not None]
    if len(set(ids)) != len(ids):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success" if items else "empty", value=items)


def parse_task_browser_credentials(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list) or not body or not isinstance(body[0], list) or len(body[0]) > 32:
        return RPCParseResult("changed_shape")
    for server in body[0]:
        if (
            not isinstance(server, list)
            or not server
            or len(server) > 3
            or not isinstance(server[0], list)
            or not server[0]
            or len(server[0]) > 32
            or any(
                not isinstance(url, str)
                or len(url) > 2048
                or not url.startswith(("stun:", "stuns:", "turn:", "turns:"))
                for url in server[0]
            )
            or any(value is not None and (not isinstance(value, str) or len(value) > 16384) for value in server[1:])
        ):
            return RPCParseResult("changed_shape")
    return RPCParseResult("success" if body[0] else "empty", value=body[0])


def parse_task_browser_answer(body: Any, **_: Any) -> RPCParseResult:
    if body == [] or body == [None]:
        return RPCParseResult("empty", value=None)
    if (
        not isinstance(body, list)
        or len(body) < 3
        or not isinstance(body[0], str)
        or not body[0].startswith("v=0")
        or len(body[0]) > 262144
        or body[1] != "answer"
        or not isinstance(body[2], str)
        or not body[2]
        or len(body[2]) > 8192
    ):
        return RPCParseResult("changed_shape")
    candidates = body[3] if len(body) > 3 and body[3] is not None else []
    if not isinstance(candidates, list) or len(candidates) > 256:
        return RPCParseResult("changed_shape")
    for row in candidates:
        if (
            not isinstance(row, list)
            or not row
            or not isinstance(row[0], str)
            or len(row[0]) > 8192
            or (len(row) > 2 and row[2] is not None and not isinstance(row[2], str))
            or (len(row) > 3 and row[3] is not None and (type(row[3]) is not int or not 0 <= row[3] <= 128))
        ):
            return RPCParseResult("changed_shape")
    return RPCParseResult(
        "success", value={"sdp": body[0], "type": body[1], "session_id": body[2], "candidates": candidates}
    )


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
    input_required = (
        complete
        and isinstance(text, str)
        and (
            "[[googleusercontent.com/action_card](https://googleusercontent.com/action_card)_googleusercontent.com/action_card_content/](https://googleusercontent.com/action_card_content/)"
            in text
            or "http://googleusercontent.com/action_card_content/" in text
            or "https://googleusercontent.com/action_card_content/" in text
        )
    )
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
            return any(prefix in item.lower() for prefix in ("https://", "http://", "blob:", "data:"))
        if isinstance(item, (list, tuple)):
            return any(has_location(child) for child in item)
        if isinstance(item, dict):
            return any(has_location(child) for child in item.values())
        return False

    rich_verified = (
        parse_music_chat_turn_evidence(body, rid=rid, rcid=rcid).status == "rejected"
        if music_error_card
        else empty_rich(selected[0][12])
    )
    if not rich_verified or has_location(selected[0]):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success", value=value)


# Remy schedules: fields are one-based protobuf numbers stored as JSPB arrays.
_REMY_TRIGGER_FIELDS = (4, 5, 6, 11, 13, 16, 18, 19, 20, 21)
_REMY_WRITABLE_FIELDS = frozenset((1, 2, 4, 5, 6, 7, 8, 9, 10, 12, 14, 15, 16, 18, 19, 20, 21, 23, 24, 25, 27))
_REMY_READ_FIELDS = _REMY_WRITABLE_FIELDS | {3, 11, 13, 22, 26}


def _remy_field(raw: list[Any], number: int) -> Any:
    return raw[number - 1] if len(raw) >= number else None


def _remy_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, list) or not value or len(value) > 2:
        raise ValueError("Invalid timestamp")
    sec = value[0]
    if isinstance(sec, bool) or not (isinstance(sec, int) or isinstance(sec, str) and sec.lstrip("-").isdigit()):
        raise ValueError("Invalid timestamp seconds")
    nanos = value[1] if len(value) > 1 and value[1] is not None else 0
    if type(nanos) is not int or not 0 <= nanos < 1_000_000_000:
        raise ValueError("Invalid timestamp nanos")
    dt = datetime.fromtimestamp(int(sec), timezone.utc)
    if nanos:
        return dt.strftime("%Y-%m-%dT%H:%M:%S") + ("." + f"{nanos:09d}".rstrip("0")) + "+00:00"
    return dt.isoformat()


def _remy_time(value: Any) -> str:
    if not isinstance(value, list) or not value or len(value) > 4:
        raise ValueError("Invalid time")
    hour = value[0] if value[0] is not None else 0
    minute = value[1] if len(value) > 1 and value[1] is not None else 0
    if type(hour) is not int or type(minute) is not int or not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("Invalid time")
    if any(v not in (None, 0) for v in value[2:]):
        raise ValueError("Unsupported sub-minute time")
    return f"{hour:02d}:{minute:02d}"


def _remy_days(value: Any, maximum: int) -> list[int]:
    if not isinstance(value, list) or not value or any(type(n) is not int or not 1 <= n <= maximum for n in value):
        raise ValueError("Invalid day list")
    if len(set(value)) != len(value):
        raise ValueError("Duplicate day")
    return sorted(value)


def _remy_trigger(number: int, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, list):
        raise ValueError("Invalid trigger")
    if number in (11, 13):
        return {"frequency": "unknown"}

    def f(n: int) -> Any:
        return _remy_field(raw, n)

    result: dict[str, Any]
    window_field = 0
    if number == 4:
        result, window_field = {"frequency": "daily", "time": _remy_time(f(1))}, 2
    elif number in (5, 19):
        result = {
            "frequency": "weekly" if number == 5 else "monthly",
            "weekdays" if number == 5 else "days_of_month": _remy_days(f(1), 7 if number == 5 else 31),
            "time": _remy_time(f(2)),
        }
        window_field = 3
    elif number == 18:
        minute = f(1) if f(1) is not None else 0
        if type(minute) is not int or not 0 <= minute <= 59:
            raise ValueError("Invalid minute")
        result = {"frequency": "hourly", "minute": minute}
    elif number == 20:
        date = f(1)
        if not isinstance(date, list) or len(date) < 3 or date[0] not in (None, 0):
            raise ValueError("Invalid yearly date")
        month, day = date[1], date[2]
        if type(month) is not int or type(day) is not int:
            raise ValueError("Invalid yearly date")
        datetime(2000, month, day)
        result, window_field = {"frequency": "yearly", "month": month, "day": day, "time": _remy_time(f(2))}, 3
    elif number == 21:
        at = _remy_timestamp(f(1))
        if at is None:
            raise ValueError("Missing once time")
        result, window_field = {"frequency": "once", "at": at}, 2
    elif number == 6:
        if not isinstance(f(1), str):
            raise ValueError("Invalid event")
        result = {"frequency": "event", "condition": f(1)}
    elif number == 16:
        if not isinstance(f(1), str) or not isinstance(f(2), str):
            raise ValueError("Invalid gmail")
        result = {"frequency": "gmail"}
    else:
        raise ValueError("Unsupported trigger")
    if window_field:
        window = f(window_field)
        if window is not None and (type(window) is not int or window not in (0, 1, 2, 3)):
            raise ValueError("Invalid window")
        if window:
            result["window"] = {1: "overnight", 2: "daytime", 3: "evening"}[window]
    max_fields = {4: 2, 5: 3, 6: 1, 16: 2, 18: 1, 19: 3, 20: 3, 21: 2}[number]
    if any(v is not None for v in raw[max_fields:]):
        result["frequency"] = "unknown"
    return result


def parse_remy_schedule_object(raw: Any, **_: Any) -> RPCParseResult:
    """Normalize one Schedule; unrecognized shapes are never editable."""
    try:
        if not isinstance(raw, list) or not raw:
            raise ValueError("Invalid object")

        def f(n: int) -> Any:
            return _remy_field(raw, n)

        schedule_id = f(1)
        if not isinstance(schedule_id, str) or not schedule_id.strip() or len(schedule_id) > 256:
            raise ValueError("Invalid ID")
        for n in (2, 7, 8, 9, 12, 23, 24, 27):
            if f(n) is not None and not isinstance(f(n), str):
                raise ValueError("Invalid string")
        if f(3) is not None and type(f(3)) is not bool:
            raise ValueError("Unknown read-only flag shape")
        status, kind = f(10), f(25)
        if status is None:
            status = 0
        if kind is None:
            kind = 0
        if type(status) is not int or status < 0 or type(kind) is not int or kind < 0:
            raise ValueError("Invalid enum")
        if f(26) is not None and (type(f(26)) is not int or f(26) < 0):
            raise ValueError("Invalid read-only enum")
        triggers = [n for n in _REMY_TRIGGER_FIELDS if f(n) is not None]
        if any(not isinstance(f(n), list) for n in triggers):
            raise ValueError("Invalid trigger type")
        trigger = _remy_trigger(triggers[0], f(triggers[0])) if len(triggers) == 1 else {"frequency": "unknown"}
        known = not any(v is not None and i not in _REMY_READ_FIELDS for i, v in enumerate(raw, 1))
        editable = (
            kind == 1
            and status in (1, 2)
            and len(triggers) == 1
            and trigger["frequency"] not in ("unknown", "gmail")
            and known
        )
        projection = [_remy_field(raw, i) if i in _REMY_WRITABLE_FIELDS else None for i in range(1, 28)]
        revision = hashlib.sha256(
            json.dumps(projection, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()
        result = {
            "schedule_id": schedule_id,
            "title": f(2) or "",
            "instructions": f(8) or "",
            "timezone": f(7) or "",
            "status": status,
            "kind": kind,
            "trigger": trigger,
            "conversation_id": f(12),
            "project_id": f(27),
            "starts_at": _remy_timestamp(f(14)),
            "ends_at": _remy_timestamp(f(15)),
            "editable": editable,
            "revision": revision,
        }
        return RPCParseResult("success", value=result)
    except (ValueError, OverflowError, OSError, TypeError):
        return RPCParseResult("changed_shape")


def parse_remy_schedule_reply(body: Any, **_: Any) -> RPCParseResult:
    """An empty body is not authoritative evidence of remote absence."""
    if body == [] or body == [None]:
        return RPCParseResult("empty", value=None)
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape")
    return parse_remy_schedule_object(body[0])


def parse_remy_schedule_list(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape")
    flag = body[1] if len(body) > 1 else None
    if flag is not None and type(flag) is not bool and not (type(flag) is int and flag in (0, 1)):
        return RPCParseResult("changed_shape")
    schedules: list[dict[str, Any]] = []
    for raw in body[0]:
        parsed = parse_remy_schedule_object(raw)
        if not parsed.ok:
            return parsed
        schedules.append(parsed.value)
    if len({item["schedule_id"] for item in schedules}) != len(schedules):
        return RPCParseResult("changed_shape")
    return RPCParseResult(
        "success" if schedules else "empty", value={"schedules": schedules, "active_limit_reached": bool(flag)}
    )
