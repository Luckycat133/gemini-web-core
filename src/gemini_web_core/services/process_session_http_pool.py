"""Exclusive-checkout persistent HTTP/2 + TLS AsyncSession pool for /v1/processSession."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
import os
import time
from typing import Any
import weakref

_POOL_MAX_IDLE_PER_KEY = 6
_POOL_MAX_TOTAL_IDLE = 8
_POOL_IDLE_TTL_SECONDS = 300.0


@dataclass(eq=False)
class _PooledSession:
    key: str
    session: Any
    last_used: float
    entered: bool = False
    retired: bool = False


@dataclass
class _LoopPoolState:
    idle: OrderedDict[str, list[_PooledSession]] = field(default_factory=OrderedDict)
    in_flight: set[_PooledSession] = field(default_factory=set)
    close_tasks: set[asyncio.Task[Any]] = field(default_factory=set)
    closed: bool = False


_POOLS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopPoolState] = (
    weakref.WeakKeyDictionary()
)


def _pool_enabled() -> bool:
    raw = os.environ.get("GEMINI_PS_HTTP_POOL", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _is_poolable_session_class(session_cls: Any) -> bool:
    """Only pool real curl_cffi AsyncSession instances; let test doubles bypass cleanly."""
    module_name = str(getattr(session_cls, "__module__", "") or "")
    return module_name.startswith("curl_cffi")


def _loop_state() -> _LoopPoolState:
    loop = asyncio.get_running_loop()
    state = _POOLS.get(loop)
    if state is None or state.closed:
        state = _LoopPoolState()
        _POOLS[loop] = state
    return state


async def _enter_session(session: Any) -> tuple[Any, bool]:
    aenter = getattr(session, "__aenter__", None)
    if callable(aenter):
        try:
            entered_obj = await aenter()
        except Exception:
            await _close_session_obj(session, entered=False)
            raise
        return (entered_obj if entered_obj is not None else session), True
    return session, False


async def _close_session_obj(session: Any, *, entered: bool) -> None:
    if entered:
        aexit = getattr(session, "__aexit__", None)
        if callable(aexit):
            with suppress(Exception):
                await aexit(None, None, None)
            return
    close_fn = getattr(session, "close", None)
    if callable(close_fn):
        with suppress(Exception):
            res = close_fn()
            if asyncio.iscoroutine(res):
                await res
        return
    aexit = getattr(session, "__aexit__", None)
    if callable(aexit):
        with suppress(Exception):
            await aexit(None, None, None)


async def _close_entry_safe(entry: _PooledSession) -> None:
    await _close_session_obj(entry.session, entered=entry.entered)


def _schedule_close(loop: asyncio.AbstractEventLoop, state: _LoopPoolState, entries: list[_PooledSession]) -> None:
    for entry in entries:
        entry.retired = True
        with suppress(RuntimeError):
            task = loop.create_task(_close_entry_safe(entry))
            state.close_tasks.add(task)
            task.add_done_callback(state.close_tasks.discard)


def _total_idle(state: _LoopPoolState) -> int:
    return sum(len(bucket) for bucket in state.idle.values())


def _evict_expired_idle(state: _LoopPoolState, now: float) -> list[_PooledSession]:
    expired: list[_PooledSession] = []
    for key in list(state.idle.keys()):
        bucket = state.idle[key]
        kept: list[_PooledSession] = []
        for entry in bucket:
            if (now - entry.last_used) >= _POOL_IDLE_TTL_SECONDS:
                entry.retired = True
                expired.append(entry)
            else:
                kept.append(entry)
        if kept:
            state.idle[key] = kept
        else:
            state.idle.pop(key, None)
    return expired


def _evict_overflow_idle(state: _LoopPoolState) -> list[_PooledSession]:
    evicted: list[_PooledSession] = []
    for key in list(state.idle.keys()):
        bucket = state.idle[key]
        while len(bucket) > _POOL_MAX_IDLE_PER_KEY:
            old = bucket.pop(0)
            old.retired = True
            evicted.append(old)
        if not bucket:
            state.idle.pop(key, None)
    while _total_idle(state) > _POOL_MAX_TOTAL_IDLE and state.idle:
        oldest_key, oldest_bucket = next(iter(state.idle.items()))
        old = oldest_bucket.pop(0)
        old.retired = True
        evicted.append(old)
        if not oldest_bucket:
            state.idle.pop(oldest_key, None)
    return evicted


def invalidate_process_session_http_pool(key_prefix: str | None = None) -> None:
    """Retire pooled & in-flight HTTP sessions matching ``key_prefix`` on the active loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    state = _POOLS.get(loop)
    if state is None:
        return
    to_close: list[_PooledSession] = []
    for key in [k for k in state.idle if key_prefix is None or k.startswith(key_prefix)]:
        to_close.extend(state.idle.pop(key, ()))
    for entry in state.in_flight:
        if key_prefix is None or entry.key.startswith(key_prefix):
            entry.retired = True
    if to_close:
        _schedule_close(loop, state, to_close)


