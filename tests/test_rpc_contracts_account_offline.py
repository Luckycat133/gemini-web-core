"""Offline behavioral tests for account RPC contracts, payload builders, and parsers."""

from __future__ import annotations

import json
import pytest

from gemini_web_core.infrastructure import rpc_contracts_account as contracts
from gemini_web_core.infrastructure import rpc_parsers_account as parsers


def test_graphql_read_contracts_are_immutable_and_valid() -> None:
    assert "notebooklm.picker" in contracts.GRAPHQL_READ_CONTRACTS
    entry = contracts.GRAPHQL_READ_CONTRACTS["notebooklm.picker"]
    assert entry.endpoint.startswith("https://")
    assert entry.query_signature
    with pytest.raises(TypeError):
        contracts.GRAPHQL_READ_CONTRACTS["other"] = entry  # type: ignore[index]


def test_raw_rpc_data_serialize_shape() -> None:
    raw = contracts.RawRPCData("UKqEL", '{"ok":true}', identifier="pref")
    assert raw.serialize() == ["UKqEL", '{"ok":true}', None, "pref"]


def test_preference_payload_builders_roundtrip_and_boundaries() -> None:
    assert json.loads(contracts._preference_list_payload()) == [2]
    assert json.loads(contracts._preference_list_payload(tool_name="maps", function_name="search")) == [
        2,
        None,
        None,
        None,
        [["maps", "search"]],
    ]
    with pytest.raises(ValueError):
        contracts._preference_list_payload(function_name="search")
    with pytest.raises(ValueError):
        contracts._preference_list_payload(tool_name="   ")

    assert json.loads(contracts._preference_catalog_payload(locale="en-US")) == [
        "en-US",
        None,
        None,
        None,
        True,
    ]
    with pytest.raises(ValueError):
        contracts._preference_catalog_payload(locale="")

    assert json.loads(contracts._preference_revoke_payload(grant_id="grant-1")) == [["grant-1", 2]]
    with pytest.raises(ValueError):
        contracts._preference_revoke_payload(grant_id="  ")

    native_id = [["maps", "search"], None, None, None, None, None, None, None, None, [["k", "v"]]]
    encoded = json.loads(
        contracts._preference_update_payload(grant_id="grant-1", native_permission_id=native_id, state=2)
    )
    assert encoded == ["grant-1", native_id, 2]

    for bad_state in (0, 4, True, "2"):
        with pytest.raises(ValueError):
            contracts._preference_update_payload(
                grant_id="grant-1",
                native_permission_id=native_id,
                state=bad_state,  # type: ignore[arg-type]
            )


def test_remy_schedule_builders_and_validation_boundaries() -> None:
    assert json.loads(contracts._remy_id_payload(schedule_id="sched-1")) == ["sched-1"]
    for bad_id in ("", "   ", "x" * 300):
        with pytest.raises(ValueError):
            contracts._remy_id_payload(schedule_id=bad_id)

    ts = contracts._remy_encode_timestamp("2026-12-20T12:30:00.500Z")
    assert isinstance(ts, list) and len(ts) >= 1
    with pytest.raises(ValueError):
        contracts._remy_encode_timestamp("2026-12-20T12:30:00")

    spec = {
        "title": "Daily digest",
        "instructions": "Summarize unread notes",
        "timezone": "UTC",
        "trigger": {"frequency": "daily", "time": "08:30"},
    }
    payload = json.loads(contracts.build_remy_schedule_create(spec=spec))
    assert isinstance(payload, list) and len(payload) == 1

    bad_spec = dict(spec, timezone="Mars/Olympus_Mons")
    with pytest.raises(ValueError):
        contracts.build_remy_schedule_create(spec=bad_spec)


def test_preference_parsers_and_malformed_shapes() -> None:
    empty_res = parsers.parse_preference_list([[], ""])
    assert empty_res.status == "empty"

    bad_trailing = parsers.parse_preference_list([[], "unexpected"])
    assert bad_trailing.status == "changed_shape"

    valid_entry = [
        [["maps", "search"], None, None, None, None, None, None, None, None, [["k", "v"]]],
        ["grant-1", 2],
        None,
        None,
        [None, None, None, "Maps Search", 1],
        1,
    ]
    ok_res = parsers.parse_preference_list([[valid_entry], ""])
    assert ok_res.status == "success"
    assert isinstance(ok_res.value, list) and len(ok_res.value) == 1
    assert ok_res.value[0]["grant_id"] == "grant-1"

    dup_res = parsers.parse_preference_list([[valid_entry, valid_entry], ""])
    assert dup_res.status == "changed_shape"
    assert "ambiguous_permission_identity" in dup_res.warnings

    assert parsers.parse_preference_update([None]).status == "empty"
    assert parsers.parse_preference_update(["not-a-list"]).status == "changed_shape"

    assert parsers.parse_preference_catalog([[]]).status == "empty"
    assert parsers.parse_preference_catalog(["bad"]).status == "changed_shape"

    assert parsers.parse_managed_skills_saved(None).status == "empty"
    assert parsers.parse_managed_skills_saved(["skill-1"]).status == "success"
    assert parsers.parse_managed_skills_saved(["   "]).status == "changed_shape"

    gems_body = [None, None, [["gem-1", ["My Gem", "Helpful gem"], ["Be concise"]]]]
    gems_res = parsers.parse_custom_gems(gems_body, include_instructions_for="gem-1")
    assert gems_res.status == "success"
    assert gems_res.value[0]["instructions"] == "Be concise"

    assert parsers.parse_custom_gems([None, None]).status == "changed_shape"
