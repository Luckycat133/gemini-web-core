"""Remy schedule payload builders and protobuf array encoders for RPC contracts."""

from __future__ import annotations

import calendar
import json
import re
from datetime import datetime, timezone
from typing import Any, Mapping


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
    if not isinstance(value, str):
        raise ValueError("Timestamp must be an aware ISO string")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Timestamp must include timezone")
    dt = dt.astimezone(timezone.utc)
    seconds = calendar.timegm(dt.utctimetuple())
    match = re.search(r"[Tt ]\d{2}:\d{2}:\d{2}\.(\d+)", value)
    digits = match.group(1) if match else ""
    if len(digits) > 9:
        raise ValueError("Timestamp exceeds nanosecond precision")
    nanos = int(digits.ljust(9, "0")) if digits else 0
    return _remy_proto({1: seconds, 2: nanos})


def _remy_encode_trigger(trigger: Any) -> tuple[int, list[Any]]:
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
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    from .rpc_parsers import _REMY_TRIGGER_FIELDS, _REMY_WRITABLE_FIELDS, parse_remy_schedule_object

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
