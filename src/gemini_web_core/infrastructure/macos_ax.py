"""Compatibility imports for callers of the former Core AX implementation."""

from gemini_auto_approver.macos_ax import (
    NativeAXRuntime as _NativeAXRuntime,
    native_macos_ax_available,
    run_native_ax_tool,
)

__all__ = ["_NativeAXRuntime", "native_macos_ax_available", "run_native_ax_tool"]
