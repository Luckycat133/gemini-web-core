"""Import and singleton identity tests for Wave 1 module splits."""

from __future__ import annotations

import gemini_web_core.browser_session_cache as browser_session_cache
import gemini_web_core.client_manager as client_manager
import gemini_web_core.cookie_manager as cookie_manager
import gemini_web_core.cookie_types as cookie_types
import gemini_web_core.infrastructure.operation_schema as operation_schema
import gemini_web_core.infrastructure.operation_store as operation_store
import gemini_web_core.thinking_client as thinking_client
import gemini_web_core.thinking_request_options as thinking_request_options


def test_wave1_reexports_and_singletons() -> None:
    assert (
        thinking_client.WebRequestOptions
        is thinking_request_options.WebRequestOptions
    )
    assert (
        thinking_client.inject_thinking_level
        is thinking_request_options.inject_thinking_level
    )
    assert (
        thinking_client.inject_web_request_options
        is thinking_request_options.inject_web_request_options
    )
    assert (
        thinking_client.gem_mutation_scope
        is thinking_request_options.gem_mutation_scope
    )

    assert operation_store.OperationRecord is operation_schema.OperationRecord
    assert (
        operation_store.default_operation_db_path
        is operation_schema.default_operation_db_path
    )

    assert (
        client_manager.prepare_browser_cookie_cache
        is browser_session_cache.prepare_browser_cookie_cache
    )
    assert (
        client_manager.isolated_worker_cookie_cache
        is browser_session_cache.isolated_worker_cookie_cache
    )

    assert cookie_manager.CookieStatus is cookie_types.CookieStatus
    assert cookie_manager.CookieData is cookie_types.CookieData
    assert (
        cookie_manager.BrowserCookieDiscovery
        is cookie_types.BrowserCookieDiscovery
    )
    assert (
        cookie_manager._cookie_manager_lock
        is cookie_manager._cookie_manager_lock
    )
