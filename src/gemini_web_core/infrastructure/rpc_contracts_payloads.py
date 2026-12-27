"""RPC contract registry, payload builders, and execution helpers."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping

if TYPE_CHECKING:
    pass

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


def _remy_proto(fields: Mapping[int, Any]) -> list[Any]:
    values: list[Any] = [None] * max(fields, default=0)
    for index, value in fields.items():
        values[index - 1] = value
    while values and values[-1] is None:
        values.pop()
    return values


def _remy_id_payload(*, schedule_id: str) -> str:
    if not isinstance(schedule_id, str) or not schedule_id.strip() or len(schedule_id) > 256:
        raise ValueError("Invalid schedule ID")
    return json.dumps([schedule_id], ensure_ascii=False)


def _remy_encode_timestamp(value: Any) -> list[Any]:
    from datetime import datetime, timezone

    if not isinstance(value, str):
        raise ValueError("Timestamp must be an aware ISO string")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Timestamp must include timezone")
    dt = dt.astimezone(timezone.utc)
    import calendar

    seconds = calendar.timegm(dt.utctimetuple())
    match = re.search(r"[Tt ]\d{2}:\d{2}:\d{2}\.(\d+)", value)
    digits = match.group(1) if match else ""
    if len(digits) > 9:
        raise ValueError("Timestamp exceeds nanosecond precision")
    nanos = int(digits.ljust(9, "0")) if digits else 0
    return _remy_proto({1: seconds, 2: nanos})


def _remy_encode_trigger(trigger: Any) -> tuple[int, list[Any]]:
    from datetime import datetime

    if not isinstance(trigger, Mapping):
        raise ValueError("Trigger required")
    frequency = trigger.get("frequency")
    if frequency not in ("daily", "weekly", "hourly", "monthly", "yearly", "once"):
        raise ValueError("Unsupported trigger")
    if any(
        k not in {"frequency", "time", "weekdays", "days_of_month", "month", "day", "minute", "at", "window"}
        for k in trigger
    ):
        raise ValueError("Unknown trigger field")
    window = trigger.get("window")
    if window is not None and window not in ("overnight", "daytime", "evening"):
        raise ValueError("Invalid time window")
    window_code = {"overnight": 1, "daytime": 2, "evening": 3}.get(window) if isinstance(window, str) else None
    if frequency == "hourly":
        minute = trigger.get("minute")
        if type(minute) is not int or not 0 <= minute <= 59 or window:
            raise ValueError("Invalid hourly trigger")
        return 18, _remy_proto({1: minute})
    if frequency == "once":
        return 21, _remy_proto({1: _remy_encode_timestamp(trigger.get("at")), 2: window_code})
    clock = trigger.get("time")
    if not isinstance(clock, str) or not re.fullmatch(r"\d{2}:\d{2}", clock):
        raise ValueError("Time must be HH:MM")
    hour, minute = map(int, clock.split(":"))
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise ValueError("Invalid time")
    time_value = [hour, minute]
    if frequency == "daily":
        return 4, _remy_proto({1: time_value, 2: window_code})
    if frequency in ("weekly", "monthly"):
        days = trigger.get("weekdays" if frequency == "weekly" else "days_of_month")
        maximum = 7 if frequency == "weekly" else 31
        if (
            not isinstance(days, list)
            or not days
            or any(type(n) is not int or not 1 <= n <= maximum for n in days)
            or len(set(days)) != len(days)
        ):
            raise ValueError("Invalid days")
        return (5 if frequency == "weekly" else 19), _remy_proto({1: sorted(days), 2: time_value, 3: window_code})
    month, day = trigger.get("month"), trigger.get("day")
    if type(month) is not int or type(day) is not int:
        raise ValueError("Invalid year date")
    datetime(2000, month, day)
    return 20, _remy_proto({1: [None, month, day], 2: time_value, 3: window_code})


def build_remy_schedule_create(*, spec: Mapping[str, Any]) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    title, instructions, tz = spec.get("title"), spec.get("instructions"), spec.get("timezone")
    if (
        not isinstance(title, str)
        or not title.strip()
        or not isinstance(instructions, str)
        or not instructions.strip()
        or not isinstance(tz, str)
        or not tz.strip()
    ):
        raise ValueError("Title, instructions and timezone required")
    try:
        ZoneInfo(tz)
    except ZoneInfoNotFoundError as exc:
        raise ValueError("Invalid timezone") from exc
    if (
        type(spec.get("kind", 1)) is not int
        or spec.get("kind", 1) != 1
        or type(spec.get("status", 1)) is not int
        or spec.get("status", 1) != 1
    ):
        raise ValueError("New Task schedules must be active")
    number, trigger = _remy_encode_trigger(spec.get("trigger"))
    fields: dict[int, Any] = {1: "", 2: title, 7: tz, 8: instructions, 9: "", 10: 1, 25: 1, number: trigger}
    for name, field in (("starts_at", 14), ("ends_at", 15)):
        if spec.get(name) is not None:
            fields[field] = _remy_encode_timestamp(spec[name])
    if spec.get("project_id"):
        if not isinstance(spec["project_id"], str):
            raise ValueError("Invalid project ID")
        fields[27] = spec["project_id"]
    return json.dumps([_remy_proto(fields)], ensure_ascii=False, separators=(",", ":"))


def build_remy_schedule_update(*, raw_schedule: list[Any], patch: Mapping[str, Any]) -> str:
    from .rpc_parsers import _REMY_TRIGGER_FIELDS, _REMY_WRITABLE_FIELDS, parse_remy_schedule_object
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    parsed = parse_remy_schedule_object(raw_schedule)
    if not parsed.ok or not parsed.value["editable"]:
        raise ValueError("Schedule is not safely editable")
    allowed = {"title", "instructions", "timezone", "starts_at", "ends_at", "status", "trigger"}
    identity = {"schedule_id", "kind", "conversation_id", "project_id", "revision", "editable"}
    if not isinstance(patch, Mapping) or not set(patch) <= allowed | identity:
        raise ValueError("Unsupported patch")
    if any(name in patch and patch[name] != parsed.value[name] for name in identity):
        raise ValueError("Schedule identity or revision changed")
    fields = {
        n: raw_schedule[n - 1]
        for n in _REMY_WRITABLE_FIELDS
        if n <= len(raw_schedule) and raw_schedule[n - 1] is not None
    }
    for name, number in (("title", 2), ("instructions", 8), ("timezone", 7)):
        if name in patch:
            value = patch[name]
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Invalid string patch")
            if name == "timezone":
                try:
                    ZoneInfo(value)
                except ZoneInfoNotFoundError as exc:
                    raise ValueError("Invalid timezone") from exc
            fields[number] = value
    if "status" in patch:
        if type(patch["status"]) is not int or patch["status"] not in (1, 2):
            raise ValueError("Invalid status")
        fields[10] = patch["status"]
    for name, number in (("starts_at", 14), ("ends_at", 15)):
        if name in patch:
            if patch[name] is None:
                fields.pop(number, None)
            else:
                fields[number] = _remy_encode_timestamp(patch[name])
    if "trigger" in patch:
        for number in _REMY_TRIGGER_FIELDS:
            fields.pop(number, None)
        number, value = _remy_encode_trigger(patch["trigger"])
        fields[number] = value
    return json.dumps([_remy_proto(fields)], ensure_ascii=False, separators=(",", ":"))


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
