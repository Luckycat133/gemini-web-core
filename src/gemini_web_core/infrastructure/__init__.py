"""Infrastructure adapters for unstable upstream Gemini Web contracts."""

from __future__ import annotations

import importlib
from typing import Any

_LAZY_EXPORTS: dict[str, str] = {
    "ACCOUNT_GATE_CODES": "bard_error_codes",
    "ACTIVITY_REQUIRED_CODES": "bard_error_codes",
    "ALL_KNOWN_BARD_ERROR_CODES": "bard_error_codes",
    "AUTH_EXPIRED_CODES": "bard_error_codes",
    "BARD_ERROR_NAMES": "bard_error_codes",
    "BardErrorClassification": "bard_error_codes",
    "QUOTA_EXHAUSTED_CODES": "bard_error_codes",
    "REMY_RUNTIME_ERROR_CODES": "bard_error_codes",
    "SESSION_EVICT_CODES": "bard_error_codes",
    "THROTTLE_OVERLOAD_CODES": "bard_error_codes",
    "TRANSIENT_SERVICE_CODES": "bard_error_codes",
    "classify_bard_error_code": "bard_error_codes",
    "extract_bard_error_code": "bard_error_codes",
    "strip_traceback_code_lines": "bard_error_codes",
    "chrome_user_data_dir": "cdp_cookie_fallback",
    "fetch_gemini_cookies_via_cdp": "cdp_cookie_fallback",
    "find_devtools_active_port": "cdp_cookie_fallback",
    "resolve_cdp_http_url": "cdp_cookie_fallback",
    "SHAPE_VERSION": "drift_canary",
    "broken_since": "drift_canary",
    "shape_of": "drift_canary",
    "abort_generation": "extended_rpcs",
    "batch_delete_conversations_rpc": "extended_rpcs",
    "build_create_custom_gem_payload": "extended_rpcs",
    "create_custom_gem": "extended_rpcs",
    "get_artifact_version": "extended_rpcs",
    "get_storage_quota": "extended_rpcs",
    "list_artifact_versions": "extended_rpcs",
    "list_controlling_devices": "extended_rpcs",
    "list_custom_mcp_servers": "extended_rpcs",
    "list_registered_devices": "extended_rpcs",
    "search_conversations": "extended_rpcs",
    "parse_flow_music_supabase_cookies": "flow_music_cookie_sync",
    "resolve_flow_music_auth_path": "flow_music_cookie_sync",
    "sync_flow_music_cookies_from_chrome": "flow_music_cookie_sync",
    "redact_mapping": "redaction",
    "redact_text": "redaction",
    "RPC_CONTRACTS": "rpc_contracts",
    "WEB_FEATURE_PROBE_CONTRACTS": "rpc_contracts",
    "WEB_FEATURE_PROBE_KEYS": "rpc_contracts",
    "WEB_FEATURE_PROBES": "rpc_contracts",
    "RPCContract": "rpc_contracts",
    "RawRPCData": "rpc_contracts",
    "execute_contract": "rpc_contracts",
    "get_contract": "rpc_contracts",
    "get_probe": "rpc_contracts",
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
