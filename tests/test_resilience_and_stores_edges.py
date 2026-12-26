"""Targeted unit tests for resilience retry-after parsing and store edge cases."""

from __future__ import annotations

from email.utils import formatdate
import sqlite3

import pytest

from gemini_web_core.infrastructure.cleanup_store import CleanupStore
from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.services.resilience import parse_retry_after_seconds


class TestParseRetryAfterSeconds:
    def test_integer_seconds_string(self) -> None:
        assert parse_retry_after_seconds("45", now=1_700_000_000.0) == 45

    def test_zero_and_negative_seconds_return_none(self) -> None:
        assert parse_retry_after_seconds("0", now=1_700_000_000.0) is None
        assert parse_retry_after_seconds("-5", now=1_700_000_000.0) is None

    def test_http_date_header_rounds_up_delta(self) -> None:
        now = 1_700_000_000.0
        header = formatdate(now + 12.2, usegmt=True)
        parsed = parse_retry_after_seconds(header, now=now)
        assert parsed is not None
        assert 12 <= parsed <= 14

    def test_invalid_or_none_returns_none(self) -> None:
        assert parse_retry_after_seconds(None, now=1_700_000_000.0) is None
        assert parse_retry_after_seconds("not-a-date", now=1_700_000_000.0) is None


class TestOperationStoreEdgeCases:
    def test_create_or_get_rejects_mismatched_image_lineage_args(self, tmp_path) -> None:
        store = OperationStore(tmp_path / "ops.sqlite3")
        with pytest.raises(ValueError, match="image lineage"):
            store.create_or_get("op_1", "gemini_generate_image", source_operation_id="op_parent")
        with pytest.raises(ValueError, match="image lineage"):
            store.create_or_get("op_2", "gemini_generate_image", source_artifact_id="art_parent")

    def test_attach_late_chat_conflict_and_missing(self, tmp_path) -> None:
        store = OperationStore(tmp_path / "ops.sqlite3")
        with pytest.raises(LookupError, match="operation not found"):
            store.attach_late_chat("op_missing", "chat_1")

        store.create("op_1", "gemini_run_task")
        assert store.attach_late_chat("op_1", "chat_1") is True
        with pytest.raises(ValueError, match="conflicts"):
            store.attach_late_chat("op_1", "chat_2")

    def test_schema_newer_version_raises_runtime_error(self, tmp_path) -> None:
        db_path = tmp_path / "ops.sqlite3"
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA user_version = 999999")
        conn.commit()
        conn.close()

        store = OperationStore(db_path)
        with pytest.raises(RuntimeError, match="newer than supported"):
            store.get("op_1")

    def test_recoverable_media_accepts_owners_and_filters(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        store = OperationStore(tmp_path / "ops.sqlite3")
        monkeypatch.setattr(
            "gemini_web_core.infrastructure.operation_store.omni_video_owner",
            lambda _key: "api_owner_1",
        )
        monkeypatch.setattr(
            "gemini_web_core.infrastructure.operation_store.current_account_key",
            lambda: "web_owner_1",
        )
        store.create("op_vid", "gemini_generate_video")
        # Age updated_at past the 60s recovery cutoff and populate recoverable media fields.
        with store._connect() as db:
            db.execute(
                """UPDATE operations SET media_type = ?, account_key = ?, upstream_chat_id = ?,
                   upstream_response_id = ?, upstream_candidate_id = ?, state = ?, updated_at = ?
                   WHERE operation_id = ?""",
                ("video", "web_owner_1", "chat_1", "resp_1", "cand_1", "running", store.clock() - 120.0, "op_vid"),
            )
            db.commit()

        records = store.recoverable_media()
        assert [r.operation_id for r in records] == ["op_vid"]


class TestCleanupStoreEdgeCases:
    def test_schedule_and_claim_lifecycle(self, tmp_path) -> None:
        store = CleanupStore(tmp_path / "cleanup.sqlite3")
        account = "acct_test_1"
        now = 1_700_000_000.0

        store.schedule(account, "chat_1", delete_at=now - 10, source="test", retain=False, now=now)
        record = store.get(account, "chat_1")
        assert record is not None
        assert record["state"] == "pending"

        token = store.claim(account, "chat_1", lease_seconds=60)
        assert token is not None
        # Second claim while leased fails.
        assert store.claim(account, "chat_1", lease_seconds=60) is None

        store.finish(account, "chat_1", token, verified=True, diagnostic_id=None)
        completed = store.get(account, "chat_1")
        assert completed is not None
        assert completed["state"] == "completed"

        # Retained record is not overwritten by completed absence unless explicit.
        store.schedule(account, "chat_2", delete_at=now + 100, source="test", retain=True, now=now)
        assert store.record_verified_absence(account, "chat_2") is False
        assert store.record_explicit_verified_absence(account, "chat_2") is True
