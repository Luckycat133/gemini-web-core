"""Pure parsers for observed Gemini Web RPC response shapes."""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Literal as Literal

from .rpc_parsers_base import (  # noqa: F401
    RPCEnvelope as RPCEnvelope,
    RPCParseResult as RPCParseResult,
    RPCParseStatus as RPCParseStatus,
    _extract_parts as _extract_parts,
    _format_timestamp as _format_timestamp,
    _get_upstream_utils,
    _nested as _nested,
    dataclass as dataclass,
    datetime as datetime,
    field as field,
    timezone as timezone,
)
from .rpc_parsers_chat_entries import (  # noqa: F401
    SCHEDULED_TASK_STATES as SCHEDULED_TASK_STATES,
    _conversation_project_id as _conversation_project_id,
    _truncate as _truncate,
    parse_conversation_metadata as parse_conversation_metadata,
    parse_library_capability as parse_library_capability,
    parse_native_notebook as parse_native_notebook,
    parse_notebook_category as parse_notebook_category,
    parse_public_link_entry as parse_public_link_entry,
    parse_remy_goal_entry as parse_remy_goal_entry,
    parse_scheduled_action_create_body as parse_scheduled_action_create_body,
    parse_scheduled_action_task_entry as parse_scheduled_action_task_entry,
    parse_tool_mode_entry as parse_tool_mode_entry,
    parse_usage_entry as parse_usage_entry,
    scheduled_task_state as scheduled_task_state,
)
from .rpc_parsers_media_remy import (  # noqa: F401
    _REMY_READ_FIELDS as _REMY_READ_FIELDS,
    _REMY_TRIGGER_FIELDS as _REMY_TRIGGER_FIELDS,
    _REMY_WRITABLE_FIELDS as _REMY_WRITABLE_FIELDS,
    _parse_completed_media_turn as _parse_completed_media_turn,
    _remy_days as _remy_days,
    _remy_field as _remy_field,
    _remy_time as _remy_time,
    _remy_timestamp as _remy_timestamp,
    _remy_trigger as _remy_trigger,
    _task_goal_metadata as _task_goal_metadata,
    _task_progress_turn as _task_progress_turn,
    _task_timestamp as _task_timestamp,
    is_valid_remote_chat_id as is_valid_remote_chat_id,
    native_clarification_card as native_clarification_card,
    native_confirmation_card as native_confirmation_card,
    parse_app_setup_card as parse_app_setup_card,
    parse_completed_empty_media_turn as parse_completed_empty_media_turn,
    parse_completed_music_failure_turn as parse_completed_music_failure_turn,
    parse_confirmation_replies as parse_confirmation_replies,
    parse_music_chat as parse_music_chat,
    parse_music_chat_turn_evidence as parse_music_chat_turn_evidence,
    parse_notebooklm_list as parse_notebooklm_list,
    parse_notebooklm_picker as parse_notebooklm_picker,
    parse_remy_schedule_list as parse_remy_schedule_list,
    parse_remy_schedule_object as parse_remy_schedule_object,
    parse_remy_schedule_reply as parse_remy_schedule_reply,
    parse_task_browser_answer as parse_task_browser_answer,
    parse_task_browser_credentials as parse_task_browser_credentials,
    parse_task_goal as parse_task_goal,
    parse_task_goal_page as parse_task_goal_page,
    parse_task_progress_turn as parse_task_progress_turn,
    parse_task_progress_turn_list as parse_task_progress_turn_list,
    parse_task_schedule_refs as parse_task_schedule_refs,
    parse_workflow_turn as parse_workflow_turn,
)

logger = logging.getLogger(__name__)


