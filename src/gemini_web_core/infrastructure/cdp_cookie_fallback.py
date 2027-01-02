"""Optional Chrome 146+ CDP cookie fallback via DevToolsActivePort or explicit browser URL.

Extracts HttpOnly Gemini cookies via CDP Network.getCookies with zero macOS Keychain/TCC access.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import ipaddress
import json
import logging
import os
from pathlib import Path
import socket
import ssl
import stat
import struct
import sys
from typing import Any
import urllib.parse

logger = logging.getLogger(__name__)

_GEMINI_COOKIE_URLS: tuple[str, ...] = (
    "https://gemini.google.com",
    "https://accounts.google.com",
    "https://www.google.com",
)
_CDP_COOKIE_NAMES: frozenset[str] = frozenset(
    {
        "__Secure-1PSID",
        "__Secure-1PSIDTS",
        "__Secure-1PSIDCC",
        "__Secure-1PAPISID",
        "__Secure-3PSID",
        "__Secure-3PSIDTS",
        "__Secure-3PSIDCC",
        "__Secure-3PAPISID",
        "SAPISID",
        "APISID",
        "SID",
        "SIDCC",
        "HSID",
        "SSID",
        "NID",
        "AEC",
        "__Secure-BUCKET",
    }
)


def chrome_user_data_dir() -> Path | None:
    """Default Google Chrome user data directory on macOS, Linux, or Windows."""
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA")
        return Path(local) / "Google" / "Chrome" / "User Data" if local else None
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
    config_home = os.environ.get("CHROME_CONFIG_HOME") or os.environ.get("XDG_CONFIG_HOME")
    return Path(config_home or Path.home() / ".config") / "google-chrome"


def _read_regular_text(path: Path, *, max_bytes: int = 16384) -> str | None:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, os.O_RDONLY | nofollow)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        remaining = max_bytes
        while remaining > 0:
            chunk = os.read(fd, min(4096, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def find_devtools_active_port(
    user_data_dir: Path | None = None,
    *,
    timeout: float = 1.0,
) -> tuple[int, str] | None:
    """Locate Chrome 146+ DevToolsActivePort and verify TCP liveness on 127.0.0.1."""
    data_dir = user_data_dir if user_data_dir is not None else chrome_user_data_dir()
    if data_dir is None:
        return None
    raw = _read_regular_text(data_dir / "DevToolsActivePort")
    if not raw:
        return None
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        port = int(lines[0])
    except ValueError:
        return None
    if not (0 < port < 65536):
        return None
    ws_path = lines[1] if len(lines) > 1 and lines[1].startswith("/") else "/devtools/browser"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            pass
    except OSError:
        return None
    return port, ws_path


def resolve_cdp_http_url(explicit_url: str | None = None) -> str | None:
    """Normalize a Chrome DevTools HTTP URL, resolving container hostnames to IPv4."""
    raw = (explicit_url if explicit_url is not None else os.environ.get("GEMINI_CHROME_CDP_URL", "")).strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None
    url = raw if "://" in raw else f"http://{raw}"
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    host = parts.hostname
    if parts.scheme == "http" and host not in {"localhost", "127.0.0.1", "::1"}:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            try:
                host = socket.gethostbyname(host)
            except OSError:
                return None
    netloc = f"[{host}]" if ":" in host else host
    if parts.port is not None:
        if parts.port <= 0:
            return None
        netloc = f"{netloc}:{parts.port}"
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))


def _discover_ws_url_from_http(cdp_http_url: str, *, timeout: float) -> str | None:
    parts = urllib.parse.urlsplit(cdp_http_url)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(host, port, timeout=timeout)
    try:
        conn.request("GET", "/json/version", headers={"Host": f"{host}:{port}"})
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        payload = json.loads(resp.read(65536).decode("utf-8", errors="replace"))
        ws_url = payload.get("webSocketDebuggerUrl") if isinstance(payload, dict) else None
        return ws_url if isinstance(ws_url, str) and ws_url.startswith(("ws://", "wss://")) else None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def _ws_send_frame(sock: socket.socket, text: str) -> None:
    data = text.encode("utf-8")
    mask_key = os.urandom(4)
    header = bytearray([0x81])
    length = len(data)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
    sock.sendall(bytes(header) + masked)


def _recv_exact(sock: socket.socket, size: int, buf: bytearray) -> bytes:
    while len(buf) < size:
        chunk = sock.recv(max(4096, size - len(buf)))
        if not chunk:
            raise EOFError("CDP WebSocket closed unexpectedly")
        buf.extend(chunk)
    out = bytes(buf[:size])
    del buf[:size]
    return out


def _ws_send_pong(sock: socket.socket, payload: bytes) -> None:
    mask_key = os.urandom(4)
    header = bytearray([0x8A])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    else:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _ws_recv_text(sock: socket.socket, buf: bytearray, *, max_bytes: int = 2 * 1024 * 1024) -> str:
    chunks: list[bytes] = []
    total = 0
    in_message = False
    while True:
        b1, b2 = _recv_exact(sock, 2, buf)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _recv_exact(sock, 2, buf))[0]
        elif length == 127:
            length = struct.unpack("!Q", _recv_exact(sock, 8, buf))[0]
        if length > max_bytes or total + length > max_bytes:
            raise ValueError("CDP WebSocket frame exceeds size bound")
        mask_key = _recv_exact(sock, 4, buf) if masked else b""
        payload = _recv_exact(sock, length, buf)
        if masked:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        if opcode == 0x8:
            raise EOFError("CDP WebSocket closed")
        if opcode == 0x9:
            _ws_send_pong(sock, payload[:125])
            continue
        if opcode == 0xA:
            continue
        if opcode == 0x1:
            chunks = [payload]
            total = len(payload)
            in_message = True
            if fin:
                return payload.decode("utf-8", errors="replace")
        elif opcode == 0x0 and in_message:
            chunks.append(payload)
            total += len(payload)
            if fin:
                return b"".join(chunks).decode("utf-8", errors="replace")


def _cdp_get_cookies_over_ws(ws_url: str, *, timeout: float) -> list[dict[str, Any]]:
    parts = urllib.parse.urlsplit(ws_url)
    is_tls = parts.scheme == "wss"
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if is_tls else 9222)
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
    expected_accept = base64.b64encode(
        hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
    ).decode("ascii")
    with socket.create_connection((host, port), timeout=timeout) as raw_sock:
        raw_sock.settimeout(timeout)
        sock: socket.socket = (
            ssl.create_default_context().wrap_socket(raw_sock, server_hostname=host) if is_tls else raw_sock
        )
        try:
            req = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                "Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(req.encode("ascii"))
            header_buf = b""
            while b"\r\n\r\n" not in header_buf and len(header_buf) < 16384:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                header_buf += chunk
            if not header_buf or b"\r\n\r\n" not in header_buf:
                return []
            header_part, _, trailing = header_buf.partition(b"\r\n\r\n")
            header_lines = header_part.splitlines()
            if not header_lines or b"101" not in header_lines[0] or expected_accept.encode("ascii") not in header_part:
                return []
            recv_buf = bytearray(trailing)
            for req_id, method, params in (
                (1, "Network.getCookies", {"urls": list(_GEMINI_COOKIE_URLS)}),
                (2, "Storage.getCookies", {}),
            ):
                _ws_send_frame(sock, json.dumps({"id": req_id, "method": method, "params": params}))
                for _ in range(16):
                    msg = json.loads(_ws_recv_text(sock, recv_buf))
                    if msg.get("id") != req_id:
                        continue
                    result = msg.get("result")
                    if isinstance(result, dict) and isinstance(result.get("cookies"), list):
                        return [c for c in result["cookies"] if isinstance(c, dict)]
                    break
        finally:
            if sock is not raw_sock:
                sock.close()
    return []


def fetch_gemini_cookies_via_cdp(
    *,
    cdp_url: str | None = None,
    user_data_dir: Path | None = None,
    timeout: float = 5.0,
) -> dict[str, str] | None:
    """Read Gemini HttpOnly cookies from a running Chrome via CDP without touching Keychain/TCC."""
    ws_url: str | None = None
    resolved_http = resolve_cdp_http_url(cdp_url)
    if resolved_http:
        ws_url = _discover_ws_url_from_http(resolved_http, timeout=timeout)
    else:
        active = find_devtools_active_port(user_data_dir=user_data_dir, timeout=min(1.5, timeout))
        if active is not None:
            port, ws_path = active
            ws_url = f"ws://127.0.0.1:{port}{ws_path}"
    if not ws_url:
        return None
    try:
        raw_cookies = _cdp_get_cookies_over_ws(ws_url, timeout=timeout)
    except (OSError, ValueError, EOFError) as exc:
        logger.debug("CDP cookie fallback failed error_type=%s", type(exc).__name__)
        return None
    extracted: dict[str, str] = {}
    for entry in raw_cookies:
        domain = str(entry.get("domain") or "").lstrip(".").lower()
        name = entry.get("name")
        value = entry.get("value")
        if (
            (domain == "google.com" or domain.endswith(".google.com"))
            and isinstance(name, str)
            and isinstance(value, str)
            and value
            and (name in _CDP_COOKIE_NAMES or name.startswith("__Secure-1P") or name.startswith("__Secure-3P"))
        ):
            extracted[name] = value
    if not extracted.get("__Secure-1PSID"):
        return None
    return extracted


__all__ = [
    "chrome_user_data_dir",
    "fetch_gemini_cookies_via_cdp",
    "find_devtools_active_port",
    "resolve_cdp_http_url",
]
