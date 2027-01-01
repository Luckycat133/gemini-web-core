# Changelog

## 0.1.32 (2027-01-01)

- **Auth-init reload & readiness hardening (`client_manager_lifecycle.py`, `client_manager_browser_auth.py`, `remote_chat_cleanup_execution.py`, `services/web_task_approvals_watch.py`):**
  - Detect `GPRiHf` / `UNAUTHENTICATED` init failures (excluding rate-limit errors) via `is_unauthenticated_init_error()` and route recovery through refreshed on-disk `.cli_browser_session.json` before attempting blocked Chrome DB reads.
  - Gate client readiness before marking `_initialized = True` so `_explicitly_unauthenticated` clients are never exposed as ready, and reject unauthenticated clients before direct cleanup or approval scan dispatch.
- **Auth-aware cleanup short-circuit, finite env float guards & approval rollback recheck (`remote_chat_cleanup_manager.py`, `remote_chat_cleanup_execution.py`, `infrastructure/operation_store_cleanup.py`, `services/web_task_approval_actions.py`):**
  - Short-circuit due remote chat cleanup batches immediately on `ClientAuthenticationRequired`, `AuthError`, and raw unauthenticated RPC `RuntimeError`s instead of hammering remaining queued deletions.
  - Validate environment float settings with `math.isfinite()` guards and re-check approval state on rollback paths.
- **Facade contract compatibility & fine-grained modularization (`src/gemini_web_core/`):**
  - Restore and preserve Round-1 facade exports and dynamic monkeypatch lookups across `client_wrapper`, `client_manager`, `cookie_manager`, `thinking_client`, `rpc_parsers`, `rpc_contracts`, `history`, and `web_task_approvals`, deduplicate `thinking_client` classes and `rpc_parsers_chat_chunks.py`, and eliminate top-level circular imports across all 143 modules.
  - Split all 29 `> 450L` source files into cohesive single-responsibility modules (all 143 modules `<= 450L`, max `445L`) and sync `README.md` / `README.zh-CN.md` module inventories.

## 0.1.31 (2027-01-01)

- **Bound unverified Web media cleanup protection (`infrastructure/operation_store_cleanup.py`):**
  - `is_cleanup_protected()` now ignores abandoned read-back rows older than `GEMINI_UNVERIFIED_MEDIA_PROTECTION_SECONDS` (default `6 * 60 * 60`) so orphaned `media_readback_paused` / `media_identity_incomplete` operations stop shielding their remote Gemini Web chats forever; explicit `cleanup_protected=1` rows keep protecting indefinitely.
  - Cover env parsing, recent-row protection, aged-row expiry, and never-expiring explicit flags in `tests/test_unverified_media_protection_expiry.py`.
- **Task continuation turn lookup (`infrastructure/operation_store.py`, `infrastructure/operation_store_approvals.py`):**
  - Add account-scoped read-only `OperationStore.latest_task_input_previous_turn(operation_id)` returning the latest `(previous_response_id, previous_candidate_id)` recorded in `task_inputs` so `gemini-web-mcp` can safely recover Task continuation turns after `begin_task_input()` clears `upstream_response_id` / `upstream_candidate_id`.
  - Cover empty, multi-row, account-mismatch, and empty-value cases in `tests/test_task_input_recovery.py`.

## 0.1.30 (2026-12-26)

