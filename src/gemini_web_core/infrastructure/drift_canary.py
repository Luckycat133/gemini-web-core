"""Value-free structural drift canary modeled on reverse-api-engineer checks/health.py.

Captures payload types, key sets, list paths, and per-field fill-rates without ever
storing user content, prompts, or credential values.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
import hashlib
import re
from typing import Any

SHAPE_VERSION = 1

_PLAIN_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,48}$")
_SECRET_KEY_WORDS: frozenset[str] = frozenset(
    {
        "token",
        "secret",
        "cookie",
        "cookies",
        "password",
        "passwd",
        "authorization",
        "auth",
        "psid",
        "psidts",
        "psidcc",
        "sapisid",
        "nonce",
        "email",
        "key",
        "apikey",
        "api_key",
    }
)


def _type_tag(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, list):
        return "list"
    if isinstance(value, Mapping):
        return "object"
    return type(value).__name__


def _safe_field_name(key: str) -> str:
    low = key.lower()
    if not _PLAIN_KEY_RE.fullmatch(key) or any(word in low for word in _SECRET_KEY_WORDS):
        digest = hashlib.sha256(key.encode("utf-8", errors="ignore")).hexdigest()[:16]
        return f"field-{digest}"
    return key


def _is_filled(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (str, list, tuple, dict, set)):
        return len(value) > 0
    return True


def _summarize_list(items: list[Any], *, depth: int, max_depth: int) -> dict[str, Any]:
    count = len(items)
    elem_types = Counter(_type_tag(item) for item in items)
    summary: dict[str, Any] = {
        "count_bucket": "empty" if count == 0 else ("single" if count == 1 else "many"),
        "non_empty": count > 0,
        "element_types": sorted(elem_types.keys()),
    }
    dict_items = [item for item in items if isinstance(item, Mapping)]
    if dict_items and depth < max_depth:
        field_filled: Counter[str] = Counter()
        field_types: dict[str, set[str]] = {}
        for row in dict_items:
            for k, v in row.items():
                sk = _safe_field_name(str(k))
                field_types.setdefault(sk, set()).add(_type_tag(v))
                if _is_filled(v):
                    field_filled[sk] += 1
        total_rows = len(dict_items)
        summary["fields"] = {
            sk: {
                "types": sorted(field_types[sk]),
                "fill_rate": round(field_filled[sk] / total_rows, 3),
            }
            for sk in sorted(field_types.keys())
        }
    return summary


def _walk_object(
    obj: Mapping[str, Any],
    *,
    prefix: str,
    depth: int,
    max_depth: int,
    fields_out: dict[str, Any],
    lists_out: dict[str, Any],
) -> None:
    for raw_k in sorted(obj.keys(), key=str):
        k = _safe_field_name(str(raw_k))
        val = obj[raw_k]
        path = f"{prefix}.{k}" if prefix else k
        tag = _type_tag(val)
        fields_out[path] = {"type": tag, "filled": _is_filled(val)}
        if isinstance(val, list):
            lists_out[path] = _summarize_list(val, depth=depth + 1, max_depth=max_depth)
        elif isinstance(val, Mapping) and depth < max_depth:
            _walk_object(
                val,
                prefix=path,
                depth=depth + 1,
                max_depth=max_depth,
                fields_out=fields_out,
                lists_out=lists_out,
            )


def shape_of(payload: Any, *, max_depth: int = 5) -> dict[str, Any]:
    """Compute a value-free structural fingerprint of a JSON-like payload."""
    root_type = _type_tag(payload)
    fields_out: dict[str, Any] = {}
    lists_out: dict[str, Any] = {}
    if isinstance(payload, Mapping):
        _walk_object(payload, prefix="", depth=0, max_depth=max_depth, fields_out=fields_out, lists_out=lists_out)
    elif isinstance(payload, list):
        lists_out["$"] = _summarize_list(payload, depth=0, max_depth=max_depth)
    return {
        "shape_version": SHAPE_VERSION,
        "root_type": root_type,
        "fields": fields_out,
        "lists": lists_out,
    }


def broken_since(
    baseline: Mapping[str, Any],
    current: Mapping[str, Any],
    *,
    min_fill_rate: float = 0.5,
) -> list[str]:
    """Compare two value-free shape_of() baselines and return structural drift findings."""
    issues: list[str] = []
    base_root = baseline.get("root_type")
    curr_root = current.get("root_type")
    if base_root != curr_root:
        issues.append(f"root_type changed: {base_root} -> {curr_root}")
        return issues

    base_fields = baseline.get("fields") or {}
    curr_fields = current.get("fields") or {}
    if isinstance(base_fields, Mapping) and isinstance(curr_fields, Mapping):
        for path, bmeta in sorted(base_fields.items()):
            if not isinstance(bmeta, Mapping):
                continue
            cmeta = curr_fields.get(path)
            if not isinstance(cmeta, Mapping):
                if bmeta.get("filled"):
                    issues.append(f"missing field: {path}")
                continue
            btype, ctype = bmeta.get("type"), cmeta.get("type")
            if btype != ctype and not (btype == "null" or ctype == "null"):
                issues.append(f"field type changed at {path}: {btype} -> {ctype}")

    base_lists = baseline.get("lists") or {}
    curr_lists = current.get("lists") or {}
    if isinstance(base_lists, Mapping) and isinstance(curr_lists, Mapping):
        for lpath, blist in sorted(base_lists.items()):
            if not isinstance(blist, Mapping):
                continue
            clist = curr_lists.get(lpath)
            if not isinstance(clist, Mapping):
                if blist.get("non_empty"):
                    issues.append(f"missing list path: {lpath}")
                continue
            if blist.get("non_empty") and not clist.get("non_empty"):
                issues.append(f"list became empty: {lpath}")
                continue
            bfields = blist.get("fields") or {}
            cfields = clist.get("fields") or {}
            if isinstance(bfields, Mapping) and isinstance(cfields, Mapping):
                for fk, fmeta in sorted(bfields.items()):
                    if not isinstance(fmeta, Mapping):
                        continue
                    fill_rate = float(fmeta.get("fill_rate") or 0.0)
                    if fill_rate < min_fill_rate:
                        continue
                    cfmeta = cfields.get(fk)
                    if not isinstance(cfmeta, Mapping):
                        issues.append(f"missing list item field: {lpath}[].{fk}")
                    elif float(cfmeta.get("fill_rate") or 0.0) == 0.0:
                        issues.append(f"list item field emptied: {lpath}[].{fk}")
    return issues


__all__ = [
    "SHAPE_VERSION",
    "broken_since",
    "shape_of",
]
