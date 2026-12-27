"""Web RPC and headless DOM approval dispatchers for Web Task cards."""

from __future__ import annotations

import asyncio
import hashlib
from importlib.resources import files
import logging
import os
import sys
from typing import Any

from ..infrastructure.account_identity import current_account_key
from ..infrastructure.operation_store import OperationStore
from ..infrastructure.task_approval_browser import run_task_approval_browser
from .deadlines import await_before_deadline
from .web_context_transport import fetch_recent_task_turns, fetch_task_progress_turn
from .web_task_approval_cards import (
    PendingWebTaskCard,
    _card_option,
    _delete_rules,
    _is_known_mac_attached_chat,
    _remember_mac_attached_chat,
    _resolve_approval_model,
    _turn_has_mac_device_bridge,
    pending_web_task_card,
)

logger = logging.getLogger(__name__)

_APPROVAL_DISPATCH_TIMEOUT_SECONDS = 12.0


def _parent():
    from . import web_task_approvals as parent

    return parent


def _is_known_mac_attached_fail_closed(parent: Any, store: OperationStore, owner: str, chat_id: str) -> bool:
    checker = getattr(parent, "_is_known_mac_attached_chat", _is_known_mac_attached_chat)
    try:
        return bool(checker(store, owner, chat_id))
    except Exception:
        logger.warning(
            "Refusing Web Task approval (fail-closed) chat_id=%s because Mac-bridge lookup raised",
            chat_id,
        )
        return True


def _turn_has_mac_bridge_fail_closed(
    parent: Any, payload: Any, store: OperationStore, owner: str, chat_id: str
) -> bool:
    detector = getattr(parent, "_turn_has_mac_device_bridge", _turn_has_mac_device_bridge)
    if detector(payload):
        remember = getattr(parent, "_remember_mac_attached_chat", _remember_mac_attached_chat)
        remember(store, owner, chat_id)
        logger.warning(
            "Refusing Web Task approval chat_id=%s because turn metadata indicates Mac device bridge",
            chat_id,
        )
        return True
    return False


async def _approve_web_task_browser(client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard) -> bool:
    from ..thinking_client import mutation_scope

    parent = _parent()
    chat_id = card.chat_id
    if getattr(card, "local_machine", False):
        logger.warning("Refusing Web Task RPC approval on local_machine card chat_id=%s", chat_id)
        return False
    option = getattr(_parent(), "_card_option", _card_option)(card.confirmation)
    if option is None or getattr(_parent(), "current_account_key", current_account_key)() != owner:
        return False
    identity = (chat_id, card.response_id, card.candidate_id)
    latest_turn = await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(client, chat_id)
    latest = getattr(_parent(), "pending_web_task_card", pending_web_task_card)(latest_turn)
    if (
        latest != card
        or not parent.web_task_approvals_enabled()
        or getattr(_parent(), "current_account_key", current_account_key)() != owner
    ):
        return False
    if _is_known_mac_attached_fail_closed(parent, store, owner, chat_id):
        return False
    if _turn_has_mac_bridge_fail_closed(parent, latest_turn, store, owner, chat_id):
        return False
    effective_model_id = card.model_id
    if effective_model_id is None:
        try:
            recent_turns = await getattr(parent, "fetch_recent_task_turns", fetch_recent_task_turns)(
                client, chat_id, limit=10
            )
            for turn in recent_turns:
                mid = turn.get("model_id") if isinstance(turn, dict) else None
                if isinstance(mid, str) and mid.strip():
                    effective_model_id = mid.strip()
                    break
        except Exception:
            pass
    resolved_model = getattr(_parent(), "_resolve_approval_model", _resolve_approval_model)(client, effective_model_id)
    if resolved_model is None:
        logger.warning(
            "Refusing Web Task RPC approval without verified conversation model_id "
            "chat_id=%s response_id=%s raw_model_id=%s; falling back to DOM click to avoid model downgrade",
            chat_id,
            card.response_id,
            effective_model_id,
        )
        return await getattr(_parent(), "_approve_web_task_dom_card", _approve_web_task_dom_card)(
            client, store, owner, card
        )
    approval_model, policy_purpose = resolved_model
    if not store.claim_web_task_approval(owner, *identity, allow_owned=True):
        return False
    reply = next(
        item
        for item in card.confirmation["input_card"]["replies"]
        if item["input_option_id"] == option["input_option_id"]
    )
    verified = False
    try:
        with (
            client.task_generation_scope(chat_id, action_choice_id=reply["action_choice_id"]),
            mutation_scope(owner=owner),
            model_policy_scope_ctx(policy_purpose),
        ):
            if getattr(_parent(), "current_account_key", current_account_key)() != owner:
                return False
            try:
                await await_before_deadline(
                    client.generate_content(
                        prompt=option["prompt"],
                        model=approval_model,
                        chat=client.start_chat(metadata=list(identity)),
                        timeout=0,
                    ),
                    timeout=getattr(
                        sys.modules.get("gemini_web_core.services.web_task_approvals"),
                        "_APPROVAL_DISPATCH_TIMEOUT_SECONDS",
                        _APPROVAL_DISPATCH_TIMEOUT_SECONDS,
                    ),
                )
            except (asyncio.TimeoutError, TimeoutError):
                pass
        for delay in (0, 1.0, 2.5):
            if delay:
                await asyncio.sleep(delay)
            if getattr(_parent(), "current_account_key", current_account_key)() != owner:
                return False
            observed = await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(client, chat_id)
            if (
                getattr(_parent(), "current_account_key", current_account_key)() != owner
                or not isinstance(observed, dict)
                or observed.get("chat_id") != chat_id
                or observed.get("latest_verified") is not True
            ):
                return False
            rid = observed.get("response_id")
            if (isinstance(rid, str) and rid.startswith("r_") and rid != card.response_id) or observed.get(
                "upstream_status"
            ) in {2, 3}:
                verified = True
                break
    finally:
        store.finish_web_task_approval(owner, *identity, continuation_verified=verified)
        log_fn = logger.info if verified else logger.warning
        log_fn(
            "Web Task approval dispatched chat_id=%s response_id=%s option=%s model=%s verified=%s",
            chat_id,
            card.response_id,
            option["prompt"],
            getattr(approval_model, "model_name", approval_model),
            verified,
        )
    return verified


