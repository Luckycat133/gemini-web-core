"""Cookie manager integration and startup infrastructure helpers for client_wrapper."""

from __future__ import annotations

import logging
import os
import sys
from typing import Any, Dict

from .client_manager import ClientAuthenticationRequired, ClientRateLimited

logger = logging.getLogger("gemini_web_core.client_wrapper")


def _cw_mod() -> Any:
    mod = sys.modules.get("gemini_web_core.client_wrapper")
    if mod is not None:
        return mod
    from . import client_wrapper as _mod

    return _mod


def _on_cookie_update(cookie_data: Any) -> None:
    """Cookie 更新回调"""
    cw = _cw_mod()
    logger.info("🔄 Cookie 已更新，重置客户端...")
    os.environ["GEMINI_PSID"] = cookie_data.psid
    if cookie_data.psidts:
        os.environ["GEMINI_PSIDTS"] = cookie_data.psidts
    else:
        os.environ.pop("GEMINI_PSIDTS", None)
    cw.reset_client()


def init_cookie_manager_integration() -> None:
    """初始化 Cookie Manager 集成"""
    cw = _cw_mod()
    if not cw.COOKIE_MANAGER_AVAILABLE:
        return
    auto_refresh = os.environ.get("GEMINI_AUTO_REFRESH", "true").lower() == "true"
    cookie_manager = cw.init_cookie_manager(auto_refresh=auto_refresh, on_cookie_update=cw._on_cookie_update)
    if auto_refresh:
        cookie_manager.start_monitor()
    logger.info("✅ Cookie Manager 集成已初始化")


def get_cookie_from_browser(browser: str = "chrome", profile: str = "") -> bool:
    """从浏览器获取 Cookie"""
    cw = _cw_mod()
    if not cw.COOKIE_MANAGER_AVAILABLE:
        logger.error("❌ Cookie Manager 不可用")
        return False
    cm = cw.get_cookie_manager()
    discovery = cm.discover_browser_cookies(browser, profile=profile)
    cookies = discovery.cookies
    cw._client_manager.browser_auth_reason = discovery.reason
    psid = cookies.get("__Secure-1PSID")
    psidts = cookies.get("__Secure-1PSIDTS", "")
    if psid:
        source = discovery.source or f"browser_{browser}"
        success = cm.update_cookie(
            psid,
            psidts,
            source=source,
            extra_cookies=cookies,
        )
        if success:
            os.environ["GEMINI_PSID"] = psid
            if psidts:
                os.environ["GEMINI_PSIDTS"] = psidts
            else:
                os.environ.pop("GEMINI_PSIDTS", None)
            logger.info("✅ 已从浏览器获取 Cookie 并更新")
        return success
    return False


def list_browser_cookie_profiles(browser: str = "chrome", validate: bool = True) -> list[dict[str, Any]]:
    """List local browser cookie profile diagnostics without exposing cookie values."""
    cw = _cw_mod()
    if not cw.COOKIE_MANAGER_AVAILABLE:
        return [{"browser": browser, "error": "Cookie Manager unavailable"}]
    if validate:
        cw._prepare_browser_cookie_cache(force=True)
    return cw.get_cookie_manager().list_browser_cookie_profiles(browser, validate=validate)


def init_startup_infrastructure() -> None:
    """服务器启动时的基础设施自动化（AI 不可见）。"""
    cw = _cw_mod()
    cw.init_cookie_manager_integration()

    if cw.browser_cookie_auto_load_enabled() and not os.environ.get("GEMINI_PSID"):
        logger.info("🍪 环境变量未设置 Cookie，尝试从 Chrome 自动获取...")
        try:
            cw._client_manager.ensure_browser_cookie()
        except ClientAuthenticationRequired as error:
            logger.warning("Browser cookie autoload unavailable reason=%s", error.auth_reason)
        except ClientRateLimited:
            logger.warning("Browser cookie autoload temporarily rate-limited; deferring to tool call")


def ensure_web_cookie() -> None:
    """Make browser acquisition available to background submissions before they claim an account."""
    _cw_mod()._client_manager.ensure_browser_cookie()


def get_cookie_status() -> Dict[str, Any]:
    """获取 Cookie 状态"""
    cw = _cw_mod()
    if not cw.COOKIE_MANAGER_AVAILABLE:
        return {"available": False, "message": "Cookie Manager 不可用"}
    cookie_mgr = cw.get_cookie_manager()
    status, info = cookie_mgr.get_cookie_status()
    result: Dict[str, Any] = {
        **info,
        "available": True,
        "status": status.value,
        "browser_auto_load": cw.browser_cookie_auto_load_enabled(),
        "browser_auth_reason": cw._client_manager.browser_auth_reason,
    }
    if not result.get("has_cookie") and result["browser_auto_load"]:
        from .browser_session_cache import inspect_verified_browser_session_cache

        cached = inspect_verified_browser_session_cache()
        if cached is not None:
            refresh_threshold = float(getattr(cookie_mgr, "refresh_threshold", 24 * 3600))
            needs_refresh = (not cached["fresh"]) or cached["age_seconds"] > refresh_threshold
            result.update(
                {
                    "has_cookie": True,
                    "acquired_at": cached["verified_at"],
                    "age_hours": cached["age_hours"],
                    "source": cached["source"],
                    "status": "expired" if needs_refresh else "valid",
                    "needs_refresh": needs_refresh,
                    "cached_session": True,
                    "cache_path": cached["cache_path"],
                }
            )
            result.pop("message", None)
    return result