def parse_rpc_envelope(response_text: str, rpc_id: str) -> RPCEnvelope:
    """Decode only matching ``wrb.fr`` parts without interpreting body shape."""

    try:
        parts = _extract_parts(response_text)
    except Exception as exc:
        logger.debug("RPC response parse failed for rpcid=%s: %s", rpc_id, exc)
        return RPCEnvelope(parsed=False, response_parts=0, bodies=())

    bodies: list[Any] = []
    reject_code: int | None = None
    for part in parts:
        if _nested(part, [0]) != "wrb.fr" or _nested(part, [1]) != rpc_id:
            continue
        code = _nested(part, [5, 0])
        if isinstance(code, int):
            reject_code = code
        body = _nested(part, [2])
        if isinstance(body, str):
            try:
                bodies.append(json.loads(body))
            except json.JSONDecodeError:
                bodies.append(body)
        elif body is not None:
            bodies.append(body)
    return RPCEnvelope(
        parsed=True,
        response_parts=len(parts),
        bodies=tuple(bodies),
        reject_code=reject_code,
    )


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


def extract_rpc_bodies(response_text: str, rpc_id: str) -> list[Any]:
    return list(parse_rpc_envelope(response_text, rpc_id).bodies)


def summarize_rpc_response(response_text: str, rpc_id: str) -> dict[str, Any]:
    envelope = parse_rpc_envelope(response_text, rpc_id)
    return {
        "parsed": envelope.parsed,
        "response_parts": envelope.response_parts,
        "body_count": len(envelope.bodies),
        "reject_code": envelope.reject_code,
    }


