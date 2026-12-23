"""Regression tests for processSession stall detection, auth upload guard, and stream dedup."""

from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from gemini_web_core.services import process_session_transport as ps
from gemini_web_core.services.process_session_protocol import PS_CONTINUATION_PREFIX
from gemini_web_core.services.streams import StreamTextAccumulator


def test_parse_process_session_frame_marks_status_update():
    status_payload = ps.pb_bytes(
        2,
        ps.pb_bytes(
            7,
            ps.pb_bytes(
                1,
                ps.pb_bytes(
                    4,
                    ps.pb_bytes(
                        4,
                        ps.pb_bytes(2, ps.pb_str(1, "c_status1234567890") + ps.pb_str(2, "r_status"))
                        + ps.pb_bytes(7, ps.pb_bytes(6, ps.pb_str(1, "Evaluating system permissions"))),
                    ),
                ),
            ),
        ),
    )
    frame = ps.parse_process_session_frame(status_payload)
    assert frame.cid == "c_status1234567890"
    assert frame.has_status_update is True
    assert frame.text == "" and frame.thoughts == ""


def test_process_session_noop_stall_disabled_by_default(monkeypatch):
    monkeypatch.delenv("GEMINI_API_PS_NOOP_STALL_SECONDS", raising=False)
    assert ps._noop_stall_timeout_seconds() == 0.0
    monkeypatch.setenv("GEMINI_API_PS_NOOP_STALL_SECONDS", "240")
    assert ps._noop_stall_timeout_seconds() == 240.0


def test_process_session_aborts_silent_noop_stall(monkeypatch):
    from curl_cffi import requests
    from gemini_web_core import client_manager

    monkeypatch.setenv("GEMINI_PSID", "noop-owner")
    monkeypatch.setenv("GEMINI_API_PS_NOOP_STALL_SECONDS", "150")
    cookies = {"__Secure-1PSID": "noop-owner", "SAPISID": "test-auth"}
    client = SimpleNamespace(_running=True, cookies=cookies, build_label="boq_test")

    fake_now = [1000.0]
    monkeypatch.setattr(ps.time, "monotonic", lambda: fake_now[0])
    monkeypatch.setattr(client_manager, "get_extra_cookies", lambda: cookies)

    async def fake_shell(*_args, **_kwargs):
        return "test-api-key", None

    monkeypatch.setattr(ps, "_ensure_shell_config", fake_shell)

    class StalledResponse:
        status_code = 200
        headers: dict[str, str] = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_content(self):
            for seq in range(1, 9):
                fake_now[0] += 30.0
                batch = json.dumps([[seq, ["noop"]]])
                yield f"{len(batch)}\n{batch}\n".encode()

    class StalledSession:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            batch = '[[0,["c","stall-sid"]]]'
            return SimpleNamespace(
                status_code=200,
                headers={"x-http-session-id": "stall-gs"},
                text=f"{len(batch)}\n{batch}\n",
            )

        def stream(self, *args, **kwargs):
            return StalledResponse()

    monkeypatch.setattr(requests, "AsyncSession", StalledSession)

    async def run():
        with pytest.raises(ps.ProcessSessionUncertainError, match="noop"):
            async for _ in ps.stream_process_session(client=client, prompt="hello", model="neon", timeout=0.0):
                pass

    asyncio.run(run())


def test_upload_process_session_files_rejects_unauthenticated_client(monkeypatch, tmp_path):
    from gemini_webapi.constants import AccountStatus

    monkeypatch.setenv("GEMINI_PSID", "unauth-owner")
    owner = hashlib.sha256(b"unauth-owner").hexdigest()
    session = object()
    client = SimpleNamespace(
        _running=True,
        _live_client=session,
        push_id="feeds/test",
        cookies={"__Secure-1PSID": "unauth-owner"},
        account_status=AccountStatus.UNAUTHENTICATED,
    )
    path = tmp_path / "message.txt"
    path.write_text("ctx", encoding="utf-8")

    async def run():
        with pytest.raises(ps.ProcessSessionAttachmentError, match="authenticated"):
            await ps._upload_process_session_files(
                client,
                [str(path)],
                expected_account=owner,
                expected_session=session,
            )

    asyncio.run(run())


def test_stream_text_accumulator_deduplicates_cumulative_revisions():
    acc = StreamTextAccumulator()
    first = acc.consume(SimpleNamespace(text="Hello world, this is a streamed prefix."))
    second = acc.consume(SimpleNamespace(text="Hello world, this is a streamed suffix!"))
    assert first == "Hello world, this is a streamed prefix."
    assert second == "suffix!"


