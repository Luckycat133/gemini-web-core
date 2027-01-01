# gemini-web-core

[English](README.md) · **简体中文**

> [!NOTE]
> **非官方本地研究库：** 与 Google 无关，基于逆向工程的 Gemini Web 行为实现，可能违反 Google 服务条款并存在账号受限风险（生产或合规场景请使用官方 Gemini / Vertex AI API）。全程 100% 本地运行、零遥测，会话 Cookie 与请求数据仅保留在本机。

共享的 Gemini Web 协议层、Cookie 认证与刷新、会话管理、RPC 编解码、WebChannel / ProcessSession 传输层、自有对话清理账本与 Task 自动批准核心。

从 `gemini-web-mcp` 抽离而来，使 `gemini-web-gateway`（Anthropic / OpenAI 本地 HTTP 网关）与 `gemini-web-mcp` 共享同一套协议与运行时引擎，不耦合 MCP 或 HTTP 服务层。

## 安装

`gemini-web-core` 依赖 `gemini-auto-approver>=0.1.2,<0.2`，可从包索引或本地 `.whl` 安装，也可在开发时显式指定本地源码路径：

```bash
uv pip install --no-build-isolation -e '.[dev]'
```

如需联调本地 `gemini-auto-approver` 副本，请显式传入对应目录或 `.whl`（例如 `uv pip install --no-deps --no-build-isolation /path/to/gemini_auto_approver.whl`）。

## 核心模块

- `gemini_web_core.cookie_manager` / `cookie_browser_discovery` / `cookie_browser_paths` / `cookie_manager_helpers` / `cookie_manager_ops` / `cookie_manager_validation` / `cookie_types` / `bootstrap_cache` / `browser_session_cache` / `client_manager` / `client_manager_auth_restore` / `client_manager_browser_auth` / `client_manager_health` / `client_manager_lifecycle` / `client_manager_models` / `client_manager_restore` / `client_manager_retirement` / `client_wrapper` / `client_wrapper_cleanup` / `client_wrapper_compat` / `client_wrapper_cookies` / `client_wrapper_lifespan` / `constants` / `reply_classifiers` / `session_manager` / `session_models` / `utils` — Cookie 认证、发现、会话缓存、刷新与客户端生命周期
- `gemini_web_core.thinking_client` / `thinking_client_generation` / `thinking_client_helpers` / `thinking_client_media` / `thinking_client_models` / `thinking_client_options` / `thinking_client_scopes` / `thinking_client_transport` / `thinking_request_options` — Thinking / Learning 模式、请求选项注入与 Web RPC 传输
- `gemini_web_core.infrastructure.rpc_contracts` / `rpc_contracts_account` / `rpc_contracts_account_codec` / `rpc_contracts_account_data` / `rpc_contracts_account_data_a` / `rpc_contracts_account_data_b` / `rpc_contracts_chat` / `rpc_contracts_media_transport` / `rpc_contracts_payloads` / `rpc_contracts_remy_payloads` / `rpc_parsers` / `rpc_parsers_account` / `rpc_parsers_base` / `rpc_parsers_chat` / `rpc_parsers_chat_chunks` / `rpc_parsers_chat_entries` / `rpc_parsers_chat_stream` / `rpc_parsers_media_artifacts` / `rpc_parsers_media_remy` / `rpc_parsers_remy_schedules` / `rpc_parsers_workflow_turns` / `media_companions` / `account_identity` / `macos_ax` / `managed_skills` / `model_policy_store` / `notebook_admin` / `webchannel` / `rfb` / `rfb_protocol` / `secure_fs` / `task_approval_browser` / `task_confirmation` / `task_confirmation_labels` / `task_files` / `task_progress` / `task_schedule_store` / `task_setup` 与 `gemini_web_core.sdk_auth_logging` — 逆向协议编解码、安全文件辅助与账号/策略/Task 存储
- `gemini_web_core.services.process_session_transport` / `process_session_dispatch` / `process_session_frame_handler` / `process_session_framing` / `process_session_http_pool` / `process_session_init` / `process_session_pb` / `process_session_protocol` / `process_session_shell` / `process_session_stream_io` / `process_session_stream_loop` / `process_session_stream_reader` / `process_session_wire` / `browser_cookie_refresh` / `cleanup_scope` / `client_timeouts` / `deadlines` / `history` / `history_deletion` / `history_format` / `lifecycle` / `lifecycle_cleanup` / `model_policy` / `quota` / `resilience` / `resilience_rate_limit` / `streams` / `web_context_transport` / `web_task_approvals` / `web_task_approvals_config` / `web_task_approvals_watch` / `web_task_approval_actions` / `web_task_approval_cards` / `web_task_approval_cua` / `web_task_approval_dom` / `web_task_approval_mac` / `web_task_approval_mac_fallback` / `web_task_approval_watcher` / `web_task_approval_web` — 共享运行时服务
- `gemini_web_core.remote_chat_cleanup_manager` / `remote_chat_cleanup_execution` / `remote_chat_cleanup_queries` / `remote_chat_cleanup_recheck` / `infrastructure.operation_store` / `operation_store_approvals` / `operation_store_artifacts` / `operation_store_cleanup` / `operation_store_crud` / `operation_store_leases` / `operation_store_lifecycle_mixin` / `operation_store_media_mixin` / `operation_schema` / `operation_store_migrations` / `operation_store_queries` / `infrastructure.cleanup_store` / `cleanup_store_ops` / `domain.results` / `domain.result_types` / `domain.artifacts` / `domain.conversations` / `domain.managed_skills` / `domain.operations` / `domain.task_files` / `domain.task_progress` / `domain.web_tasks` — SQLite 账本、领域模型与自有对话清理

