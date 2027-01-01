"""CUA driver and native macOS AX transport helpers for Web Task approval actions."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import shutil
import sys
from typing import Any

from ..infrastructure.macos_ax import native_macos_ax_available, run_native_ax_tool

logger = logging.getLogger(__name__)


def _parent():
    from . import web_task_approvals as parent

    return parent


def _resolve_ax_attr(name: str, fallback: Any) -> Any:
    for mod_name in (
        "gemini_web_core.services.web_task_approvals",
        "gemini_web_core.services.web_task_approval_actions",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, name):
            candidate = getattr(mod, name)
            if candidate is not fallback:
                return candidate
    return fallback


def _resolve_platform() -> str:
    for mod_name in (
        "gemini_web_core.services.web_task_approvals",
        "gemini_web_core.services.web_task_approval_actions",
    ):
        mod = sys.modules.get(mod_name)
        mod_sys = getattr(mod, "sys", None) if mod is not None else None
        if mod_sys is not None and hasattr(mod_sys, "platform"):
            plat = getattr(mod_sys, "platform")
            if plat != sys.platform:
                return str(plat)
    return sys.platform


def mac_app_ax_backend_status() -> str:
    if _resolve_platform() != "darwin":
        return "unsupported"
    pref = os.environ.get("GEMINI_MAC_APP_AX_BACKEND", "auto").strip().lower()
    native_avail_fn = _resolve_ax_attr("native_macos_ax_available", native_macos_ax_available)
    cua_bin_fn = _resolve_ax_attr("_cua_driver_bin", _cua_driver_bin)
    if pref != "cua-driver" and native_avail_fn():
        return "native"
    if pref != "native" and cua_bin_fn():
        return "cua-driver"
    return "unavailable"


def _cua_driver_bin() -> str | None:
    found = shutil.which("cua-driver")
    if found:
        return found
    candidate = Path.home() / ".local" / "bin" / "cua-driver"
    return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None


async def _run_cua_action(tool: str, payload: dict[str, Any], *, timeout: float = 10.0) -> dict[str, Any] | None:
    return await getattr(_parent(), "_run_cua_tool", _run_cua_tool)(tool, payload, timeout=timeout)


async def _run_cua_tool(tool: str, payload: dict[str, Any], *, timeout: float = 10.0) -> dict[str, Any] | None:
    platform = _resolve_platform()
    native_fn = _resolve_ax_attr("run_native_ax_tool", run_native_ax_tool)
    cua_bin_fn = _resolve_ax_attr("_cua_driver_bin", _cua_driver_bin)
    pref = os.environ.get("GEMINI_MAC_APP_AX_BACKEND", "auto").strip().lower()
    if platform == "darwin" and pref != "cua-driver":
        try:
            native_res = await asyncio.wait_for(asyncio.to_thread(native_fn, tool, payload), timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            logger.debug("Native AX tool timed out tool=%s timeout=%.1fs", tool, timeout)
            native_res = None
        if isinstance(native_res, dict):
            if tool == "list_windows" and not native_res.get("windows") and pref == "auto" and cua_bin_fn():
                pass
            else:
                return native_res
        if pref == "native":
            return None

    binary = cua_bin_fn()
    if not binary:
        return None
    proc = await asyncio.create_subprocess_exec(
        str(binary),
        "call",
        tool,
        json.dumps(payload, ensure_ascii=False),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, TimeoutError):
        proc.kill()
        await proc.wait()
        logger.debug("cua-driver timed out tool=%s timeout=%.1fs", tool, timeout)
        return None
    except BaseException:
        if proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        raise
    if proc.returncode != 0:
        stderr_text = stderr.decode("utf-8", errors="replace").strip()[:240] if stderr else ""
        logger.warning("cua-driver failed tool=%s rc=%s stderr=%s", tool, proc.returncode, stderr_text)
        return None
    try:
        raw_stdout = stdout.decode("utf-8", errors="replace")
        parsed = json.loads(raw_stdout)
    except ValueError:
        preview = raw_stdout.strip()[:120] if stdout else ""
        logger.debug("cua-driver invalid JSON tool=%s preview=%r", tool, preview)
        return None
    if (
        not isinstance(parsed, dict)
        or parsed.get("error")
        or parsed.get("refused")
        or parsed.get("success") is False
        or parsed.get("ok") is False
        or parsed.get("clicked") is False
    ):
        return None
    return parsed


async def _mac_gemini_app_is_frontmost(pid: int) -> bool:
    listed = await getattr(_parent(), "_run_cua_tool", _run_cua_tool)("list_apps", {})
    apps = listed.get("apps") if isinstance(listed, dict) else None
    if not isinstance(apps, list):
        return True
    for app in apps:
        if isinstance(app, dict) and app.get("pid") == pid:
            return app.get("active") is not False
    return True
