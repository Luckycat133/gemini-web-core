"""Regression tests for processSession stall detection, auth upload guard, and stream dedup."""

from __future__ import annotations
import asyncio
import hashlib
import json
from types import SimpleNamespace
import pytest
from gemini_web_core.services import process_session_transport as ps
from gemini_web_core.services.process_session_protocol import PS_CONTINUATION_PREFIX


def test_post_submit_get_401_raises_uncertain_not_retryable_auth_error(monkeypatch):
    from curl_cffi import requests as curl_requests

    class PostSubmitAuthSession:
        def __init__(self, **_kwargs):
            self.post_calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, _url, **_kwargs):
            self.post_calls += 1
            if self.post_calls == 1:
                batch = '[[0,["c","sid-auth"]]]'
                return SimpleNamespace(
                    status_code=200,
                    headers={"x-http-session-id": "gsid-auth"},
                    text=f"{len(batch)}\n{batch}\n",
                )
            return SimpleNamespace(status_code=200, headers={}, text="ok")

        def stream(self, _method, _url, **_kwargs):
            # GET succeeds once (so prompt is dispatched), then reconnect gets 401.
            state = getattr(self, "_stream_calls", 0)
            self._stream_calls = state + 1

            class _Resp:
                def __init__(self, idx: int):
                    self.status_code = 200 if idx == 0 else 401
                    self.headers = {}

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_exc):
                    return False

                async def aiter_content(self):
                    # Wait briefly so prompt_submitted becomes True, then close stream to trigger reconnect.
                    await asyncio.sleep(0.05)
                    if False:
                        yield b""

            return _Resp(state)

    monkeypatch.setattr(curl_requests, "AsyncSession", PostSubmitAuthSession)

    async def fake_shell_config(_cookies, _account_key):
        return "AIzaTestKey", "srv-token"

    monkeypatch.setattr(ps, "_ensure_shell_config", fake_shell_config)

    async def run():
        client = SimpleNamespace(cookies={"__Secure-1PSID": "psid-1", "SAPISID": "sap-1"})
        with pytest.raises(ps.ProcessSessionUncertainError):
            async for _ in ps.stream_process_session(client=client, prompt="hi", timeout=5.0):
                pass

    asyncio.run(run())


def test_shell_config_cache_evicts_stale_account_entries(monkeypatch):
    from curl_cffi import requests as curl_requests

    ps._SHELL_CONFIG_CACHE.clear()

    class ShellSession:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def get(self, _url, **_kwargs):
            return SimpleNamespace(
                status_code=200,
                text='"d2zJAe":"AIzaSyTestKey1234567890abcdefghijklmno","PI9WOb":"tok-1"',
            )

    monkeypatch.setattr(curl_requests, "AsyncSession", ShellSession)

    async def run():
        await ps._ensure_shell_config({"__Secure-1PSIDTS": "ts-1"}, "acct-evict")
        await ps._ensure_shell_config({"__Secure-1PSIDTS": "ts-2"}, "acct-evict")

    asyncio.run(run())
    keys = [k for k in ps._SHELL_CONFIG_CACHE if k.startswith("acct-evict:")]
    assert len(keys) == 1


def test_handshake_retry_invalidates_shell_cache_logs_cause_and_succeeds(monkeypatch, caplog):
    import logging
    from curl_cffi import requests as curl_requests
    from gemini_web_core import client_manager

    ps._SHELL_CONFIG_CACHE.clear()
    account_key = "default"
    cookies = {"__Secure-1PSID": "psid-retry", "SAPISID": "sap-retry"}
    cache_key = f"{account_key}:{ps._cookie_fingerprint(cookies)}"
    ps._SHELL_CONFIG_CACHE[cache_key] = ("AIzaCachedKey", "srv-cached", 1e18)

    monkeypatch.setattr(client_manager, "get_extra_cookies", lambda: cookies)

    async def fake_shell_config(_cookies, _account_key):
        return "AIzaTestKey", "srv-token"

    monkeypatch.setattr(ps, "_ensure_shell_config", fake_shell_config)

    slept: list[float] = []

    async def fake_sleep(delay: float):
        slept.append(delay)

    monkeypatch.setattr(ps.asyncio, "sleep", fake_sleep)

    post_calls = 0

    class RetrySession:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, _url, **kwargs):
            nonlocal post_calls
            post_calls += 1
            params = kwargs.get("params", {})
            if params.get("X-HTTP-Session-Id") == "gsessionid":
                if post_calls == 1:
                    assert cache_key in ps._SHELL_CONFIG_CACHE
                    return SimpleNamespace(
                        status_code=502,
                        headers={},
                        text="",
                    )
                assert cache_key not in ps._SHELL_CONFIG_CACHE
                batch = '[[0,["c","sid-after-retry"]]]'
                return SimpleNamespace(
                    status_code=200,
                    headers={"x-http-session-id": "gs-after-retry"},
                    text=f"{len(batch)}\n{batch}\n",
                )
            return SimpleNamespace(status_code=505, headers={}, text="")

    monkeypatch.setattr(curl_requests, "AsyncSession", RetrySession)

    caplog.set_level(logging.WARNING, logger=ps.logger.name)

    async def run():
        client = SimpleNamespace(_running=True, cookies=cookies, build_label="boq_test")
        with pytest.raises(RuntimeError, match="HTTP 505"):
            async for _ in ps.stream_process_session(client=client, prompt="hi", timeout=10.0):
                pass

    asyncio.run(run())
    assert len(slept) == 1
    assert slept[0] >= 0.5
    retry_logs = [rec.message for rec in caplog.records if "handshake_retry" in rec.message]
    assert len(retry_logs) == 1
    assert "status=502" in retry_logs[0]
    assert "backoff_s=" in retry_logs[0]


