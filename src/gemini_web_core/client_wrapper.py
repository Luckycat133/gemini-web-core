"""
Gemini 客户端封装 - 门面模式
提供统一的向后兼容接口，内部委托给专门的管理类
"""

import inspect
import logging
import os
from collections.abc import Mapping
from functools import wraps
from typing import Any, Dict, Optional, Self

from .client_manager import (
    ClientAuthenticationRequired as ClientAuthenticationRequired,
    ClientManager,
    ClientRateLimited as ClientRateLimited,
    browser_cookie_auto_load_enabled,
    get_configured_proxy,  # noqa: F401  (re-exported as public facade API)
    get_default_chat_retention_seconds,
    prepare_browser_cookie_cache as _prepare_browser_cookie_cache,
    validate_config,  # noqa: F401  (re-exported as public facade API)
)
from .client_wrapper_cleanup import (  # noqa: F401
    abort_generation as abort_generation,
    batch_delete_remote_chats as batch_delete_remote_chats,
    cleanup_due_remote_chats as cleanup_due_remote_chats,
    delete_remote_chat as delete_remote_chat,
    delete_remote_chat_result as delete_remote_chat_result,
    finalize_remote_chat_cleanup as finalize_remote_chat_cleanup,
    finalize_remote_chat_cleanup_from_response as finalize_remote_chat_cleanup_from_response,
    list_pending_remote_chat_cleanup as list_pending_remote_chat_cleanup,
    release_retained_chats_by_source as release_retained_chats_by_source,
    schedule_remote_chat_cleanup as schedule_remote_chat_cleanup,
    schedule_remote_chat_cleanup_from_response as schedule_remote_chat_cleanup_from_response,
)
from .client_wrapper_cookies import (  # noqa: F401
    _on_cookie_update as _on_cookie_update,
    ensure_web_cookie as ensure_web_cookie,
    get_cookie_from_browser as get_cookie_from_browser,
    get_cookie_status as get_cookie_status,
    init_cookie_manager_integration as init_cookie_manager_integration,
    init_startup_infrastructure as init_startup_infrastructure,
    list_browser_cookie_profiles as list_browser_cookie_profiles,
)
from .client_wrapper_lifespan import (  # noqa: F401
    _GATEWAY_CLEANUP_GRACE_SECONDS as _GATEWAY_CLEANUP_GRACE_SECONDS,
    _await_shutdown_step as _await_shutdown_step,
    _drain_due_cleanup as _drain_due_cleanup,
    _maintenance_hooks as _maintenance_hooks,
    _parent_process_gone as _parent_process_gone,
    _shutdown_hooks as _shutdown_hooks,
    register_maintenance_hook as register_maintenance_hook,
    register_shutdown_hook as register_shutdown_hook,
    server_lifespan as server_lifespan,
)
from .domain import CleanupObservation, DomainResult
from .remote_chat_cleanup_manager import RemoteChatCleanupManager
from .services.lifecycle import (
    ConversationLifecycleService,
    LifecycleResetAllData,
)
from .session_manager import SessionData, SessionOperationResult, SessionService

logger = logging.getLogger(__name__)


