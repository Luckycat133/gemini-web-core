"""Stream, turn, media, task, and Remy schedule parsers for Gemini Web RPC responses."""

from __future__ import annotations

from typing import Any

from .rpc_parsers_chat import RPCParseResult, _nested, _upstream_utils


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


# The stream, turn, media, task-goal, and Remy schedule parsers above are the
# only definitions unique to this module. Every other parser formerly duplicated
# here is implemented canonically in .rpc_parsers_media_remy and re-exported
# below so existing importers (e.g. .rpc_parsers) keep working unchanged.
from .rpc_parsers_media_remy import (  # noqa: F401, E402
    _parse_completed_media_turn,
    _REMY_READ_FIELDS,
    _REMY_TRIGGER_FIELDS,
    _REMY_WRITABLE_FIELDS,
    _remy_days,
    _remy_field,
    _remy_time,
    _remy_timestamp,
    _remy_trigger,
    _task_goal_metadata,
    _task_progress_turn,
    _task_timestamp,
    parse_completed_empty_media_turn,
    parse_completed_music_failure_turn,
    parse_music_chat,
    parse_music_chat_turn_evidence,
    parse_remy_schedule_list,
    parse_remy_schedule_object,
    parse_remy_schedule_reply,
    parse_task_browser_answer,
    parse_task_browser_credentials,
    parse_task_goal,
    parse_task_goal_page,
    parse_task_progress_turn,
    parse_task_progress_turn_list,
    parse_task_schedule_refs,
    parse_workflow_turn,
)