async def close_process_session_http_pool() -> None:
    """Close all idle pooled HTTP sessions and drain tracked close tasks on the active loop."""
    state = _POOLS.pop(asyncio.get_running_loop(), None)
    if state is None:
        return
    state.closed = True
    to_close: list[_PooledSession] = []
    for bucket in state.idle.values():
        to_close.extend(bucket)
    state.idle.clear()
    for entry in state.in_flight:
        entry.retired = True
    for entry in to_close:
        entry.retired = True
        await _close_entry_safe(entry)
    if state.close_tasks:
        pending = list(state.close_tasks)
        await asyncio.gather(*pending, return_exceptions=True)


@asynccontextmanager
async def borrow_process_session_http(
    session_cls: Any,
    session_kwargs_fn: Callable[[], dict[str, Any]],
    *,
    pool_key: str,
    force_pool: bool = False,
) -> AsyncIterator[tuple[Any, Callable[[], None]]]:
    """Check out an exclusive warm curl_cffi AsyncSession (or fall back to a per-call session).

    Each active request owns its checked-out ``AsyncSession`` exclusively (preventing
    cross-request cookie-jar drift or shared-handle interference) and returns it to the
    idle pool on exit if healthy. Calling ``mark_unhealthy()`` retires the session so it
    closes immediately on exit and the next request opens a fresh TLS/HTTP2 socket.
    """
    if not _pool_enabled() or (not force_pool and not _is_poolable_session_class(session_cls)):
        async with session_cls(**session_kwargs_fn()) as session:
            yield session, (lambda: None)
        return

    state = _loop_state()
    now = time.monotonic()
    expired = _evict_expired_idle(state, now)

    entry: _PooledSession | None = None
    bucket = state.idle.get(pool_key)
    if bucket:
        entry = bucket.pop()
        if not bucket:
            state.idle.pop(pool_key, None)
        entry.last_used = now

    if expired:
        for stale in expired:
            await _close_entry_safe(stale)

    if entry is None or entry.retired:
        raw_session = session_cls(**session_kwargs_fn())
        session_obj, entered = await _enter_session(raw_session)
        entry = _PooledSession(key=pool_key, session=session_obj, last_used=now, entered=entered)

    state.in_flight.add(entry)

    def mark_unhealthy() -> None:
        entry.retired = True

    try:
        yield entry.session, mark_unhealthy
    finally:
        state.in_flight.discard(entry)
        entry.last_used = time.monotonic()
        if entry.retired or state.closed or not _pool_enabled():
            await _close_entry_safe(entry)
        else:
            bucket = state.idle.get(pool_key)
            if bucket is None:
                bucket = []
                state.idle[pool_key] = bucket
            else:
                state.idle.move_to_end(pool_key)
            bucket.append(entry)
            overflow = _evict_overflow_idle(state)
            for stale in overflow:
                await _close_entry_safe(stale)
