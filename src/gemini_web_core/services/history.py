"""Shared history helpers used by full and compact MCP adapters."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
import inspect
from typing import Any, Iterator

from ..domain import DomainErrorCode, DomainResult
from ..infrastructure.account_identity import current_account_key
from ..infrastructure.rpc_contracts import execute_contract as execute_contract, get_contract as get_contract  # noqa: F401
from .history_deletion import (  # noqa: F401
    _deletion_payload as _deletion_payload,
    delete_chat_result as delete_chat_result,
    observe_chat_absence as observe_chat_absence,
)
from .history_format import (  # noqa: F401
    chat_export_payload,
    chat_to_dict,
    clamp_int,
    compact_history_payload as compact_history_payload,
    conversation_history_payload,
    format_chat_export_markdown,
    format_timestamp,
    get_attr,
    get_chat_id,
    get_chat_title,
    normalize_chat_item,
    paginate_items,
    truncate,
    turn_matches_query,
    turn_to_dict,
)

_read_account: ContextVar[str | None] = ContextVar("gemini_history_read_account", default=None)


def check_account_read() -> None:
    owner = _read_account.get()
    if owner and current_account_key() != owner:
        raise PermissionError("Gemini account changed or is unavailable.")


@contextmanager
def account_read_scope(owner: str) -> Iterator[None]:
    token = _read_account.set(owner)
    try:
        check_account_read()
        yield
        check_account_read()
    finally:
        _read_account.reset(token)


class _AccountReadClient:
    def __init__(self, client: Any):
        self._wrapped = client

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._wrapped, name)
        if not callable(value):
            check_account_read()
            return value

        def call(*args: Any, **kwargs: Any) -> Any:
            check_account_read()
            result = value(*args, **kwargs)
            if inspect.isawaitable(result):

                async def checked() -> Any:
                    try:
                        check_account_read()
                    except Exception:
                        if inspect.iscoroutine(result):
                            result.close()
                        raise
                    try:
                        output = await result
                    finally:
                        check_account_read()
                    return output

                return checked()
            check_account_read()
            return result

        return call


def bind_account_read_client(client: Any) -> Any:
    return _AccountReadClient(client) if _read_account.get() else client


def list_chats_result(
    chats: Sequence[object],
    limit: int,
    offset: int,
    *,
    diagnostic: dict[str, Any] | None = None,
    max_limit: int = 50,
) -> DomainResult[dict[str, Any]]:
    """Build the shared typed list payload used by primary and compact adapters."""
    items = [normalize_chat_item(chat) for chat in chats]
    page, pagination = paginate_items(items, limit, offset, max_limit=max_limit)
    observed = dict(
        diagnostic
        or {
            "source": "client_cache",
            "fetched_count": len(items),
            "has_remote_more": False,
        }
    )
    if observed.get("has_remote_more") and not pagination["has_more"]:
        pagination["has_more"] = True
        pagination["next_offset"] = pagination["offset"] + pagination["count"]
    payload = {**pagination, "items": page, "diagnostic": observed}
    return DomainResult.success(
        payload,
        verification_status="observed",
        details={"source": observed.get("source") or observed.get("source_rpc") or "unknown"},
    )


async def read_chat_result(
    client: object,
    chat_id: str,
    limit: int,
    max_chars: int,
    *,
    max_limit: int = 100,
) -> DomainResult[dict[str, Any]]:
    """Read and normalize one history record into a stable typed payload."""
    normalized_chat_id = str(chat_id or "").strip()
    if not normalized_chat_id:
        return DomainResult.failure(
            DomainErrorCode.INVALID_ARGUMENT,
            "chat_id is required.",
            suggested_action="Provide the chat ID returned by a history listing.",
            verification_status="input_rejected",
        )
    if not hasattr(client, "read_chat"):
        return DomainResult.failure(
            DomainErrorCode.CAPABILITY_UNAVAILABLE,
            "The current Gemini Web client does not support read_chat.",
            suggested_action="Upgrade gemini-webapi or use a client profile that supports history reads.",
            verification_status="capability_unavailable",
        )

    safe_limit = clamp_int(limit, default=10, minimum=1, maximum=max_limit)
    safe_chars = clamp_int(max_chars, default=4000, minimum=1, maximum=20000)
    history = await client.read_chat(normalized_chat_id, limit=safe_limit)  # type: ignore[attr-defined]
    turns_raw = get_attr(history, "turns", []) if history else []
    turns = turns_raw if isinstance(turns_raw, list) else []
    items = [turn_to_dict(turn, safe_chars) for turn in turns[:safe_limit]]
    payload = {
        "chat_id": str(get_attr(history, "cid", normalized_chat_id) or normalized_chat_id),
        "count": len(items),
        "limit": safe_limit,
        "turns": items,
    }
    return DomainResult.success(
        payload,
        verification_status="observed",
        details={"found": history is not None, "source": "client_read_chat"},
    )


async def search_chats_result(
    client: object,
    chats: Sequence[object],
    query: str,
    limit: int,
    offset: int,
    *,
    scan_turns: bool = False,
    turns_per_chat: int = 20,
    max_chars_per_turn: int = 1000,
    diagnostic: dict[str, Any] | None = None,
    max_limit: int = 50,
) -> DomainResult[dict[str, Any]]:
    """Search one source page and expose the same typed contract to both adapters."""
    needle = str(query or "").strip()
    if not needle:
        return DomainResult.failure(
            DomainErrorCode.INVALID_ARGUMENT,
            "query is required.",
            suggested_action="Provide a title, chat ID, role, or turn-text fragment to search for.",
            verification_status="input_rejected",
        )
    if scan_turns and not hasattr(client, "read_chat"):
        return DomainResult.failure(
            DomainErrorCode.CAPABILITY_UNAVAILABLE,
            "The current Gemini Web client does not support read_chat for turn scanning.",
            suggested_action="Disable scan_turns or upgrade gemini-webapi.",
            verification_status="capability_unavailable",
        )

    items = [normalize_chat_item(chat) for chat in chats]
    page, pagination = paginate_items(items, limit, offset, max_limit=max_limit)
    observed = dict(
        diagnostic
        or {
            "source": "client_cache",
            "fetched_count": len(items),
            "has_remote_more": False,
        }
    )
    if observed.get("has_remote_more") and not pagination["has_more"]:
        pagination["has_more"] = True
        pagination["next_offset"] = pagination["offset"] + pagination["count"]

    safe_turn_limit = clamp_int(turns_per_chat, default=20, minimum=1, maximum=50)
    safe_chars = clamp_int(max_chars_per_turn, default=1000, minimum=100, maximum=4000)
    lowered = needle.lower()
    matches: list[dict[str, Any]] = []

    for item in page:
        fields: list[str] = []
        snippets: list[dict[str, Any]] = []
        if lowered in item["title"].lower():
            fields.append("title")
        if item["id"] and lowered in item["id"].lower():
            fields.append("id")

        if scan_turns and item["id"]:
            try:
                _history, turns = await read_chat_turns(
                    client,
                    item["id"],
                    safe_turn_limit,
                    safe_chars,
                )
            except Exception as error:
                snippets.append({"error": type(error).__name__})
                turns = []
            for index, turn in enumerate(turns, 1):
                if turn_matches_query(turn, needle):
                    fields.append("turn")
                    snippets.append(
                        {
                            "turn_index": index,
                            "role": turn["role"],
                            "text": truncate(turn["text"], safe_chars),
                        }
                    )

        if fields:
            match = {**item, "matched_fields": sorted(set(fields))}
            if snippets:
                match["snippets"] = snippets[:5]
            matches.append(match)

    payload = {
        "query": needle,
        "scan_turns": scan_turns,
        "scanned_count": len(page),
        "match_count": len(matches),
        **pagination,
        "matches": matches,
        "diagnostic": observed,
        "note": "正文搜索只会在 scan_turns=true 时读取当前页聊天内容。",
    }
    return DomainResult.success(
        payload,
        verification_status="observed",
        details={"source": observed.get("source") or observed.get("source_rpc") or "unknown"},
    )


async def read_chat_turns(
    client: object,
    chat_id: str,
    limit: int,
    max_chars: int,
) -> tuple[object, list[dict[str, str]]]:
    if not hasattr(client, "read_chat"):
        raise RuntimeError("当前 gemini-webapi 不支持 read_chat。")
    history = await client.read_chat(chat_id, limit=limit)  # type: ignore[attr-defined]
    turns_raw = get_attr(history, "turns", []) if history else []
    turns: list[Any] = turns_raw if isinstance(turns_raw, list) else []
    return history, [turn_to_dict(turn, max_chars) for turn in turns[:limit]]


async def export_chat_result(
    client: object,
    chat_id: str,
    limit: int,
    max_chars_per_turn: int,
    *,
    include_metadata: bool = True,
    metadata_loader: Callable[[], Awaitable[Sequence[object]]] | None = None,
    max_limit: int = 200,
) -> DomainResult[dict[str, Any]]:
    """Read one chat export and normalize its optional metadata once for both adapters."""
    normalized_chat_id = str(chat_id or "").strip()
    if not normalized_chat_id:
        return DomainResult.failure(
            DomainErrorCode.INVALID_ARGUMENT,
            "chat_id is required.",
            suggested_action="Provide the chat ID returned by a history listing or search.",
            verification_status="input_rejected",
        )
    if not hasattr(client, "read_chat"):
        return DomainResult.failure(
            DomainErrorCode.CAPABILITY_UNAVAILABLE,
            "The current Gemini Web client does not support read_chat.",
            suggested_action="Upgrade gemini-webapi or use a client profile that supports history reads.",
            verification_status="capability_unavailable",
        )

    safe_limit = clamp_int(limit, default=100, minimum=1, maximum=max_limit)
    safe_chars = clamp_int(max_chars_per_turn, default=20000, minimum=200, maximum=20000)
    history, turns = await read_chat_turns(client, normalized_chat_id, safe_limit, safe_chars)
    if not history:
        payload = chat_export_payload(normalized_chat_id, history, turns, None, safe_limit, safe_chars)
        return DomainResult.success(
            payload,
            verification_status="observed",
            details={"found": False, "source": "client_read_chat"},
        )

    metadata: dict[str, Any] | None = None
    if include_metadata:
        metadata = {"id": normalized_chat_id}
        if metadata_loader is not None:
            try:
                for chat in await metadata_loader():
                    item = normalize_chat_item(chat)
                    if item["id"] == normalized_chat_id:
                        metadata = item
                        break
            except Exception as error:
                metadata["metadata_warning"] = type(error).__name__

    payload = chat_export_payload(normalized_chat_id, history, turns, metadata, safe_limit, safe_chars)
    return DomainResult.success(
        payload,
        verification_status="observed",
        details={"found": True, "source": "client_read_chat"},
    )


# Compatibility aliases intentionally mirror the previous private helper names.
_format_timestamp = format_timestamp
_conversation_history_payload = conversation_history_payload
_truncate = truncate
_clamp_int = clamp_int
_paginate_items = paginate_items
_get_attr = get_attr
_get_chat_id = get_chat_id
_get_chat_title = get_chat_title
_chat_to_dict = chat_to_dict
_turn_to_dict = turn_to_dict
_read_chat_turns = read_chat_turns
_turn_matches_query = turn_matches_query
_chat_export_payload = chat_export_payload
_format_chat_export_markdown = format_chat_export_markdown
