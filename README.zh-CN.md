# gemini-web-core

[English](README.md) · **简体中文**

> [!NOTE]
> **非官方本地研究库：** 与 Google 无关，基于逆向工程的 Gemini Web 行为实现，可能违反 Google 服务条款并存在账号受限风险（生产或合规场景请使用官方 Gemini / Vertex AI API）。全程 100% 本地运行、零遥测，会话 Cookie 与请求数据仅保留在本机。

共享的 Gemini Web 协议层、Cookie 认证与刷新、会话管理、RPC 编解码、WebChannel / ProcessSession 传输层、自有对话清理账本与 Task 自动批准核心。

从 `gemini-web-mcp` 抽离而来，使 `gemini-web-gateway`（Anthropic / OpenAI 本地 HTTP 网关）与 `gemini-web-mcp` 共享同一套协议与运行时引擎，不耦合 MCP 或 HTTP 服务层。

## 安装

`gemini-web-core` 依赖 `gemini-auto-approver>=0.1.2,<0.2`，请配合同源或匹配的 `.whl` 包安装：

```bash
uv pip install -e ../gemini-auto-approver -e '.[dev]'
```

由于 `gemini-web-core` 与 `gemini-auto-approver` 独立打包，也可以直接使用两个本地 `.whl` 文件安装。

## 核心模块

- `gemini_web_core.cookie_manager` / `cookie_browser_discovery` / `cookie_types` / `browser_session_cache` / `client_manager` / `client_wrapper` — Cookie 认证、发现、会话缓存、刷新与客户端生命周期
- `gemini_web_core.thinking_client` / `thinking_request_options` — Thinking / Learning 模式、请求选项注入与 Web RPC 传输
- `gemini_web_core.infrastructure.rpc_contracts` / `rpc_parsers` / `media_companions` / `account_identity` / `model_policy_store` / `webchannel` / `rfb` — 逆向协议编解码与账号/策略存储
- `gemini_web_core.services.process_session_transport` / `cleanup_scope` / `model_policy` / `quota` / `resilience` / `streams` / `web_task_approvals` / `web_task_approval_actions` / `web_task_approval_cards` — 共享运行时服务
- `gemini_web_core.remote_chat_cleanup_manager` / `infrastructure.operation_store` / `domain.results` — SQLite 账本、领域结果类型与自有对话清理

## Task 自动批准行为

Core 复用 `gemini-auto-approver` 处理 `Gemini.app` 按钮识别、对话匹配与原生 macOS Accessibility（`AX`）操作，同时保留 Core Web 协议与单调度器。同一时间请仅运行一个批准监听实例，切勿并行启动多个 watcher。

- 活跃 Task 默认按约 2 秒突发间隔、3 秒基础间隔串行轮询（`GEMINI_TASK_APPROVAL_POLL_SECONDS`，单次扫描间隔至少 2 秒）；可通过 `GEMINI_TASK_APPROVAL_POLL_SECONDS` 拉长间隔。
- 发送 Web 批准后会复核是否产生新回合或恢复执行（最多复查两次且不重复点击）；本地 Mac 卡片严格走原生 `Gemini.app` 路径，不回退到 Web Task 回复。
- 设置 `GEMINI_TASK_PREFER_CONVERSATION_ALLOW=true` 可在已验证的权限卡片上优先选择「在此对话中允许」，无匹配项时回退到单次允许，绝不将「始终允许」视为对话级授权。
- 连续三次 Task 元数据拉取失败时，watcher 会用同一账号建立独立连接，不中断网关主客户端，并在账号切换或停止时释放。

## 路线图、贡献与安全

- **生态路线图：** [ROADMAP.md](https://github.com/Luckycat133/gemini-web-app/blob/main/ROADMAP.md)
- **参与贡献：** [CONTRIBUTING.md](CONTRIBUTING.md)
- **安全与隐私：** [SECURITY.md](SECURITY.md)
- **社区讨论与问答：** [Gemini Web Ecosystem Discussions](https://github.com/Luckycat133/gemini-web-app/discussions)

## 许可证

[`AGPL-3.0-only`](LICENSE)
