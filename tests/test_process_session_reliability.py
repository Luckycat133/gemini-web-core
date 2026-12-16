"""Regression tests for processSession stall detection, auth upload guard, and stream dedup."""

from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from gemini_web_core.services import process_session_transport as ps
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
                client, [str(path)], expected_account=owner, expected_session=session,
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
    monkeypatch.setattr(cm, "get_cookie_manager", lambda: SimpleNamespace(get_cookie=lambda: SimpleNamespace(source="browser_chrome:Default")))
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
            return SimpleNamespace(status_code=200, headers={"x-http-session-id": "cont-gs"}, text=f"{len(batch)}\n{batch}\n")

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
    escaped_html = (
        '{"d2zJAe":"AIzaSyAPW83vTESTKEY1234567890abcdefg",'
        f'"PI9WOb":"{escaped_token}"}}'
    )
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