class _AttributeMapping(dict[str, Any]):
    """Keep mapping semantics while exposing fields to legacy attribute readers."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _adapt_history_value(value: Any) -> Any:
    """Recursively adapt mapping-backed history values without changing objects."""
    if isinstance(value, _AttributeMapping):
        return value
    if isinstance(value, Mapping):
        return _AttributeMapping({key: _adapt_history_value(item) for key, item in value.items()})
    if isinstance(value, list):
        return [_adapt_history_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_adapt_history_value(item) for item in value)
    return value


def _install_history_compatibility(client: Any) -> Any:
    """Normalize only history-return values while preserving the client identity."""
    if getattr(client, "_gemini_mcp_history_compatible", False):
        return client
    list_chats = getattr(client, "list_chats", None)
    if callable(list_chats):

        @wraps(list_chats)
        def list_chats_compatible(*args: Any, **kwargs: Any) -> Any:
            return _adapt_history_value(list_chats(*args, **kwargs))

        try:
            setattr(client, "list_chats", list_chats_compatible)
        except (AttributeError, TypeError):
            logger.debug("Could not install list_chats mapping compatibility on %s", type(client).__name__)
    read_chat = getattr(client, "read_chat", None)
    if callable(read_chat):

        @wraps(read_chat)
        async def read_chat_compatible(*args: Any, **kwargs: Any) -> Any:
            result = read_chat(*args, **kwargs)
            if inspect.isawaitable(result):
                result = await result
            return _adapt_history_value(result)

        try:
            setattr(client, "read_chat", read_chat_compatible)
        except (AttributeError, TypeError):
            logger.debug("Could not install read_chat mapping compatibility on %s", type(client).__name__)
    try:
        setattr(client, "_gemini_mcp_history_compatible", True)
    except (AttributeError, TypeError):
        pass
    return client


class ScheduledCleanupChatId(str):
    """String-compatible chat ID carrying its structured scheduling evidence."""

    cleanup_observation: CleanupObservation

    def __new__(cls, value: str, observation: CleanupObservation) -> Self:
        instance = super().__new__(cls, value)
        instance.cleanup_observation = observation
        return instance


def _session_data_to_dict(data: Optional[SessionData]) -> Optional[Dict[str, Any]]:
    """将 SessionData 转换为字典以保持向后兼容"""
    if data is None:
        return None
    return {
        "session": data.session,
        "session_id": data.session_id,
        "model": data.model,
        "thinking_level": data.thinking_level,
        "learning_mode": data.learning_mode,
        "temporary": data.temporary,
        "created_at": data.created_at,
        "updated_at": data.updated_at,
        "upstream_chat_id": data.upstream_chat_id,
        "retain_chat": data.retain_chat,
        "delete_after_seconds": data.delete_after_seconds,
        "lifecycle_state": data.lifecycle_state.value,
    }


try:
    from .cookie_manager import (
        CookieData as CookieData,
        get_cookie_manager as get_cookie_manager,
        init_cookie_manager as init_cookie_manager,
    )

    COOKIE_MANAGER_AVAILABLE = True
except ImportError:
    CookieData = Any  # type: ignore[assignment,misc]
    COOKIE_MANAGER_AVAILABLE = False
    logger.warning("cookie_manager 模块不可用")

# 全局管理器实例
_client_manager = ClientManager()
_session_manager = SessionService()
_cleanup_manager = RemoteChatCleanupManager(
    client_provider=lambda: _client_manager.get_client(),
    retention_provider=get_default_chat_retention_seconds,
)
_lifecycle_service = ConversationLifecycleService(
    session_provider=lambda: _session_manager,
    cleanup_provider=lambda: _cleanup_manager,
)


# ============ 客户端管理接口 ============


def get_gemini_client() -> Any:
    """获取 GeminiClient，并规范化混合对象/映射历史返回值。"""
    return _install_history_compatibility(_client_manager.get_client())


async def initialize_client() -> Any:
    """完成客户端初始化"""
    return await _client_manager.initialize()


def reset_client() -> None:
    """重置客户端"""
    _client_manager.reset()
    _lifecycle_service.clear_sessions()


async def reset_client_async() -> Optional[DomainResult[LifecycleResetAllData]]:
    """重置客户端并等待旧连接关闭。"""
    reset_result: Optional[DomainResult[LifecycleResetAllData]] = None
    if isinstance(_session_manager, SessionService):
        reset_result = await _lifecycle_service.reset_all(
            delete_callback=lambda cid: delete_remote_chat(cid),
        )
    else:
        _lifecycle_service.clear_sessions()
    await _client_manager.reset_async()
    return reset_result


async def recover_client_connection(*, refresh_browser_cookie: bool = False) -> None:
    """Reset only the underlying transport client without discarding active sessions."""
    cookie_source = ""
    if refresh_browser_cookie and COOKIE_MANAGER_AVAILABLE:
        try:
            cookie_info = get_cookie_manager().get_cookie()
            cookie_source = str(getattr(cookie_info, "source", "") or "")
        except Exception:
            cookie_source = ""
    await _client_manager.reset_async()
    if (
        refresh_browser_cookie
        and browser_cookie_auto_load_enabled()
        and (not os.environ.get("GEMINI_PSID") or cookie_source.startswith(("browser_", "browser_worker")))
    ):
        from .client_manager import _verified_browser_session_cache_signature

        os.environ.pop("GEMINI_PSID", None)
        os.environ.pop("GEMINI_PSIDTS", None)
        _prepare_browser_cookie_cache(force=True, preserve_verified_session_cache=True)
        current_sig = _verified_browser_session_cache_signature()
        rejected_sig = getattr(_client_manager, "_rejected_stale_cache_sig", None)
        if not (
            _client_manager.browser_auth_reason == "BROWSER_COOKIE_ACCESS_DENIED"
            and rejected_sig is not None
            and current_sig == rejected_sig
        ):
            _client_manager.browser_auth_reason = None
            _client_manager._browser_retry_at = 0.0


# ============ 会话管理接口 ============


def create_session(
    session: Any,
    model: str = "flash",
    thinking_level: str = "standard",
    learning_mode: Optional[str] = None,
    temporary: bool = False,
    retain_chat: bool = False,
    delete_after_seconds: Optional[int] = None,
) -> SessionOperationResult:
    """创建带不可碰撞本地 ID 的共享会话。"""
    return _lifecycle_service.create_session(
        session,
        model,
        thinking_level=thinking_level,
        learning_mode=learning_mode,
        temporary=temporary,
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
    )


def store_session(
    session_id: str,
    session: Any,
    model: str = "flash",
    thinking_level: str = "standard",
    learning_mode: Optional[str] = None,
    temporary: bool = False,
    retain_chat: bool = False,
    delete_after_seconds: Optional[int] = None,
) -> None:
    """存储会话"""
    _lifecycle_service.store_session(
        session_id,
        session,
        model,
        thinking_level=thinking_level,
        learning_mode=learning_mode,
        temporary=temporary,
        retain_chat=retain_chat,
        delete_after_seconds=delete_after_seconds,
    )


def get_session(session_id: str) -> Optional[Dict[str, Any]]:
    """获取存储的会话"""
    return _session_data_to_dict(_lifecycle_service.get_session(session_id))


def lookup_session(session_id: str) -> SessionOperationResult:
    """查找共享会话并保留显式 SESSION_NOT_FOUND 结果。"""
    return _lifecycle_service.lookup_session(session_id)


async def send_session_message(session_id: str, **request_kwargs: Any) -> SessionOperationResult:
    """通过共享会话服务串行发送消息。"""
    return await _lifecycle_service.send_message(session_id, **request_kwargs)


async def send_session_message_stream(session_id: str, **request_kwargs: Any) -> SessionOperationResult:
    """通过共享会话服务串行消费一次流式消息。"""
    return await _lifecycle_service.send_message_stream(session_id, **request_kwargs)


async def reset_session(session_id: str) -> SessionOperationResult:
    """只重置指定会话，并按保留策略清理其远端聊天。"""
    return await _lifecycle_service.reset_one(
        session_id,
        delete_callback=lambda cid: delete_remote_chat(cid),
    )


def remove_session(session_id: str) -> None:
    """移除会话"""
    _lifecycle_service.remove_session(session_id)


def pop_session(session_id: str) -> Optional[Dict[str, Any]]:
    """移除并返回会话数据。"""
    return _session_data_to_dict(_lifecycle_service.pop_session(session_id))


def clear_sessions() -> None:
    """清空所有会话"""
    _lifecycle_service.clear_sessions()


def cleanup_expired_sessions() -> None:
    """清理过期会话。"""
    _lifecycle_service.cleanup_expired_sessions()


def list_sessions() -> Dict[str, Dict[str, Any]]:
    """获取所有会话"""
    sessions = _lifecycle_service.list_sessions()
    return {
        sid: _session_data_to_dict(data)  # type: ignore[misc]  # data 非 None 时返回 Dict
        for sid, data in sessions.items()
        if data is not None
    }
