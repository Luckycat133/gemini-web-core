"""
Cookie 管理模块 - 自动刷新、监控和浏览器Cookie获取
"""

import logging
import os
from pathlib import Path as Path  # noqa: F401
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple


from .cookie_types import (  # noqa: F401
    BrowserCookieDiscovery as BrowserCookieDiscovery,
    CookieData,
    CookieStatus,
    _BrowserCookieAccessTimeout as _BrowserCookieAccessTimeout,
    _GEMINI_SECURE_SESSION_COOKIE,
    _GEMINI_SESSION_COOKIE,
    _GOOGLE_ACCOUNTS_COOKIE,
    _GOOGLE_ACCOUNTS_HOST as _GOOGLE_ACCOUNTS_HOST,
    _GOOGLE_CHALLENGE_COOKIE,
    _SUPPORTED_BROWSERS as _SUPPORTED_BROWSERS,
    gemini_cookie_jar as gemini_cookie_jar,
)

from .cookie_browser_discovery import (  # noqa: F401
    browser_base_paths as _discovery_browser_base_paths,
    browser_cookie_candidates as _discovery_browser_cookie_candidates,
    chrome_base_path as _discovery_chrome_base_path,
    chrome_selected_profile_directory as _discovery_chrome_selected_profile_directory,
    discover_browser_cookies as _discovery_discover_browser_cookies,
    has_symlink_ancestor as _has_symlink_ancestor,
    read_browser_candidates as _discovery_read_browser_candidates,
    read_cookie_jar as _discovery_read_cookie_jar,
    read_firefox_profile_cookies as _discovery_read_firefox_profile_cookies,
    read_regular_file_bounded as _read_regular_file_bounded,
    select_named_cookie_candidate as _discovery_select_named_cookie_candidate,
)
from .cookie_manager_ops import CookieManagerOpsMixin

logger = logging.getLogger(__name__)


