from __future__ import annotations

import asyncio
from types import SimpleNamespace
import pytest

from gemini_web_core import thinking_client as tc_module
from gemini_web_core.thinking_client import ThinkingLevelGeminiClient


def _make_client(registry: dict | None = None, *, running: bool = True) -> ThinkingLevelGeminiClient:
    client = ThinkingLevelGeminiClient.__new__(ThinkingLevelGeminiClient)
    client.timeout = 30
    client.auto_close = False
    client.close_delay = 300
    client.auto_refresh = False
    client.refresh_interval = 540
    client.verbose = False
    client.watchdog_timeout = None
    client._running = running
    client._model_registry = {} if registry is None else registry
    return client


def _hydrogen_model() -> object:
    return SimpleNamespace(
        model_id="hydrogen-id",
        model_name="gemini-4-hydrogen",
        display_name="Gemini 4 Hydrogen",
        aliases=(),
        is_available=True,
    )


def _patch_base_generate(monkeypatch, chunks: list[object] | None = None):
    async def fake_super_generate(self, *args, **kwargs):
        for item in chunks or [SimpleNamespace(text="ok")]:
            yield item

    monkeypatch.setattr(tc_module.GeminiClient, "_generate", fake_super_generate)


def test_generate_retries_init_once_when_registry_empty(monkeypatch):
    client = _make_client(registry={})
    _patch_base_generate(monkeypatch)
    init_calls = 0
    init_rpc_calls = 0

    async def fake_init_rpc():
        nonlocal init_rpc_calls
        init_rpc_calls += 1

    async def fake_init(**kwargs):
        nonlocal init_calls
        init_calls += 1
        client._running = True
        client._model_registry = {"hydrogen": _hydrogen_model()}

    client._init_rpc = fake_init_rpc
    monkeypatch.setattr(client, "init", fake_init)
    monkeypatch.setattr(client, "_resolve_policy_model", lambda value: _hydrogen_model())

    async def collect():
        out = []
        async for chunk in client._generate(prompt="hi", model="hydrogen"):
            out.append(chunk)
        return out

    result = asyncio.run(collect())
    assert init_rpc_calls == 1
    assert init_calls == 1
    assert len(result) == 1
    assert result[0].text == "ok"


def test_generate_skips_extra_init_when_registry_populated(monkeypatch):
    client = _make_client(registry={"hydrogen": _hydrogen_model()})
    _patch_base_generate(monkeypatch)
    init_calls = 0

    async def fake_init(**kwargs):
        nonlocal init_calls
        init_calls += 1

    monkeypatch.setattr(client, "init", fake_init)
    monkeypatch.setattr(client, "_resolve_policy_model", lambda value: _hydrogen_model())

    async def collect():
        out = []
        async for chunk in client._generate(prompt="hi", model="hydrogen"):
            out.append(chunk)
        return out

    result = asyncio.run(collect())
    assert init_calls == 0
    assert len(result) == 1


def test_generate_propagates_auth_error_on_retry_init(monkeypatch):
    client = _make_client(registry={})
    _patch_base_generate(monkeypatch)

    class AuthError(RuntimeError):
        pass

    async def fake_init(**kwargs):
        raise AuthError("session expired")

    monkeypatch.setattr(client, "init", fake_init)
    monkeypatch.setattr(client, "_resolve_policy_model", lambda value: _hydrogen_model())

    async def collect():
        async for _ in client._generate(prompt="hi", model="hydrogen"):
            pass


def test_generate_calls_init_rpc_on_warm_bootstrap_cache_with_empty_registry(monkeypatch):
    client = _make_client(registry={}, running=True)
    _patch_base_generate(monkeypatch)
    init_rpc_calls = 0
    init_calls = 0

    async def fake_init_rpc():
        nonlocal init_rpc_calls
        init_rpc_calls += 1
        client._model_registry = {"hydrogen": _hydrogen_model()}

    async def fake_init(**kwargs):
        nonlocal init_calls
        init_calls += 1

    client._init_rpc = fake_init_rpc
    monkeypatch.setattr(client, "init", fake_init)
    monkeypatch.setattr(client, "_resolve_policy_model", lambda value: _hydrogen_model())

    async def collect():
        out = []
        async for chunk in client._generate(prompt="hi", model="hydrogen"):
            out.append(chunk)
        return out

    result = asyncio.run(collect())
    assert init_rpc_calls == 1
    assert init_calls == 0
    assert len(result) == 1
    assert result[0].text == "ok"


def test_generate_forces_fresh_init_when_init_rpc_leaves_registry_empty(monkeypatch):
    client = _make_client(registry={}, running=True)
    _patch_base_generate(monkeypatch)
    init_rpc_calls = 0
    init_calls: list[dict] = []

    async def fake_init_rpc():
        nonlocal init_rpc_calls
        init_rpc_calls += 1

    async def fake_init(**kwargs):
        init_calls.append(kwargs)
        assert client._running is False
        client._running = True
        client._model_registry = {"hydrogen": _hydrogen_model()}

    client._init_rpc = fake_init_rpc
    monkeypatch.setattr(client, "init", fake_init)
    monkeypatch.setattr(client, "_resolve_policy_model", lambda value: _hydrogen_model())

    async def collect():
        out = []
        async for chunk in client._generate(prompt="hi", model="hydrogen"):
            out.append(chunk)
        return out

    result = asyncio.run(collect())
    assert init_rpc_calls == 1
    assert len(init_calls) == 1
    assert init_calls[0]["use_bootstrap_cache"] is False
    assert len(result) == 1

