"""Regression tests ensuring performance optimizations preserve all security & contract invariants."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from gemini_web_core.infrastructure.operation_store import OperationStore
from gemini_web_core.infrastructure.redaction import REDACTED, REDACTED_HOME, redact_text


def test_redaction_fast_path_catches_every_secret_class() -> None:
    samples = [
        ("BeArEr eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig1234567890", REDACTED),
        ("SAPISIDHASH 1700000000_0123456789abcdef0123456789abcdef", REDACTED),
        ("-----BEGIN PRIVATE KEY-----\nabcdef\n-----END PRIVATE KEY-----", REDACTED),
        ("path " + "/Users/" + "alice", REDACTED_HOME),
        ("path " + "/home/" + "bob/work", REDACTED_HOME),
        ("path C:" + "\\Users\\" + "carol\\docs", REDACTED_HOME),
        ("https://example.com/?api_key=supersecret123", REDACTED),
        ('{"refresh_token": "tok_refresh_secret_value"}', REDACTED),
        ("__Secure-1PSID=abc1234567890xyz", REDACTED),
    ]
    for raw, marker in samples:
        out = redact_text(raw)
        assert marker in out, f"Failed to redact: {raw!r} -> {out!r}"

    # Known secret without any punctuation still gets scrubbed
    assert REDACTED in redact_text("plain text contains myknownsecretvalue here", known_secrets=("myknownsecretvalue",))
    # Clean prose returns exact string unchanged
    clean = "Hello world normal response without sensitive markers."
    assert redact_text(clean) == clean


def test_operation_store_persistent_conn_rejects_symlink_swap_and_detects_external_write(tmp_path: Path) -> None:
    db_path = tmp_path / "ops.sqlite3"
    store = OperationStore(db_path)
    try:
        store.create("op_1", "gemini_generate_image")
        assert store.get("op_1") is not None

        # External connection updates schema version -> data_version detects it immediately
        ext = sqlite3.connect(db_path)
        try:
            ext.execute("PRAGMA user_version = 99")
            ext.commit()
        finally:
            ext.close()

        with pytest.raises(RuntimeError, match="newer than supported"):
            store.get("op_1")

        # Restore valid version, verify store works again, then swap file with symlink -> must refuse
        ext = sqlite3.connect(db_path)
        try:
            ext.execute("PRAGMA user_version = 6")
            ext.commit()
        finally:
            ext.close()
        assert store.get("op_1") is not None

        victim = tmp_path / "victim.sqlite3"
        victim.write_bytes(b"")
        db_path.unlink()
        db_path.symlink_to(victim)
        with pytest.raises(OSError, match="symlink"):
            store.get("op_1")
    finally:
        store.close()


def test_standalone_cookie_manager_cold_import_has_no_circular_import() -> None:
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    proc = subprocess.run(
        [sys.executable, "-c", "import gemini_web_core.cookie_manager as cm; assert hasattr(cm, 'CookieManager')"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
