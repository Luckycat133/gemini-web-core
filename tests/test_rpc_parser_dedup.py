"""Regression tests for refactor PR #7 (d2f1df4): rpc parser re-exports.

The stream/media parser split must not duplicate behavior: the canonical
implementations live in rpc_parsers_media_remy and rpc_parsers_chat_stream
re-exports them, including the fixed action-card marker check.
"""

from gemini_web_core.infrastructure import rpc_parsers_chat_stream
from gemini_web_core.infrastructure import rpc_parsers_media_remy


def test_parse_workflow_turn_reexported_from_media_remy() -> None:
    assert rpc_parsers_chat_stream.parse_workflow_turn is rpc_parsers_media_remy.parse_workflow_turn


def _completed_turn(text: str, rcid: str = "rc_1", state: int = 2) -> list:
    return [
        [
            [["c_1", "r_1"], None, None, [[[rcid, [text], None, None, None, None, None, None, [state]]]]],
        ],
    ]


def test_parse_workflow_turn_detects_action_card_content() -> None:
    result = rpc_parsers_chat_stream.parse_workflow_turn(
        _completed_turn("please open googleusercontent.com/action_card_content/end"),
        chat_id="c_1",
        rid="r_1",
    )
    assert result.ok is True
    value = result.value
    assert value["input_required"] is True
    assert value["completed"] is False
    assert value["text"] is None
    assert value["input_prompt"] == "please open googleusercontent.com/action_card_content/end"


def test_parse_workflow_turn_without_marker_is_not_input_required() -> None:
    result = rpc_parsers_chat_stream.parse_workflow_turn(
        _completed_turn("plain final answer"),
        chat_id="c_1",
        rid="r_1",
    )
    assert result.ok is True
    value = result.value
    assert value["input_required"] is False
    assert value["completed"] is True
    assert value["text"] == "plain final answer"
