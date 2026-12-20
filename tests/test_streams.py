"""Unit tests for StreamTextAccumulator cumulative/delta normalization."""

from __future__ import annotations

from types import SimpleNamespace

from gemini_web_core.domain import StreamChunkSemantics
from gemini_web_core.services.streams import StreamTextAccumulator


def test_cumulative_stream_avoids_prefix_duplication_on_midstream_revision() -> None:
    acc = StreamTextAccumulator()
    p1 = acc.consume(SimpleNamespace(text="Checking provider configs for crouter: alpha"))
    p2 = acc.consume(SimpleNamespace(text="Checking provider configs for crouter: beta"))
    p3 = acc.consume(SimpleNamespace(text="Checking provider configs for crouter: beta and gamma"))

    assert p1 == "Checking provider configs for crouter: alpha"
    assert p2 == "beta"
    assert p3 == " and gamma"
    assert acc.metadata.chunk_semantics == StreamChunkSemantics.CUMULATIVE


def test_unlabelled_delta_stream_still_appends_distinct_chunks() -> None:
    acc = StreamTextAccumulator()
    assert acc.consume(SimpleNamespace(text="Hello")) == "Hello"
    assert acc.consume(SimpleNamespace(text=" world")) == " world"
    assert acc.consume(SimpleNamespace(text="!")) == "!"
    assert acc.text == "Hello world!"
    assert acc.metadata.chunk_semantics == StreamChunkSemantics.MIXED


def test_cumulative_stream_ignores_shorter_prefix_regression() -> None:
    acc = StreamTextAccumulator()
    assert acc.consume(SimpleNamespace(text="Hello world")) == "Hello world"
    assert acc.consume(SimpleNamespace(text="Hello")) == ""
    assert acc.consume(SimpleNamespace(text="Hello world!")) == "!"
    assert acc.text == "Hello world!"
    assert acc.metadata.chunk_semantics == StreamChunkSemantics.CUMULATIVE


def test_explicit_cumulative_replacement_never_repeats_identical_error_frames() -> None:
    from gemini_web_core.constants import is_generation_failure_reply
    from gemini_web_core.services.process_session_transport import (
        ProcessSessionChunk,
        _extract_candidate,
        pb_bytes,
        pb_str,
    )

    err = "I seem to be encountering an error. Can I try something else for you?"
    acc = StreamTextAccumulator()
    p1 = acc.consume(ProcessSessionChunk(text='<tool_call>\n{"name": "Bash", "arguments": {"command": "ls"}}\n</tool_call>'))
    p2 = acc.consume(ProcessSessionChunk(text=err))
    p3 = acc.consume(ProcessSessionChunk(text=err))
    p4 = acc.consume(ProcessSessionChunk(text=err, is_final=True))

    assert "<tool_call>" in p1
    assert p2 == err
    assert p3 == ""
    assert p4 == ""
    assert acc.metadata.chunk_semantics == StreamChunkSemantics.CUMULATIVE

    # Constants recognition covers 1x and 3x repeated upstream error phrases.
    assert is_generation_failure_reply(err)
    assert is_generation_failure_reply(err * 3)
    assert is_generation_failure_reply(
        "I'm having a hard time fulfilling your request. Can I help you with something else instead?" * 3
    )

    # _extract_candidate collapses repeated identical error subfields inside fn=2.
    cand = pb_str(1, "rc_123") + pb_bytes(2, pb_str(1, err) + pb_str(1, err) + pb_str(1, err))
    rcid, text, thoughts = _extract_candidate(cand)
    assert rcid == "rc_123"
    assert text == err
    assert thoughts == ""


def test_extract_candidate_error_dedup_and_mixed_parts() -> None:
    from gemini_web_core.services.process_session_transport import (
        _extract_candidate,
        pb_bytes,
        pb_str,
    )

    err = "I seem to be encountering an error. Can I try something else for you?"

    # Repeated failure notices with empty/whitespace-only entries collapse to one error.
    cand_gaps = pb_str(1, "rc_err") + pb_bytes(
        2,
        pb_str(1, "")
        + pb_str(1, err)
        + pb_str(1, "   \n  ")
        + pb_str(1, f" {err} ")
        + pb_str(1, err),
    )
    rcid, text, thoughts = _extract_candidate(cand_gaps)
    assert rcid == "rc_err"
    assert text == err
    assert thoughts == ""

    # Mixed valid text + failure notice is NOT collapsed.
    cand_mixed = pb_str(1, "rc_mix") + pb_bytes(
        2,
        pb_str(1, "Partial valid output. ") + pb_str(1, err),
    )
    rcid, text, thoughts = _extract_candidate(cand_mixed)
    assert rcid == "rc_mix"
    assert text == f"Partial valid output. {err}"
    assert thoughts == ""


