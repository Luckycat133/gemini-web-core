"""Web RPC and headless DOM approval dispatchers for Web Task cards."""

from __future__ import annotations

import logging

from .web_task_approval_actions import (  # noqa: F401
    _approve_google_tasks_delete,
    _approve_web_task_browser,
    _approve_web_task_dom_card,
    _is_known_mac_attached_fail_closed,
    _parent,
    _turn_has_mac_bridge_fail_closed,
    model_policy_scope_ctx,
)

logger = logging.getLogger(__name__)

_APPROVAL_DISPATCH_TIMEOUT_SECONDS = 12.0