def test_proactive_browser_cookie_refresh_schedules_once_and_respects_suppression(monkeypatch):
    import time
    from gemini_web_core import client_manager as cm
    from gemini_web_core.services import browser_cookie_refresh as bcr

    monkeypatch.setenv("GEMINI_PSID", "proactive-psid")
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    monkeypatch.delenv("GEMINI_BROWSER_PROACTIVE_REFRESH_SECONDS", raising=False)
    assert cm._proactive_browser_refresh_seconds() == 2700.0

    calls: list[str] = []

    async def fake_refresh(expected_psid: str):
        calls.append(expected_psid)
        return None

    monkeypatch.setattr(cm, "COOKIE_MANAGER_AVAILABLE", True)
    monkeypatch.setattr(
        cm,
        "get_cookie_manager",
        lambda: SimpleNamespace(get_cookie=lambda: SimpleNamespace(source="browser_chrome:Default")),
    )
    monkeypatch.setattr(bcr, "_installed_on_demand_helper", lambda: bcr.browser_cookie_refresh_allowed())
    monkeypatch.setattr(bcr, "refresh_browser_cookies_on_demand", fake_refresh)

    old_mtime_ns = int((time.time() - 3600.0) * 1_000_000_000)

    async def run():
        loop = asyncio.get_running_loop()
        mgr = cm.ClientManager()
        # Background metadata observation must NOT trigger proactive refresh
        with bcr.without_browser_cookie_refresh():
            mgr._maybe_schedule_proactive_browser_refresh(loop, (old_mtime_ns, 3300))
        await asyncio.sleep(0)
        assert calls == []
        # Foreground call triggers exactly once and debounces subsequent calls
        mgr._maybe_schedule_proactive_browser_refresh(loop, (old_mtime_ns, 3300))
        mgr._maybe_schedule_proactive_browser_refresh(loop, (old_mtime_ns, 3300))
        assert mgr._proactive_refresh_task is not None
        await mgr._proactive_refresh_task
        assert calls == ["proactive-psid"]

    asyncio.run(run())


def test_process_session_detects_silent_continuation_rejection(monkeypatch):
    import base64
    from curl_cffi import requests
    from gemini_web_core import client_manager

    monkeypatch.setenv("GEMINI_PSID", "cont-owner")
    cookies = {"__Secure-1PSID": "cont-owner", "SAPISID": "test-auth"}
    client = SimpleNamespace(_running=True, cookies=cookies, build_label="boq_test")
    monkeypatch.setattr(client_manager, "get_extra_cookies", lambda: cookies)

    async def fake_shell(*_args, **_kwargs):
        return "test-api-key", None

    monkeypatch.setattr(ps, "_ensure_shell_config", fake_shell)

    # Server ignores expected c_expected12345678 and emits a brand-new c_fresh99999999999
    wrong_frame = ps.pb_bytes(
        2,
        ps.pb_bytes(
            7,
            ps.pb_bytes(
                1,
                ps.pb_bytes(
                    4,
                    ps.pb_bytes(
                        4,
                        ps.pb_bytes(2, ps.pb_str(1, "c_fresh99999999999") + ps.pb_str(2, "r_new"))
                        + ps.pb_bytes(5, ps.pb_str(1, "rc_new") + ps.pb_bytes(2, ps.pb_str(1, "No previous message"))),
                    ),
                ),
            ),
        ),
    )
    frame_b64 = base64.b64encode(wrong_frame).decode("ascii")

    class WrongCidResponse:
        status_code = 200
        headers: dict[str, str] = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def aiter_content(self):
            batch = json.dumps([[1, [frame_b64]]])
            yield f"{len(batch)}\n{batch}\n".encode()

    class WrongCidSession:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            batch = '[[0,["c","cont-sid"]]]'
            return SimpleNamespace(
                status_code=200, headers={"x-http-session-id": "cont-gs"}, text=f"{len(batch)}\n{batch}\n"
            )

        def stream(self, *args, **kwargs):
            return WrongCidResponse()

    monkeypatch.setattr(requests, "AsyncSession", WrongCidSession)

    async def run():
        emitted = []
        with pytest.raises(ps.ProcessSessionContinuationRejectedError) as exc_info:
            async for chunk in ps.stream_process_session(
                client=client,
                prompt="[tool_result:1] /tmp",
                model="neon",
                continuation=("c_expected12345678", "tok_old"),
                timeout=0.0,
            ):
                emitted.append(chunk)
        assert emitted == []
        assert exc_info.value.expected_cid == "c_expected12345678"
        assert exc_info.value.actual_cid == "c_fresh99999999999"

    asyncio.run(run())


