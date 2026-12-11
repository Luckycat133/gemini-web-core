"""Native zero-dependency macOS Accessibility (AXUIElement) backend for Gemini.app approvals.

Uses only Python stdlib ``ctypes`` against system ``CoreFoundation`` and
``ApplicationServices`` frameworks so macOS users do not need any external
``cua-driver`` binary to auto-approve Mac Gemini.app local confirmation cards.
"""

from __future__ import annotations

from collections import OrderedDict, deque
import ctypes
from ctypes import byref, c_bool, c_char_p, c_double, c_int32, c_int64, c_uint32, c_void_p
import logging
import subprocess
import sys
import threading
import time
from typing import Any
import uuid

logger = logging.getLogger(__name__)

_K_CF_STRING_ENCODING_UTF8 = 0x08000100
_K_AX_VALUE_CGSIZE_TYPE = 2
_MAX_SNAPSHOTS = 4
_DEFAULT_MAX_ELEMENTS = 2000
_DEFAULT_TIMEOUT_MS = 20000


class _CGSize(ctypes.Structure):
    _fields_ = [("width", c_double), ("height", c_double)]


class _NativeAXRuntime:
    """Thin ctypes wrapper over CoreFoundation + ApplicationServices AXUIElement."""

    def __init__(self) -> None:
        self._cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        self._asvc = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")

        self._cf.CFStringCreateWithCString.argtypes = [c_void_p, c_char_p, c_uint32]
        self._cf.CFStringCreateWithCString.restype = c_void_p
        self._cf.CFStringGetLength.argtypes = [c_void_p]
        self._cf.CFStringGetLength.restype = c_int64
        self._cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, c_int64, c_uint32]
        self._cf.CFStringGetCString.restype = c_bool
        self._cf.CFGetTypeID.argtypes = [c_void_p]
        self._cf.CFGetTypeID.restype = c_int64
        self._cf.CFStringGetTypeID.restype = c_int64
        self._cf.CFArrayGetTypeID.restype = c_int64
        self._cf.CFBooleanGetTypeID.restype = c_int64
        self._cf.CFBooleanGetValue.argtypes = [c_void_p]
        self._cf.CFBooleanGetValue.restype = c_bool
        self._cf.CFArrayGetCount.argtypes = [c_void_p]
        self._cf.CFArrayGetCount.restype = c_int64
        self._cf.CFArrayGetValueAtIndex.argtypes = [c_void_p, c_int64]
        self._cf.CFArrayGetValueAtIndex.restype = c_void_p
        self._cf.CFRetain.argtypes = [c_void_p]
        self._cf.CFRetain.restype = c_void_p
        self._cf.CFRelease.argtypes = [c_void_p]

        self._asvc.AXIsProcessTrusted.restype = c_bool
        self._asvc.AXUIElementCreateApplication.argtypes = [c_int32]
        self._asvc.AXUIElementCreateApplication.restype = c_void_p
        self._asvc.AXUIElementCopyAttributeValue.argtypes = [c_void_p, c_void_p, ctypes.POINTER(c_void_p)]
        self._asvc.AXUIElementCopyAttributeValue.restype = c_int32
        self._asvc.AXUIElementCopyActionNames.argtypes = [c_void_p, ctypes.POINTER(c_void_p)]
        self._asvc.AXUIElementCopyActionNames.restype = c_int32
        self._asvc.AXUIElementPerformAction.argtypes = [c_void_p, c_void_p]
        self._asvc.AXUIElementPerformAction.restype = c_int32
        self._asvc.AXValueGetValue.argtypes = [c_void_p, c_int32, c_void_p]
        self._asvc.AXValueGetValue.restype = c_bool

        self._cf_str_tid = int(self._cf.CFStringGetTypeID())
        self._cf_arr_tid = int(self._cf.CFArrayGetTypeID())
        self._cf_bool_tid = int(self._cf.CFBooleanGetTypeID())

        self._lock = threading.Lock()
        self._snapshots: OrderedDict[str, dict[int, int]] = OrderedDict()

    def is_trusted(self) -> bool:
        try:
            return bool(self._asvc.AXIsProcessTrusted())
        except Exception:
            return False

    def _cfstr(self, text: str) -> int:
        return int(self._cf.CFStringCreateWithCString(None, text.encode("utf-8"), _K_CF_STRING_ENCODING_UTF8) or 0)

    def _release(self, ref: int | None) -> None:
        if ref:
            self._cf.CFRelease(c_void_p(ref))

    def _retain(self, ref: int) -> int:
        if ref:
            self._cf.CFRetain(c_void_p(ref))
        return ref

    def _py_str(self, ref: int | None) -> str | None:
        if not ref or int(self._cf.CFGetTypeID(c_void_p(ref))) != self._cf_str_tid:
            return None
        length = int(self._cf.CFStringGetLength(c_void_p(ref)))
        buf_size = max(32, length * 4 + 16)
        buf = ctypes.create_string_buffer(buf_size)
        if self._cf.CFStringGetCString(c_void_p(ref), buf, buf_size, _K_CF_STRING_ENCODING_UTF8):
            return buf.value.decode("utf-8", errors="replace")
        return None

    def _py_bool(self, ref: int | None) -> bool | None:
        if not ref or int(self._cf.CFGetTypeID(c_void_p(ref))) != self._cf_bool_tid:
            return None
        return bool(self._cf.CFBooleanGetValue(c_void_p(ref)))

    def _ax_attr(self, elem: int, attr: str) -> int | None:
        key = self._cfstr(attr)
        if not key:
            return None
        out = c_void_p()
        try:
            err = int(self._asvc.AXUIElementCopyAttributeValue(c_void_p(elem), c_void_p(key), byref(out)))
        finally:
            self._release(key)
        if err != 0 or not out.value:
            return None
        return int(out.value)

    def _ax_str(self, elem: int, attr: str) -> str:
        ref = self._ax_attr(elem, attr)
        if not ref:
            return ""
        try:
            return self._py_str(ref) or ""
        finally:
            self._release(ref)

    def _ax_bool(self, elem: int, attr: str) -> bool | None:
        ref = self._ax_attr(elem, attr)
        if not ref:
            return None
        try:
            return self._py_bool(ref)
        finally:
            self._release(ref)

    def _ax_size(self, elem: int) -> tuple[float, float]:
        ref = self._ax_attr(elem, "AXSize")
        if not ref:
            return 0.0, 0.0
        try:
            size = _CGSize()
            if self._asvc.AXValueGetValue(c_void_p(ref), _K_AX_VALUE_CGSIZE_TYPE, byref(size)):
                return float(size.width), float(size.height)
            return 0.0, 0.0
        finally:
            self._release(ref)

    def _ax_supports_press(self, elem: int) -> bool:
        out = c_void_p()
        err = int(self._asvc.AXUIElementCopyActionNames(c_void_p(elem), byref(out)))
        if err != 0 or not out.value:
            return False
        arr = int(out.value)
        try:
            if int(self._cf.CFGetTypeID(c_void_p(arr))) != self._cf_arr_tid:
                return False
            count = int(self._cf.CFArrayGetCount(c_void_p(arr)))
            for idx in range(count):
                item = int(self._cf.CFArrayGetValueAtIndex(c_void_p(arr), idx) or 0)
                if self._py_str(item) == "AXPress":
                    return True
            return False
        finally:
            self._release(arr)

    def _find_app_pids(self, app_name: str) -> list[int]:
        try:
            proc = subprocess.run(
                ["/usr/bin/pgrep", "-x", app_name],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=3.0,
            )
        except Exception:
            return []
        if proc.returncode != 0:
            return []
        pids: list[int] = []
        for token in proc.stdout.decode("utf-8", errors="replace").split():
            try:
                pids.append(int(token))
            except ValueError:
                continue
        return pids

    def _store_snapshot(self, elements: dict[int, int]) -> str:
        snap_id = f"ax-{uuid.uuid4().hex[:12]}"
        evicted: list[dict[int, int]] = []
        with self._lock:
            self._snapshots[snap_id] = elements
            while len(self._snapshots) > _MAX_SNAPSHOTS:
                _, old_map = self._snapshots.popitem(last=False)
                evicted.append(old_map)
        for old_map in evicted:
            for ref in old_map.values():
                self._release(ref)
        return snap_id

    def list_windows(self, app_name: str) -> dict[str, Any]:
        windows: list[dict[str, Any]] = []
        for pid in self._find_app_pids(app_name):
            app_ref = int(self._asvc.AXUIElementCreateApplication(pid) or 0)
            if not app_ref:
                continue
            try:
                wins_ref = self._ax_attr(app_ref, "AXWindows")
                if not wins_ref:
                    continue
                try:
                    if int(self._cf.CFGetTypeID(c_void_p(wins_ref))) != self._cf_arr_tid:
                        continue
                    count = int(self._cf.CFArrayGetCount(c_void_p(wins_ref)))
                    for idx in range(count):
                        win_ref = int(self._cf.CFArrayGetValueAtIndex(c_void_p(wins_ref), idx) or 0)
                        if not win_ref:
                            continue
                        width, height = self._ax_size(win_ref)
                        windows.append({
                            "pid": pid,
                            "window_id": idx,
                            "layer": 0,
                            "title": self._ax_str(win_ref, "AXTitle"),
                            "bounds": {"width": width, "height": height},
                        })
                finally:
                    self._release(wins_ref)
            finally:
                self._release(app_ref)
        return {"windows": windows}

    def list_apps(self, app_name: str = "Gemini") -> dict[str, Any]:
        apps: list[dict[str, Any]] = []
        for pid in self._find_app_pids(app_name):
            app_ref = int(self._asvc.AXUIElementCreateApplication(pid) or 0)
            if not app_ref:
                continue
            try:
                frontmost = self._ax_bool(app_ref, "AXFrontmost")
                apps.append({"pid": pid, "name": app_name, "active": bool(frontmost)})
            finally:
                self._release(app_ref)
        return {"apps": apps}

    def get_window_state(
        self,
        *,
        pid: int,
        window_id: int,
        query: str = "",
        max_elements: int = _DEFAULT_MAX_ELEMENTS,
        timeout_ms: int = _DEFAULT_TIMEOUT_MS,
    ) -> dict[str, Any] | None:
        app_ref = int(self._asvc.AXUIElementCreateApplication(pid) or 0)
        if not app_ref:
            return None
        query_terms = [term.strip().casefold() for term in query.split("|") if term.strip()]
        deadline = time.monotonic() + max(0.5, timeout_ms / 1000.0)
        try:
            wins_ref = self._ax_attr(app_ref, "AXWindows")
            if not wins_ref:
                return None
            try:
                if int(self._cf.CFGetTypeID(c_void_p(wins_ref))) != self._cf_arr_tid:
                    return None
                count = int(self._cf.CFArrayGetCount(c_void_p(wins_ref)))
                if window_id < 0 or window_id >= count:
                    return None
                root = int(self._cf.CFArrayGetValueAtIndex(c_void_p(wins_ref), window_id) or 0)
                if not root:
                    return None
                self._retain(root)
            finally:
                self._release(wins_ref)
        finally:
            self._release(app_ref)

        win_title = self._ax_str(root, "AXTitle").replace('"', "'").strip()
        lines: list[str] = [f'- [0] AXWindow "{win_title}"']
        retained_elements: dict[int, int] = {}
        queue: deque[tuple[int, tuple[str, ...]]] = deque([(root, ())])
        visited = 0
        row_idx = 0
        truncated = False

        def append_context(groups: tuple[str, ...], line: str) -> None:
            for depth, group in enumerate(groups):
                lines.append("  " * depth + f"- AXGroup ({group})")
            lines.append("  " * len(groups) + line)

        try:
            while queue and visited < max_elements and time.monotonic() < deadline:
                cur, groups = queue.popleft()
                visited += 1
                keep_cur = False
                try:
                    role = self._ax_str(cur, "AXRole")
                    if role == "AXButton":
                        title = self._ax_str(cur, "AXTitle").strip()
                        desc = self._ax_str(cur, "AXDescription").strip()
                        ident = self._ax_str(cur, "AXIdentifier").strip()
                        label = title or desc
                        haystack = f"{label} {ident}".casefold()
                        if not query_terms or any(term in haystack for term in query_terms):
                            enabled = self._ax_bool(cur, "AXEnabled")
                            pressable = self._ax_supports_press(cur)
                            row_idx += 1
                            if title and not ident.startswith("sidebar.conversation."):
                                safe_title = title.replace('"', "'")
                                label_part = f'"{safe_title}"'
                            else:
                                safe_desc = (desc or title).replace("(", "[").replace(")", "]")
                                label_part = f"({safe_desc})"
                            meta_parts: list[str] = []
                            if ident:
                                meta_parts.append(f"id={ident}")
                            if pressable:
                                meta_parts.append("actions=press")
                            if enabled is False:
                                meta_parts.append("disabled=true")
                            meta = f" [{' '.join(meta_parts)}]" if meta_parts else ""
                            append_context(groups, f"- [{row_idx}] AXButton {label_part}{meta}")
                            if pressable and enabled is not False:
                                retained_elements[row_idx] = cur
                                keep_cur = True
                    elif role == "AXGroup":
                        group_label = (self._ax_str(cur, "AXDescription") or self._ax_str(cur, "AXTitle")).strip()
                        lowered = group_label.casefold()
                        safe_group = group_label.replace("(", "[").replace(")", "]")
                        if group_label and ("删除" in group_label or "delete" in lowered):
                            row_idx += 1
                            append_context(groups, f"- [{row_idx}] AXGroup ({safe_group})")
                        if group_label:
                            groups = (*groups, safe_group)
                    elif role == "AXStaticText":
                        text = (self._ax_str(cur, "AXValue") or self._ax_str(cur, "AXTitle")
                                or self._ax_str(cur, "AXDescription")).strip()
                        if text and any(term in text.casefold() for term in query_terms):
                            safe_text = text.replace('"', "'").replace("\n", " ")
                            append_context(groups, f'- AXStaticText = "{safe_text}"')

                    children_ref = self._ax_attr(cur, "AXChildren")
                    if children_ref:
                        try:
                            if int(self._cf.CFGetTypeID(c_void_p(children_ref))) == self._cf_arr_tid:
                                child_count = int(self._cf.CFArrayGetCount(c_void_p(children_ref)))
                                for cidx in range(child_count):
                                    child = int(self._cf.CFArrayGetValueAtIndex(c_void_p(children_ref), cidx) or 0)
                                    if child:
                                        self._retain(child)
                                        queue.append((child, groups))
                        finally:
                            self._release(children_ref)
                finally:
                    if not keep_cur:
                        self._release(cur)
        finally:
            truncated = bool(queue)
            while queue:
                self._release(queue.popleft()[0])

        snap_id = self._store_snapshot(retained_elements)
        return {"snapshot_id": snap_id, "tree_markdown": "\n".join(lines), "truncated": truncated}

    def click(self, element_token: str) -> dict[str, Any]:
        if ":" not in element_token:
            return {"error": "invalid element_token"}
        snap_id, raw_row = element_token.rsplit(":", 1)
        try:
            row = int(raw_row)
        except ValueError:
            return {"error": "invalid row index"}
        with self._lock:
            snap = self._snapshots.get(snap_id)
            elem = snap.get(row) if snap is not None else None
            if elem:
                self._retain(elem)
        if not elem:
            return {"error": "snapshot or element expired"}
        action_key = self._cfstr("AXPress")
        try:
            err = int(self._asvc.AXUIElementPerformAction(c_void_p(elem), c_void_p(action_key)))
        finally:
            self._release(action_key)
            self._release(elem)
        if err != 0:
            return {"error": f"AXPress failed (code={err})"}
        return {"ok": True, "delivery_mode": "background", "backend": "native_macos_ax"}


