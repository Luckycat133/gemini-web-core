"""Unit tests for the exclusive-checkout persistent HTTP/2 AsyncSession pool."""

from __future__ import annotations

import asyncio

from gemini_web_core.services import process_session_http_pool as pool_mod
from gemini_web_core.services.process_session_http_pool import (
    borrow_process_session_http,
    close_process_session_http_pool,
    invalidate_process_session_http_pool,
)


class _FakeSession:
    created = 0

    def __init__(self, **kwargs):
        _FakeSession.created += 1
        self.id = _FakeSession.created
        self.kwargs = kwargs
        self.entered = False
        self.exited = False
        self.closed = False

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.exited = True
        self.closed = True

    async def close(self):
        self.closed = True


def test_http_pool_reuses_warm_session_with_aenter_lifecycle_and_isolates_by_key() -> None:
    async def run() -> None:
        _FakeSession.created = 0
        async with borrow_process_session_http(
            _FakeSession, lambda: {"cookies": {"a": "1"}}, pool_key="acct:fp1:", force_pool=True
        ) as (s1, _):
            assert s1.entered
            assert not s1.closed
        # Still open and reused on second sequential borrow with same key
        async with borrow_process_session_http(
            _FakeSession, lambda: {"cookies": {"a": "1"}}, pool_key="acct:fp1:", force_pool=True
        ) as (s2, _):
            assert s2 is s1
            assert _FakeSession.created == 1
        # Different cookie fingerprint creates isolated session
        async with borrow_process_session_http(
            _FakeSession, lambda: {"cookies": {"a": "2"}}, pool_key="acct:fp2:", force_pool=True
        ) as (s3, _):
            assert s3 is not s1
            assert s3.entered
            assert _FakeSession.created == 2
        await close_process_session_http_pool()
        assert s1.closed and s1.exited
        assert s3.closed and s3.exited

    asyncio.run(run())


def test_http_pool_exclusive_concurrent_checkout_and_unhealthy_retire() -> None:
    async def run() -> None:
        _FakeSession.created = 0
        async with borrow_process_session_http(
            _FakeSession, lambda: {}, pool_key="acct:fp1:", force_pool=True
        ) as (s1, mark_bad_1):
            # Concurrent borrower gets its OWN exclusive session (zero cookie-jar sharing!)
            async with borrow_process_session_http(
                _FakeSession, lambda: {}, pool_key="acct:fp1:", force_pool=True
            ) as (s2, _):
                assert s2 is not s1
                assert _FakeSession.created == 2
                mark_bad_1()
                assert not s1.closed
            # s2 exited healthy -> stays warm in idle pool
            assert not s2.closed
        # s1 exited unhealthy -> closed immediately via __aexit__
        assert s1.closed and s1.exited
        # Next borrow reuses warm s2 (no 3rd session needed)
        async with borrow_process_session_http(
            _FakeSession, lambda: {}, pool_key="acct:fp1:", force_pool=True
        ) as (s3, _):
            assert s3 is s2
            assert _FakeSession.created == 2
        await close_process_session_http_pool()
        assert s2.closed

    asyncio.run(run())


def test_http_pool_invalidate_prefix_and_in_flight_retirement() -> None:
    async def run() -> None:
        _FakeSession.created = 0
        async with borrow_process_session_http(
            _FakeSession, lambda: {}, pool_key="acctA:fp1:", force_pool=True
        ) as (s_idle_a, _):
            pass
        async with borrow_process_session_http(
            _FakeSession, lambda: {}, pool_key="acctB:fp1:", force_pool=True
        ) as (s_idle_b, _):
            pass
        assert not s_idle_a.closed and not s_idle_b.closed

        async with borrow_process_session_http(
            _FakeSession, lambda: {}, pool_key="acctA:fp2:", force_pool=True
        ) as (s_inflight_a, _):
            # Invalidate only acctA:* -> closes idle acctA session and marks in-flight acctA retired
            invalidate_process_session_http_pool("acctA:")
            await asyncio.sleep(0)
            assert s_idle_a.closed
            assert not s_idle_b.closed
            assert not s_inflight_a.closed
        # In-flight acctA session closes immediately upon exit instead of returning to idle pool
        assert s_inflight_a.closed
        assert not s_idle_b.closed
        await close_process_session_http_pool()
        assert s_idle_b.closed

    asyncio.run(run())


def test_http_pool_ttl_and_max_size_eviction(monkeypatch) -> None:
    async def run() -> None:
        _FakeSession.created = 0
        fake_now = [100.0]
        monkeypatch.setattr(pool_mod.time, "monotonic", lambda: fake_now[0])
        monkeypatch.setattr(pool_mod, "_POOL_IDLE_TTL_SECONDS", 10.0)
        monkeypatch.setattr(pool_mod, "_POOL_MAX_TOTAL_IDLE", 2)

        async with borrow_process_session_http(
            _FakeSession, lambda: {}, pool_key="k1", force_pool=True
        ) as (s1, _):
            pass
        async with borrow_process_session_http(
            _FakeSession, lambda: {}, pool_key="k2", force_pool=True
        ) as (s2, _):
            pass
        # Adding k3 overflows _POOL_MAX_TOTAL_IDLE=2 -> oldest idle k1 is evicted and closed
        async with borrow_process_session_http(
            _FakeSession, lambda: {}, pool_key="k3", force_pool=True
        ) as (s3, _):
            pass
        assert s1.closed
        assert not s2.closed and not s3.closed

        # Advance past TTL -> k2 and k3 expire and close on next borrow
        fake_now[0] += 15.0
        async with borrow_process_session_http(
            _FakeSession, lambda: {}, pool_key="k2", force_pool=True
        ) as (s4, _):
            assert s4 is not s2
            assert s2.closed and s3.closed
        await close_process_session_http_pool()
        assert s4.closed

    asyncio.run(run())


def test_http_pool_isolates_across_event_loops() -> None:
    _FakeSession.created = 0
    seen: list[_FakeSession] = []

    async def borrow_once() -> None:
        async with borrow_process_session_http(
            _FakeSession, lambda: {}, pool_key="acct:fp1:", force_pool=True
        ) as (sess, _):
            seen.append(sess)
        await close_process_session_http_pool()

    asyncio.run(borrow_once())
    asyncio.run(borrow_once())
    assert len(seen) == 2
    assert seen[0] is not seen[1]
    assert seen[0].closed and seen[1].closed


def test_http_pool_bypasses_non_curl_cffi_test_doubles_by_default() -> None:
    async def run() -> None:
        _FakeSession.created = 0
        async with borrow_process_session_http(
            _FakeSession, lambda: {}, pool_key="acct:fp1:"
        ) as (s1, _):
            assert not s1.closed
        # Non-curl_cffi double must be closed per call (not pooled)
        assert s1.closed
        async with borrow_process_session_http(
            _FakeSession, lambda: {}, pool_key="acct:fp1:"
        ) as (s2, _):
            assert s2 is not s1
        assert s2.closed

    asyncio.run(run())