def test_extract_process_session_server_token_decodes_json_unicode_escapes():
    token = "CAMSxQcV" + ("A" * 80) + "=="
    escaped_token = token.replace("=", "\\u003d")
    escaped_html = f'{{"d2zJAe":"AIzaSyAPW83vTESTKEY1234567890abcdefg","PI9WOb":"{escaped_token}"}}'
    assert ps.extract_process_session_server_token(escaped_html) == token
    assert ps.extract_process_session_server_token('{"PI9WOb":"short\\u003d"}') is None
    assert ps.extract_process_session_server_token('{"PI9WOb":"' + ("!" * 80) + '"}') is None


def test_build_process_session_headers_uses_cors_xhr_without_stale_ua():
    headers = ps.build_process_session_headers(language="zh-CN")
    assert "User-Agent" not in headers
    assert headers["Origin"] == "https://gemini.google.com"
    assert headers["Referer"] == "https://gemini.google.com/"
    assert headers["Accept"] == "*/*"
    assert headers["Accept-Language"] == "zh-CN,zh;q=0.9,en;q=0.8"
    assert headers["Sec-Fetch-Site"] == "same-site"
    assert headers["Sec-Fetch-Mode"] == "cors"
    assert headers["Sec-Fetch-Dest"] == "empty"
    assert headers["Sec-Fetch-User"] is None
    assert headers["Upgrade-Insecure-Requests"] is None


def test_process_session_auth_error_classified_as_auth_expired_and_invalidates_cache(monkeypatch):
    from curl_cffi import requests
    from gemini_web_core import client_manager
    from gemini_web_core.domain.results import DomainErrorCode, classify_exception

    monkeypatch.setenv("GEMINI_PSID", "auth-err-owner")
    cookies = {"__Secure-1PSID": "auth-err-owner", "SAPISID": "test-auth"}
    client = SimpleNamespace(_running=True, cookies=cookies, build_label="boq_test")
    monkeypatch.setattr(client_manager, "get_extra_cookies", lambda: cookies)

    account_key = hashlib.sha256(b"auth-err-owner").hexdigest()
    cache_key = f"{account_key}:{ps._cookie_fingerprint(cookies)}"
    ps._SHELL_CONFIG_CACHE[cache_key] = ("AIzaSyTestKey123456789012345678901234", "tok" * 25, ps.time.monotonic())

    class AuthRejectedSession:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            return SimpleNamespace(status_code=401, headers={}, text="unauthorized")

    monkeypatch.setattr(requests, "AsyncSession", AuthRejectedSession)

    async def run():
        with pytest.raises(ps.ProcessSessionAuthError) as exc_info:
            async for _ in ps.stream_process_session(client=client, prompt="hi", model="neon", timeout=10.0):
                pass
        assert exc_info.value.status_code == 401
        classified = classify_exception(exc_info.value)
        assert classified.error_code == DomainErrorCode.AUTH_EXPIRED.value
        assert cache_key not in ps._SHELL_CONFIG_CACHE

    asyncio.run(run())


def test_shell_config_cache_separates_rotated_psidts_and_scopes_cookies(monkeypatch):
    from curl_cffi.requests import Cookies
    from gemini_web_core import client_manager

    monkeypatch.setattr(client_manager, "get_configured_proxy", lambda: "http://127.0.0.1:7890")
    c1 = {
        "__Secure-1PSID": "same-psid",
        "__Secure-1PSIDTS": "ts-old",
        "OSID": "gemini-only-cookie",
        "LSID": "accounts-only-cookie",
    }
    c2 = {**c1, "__Secure-1PSIDTS": "ts-new"}
    assert ps._cookie_fingerprint(c1) != ps._cookie_fingerprint(c2)

    kwargs = ps._session_kwargs(c1)
    assert kwargs["proxy"] == "http://127.0.0.1:7890"
    assert isinstance(kwargs["cookies"], Cookies)


def test_session_service_expiry_checks_updated_at(monkeypatch):
    from gemini_web_core.session_manager import SessionService

    now = [1000.0]
    monkeypatch.setattr("gemini_web_core.session_manager.time.time", lambda: now[0])
    svc = SessionService(max_age=60)
    res = svc.create_session(SimpleNamespace(metadata=[]), model="neon")
    assert res.session is not None
    sid = res.session.session_id
    assert sid is not None
    now[0] = 1050.0
    svc._sessions[sid].updated_at = 1050.0
    now[0] = 1070.0  # created_at + 70 > 60, but updated_at + 20 < 60
    svc.cleanup_expired_sessions()
    assert sid in svc._sessions
    now[0] = 1120.0  # updated_at + 70 > 60
    svc.cleanup_expired_sessions()
    assert sid not in svc._sessions


