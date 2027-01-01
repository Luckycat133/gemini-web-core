"""Compatibility adapters and DTO helpers for client_wrapper."""

from __future__ import annotations

import inspect
import logging
from collections.abc import Mapping
from functools import wraps
from typing import Any, Dict, Optional, Self

from .domain import CleanupObservation
from .session_manager import SessionData

logger = logging.getLogger("gemini_web_core.client_wrapper")


class _AttributeMapping(dict[str, Any]):
    """Keep mapping semantics while exposing fields to legacy attribute readers."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _adapt_history_value(value: Any) -> Any:
    """Recursively adapt mapping-backed history values without changing objects."""

    if isinstance(value, _AttributeMapping):
        return value
    if isinstance(value, Mapping):
        return _AttributeMapping({key: _adapt_history_value(item) for key, item in value.items()})
    if isinstance(value, list):
        return [_adapt_history_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_adapt_history_value(item) for item in value)
    return value


def _install_history_compatibility(client: Any) -> Any:
    """Normalize only history-return values while preserving the client identity."""

    if getattr(client, "_gemini_mcp_history_compatible", False):
        return client

    list_chats = getattr(client, "list_chats", None)
    if callable(list_chats):

        @wraps(list_chats)
        def list_chats_compatible(*args: Any, **kwargs: Any) -> Any:
            return _adapt_history_value(list_chats(*args, **kwargs))

        try:
            setattr(client, "list_chats", list_chats_compatible)
        except (AttributeError, TypeError):
            logger.debug("Could not install list_chats mapping compatibility on %s", type(client).__name__)

    read_chat = getattr(client, "read_chat", None)
    if callable(read_chat):

        @wraps(read_chat)
        async def read_chat_compatible(*args: Any, **kwargs: Any) -> Any:
            result = read_chat(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            return _adapt_history_value(result)

        try:
            setattr(client, "read_chat", read_chat_compatible)
        except (AttributeError, TypeError):
            logger.debug("Could not install read_chat mapping compatibility on %s", type(client).__name__)

    try:
        setattr(client, "_gemini_mcp_history_compatible", True)
    except (AttributeError, TypeError):
        pass
    return client


class ScheduledCleanupChatId(str):
    """String-compatible chat ID carrying its structured scheduling evidence."""

    cleanup_observation: CleanupObservation

    def __new__(
        cls,
        value: str,
        observation: CleanupObservation,
    ) -> Self:
        instance = super().__new__(cls, value)
        instance.cleanup_observation = observation
        return instance


def _session_data_to_dict(data: Optional[SessionData]) -> Optional[Dict[str, Any]]:
    """将 SessionData 转换为字典以保持向后兼容"""
    if data is None:
        return None
    return {
        "session": data.session,
        "session_id": data.session_id,
        "model": data.model,
        "thinking_level": data.thinking_level,
        "learning_mode": data.learning_mode,
        "temporary": data.temporary,
        "created_at": data.created_at,
        "updated_at": data.updated_at,
        "upstream_chat_id": data.upstream_chat_id,
        "retain_chat": data.retain_chat,
        "delete_after_seconds": data.delete_after_seconds,
        "lifecycle_state": data.lifecycle_state.value,
    }
