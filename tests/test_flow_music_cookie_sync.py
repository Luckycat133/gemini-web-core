"""Unit tests for best-effort Flow Music Chrome cookie auto-sync."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import stat
import time
from urllib.parse import quote

import pytest

from gemini_web_core.infrastructure.flow_music_cookie_sync import (
    parse_flow_music_supabase_cookies,
    resolve_flow_music_auth_path,
    sync_flow_music_cookies_from_chrome,
)


def _encode_chunked_supabase_cookies(
    *,
    access_token: str = "tok_access_demo_123456",
    refresh_token: str = "tok_refresh_demo_654321",
    expires_at: float | None = None,
    user_id: str = "user-demo-1",
    url_encode: bool = True,
) -> dict[str, str]:
    payload = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": int(expires_at if expires_at is not None else time.time() + 3600),
        "user": {"id": user_id},
    }
    encoded = "base64-" + base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii").rstrip("=")
    if url_encode:
        encoded = quote(encoded, safe="")
    third = max(1, len(encoded) // 3)
    return {
        "sb-sb-auth-token.0": encoded[:third],
        "sb-sb-auth-token.1": encoded[third : 2 * third],
        "sb-sb-auth-token.2": encoded[2 * third :],
    }


def test_resolve_flow_music_auth_path_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLOW_MUSIC_MCP_STATE_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    assert resolve_flow_music_auth_path() == tmp_path / "xdg" / "flow-music-mcp" / "auth.json"

    monkeypatch.setenv("FLOW_MUSIC_MCP_STATE_DIR", str(tmp_path / "custom"))
    assert resolve_flow_music_auth_path() == tmp_path / "custom" / "auth.json"


def test_parse_flow_music_supabase_cookies_variants() -> None:
    # 1. Chunked URL-encoded base64- session
    chunked = _encode_chunked_supabase_cookies(url_encode=True)
    parsed = parse_flow_music_supabase_cookies(chunked)
    assert parsed is not None
    assert parsed["access_token"] == "tok_access_demo_123456"
    assert parsed["refresh_token"] == "tok_refresh_demo_654321"
    assert parsed["user_id"] == "user-demo-1"
    assert parsed["token_type"] == "bearer"

    # 2. Single raw JSON cookie
    raw_json = json.dumps({"access_token": "raw_tok", "refresh_token": "raw_ref", "expires_at": 1900000000})
    parsed2 = parse_flow_music_supabase_cookies({"sb-sb-auth-token": raw_json})
    assert parsed2 is not None and parsed2["access_token"] == "raw_tok" and parsed2["refresh_token"] == "raw_ref"

    # 3. Missing / corrupt cookies return None
    assert parse_flow_music_supabase_cookies({}) is None
    assert parse_flow_music_supabase_cookies({"sb-sb-auth-token": "base64-!!!not-valid!!!"}) is None
    assert parse_flow_music_supabase_cookies({"sb-sb-auth-token": "{}"}) is None


def test_sync_writes_0600_and_redacts_result(tmp_path: Path) -> None:
    auth_path = tmp_path / "flow-music-mcp" / "auth.json"
    cookies = _encode_chunked_supabase_cookies(
        access_token="SECRET_ACCESS_TOKEN_XYZ",
        refresh_token="SECRET_REFRESH_TOKEN_ABC",
    )
    res = sync_flow_music_cookies_from_chrome(
        profile="Default",
        state_path=auth_path,
        _cookie_reader=lambda **_kw: cookies,
    )
    assert res["synced"] is True
    assert res["reason"] == "synced"
    assert res["has_refresh_token"] is True
    assert "SECRET_ACCESS_TOKEN_XYZ" not in json.dumps(res)
    assert "SECRET_REFRESH_TOKEN_ABC" not in json.dumps(res)

    assert stat.S_IMODE(os.lstat(auth_path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(auth_path).st_mode) == 0o600
    saved = json.loads(auth_path.read_text(encoding="utf-8"))
    assert saved["access_token"] == "SECRET_ACCESS_TOKEN_XYZ"
    assert saved["refresh_token"] == "SECRET_REFRESH_TOKEN_ABC"
    assert saved["source"] == "chrome_cookie_refresh"
    assert saved["token_type"] == "bearer"


def test_sync_preserves_valid_pkce_session_unless_forced_or_expired(tmp_path: Path) -> None:
    auth_path = tmp_path / "state" / "auth.json"
    auth_path.parent.mkdir(parents=True, mode=0o700)
    future_exp = time.time() + 7200
    pkce_record = {
        "access_token": "pkce_access_keep",
        "refresh_token": "pkce_refresh_keep",
        "expires_at": future_exp,
        "source": "pkce_login",
    }
    auth_path.write_text(json.dumps(pkce_record), encoding="utf-8")

    fresh_cookies = _encode_chunked_supabase_cookies(access_token="chrome_new_tok", refresh_token="chrome_new_ref")

    # 1. Valid non-expired pkce_login session is preserved when force=False
    res1 = sync_flow_music_cookies_from_chrome(
        state_path=auth_path,
        _cookie_reader=lambda **_kw: fresh_cookies,
    )
    assert res1["synced"] is False
    assert res1["reason"] == "preserved_pkce_session"
    assert json.loads(auth_path.read_text(encoding="utf-8"))["access_token"] == "pkce_access_keep"

    # 2. force=True overwrites pkce_login session
    res2 = sync_flow_music_cookies_from_chrome(
        state_path=auth_path,
        force=True,
        _cookie_reader=lambda **_kw: fresh_cookies,
    )
    assert res2["synced"] is True
    assert json.loads(auth_path.read_text(encoding="utf-8"))["access_token"] == "chrome_new_tok"

    # 3. Expired pkce_login session IS refreshed even with force=False
    pkce_record["expires_at"] = time.time() - 60
    auth_path.write_text(json.dumps(pkce_record), encoding="utf-8")
    res3 = sync_flow_music_cookies_from_chrome(
        state_path=auth_path,
        _cookie_reader=lambda **_kw: fresh_cookies,
    )
    assert res3["synced"] is True
    assert json.loads(auth_path.read_text(encoding="utf-8"))["source"] == "chrome_cookie_refresh"


def test_sync_refuses_symlinks_and_isolates_errors(tmp_path: Path) -> None:
    cookies = _encode_chunked_supabase_cookies()

    # 1. Symlink target auth.json refused cleanly (non-fatal)
    victim = tmp_path / "victim.json"
    victim.write_text('{"keep": true}', encoding="utf-8")
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    symlink_target = state_dir / "auth.json"
    symlink_target.symlink_to(victim)

    res_link = sync_flow_music_cookies_from_chrome(
        state_path=symlink_target,
        _cookie_reader=lambda **_kw: cookies,
    )
    assert res_link["synced"] is False
    assert res_link["reason"].startswith("error:")
    assert json.loads(victim.read_text(encoding="utf-8")) == {"keep": True}

    # 2. Symlink parent directory refused cleanly
    victim_dir = tmp_path / "victim_dir"
    victim_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(victim_dir)
    res_dir = sync_flow_music_cookies_from_chrome(
        state_path=link_dir / "auth.json",
        _cookie_reader=lambda **_kw: cookies,
    )
    assert res_dir["synced"] is False
    assert res_dir["reason"].startswith("error:")
    assert not (victim_dir / "auth.json").exists()

    # 3. Reader exception is non-fatal
    def _boom(**_kw: object) -> dict[str, str]:
        raise PermissionError("keychain denied")

    res_err = sync_flow_music_cookies_from_chrome(state_path=tmp_path / "ok" / "auth.json", _cookie_reader=_boom)
    assert res_err["synced"] is False
    assert res_err["reason"] == "error:PermissionError"

    # 4. Empty Chrome cookies returns no_flow_music_cookies
    res_empty = sync_flow_music_cookies_from_chrome(
        state_path=tmp_path / "ok2" / "auth.json",
        _cookie_reader=lambda **_kw: {},
    )
    assert res_empty["synced"] is False
    assert res_empty["reason"] == "no_flow_music_cookies"


def test_sync_monotonic_freshness_prevents_stale_r0_overwriting_refreshed_r1(tmp_path: Path) -> None:
    """Reproduce single-use Supabase refresh R0->R1: stale Chrome R0 must NEVER clobber fresher R1."""
    auth_path = tmp_path / "flow-music-mcp" / "auth.json"
    now = time.time()
    t_r0 = int(now + 1800)
    t_r1 = int(now + 3600)
    t_r2 = int(now + 7200)

    chrome_r0 = _encode_chunked_supabase_cookies(
        access_token="access_R0",
        refresh_token="refresh_R0",
        expires_at=t_r0,
    )
    chrome_r0_expired = _encode_chunked_supabase_cookies(
        access_token="access_R0_exp",
        refresh_token="refresh_R0",
        expires_at=int(now - 300),
    )
    chrome_r1_equal = _encode_chunked_supabase_cookies(
        access_token="access_R1_dup",
        refresh_token="refresh_R1",
        expires_at=t_r1,
    )
    chrome_r2 = _encode_chunked_supabase_cookies(
        access_token="access_R2",
        refresh_token="refresh_R2",
        expires_at=t_r2,
    )

    # Initial sync writes R0
    res0 = sync_flow_music_cookies_from_chrome(state_path=auth_path, _cookie_reader=lambda **_kw: chrome_r0)
    assert res0["synced"] is True

    # Simulate flow-music-mcp refreshing single-use Supabase token R0 -> R1 on disk
    r1_record = {
        "access_token": "access_R1",
        "refresh_token": "refresh_R1",
        "expires_at": float(t_r1),
        "user_id": "user-demo-1",
        "token_type": "bearer",
        "source": "supabase_refresh",
    }
    auth_path.write_text(json.dumps(r1_record), encoding="utf-8")

    # 1. Next scheduled cookie refresh reads stale Chrome R0 (older expires_at) -> MUST NOT overwrite R1
    res_stale = sync_flow_music_cookies_from_chrome(state_path=auth_path, _cookie_reader=lambda **_kw: chrome_r0)
    assert res_stale["synced"] is False
    assert res_stale["reason"] == "existing_session_newer"
    assert res_stale["has_refresh_token"] is True
    assert res_stale["expires_at"] == float(t_r1)
    assert json.loads(auth_path.read_text(encoding="utf-8"))["refresh_token"] == "refresh_R1"

    # 2. Expired Chrome R0 -> MUST NOT overwrite R1
    res_exp = sync_flow_music_cookies_from_chrome(state_path=auth_path, _cookie_reader=lambda **_kw: chrome_r0_expired)
    assert res_exp["synced"] is False
    assert res_exp["reason"] == "existing_session_newer"
    assert json.loads(auth_path.read_text(encoding="utf-8"))["refresh_token"] == "refresh_R1"

    # 3. Equal expires_at (same R1) -> MUST NOT rewrite unnecessarily
    res_eq = sync_flow_music_cookies_from_chrome(state_path=auth_path, _cookie_reader=lambda **_kw: chrome_r1_equal)
    assert res_eq["synced"] is False
    assert res_eq["reason"] == "existing_session_newer"
    assert json.loads(auth_path.read_text(encoding="utf-8"))["access_token"] == "access_R1"

    # 4. Even if R1 access token already expired, an EVEN OLDER expired R0 must NOT clobber R1
    r1_expired_record = dict(r1_record, expires_at=float(int(now - 120)))
    auth_path.write_text(json.dumps(r1_expired_record), encoding="utf-8")
    res_both_exp = sync_flow_music_cookies_from_chrome(
        state_path=auth_path, _cookie_reader=lambda **_kw: chrome_r0_expired
    )
    assert res_both_exp["synced"] is False
    assert res_both_exp["reason"] == "existing_session_newer"
    assert json.loads(auth_path.read_text(encoding="utf-8"))["refresh_token"] == "refresh_R1"

    # 5. Genuinely newer Chrome R2 (strictly higher expires_at) -> DOES sync!
    auth_path.write_text(json.dumps(r1_record), encoding="utf-8")
    res_newer = sync_flow_music_cookies_from_chrome(state_path=auth_path, _cookie_reader=lambda **_kw: chrome_r2)
    assert res_newer["synced"] is True
    assert res_newer["reason"] == "synced"
    assert res_newer["expires_at"] == float(t_r2)
    saved = json.loads(auth_path.read_text(encoding="utf-8"))
    assert saved["refresh_token"] == "refresh_R2"
    assert saved["access_token"] == "access_R2"
    assert saved["source"] == "chrome_cookie_refresh"

    # 6. force=True overrides monotonic guard explicitly
    res_force = sync_flow_music_cookies_from_chrome(
        state_path=auth_path, force=True, _cookie_reader=lambda **_kw: chrome_r0
    )
    assert res_force["synced"] is True
    assert json.loads(auth_path.read_text(encoding="utf-8"))["refresh_token"] == "refresh_R0"