_RUNTIME_LOCK = threading.Lock()
_RUNTIME_INSTANCE: _NativeAXRuntime | None = None
_RUNTIME_UNAVAILABLE = False


def _get_runtime() -> _NativeAXRuntime | None:
    global _RUNTIME_INSTANCE, _RUNTIME_UNAVAILABLE
    if sys.platform != "darwin" or _RUNTIME_UNAVAILABLE:
        return None
    with _RUNTIME_LOCK:
        if _RUNTIME_INSTANCE is not None:
            return _RUNTIME_INSTANCE
        if _RUNTIME_UNAVAILABLE:
            return None
        try:
            runtime = _NativeAXRuntime()
        except Exception as exc:
            logger.debug("Native macOS AX runtime unavailable: %s", exc)
            _RUNTIME_UNAVAILABLE = True
            return None
        _RUNTIME_INSTANCE = runtime
        return runtime


def native_macos_ax_available() -> bool:
    """Return True on macOS when Accessibility permission is granted for this process."""
    runtime = _get_runtime()
    return bool(runtime is not None and runtime.is_trusted())


def run_native_ax_tool(tool: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Execute one Mac Gemini.app AX query/action natively without cua-driver."""
    runtime = _get_runtime()
    if runtime is None or not runtime.is_trusted():
        return None
    if tool == "list_windows":
        app_name = str(payload.get("app") or "Gemini")
        return runtime.list_windows(app_name)
    if tool == "list_apps":
        return runtime.list_apps(str(payload.get("app") or "Gemini"))
    if tool == "get_window_state":
        pid = payload.get("pid")
        wid = payload.get("window_id")
        if not isinstance(pid, int) or not isinstance(wid, int):
            return None
        return runtime.get_window_state(
            pid=pid,
            window_id=wid,
            query=str(payload.get("query") or ""),
            max_elements=int(payload.get("max_elements") or _DEFAULT_MAX_ELEMENTS),
            timeout_ms=int(payload.get("timeout_ms") or _DEFAULT_TIMEOUT_MS),
        )
    if tool == "click":
        token = payload.get("element_token")
        if not isinstance(token, str) or not token:
            return {"error": "missing element_token"}
        return runtime.click(token)
    return None
