"""Media, task-goal, and Remy schedule RPC parsers extracted from rpc_parsers_chat."""

from __future__ import annotations

from typing import Any

from ..domain.conversations import is_valid_remote_chat_id as is_valid_remote_chat_id
from .rpc_parsers_base import (
    RPCParseResult,
    _format_timestamp,
    _nested,
)
from .rpc_parsers_remy_schedules import (  # noqa: F401
    _REMY_READ_FIELDS as _REMY_READ_FIELDS,
    _REMY_TRIGGER_FIELDS as _REMY_TRIGGER_FIELDS,
    _REMY_WRITABLE_FIELDS as _REMY_WRITABLE_FIELDS,
    _remy_days as _remy_days,
    _remy_field as _remy_field,
    _remy_time as _remy_time,
    _remy_timestamp as _remy_timestamp,
    _remy_trigger as _remy_trigger,
    parse_remy_schedule_list as parse_remy_schedule_list,
    parse_remy_schedule_object as parse_remy_schedule_object,
    parse_remy_schedule_reply as parse_remy_schedule_reply,
)
from .rpc_parsers_workflow_turns import (  # noqa: F401
    _parse_completed_media_turn as _parse_completed_media_turn,
    parse_completed_empty_media_turn as parse_completed_empty_media_turn,
    parse_completed_music_failure_turn as parse_completed_music_failure_turn,
    parse_music_chat as parse_music_chat,
    parse_music_chat_turn_evidence as parse_music_chat_turn_evidence,
    parse_workflow_turn as parse_workflow_turn,
)
from .task_confirmation import (  # noqa: F401
    native_clarification_card as native_clarification_card,
    native_confirmation_card as native_confirmation_card,
    parse_confirmation_replies as parse_confirmation_replies,
)
from .task_setup import parse_app_setup_card as parse_app_setup_card  # noqa: F401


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
        urls = server[0] if isinstance(server, list) and server and isinstance(server[0], list) else None
        if (
            urls is None
            or len(server) > 3
            or not urls
            or len(urls) > 32
            or any(
                not isinstance(u, str) or len(u) > 2048 or not u.startswith(("stun:", "stuns:", "turn:", "turns:"))
                for u in urls
            )
            or any(v is not None and (not isinstance(v, str) or len(v) > 16384) for v in server[1:])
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


def parse_notebooklm_picker(body: Any, **_: Any) -> RPCParseResult:
    """Validate the observed persisted-query envelope without hiding GraphQL errors."""
    if isinstance(body, list):
        if len(body) != 1 or not isinstance(body[0], dict) or body[0].get("path") != []:
            return RPCParseResult("changed_shape")
        body = body[0]
    if not isinstance(body, dict):
        return RPCParseResult("changed_shape")
    if body.get("errors"):
        return RPCParseResult("rejected")
    try:
        viewer = body["data"]["viewer"]
        if viewer.get("errors") or viewer["rpcs"].get("errors"):
            return RPCParseResult("rejected")
        entries = viewer["rpcs"]["listNotebooks"]["notebooks"]
    except (KeyError, TypeError, AttributeError):
        return RPCParseResult("changed_shape")
    if not isinstance(entries, list):
        return RPCParseResult("changed_shape")
    items = []
    for entry in entries:
        if not isinstance(entry, dict):
            return RPCParseResult("changed_shape")
        identifier, title = entry.get("id"), entry.get("displayName")
        count, created = entry.get("sourceCount"), entry.get("createTime")
        if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 256:
            return RPCParseResult("changed_shape")
        if not isinstance(title, str) or (created is not None and not isinstance(created, str)):
            return RPCParseResult("changed_shape")
        if count is not None:
            if type(count) is int:
                if count < 0:
                    return RPCParseResult("changed_shape")
            elif type(count) is not float or count < 0 or not count.is_integer():
                return RPCParseResult("changed_shape")
        items.append(
            {
                "notebook_id": identifier,
                "title": title,
                "source_count": int(count) if count is not None else None,
                "created_at": created,
            }
        )
    if len({item["notebook_id"] for item in items}) != len(items):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success" if items else "empty", value=items)


def parse_notebooklm_list(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape")
    items = []
    for entry in body[0]:
        if not isinstance(entry, list) or len(entry) < 2:
            return RPCParseResult("changed_shape")
        identifier, title = entry[:2]
        count = entry[3] if len(entry) > 3 else None
        if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 256:
            return RPCParseResult("changed_shape")
        if not isinstance(title, str) or (count is not None and (type(count) is not int or count < 0)):
            return RPCParseResult("changed_shape")
        items.append(
            {
                "notebook_id": identifier,
                "title": title,
                "source_count": count,
                "created_at": _task_timestamp(_nested(entry, [2, 0])),
            }
        )
    if len({item["notebook_id"] for item in items}) != len(items):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success" if items else "empty", value=items)
