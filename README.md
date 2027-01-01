# gemini-web-core

**English** · [简体中文](README.zh-CN.md)

> [!NOTE]
> **Unofficial research & local-only library:** Not affiliated with Google. Interacts with reverse-engineered Gemini Web behavior, which may violate Google Terms of Service (use the official Gemini / Vertex AI API for production or ToS-compliant workloads). Runs 100% locally with zero telemetry—session cookies and request data stay on your machine.

Shared Gemini Web protocol, cookie authentication, session management, RPC contracts/parsers,
WebChannel/ProcessSession transport, owned-chat cleanup ledger, and task approval core.

Extracted from `gemini-web-mcp` so `gemini-web-gateway` (Anthropic/OpenAI HTTP proxy) and
`gemini-web-mcp` can share one protocol and runtime engine without MCP or HTTP server coupling.

## Installation

`gemini-web-core` depends on `gemini-auto-approver>=0.1.2,<0.2`. Install it from your package index or local wheel alongside this repository:

```bash
uv pip install --no-build-isolation -e '.[dev]'
```

If you develop against a local `gemini-auto-approver` checkout, pass its path or wheel explicitly (for example, `uv pip install --no-deps --no-build-isolation /path/to/gemini_auto_approver.whl`).

## Key Modules

- `gemini_web_core.cookie_manager` / `cookie_browser_discovery` / `cookie_browser_paths` / `cookie_manager_helpers` / `cookie_manager_ops` / `cookie_manager_validation` / `cookie_types` / `bootstrap_cache` / `browser_session_cache` / `client_manager` / `client_manager_auth_restore` / `client_manager_browser_auth` / `client_manager_health` / `client_manager_lifecycle` / `client_manager_models` / `client_manager_restore` / `client_manager_retirement` / `client_wrapper` / `client_wrapper_cleanup` / `client_wrapper_compat` / `client_wrapper_cookies` / `client_wrapper_lifespan` / `constants` / `reply_classifiers` / `session_manager` / `session_models` / `utils` — cookie auth, discovery, session cache, refresh & client lifecycle
- `gemini_web_core.thinking_client` / `thinking_client_generation` / `thinking_client_helpers` / `thinking_client_media` / `thinking_client_models` / `thinking_client_options` / `thinking_client_scopes` / `thinking_client_transport` / `thinking_request_options` — Thinking/Learning, request option injection & Web RPC transport
- `gemini_web_core.infrastructure.rpc_contracts` / `rpc_contracts_account` / `rpc_contracts_account_codec` / `rpc_contracts_account_data` / `rpc_contracts_account_data_a` / `rpc_contracts_account_data_b` / `rpc_contracts_chat` / `rpc_contracts_media_transport` / `rpc_contracts_payloads` / `rpc_contracts_remy_payloads` / `rpc_parsers` / `rpc_parsers_account` / `rpc_parsers_base` / `rpc_parsers_chat` / `rpc_parsers_chat_chunks` / `rpc_parsers_chat_entries` / `rpc_parsers_chat_stream` / `rpc_parsers_media_artifacts` / `rpc_parsers_media_remy` / `rpc_parsers_remy_schedules` / `rpc_parsers_workflow_turns` / `media_companions` / `account_identity` / `macos_ax` / `managed_skills` / `model_policy_store` / `notebook_admin` / `webchannel` / `rfb` / `rfb_protocol` / `secure_fs` / `task_approval_browser` / `task_confirmation` / `task_confirmation_labels` / `task_files` / `task_progress` / `task_schedule_store` / `task_setup` and `gemini_web_core.sdk_auth_logging` — reverse-engineered wire codecs, filesystem guards & account/policy/task stores
- `gemini_web_core.services.process_session_transport` / `process_session_dispatch` / `process_session_frame_handler` / `process_session_framing` / `process_session_http_pool` / `process_session_init` / `process_session_pb` / `process_session_protocol` / `process_session_shell` / `process_session_stream_io` / `process_session_stream_loop` / `process_session_stream_reader` / `process_session_wire` / `browser_cookie_refresh` / `cleanup_scope` / `client_timeouts` / `deadlines` / `history` / `history_deletion` / `history_format` / `lifecycle` / `lifecycle_cleanup` / `model_policy` / `quota` / `resilience` / `resilience_rate_limit` / `streams` / `web_context_transport` / `web_task_approvals` / `web_task_approvals_config` / `web_task_approvals_watch` / `web_task_approval_actions` / `web_task_approval_cards` / `web_task_approval_cua` / `web_task_approval_dom` / `web_task_approval_mac` / `web_task_approval_mac_fallback` / `web_task_approval_watcher` / `web_task_approval_web` — shared runtime services
- `gemini_web_core.remote_chat_cleanup_manager` / `remote_chat_cleanup_execution` / `remote_chat_cleanup_queries` / `remote_chat_cleanup_recheck` / `infrastructure.operation_store` / `operation_store_approvals` / `operation_store_artifacts` / `operation_store_cleanup` / `operation_store_crud` / `operation_store_leases` / `operation_store_lifecycle_mixin` / `operation_store_media_mixin` / `operation_schema` / `operation_store_migrations` / `operation_store_queries` / `infrastructure.cleanup_store` / `cleanup_store_ops` / `domain.results` / `domain.result_types` / `domain.artifacts` / `domain.conversations` / `domain.managed_skills` / `domain.operations` / `domain.task_files` / `domain.task_progress` / `domain.web_tasks` — SQLite ledgers, domain models & owned-chat cleanup

## Task Approval Behavior

Core reuses `gemini-auto-approver` for Gemini.app button recognition, conversation identification, and native macOS Accessibility (`AX`) handling while retaining the Core Web protocol and a single scheduler. Run only one approval watcher instance—do not start a second watcher in parallel.

By default, active Tasks target a two-second burst polling interval and a three-second base interval (`GEMINI_TASK_APPROVAL_POLL_SECONDS`, minimum two-second gap between scans), including time spent scanning. Scans run one at a time with at least two seconds between them. Set `GEMINI_TASK_APPROVAL_POLL_SECONDS` to specify a longer pause. Idle scans and rate-limit backoff keep their existing delays.

The watcher checks for a new turn or resumed Task after sending a Web approval. It can repeat the check twice without sending the approval again. The `approved` list excludes unverified Web actions and queued Mac checks. Local Mac cards are intercepted and kept strictly on the native Gemini.app path so they never fall back to Web Task replies, requesting the window title to verify the current conversation for scheduled Tasks.

Set `GEMINI_TASK_PREFER_CONVERSATION_ALLOW=true` on the watcher to prefer “Allow in this conversation” on verified permission cards with separate one-time and deny controls. This lets similar operations proceed within that conversation. The default leaves the preference off. The watcher uses the one-time option when no matching conversation grant is available. It never treats “Always allow” as conversation scope. Mac grants also require a matching conversation and a local action group in Gemini.app.

After three consecutive Task metadata failures, the watcher opens a separate connection using the same account. It keeps the gateway client running and discards its private connection when the account changes or the watcher stops.

## Roadmap, Contributing & Security

- **Ecosystem Roadmap:** [ROADMAP.md](https://github.com/Luckycat133/gemini-web-app/blob/main/ROADMAP.md)
- **Contributing:** [CONTRIBUTING.md](CONTRIBUTING.md)
- **Security & Privacy:** [SECURITY.md](SECURITY.md)
- **Discussions & Q&A:** [Gemini Web Ecosystem Discussions](https://github.com/Luckycat133/gemini-web-app/discussions)

## License

[`AGPL-3.0-only`](LICENSE)
