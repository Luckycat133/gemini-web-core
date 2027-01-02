"""Gemini Web MCP package metadata and dependency compatibility boundary."""

from __future__ import annotations

from typing import Any

DISTRIBUTION_NAME = "gemini-web-core"
_ALIASES_INSTALLED = False


def _install_gemini_webapi_compatibility_aliases() -> None:
    """Normalize supported ``gemini-webapi`` private enum renames.

    ``gemini-webapi`` 2.1 renamed ``GRPC.READ_CHAT`` to
    ``GRPC.LIST_CONVERSATION_TURNS`` without changing the observed RPC.  Some
    compatibility recovery paths still consume the older attribute name.  Keep
    the alias at the dependency boundary so those paths support both tested
    upstream minor lines without copying a private RPC id into each caller.
    """
    global _ALIASES_INSTALLED
    if _ALIASES_INSTALLED:
        return
    try:
        from gemini_webapi.constants import GRPC
    except ImportError:
        return

    read_chat = getattr(GRPC, "READ_CHAT", None)
    list_turns = getattr(GRPC, "LIST_CONVERSATION_TURNS", None)
    if read_chat is None and list_turns is not None:
        setattr(GRPC, "READ_CHAT", list_turns)
    elif list_turns is None and read_chat is not None:
        setattr(GRPC, "LIST_CONVERSATION_TURNS", read_chat)
    _ALIASES_INSTALLED = True


def __getattr__(name: str) -> Any:
    if name == "__version__":
        from importlib.metadata import PackageNotFoundError, version

        try:
            ver = version(DISTRIBUTION_NAME)
        except PackageNotFoundError:
            ver = "0+unknown"
        globals()["__version__"] = ver
        return ver
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*globals().keys(), "__version__"})


__all__ = ["DISTRIBUTION_NAME", "__version__"]
