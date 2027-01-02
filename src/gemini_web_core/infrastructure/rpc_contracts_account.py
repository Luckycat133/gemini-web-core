"""Account, notebook, task, and feature probe RPC contract registry."""

from __future__ import annotations

from collections.abc import Callable as Callable, Mapping
from types import MappingProxyType
from typing import Any, Literal as Literal

from .rpc_contracts_payloads import (  # noqa: F401
    RPCMode as RPCMode,
    RPCStability as RPCStability,
    PayloadBuilder as PayloadBuilder,
    RawRPCData as RawRPCData,
    RPCContract as RPCContract,
    GraphQLReadContract as GraphQLReadContract,
    GRAPHQL_READ_CONTRACTS as GRAPHQL_READ_CONTRACTS,
    _compact as _compact,
    _fixed as _fixed,
    _conversation_payload as _conversation_payload,
    _rename_chat_payload as _rename_chat_payload,
    _pin_chat_payload as _pin_chat_payload,
    _remy_goals_payload as _remy_goals_payload,
    _native_notebooks_payload as _native_notebooks_payload,
    _notebook_chats_payload as _notebook_chats_payload,
    _move_chat_payload as _move_chat_payload,
    _scheduled_get_payload as _scheduled_get_payload,
    _scheduled_daily_payload as _scheduled_daily_payload,
    _scheduled_delete_payload as _scheduled_delete_payload,
    _music_chat_payload as _music_chat_payload,
    _research_chat_payload as _research_chat_payload,
    _research_chat_plan_payload as _research_chat_plan_payload,
    _task_id_payload as _task_id_payload,
    _task_metadata_update_payload as _task_metadata_update_payload,
    _single_turn_payload as _single_turn_payload,
    _browser_identity as _browser_identity,
    _browser_offer_payload as _browser_offer_payload,
    _browser_ice_payload as _browser_ice_payload,
    _task_page_payload as _task_page_payload,
    _preference_list_payload as _preference_list_payload,
    _preference_update_payload as _preference_update_payload,
    _preference_catalog_payload as _preference_catalog_payload,
    _preference_revoke_payload as _preference_revoke_payload,
    _contract as _contract,
    _remy_proto as _remy_proto,
    _remy_id_payload as _remy_id_payload,
    _remy_encode_timestamp as _remy_encode_timestamp,
    _remy_encode_trigger as _remy_encode_trigger,
    build_remy_schedule_create as build_remy_schedule_create,
    build_remy_schedule_update as build_remy_schedule_update,
    _managed_skill_get_payload as _managed_skill_get_payload,
    _managed_skill_save_payload as _managed_skill_save_payload,
    _managed_skill_enable_payload as _managed_skill_enable_payload,
    _custom_gems_payload as _custom_gems_payload,
    _notebook_admin_create_payload as _notebook_admin_create_payload,
    _notebook_admin_get_payload as _notebook_admin_get_payload,
    _notebook_admin_source_create_payload as _notebook_admin_source_create_payload,
    _notebook_admin_source_url_create_payload as _notebook_admin_source_url_create_payload,
    _notebook_admin_source_file_create_payload as _notebook_admin_source_file_create_payload,
    _notebook_admin_source_delete_payload as _notebook_admin_source_delete_payload,
)

from .rpc_contracts_account_data_a import ACCOUNT_CONTRACT_PART_A as ACCOUNT_CONTRACT_PART_A
from .rpc_contracts_account_data_b import ACCOUNT_CONTRACT_PART_B as ACCOUNT_CONTRACT_PART_B

_CONTRACT_LIST = [*ACCOUNT_CONTRACT_PART_A, *ACCOUNT_CONTRACT_PART_B]


RPC_CONTRACTS: Mapping[str, RPCContract] = MappingProxyType({contract.key: contract for contract in _CONTRACT_LIST})

# These are the read-only probes exposed by the existing account/capability
# tools.  Mutation and parameterized contracts stay registry-only.
WEB_FEATURE_PROBE_KEYS = (
    "history.recent",
    "history.pinned",
    "history.remy_goals",
    "library.index",
    "library.assets",
    "library.locale_capabilities",
    "notebooks.list",
    "sharing.public_links",
    "sharing.state",
    "sharing.preferences",
    "usage.quota",
    "usage.model_state",
    "personalization.state",
    "personalization.preferences",
    "personalization.labels",
    "import.memory_state",
    "scheduled.registry",
    "scheduled.state",
    "scheduled.active",
    "scheduled.inactive",
    "tool_modes.status",
)
WEB_FEATURE_PROBE_CONTRACTS: tuple[RPCContract, ...] = tuple(RPC_CONTRACTS[key] for key in WEB_FEATURE_PROBE_KEYS)
WEB_FEATURE_PROBES: tuple[dict[str, str], ...] = tuple(contract.as_probe() for contract in WEB_FEATURE_PROBE_CONTRACTS)


def get_contract(key: str) -> RPCContract:
    try:
        return RPC_CONTRACTS[key]
    except KeyError as exc:
        raise KeyError(f"Unknown Gemini Web RPC contract: {key}") from exc


def get_probe(surface: str, name: str) -> dict[str, str]:
    for probe in WEB_FEATURE_PROBES:
        if probe["surface"] == surface and probe["name"] == name:
            return dict(probe)
    raise KeyError(f"Unknown Gemini Web probe: {surface}.{name}")


async def execute_contract(
    client: Any,
    contract_key: str,
    *,
    source_path: str | None = None,
    retry_count: int | None = None,
    **payload_arguments: Any,
) -> Any:
    contract = get_contract(contract_key)
    resolved_path = source_path or contract.source_path
    options: dict[str, Any] = {"source_path": resolved_path, "close_on_error": False}
    if retry_count is not None:
        options["current_retry"] = retry_count
    return await client._batch_execute(
        [RawRPCData(contract.rpc_id, contract.build_payload(**payload_arguments))],
        **options,
    )
