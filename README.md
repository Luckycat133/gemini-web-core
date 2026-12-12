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

## Task Approval Behavior

By default, active Tasks target a two-second polling interval, including time spent scanning. Scans run one at a time with at least one second between them. Set `GEMINI_TASK_APPROVAL_POLL_SECONDS` to specify a longer pause. Idle scans and rate-limit backoff keep their existing delays.

The watcher checks for a new turn or resumed Task after sending a Web approval. It can repeat the check twice without sending the approval again. The `approved` list excludes unverified Web actions and queued Mac checks. Local Mac cards stay on the Gemini.app path, which requests the window title to verify the current conversation for scheduled Tasks.

Set `GEMINI_TASK_PREFER_CONVERSATION_ALLOW=true` on the watcher to prefer “Allow in this conversation” on verified permission cards with separate one-time and deny controls. This lets similar operations proceed within that conversation. The default leaves the preference off. The watcher uses the one-time option when no matching conversation grant is available. It never treats “Always allow” as conversation scope. Mac grants also require a matching conversation and a local action group in Gemini.app.

After three consecutive Task metadata failures, the watcher opens a separate connection using the same account. It keeps the gateway client running and discards its private connection when the account changes or the watcher stops.
