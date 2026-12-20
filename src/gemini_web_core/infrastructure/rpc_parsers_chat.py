"""Pure parsers for observed Gemini Web RPC response shapes."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
from typing import Any, Callable, Literal  # noqa: F401

logger = logging.getLogger(__name__)

try:
    import gemini_webapi.utils as _upstream_utils
except ImportError:  # pragma: no cover - exercised by clean import smoke tests
    _upstream_utils = None  # type: ignore[assignment]


RPCParseStatus = Literal["success", "empty", "rejected", "changed_shape"]


@dataclass(frozen=True, slots=True)
class RPCParseResult:
    """Machine-readable outcome of a pure upstream body parser."""

    status: RPCParseStatus
    value: Any = None
    warnings: tuple[str, ...] = field(default_factory=tuple)
    reject_code: int | None = None
    raw_type: str = ""

    @property
    def ok(self) -> bool:
        return self.status in {"success", "empty"}


@dataclass(frozen=True, slots=True)
class RPCEnvelope:
    """Decoded response bodies and rejection evidence for one RPC id."""

    parsed: bool
    response_parts: int
    bodies: tuple[Any, ...]
    reject_code: int | None = None


def _nested(value: Any, path: list[int]) -> Any:
    if _upstream_utils is not None:
        return _upstream_utils.get_nested_value(value, path)
    current = value
    for index in path:
        if not isinstance(current, (list, tuple)) or index >= len(current):
            return None
        current = current[index]
    return current


def _extract_parts(response_text: str) -> list[Any]:
    if _upstream_utils is not None:
        return list(_upstream_utils.extract_json_from_response(response_text))
    clean = response_text.strip()
    if clean.startswith(")]}'"):
        clean = clean.split("\n", 1)[1] if "\n" in clean else ""
    parsed = json.loads(clean or "[]")
    return parsed if isinstance(parsed, list) else [parsed]


from .rpc_parsers_chat_chunks import (  # noqa: E402,F401
    SCHEDULED_TASK_STATES,
    _chat_control_metadata,
    _conversation_project_id,
    _format_timestamp,
    _result_for_items,
    _scheduled_entry_from_body,
    _truncate,
    extract_rpc_bodies,
    parse_chat_metadata_page,
    parse_conversation_metadata,
    parse_conversation_page,
    parse_conversation_update,
    parse_library_capabilities,
    parse_library_capability,
    parse_mutation_ack,
    parse_native_notebook,
    parse_notebook_category,
    parse_notebook_conversation_page,
    parse_notebook_list,
    parse_notebook_move,
    parse_notebooklm_list,
    parse_notebooklm_picker,
    parse_opaque,
    parse_public_link_entry,
    parse_public_links,
    parse_remy_goal_entry,
    parse_remy_goals_page,
    parse_rpc_envelope,
    parse_scheduled_action_create_body,
    parse_scheduled_action_task_entry,
    parse_scheduled_create,
    parse_scheduled_get,
    parse_scheduled_registry,
    parse_tool_mode_entry,
    parse_tool_modes,
    parse_usage_entries,
    parse_usage_entry,
    scheduled_task_state,
    summarize_rpc_response,
)
from .rpc_parsers_chat_stream import (  # noqa: E402,F401
    _REMY_READ_FIELDS,
    _REMY_TRIGGER_FIELDS,
    _REMY_WRITABLE_FIELDS,
    _parse_completed_media_turn,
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
    parse_conversation_presence,
    parse_music_chat,
    parse_music_chat_turn_evidence,
    parse_remy_schedule_list,
    parse_remy_schedule_object,
    parse_remy_schedule_reply,
    parse_research_chat_plan,
    parse_research_chat_progress,
    parse_task_browser_answer,
    parse_task_browser_credentials,
    parse_task_goal,
    parse_task_goal_page,
    parse_task_progress_turn,
    parse_task_progress_turn_list,
    parse_task_schedule_refs,
    parse_workflow_turn,
)