## Task 自动批准行为

Core 复用 `gemini-auto-approver` 处理 `Gemini.app` 按钮识别、对话匹配与原生 macOS Accessibility（`AX`）操作，同时保留 Core Web 协议与单调度器。同一时间请仅运行一个批准监听实例，切勿并行启动多个 watcher。

- 活跃 Task 默认目标为 2 秒突发轮询间隔与 3 秒基础间隔（`GEMINI_TASK_APPROVAL_POLL_SECONDS`，单次扫描间隔至少 2 秒，含扫描耗时）；扫描串行执行且间隔至少 2 秒。可通过 `GEMINI_TASK_APPROVAL_POLL_SECONDS` 指定更长停顿；空闲扫描与限流退避保留原有延迟。
- 发送 Web 批准后会复核是否产生新回合或恢复执行（最多复查两次且不重复发送批准）；`approved` 列表排除未验证的 Web 操作与已排队的 Mac 检查。本地 Mac 卡片会被拦截并严格留在原生 `Gemini.app` 路径，绝不回退到 Web Task 回复，并在定时 Task 中请求窗口标题以核对当前对话。
- 设置 `GEMINI_TASK_PREFER_CONVERSATION_ALLOW=true` 可在具备独立单次与拒绝控件的已验证权限卡片上优先选择「在此对话中允许」，使同类操作在该对话内继续；默认关闭，无匹配对话授权时使用单次选项，且绝不将「始终允许」视为对话级授权。Mac 授权还要求对话匹配及 `Gemini.app` 中的本地操作组。
- 连续三次 Task 元数据拉取失败时，watcher 会用同一账号建立独立连接；网关主客户端保持运行，并在账号切换或 watcher 停止时丢弃该私有连接。

## 路线图、贡献与安全

- **生态路线图：** [ROADMAP.md](https://github.com/Luckycat133/gemini-web-app/blob/main/ROADMAP.md)
- **参与贡献：** [CONTRIBUTING.md](CONTRIBUTING.md)
- **安全与隐私：** [SECURITY.md](SECURITY.md)
- **社区讨论与问答：** [Gemini Web Ecosystem Discussions](https://github.com/Luckycat133/gemini-web-app/discussions)

## 许可证

[`AGPL-3.0-only`](LICENSE)
