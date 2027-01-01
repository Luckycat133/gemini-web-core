"""Pure parsers for observed Gemini Web RPC response shapes."""

from __future__ import annotations

from copy import deepcopy
import json
import logging
from typing import Any, Callable, Literal, Mapping

from .rpc_contracts_account import GRAPHQL_READ_CONTRACTS, GraphQLReadContract, RPCContract, get_contract
from .rpc_parsers_chat import (
    RPCParseResult,
    parse_chat_metadata_page,
    parse_conversation_page,
    parse_conversation_presence,
    parse_conversation_update,
    parse_library_capabilities,
    parse_music_chat,
    parse_mutation_ack,
    parse_notebook_conversation_page,
    parse_notebook_list,
    parse_notebook_move,
    parse_notebooklm_list,
    parse_notebooklm_picker,
    parse_opaque,
    parse_public_links,
    parse_remy_goals_page,
    parse_remy_schedule_list,
    parse_remy_schedule_reply,
    parse_research_chat_plan,
    parse_research_chat_progress,
    parse_scheduled_create,
    parse_scheduled_get,
    parse_scheduled_registry,
    parse_task_browser_answer,
    parse_task_browser_credentials,
    parse_task_goal,
    parse_task_goal_page,
    parse_task_progress_turn,
    parse_task_progress_turn_list,
    parse_task_schedule_refs,
    parse_tool_modes,
    parse_usage_entries,
    parse_workflow_turn,
)
from .rpc_parsers_media_artifacts import (  # noqa: F401
    AnimatedGifArtifact as AnimatedGifArtifact,
    CandidateSourceEvidence as CandidateSourceEvidence,
    _is_google_gif_url as _is_google_gif_url,
    attribution_matches_answer as attribution_matches_answer,
    extract_animated_gif_artifacts as extract_animated_gif_artifacts,
    extract_turn_animated_gifs_from_rpc as extract_turn_animated_gifs_from_rpc,
    parse_candidate_attribution_sources as parse_candidate_attribution_sources,
)

logger = logging.getLogger(__name__)

try:
    import gemini_webapi.utils as _upstream_utils
except ImportError:  # pragma: no cover - exercised by clean import smoke tests
    _upstream_utils = None  # type: ignore[assignment]


RPCParseStatus = Literal["success", "empty", "rejected", "changed_shape"]


def _permission_record(raw: Any, *, source: str = "stored") -> dict[str, Any] | None:
    if not isinstance(raw, list) or not raw or not isinstance(raw[0], list):
        return None
    native_id = raw[0]
    handle = native_id[0] if native_id else None
    if handle is not None and (
        not isinstance(handle, list) or len(handle) < 2 or any(not isinstance(value, str) for value in handle[:2])
    ):
        return None
    attributes = native_id[9] if len(native_id) > 9 else None
    if attributes is not None and (
        not isinstance(attributes, list)
        or any(
            not isinstance(entry, list)
            or len(entry) < 2
            or not isinstance(entry[0], str)
            or not isinstance(entry[1], str)
            for entry in attributes
        )
    ):
        return None
    native_grant = raw[1] if len(raw) > 1 and raw[1] is not None else []
    if not isinstance(native_grant, list):
        return None
    grant_id = native_grant[0] if native_grant and native_grant[0] is not None else ""
    scope = native_grant[1] if len(native_grant) > 1 and native_grant[1] is not None else 0
    if not isinstance(grant_id, str) or type(scope) is not int:
        return None
    if not grant_id and (not isinstance(handle, list) or not all(value.strip() for value in handle[:2])):
        return None
    context = raw[2] if len(raw) > 2 else None
    if context is not None and not isinstance(context, list):
        return None
    metadata = raw[4] if len(raw) > 4 and raw[4] is not None else []
    if not isinstance(metadata, list):
        return None
    label = metadata[3] if len(metadata) > 3 and metadata[3] is not None else ""
    category = metadata[4] if len(metadata) > 4 else None
    state = raw[5] if len(raw) > 5 and raw[5] is not None else 0
    if not isinstance(label, str) or (category is not None and type(category) is not int) or type(state) is not int:
        return None
    try:
        json.dumps(raw, allow_nan=False)
    except (TypeError, ValueError, OverflowError):
        return None
    return {
        "native_permission_id": deepcopy(native_id),
        "grant_id": grant_id,
        "scope": scope,
        "context": deepcopy(context),
        "state": state,
        "label": label,
        "category": category,
        "native_grant_identity": deepcopy(native_grant),
        "source": source,
    }


