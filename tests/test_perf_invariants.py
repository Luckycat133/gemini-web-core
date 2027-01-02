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
from gemini_web_core.infrastructure.rpc_parsers_base import _extract_parts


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


def test_operation_store_persistent_conn_rejects_symlink_swap_and_detects_external_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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

        # Write path must also rollback BEGIN IMMEDIATE and evict connection so external writers are never blocked
        with pytest.raises(RuntimeError, match="newer than supported"):
            store.create("op_2", "gemini_generate_video")
        assert getattr(store._local, "entry", None) is None

        ext_write = sqlite3.connect(db_path, timeout=0.2)
        try:
            ext_write.execute("PRAGMA user_version = 6")
            ext_write.commit()
        finally:
            ext_write.close()
        assert store.get("op_1") is not None

        # Weakened permissions on cached DB file are re-hardened on fast-path hit
        db_path.chmod(0o666)
        assert store.get("op_1") is not None
        assert (db_path.stat().st_mode & 0o077) == 0

        # Monkeypatched sqlite3.connect bypasses persistent cache
        calls: list[Path] = []
        orig_connect = sqlite3.connect

        def _spy_connect(target: object, *args: object, **kwargs: object) -> sqlite3.Connection:
            calls.append(Path(str(target)))
            return orig_connect(target, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(sqlite3, "connect", _spy_connect)
        assert store.get("op_1") is not None
        assert calls == [db_path]
        monkeypatch.setattr(sqlite3, "connect", orig_connect)

        victim = tmp_path / "victim.sqlite3"
        victim.write_bytes(b"")
        db_path.unlink()
        db_path.symlink_to(victim)
        with pytest.raises(OSError, match="symlink"):
            store.get("op_1")
    finally:
        store.close()


def test_extract_parts_falls_through_to_ndjson_on_partial_frame_length_mismatch() -> None:
    f1 = '[["wrb.fr","rpc1","ok"]]'
    f2 = '[["wrb.fr","rpc2","🎬"]]'
    boq = f")]}}'\n\n{len(f1) + 1}\n{f1}\n{len(f2) + 2}\n{f2}\n"
    parts = _extract_parts(boq)
    assert len(parts) == 2
    assert parts[0][1] == "rpc1"
    assert parts[1][1] == "rpc2" and parts[1][2] == "🎬"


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