class CookieManager(CookieManagerOpsMixin):
    """Cookie 管理器 - 处理自动刷新、监控和浏览器Cookie获取"""

    def __init__(
        self,
        psid_env: str = "GEMINI_PSID",
        psidts_env: str = "GEMINI_PSIDTS",
        refresh_threshold_hours: int = 24,
        auto_refresh: bool = True,
        on_cookie_update: Optional[Callable[[CookieData], None]] = None,
    ):
        """
        初始化 Cookie 管理器

        Args:
            psid_env: PSID 环境变量名
            psidts_env: PSIDTS 环境变量名
            refresh_threshold_hours: Cookie 刷新阈值（小时）
            auto_refresh: 是否启用自动刷新
            on_cookie_update: Cookie 更新回调函数
        """
        self.psid_env = psid_env
        self.psidts_env = psidts_env
        self.refresh_threshold = refresh_threshold_hours * 3600
        self.auto_refresh = auto_refresh
        self.on_cookie_update = on_cookie_update

        self._cookie_data: Optional[CookieData] = None
        self._lock = threading.Lock()
        self._monitor_thread: Optional[threading.Thread] = None
        self._monitor_running = False
        self._monitor_interval = 3600  # 1小时检查一次

        self._load_initial_cookie()

    def _load_initial_cookie(self) -> None:
        """加载初始 Cookie（从环境变量）"""
        psid = os.environ.get(self.psid_env, "")
        psidts = os.environ.get(self.psidts_env, "")

        if psid:
            self._cookie_data = CookieData(
                psid=psid, psidts=psidts, extra_cookies=self._load_extra_cookies_from_env(psid, psidts), source="manual"
            )
            self._cookie_data.status = CookieStatus.VALID
            logger.info("✅ 从环境变量加载 Cookie")

    @staticmethod
    def _load_extra_cookies_from_env(psid: str = "", psidts: str = "") -> Dict[str, str]:
        cookies: Dict[str, str] = {}
        if psid:
            cookies["__Secure-1PSID"] = psid
        if psidts:
            cookies["__Secure-1PSIDTS"] = psidts
        psidcc = os.environ.get("GEMINI_PSIDCC", "")
        if psidcc:
            cookies["__Secure-1PSIDCC"] = psidcc
        return cookies

    @staticmethod
    def _google_cookie_names() -> set[str]:
        return {
            "__Secure-1PSID",
            "__Secure-1PSIDTS",
            "__Secure-1PSIDCC",
            "__Secure-1PAPISID",
            "__Secure-3PSID",
            "__Secure-3PSIDTS",
            "__Secure-3PSIDCC",
            "__Secure-3PAPISID",
            "__Secure-BUCKET",
            "SID",
            "SIDCC",
            "HSID",
            "SSID",
            "APISID",
            "SAPISID",
            "NID",
            "AEC",
            _GOOGLE_CHALLENGE_COOKIE,
            "COMPASS",
            "GCL_AW_P",
            "SEARCH_SAMESITE",
            "_ga",
            "_ga_BF8Q35BMLM",
            "_ga_WC57KJ50ZZ",
            "_gcl_au",
            "S",
            "SNID",
            _GOOGLE_ACCOUNTS_COOKIE,
            _GEMINI_SESSION_COOKIE,
            _GEMINI_SECURE_SESSION_COOKIE,
        }

    @staticmethod
    def _redact_log_text(text: str) -> str:
        """Redact raw cookie values before logging."""
        if not text:
            return text
        redacted = text
        for cookie_name in ("__Secure-1PSID", "__Secure-1PSIDTS", "__Secure-1PSIDCC"):
            marker = f"{cookie_name}="
            if marker in redacted:
                parts: list[str] = []
                for segment in redacted.split(marker):
                    if not parts:
                        parts.append(segment)
                        continue
                    sep_idx = next(
                        (i for i, ch in enumerate(segment) if ch in ";& \t\r\n'\""),
                        len(segment),
                    )
                    parts.append("<redacted>" + segment[sep_idx:])
                redacted = marker.join(parts)
        return redacted

    @staticmethod
    def _browser_auth_reason(client: Any) -> str | None:
        from gemini_webapi.constants import AccountStatus

        status = getattr(client, "account_status", None)
        if status is None:
            return "BROWSER_COOKIE_AUTH_UNVERIFIED"
        if status != AccountStatus.AVAILABLE:
            return "BROWSER_COOKIE_AUTH_REJECTED"
        return None

    @staticmethod
    async def _probe_scheduled_registry_count(client) -> int:
        try:
            from gemini_webapi.types import RPCData
            from .infrastructure.rpc_contracts import get_contract
            from .infrastructure.rpc_parsers import extract_rpc_bodies, parse_contract_body
        except ImportError as e:
            logger.warning("gemini_webapi 不可用，无法探测定时操作 registry error_type=%s", type(e).__name__)
            return 0

        previous_language = getattr(client, "language", None)
        try:
            contract = get_contract("scheduled.registry")
            client.language = "zh-CN"
            response = await client._batch_execute(
                [RPCData(contract.rpc_id, contract.build_payload())],
                source_path=contract.source_path,
                close_on_error=False,
            )
            bodies = extract_rpc_bodies(response.text, contract.rpc_id)
            parsed = parse_contract_body(contract, bodies[0] if bodies else [])
            return len(parsed.value) if isinstance(parsed.value, list) else 0
        except Exception as e:
            from .domain.results import classify_exception

            if classify_exception(e).error_code == "RATE_LIMITED":
                raise
            logger.debug("Chrome profile 定时操作 registry 探测失败 error_type=%s", type(e).__name__)
        finally:
            if previous_language:
                client.language = previous_language
        return 0

    @staticmethod
    def get_cookie_from_browser(browser: str = "chrome", profile: str = "") -> Tuple[Optional[str], Optional[str]]:
        """
        从浏览器自动获取 Cookie

        Args:
            browser: 浏览器类型 (chrome, chrome-beta, safari, firefox, edge, opera, brave)

        Returns:
            (psid, psidts) 元组
        """
        cookies = CookieManager.get_cookies_from_browser(browser, profile=profile)
        return cookies.get("__Secure-1PSID"), cookies.get("__Secure-1PSIDTS")

    def update_cookie(
        self,
        psid: str,
        psidts: str = "",
        source: str = "manual",
        extra_cookies: Optional[Dict[str, str]] = None,
        notify: bool = True,
        guard: Optional[Callable[[], bool]] = None,
        expected_psid: Optional[str] = None,
    ) -> bool:
        """
        更新 Cookie

        Args:
            psid: 新的 PSID
            psidts: 新的 PSIDTS
            source: Cookie 来源

        Returns:
            是否更新成功
        """
        with self._lock:
            if expected_psid is not None and self._cookie_data is not None and self._cookie_data.psid != expected_psid:
                return False
            if guard is not None and not guard():
                return False
            if not psid:
                logger.error("❌ PSID 不能为空")
                return False

            self._cookie_data = CookieData(
                psid=psid,
                psidts=psidts,
                extra_cookies=extra_cookies or self._load_extra_cookies_from_env(psid, psidts),
                source=source,
                status=CookieStatus.VALID,
            )

            logger.info(f"✅ Cookie 已更新 (来源: {source})")

            if notify and self.on_cookie_update:
                try:
                    self.on_cookie_update(self._cookie_data)
                except Exception as e:
                    logger.error("❌ Cookie 更新回调失败 error_type=%s", type(e).__name__)

            return True

    def get_cookie(self) -> Optional[CookieData]:
        """
        获取当前 Cookie

        Returns:
            CookieData 对象或 None
        """
        with self._lock:
            return self._cookie_data

    def get_cookie_status(self) -> Tuple[CookieStatus, Dict[str, Any]]:
        """
        获取 Cookie 状态

        Returns:
            (状态, 详细信息)
        """
        with self._lock:
            if not self._cookie_data:
                return CookieStatus.UNKNOWN, {"has_cookie": False, "message": "未设置 Cookie"}

            age = time.time() - self._cookie_data.acquired_at
            hours = age / 3600

            info = {
                "has_cookie": True,
                "acquired_at": self._cookie_data.acquired_at,
                "age_hours": round(hours, 2),
                "source": self._cookie_data.source,
                "status": self._cookie_data.status.value,
            }

            if hours > self.refresh_threshold / 3600:
                status = CookieStatus.EXPIRED
                info["needs_refresh"] = True
            else:
                status = CookieStatus.VALID
                info["needs_refresh"] = False

            return status, info

    def needs_refresh(self) -> bool:
        """
        检查是否需要刷新 Cookie

        Returns:
            是否需要刷新
        """
        status, _ = self.get_cookie_status()
        return status == CookieStatus.EXPIRED

    def refresh_cookie(self, browser: Optional[str] = None) -> bool:
        """
        刷新 Cookie

        Args:
            browser: 浏览器类型（如果指定，则尝试从浏览器获取）

        Returns:
            是否刷新成功
        """
        with self._lock:
            if not self._cookie_data:
                logger.error("❌ 没有可用的 Cookie 进行刷新")
                return False

            self._cookie_data.status = CookieStatus.REFRESHING

        try:
            if browser:
                psid, psidts = self.get_cookie_from_browser(browser)
                if psid:
                    return self.update_cookie(psid, psidts or "", source=f"browser_{browser}")

            logger.warning("⚠️ 自动刷新需要用户交互，请手动更新 Cookie")
            return False

        finally:
            with self._lock:
                if self._cookie_data:
                    self._cookie_data.status = CookieStatus.VALID

    def _monitor_loop(self) -> None:
        """监控循环"""
        logger.info("🔍 Cookie 监控线程已启动")

        while self._monitor_running:
            try:
                status, info = self.get_cookie_status()

                if status == CookieStatus.EXPIRED:
                    logger.warning(f"⚠️ Cookie 可能已过期，使用时长: {info['age_hours']:.1f} 小时")

                    if self.auto_refresh:
                        logger.info("🔄 尝试自动刷新 Cookie...")
                        self.refresh_cookie()

                time.sleep(self._monitor_interval)

            except Exception as e:
                logger.error("❌ Cookie 监控出错 error_type=%s", type(e).__name__)
                time.sleep(60)

    def start_monitor(self, interval: int = 3600) -> None:
        """
        启动 Cookie 监控

        Args:
            interval: 监控间隔（秒）
        """
        with self._lock:
            if self._monitor_running:
                logger.warning("⚠️ Cookie 监控已在运行")
                return

            self._monitor_interval = interval
            self._monitor_running = True
            self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
            self._monitor_thread.start()
            logger.info(f"✅ Cookie 监控已启动 (间隔: {interval}秒)")

    def stop_monitor(self) -> None:
        """停止 Cookie 监控"""
        with self._lock:
            if not self._monitor_running:
                return

            self._monitor_running = False
            logger.info("🛑 Cookie 监控已停止")

    def to_env_vars(self) -> Dict[str, str]:
        """
        将 Cookie 转换为环境变量字典

        Returns:
            环境变量字典
        """
        with self._lock:
            if not self._cookie_data:
                return {}

            env = {self.psid_env: self._cookie_data.psid}

            if self._cookie_data.psidts:
                env[self.psidts_env] = self._cookie_data.psidts

            return env


