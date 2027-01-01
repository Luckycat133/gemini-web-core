"""Unit tests for OperationStore task input recovery helpers."""

from __future__ import annotations

from pathlib import Path

import pytest

from gemini_web_core.infrastructure.operation_store import OperationStore


def test_latest_task_input_previous_turn_no_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "gemini_web_core.infrastructure.operation_store.current_account_key",
        lambda: "acct-1",
    )
    store = OperationStore(tmp_path / "ops.db")
    store.create("op-1", "gemini_run_task")

    assert store.latest_task_input_previous_turn("op-1") is None


def test_latest_task_input_previous_turn_single_and_multiple(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "gemini_web_core.infrastructure.operation_store.current_account_key",
        lambda: "acct-1",
    )
    db_path = tmp_path / "ops.db"
    store = OperationStore(db_path)
    store.create("op-1", "gemini_run_task")

    with store._connect() as db:
        db.execute(
            "INSERT INTO task_inputs VALUES (?,?,?,?,?,?)",
            ("op-1", "in-1", "acct-1", "resp-1", "cand-1", 100.0),
        )
    assert store.latest_task_input_previous_turn("op-1") == ("resp-1", "cand-1")

    with store._connect() as db:
        db.execute(
            "INSERT INTO task_inputs VALUES (?,?,?,?,?,?)",
            ("op-1", "in-2", "acct-1", "resp-2", "cand-2", 200.0),
        )
        db.execute(
            "INSERT INTO task_inputs VALUES (?,?,?,?,?,?)",
            ("op-1", "in-3", "acct-1", "resp-3", "cand-3", 200.0),
        )
    assert store.latest_task_input_previous_turn("op-1") == ("resp-3", "cand-3")


def test_latest_task_input_previous_turn_account_scoping_and_empty_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "ops.db"
    store = OperationStore(db_path)
    store.create("op-1", "gemini_run_task")

    with store._connect() as db:
        db.execute(
            "INSERT INTO task_inputs VALUES (?,?,?,?,?,?)",
            ("op-1", "in-1", "acct-1", "resp-1", "cand-1", 100.0),
        )

    # Unbound account
    monkeypatch.setattr(
        "gemini_web_core.infrastructure.operation_store.current_account_key",
        lambda: None,
    )
    assert store.latest_task_input_previous_turn("op-1") is None

    # Mismatched account
    monkeypatch.setattr(
        "gemini_web_core.infrastructure.operation_store.current_account_key",
        lambda: "acct-other",
    )
    assert store.latest_task_input_previous_turn("op-1") is None

    # Empty response/candidate ids return None
    monkeypatch.setattr(
        "gemini_web_core.infrastructure.operation_store.current_account_key",
        lambda: "acct-1",
    )
    with store._connect() as db:
        db.execute(
            "INSERT INTO task_inputs VALUES (?,?,?,?,?,?)",
            ("op-1", "in-empty", "acct-1", "resp-empty", "", 300.0),
        )
    assert store.latest_task_input_previous_turn("op-1") is None
