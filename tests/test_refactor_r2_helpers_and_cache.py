"""Deterministic tests for isolated worker cookie cache, warm bootstrap init, and extracted submodules."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gemini_web_core.browser_session_cache import isolated_worker_cookie_cache
from gemini_web_core.cookie_manager import CookieManager
from gemini_web_core.cookie_manager_ops import CookieManagerOpsMixin
import gemini_web_core.infrastructure.operation_store_approvals as operation_store_approvals
import gemini_web_core.infrastructure.operation_store_artifacts as operation_store_artifacts
import gemini_web_core.infrastructure.operation_store_cleanup as operation_store_cleanup
import gemini_web_core.infrastructure.operation_store_queries as operation_store_queries
import gemini_web_core.infrastructure.operation_store_leases as operation_store_leases
from gemini_web_core.thinking_client import ThinkingLevelGeminiClient
from gemini_web_core.thinking_client_scopes import ThinkingClientScopesMixin


def test_isolated_worker_cookie_cache_uses_explicit_shared_dir_and_restores(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    shared = tmp_path / "shared_cache"
    shared.mkdir()
    monkeypatch.setenv("GEMINI_SHARED_COOKIE_CACHE_DIR", str(shared))
    monkeypatch.delenv("GEMINI_COOKIE_PATH", raising=False)

    with isolated_worker_cookie_cache() as worker_dir:
        assert worker_dir.exists()
        assert worker_dir.name.startswith("gemini-web-worker-cookies-")
        assert os.environ["GEMINI_COOKIE_PATH"] == str(worker_dir)
        assert os.environ["GEMINI_SHARED_COOKIE_CACHE_DIR"] == str(shared)

    assert "GEMINI_COOKIE_PATH" not in os.environ
    assert os.environ["GEMINI_SHARED_COOKIE_CACHE_DIR"] == str(shared)


def test_thinking_client_init_auto_refresh_reuses_warm_bootstrap_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_FRESH_INIT", raising=False)

    client = ThinkingLevelGeminiClient.__new__(ThinkingLevelGeminiClient)
    client.client = None
    client._cookies = MagicMock()
    client.cookies = {"__Secure-1PSID": "psid_warm", "SAPISID": "sap_warm"}
    client.proxy = None
    client.kwargs = {"verify": True}
    client._running = False
    client._bootstrap_cache_used = False
    client._refresh_task = None
    client.start_auto_refresh = MagicMock()
    client._install_thinking_transport = MagicMock()

    cached_payload = {
        "access_token": "tok_warm",
        "build_label": "boq_warm",
        "session_id": "sid_warm",
        "language": "en-US",
        "push_id": "push_warm",
        "abuse_status": {"is_clean": True, "status_code": None, "signal": None},
    }

    fake_session = MagicMock()
    fake_session.stream = MagicMock()

    with (
        patch("gemini_web_core.browser_session_cache.load_bootstrap_cache", return_value=cached_payload) as load_mock,
        patch("curl_cffi.requests.AsyncSession", return_value=fake_session),
        patch("gemini_web_core.services.resilience.persist_client_quota_snapshot"),
        patch("gemini_web_core.thinking_client.GeminiClient.init", new_callable=AsyncMock) as parent_init,
    ):
        asyncio.run(client.init(auto_refresh=True))

    load_mock.assert_called_once_with({})
    parent_init.assert_not_awaited()
    assert client._running is True
    assert client._bootstrap_cache_used is True
    assert client._cookie_source == "bootstrap_cache"
    assert client.access_token == "tok_warm"
    assert client.auto_refresh is True
    client._install_thinking_transport.assert_called_once()
    client.start_auto_refresh.assert_called_once()


def test_extracted_submodules_expose_expected_symbols() -> None:
    assert hasattr(ThinkingClientScopesMixin, "_try_init_from_bootstrap_cache")
    assert hasattr(operation_store_queries, "create_operation")
    assert hasattr(operation_store_leases, "claim_worker")
    assert hasattr(operation_store_approvals, "has_web_task_delete_claim")
    assert hasattr(operation_store_artifacts, "save_media_artifacts")
    assert hasattr(operation_store_cleanup, "prune_expired_operations")
    assert SimpleNamespace(ok=True).ok is True


def test_thinking_client_mro_and_super_delegation() -> None:
    from gemini_web_core.thinking_client import GeminiClient
    from gemini_web_core.thinking_client_generation import ThinkingClientGenerationMixin
    from gemini_web_core.thinking_client_media import ThinkingClientMediaMixin
    from gemini_web_core.thinking_client_models import ThinkingClientModelsMixin
    from gemini_web_core.thinking_client_transport import ThinkingClientTransportMixin

    mro = ThinkingLevelGeminiClient.mro()
    gemini_idx = mro.index(GeminiClient)
    for mixin in (
        ThinkingClientGenerationMixin,
        ThinkingClientMediaMixin,
        ThinkingClientModelsMixin,
        ThinkingClientTransportMixin,
    ):
        assert mixin in mro
        assert mro.index(mixin) < gemini_idx

    assert ThinkingLevelGeminiClient.generate_content_stream is ThinkingClientGenerationMixin.generate_content_stream


def test_process_session_transport_shared_state_closure_guard() -> None:
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1] / "src" / "gemini_web_core" / "services" / "process_session_transport.py"
    ).read_text(encoding="utf-8")
    assert "shared_state: dict[str, Any] | None = None" in source
    assert "if shared_state is not None:" in source
    assert '"shared_state" in locals()' not in source


_COOKIE_MANAGER_OPS_STATICMETHODS = [
    "_browser_base_paths",
    "_browser_cookie_access_error_row",
    "_browser_cookie_candidates",
    "_chrome_base_path",
    "_chrome_selected_profile_directory",
    "_make_browser_cookie_probe_client",
    "_read_browser_candidates",
    "_read_cookie_jar",
    "_select_named_cookie_candidate",
    "_validate_browser_candidates",
    "_validate_cookie_candidate_profiles",
    "_validate_cookie_candidate_profiles_async",
    "_validate_cookie_candidates_async",
    "_verify_cookie_candidates",
    "discover_browser_cookies",
    "get_cookies_from_browser",
    "list_browser_cookie_profiles",
    "load_cookies_file",
    "write_cookies_file",
]


def test_cookie_manager_ops_mixin_methods_are_staticmethods() -> None:
    for name in _COOKIE_MANAGER_OPS_STATICMETHODS:
        assert name in CookieManagerOpsMixin.__dict__, f"{name} missing from CookieManagerOpsMixin.__dict__"
        attr = CookieManagerOpsMixin.__dict__[name]
        assert isinstance(attr, staticmethod), f"{name} is not a staticmethod: {type(attr)!r}"


def test_list_browser_cookie_profiles_returns_error_not_manager_for_unsupported_browser() -> None:
    result = CookieManager().list_browser_cookie_profiles("invalid-browser")
    assert isinstance(result, list) and len(result) == 1
    assert result[0]["error_code"] == "BROWSER_COOKIE_NOT_FOUND"
    assert result[0]["browser"] == "invalid-browser"
    assert not any("CookieManager object" in str(row) for row in result)