# 全局 Cookie 管理器实例
_cookie_manager: Optional[CookieManager] = None
_cookie_manager_lock = threading.Lock()


def get_cookie_manager() -> CookieManager:
    """
    获取全局 Cookie 管理器实例（单例模式）

    Returns:
        CookieManager 实例
    """
    global _cookie_manager

    with _cookie_manager_lock:
        if _cookie_manager is None:
            _cookie_manager = CookieManager()
        return _cookie_manager


def init_cookie_manager(
    auto_refresh: bool = True, on_cookie_update: Optional[Callable[[CookieData], None]] = None
) -> CookieManager:
    """
    初始化全局 Cookie 管理器

    Args:
        auto_refresh: 是否启用自动刷新
        on_cookie_update: Cookie 更新回调

    Returns:
        CookieManager 实例
    """
    global _cookie_manager

    with _cookie_manager_lock:
        _cookie_manager = CookieManager(auto_refresh=auto_refresh, on_cookie_update=on_cookie_update)
        return _cookie_manager


from .cookie_types import (  # noqa: F401, E402
    Cookies as Cookies,
    Enum as Enum,
    Iterator as Iterator,
    _BROWSER_COOKIE_ACCESS_LOCK as _BROWSER_COOKIE_ACCESS_LOCK,
    _GEMINI_HOST_COOKIES as _GEMINI_HOST_COOKIES,
    contextmanager as contextmanager,
    dataclass as dataclass,
    field as field,
)
