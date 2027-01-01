#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Read-only SessionStart context; malformed or out-of-scope input fails open."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONTEXT = '先读 AGENTS.md；gemini-web-core 为 Gemini Web 生态共享协议/认证/状态存储核心。改动 rpc_*/operation_store_*/client_manager_*/cookie_manager* 须保持下游 gemini-web-mcp 与 gemini-web-gateway 兼容；坚持零遥测、零 prompt/cookie 日志、无私有路径，模块重构同步更新 README.md 与 README.zh-CN.md。'


def in_project(raw) -> bool:
    if not isinstance(raw, str) or not raw or not Path(raw).is_absolute():
        return False
    current = Path(raw).resolve(strict=True)
    if not current.is_dir() or (current != ROOT and ROOT not in current.parents):
        return False
    while current != ROOT:
        if any((current / marker).exists() for marker in ('.git', 'AGENTS.md', 'AGENTS.override.md', '.codex/config.toml', '.codex/hooks.json')):
            return False
        current = current.parent
    return True


def main() -> None:
    result = {}
    try:
        raw = sys.stdin.buffer.read(65537)
        if len(raw) <= 65536:
            data = json.loads(raw)
            if (
                isinstance(data, dict)
                and data.get("hook_event_name") == "SessionStart"
                and data.get("source") in ("startup", "resume", "compact", "clear")
                and in_project(data.get("cwd"))
                and in_project(str(Path.cwd()))
            ):
                result = {
                    "hookSpecificOutput": {
                        "hookEventName": "SessionStart",
                        "additionalContext": CONTEXT,
                    }
                }
    except (ValueError, TypeError, OSError, RuntimeError):
        pass
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