def _unique_permissions(records: list[dict[str, Any]]) -> bool:
    grants: set[str] = set()
    identities: set[str] = set()
    for record in records:
        grant = record["grant_id"]
        identity = json.dumps(
            [record["native_permission_id"], record["scope"], record["context"]],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        if (grant and grant in grants) or identity in identities:
            return False
        if grant:
            grants.add(grant)
        identities.add(identity)
    return True


def parse_preference_list(body: Any, **_: Any) -> RPCParseResult:
    """One observed ListPermissions response; no inferred pagination completion."""
    if not isinstance(body, list) or any(value is not None and value != "" for value in body[1:]):
        return RPCParseResult("changed_shape")
    entries = body[0] if body and body[0] is not None else []
    if not isinstance(entries, list):
        return RPCParseResult("changed_shape")
    records: list[dict[str, Any]] = []
    for entry in entries:
        record = _permission_record(entry)
        if record is None:
            return RPCParseResult("changed_shape")
        records.append(record)
    if not _unique_permissions(records):
        return RPCParseResult("changed_shape", warnings=("ambiguous_permission_identity",))
    return RPCParseResult("success" if records else "empty", value=records)


def parse_preference_update(body: Any, **_: Any) -> RPCParseResult:
    """A mutation reply is accepted metadata, never read-back verification."""
    if not isinstance(body, list) or any(value is not None for value in body[1:]):
        return RPCParseResult("changed_shape")
    if not body or body[0] is None:
        return RPCParseResult("empty")
    record = _permission_record(body[0])
    return RPCParseResult("success", value=record) if record is not None else RPCParseResult("changed_shape")


def parse_preference_catalog(body: Any, **_: Any) -> RPCParseResult:
    """Only native returned actions, recursively through App field18/field23."""
    if not isinstance(body, list):
        return RPCParseResult("changed_shape")
    apps = body[0] if body and body[0] is not None else []
    if not isinstance(apps, list):
        return RPCParseResult("changed_shape")
    if not apps and any(value is not None for value in body[1:]):
        return RPCParseResult("changed_shape")
    records: list[dict[str, Any]] = []

    def collect(app: Any, depth: int) -> bool:
        if depth > 32 or not isinstance(app, list) or not app or not isinstance(app[0], str) or not app[0].strip():
            return False
        children = app[17] if len(app) > 17 and app[17] is not None else []
        permissions = app[22] if len(app) > 22 and app[22] is not None else []
        if not isinstance(children, list) or not isinstance(permissions, list):
            return False
        for permission in permissions:
            record = _permission_record(permission, source="catalog")
            if record is None:
                return False
            records.append(record)
        return all(collect(child, depth + 1) for child in children)

    if not all(collect(app, 0) for app in apps) or not _unique_permissions(records):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success" if records else "empty", value=records)


def parse_managed_skills_list(body: Any, **_: Any) -> RPCParseResult:
    from .managed_skills import parse_list

    return parse_list(body)


def parse_managed_skills_get(
    body: Any, *, skill_id: str = "", include_instructions: bool = False, **_: Any
) -> RPCParseResult:
    from .managed_skills import parse_get

    return parse_get(body, skill_id=skill_id, include_instructions=include_instructions)


def parse_managed_skills_saved(body: Any, **_: Any) -> RPCParseResult:
    if body in (None, []):
        return RPCParseResult("empty")
    if (
        not isinstance(body, list)
        or not body
        or not isinstance(body[0], str)
        or not body[0].strip()
        or len(body[0]) > 256
    ):
        return RPCParseResult("changed_shape")
    return RPCParseResult("success", value=body[0])


def parse_notebook_admin_created(body: Any, **arguments: Any) -> RPCParseResult:
    from .notebook_admin import parse_created

    return parse_created(body, **arguments)


def parse_notebook_admin_project(body: Any, **arguments: Any) -> RPCParseResult:
    from .notebook_admin import parse_project

    return parse_project(body, **arguments)


def parse_notebook_admin_source_created(body: Any, **arguments: Any) -> RPCParseResult:
    from .notebook_admin import parse_source_created

    return parse_source_created(body, **arguments)


def parse_custom_gems(body: Any, *, include_instructions_for: str | None = None, **_: Any) -> RPCParseResult:
    """Parse one complete custom-Gem catalog; missing field 3 is not an empty list."""
    if not isinstance(body, list) or len(body) < 3 or not isinstance(body[2], list):
        return RPCParseResult("changed_shape")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in body[2]:
        if (
            not isinstance(entry, list)
            or len(entry) < 3
            or not isinstance(entry[0], str)
            or not entry[0].strip()
            or entry[0] in seen
            or not isinstance(entry[1], list)
            or len(entry[1]) < 2
            or not isinstance(entry[1][0], str)
            or (entry[1][1] is not None and not isinstance(entry[1][1], str))
        ):
            return RPCParseResult("changed_shape")
        seen.add(entry[0])
        item = {"id": entry[0], "name": entry[1][0], "description": entry[1][1] or ""}
        if entry[0] == include_instructions_for:
            prompt = entry[2]
            if not isinstance(prompt, list) or not prompt or not isinstance(prompt[0], str):
                return RPCParseResult("changed_shape")
            item["instructions"] = prompt[0]
        items.append(item)
    return RPCParseResult("success" if items else "empty", value=items)


PARSER_FUNCTIONS: Mapping[str, Callable[..., RPCParseResult]] = {
    "custom_gems": parse_custom_gems,
    "notebook_admin_created": parse_notebook_admin_created,
    "notebook_admin_project": parse_notebook_admin_project,
    "notebook_admin_source_created": parse_notebook_admin_source_created,
    "managed_skills_list": parse_managed_skills_list,
    "managed_skills_get": parse_managed_skills_get,
    "managed_skills_saved": parse_managed_skills_saved,
    "preference_list": parse_preference_list,
    "preference_update": parse_preference_update,
    "preference_catalog": parse_preference_catalog,
    "preference_revoke": parse_mutation_ack,
    "task_browser_credentials": parse_task_browser_credentials,
    "task_browser_answer": parse_task_browser_answer,
    "task_schedule_refs": parse_task_schedule_refs,
    "task_progress_turn": parse_task_progress_turn,
    "task_progress_turn_list": parse_task_progress_turn_list,
    "remy_schedule_reply": parse_remy_schedule_reply,
    "remy_schedule_list": parse_remy_schedule_list,
    "workflow_turn": parse_workflow_turn,
    "conversation_presence": parse_conversation_presence,
    "task_goal": parse_task_goal,
    "task_goal_update": parse_task_goal,
    "task_goal_page": parse_task_goal_page,
    "notebooklm_picker": parse_notebooklm_picker,
    "notebooklm_list": parse_notebooklm_list,
    "conversation_page": parse_conversation_page,
    "notebook_conversation_page": parse_notebook_conversation_page,
    "remy_goals_page": parse_remy_goals_page,
    "notebook_list": parse_notebook_list,
    "notebook_move": parse_notebook_move,
    "chat_metadata_page": parse_chat_metadata_page,
    "conversation_update": parse_conversation_update,
    "scheduled_registry": parse_scheduled_registry,
    "scheduled_get": parse_scheduled_get,
    "scheduled_create": parse_scheduled_create,
    "public_links": parse_public_links,
    "usage_entries": parse_usage_entries,
    "library_capabilities": parse_library_capabilities,
    "tool_modes": parse_tool_modes,
    "opaque": parse_opaque,
    "mutation_ack": parse_mutation_ack,
    "music_chat": parse_music_chat,
    "research_chat_progress": parse_research_chat_progress,
    "research_chat_plan": parse_research_chat_plan,
}


def parse_contract_body(
    contract: str | RPCContract | GraphQLReadContract,
    body: Any,
    *,
    reject_code: int | None = None,
    **arguments: Any,
) -> RPCParseResult:
    resolved = (
        (GRAPHQL_READ_CONTRACTS.get(contract) or get_contract(contract)) if isinstance(contract, str) else contract
    )
    if reject_code is not None:
        return RPCParseResult("rejected", reject_code=reject_code, raw_type=type(body).__name__)
    parser = PARSER_FUNCTIONS[resolved.parser]
    return parser(body, **arguments)