def test_handshake_retry_stops_immediately_on_auth_error(monkeypatch):
    from curl_cffi import requests as curl_requests
    from gemini_web_core import client_manager

    cookies = {"__Secure-1PSID": "psid-auth", "SAPISID": "sap-auth"}
    monkeypatch.setattr(client_manager, "get_extra_cookies", lambda: cookies)

    async def fake_shell_config(_cookies, _account_key):
        return "AIzaTestKey", "srv-token"

    monkeypatch.setattr(ps, "_ensure_shell_config", fake_shell_config)

    slept: list[float] = []

    async def fake_sleep(delay: float):
        slept.append(delay)

    monkeypatch.setattr(ps.asyncio, "sleep", fake_sleep)

    handshake_posts = 0

    class AuthFailSession:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, _url, **kwargs):
            nonlocal handshake_posts
            params = kwargs.get("params", {})
            if params.get("X-HTTP-Session-Id") == "gsessionid":
                handshake_posts += 1
                return SimpleNamespace(status_code=401, headers={}, text="")
            return SimpleNamespace(status_code=200, headers={}, text="")

    monkeypatch.setattr(curl_requests, "AsyncSession", AuthFailSession)

    async def run():
        client = SimpleNamespace(_running=True, cookies=cookies, build_label="boq_test")
        with pytest.raises(ps.ProcessSessionAuthError):
            async for _ in ps.stream_process_session(client=client, prompt="hi", timeout=10.0):
                pass

    asyncio.run(run())
    assert handshake_posts == 1
    assert slept == []


def test_init_and_prompt_retry_on_pre_dispatch_ssl_connect_error(monkeypatch, caplog):
    import base64
    from curl_cffi import requests as curl_requests
    from curl_cffi.requests.exceptions import SSLError
    from gemini_web_core import client_manager

    cookies = {"__Secure-1PSID": "psid-ssl", "SAPISID": "sap-ssl"}
    monkeypatch.setattr(client_manager, "get_extra_cookies", lambda: cookies)

    async def fake_shell_config(_cookies, _account_key):
        return "AIzaTestKey", "srv-token"

    monkeypatch.setattr(ps, "_ensure_shell_config", fake_shell_config)

    slept: list[float] = []

    async def fake_sleep(delay: float):
        slept.append(delay)

    monkeypatch.setattr(ps.asyncio, "sleep", fake_sleep)

    init_attempts = 0
    prompt_attempts = 0

    class FakeStream:
        status_code = 200
        headers: dict[str, str] = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def aiter_content(self):
            payload = ps.pb_bytes(
                2,
                ps.pb_bytes(
                    7,
                    ps.pb_bytes(
                        1,
                        ps.pb_bytes(
                            4,
                            ps.pb_bytes(
                                4,
                                ps.pb_bytes(2, ps.pb_str(1, "c_0123456789abcdef") + ps.pb_str(2, "r_01"))
                                + ps.pb_bytes(5, ps.pb_str(1, "rc_01") + ps.pb_bytes(2, ps.pb_str(1, "recovered-ok")))
                                + ps.pb_str(26, "cont-tok-1"),
                            ),
                        ),
                    ),
                ),
            )
            b64 = base64.b64encode(payload).decode("ascii")
            body = json.dumps([[1, [b64]], [2, {"__sm__": {"status": "ok"}}]])
            yield f"{len(body)}\n{body}\n".encode()

    class FlakySSLSession:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        def stream(self, *_args, **_kwargs):
            return FakeStream()

        async def post(self, _url, **kwargs):
            nonlocal init_attempts, prompt_attempts
            params = kwargs.get("params", {})
            data = kwargs.get("data", "")
            if params.get("X-HTTP-Session-Id") == "gsessionid":
                body = json.dumps([[0, ["c", "sid-ok", "", 8]]])
                return SimpleNamespace(
                    status_code=200,
                    headers={"x-http-session-id": "gsid-ok"},
                    text=f"{len(body)}\n{body}",
                )
            if "ofs=0" in data:
                init_attempts += 1
                if init_attempts == 1:
                    raise SSLError("TLS handshake reset", code=35)
                return SimpleNamespace(status_code=200, headers={}, text="")
            if "ofs=1" in data and params.get("TYPE") != "terminate":
                prompt_attempts += 1
                if prompt_attempts == 1:
                    raise SSLError("TLS handshake reset", code=35)
                return SimpleNamespace(status_code=200, headers={}, text="")
            return SimpleNamespace(status_code=200, headers={}, text="")

    monkeypatch.setattr(curl_requests, "AsyncSession", FlakySSLSession)

    async def run():
        client = SimpleNamespace(_running=True, cookies=cookies, build_label="boq_test")
        chunks = [c async for c in ps.stream_process_session(client=client, prompt="hi", timeout=15.0)]
        return chunks

    with caplog.at_level("WARNING"):
        chunks = asyncio.run(run())
    assert init_attempts == 2
    assert prompt_attempts >= 2
    assert any(c.text == "recovered-ok" for c in chunks)
    assert any("init_retry" in r.message for r in caplog.records)
    assert any("prompt_connect_retry" in r.message for r in caplog.records)
    assert len(slept) == 2


