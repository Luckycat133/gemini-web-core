# gemini-web-core

Shared Gemini Web protocol, cookie authentication, session management, RPC contracts/parsers,
WebChannel/ProcessSession transport, owned-chat cleanup ledger, and task approval core.

Extracted from `gemini-web-mcp` so `gemini-web-gateway` (Anthropic/OpenAI HTTP proxy) and
`gemini-web-mcp` can share one protocol and runtime engine without MCP or HTTP server coupling.

## Installation

```bash
uv pip install -e ".[dev]"
```

## Key Modules

- `gemini_web_core.cookie_manager` / `client_manager` / `client_wrapper` — cookie auth, refresh & client lifecycle
- `gemini_web_core.thinking_client` — Thinking/Learning & Web RPC transport
- `gemini_web_core.infrastructure.rpc_contracts` / `rpc_parsers` / `webchannel` / `rfb` — reverse-engineered wire codecs
- `gemini_web_core.services.process_session_transport` / `quota` / `resilience` / `streams` / `web_task_approvals` — shared runtime services
- `gemini_web_core.remote_chat_cleanup_manager` / `infrastructure.operation_store` — SQLite ledgers & owned-chat cleanup
