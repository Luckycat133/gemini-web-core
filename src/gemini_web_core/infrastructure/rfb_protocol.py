"""RFB 3.8 protocol constants, keysym parsing, and 2D coverage geometry helpers."""

from __future__ import annotations

from typing import Final

# ---- RFB protocol constants ----

_RFB_VERSION: Final[bytes] = b"RFB 003.008\n"
_RFB_VERSION_PREFIX: Final[bytes] = b"RFB "
_SECURITY_NONE: Final[int] = 1
_SECURITY_RESULT_OK: Final[int] = 0

_ENCODING_RAW: Final[int] = 0
_ENCODING_DESKTOP_SIZE: Final[int] = -223
_ENCODING_LAST_RECT: Final[int] = -224

_MSG_SERVER_FB_UPDATE: Final[int] = 0
_MSG_SERVER_BELL: Final[int] = 2
_MSG_SERVER_CUT_TEXT: Final[int] = 3

_CLIENT_SET_PIXEL_FORMAT: Final[int] = 0
_CLIENT_SET_ENCODINGS: Final[int] = 2
_CLIENT_FB_UPDATE_REQUEST: Final[int] = 3
_CLIENT_KEY_EVENT: Final[int] = 4
_CLIENT_POINTER_EVENT: Final[int] = 5

# X11 keysyms
_XK_RETURN: Final[int] = 0xFF0D
_XK_TAB: Final[int] = 0xFF09
_XK_ESCAPE: Final[int] = 0xFF1B
_XK_BACKSPACE: Final[int] = 0xFF08
_XK_DELETE: Final[int] = 0xFFFF
_XK_LEFT: Final[int] = 0xFF51
_XK_RIGHT: Final[int] = 0xFF53
_XK_UP: Final[int] = 0xFF52
_XK_DOWN: Final[int] = 0xFF54
_XK_HOME: Final[int] = 0xFF50
_XK_END: Final[int] = 0xFF57
_XK_PAGE_UP: Final[int] = 0xFF55
_XK_PAGE_DOWN: Final[int] = 0xFF56
_XK_SPACE: Final[int] = 0x0020
_XK_CTRL_L: Final[int] = 0xFFE3
_XK_ALT_L: Final[int] = 0xFFE9

_KEY_SYMS: Final[dict[str, int]] = {
    "Enter": _XK_RETURN,
    "Tab": _XK_TAB,
    "Escape": _XK_ESCAPE,
    "Backspace": _XK_BACKSPACE,
    "Delete": _XK_DELETE,
    "ArrowLeft": _XK_LEFT,
    "ArrowRight": _XK_RIGHT,
    "ArrowUp": _XK_UP,
    "ArrowDown": _XK_DOWN,
    "Home": _XK_HOME,
    "End": _XK_END,
    "PageUp": _XK_PAGE_UP,
    "PageDown": _XK_PAGE_DOWN,
    "Space": _XK_SPACE,
}

_MODIFIER_KEY_SYMS: Final[dict[str, int]] = {
    "Ctrl": _XK_CTRL_L,
    "Alt": _XK_ALT_L,
}

_BUTTON_MASKS: Final[dict[str, int]] = {
    "left": 0x01,
    "middle": 0x02,
    "right": 0x04,
}

# Standard vertical wheel buttons 4 and 5.
_SCROLL_UP_MASK: Final[int] = 0x08
_SCROLL_DOWN_MASK: Final[int] = 0x10

# Limits
_MAX_TEXT_CHARS: Final[int] = 2048
_MAX_SCROLL_STEPS: Final[int] = 10
_MAX_FRAMEBUFFER_DIM: Final[int] = 4096
_MAX_TOTAL_PIXELS: Final[int] = 16777216
_MAX_SERVER_NAME: Final[int] = 65536
_MAX_SERVER_MESSAGES: Final[int] = 128
_MAX_RECTANGLES: Final[int] = 4096
_MAX_IMAGE_BYTES: Final[int] = 64 * 1024 * 1024  # 64 MiB
_MAX_PNG_BYTES: Final[int] = 20 * 1024 * 1024  # 20 MiB
_MAX_CAPTURE_BYTES: Final[int] = 128 * 1024 * 1024
_MAX_COVERAGE_REGIONS: Final[int] = 8192
_SCREENSHOT_TIMEOUT: Final[float] = 30.0


class RFBError(Exception):
    """Raised on RFB protocol or usage errors."""


def parse_key_events(key: str) -> list[tuple[int, bool]]:
    """Parse a key string into ``(keysym, down)`` events."""
    if not isinstance(key, str) or not key:
        raise RFBError("key must be a non-empty string")

    if "+" in key:
        parts = key.split("+")
        if len(parts) < 2:
            raise RFBError(f"invalid key combo: {key!r}")
        mod_names = parts[:-1]
        key_name = parts[-1]

        events: list[tuple[int, bool]] = []
        for mod_name in mod_names:
            if mod_name not in _MODIFIER_KEY_SYMS:
                raise RFBError(f"unknown modifier: {mod_name!r}")
            events.append((_MODIFIER_KEY_SYMS[mod_name], True))

        if key_name in _KEY_SYMS:
            ks = _KEY_SYMS[key_name]
            events.append((ks, True))
            events.append((ks, False))
        elif key_name in ("Left", "Right"):
            ks = _XK_LEFT if key_name == "Left" else _XK_RIGHT
            events.append((ks, True))
            events.append((ks, False))
        else:
            if len(key_name) != 1:
                raise RFBError(f"unknown key in combo: {key_name!r}")
            cp = ord(key_name)
            ks = cp if cp < 0x100 else 0x01000000 | cp
            events.append((ks, True))
            events.append((ks, False))

        for mod_name in reversed(mod_names):
            events.append((_MODIFIER_KEY_SYMS[mod_name], False))
        return events

    if key in _KEY_SYMS:
        ks = _KEY_SYMS[key]
        return [(ks, True), (ks, False)]

    if len(key) == 1:
        cp = ord(key)
        ks = cp if cp < 0x100 else 0x01000000 | cp
        return [(ks, True), (ks, False)]

    raise RFBError(f"unknown key: {key!r}")


def _subtract_rect(
    uncovered: list[tuple[int, int, int, int]],
    rect: tuple[int, int, int, int],
) -> list[tuple[int, int, int, int]]:
    """Return ``uncovered`` minus ``rect`` (2D rectangle subtraction)."""
    rx, ry, rw, rh = rect
    rex = rx + rw
    rey = ry + rh
    result: list[tuple[int, int, int, int]] = []
    for ux, uy, uw, uh in uncovered:
        uex = ux + uw
        uey = uy + uh
        if rx >= uex or rex <= ux or ry >= uey or rey <= uy:
            result.append((ux, uy, uw, uh))
            continue
        if rx > ux:
            result.append((ux, uy, rx - ux, uh))
        if rex < uex:
            result.append((rex, uy, uex - rex, uh))
        mid_x = max(ux, rx)
        mid_w = min(uex, rex) - mid_x
        if ry > uy:
            result.append((mid_x, uy, mid_w, ry - uy))
        if rey < uey:
            result.append((mid_x, rey, mid_w, uey - rey))
    return result
