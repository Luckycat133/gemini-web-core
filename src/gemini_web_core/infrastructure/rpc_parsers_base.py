"""Shared leaf primitives for Gemini Web RPC response parsers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import re
from typing import Any, Literal

_UNSET = object()
_UPSTREAM_UTILS_CACHE: Any = _UNSET
_BOQ_LEN_RE = re.compile(r"[ \r\n\t]*(\d+)[ \r\n\t]*\n")


def _get_upstream_utils() -> Any:
    """Lazily import gemini_webapi.utils only when deep-research helpers are needed."""
    global _UPSTREAM_UTILS_CACHE
    if _UPSTREAM_UTILS_CACHE is _UNSET:
        try:
            import gemini_webapi.utils as mod

            _UPSTREAM_UTILS_CACHE = mod
        except ImportError:  # pragma: no cover - exercised by clean import smoke tests
            _UPSTREAM_UTILS_CACHE = None
    return _UPSTREAM_UTILS_CACHE


def __getattr__(name: str) -> Any:
    if name == "_upstream_utils":
        return _get_upstream_utils()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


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
    current = value
    for index in path:
        if not isinstance(current, (list, tuple)) or index >= len(current):
            return None
        current = current[index]
    return current


def _extract_parts(response_text: str) -> list[Any]:
    if not isinstance(response_text, str):
        raise TypeError(f"Input text is expected to be a string, got {type(response_text).__name__} instead.")
    content = response_text.removeprefix(")]}'").lstrip()
    if not content:
        raise ValueError("Could not find a valid JSON object or array in the response.")

    loads = json.loads
    # 1. Fast path: single direct JSON array/object (starts with '[' or '{')
    first = content[0]
    if first in "[{":
        try:
            parsed = loads(content)
            return parsed if isinstance(parsed, list) else [parsed]
        except json.JSONDecodeError:
            pass

    # 2. Fast path: length-prefixed Boq frames (<byte/char_len>\n<json>\n...)
    n = len(content)
    pos = 0
    framed: list[Any] = []
    match_len = _BOQ_LEN_RE.match
    while pos < n:
        m = match_len(content, pos)
        if m is None:
            break
        size = int(m.group(1))
        chunk_start = m.end()
        chunk_end = chunk_start + size
        if chunk_end > n:
            break
        try:
            parsed = loads(content[chunk_start:chunk_end])
        except json.JSONDecodeError:
            break
        if isinstance(parsed, list):
            framed.extend(parsed)
        elif isinstance(parsed, dict):
            framed.append(parsed)
        pos = chunk_end
    if framed and not content[pos:].strip():
        return framed

    # 3. Fallback: NDJSON line-by-line extraction (handles mismatched length headers cleanly)
    collected: list[Any] = []
    for line in content.splitlines():
        s = line.strip()
        if not s or s[0] not in "[{":
            continue
        try:
            parsed = loads(s)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, list):
            collected.extend(parsed)
        elif isinstance(parsed, dict):
            collected.append(parsed)
    if collected:
        return collected

    raise ValueError("Could not find a valid JSON object or array in the response.")


def _format_timestamp(timestamp: object) -> str:
    if not isinstance(timestamp, (int, float)) or timestamp <= 0:
        return ""
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