def test_ensure_browser_cookie_prefers_cached_session_when_on_demand_helper_installed(monkeypatch) -> None:
    from gemini_web_core import client_manager as cm_mod
    from gemini_web_core.services import browser_cookie_refresh as bcr

    monkeypatch.delenv("GEMINI_PSID", raising=False)
    monkeypatch.delenv("GEMINI_PSIDTS", raising=False)
    monkeypatch.setattr(cm_mod, "browser_cookie_auto_load_enabled", lambda: True)
    monkeypatch.setattr(cm_mod, "COOKIE_MANAGER_AVAILABLE", True)
    monkeypatch.setattr(bcr, "_installed_on_demand_helper", lambda: True)
    monkeypatch.setattr(cm_mod, "_verified_browser_session_cache_signature", lambda: "sig-cached-1")

    def fake_load(*, allow_stale: bool = False):
        if allow_stale:
            return ({"__Secure-1PSID": "psid-cached", "__Secure-1PSIDTS": "ts-cached"}, "browser_chrome:Default")
        return None

    monkeypatch.setattr(cm_mod, "_load_verified_browser_session_cache", fake_load)

    discover_called = False
    updated: dict[str, object] = {}

    class FakeCookieManager:
        def update_cookie(self, psid, psidts, **kwargs):
            updated["psid"] = psid
            updated["psidts"] = psidts
            updated["source"] = kwargs.get("source")
            return True

        def discover_browser_cookies(self, **_kwargs):
            nonlocal discover_called
            discover_called = True
            raise AssertionError("Should not probe Chrome directly when on-demand helper & cached session exist")

    monkeypatch.setattr(cm_mod, "get_cookie_manager", lambda: FakeCookieManager())

    mgr = cm_mod.ClientManager()
    mgr.ensure_browser_cookie()

    assert discover_called is False
    assert updated == {"psid": "psid-cached", "psidts": "ts-cached", "source": "browser_chrome:Default"}
    assert mgr._loaded_cache_sig == "sig-cached-1"


def test_ensure_browser_cookie_skips_stale_cache_when_rejected(monkeypatch) -> None:
    from gemini_web_core import client_manager as cm_mod
    from gemini_web_core.services import browser_cookie_refresh as bcr

    monkeypatch.delenv("GEMINI_PSID", raising=False)
    monkeypatch.delenv("GEMINI_PSIDTS", raising=False)
    monkeypatch.setattr(cm_mod, "browser_cookie_auto_load_enabled", lambda: True)
    monkeypatch.setattr(cm_mod, "COOKIE_MANAGER_AVAILABLE", True)
    monkeypatch.setattr(bcr, "_installed_on_demand_helper", lambda: True)
    monkeypatch.setattr(cm_mod, "_verified_browser_session_cache_signature", lambda: "sig-rejected")

    stale_calls = 0

    def fake_load(*, allow_stale: bool = False):
        nonlocal stale_calls
        if allow_stale:
            stale_calls += 1
            return ({"__Secure-1PSID": "psid-stale", "__Secure-1PSIDTS": "ts-stale"}, "browser_chrome:Default")
        return None

    monkeypatch.setattr(cm_mod, "_load_verified_browser_session_cache", fake_load)

    discover_called = False

    class FakeDiscovery:
        reason = None
        cookies = {}

    class FakeCookieManager:
        def update_cookie(self, psid, psidts, **kwargs):
            raise AssertionError("Should not update cookie from rejected stale cache")

        def discover_browser_cookies(self, **_kwargs):
            nonlocal discover_called
            discover_called = True
            return FakeDiscovery()

    monkeypatch.setattr(cm_mod, "get_cookie_manager", lambda: FakeCookieManager())

    mgr = cm_mod.ClientManager()
    mgr._rejected_stale_cache_sig = "sig-rejected"

    try:
        mgr.ensure_browser_cookie()
        raise AssertionError("Expected ClientAuthenticationRequired when no valid cookie is available")
    except cm_mod.ClientAuthenticationRequired:
        pass

    assert stale_calls == 0
    assert discover_called is True