- **Stop 35s `cookie-refresh` Kickstart Loops (`services/browser_cookie_refresh.py`):**
  - Skip redundant `launchctl kickstart` calls in `refresh_browser_cookies_on_demand()` when `cookie-refresh/status.json` already recorded `ok=true, verified=true` within the recent cooldown window (default `60s`, configurable via `GEMINI_COOKIE_REFRESH_COOLDOWN_SECONDS`), returning a fresher on-disk verified cache if available (fixes `gemini-web-mcp` Issue #73 part 1).

## 0.1.29 (2026-12-26)

- **Fix Browser Cookie Discovery `TypeError` Regression (`cookie_manager.py`, `cookie_browser_discovery.py`):**
  - Accept optional `cookie_names: set[str] | None = None` on `CookieManager._read_browser_candidates()` and inspect callback compatibility in `cookie_browser_discovery.discover_browser_cookies()` so real browser cookie discovery no longer raises and swallows `TypeError` as `BROWSER_COOKIE_NOT_FOUND`.

## 0.1.28 (2026-12-26)

- **Prevent Background RPCs from Closing the Shared Client (`thinking_client.py`, `services/quota.py`):**
  - Default `close_on_error=False` in `ThinkingLevelGeminiClient._batch_execute()` and pass `close_on_error=False` in `fetch_quota_summary()` (when supported) so transient non-200 errors on background `delete_chat` or `check_quota` RPCs never close the live shared `GeminiClient` (`_running=False`) or trigger full HTML `client.init()` re-initialization storms.
- **Exponential Rate-Limit Backoff (`client_manager.py`):**
  - Replace the flat 30s browser-probe rate-limit cooldown with an exponential backoff ladder (`30s -> 60s -> 120s -> 240s -> 300s` + jitter outside tests), expose `ClientManager.rate_limit_cooldown_remaining()`, preserve streak across `reset()`, and clear streak only on successful client initialization.
- **Cooldown-Aware Quota & Cleanup Guards (`services/quota.py`, `remote_chat_cleanup_manager.py`):**
  - Add `wait_on_cooldown: bool = True` to `fetch_initialized_quota_summary()` so non-interactive gateway polling can opt out of sleeping and immediately re-probing `client.init()`.
  - Stop `RemoteChatCleanupManager.cleanup_due_chat_results()` immediately on rate-limit / `TemporarilyBlockedError` responses instead of hammering Google with remaining queued deletions.
- **Hardening & Refactoring (PR #2):**
  - Fix `CookieManager.list_browser_cookie_profiles()` recursion fallback and guard `CleanupStore._initialized_paths` with a thread lock and `OrderedDict` LRU eviction.
  - Add generation-token isolation for delayed cleanup timers, lease-renewal mismatch/decline logging, `(st_dev, st_ino)` cache validation, and hardened `browser_session_cache.py` / `web_task_approval_actions.py` locking & helper extraction.

## 0.1.27 (2026-12-21)

- **Fix Bootstrap Cache Cookie Fingerprint Parity (`thinking_client.py`):**
  - Fingerprint the pre-`init()` input cookies when saving `.cli_bootstrap_cache.json` so subsequent CLI cold starts hit the warm bootstrap cache even when Google rotates response cookies during `super().init()`.

## 0.1.26 (2026-12-21)

- **Short-TTL Cold-Start Bootstrap Cache (`browser_session_cache.py`, `thinking_client.py`, `client_manager.py`):**
  - Cache verified clean-account bootstrap tokens (`access_token`, `build_label`, `session_id`, `language`, `push_id`, `abuse_status`) atomically (`0600`, 10-minute default TTL, keyed by auth-cookie SHA-256 fingerprint) so short-lived CLI/MCP cold starts skip redundant homepage HTML and 8 bootstrap RPC fetches.
  - Automatically bypass and clear bootstrap cache on auth recovery (`restore_auth=True`), `GEMINI_API_FRESH_INIT=1`, `auto_refresh=True`, cookie/account changes, or any non-clean `abuse_status`.
- **Account Abuse Status Inspection (`client_manager.py`):**
  - Expose `extract_client_abuse_status(client)` and `ClientManager.abuse_status_snapshot()` so downstream gateways can immediately circuit-break when Google reports a non-clean account status.

## 0.1.25 (2026-12-20)

- **Persistent HTTP/2 + TLS Connection Pool for `/v1/processSession` (`process_session_http_pool.py`, `process_session_transport.py`):**
  - Add an event-loop-scoped, exclusive-checkout `curl_cffi.requests.AsyncSession` pool keyed by `(account, cookie_fingerprint, proxy)` with explicit `__aenter__`/`__aexit__` lifecycle, 300s idle TTL, bounded idle capacity, and tracked close-task teardown.
  - Reuse warm TLS/HTTP2 sockets across sequential turns while guaranteeing zero cross-request cookie-jar sharing under concurrency, and retire sessions immediately on 400/401/403 or GET/POST transport errors.
- **Modular RPC & Approval Cleanup:**
  - Extract `rpc_parsers_base.py`, `rpc_parsers_media_remy.py`, and `rpc_contracts_payloads.py` with zero circular imports and full facade parity, and fix Linux AX monkeypatch parity in `web_task_approvals.py`.

## 0.1.24 (2026-12-19)

- Prevent cumulative `/v1/processSession` streams from flipping `StreamTextAccumulator` into `DELTA` mode on full-buffer upstream error replacements (`ProcessSessionChunk.is_cumulative=True`), deduplicate unchanged non-final frames in `stream_process_session()` and repeated failure parts in `_extract_candidate()`, and recognize repeated upstream failure phrases (including `"I seem to be encountering an error. Can I try something else for you?"` × N) in `constants.is_generation_failure_reply()`.
- Eliminate spurious `Browser Cookie file access denied` warnings on gateway boot when an on-demand macOS cookie helper (`Gemini Web Studio.app --once`) is installed and a valid cached verified session (`.cli_browser_session.json`) is already present (`ClientManager.ensure_browser_cookie()`).

## 0.1.23 (2026-12-19)

- Update `browser_cookie_refresh._installed_on_demand_helper()` to recognize signed `Gemini Web Studio.app` headless `--once` LaunchAgent targets (`[.../Contents/MacOS/GeminiWebStudio, "--once"]` or `/usr/bin/open -n -g -W .../Gemini Web Studio.app --args --once`, in `~/Applications` or `/Applications`) first, while preserving legacy `Gemini Cookie Refresh.app` fallback for non-Studio hosts.

## 0.1.22 (2026-12-19)

- Adapt `gemini-web-core` to Gemini 4 Helium (`gemini-4-helium` / `gemini-氦`, `56fdd199312815e2`, `thinking_mode_id: 1`), replacing Hydrogen in-place as the default selector while keeping `hydrogen` / `gemini-4-hydrogen` / `氢` migrated and aliased for backwards compatibility.

## 0.1.21 (2026-12-19)

- Guard cold-start model registry discovery in `ThinkingLevelGeminiClient._generate()` by retrying `self.init()` once when `_model_registry` is still empty after initialization, preventing transient `ModelPolicyError("The requested model is unavailable in the discovered registry.")` 502 errors right after gateway boot.

## 0.1.20 (2026-12-18)

- Harden `/v1/processSession` pre-dispatch `InitProto` (`ofs=0`) and `PromptProto` (`ofs=1`) against transient TLS/connect resets (e.g. `curl` code `35` `SSLError`):
  - Retry pre-prompt `handshake + InitProto` up to 3 attempts on transient transport errors (`5/6/7/18/28/35/52/55/56/92`) or HTTP `5xx` with bounded jittered backoff and shell-config cache invalidation.
  - Retry `post_prompt` up to 3 attempts exclusively on pre-send connect/TLS failure codes (`5/6/7/35` — failed before any HTTP bytes reached Google) without marking the turn uncertain, while preserving uncertain-turn protection on post-connect failures.

## 0.1.19 (2026-12-18)

- Harden `/v1/processSession` initial `handshake()` retry handling in `process_session_transport.py`: raise transient retry budget from 3 to 5 attempts with bounded exponential backoff + jitter (respecting `Retry-After`), invalidate stale `_SHELL_CONFIG_CACHE` entries before retrying failed handshakes, and log concrete failure causes (`status=...` / `error_type=... code=...`) plus `backoff_s` while keeping immediate failure on `ProcessSessionAuthError` (401/403).

## 0.1.18 (2026-12-18)

- Support Gemini Omni uploaded-video editing/remix transport in `rpc_contracts.py` and `thinking_client.py`: detect video attachments (`.mp4`/`.mov`/`.webm`/`.mkv`/`.avi`/`.m4v`) and strip video duration/aspect/format companions (`jDe`/`kDe`/`lDe`), matching live `PI8Ctf` `fileType === 2` behavior.

## 0.1.17 (2026-12-18)

- Support Gemini Web image resolution companion group `23` (`80="1K"`, `81="2K"`, protobuf `VWd` field 5 at `query[0][9][6][1][4]`) and style/preset group `22` (`70..79 -> 1..10`, field 4) in `apply_image_companion_options()` and `ThinkingLevelGeminiClient.image_generation_scope(resolution=...)`, enforcing the live `otAQ7b` rule that Image GIF (`64`) disables resolution/style and restricts aspect ratio to `9:16`/`16:9`.
- Fix Gemini Web Video GIF transport in `rpc_contracts.py` and `thinking_client.py`: add observed `VIDEO_FORMAT_CODES[66] = 1` (`lDe={[66]:1,[67]:2}` -> `FH` field 5), strip disabled duration group `11` defaults when `output_format="gif"`, and reject explicit `duration_seconds` with Video GIF.
- Fix `apply_music_companion_options()` when only a custom-genre option (e.g., `pop` option `44` without duration/vocals) is selected: record `query[55]` without failing when `YBe` native enum parameters are empty (matching live `PI8Ctf` `vDe`).
- Extract live Gemini Web Cypress animated GIFs (`models/omni_1p5_gif`, `image/gif` at `conv_turn[3][12]` / `part_body[3]`) in `rpc_parsers.py` and attach them as `GeneratedImage` items during `ThinkingLevelGeminiClient.read_chat()` and `_parse_candidate()`.

## 0.1.16 (2026-12-18)

- Remove official Gemini API catalog and REST adapters (`gemini_api_models.py` and `NANO_BANANA_3` / `LYRIA_4` / `DECISION_2` / `LIVE_1` / `TRANSCRIBE_1` constants) that were added in `0.1.15`, keeping `gemini-web-core` strictly focused on reverse-engineered Gemini Web transport, models, and media options.

## 0.1.15 (2026-12-18)

- Support Gemini Web `auto` (`自动`, `1d44b34bcaa1c04d`, mode `6`) directly on `/v1/processSession`, prioritize live `_model_registry` model IDs in `_resolve_model_id()`, and map retired `argon`/`gemini-4-argon` to `carbon` (`95a4c0abcba24364`) when absent from the discovered registry.
- Add Web media `output_format` (`"image"`/`"gif"` in `image_generation_scope` via companion option `65`/`64`, and `"video"`/`"gif"` in `video_generation_scope` via companion option `67`/`66`) and preserve `image_format`/`music_*`/`video_format` options when `thinking_level` is set in `_set_web_request()`.

## 0.1.14 (2026-12-17)

- Fix live shared client teardown race during proactive browser cookie hot-reload (`ClientManager._restore_browser_authentication`): initialize a fresh replacement `ThinkingLevelGeminiClient` candidate instead of calling `client.close()` and clearing `_cookies` in-place on an already-dispatched live client shared by concurrent gateway requests, schedule delayed retirement of the replaced instance, and pop `GEMINI_PSIDTS` when empty.
- Harden `/v1/processSession` reliability:
  - Classify post-submit `GET` 401/403 rejections as `ProcessSessionUncertainError` (not retryable `ProcessSessionAuthError`) so accepted prompts are never double-submitted.
  - Race `get_connected.wait()` against `reader_task` via `asyncio.wait(..., FIRST_COMPLETED)` to avoid a 1.5s stall and prevent dispatching `post_prompt` onto an already-failed WebChannel, and mark `channel_valid = False` on `r2`/`r3` HTTP 400/401/403 so cleanup skips dead-channel `terminate` POSTs.
  - Evict stale `account_key:` entries from `_SHELL_CONFIG_CACHE` on cookie rotation so cache size stays bounded by account count.
- Cache localhost proxy reachability probes in `get_configured_proxy()` for 10s so concurrent requests no longer block the asyncio event loop with synchronous `socket.create_connection()` calls.
- Harden Mac-attached approval state and telemetry:
  - Fail closed in `WebTaskApprovalWatcher._process_task_chat()` when `OperationStore.is_mac_attached_chat()` raises a SQLite error (instead of silently suppressing it to `False`), switch `is_mac_attached_chat()`, `is_cleanup_protected()`, and `has_owned_task_chat()` to `read_only=True` connections (avoiding exclusive write locks and per-poll DDL), remove the dead `store.has_owned_task_chat()` call and dead `_browser_option()` helper, and record completed background Mac approvals in `_WEB_APPROVAL_TELEMETRY`.

## 0.1.13 (2026-12-17)

- Harden Mac-attached conversation isolation (fail-closed + persistent):
  - Persist any Task chat observed with `client_origin == 41`, `bound_device`, or `local_machine=True` in `OperationStore`'s `mac_attached_task_chats` table so Web RPC / Web DOM auto-approval permanently refuses that conversation even on subsequent `origin=40` turns or across restarts.
  - Fail closed when `fetch_recent_task_turns(..., limit=20)` fails or returns empty instead of assuming a chat is Web-only, and deduplicate refusal warning logs per `(chat_id, response_id)`.
- Stop `gemini-web-mcp` stdio servers from spawning duplicate background `watch_web_task_approvals()` loops by default in `server_lifespan()` (require explicit `GEMINI_MCP_WEB_APPROVAL_WATCHER=true`), keeping `com.gemini-web-mcp.gateway` as the single authorized Web approval owner so long-lived MCP children cannot run stale unguarded watchers.

## 0.1.12 (2026-12-17)

- Harden `/v1/processSession` transport: scope cookies with `gemini_cookie_jar()` (preventing host-only `OSID`/`LSID`/`COMPASS` leakage to `clients6.google.com`), forward `GEMINI_PROXY`, key `_SHELL_CONFIG_CACHE` by cookie fingerprint (`__Secure-1PSIDTS`/`SAPISID`/`SIDCC`) with `invalidate_shell_config_cache()`, and lazily bind `_API_KEY_LOCK` per running event loop.
- Classify HTTP `401`/`403` rejections in `/v1/processSession` as `ProcessSessionAuthError` (`AUTH_EXPIRED`) without misclassifying deterministic HTTP `400`/`401`/`403` prompt rejections as `ProcessSessionUncertainError`.
- Raise `/v1/processSession` `GET` stream duration ceiling from `75s` to `180s` with a `75s` per-chunk idle watchdog (stopping mid-stream `curl (28)` kills on slow `neon`/`carbon` turns), decode UTF-8 incrementally across chunk boundaries, handle WebChannel `["stop"]`, send current `AID` on `PromptProto`, and cap consecutive failed/empty polls.
- Sync `os.environ["GEMINI_PSIDTS"]` and invalidate shell config cache on browser cookie hot-reload, offload blocking browser cookie discovery to `asyncio.to_thread()` inside `ClientManager.initialize()`, and expire `SessionService` sessions by `updated_at` instead of `created_at`.

## 0.1.11 (2026-12-16)

- Add runtime Web Task auto-approval controls (`set_web_task_approvals_enabled`, `set_task_prefer_conversation_allow`) and live watcher telemetry (`web_task_approval_status_snapshot`: `last_scan_at`, `active_tasks`, `approved_total`, `recent_approvals`, `last_error`) so gateways and desktop apps can toggle and observe Web conversation auto-approvals without restarting.

## 0.1.10 (2026-12-16)

- Fix `/v1/processSession` browser fingerprint mismatches: remove the stale hardcoded `User-Agent: Chrome/136.0.0.0` override (allowing `curl_cffi` `impersonate="chrome"` to emit matching UA, `sec-ch-ua`, and TLS/HTTP2 fingerprints), send authentic cross-subdomain CORS XHR headers (`Accept: */*`, `Sec-Fetch-Site: same-site`, `Sec-Fetch-Mode: cors`, `Sec-Fetch-Dest: empty`, stripping default navigation `Sec-Fetch-User` and `Upgrade-Insecure-Requests`), and align `Accept-Language` with the protobuf `language` field.
- Fix `extract_process_session_server_token` (`PI9WOb` -> `X-Server-Token`) to JSON-unescape `\u003d` padding in `/app` HTML instead of silently dropping `X-Server-Token` ~67% of the time, and warn when `PI9WOb` is absent.

## 0.1.9 (2026-12-16)

- Strictly separate Mac-attached conversations from Web RPC approvals: extract `client_origin` (`turn[2][6]`, `41` = Mac `Gemini.app`) and `bound_device` (`turn[2][12]`, e.g. `["<UUID>", "Robert's Mac Mini"]`) in `rpc_parsers._task_progress_turn` and `fetch_task_progress_turn`.
- Mark confirmation cards on Mac-origin or device-bound turns (including `terminal_rond100` network commands) as `local_machine=True` and scan recent chat turns before Web RPC/DOM dispatch so Web approvals never interrupt Mac commands or disconnect the local Mac bridge.

## 0.1.8 (2026-12-16)

- Increase Web Task approval RPC dispatch timeout (`6s -> 12s`) and continuation verification read window (`1.5s -> 3.5s`) to prevent slow Google Task acknowledgments from falsely locking cards in `dispatch_unverified`.
- Log unverified Web Task RPC and DOM approval dispatches at `WARNING` level so stuck cards are immediately visible under `--log-level warning`.

## 0.1.7 (2026-12-15)

- Never silently fall back to `"hydrogen"` in `_resolve_approval_model` / `_approve_web_task_browser` when a Task conversation's `model_id` is missing or unmapped; scan up to 10 recent turns and fall back to DOM click approval instead of downgrading Carbon/Neon/Auto chats to Hydrogen.
- Require `gemini-auto-approver>=0.1.2,<0.2` (faster targeted native macOS AX traversal and model-selector chrome guard).

## 0.1.6 (2026-12-14)

- Detect silent `/v1/processSession` continuation rejection (`frame.cid != continuation[0]`) before emitting any output, raising `ProcessSessionContinuationRejectedError` (while recording the orphaned `actual_cid` for cleanup) so gateways never stream amnesiac blank-chat replies when upstream drops a sticky continuation.

## 0.1.5 (2026-12-13)

- Proactively trigger the installed macOS on-demand browser cookie refresh helper in the background once the verified session cache exceeds 45 minutes (`GEMINI_BROWSER_PROACTIVE_REFRESH_SECONDS`, default `2700`, `0` disables), preventing silent `__Secure-1PSIDTS` expiry from breaking remote cleanup and Web Task approvals while `/v1/processSession` stays active.

## 0.1.4 (2026-12-13)

- Default `GEMINI_API_PS_NOOP_STALL_SECONDS` to `0` (disabled / uncapped, opt-in) so deep slow Neon/Carbon thinking turns are never prematurely aborted; refresh `_DEFAULT_BUILD_LABEL` fallback to `boq_gemini-web-uiserver_20261212.10_p0` and allow up to `1.5s` for `GET` stream readiness before sending `POST prompt`.

## 0.1.3 (2026-12-13)

- Synchronize `/v1/processSession` prompt submission after `GET` stream connection, recognize field-7 status frames as progress, abort silent `['noop']`-only server stalls (`GEMINI_API_PS_NOOP_STALL_SECONDS`, default `180s`), and reject attachment uploads on explicitly unauthenticated SDK clients.
- Hot-reload fresher verified browser cookie caches from disk in `ClientManager` (including valid caches older than 15 minutes during auth restore) and prevent `_ApprovalConnection` from storing unauthenticated reconnected clients.
- Deduplicate revised cumulative stream chunks in `StreamTextAccumulator`.

## 0.1.2 (2026-12-12)

- Reuse `gemini-auto-approver` (`>=0.1.1,<0.2`) for Gemini.app button detection, conversation identification, and native macOS Accessibility (`AX`) handling while preserving the Core Web protocol and single-scheduler loop.
- Prevent Web Task workers from submitting automatic replies to local Mac cards. Keep one watcher for both routes.

## 0.1.1 (2026-12-12)

- Add an opt-in preference for verified conversation-scoped permission cards on Web and Mac.
- Include scan time in the default polling interval for active Tasks.
- Recheck delayed Web approvals without resending. Only count verified Web replies as approved.
- Recover repeated Task-list failures with a separate, account-bound approval connection.
- Request window titles during Mac checks, keep local cards off Web RPC and exclude queued checks from approval counts.

## 0.1.0 (2026-12-11)

- Extract the shared Gemini Web protocol, authentication, session, cleanup and approval services.