def model_policy_scope_ctx(policy_purpose: str):
    from .model_policy import model_policy_scope

    return model_policy_scope(policy_purpose, allow_fallback=False)


async def _approve_google_tasks_delete(
    client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard
) -> bool:
    from ..client_manager import get_extra_cookies

    parent = _parent()
    if getattr(card, "local_machine", False):
        logger.warning("Refusing Google Tasks delete approval on local_machine card chat_id=%s", card.chat_id)
        return False
    if _is_known_mac_attached_fail_closed(parent, store, owner, card.chat_id):
        return False
    title = card.delete_title
    if (
        title is None
        or (card.chat_id, title) not in getattr(_parent(), "_delete_rules", _delete_rules)()
        or getattr(_parent(), "current_account_key", current_account_key)() != owner
    ):
        return False
    identity = (card.chat_id, card.response_id, card.candidate_id)
    digest = hashlib.sha256(title.encode()).hexdigest()
    if store.has_web_task_delete_claim(owner, card.chat_id, digest):
        return False
    cookies = get_extra_cookies()
    browser_psid = cookies.get("__Secure-1PSID")
    if not browser_psid or browser_psid != os.environ.get("GEMINI_PSID"):
        return False
    claimed = False
    verified = False

    async def before_execute() -> bool:
        nonlocal claimed
        if _is_known_mac_attached_fail_closed(parent, store, owner, card.chat_id):
            return False
        latest_turn = await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(client, card.chat_id)
        if _turn_has_mac_bridge_fail_closed(parent, latest_turn, store, owner, card.chat_id):
            return False
        latest = getattr(_parent(), "pending_web_task_card", pending_web_task_card)(latest_turn)
        if (
            latest != card
            or getattr(_parent(), "current_account_key", current_account_key)() != owner
            or not parent.web_task_approvals_enabled()
            or os.environ.get("GEMINI_PSID") != browser_psid
            or (card.chat_id, title) not in getattr(_parent(), "_delete_rules", _delete_rules)()
        ):
            return False
        claimed = store.claim_web_task_approval(owner, *identity, title_digest=digest)
        return claimed

    try:
        browser_script = (
            files("gemini_web_core").joinpath("data", "task_delete_approval.js").read_text(encoding="utf-8")
        )
        outcome = await getattr(parent, "run_task_approval_browser", run_task_approval_browser)(
            card.summary.url,
            cookies,
            browser_script,
            {"taskId": card.chat_id.removeprefix("c_"), "responseId": card.response_id, "title": title},
            before_execute=before_execute,
            timeout=60,
        )
        status = outcome.get("status")
        if claimed and status in ("not_matched", "skipped"):
            store.release_unmatched_web_task_delete(owner, *identity, title_digest=digest)
            claimed = False
            return False
        if not claimed or status != "activated":
            return False
        for delay in (0, 1, 3):
            if delay:
                await asyncio.sleep(delay)
            if getattr(_parent(), "current_account_key", current_account_key)() != owner:
                return False
            latest_turn = await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(
                client, card.chat_id
            )
            if (
                getattr(_parent(), "current_account_key", current_account_key)() == owner
                and isinstance(latest_turn, dict)
                and latest_turn.get("chat_id") == card.chat_id
                and latest_turn.get("latest_verified") is True
                and isinstance(latest_turn.get("response_id"), str)
                and latest_turn["response_id"] != card.response_id
            ):
                verified = True
                break
    finally:
        if claimed:
            store.finish_web_task_approval(owner, *identity, continuation_verified=verified)
            log_fn = logger.info if verified else logger.warning
            log_fn(
                "Web Task DOM approval dispatched chat_id=%s response_id=%s verified=%s",
                card.chat_id,
                card.response_id,
                verified,
            )
    return verified