def test_hot_reload_replaces_live_client_without_closing_or_clearing_in_place(monkeypatch, tmp_path):
    import json
    import time
    from gemini_web_core import client_manager as cm
    from gemini_web_core.cookie_manager import CookieManager

    cache_file = tmp_path / ".cli_browser_session.json"
    cache_file.write_text(
        json.dumps(
            {
                "verified_at": time.time(),
                "source": "browser_chrome:Default",
                "cookies": {"__Secure-1PSID": "psid-live", "__Secure-1PSIDTS": "ts-new"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GEMINI_PSID", "psid-live")
    monkeypatch.setenv("GEMINI_PSIDTS", "ts-old")
    monkeypatch.setenv("GEMINI_BROWSER_AUTO_LOAD", "true")
    monkeypatch.setattr(cm, "_verified_browser_session_cache_path", lambda: cache_file)
    monkeypatch.setattr(cm, "COOKIE_MANAGER_AVAILABLE", True)
    monkeypatch.setattr(cm, "prepare_browser_cookie_cache", lambda **_kw: None)

    cookie_mgr = CookieManager(auto_refresh=False)
    cookie_mgr.update_cookie("psid-live", "ts-old", source="browser_chrome:Default", notify=False)
    monkeypatch.setattr(cm, "get_cookie_manager", lambda: cookie_mgr)

    class FakeLiveClient:
        def __init__(self, label: str):
            self.label = label
            self._running = True
            self._cookies = {"__Secure-1PSID": "psid-live", "__Secure-1PSIDTS": "ts-old"}
            self.cookies = dict(self._cookies)
            self.closed = False
            self.account_status = None

        async def init(self, **_kw):
            self._running = True

        async def close(self):
            self.closed = True
            self._running = False

    old_client = FakeLiveClient("old")
    new_client = FakeLiveClient("new")
    mgr = cm.ClientManager()
    mgr._client = old_client
    mgr._initialized = True
    mgr._loaded_cache_sig = "old-sig"
    mgr._loaded_cache_stat = (0, 0)
    monkeypatch.setattr(mgr, "_build_client", lambda **_kw: new_client)

    async def run():
        resolved = await mgr.initialize()
        assert resolved is new_client
        # Critical invariant: the live client shared by in-flight requests was NEVER
        # closed or had its cookies cleared synchronously during hot-reload.
        assert old_client.closed is False
        assert old_client._cookies["__Secure-1PSIDTS"] == "ts-old"
        assert mgr._client is new_client

    asyncio.run(run())


def test_get_configured_proxy_caches_local_probe(monkeypatch):
    from gemini_web_core import client_manager as cm

    cm._PROXY_PROBE_CACHE.clear()
    calls = 0

    class DummySocket:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def fake_connect(_addr, timeout=None):
        nonlocal calls
        calls += 1
        return DummySocket()

    monkeypatch.setenv("GEMINI_PROXY", "http://127.0.0.1:17890")
    monkeypatch.setattr(cm.socket, "create_connection", fake_connect)
    assert cm.get_configured_proxy() == "http://127.0.0.1:17890"
    assert cm.get_configured_proxy() == "http://127.0.0.1:17890"
    assert calls == 1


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


def test_early_reader_failure_skips_post_prompt(monkeypatch):
    from curl_cffi import requests as curl_requests

    post_count = 0

    class EarlyFailSession:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, _url, **_kwargs):
            nonlocal post_count
            post_count += 1
            if post_count == 1:
                batch = '[[0,["c","sid-early"]]]'
                return SimpleNamespace(
                    status_code=200,
                    headers={"x-http-session-id": "gsid-early"},
                    text=f"{len(batch)}\n{batch}\n",
                )
            return SimpleNamespace(status_code=200, headers={}, text="ok")

        def stream(self, _method, _url, **_kwargs):
            class _Resp:
                status_code = 505
                headers = {}

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *_exc):
                    return False

            return _Resp()

    monkeypatch.setattr(curl_requests, "AsyncSession", EarlyFailSession)

    async def fake_shell_config(_cookies, _account_key):
        return "AIzaTestKey", "srv-token"

    monkeypatch.setattr(ps, "_ensure_shell_config", fake_shell_config)

    async def run():
        client = SimpleNamespace(cookies={"__Secure-1PSID": "psid-1", "SAPISID": "sap-1"})
        with pytest.raises(RuntimeError, match="HTTP 505"):
            async for _ in ps.stream_process_session(client=client, prompt="hi", timeout=5.0):
                pass

    asyncio.run(run())
    # Only handshake (r1) + init (r2); post_prompt (r3) was NOT dispatched on a dead channel.
    assert post_count == 2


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
    assert prompt_attempts == 2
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
