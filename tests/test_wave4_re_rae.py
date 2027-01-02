"""Unit tests for Wave 4 RE + RAE P0/P1/P2 capabilities."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from gemini_web_core.constants import RPC
from gemini_web_core.domain.results import DomainErrorCode, classify_exception, result_from_exception
from gemini_web_core.domain.web_tasks import TASK_STATUS_INPUT_REQUIRED
from gemini_web_core.infrastructure.bard_error_codes import (
    ACCOUNT_GATE_CODES,
    ACTIVITY_REQUIRED_CODES,
    AUTH_EXPIRED_CODES,
    QUOTA_EXHAUSTED_CODES,
    REMY_RUNTIME_ERROR_CODES,
    SESSION_EVICT_CODES,
    THROTTLE_OVERLOAD_CODES,
    TRANSIENT_SERVICE_CODES,
    classify_bard_error_code,
    extract_bard_error_code,
    strip_traceback_code_lines,
)
from gemini_web_core.infrastructure.cdp_cookie_fallback import (
    fetch_gemini_cookies_via_cdp,
    find_devtools_active_port,
    resolve_cdp_http_url,
)
from gemini_web_core.infrastructure.drift_canary import SHAPE_VERSION, broken_since, shape_of
from gemini_web_core.infrastructure.extended_rpcs import (
    abort_generation,
    batch_delete_conversations_rpc,
    build_create_custom_gem_payload,
    create_custom_gem,
    get_artifact_version,
    get_storage_quota,
    list_artifact_versions,
    list_controlling_devices,
    list_custom_mcp_servers,
    list_registered_devices,
    search_conversations,
)
from gemini_web_core.infrastructure.redaction import REDACTED, REDACTED_HOME, redact_mapping, redact_text
from gemini_web_core.infrastructure.task_confirmation import (
    extract_elicitation_uris,
    is_elicitation_card_uri,
    native_elicitation_rejection_reason,
)
from gemini_web_core.remote_chat_cleanup_manager import RemoteChatCleanupManager
from gemini_web_core.services.browser_cookie_refresh import refresh_browser_cookies_via_cdp
from gemini_web_core.services.process_session_protocol import _DEFAULT_BUILD_LABEL
from gemini_web_core.services.web_task_approval_cards import pending_web_task_card
from gemini_web_core.thinking_client_transport import ThinkingClientTransportMixin


def _wrb_response(rpc_id: str, body: object) -> SimpleNamespace:
    inner = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    outer = json.dumps([["wrb.fr", rpc_id, inner, None, None, None, "generic"]], ensure_ascii=False)
    return SimpleNamespace(text=f")]}}'\n\n{len(outer)}\n{outer}\n")


# 1. BardErrorCode + traceback-safe classifier
def test_bard_error_code_buckets_and_traceback_safe_extraction() -> None:
    assert 1088 in THROTTLE_OVERLOAD_CODES
    assert 1162 in TRANSIENT_SERVICE_CODES
    assert 1030 in QUOTA_EXHAUSTED_CODES
    assert 1016 in AUTH_EXPIRED_CODES
    assert 1041 in ACTIVITY_REQUIRED_CODES
    assert 1097 in SESSION_EVICT_CODES
    assert 1062 in ACCOUNT_GATE_CODES
    assert 1209 in REMY_RUNTIME_ERROR_CODES

    assert classify_bard_error_code(1088).bucket == "throttle_overload"
    assert classify_bard_error_code(1088).retryable is True
    assert classify_bard_error_code(1162).http_status == 503
    assert classify_bard_error_code(1030).retryable is False
    assert classify_bard_error_code(1016).http_status == 401
    assert classify_bard_error_code(1041).bucket == "activity_required"
    assert classify_bard_error_code(1097).evict_sticky is True
    assert classify_bard_error_code(1062).bucket == "account_gate"
    assert classify_bard_error_code(1209).bucket == "remy_runtime_error"

    # Traceback quoting code with `429` or `1016` must NOT poison error classification.
    tb = (
        "Traceback (most recent call last):\n"
        '  File "demo.py", line 10, in handle\n'
        "    if status_code == 429 or error_code == 1016:\n"
        "RuntimeError: upstream BardErrorCode: 1088\n"
    )
    stripped = strip_traceback_code_lines(tb)
    assert "429" not in stripped
    assert "1016" not in stripped
    assert extract_bard_error_code(tb) == 1088

    res = classify_exception(RuntimeError(tb))
    assert res.error is not None
    assert res.error.code == DomainErrorCode.RATE_LIMITED
    assert res.retryable is True

    # Numeric BardErrorCode 1041 -> CAPABILITY_UNAVAILABLE with diagnostic details.
    diag = result_from_exception(
        RuntimeError("upstream failure code 1041"),
        logger=logging.getLogger("test.wave4"),
        operation="test_op",
    )
    assert diag.error is not None
    assert diag.error.code == DomainErrorCode.CAPABILITY_UNAVAILABLE
    assert diag.meta.details["bard_error_code"] == 1041
    assert diag.meta.details["bard_error_name"] == "REQUIRES_ACTIVITY_ON"


# 2. BU8M4c BatchDeleteConversations & NkpXw AbortGeneration
def test_batch_delete_conversations_and_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert RPC.BATCH_DELETE_CONVERSATIONS == "BU8M4c"
    assert RPC.ABORT_GENERATION == "NkpXw"

    calls: list[tuple[str, str]] = []

    class _FakeClient:
        async def _batch_execute(self, reqs, **kwargs):
            for req in reqs:
                calls.append((req.rpcid, req.payload))
            return _wrb_response("BU8M4c", [])

    mgr = RemoteChatCleanupManager(
        store_path=tmp_path / "cleanup.db",
        account_key_provider=lambda: "acct-batch-1",
        cleanup_guard=lambda _cid: False,
    )
    c1, c2 = "c_1111111111111111", "c_2222222222222222"
    mgr.schedule_cleanup_result(c1, delete_after_seconds=0, dispatch=False)
    mgr.schedule_cleanup_result(c2, delete_after_seconds=0, dispatch=False)

    obs = asyncio.run(mgr.cleanup_due_chat_results(client=_FakeClient()))
    assert len(obs) == 2
    assert all(item.state.value == "completed" for item in obs)
    assert calls and calls[0][0] == "BU8M4c"
    assert json.loads(calls[0][1]) == [[c1, c2]]

    # Fallback path when BU8M4c raises.
    class _FailingBatchClient:
        async def _batch_execute(self, reqs, **kwargs):
            raise RuntimeError("BU8M4c unavailable")

    c3, c4 = "c_3333333333333333", "c_4444444444444444"
    mgr.schedule_cleanup_result(c3, delete_after_seconds=0, dispatch=False)
    mgr.schedule_cleanup_result(c4, delete_after_seconds=0, dispatch=False)
    fallback_cids: list[str] = []

    async def _fake_delete_chat_result(cid, **kwargs):
        from gemini_web_core.domain import CleanupObservation, CleanupState

        fallback_cids.append(cid)
        return CleanupObservation(state=CleanupState.COMPLETED, upstream_chat_id=cid)

    monkeypatch.setattr(mgr, "delete_chat_result", _fake_delete_chat_result)
    obs2 = asyncio.run(mgr.batch_delete_conversations([c3, c4], client=_FailingBatchClient()))
    assert fallback_cids == [c3, c4]
    assert len(obs2) == 2


def test_abort_generation_success_and_nonfatal_timeout() -> None:
    recorded: list[tuple[str, str]] = []

    class _OkClient(ThinkingClientTransportMixin):
        async def _batch_execute(self, reqs, **kwargs):
            for req in reqs:
                recorded.append((req.rpcid, req.payload))
            return _wrb_response("NkpXw", [])

    client = _OkClient()
    ok = asyncio.run(client.abort_generation("c_1234567890abcdef", "r_abcdef"))
    assert ok is True
    assert recorded == [("NkpXw", '[["c_1234567890abcdef","r_abcdef"]]')]
    ok2 = asyncio.run(client.abort_generation("c_1234567890abcdef"))
    assert ok2 is True
    assert recorded[-1] == ("NkpXw", '[["c_1234567890abcdef"]]')

    class _SlowClient:
        async def _batch_execute(self, reqs, **kwargs):
            await asyncio.sleep(5)

    assert asyncio.run(abort_generation(_SlowClient(), "c_1234567890abcdef", timeout=0.05)) is False
    assert asyncio.run(abort_generation(None, "c_1234567890abcdef")) is False


# 3. oMH3Zd 17-element custom Gem creation & _DEFAULT_BUILD_LABEL
def test_create_custom_gem_17_element_schema_and_build_label() -> None:
    assert _DEFAULT_BUILD_LABEL == "boq_gemini-web-uiserver_20261218.13_p0"

    payload = build_create_custom_gem_payload(name="Code Reviewer", prompt="Review diffs", description="Strict")
    assert len(payload) == 1
    meta = payload[0]
    assert len(meta) == 17
    assert meta[0] == "Code Reviewer"
    assert meta[1] == "Strict"
    assert meta[2] == "Review diffs"
    assert meta[4] == []
    assert meta[7] == []
    assert meta[8] is False
    assert meta[9] is False
    assert meta[10] == 1
    assert meta[11] == []
    assert meta[16] == [1]

    captured: list[tuple[str, str, str]] = []

    class _GemClient(ThinkingClientTransportMixin):
        async def _batch_execute(self, reqs, *, source_path="/app", **kwargs):
            captured.append((reqs[0].rpcid, reqs[0].payload, source_path))
            return _wrb_response("oMH3Zd", ["gem_abc123"])

    gem = asyncio.run(_GemClient().create_gem("Code Reviewer", "Review diffs", "Strict"))
    assert gem.id == "gem_abc123"
    assert gem.name == "Code Reviewer"
    assert gem.predefined is False
    assert captured[0][0] == "oMH3Zd"
    assert captured[0][2] == "/gems/create"

    direct = asyncio.run(create_custom_gem(_GemClient(), name="Helper", prompt="Be concise"))
    assert direct["id"] == "gem_abc123"


# 4. Shared multi-encoding redaction
def test_multi_encoding_redaction_text_and_mapping() -> None:
    secret = "MySecretToken!+/=987654"
    url_encoded = quote(secret, safe="")
    b64_aligned0 = base64.b64encode(secret.encode()).decode()
    b64_aligned1 = base64.b64encode(b"x" + secret.encode()).decode()
    b64_aligned2 = base64.b64encode(b"xx" + secret.encode()).decode()

    sample = (
        f"raw={secret} url={url_encoded} b0={b64_aligned0} b1={b64_aligned1} b2={b64_aligned2}\n"
        "Cookie: __Secure-1PSID=abc123secret; SIDCC=xyz789; Path=/; HttpOnly\n"
        "Authorization: SAPISIDHASH 1700000000_abcdef0123456789abcdef\n"
        "path=/Users/demo/private/file.txt\n"
        "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcw\n-----END PRIVATE KEY-----"
    )
    scrubbed = redact_text(sample, known_secrets=[secret])
    assert secret not in scrubbed
    assert url_encoded not in scrubbed
    assert b64_aligned0 not in scrubbed
    assert "abc123secret" not in scrubbed
    assert "xyz789" not in scrubbed
    assert "__Secure-1PSID=" in scrubbed  # Cookie name preserved
    assert "Path=/" in scrubbed
    assert "abcdef0123456789abcdef" not in scrubbed
    assert "/Users/demo" not in scrubbed
    assert REDACTED_HOME in scrubbed
    assert "BEGIN PRIVATE KEY" not in scrubbed
    assert REDACTED in scrubbed

    mapped = redact_mapping(
        {"Authorization": "Bearer supersecrettoken1234", "Cookie": "SID=val1; HSID=val2", "note": "/Users/demo/a"},
        known_secrets=[secret],
    )
    assert mapped["Authorization"] == REDACTED
    assert mapped["Cookie"] == f"SID={REDACTED}; HSID={REDACTED}"
    assert mapped["note"] == f"{REDACTED_HOME}/a"


# 5. Chrome 146+ CDP cookie fallback
def test_cdp_cookie_fallback_and_browser_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import nullcontext

    # DevToolsActivePort parsing + symlink refusal
    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text("9222\n/devtools/browser/test-id\n", encoding="utf-8")
    monkeypatch.setattr(
        "gemini_web_core.infrastructure.cdp_cookie_fallback.socket.create_connection",
        lambda _addr, timeout=1.0: nullcontext(),
    )
    assert find_devtools_active_port(tmp_path) == (9222, "/devtools/browser/test-id")

    link_dir = tmp_path / "linkdir"
    link_dir.mkdir()
    (link_dir / "DevToolsActivePort").symlink_to(port_file)
    assert find_devtools_active_port(link_dir) is None

    # Hostname resolution (container DNS -> IPv4)
    monkeypatch.setattr(
        "gemini_web_core.infrastructure.cdp_cookie_fallback.socket.gethostbyname", lambda _h: "127.0.0.1"
    )
    assert resolve_cdp_http_url("http://chrome-host:9222") == "http://127.0.0.1:9222"

    # End-to-end mocked CDP HTTP + WS cookie extraction
    monkeypatch.setattr(
        "gemini_web_core.infrastructure.cdp_cookie_fallback._discover_ws_url_from_http",
        lambda _url, *, timeout=5.0: "ws://127.0.0.1:9222/devtools/browser/1",
    )
    monkeypatch.setattr(
        "gemini_web_core.infrastructure.cdp_cookie_fallback._cdp_get_cookies_over_ws",
        lambda _ws_url, *, timeout=5.0: [
            {"name": "__Secure-1PSID", "value": "psid-cdp-1", "domain": ".google.com"},
            {"name": "__Secure-1PSIDTS", "value": "psidts-cdp-1", "domain": "google.com"},
            {"name": "__Secure-1PSIDCC", "value": "spoofed-evil", "domain": "evilgoogle.com"},
            {"name": "unrelated", "value": "skip", "domain": ".example.com"},
        ],
    )
    cookies = fetch_gemini_cookies_via_cdp(cdp_url="http://127.0.0.1:9222")
    assert cookies == {"__Secure-1PSID": "psid-cdp-1", "__Secure-1PSIDTS": "psidts-cdp-1"}
    assert "spoofed-evil" not in cookies.values()

    # Wired into browser_cookie_refresh.refresh_browser_cookies_via_cdp
    saved: list[tuple[dict[str, str], str]] = []
    monkeypatch.setattr(
        "gemini_web_core.client_manager._save_verified_browser_session_cache",
        lambda data, source, **kw: saved.append((dict(data), source)) or True,
    )
    monkeypatch.setattr("gemini_web_core.client_manager._verified_browser_session_cache_signature", lambda: "sig-cdp-1")
    refreshed = asyncio.run(refresh_browser_cookies_via_cdp("psid-cdp-1", cdp_url="http://127.0.0.1:9222"))
    assert refreshed is not None
    assert refreshed.source == "chrome_cdp"
    assert refreshed.cookies["__Secure-1PSIDTS"] == "psidts-cdp-1"
    assert saved and saved[0][1] == "chrome_cdp"


# 6. Value-free structural drift canary
def test_drift_canary_value_free_and_diff() -> None:
    baseline = shape_of(
        {
            "chat_id": "c_secret_value_never_kept",
            "__Secure-1PSID": "secret-cookie-value",
            "turns": [{"id": "t1", "text": "hello"}, {"id": "t2", "text": "world"}],
            "meta": {"count": 2},
        }
    )
    serialized = json.dumps(baseline)
    assert baseline["shape_version"] == SHAPE_VERSION
    assert "c_secret_value_never_kept" not in serialized
    assert "secret-cookie-value" not in serialized
    assert "__Secure-1PSID" not in serialized
    assert "field-" in serialized

    # Missing required field + type change detected by broken_since
    drifted = shape_of(
        {
            "chat_id": 12345,
            "turns": [{"id": "t1"}],
        }
    )
    issues = broken_since(baseline, drifted)
    assert any("chat_id" in issue and "type changed" in issue for issue in issues)
    assert any("meta" in issue and "missing" in issue for issue in issues)
    assert any("turns[].text" in issue for issue in issues)


# 7. High-value read-only extended RPCs
def test_extended_readonly_rpcs() -> None:
    responses = {
        "qNCTkf": [[["c_aaa", "First Chat", "snippet one"]], "tok_next"],
        "jhFLFf": [[["dev_1", "MacBook Pro", "macOS"]]],
        "mQBswd": [[["ctrl_1", "Gemini Desktop", "active"]]],
        "yrsZZd": [[250, 1000]],
        "VNbbrc": [[["ver_1", "Draft v1"], ["ver_2", "Final v2"]]],
        "vCj0tc": ["Final v2", "print('hello world from canvas')"],
        "SFvMZb": [[["srv_1", "Local MCP", "https://mcp.example.test/sse"]], None],
        "BU8M4c": [],
    }

    class _RpcClient:
        async def _batch_execute(self, reqs, **kwargs):
            rpc_id = reqs[0].rpcid
            return _wrb_response(rpc_id, responses[rpc_id])

    client = _RpcClient()
    search = asyncio.run(search_conversations(client, "hello"))
    assert search["count"] == 1
    assert search["items"][0]["chat_id"] == "c_aaa"
    assert search["next_page_token"] == "tok_next"

    reg = asyncio.run(list_registered_devices(client))
    assert reg["count"] == 1 and reg["devices"][0]["device_id"] == "dev_1"

    ctrl = asyncio.run(list_controlling_devices(client))
    assert ctrl["count"] == 1 and ctrl["controlling_devices"][0]["device_id"] == "ctrl_1"

    quota = asyncio.run(get_storage_quota(client))
    assert quota["used_bytes"] == 250 and quota["limit_bytes"] == 1000 and quota["percent_used"] == 25.0

    versions = asyncio.run(list_artifact_versions(client, "art_1"))
    assert versions["count"] == 2 and versions["versions"][1]["version_id"] == "ver_2"

    ver = asyncio.run(get_artifact_version(client, "ver_2"))
    assert "hello world" in ver["content"]

    mcps = asyncio.run(list_custom_mcp_servers(client))
    assert mcps["count"] == 1 and mcps["servers"][0]["url"] == "https://mcp.example.test/sse"

    # Batch RPC direct call smoke
    assert asyncio.run(batch_delete_conversations_rpc(client, ["c_aaa", "c_bbb"])) is True


# 8. Elicitation URIs & closed-mandate / EECC denial recognition
def test_elicitation_uris_and_non_approvable_cards() -> None:
    assert is_elicitation_card_uri("elicit:abc-123") is True
    assert is_elicitation_card_uri("elicit:remote:xyz_99") is True
    assert is_elicitation_card_uri("action_card_content/card_42") is True
    assert is_elicitation_card_uri("https://example.com") is False

    def _make_candidate(cards_list):
        details = [None] * 35
        details[34] = cards_list
        cand = [None] * 13
        cand[0] = "rc_123456"
        cand[8] = [2]
        cand[12] = details
        return cand

    closed_cand = _make_candidate([["elicit:remote:m1", {"type": "RemyClosedMandateCard"}]])
    assert extract_elicitation_uris(closed_cand) == ["elicit:remote:m1"]
    assert native_elicitation_rejection_reason(closed_cand)[0] == "closed_mandate"

    closed_pending = pending_web_task_card(
        {
            "latest_verified": True,
            "upstream_status": TASK_STATUS_INPUT_REQUIRED,
            "chat_id": "c_1234567890abcdef",
            "response_id": "r_123456",
            "candidate": closed_cand,
        }
    )
    assert closed_pending is not None
    assert closed_pending.summary.kind == "closed_mandate"
    assert closed_pending.summary.state == "non_approvable"
    assert closed_pending.confirmation["input_card"]["unsupported"] is True
    assert closed_pending.confirmation["input_card"]["remote_elicitation"] is True

    eecc_cand = _make_candidate([["elicit:e99", {"reason": "workspaceDeniedByEecc"}]])
    eecc_pending = pending_web_task_card(
        {
            "latest_verified": True,
            "upstream_status": TASK_STATUS_INPUT_REQUIRED,
            "chat_id": "c_1234567890abcdef",
            "response_id": "r_123456",
            "candidate": eecc_cand,
        }
    )
    assert eecc_pending is not None
    assert eecc_pending.summary.kind == "workspace_denied_by_eecc"
    assert eecc_pending.summary.state == "non_approvable"
    assert eecc_pending.confirmation["input_card"]["elicitation_uris"] == ["elicit:e99"]


def test_cdp_ws_handshake_fragmented_frames_and_empty_peer(monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib
    from gemini_web_core.infrastructure.cdp_cookie_fallback import _cdp_get_cookies_over_ws

    # 1. Peer closes with empty response -> returns [] cleanly (no IndexError).
    class _EmptySock:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def settimeout(self, _t):
            pass

        def sendall(self, _data):
            pass

        def recv(self, _n):
            return b""

    monkeypatch.setattr(
        "gemini_web_core.infrastructure.cdp_cookie_fallback.socket.create_connection",
        lambda _addr, timeout=5.0: _EmptySock(),
    )
    assert _cdp_get_cookies_over_ws("ws://127.0.0.1:9222/devtools/browser/1", timeout=2.0) == []

    # 2. Combined 101 + trailing fragmented WS frames (FIN=0 + continuation FIN=1) reassemble cleanly.
    payload_bytes = json.dumps(
        {"id": 1, "result": {"cookies": [{"name": "__Secure-1PSID", "value": "frag-ok", "domain": ".google.com"}]}}
    ).encode("utf-8")
    mid = len(payload_bytes) // 2
    part1, part2 = payload_bytes[:mid], payload_bytes[mid:]
    frame1 = bytes([0x01, len(part1)]) + part1  # FIN=0, opcode=1 (text)
    frame2 = bytes([0x80, len(part2)]) + part2  # FIN=1, opcode=0 (continuation)

    class _FragmentedSock:
        def __init__(self) -> None:
            self._chunks: list[bytes] = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def settimeout(self, _t):
            pass

        def sendall(self, data: bytes) -> None:
            if data.startswith(b"GET "):
                key = next(
                    line.split(b":", 1)[1].strip()
                    for line in data.splitlines()
                    if line.lower().startswith(b"sec-websocket-key:")
                )
                accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()).decode(
                    "ascii"
                )
                handshake = (f"HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode(
                    "ascii"
                )
                # Deliver handshake + first WS frame in a SINGLE recv chunk!
                self._chunks = [handshake + frame1, frame2]

        def recv(self, _n: int) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        "gemini_web_core.infrastructure.cdp_cookie_fallback.socket.create_connection",
        lambda _addr, timeout=5.0: _FragmentedSock(),
    )
    cookies = _cdp_get_cookies_over_ws("ws://127.0.0.1:9222/devtools/browser/1", timeout=2.0)
    assert cookies == [{"name": "__Secure-1PSID", "value": "frag-ok", "domain": ".google.com"}]

    # 3. wss:// uses TLS wrap_socket + default port 443.
    tls_calls: list[tuple[tuple[str, int], str]] = []

    class _FakeSslCtx:
        def wrap_socket(self, raw_sock, *, server_hostname: str):
            tls_calls.append((last_addr[0], server_hostname))
            return _FragmentedSock()

    last_addr: list[tuple[str, int]] = []

    def _connect(addr, timeout=5.0):
        last_addr.append(addr)
        return _EmptySock()

    monkeypatch.setattr("gemini_web_core.infrastructure.cdp_cookie_fallback.socket.create_connection", _connect)
    monkeypatch.setattr(
        "gemini_web_core.infrastructure.cdp_cookie_fallback.ssl.create_default_context", lambda: _FakeSslCtx()
    )
    wss_cookies = _cdp_get_cookies_over_ws("wss://cdp.example.test/devtools/browser/1", timeout=2.0)
    assert wss_cookies == [{"name": "__Secure-1PSID", "value": "frag-ok", "domain": ".google.com"}]
    assert tls_calls == [(("cdp.example.test", 443), "cdp.example.test")]


def test_process_session_error_redacts_before_truncating() -> None:
    from gemini_web_core.services.process_session_frame_handler import handle_stream_batch_item

    queue: asyncio.Queue[object] = asyncio.Queue()
    secret_val = "TOPSECRET_SPLIT_TOKEN_9876543210"
    payload_obj = {"error": "x" * 195, "access_token": secret_val}
    raw_len = len(json.dumps(payload_obj, ensure_ascii=False))
    assert raw_len > 240  # Raw secret straddles the 240-char truncation boundary.
    state = {
        "last_seq": 0,
        "recovered_cid": None,
        "recovery_identity_confirmed": False,
        "sid_failure": None,
        "terminal_observed": False,
        "channel_valid": True,
    }
    config = {
        "account_key": "acct",
        "req_uuid": "req-1",
        "model": "flash",
        "continuation": None,
        "noop_stall_seconds": 30.0,
        "parse_frame": lambda _b: None,
        "time_mod": SimpleNamespace(monotonic=lambda: 0.0),
    }
    done = asyncio.run(
        handle_stream_batch_item(
            [1, {"__sm__": payload_obj}],
            queue=queue,
            state=state,
            config=config,
            reader_ctx={},
        )
    )
    assert done is True
    err = queue.get_nowait()
    assert isinstance(err, RuntimeError)
    assert "TOPSECRET_SPLIT" not in str(err)
    assert REDACTED in str(err)
