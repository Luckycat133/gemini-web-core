# Repository Guidelines

`gemini-web-core` is the shared protocol, cookie authentication, session management, RPC codec, transport, cleanup ledger, and task approval core for the Gemini Web ecosystem.

## Scope & Hygiene

- Local-only reverse-engineered Gemini Web research library; no official Gemini / Vertex AI API keys or SDKs.
- Zero telemetry, zero prompt/cookie logging, and no personal machine paths in committed files.
- Keep `README.md` and `README.zh-CN.md` module lists aligned with refactored submodules (`client_manager_{health,lifecycle,models,restore,retirement}`, `cookie_manager_ops`, `thinking_client_{generation,helpers,media,models,options,transport}`, `process_session_stream_{io,loop,reader}`, `remote_chat_cleanup_{execution,queries}`, `operation_store_{approvals,artifacts,cleanup,crud,leases,migrations,queries}`, `rpc_contracts_payloads`, `rpc_parsers_{base,chat_chunks,chat_stream,media_remy}`).

## Verification Commands

- Lint: `.venv/bin/python -m ruff check src tests` (or `uvx ruff@0.16.0 check src/ tests/`)
- Format check: `.venv/bin/python -m ruff format --check src tests`
- Type check (CI subset): `.venv/bin/python -m mypy src/gemini_web_core/thinking_client.py src/gemini_web_core/client_manager.py src/gemini_web_core/session_manager.py src/gemini_web_core/cookie_manager.py src/gemini_web_core/browser_session_cache.py src/gemini_web_core/infrastructure/operation_schema.py src/gemini_web_core/infrastructure/operation_store.py src/gemini_web_core/infrastructure/cleanup_store.py src/gemini_web_core/infrastructure/account_identity.py src/gemini_web_core/infrastructure/rpc_contracts_account.py src/gemini_web_core/infrastructure/rpc_parsers_account.py src/gemini_web_core/infrastructure/rpc_parsers_chat.py src/gemini_web_core/services/resilience.py src/gemini_web_core/services/quota.py src/gemini_web_core/services/client_timeouts.py src/gemini_web_core/services/lifecycle.py src/gemini_web_core/services/web_task_approval_actions.py src/gemini_web_core/services/web_task_approvals.py`
- Tests: `PYTHONPATH=src .venv/bin/python -m pytest -q`