def test_cleanup_store_schedule_deterministic_now_and_framing_exports(tmp_path, monkeypatch):
    from gemini_web_core.infrastructure.cleanup_store import CleanupStore
    from gemini_web_core.services import process_session_dispatch, process_session_framing

    store = CleanupStore(tmp_path / "cleanup.sqlite3")
    t0 = 1_700_000_000.0
    store.schedule("acct_a", "chat_1", t0 + 120.0, "test", retain=False, now=t0)
    rec = store.get("acct_a", "chat_1")
    assert rec is not None and rec["state"] == "pending" and rec["delete_at"] == t0 + 120.0

    # Active lease at t0 + 50 blocks retain override; expired lease at t0 + 200 allows retain.
    from gemini_web_core.infrastructure import cleanup_store as cs_mod

    monkeypatch.setattr(cs_mod.time, "time", lambda: t0)
    store.claim("acct_a", "chat_1", force=True, lease_seconds=100)
    monkeypatch.setattr(cs_mod.time, "time", lambda: t0 + 50.0)
    store.schedule("acct_a", "chat_1", t0 + 500.0, "test", retain=True, now=t0 + 50.0)
    assert store.get("acct_a", "chat_1")["state"] == "pending"

    store.schedule("acct_a", "chat_1", t0 + 500.0, "test", retain=True, now=t0 + 200.0)
    assert store.get("acct_a", "chat_1")["state"] == "retained"

    assert process_session_framing.extract_process_session_continuation(
        ["c_1", "", "", f"{PS_CONTINUATION_PREFIX}tok_1"]
    ) == ("c_1", "tok_1")
    assert process_session_dispatch.supports_process_session_files(SimpleNamespace(cookies={"__Secure-1PSID": "x"}))


def test_assert_attachment_scope_denies_mismatched_session_account_and_env(monkeypatch):
    from gemini_web_core.services import process_session_dispatch

    session_a = object()
    session_b = object()
    acct_a = hashlib.sha256(b"acct-a").hexdigest()
    acct_b = hashlib.sha256(b"acct-b").hexdigest()
    client = SimpleNamespace(_live_client=session_a, cookies={"__Secure-1PSID": "acct-a"})

    # Session mismatch
    with pytest.raises(ps.ProcessSessionAttachmentScopeChanged, match="session"):
        process_session_dispatch._assert_attachment_scope(client, expected_session=session_b)

    # Account hash mismatch
    with pytest.raises(ps.ProcessSessionAttachmentScopeChanged, match="account"):
        process_session_dispatch._assert_attachment_scope(client, expected_account=acct_b, expected_session=session_a)

    # Missing PSID hash when expected_account is set
    missing_cookie_client = SimpleNamespace(_live_client=session_a, cookies={})
    with pytest.raises(ps.ProcessSessionAttachmentScopeChanged, match="account"):
        process_session_dispatch._assert_attachment_scope(missing_cookie_client, expected_account=acct_a)

    # Env PSID mismatch
    monkeypatch.setenv("GEMINI_PSID", "acct-b")
    with pytest.raises(ps.ProcessSessionAttachmentScopeChanged, match="account"):
        process_session_dispatch._assert_attachment_scope(client, expected_account=acct_a, expected_session=session_a)
