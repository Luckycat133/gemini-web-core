"""Remy schedule RPC parsers."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from .rpc_parsers_base import RPCParseResult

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
        status = 0 if f(10) is None else f(10)
        kind = 0 if f(25) is None else f(25)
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
        return RPCParseResult(
            "success",
            value={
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
            },
        )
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
