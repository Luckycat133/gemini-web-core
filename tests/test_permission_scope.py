"""Pure offline scope checks, with no client, dispatcher or live interaction."""

import pytest

from gemini_web_core.infrastructure.task_confirmation import (
    one_time_browser_option,
    parse_confirmation_replies,
    select_auto_approve_option,
)


def _turn(browser, labels):
    native = [None] * 12
    native[1] = "Browser" if browser else "Fixture"
    for slot, text in enumerate(labels, start=6):
        if text:
            native[slot] = [[text, [None, None, None, text]]]
    return parse_confirmation_replies(native, chat_id="c_x", response_id="r_x", candidate_id="rc_x")


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("preference", ["true", "false"])
def test_persistent_permission_never_selected(browser, preference, monkeypatch):
    monkeypatch.setenv("GEMINI_TASK_PREFER_CONVERSATION_ALLOW", preference)
    turn = _turn(browser, ["Always allow", "Allow once", "Deny"])
    once = turn["input_options"][1]
    assert select_auto_approve_option(turn) == {"input_option_id": once["input_option_id"], "prompt": "Allow once"}


@pytest.mark.parametrize("browser", [False, True])
@pytest.mark.parametrize("change", [
    "no_once", "no_deny", "wrong_path", "duplicate", "swapped_reply", "scope_spoof", "unknown", "wrong_arity"
])
def test_persistent_or_ambiguous_permission_requires_manual_input(browser, change):
    turn = _turn(browser, [
        "Always allow", None if change == "no_once" else "Allow once", None if change == "no_deny" else "Deny",
    ])
    options, card = turn["input_options"], turn["input_card"]
    replies = card["replies"]
    if change == "wrong_path":
        replies[1]["action_path"] = [6, 0]
    if change == "duplicate":
        replies[1]["input_option_id"] = options[1]["input_option_id"] = options[0]["input_option_id"]
    if change == "swapped_reply":
        replies[0], replies[1] = replies[1], replies[0]
    if change == "scope_spoof":
        replies[1]["prompt"] = options[1]["prompt"] = "  ALWAYS   ALLOW "
    if change == "unknown":
        options[1]["label"] = "Something else"
    if change == "wrong_arity":
        card["requires_option_id"] = True
    assert select_auto_approve_option(turn) is None
    assert one_time_browser_option(turn) is None


@pytest.mark.parametrize("persistent", ["始终允许", "一律允許", "Always allow", "Immer zulassen", "常に許可", "Unknown scope"])
def test_persistent_scope_never_falls_through_to_generic_deny_pair(persistent):
    turn = _turn(False, [persistent, None, "Deny"])
    assert len(turn["input_options"]) == 2
    assert select_auto_approve_option(turn) is None
