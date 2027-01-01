"""Verified chat deletion and exact absence read-back helpers for history service."""

from __future__ import annotations

from collections.abc import Callable
import sqlite3
import sys
from typing import Any

from ..domain import DomainErrorCode, DomainResult, DomainWarning, OperationState
from ..infrastructure.account_identity import current_account_key
from ..infrastructure.rpc_contracts import execute_contract, get_contract
from ..infrastructure.rpc_parsers import parse_contract_body, parse_rpc_envelope


def _hist_attr(name: str, default: Any) -> Any:
    mod = sys.modules.get("gemini_web_core.services.history")
    return getattr(mod, name, default) if mod is not None else default


def _deletion_payload(chat_id: str, deleted: bool | None, status: str, source: str | None) -> dict[str, Any]:
    return {
        "chat_id": chat_id,
        "delete_requested": True,
        "deleted": deleted,
        "verification": {"status": status, "source": source},
    }


async def delete_chat_result(
    client: object,
    chat_id: str,
    *,
    expected_account: str | None = None,
    account_key_provider: Callable[[], str | None] | None = None,
    reconcile_owned_cleanup: bool = False,
) -> DomainResult[dict[str, Any]]:
    """Request deletion and distinguish accepted work from positive read-back evidence."""
    provider = account_key_provider or _hist_attr("current_account_key", current_account_key)
    normalized_chat_id = str(chat_id or "").strip()
    if not normalized_chat_id:
        return DomainResult.failure(
            DomainErrorCode.INVALID_ARGUMENT,
            "chat_id is required.",
            suggested_action="Provide the chat ID returned by a history listing or search.",
            verification_status="input_rejected",
        )
    if not hasattr(client, "delete_chat"):
        return DomainResult.failure(
            DomainErrorCode.CAPABILITY_UNAVAILABLE,
            "The current Gemini Web client does not support delete_chat.",
            suggested_action="Upgrade gemini-webapi or use a client profile that supports chat deletion.",
            verification_status="capability_unavailable",
        )

    owner = expected_account or provider()

    def account_failure() -> DomainResult[dict[str, Any]]:
        return DomainResult.failure(
            DomainErrorCode.AUTH_REQUIRED,
            "Gemini account changed or is unavailable.",
            verification_status="account_mismatch",
        )

    if not owner or provider() != owner:
        return account_failure()
    from ..thinking_client import mutation_scope

    try:
        with mutation_scope(owner=owner, account_key_provider=provider):
            await client.delete_chat(normalized_chat_id)  # type: ignore[attr-defined]
    except Exception:
        if provider() != owner:
            return account_failure()
        raise
    if provider() != owner:
        return account_failure()
    if not hasattr(client, "_batch_execute"):
        return DomainResult.success(
            _deletion_payload(normalized_chat_id, None, "not_available", None),
            operation_state=OperationState.ACCEPTED,
            verification_status="not_available",
            details={"source": "client_delete_chat"},
        )

    observe_fn = _hist_attr("observe_chat_absence", observe_chat_absence)
    try:
        absent, observation_details = await observe_fn(
            client, normalized_chat_id, expected_account=owner, account_key_provider=provider
        )
        if provider() != owner:
            return account_failure()
    except Exception as error:
        if provider() != owner:
            return account_failure()
        return DomainResult.failure(
            DomainErrorCode.VERIFICATION_FAILED,
            "The chat deletion request returned, but read-back verification failed.",
            data=_deletion_payload(normalized_chat_id, None, "read_back_error", "history.exact"),
            retryable=True,
            suggested_action="Read the chat again before retrying deletion.",
            verification_status="read_back_error",
            details={"source": "history.exact", "error_type": type(error).__name__},
        )

    if absent is None:
        return DomainResult.success(
            _deletion_payload(normalized_chat_id, None, "not_available", "history.exact"),
            operation_state=OperationState.ACCEPTED,
            verification_status="not_available",
            details=observation_details,
        )

    if absent:
        warnings: tuple[DomainWarning, ...] = ()
        if reconcile_owned_cleanup:
            from ..client_wrapper import _cleanup_manager

            try:
                _cleanup_manager.record_explicit_verified_absence(normalized_chat_id, expected_account=owner)
            except (OSError, sqlite3.Error):
                warnings = (
                    DomainWarning(
                        code="cleanup_ledger_unverified",
                        message="The chat is absent, but its local cleanup ledger could not be updated.",
                    ),
                )
        return DomainResult.success(
            _deletion_payload(normalized_chat_id, True, "verified_absent", "history.exact"),
            verification_status="verified_absent",
            details=observation_details,
            warnings=warnings,
        )

    return DomainResult.failure(
        DomainErrorCode.VERIFICATION_FAILED,
        "The chat is still readable after the deletion request.",
        data=_deletion_payload(normalized_chat_id, False, "still_present", "history.exact"),
        retryable=True,
        suggested_action="Retry later or inspect the chat before issuing another deletion request.",
        verification_status="still_present",
        details=observation_details,
    )


async def observe_chat_absence(
    client: object,
    chat_id: str,
    *,
    expected_account: str | None = None,
    account_key_provider: Callable[[], str | None] | None = None,
) -> tuple[bool | None, dict[str, Any]]:
    """Verify an exact conversation independently of recent, pinned or Notebook lists."""
    provider = account_key_provider or _hist_attr("current_account_key", current_account_key)
    if expected_account and provider() != expected_account:
        raise PermissionError("Gemini account changed or is unavailable.")
    if not hasattr(client, "_batch_execute"):
        return None, {"source": None, "complete": False, "reason": "batch_execute_unavailable"}

    contract = _hist_attr("get_contract", get_contract)("history.exact")
    response = await _hist_attr("execute_contract", execute_contract)(client, contract.key, chat_id=chat_id, limit=1)
    if expected_account and provider() != expected_account:
        raise PermissionError("Gemini account changed or is unavailable.")
    if getattr(response, "status_code", None) != 200:
        raise RuntimeError("Exact conversation read-back failed its HTTP status check.")

    envelope = parse_rpc_envelope(str(getattr(response, "text", "") or ""), contract.rpc_id)
    details = {"source": contract.key, "source_rpc": contract.rpc_id, "complete": True}
    if envelope.parsed and envelope.reject_code == 5 and not envelope.bodies:
        return True, details
    if not envelope.parsed or envelope.reject_code is not None or len(envelope.bodies) != 1:
        raise RuntimeError("Exact conversation read-back did not return a usable RPC envelope.")

    parsed = parse_contract_body(contract, envelope.bodies[0], chat_id=chat_id)
    if parsed.status == "success":
        return False, details
    if parsed.status == "empty":
        return None, {**details, "complete": False, "reason": "empty_turns"}
    raise RuntimeError("Exact conversation read-back changed shape.")