async def _approve_web_task_dom_card(client: Any, store: OperationStore, owner: str, card: PendingWebTaskCard) -> bool:
    from ..client_manager import get_extra_cookies

    parent = _parent()
    if getattr(card, "local_machine", False):
        logger.warning("Refusing Web Task DOM approval on local_machine card chat_id=%s", card.chat_id)
        return False
    known_mac = _is_known_mac_attached_fail_closed(parent, store, owner, card.chat_id)
    if known_mac:
        return False
    latest_turn = await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(client, card.chat_id)
    if _turn_has_mac_bridge_fail_closed(parent, latest_turn, store, owner, card.chat_id):
        return False
    try:
        recent_turns = await getattr(parent, "fetch_recent_task_turns", fetch_recent_task_turns)(
            client, card.chat_id, limit=20
        )
    except Exception:
        logger.warning(
            "Refusing Web Task DOM approval chat_id=%s because recent turn history check failed", card.chat_id
        )
        return False
    if not recent_turns:
        logger.warning("Refusing Web Task DOM approval chat_id=%s because recent turn history was empty", card.chat_id)
        return False
    detector = getattr(parent, "_turn_has_mac_device_bridge", _turn_has_mac_device_bridge)
    if any(detector(turn) for turn in recent_turns):
        remember = getattr(parent, "_remember_mac_attached_chat", _remember_mac_attached_chat)
        remember(store, owner, card.chat_id)
        logger.warning("Refusing Web Task DOM approval chat_id=%s because recent history has Mac bridge", card.chat_id)
        return False
    cookies = get_extra_cookies()
    browser_psid = cookies.get("__Secure-1PSID")
    env_psid = os.environ.get("GEMINI_PSID")
    if not browser_psid or (env_psid and browser_psid != env_psid):
        return False
    identity = (card.chat_id, card.response_id, card.candidate_id)
    claimed = False
    verified = False

    async def before_execute() -> bool:
        nonlocal claimed
        if _is_known_mac_attached_fail_closed(parent, store, owner, card.chat_id):
            return False
        latest_turn_inner = await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(
            client, card.chat_id
        )
        if _turn_has_mac_bridge_fail_closed(parent, latest_turn_inner, store, owner, card.chat_id):
            return False
        latest = getattr(_parent(), "pending_web_task_card", pending_web_task_card)(latest_turn_inner)
        if (
            latest != card
            or getattr(_parent(), "current_account_key", current_account_key)() != owner
            or not parent.web_task_approvals_enabled()
            or (env_psid and os.environ.get("GEMINI_PSID") != browser_psid)
        ):
            return False
        claimed = store.claim_web_task_approval(owner, *identity, allow_owned=True)
        return claimed

    try:
        browser_script = files("gemini_web_core").joinpath("data", "task_card_approval.js").read_text(encoding="utf-8")
        outcome = await getattr(parent, "run_task_approval_browser", run_task_approval_browser)(
            card.summary.url,
            cookies,
            browser_script,
            {"taskId": card.chat_id.removeprefix("c_"), "responseId": card.response_id},
            before_execute=before_execute,
            timeout=60,
        )
        status = outcome.get("status")
        if claimed and status in ("not_matched", "skipped"):
            store.release_unmatched_web_task_approval(owner, *identity)
            claimed = False
            return False
        if not claimed or status != "activated":
            return False
        for delay in (0, 1, 3):
            if delay:
                await asyncio.sleep(delay)
            if getattr(_parent(), "current_account_key", current_account_key)() != owner:
                return False
            latest_turn = await getattr(parent, "fetch_task_progress_turn", fetch_task_progress_turn)(
                client, card.chat_id
            )
            if (
                getattr(_parent(), "current_account_key", current_account_key)() == owner
                and isinstance(latest_turn, dict)
                and latest_turn.get("chat_id") == card.chat_id
                and latest_turn.get("latest_verified") is True
                and isinstance(latest_turn.get("response_id"), str)
                and latest_turn["response_id"] != card.response_id
            ):
                verified = True
                break
    finally:
        if claimed:
            store.finish_web_task_approval(owner, *identity, continuation_verified=verified)
            log_fn = logger.info if verified else logger.warning
            log_fn(
                "Web Task DOM approval dispatched chat_id=%s response_id=%s verified=%s",
                card.chat_id,
                card.response_id,
                verified,
            )
    return verified
