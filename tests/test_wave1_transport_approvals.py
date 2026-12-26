"""Wave 1 split verification: typed error, re-exports, and monkeypatch safety."""

from __future__ import annotations

import asyncio
import inspect

import pytest

from gemini_web_core.services import process_session_protocol as psp
from gemini_web_core.services import process_session_transport as pst
from gemini_web_core.services import web_task_approval_actions as wtaa
from gemini_web_core.services import web_task_approval_web as wtaw
from gemini_web_core.services import web_task_approval_cards as wtac
from gemini_web_core.services import web_task_approvals as wta


def test_process_session_empty_output_error_hierarchy_and_export() -> None:
    assert issubclass(pst.ProcessSessionEmptyOutputError, RuntimeError)
    assert pst.ProcessSessionEmptyOutputError is psp.ProcessSessionEmptyOutputError
    err = pst.ProcessSessionEmptyOutputError("processSession stream completed without output")
    assert str(err) == "processSession stream completed without output"


def test_protocol_and_approval_reexports() -> None:
    for sym in (
        "GEMINI_ORIGIN",
        "PROCESS_SESSION_URL",
        "PS_CONTINUATION_PREFIX",
        "ProcessSessionAuthError",
        "ProcessSessionFile",
        "ProcessSessionAttachmentError",
        "ProcessSessionAttachmentScopeChanged",
        "ProcessSessionUncertainError",
        "ProcessSessionEmptyOutputError",
        "ProcessSessionContinuationRejectedError",
        "ProcessSessionFrame",
        "ProcessSessionChunk",
        "pb_varint",
        "pb_bytes",
        "pb_str",
        "iter_pb_fields",
        "compute_sapisidhash_header",
        "extract_process_session_api_key",
        "extract_process_session_server_token",
        "build_process_session_headers",
        "build_ext525_header",
        "build_init_frame",
        "build_prompt_frame",
        "build_end_frame",
        "drain_webchannel_batches",
        "parse_process_session_frame",
    ):
        assert getattr(pst, sym) is getattr(psp, sym)

    for sym in (
        "PendingWebTaskCard",
        "pending_web_task_card",
        "extract_subagent_task_ids",
        "_delete_rules",
        "_card_option",
        "_resolve_approval_model",
        "_is_sandbox_command_card",
        "_remember_mac_attached_chat",
        "_is_known_mac_attached_chat",
        "_turn_has_mac_device_bridge",
    ):
        assert getattr(wta, sym) is getattr(wtac, sym)

    for sym in (
        "mac_app_ax_backend_status",
        "_approve_web_task_browser",
        "_approve_google_tasks_delete",
        "_approve_web_task_dom_card",
        "_approve_mac_gemini_app_card",
        "_approve_mac_gemini_app_unparsed_task",
        "_approve_mac_gemini_app_unauthenticated_fallback",
        "_run_cua_tool",
        "_query_mac_approval_button",
    ):
        assert getattr(wta, sym) is getattr(wtaa, sym)


def test_monkeypatch_safety_web_task_approvals(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []

    monkeypatch.setattr(wta, "current_account_key", lambda: "owner")
    monkeypatch.setattr(wta, "web_task_approvals_enabled", lambda: called.append("enabled") or False)
    monkeypatch.setattr(wta, "_card_option", lambda _c: {"input_option_id": "opt1", "prompt": "Allow"})
    monkeypatch.setattr(wta, "fetch_task_progress_turn", lambda *_a, **_kw: asyncio.sleep(0, result=None))
    card = wtac.PendingWebTaskCard(
        chat_id="c_0123456789abcdef",
        response_id="r_1",
        candidate_id="rc_1",
        confirmation={
            "input_card": {"replies": [{"input_option_id": "opt1", "action_choice_id": None}]},
            "input_options": [{"input_option_id": "opt1", "label": "Allow", "prompt": "Allow"}],
        },
        summary=wtac.TaskPendingApproval("confirmation", "Review", "native_review_required", "https://example.com"),
    )
    monkeypatch.setattr(wta, "pending_web_task_card", lambda _p: card)
    assert asyncio.run(wtaa._approve_web_task_browser(object(), object(), "owner", card)) is False
    assert "enabled" in called


def test_source_line_budgets() -> None:
    root = inspect.getfile(pst)
    from pathlib import Path

    services_dir = Path(root).parent
    assert len((services_dir / "process_session_transport.py").read_text().splitlines()) < 1300
    assert len((services_dir / "process_session_protocol.py").read_text().splitlines()) < 600
    assert len((services_dir / "web_task_approvals.py").read_text().splitlines()) < 900
    assert len((services_dir / "web_task_approval_cards.py").read_text().splitlines()) < 400
    assert len((services_dir / "web_task_approval_actions.py").read_text().splitlines()) < 900
    assert len((services_dir / "web_task_approval_web.py").read_text().splitlines()) < 450
    for sym in (
        "_APPROVAL_DISPATCH_TIMEOUT_SECONDS",
        "_approve_web_task_browser",
        "_approve_google_tasks_delete",
        "_approve_web_task_dom_card",
        "model_policy_scope_ctx",
    ):
        val_a, val_b = getattr(wtaa, sym), getattr(wtaw, sym)
        if callable(val_a) and callable(val_b):
            assert getattr(val_a, "__qualname__", val_a) == getattr(val_b, "__qualname__", val_b)
        elif isinstance(val_a, (int, float, str, bytes, tuple, frozenset)):
            assert val_a == val_b
        else:
            assert val_a is val_b
