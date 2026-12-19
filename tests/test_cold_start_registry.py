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
        for item in (chunks or [SimpleNamespace(text="ok")]):
            yield item

    monkeypatch.setattr(tc_module.GeminiClient, "_generate", fake_super_generate)


def test_generate_retries_init_once_when_registry_empty(monkeypatch):
    client = _make_client(registry={})
    _patch_base_generate(monkeypatch)
    init_calls = 0

    async def fake_init(**kwargs):
        nonlocal init_calls
        init_calls += 1
        client._model_registry = {"hydrogen": _hydrogen_model()}

    monkeypatch.setattr(client, "init", fake_init)
    monkeypatch.setattr(client, "_resolve_policy_model", lambda value: _hydrogen_model())

    async def collect():
        out = []
        async for chunk in client._generate(prompt="hi", model="hydrogen"):
            out.append(chunk)
        return out

    result = asyncio.run(collect())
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

    with pytest.raises(AuthError, match="session expired"):
        asyncio.run(collect())
