"""RPC contract registry, payload builders, and execution helpers."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from types import MappingProxyType
from typing import Any, Callable, Literal, Mapping

from .rpc_contracts_remy_payloads import (  # noqa: F401
    _remy_encode_timestamp as _remy_encode_timestamp,
    _remy_encode_trigger as _remy_encode_trigger,
    _remy_id_payload as _remy_id_payload,
    _remy_proto as _remy_proto,
    build_remy_schedule_create as build_remy_schedule_create,
    build_remy_schedule_update as build_remy_schedule_update,
)

RPCMode = Literal["read", "mutation"]
RPCStability = Literal["stable", "preview", "experimental"]
PayloadBuilder = Callable[..., str]


class RawRPCData:
    """Small payload object compatible with ``gemini-webapi`` batch RPCs."""

    def __init__(self, rpcid: str, payload: str, identifier: str = "generic"):
        self.rpcid = rpcid
        self.payload = payload
        self.identifier = identifier

    def serialize(self) -> list[Any]:
        return [self.rpcid, self.payload, None, self.identifier]


@dataclass(frozen=True, slots=True)
class RPCContract:
    """Evidence-backed description of one upstream RPC use."""

    key: str
    surface: str
    name: str
    rpc_id: str
    source_path: str
    mode: RPCMode
    payload_builder: PayloadBuilder
    parser: str
    observed: str
    stability: RPCStability = "experimental"
    verified_dependency: str = "gemini-webapi>=2.0.0"
    verification_strategy: str = "fixture_contract"

    def build_payload(self, **arguments: Any) -> str:
        return self.payload_builder(**arguments)

    def as_probe(self, **arguments: Any) -> dict[str, str]:
        return {
            "surface": self.surface,
            "name": self.name,
            "rpcid": self.rpc_id,
            "payload": self.build_payload(**arguments),
            "source_path": self.source_path,
            "observed": self.observed,
        }


@dataclass(frozen=True, slots=True)
class GraphQLReadContract:
    """A separately observed persisted query, never a synthetic batch RPC."""

    key: str
    endpoint: str
    query_signature: str
    parser: str
    observed: str


GRAPHQL_READ_CONTRACTS: Mapping[str, GraphQLReadContract] = MappingProxyType(
    {
        "notebooklm.picker": GraphQLReadContract(
            key="notebooklm.picker",
            endpoint="https://gemini.google.com/_/BardChatUi/graphql/schemas/GEMINI_WEB_GRAPHQL/executeQuery",
            query_signature="2//7i/6hNce8+k21vSBk6MXemEMhzGDBdQT11Mb+ykkII=",
            parser="notebooklm_picker",
            observed="2026-11-01 public NotebooksDialogContent query and authenticated metadata read",
        ),
    }
)


def _compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _fixed(value: Any) -> PayloadBuilder:
    payload = value if isinstance(value, str) else _compact(value)

    def build() -> str:
        return payload

    return build


def _conversation_payload(
    *,
    filter_payload: list[Any],
    page_size: int,
    next_page_token: str | None = None,
) -> str:
    return _compact([page_size, next_page_token, filter_payload])


def _rename_chat_payload(*, chat_id: str, title: str) -> str:
    return _compact([None, [["title"]], [chat_id, title]])


def _pin_chat_payload(*, chat_id: str, is_pinned: bool) -> str:
    return _compact([None, [["pinned"]], [chat_id, None, is_pinned]])


def _remy_goals_payload(*, page_size: int = 13, next_page_token: str | None = None) -> str:
    return _compact([page_size, next_page_token] if next_page_token else [page_size])


def _native_notebooks_payload(*, locale: str = "zh-CN") -> str:
    return _compact([2, [locale or "zh-CN"], False, None, [2]])


def _notebook_chats_payload(
    *,
    notebook_id: str,
    page_size: int,
    next_page_token: str | None = None,
) -> str:
    return _compact([page_size, next_page_token, [None, None, True, notebook_id, True]])


def _move_chat_payload(*, chat_id: str, notebook_id: str, project_type: int = 2) -> str:
    conversation: list[Any] = [None] * 14
    conversation[0] = chat_id
    conversation[7] = notebook_id
    conversation[13] = [project_type]
    return _compact([None, [["bot_id", "bot_project_metadata"]], conversation])


def _scheduled_get_payload(*, action_id: str) -> str:
    return _compact([action_id])


def _scheduled_daily_payload(
    *,
    title: str,
    instructions: str,
    hour: int,
    timezone_name: str,
    locale: str,
) -> str:
    return _compact(
        [
            [
                [instructions, None, title, 1],
                None,
                [[[[hour]], None, None, None, [1, 4], None, None, [timezone_name]]],
                [None, locale],
                None,
                [1],
            ]
        ]
    )


def _scheduled_delete_payload(*, action_id: str) -> str:
    return _compact([None, [action_id]])


def _music_chat_payload(*, chat_id: str) -> str:
    return _compact([chat_id, 10, None, 1, [1], [4], None, 1])


def _research_chat_payload(*, chat_id: str) -> str:
    return _compact([chat_id, 10, None, 1, [1], [4], None, 1])


def _research_chat_plan_payload(*, chat_id: str, limit: int = 100) -> str:
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValueError("Research chat read limit must be between 1 and 100")
    return _compact([chat_id, limit, None, 1, [1], [4], None, 1])


def _task_id_payload(*, chat_id: str) -> str:
    return _compact([chat_id])


def _task_metadata_update_payload(*, chat_id: str, field: str, value: str | bool) -> str:
    from ..domain.conversations import is_valid_remote_chat_id
    from ..domain.web_tasks import MAX_TASK_TITLE_LENGTH

    if not is_valid_remote_chat_id(chat_id):
        raise ValueError("An exact Task chat ID is required.")
    goal: list[Any] = [None] * 14
    goal[13] = chat_id
    if field == "description" and isinstance(value, str) and value.strip() and len(value) <= MAX_TASK_TITLE_LENGTH:
        goal[1] = value
    elif field == "pinned" and type(value) is bool:
        goal.extend([None] * 5)
        goal.append(int(value))
    else:
        raise ValueError("An observed Task metadata field and value are required.")
    return _compact([goal, [[field]]])


def _single_turn_payload(*, chat_id: str, rid: str) -> str:
    if (
        not isinstance(chat_id, str)
        or not chat_id.startswith("c_")
        or not isinstance(rid, str)
        or not rid.startswith("r_")
    ):
        raise ValueError("An exact conversation and turn are required")
    return _compact([chat_id, rid])


def _browser_identity(identity: Any) -> None:
    if (
        not isinstance(identity, list)
        or len(identity) != 5
        or any(not isinstance(value, str) or not value or len(value) > 16384 for value in identity)
        or not identity[0].startswith("projects/")
        or not identity[2].startswith("c_")
        or not identity[3].startswith("r_")
    ):
        raise ValueError("An exact observed browser identity is required")


def _browser_offer_payload(*, identity: list[Any], ice_servers: list[Any], sdp: str) -> str:
    _browser_identity(identity)
    if not isinstance(sdp, str) or not sdp.startswith("v=0") or len(sdp) > 262144:
        raise ValueError("Invalid browser SDP offer")
    if not isinstance(ice_servers, list) or len(ice_servers) > 32:
        raise ValueError("Invalid browser ICE configuration")
    return _compact([identity, ice_servers, sdp, "offer"])


def _browser_ice_payload(*, identity: list[Any], candidates: list[Any]) -> str:
    _browser_identity(identity)
    if not isinstance(candidates, list) or len(candidates) > 256:
        raise ValueError("Invalid browser ICE candidates")
    for row in candidates:
        if (
            not isinstance(row, list)
            or len(row) != 4
            or any(not isinstance(value, str) or len(value) > 8192 for value in row[:3])
            or type(row[3]) is not int
            or not 0 <= row[3] <= 128
        ):
            raise ValueError("Invalid browser ICE candidate")
    return _compact([identity, None, candidates])


def _task_page_payload(*, page_size: int = 20, next_page_token: str | None = None) -> str:
    return _compact([page_size, next_page_token])


def _preference_list_payload(*, tool_name: str | None = None, function_name: str | None = None) -> str:
    """List only persistent user preferences, optionally by an exact function."""
    for value in (tool_name, function_name):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError("Invalid preference function filter.")
    if function_name is not None and tool_name is None:
        raise ValueError("A function filter requires its tool.")
    if tool_name is None:
        return _compact([2])
    return _compact([2, None, None, None, [[tool_name, function_name or ""]]])


def _preference_update_payload(*, grant_id: str, native_permission_id: list[Any], state: int) -> str:
    """Observed UKqEL: granted ID, complete PermissionId, and requested state."""
    if not isinstance(grant_id, str) or type(state) is not int or state not in (1, 2, 3):
        raise ValueError("Invalid preference identity or state.")
    if (
        not isinstance(native_permission_id, list)
        or not native_permission_id
        or not isinstance(native_permission_id[0], list)
        or len(native_permission_id[0]) < 2
        or any(not isinstance(value, str) or not value.strip() for value in native_permission_id[0][:2])
    ):
        raise ValueError("An exact preference function identity is required.")
    attributes = native_permission_id[9] if len(native_permission_id) > 9 else None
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
        raise ValueError("Invalid preference identity attributes.")
    return json.dumps(
        [grant_id, native_permission_id, state], ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def _preference_catalog_payload(*, locale: str = "zh-CN") -> str:
    """Fresh normal-Web tool consent metadata; no synthetic tool identities."""
    if not isinstance(locale, str) or not locale.strip():
        raise ValueError("A preference catalog locale is required.")
    return _compact([locale, None, None, None, True])


def _preference_revoke_payload(*, grant_id: str) -> str:
    """Revoke one observed granted ID in persistent wire scope 2 only."""
    if not isinstance(grant_id, str) or not grant_id.strip():
        raise ValueError("An observed nonempty permission grant ID is required.")
    return _compact([[grant_id, 2]])


def _contract(
    key: str,
    surface: str,
    name: str,
    rpc_id: str,
    source_path: str,
    payload_builder: PayloadBuilder,
    parser: str,
    observed: str,
    *,
    mode: RPCMode = "read",
    stability: RPCStability = "experimental",
    verification_strategy: str = "fixture_contract",
) -> RPCContract:
    return RPCContract(
        key=key,
        surface=surface,
        name=name,
        rpc_id=rpc_id,
        source_path=source_path,
        mode=mode,
        payload_builder=payload_builder,
        parser=parser,
        observed=observed,
        stability=stability,
        verification_strategy=verification_strategy,
    )


def _managed_skill_get_payload(*, skill_id: str) -> str:
    from .managed_skills import get_payload

    return get_payload(skill_id=skill_id)


def _managed_skill_save_payload(*, skill_id: str | None, upload_handle: str, mode: int, enabled: bool) -> str:
    if (
        type(mode) is not int
        or mode not in (2, 3)
        or type(enabled) is not bool
        or not isinstance(upload_handle, str)
        or not upload_handle.strip()
        or len(upload_handle) > 65536
        or (mode == 3 and skill_id is not None)
    ):
        raise ValueError("Invalid native Skill save request.")
    if mode == 2:
        _managed_skill_get_payload(skill_id=skill_id or "")
    return _compact([upload_handle, skill_id, mode, enabled])


def _managed_skill_enable_payload(*, skill_id: str, enabled: bool) -> str:
    _managed_skill_get_payload(skill_id=skill_id)
    if type(enabled) is not bool:
        raise ValueError("Invalid Skill enabled state.")
    return _compact([skill_id, enabled])


def _custom_gems_payload(*, locale: str = "zh-CN") -> str:
    if not isinstance(locale, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", locale):
        raise ValueError("Invalid locale")
    return json.dumps([2, [locale], 0], separators=(",", ":"))


def _notebook_admin_create_payload(**arguments: Any) -> str:
    from .notebook_admin import create_payload

    return create_payload(**arguments)


def _notebook_admin_get_payload(**arguments: Any) -> str:
    from .notebook_admin import get_payload

    return get_payload(**arguments)


def _notebook_admin_source_create_payload(**arguments: Any) -> str:
    from .notebook_admin import source_create_payload

    return source_create_payload(**arguments)


def _notebook_admin_source_url_create_payload(**arguments: Any) -> str:
    from .notebook_admin import source_url_create_payload

    return source_url_create_payload(**arguments)


def _notebook_admin_source_file_create_payload(**arguments: Any) -> str:
    from .notebook_admin import source_file_create_payload

    return source_file_create_payload(**arguments)


def _notebook_admin_source_delete_payload(**arguments: Any) -> str:
    from .notebook_admin import source_delete_payload

    return source_delete_payload(**arguments)
