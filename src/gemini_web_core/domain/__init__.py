"""Typed domain contracts shared by services and MCP adapters."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, str] = {
    "Artifact": "artifacts",
    "ArtifactKind": "artifacts",
    "ArtifactResultData": "artifacts",
    "ArtifactState": "artifacts",
    "ArtifactVerification": "artifacts",
    "ArtifactVerificationStatus": "artifacts",
    "CleanupObservation": "conversations",
    "CleanupState": "conversations",
    "ConversationLifecycleMetadata": "conversations",
    "SessionLifecycleState": "conversations",
    "StreamChunkSemantics": "conversations",
    "StreamCollectionMetadata": "conversations",
    "StreamDelivery": "conversations",
    "cleanup_observation_for_policy": "conversations",
    "is_valid_remote_chat_id": "conversations",
    "LongOperationData": "operations",
    "DomainError": "results",
    "DomainErrorCode": "results",
    "DomainResult": "results",
    "DomainWarning": "results",
    "InlineMediaArtifactData": "results",
    "OperationState": "results",
    "ResultMeta": "results",
    "new_diagnostic_id": "results",
    "new_operation_id": "results",
    "new_request_id": "results",
    "result_from_exception": "results",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod = importlib.import_module(f".{module_name}", __name__)
    value = getattr(mod, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals().keys(), *_LAZY_EXPORTS.keys()})


__all__ = sorted(_LAZY_EXPORTS.keys())