def _result_for_items(body: Any, index: int, item_parser: Callable[[Any], Any]) -> RPCParseResult:
    if not isinstance(body, list) or len(body) <= index or not isinstance(body[index], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    values = [item_parser(item) for item in body[index]]
    return RPCParseResult("success" if values else "empty", value=values)


def parse_conversation_page(body: Any, **_: Any) -> RPCParseResult:
    if (
        not isinstance(body, list)
        or len(body) < 3
        or not isinstance(body[2], list)
        or (body[1] is not None and not isinstance(body[1], str))
    ):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    if any(
        not isinstance(item, list) or not item or not isinstance(item[0], str) or not item[0].strip()
        for item in body[2]
    ):
        return RPCParseResult("changed_shape", raw_type="conversation_entry")
    return _result_for_items(body, 2, parse_conversation_metadata)


def parse_notebook_conversation_page(body: Any, **_: Any) -> RPCParseResult:
    if isinstance(body, list) and not body:
        return RPCParseResult("empty", value=[])
    return parse_conversation_page(body)


def parse_remy_goals_page(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, parse_remy_goal_entry)


def parse_notebook_list(body: Any, **_: Any) -> RPCParseResult:
    if not isinstance(body, list) or len(body) <= 2 or not isinstance(body[2], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    notebooks = [parse_native_notebook(item) for item in body[2]]
    categories = (
        [parse_notebook_category(item) for item in body[3]] if len(body) > 3 and isinstance(body[3], list) else []
    )
    return RPCParseResult(
        "success" if notebooks else "empty",
        value={"items": notebooks, "categories": categories},
    )


def parse_notebook_move(body: Any, **_: Any) -> RPCParseResult:
    if body == [] or body == [None, None]:
        return RPCParseResult("empty", value=None)
    if not isinstance(body, list) or len(body) <= 1 or not isinstance(body[1], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    return RPCParseResult("success", value=parse_conversation_metadata(body[1]))


def _chat_control_metadata(entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, list) or not entry or not isinstance(entry[0], str) or not entry[0].startswith("c_"):
        return None
    pinned = entry[2] if len(entry) > 2 else None
    if isinstance(pinned, int) and not isinstance(pinned, bool) and pinned in (0, 1):
        pinned = bool(pinned)
    return {
        "id": entry[0],
        "title": entry[1] if len(entry) > 1 and isinstance(entry[1], str) else None,
        "is_pinned": pinned if isinstance(pinned, bool) else None,
    }


def parse_chat_metadata_page(body: Any, **_: Any) -> RPCParseResult:
    if (
        not isinstance(body, list)
        or len(body) < 3
        or not isinstance(body[2], list)
        or (body[1] is not None and not isinstance(body[1], str))
    ):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    items = [_chat_control_metadata(entry) for entry in body[2]]
    if any(item is None for item in items):
        return RPCParseResult("changed_shape", warnings=("chat_identity_unavailable",))
    return RPCParseResult("success" if items else "empty", value={"items": items, "next_page_token": body[1] or None})


def parse_conversation_update(body: Any, **_: Any) -> RPCParseResult:
    if body == [] or body == [None, None]:
        return RPCParseResult("empty", value=None)
    if not isinstance(body, list) or len(body) < 2:
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    metadata = _chat_control_metadata(body[1])
    if metadata is None:
        return RPCParseResult("changed_shape", warnings=("chat_identity_unavailable",))
    return RPCParseResult("success", value=metadata)


def parse_scheduled_registry(body: Any, *, max_chars: int = 500, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, lambda item: parse_scheduled_action_task_entry(item, max_chars))


def _scheduled_entry_from_body(body: Any) -> Any:
    if not isinstance(body, list) or not body:
        return None
    first = body[0]
    if isinstance(first, list) and first and isinstance(first[0], str):
        return first
    if isinstance(first, str):
        return body
    return None


def parse_scheduled_get(body: Any, *, max_chars: int = 500, expected_id: str | None = None, **_: Any) -> RPCParseResult:
    if body == []:
        return RPCParseResult("empty", value=None)
    entry = _scheduled_entry_from_body(body)
    if entry is None:
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    value = parse_scheduled_action_task_entry(entry, max_chars)
    warnings: tuple[str, ...] = ()
    if expected_id and value.get("id") != expected_id:
        warnings = ("returned_id_mismatch",)
    return RPCParseResult("success", value=value, warnings=warnings)


def parse_scheduled_create(body: Any, **_: Any) -> RPCParseResult:
    if body == []:
        return RPCParseResult("empty", value=None)
    candidate = body[0] if isinstance(body, list) and body and isinstance(body[0], list) else body
    if not isinstance(candidate, list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    value = parse_scheduled_action_create_body(candidate)
    if not value.get("id"):
        return RPCParseResult("changed_shape", value=value, raw_type=type(body).__name__)
    return RPCParseResult("success", value=value)


def parse_public_links(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, parse_public_link_entry)


def parse_usage_entries(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, parse_usage_entry)


def parse_library_capabilities(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 0, parse_library_capability)


def parse_tool_modes(body: Any, **_: Any) -> RPCParseResult:
    return _result_for_items(body, 1, parse_tool_mode_entry)


def parse_opaque(body: Any, **_: Any) -> RPCParseResult:
    if body in (None, [], ""):
        return RPCParseResult("empty", value=body)
    if not isinstance(body, list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    return RPCParseResult("success", value=body)


def parse_mutation_ack(body: Any, **_: Any) -> RPCParseResult:
    if body in (None, [], ""):
        return RPCParseResult("empty", value=None)
    if not isinstance(body, list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    return RPCParseResult("success", value=body)


def parse_research_chat_progress(body: Any, **_: Any) -> RPCParseResult:
    """Recognize a live research document on the newest model turn only."""
    if not isinstance(body, list) or not body or not isinstance(body[0], list):
        return RPCParseResult("changed_shape", raw_type=type(body).__name__)
    upstream_utils = _get_upstream_utils()
    if upstream_utils is None:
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
            document = upstream_utils.extract_deep_research_document(candidate)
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
    upstream_utils = _get_upstream_utils()
    if upstream_utils is None:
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
        plan = upstream_utils.extract_deep_research_plan(candidate, fallback_text=text if isinstance(text, str) else "")
        if plan is None:
            from ..constants import is_research_refusal_reply

            document = upstream_utils.extract_deep_research_document(candidate)
            if is_research_refusal_reply(text) and document is None:
                return RPCParseResult("rejected", value={"metadata": [chat_id, rid, rcid]})
            return RPCParseResult("empty", value=None)
        return RPCParseResult("success", value={"plan": plan, "metadata": [chat_id, rid, rcid]})
    return RPCParseResult("empty", value=None)


def __getattr__(name: str) -> Any:
    if name == "_upstream_utils":
        return _get_upstream_utils()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
