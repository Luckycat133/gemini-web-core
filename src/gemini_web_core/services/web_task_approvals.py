"""Facade for Web Task approval configuration, watcher, dispatch actions, and watch loop."""

import asyncio as asyncio  # noqa: F401
import logging
import sys as sys  # noqa: F401
import time as time  # noqa: F401

from ..client_manager import get_extra_cookies as get_extra_cookies  # noqa: F401
from ..domain.web_tasks import TASK_STATUS_INPUT_REQUIRED as TASK_STATUS_INPUT_REQUIRED  # noqa: F401
from ..infrastructure.account_identity import current_account_key as current_account_key  # noqa: F401
from ..infrastructure.macos_ax import (  # noqa: F401
    native_macos_ax_available as native_macos_ax_available,
    run_native_ax_tool as run_native_ax_tool,
)
from ..infrastructure.operation_store import OperationStore as OperationStore  # noqa: F401
from ..infrastructure.task_confirmation import prefer_conversation_allow as prefer_conversation_allow  # noqa: F401
from .model_policy import model_policy_scope as model_policy_scope  # noqa: F401
from .web_context_transport import (  # noqa: F401
    fetch_recent_task_turns as fetch_recent_task_turns,
    fetch_task_metadata_page as fetch_task_metadata_page,
    fetch_task_progress_turn as fetch_task_progress_turn,
)
from .web_task_approval_actions import (  # noqa: F401
    _APPROVAL_DISPATCH_TIMEOUT_SECONDS as _APPROVAL_DISPATCH_TIMEOUT_SECONDS,
    _CUA_SESSION as _CUA_SESSION,
    _MAC_APP_AX_BUSY as _MAC_APP_AX_BUSY,
    _MAC_APP_AX_LOCKS as _MAC_APP_AX_LOCKS,
    _MAC_APPROVAL_QUERY as _MAC_APPROVAL_QUERY,
    _MAC_AX_MAX_ELEMENTS as _MAC_AX_MAX_ELEMENTS,
    _MAC_AX_TIMEOUT_MS as _MAC_AX_TIMEOUT_MS,
    _MAC_LOCAL_CARD_QUERY as _MAC_LOCAL_CARD_QUERY,
    _MAC_MAX_UNVERIFIED_RETRIES as _MAC_MAX_UNVERIFIED_RETRIES,
    _MAC_NEEDS_ATTENTION_RE as _MAC_NEEDS_ATTENTION_RE,
    _MAC_RETRY_COOLDOWN_SECONDS as _MAC_RETRY_COOLDOWN_SECONDS,
    _MAC_STATE_LOCK as _MAC_STATE_LOCK,
    _MAC_UNVERIFIED_RETRIES as _MAC_UNVERIFIED_RETRIES,
    _MAC_UNVERIFIED_RETRY_ENABLED as _MAC_UNVERIFIED_RETRY_ENABLED,
    _MAC_UNVERIFIED_RETRY_OWNER as _MAC_UNVERIFIED_RETRY_OWNER,
    _approve_google_tasks_delete as _approve_google_tasks_delete,
    _approve_mac_gemini_app_card as _approve_mac_gemini_app_card,
    _approve_mac_gemini_app_card_locked as _approve_mac_gemini_app_card_locked,
    _approve_mac_gemini_app_unauthenticated_fallback as _approve_mac_gemini_app_unauthenticated_fallback,
    _approve_mac_gemini_app_unauthenticated_fallback_impl as _approve_mac_gemini_app_unauthenticated_fallback_impl,
    _approve_mac_gemini_app_unparsed_task as _approve_mac_gemini_app_unparsed_task,
    _approve_web_task_browser as _approve_web_task_browser,
    _approve_web_task_dom_card as _approve_web_task_dom_card,
    _cua_driver_bin as _cua_driver_bin,
    _extract_window_conversation_title as _extract_window_conversation_title,
    _find_local_mac_app_approval_button as _find_local_mac_app_approval_button,
    _find_mac_app_approval_button as _find_mac_app_approval_button,
    _mac_app_ax_lock as _mac_app_ax_lock,
    _mac_gemini_app_is_frontmost as _mac_gemini_app_is_frontmost,
    _mac_sidebar_title_matches as _mac_sidebar_title_matches,
    _parse_ax_buttons as _parse_ax_buttons,
    _parse_sidebar_conversations as _parse_sidebar_conversations,
    _press_mac_unparsed_card as _press_mac_unparsed_card,
    _prune_retry_map as _prune_retry_map,
    _query_mac_approval_button as _query_mac_approval_button,
    _restore_mac_tab as _restore_mac_tab,
    _run_cua_tool as _run_cua_tool,
    _unparsed_mac_task as _unparsed_mac_task,
    mac_app_ax_backend_status as mac_app_ax_backend_status,
    run_task_approval_browser as run_task_approval_browser,
)
from .web_task_approval_cards import (  # noqa: F401
    _DELETE_RULES_ENV as _DELETE_RULES_ENV,
    _KNOWN_MAC_ATTACHED_CHATS as _KNOWN_MAC_ATTACHED_CHATS,
    _LOGGED_MAC_REFUSALS as _LOGGED_MAC_REFUSALS,
    _MAC_DESKTOP_CLIENT_ORIGIN as _MAC_DESKTOP_CLIENT_ORIGIN,
    _MAC_REFUSALS_LOCK as _MAC_REFUSALS_LOCK,
    _TASK_CHAT_ID as _TASK_CHAT_ID,
    PendingWebTaskCard as PendingWebTaskCard,
    _card_option as _card_option,
    _delete_rules as _delete_rules,
    _delete_title as _delete_title,
    _is_known_mac_attached_chat as _is_known_mac_attached_chat,
    _is_local_machine_card as _is_local_machine_card,
    _is_sandbox_command_card as _is_sandbox_command_card,
    _remember_mac_attached_chat as _remember_mac_attached_chat,
    _resolve_approval_model as _resolve_approval_model,
    _turn_has_mac_device_bridge as _turn_has_mac_device_bridge,
    extract_subagent_task_ids as extract_subagent_task_ids,
    pending_web_task_card as pending_web_task_card,
)
from .web_task_approval_watcher import WebTaskApprovalWatcher as WebTaskApprovalWatcher  # noqa: F401
from .web_task_approvals_config import (  # noqa: F401
    _ACTIVE_BURST_APPROVAL_POLL_SECONDS as _ACTIVE_BURST_APPROVAL_POLL_SECONDS,
    _ACTIVE_REQUEST_PROBE as _ACTIVE_REQUEST_PROBE,
    _DEFAULT_APPROVAL_POLL_SECONDS as _DEFAULT_APPROVAL_POLL_SECONDS,
    _GATEWAY_PROBE_CACHE as _GATEWAY_PROBE_CACHE,
    _GATEWAY_PROBE_CACHE_LOCK as _GATEWAY_PROBE_CACHE_LOCK,
    _GATEWAY_PROBE_CACHE_TTL_SECONDS as _GATEWAY_PROBE_CACHE_TTL_SECONDS,
    _IDLE_APPROVAL_POLL_SECONDS as _IDLE_APPROVAL_POLL_SECONDS,
    _PREFER_CONVERSATION_ALLOW_OVERRIDE as _PREFER_CONVERSATION_ALLOW_OVERRIDE,
    _REAL_WALL_TIME as _REAL_WALL_TIME,
    _RECENT_COMPLETED_SUBAGENT_SCAN_LIMIT as _RECENT_COMPLETED_SUBAGENT_SCAN_LIMIT,
    _SUBAGENT_PARENT_SCAN_LIMIT as _SUBAGENT_PARENT_SCAN_LIMIT,
    _WATCHER_MAX_BACKOFF_SECONDS as _WATCHER_MAX_BACKOFF_SECONDS,
    _WATCHER_RATE_LIMIT_MAX_BACKOFF_SECONDS as _WATCHER_RATE_LIMIT_MAX_BACKOFF_SECONDS,
    _WATCHER_RECOVERY_FAILURE_THRESHOLD as _WATCHER_RECOVERY_FAILURE_THRESHOLD,
    _WATCHER_SCAN_TIMEOUT_SECONDS as _WATCHER_SCAN_TIMEOUT_SECONDS,
    _WEB_APPROVAL_TELEMETRY as _WEB_APPROVAL_TELEMETRY,
    _WEB_APPROVAL_TELEMETRY_LOCK as _WEB_APPROVAL_TELEMETRY_LOCK,
    _WEB_TASK_APPROVALS_OVERRIDE as _WEB_TASK_APPROVALS_OVERRIDE,
    _YIELD_TO_LOCAL_GATEWAY as _YIELD_TO_LOCAL_GATEWAY,
    _approval_poll_seconds as _approval_poll_seconds,
    _has_active_gateway_requests as _has_active_gateway_requests,
    _local_gateway_running_async as _local_gateway_running_async,
    local_gateway_running as local_gateway_running,
    mac_app_approvals_enabled as mac_app_approvals_enabled,
    mac_app_restore_tab_enabled as mac_app_restore_tab_enabled,
    register_active_request_probe as register_active_request_probe,
    set_task_prefer_conversation_allow as set_task_prefer_conversation_allow,
    set_web_task_approvals_enabled as set_web_task_approvals_enabled,
    task_auto_approve_enabled as task_auto_approve_enabled,
    web_task_approval_status_snapshot as web_task_approval_status_snapshot,
    web_task_approvals_enabled as web_task_approvals_enabled,
)
from .web_task_approvals_watch import (  # noqa: F401
    _ApprovalConnection as _ApprovalConnection,
    watch_web_task_approvals as watch_web_task_approvals,
)

logger = logging.getLogger(__name__)
