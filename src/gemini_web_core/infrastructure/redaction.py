"""Multi-encoding secret, cookie, token, and private-path redaction helpers.

Modeled on reverse-api-engineer privacy/vault.py + masking.py.
"""

from __future__ import annotations

import base64
from collections.abc import Iterable, Mapping
from functools import lru_cache
import html
import json
import re
from typing import Any
from urllib.parse import quote, quote_plus

REDACTED = "<redacted>"
REDACTED_HOME = "<HOME>"

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.MULTILINE,
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bAuthorization\s*[:=]\s*[\"']?(?:Bearer|Basic|SAPISIDHASH|SAPISID1PHASH|SAPISID3PHASH)\s+)([^\"'\r\n,;]+)",
)
_SAPISIDHASH_RE = re.compile(r"\b(SAPISID(?:1P|3P)?HASH\s+)([0-9]+_[0-9a-fA-F]{16,})")
_BEARER_TOKEN_RE = re.compile(r"(?i)\b(Bearer\s+)([A-Za-z0-9._~+/=%-]{12,})")
_COOKIE_HEADER_RE = re.compile(r"(?im)(^\s*(?:Set-)?Cookie\s*:\s*)([^\r\n]+)")
_COOKIE_PAIR_RE = re.compile(r"([A-Za-z0-9_.-]+)=([^;\r\n]*)")
_GEMINI_COOKIE_KV_RE = re.compile(
    r"((?:__Secure-(?:1|3)P(?:SID|SIDTS|SIDCC|APISID)|SAPISID|SIDCC|SNlM0e|FdrFJe|PI9WOb)"
    r"(?:\s*=\s*|[\"']\s*:\s*[\"']))([^\"'\s;,&\r\n}]+)"
)
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:key|token|at|auth|access_token|api_key|apikey|session|cookie|secret|password|sig)=)([^&#\s\"']+)"
)
_JSON_SECRET_FIELD_RE = re.compile(
    r'(?i)("(?:access_token|refresh_token|id_token|api_key|apikey|authorization|cookie|set-cookie|psid|psidts|psidcc|sapisid|snlm0e|secret|password|token|at)"\s*:\s*")([^"\\]*(?:\\.[^"\\]*)*)(")'
)
_HOME_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_.-])/(?:Users|home)/[A-Za-z0-9._-]+(?=/|$)|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+(?=\\|$))"
)
_SECRET_MAPPING_KEYS: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-server-token",
        "x-goog-api-key",
        "access_token",
        "refresh_token",
        "id_token",
        "api_key",
        "apikey",
        "secret",
        "password",
        "passwd",
        "token",
        "psid",
        "psidts",
        "psidcc",
        "sapisid",
        "snlm0e",
        "__secure-1psid",
        "__secure-1psidts",
        "__secure-1psidcc",
        "__secure-1papisid",
        "__secure-3psid",
        "__secure-3psidts",
        "__secure-3psidcc",
        "__secure-3papisid",
        "sidcc",
        "at",
    }
)


@lru_cache(maxsize=256)
def _expand_secret_variants(secret: str) -> tuple[str, ...]:
    """Expand a known secret across raw, URL, JSON, HTML, and 3 Base64 alignment frames."""
    if not secret or len(secret) < 6:
        return ()
    variants: set[str] = {secret}
    for encoded in (
        quote(secret, safe=""),
        quote_plus(secret),
        json.dumps(secret)[1:-1],
        json.dumps(json.dumps(secret)[1:-1])[1:-1],
        html.escape(secret, quote=True),
    ):
        if len(encoded) >= 6:
            variants.add(encoded)
    raw_bytes = secret.encode("utf-8", errors="ignore")
    if len(raw_bytes) >= 6:
        for pad in (b"", b"a", b"aa"):
            padded = pad + raw_bytes
            b64 = base64.b64encode(padded).decode("ascii").rstrip("=")
            # Drop leading chars mixed with `pad` and trailing partial 3-byte group mixed with suffix bytes.
            start = (0, 2, 3)[len(pad)]
            trailing = len(padded) % 3
            end = len(b64) - (0, 2, 3)[trailing]
            piece = b64[start:end] if end - start >= 8 else ""
            if piece:
                variants.add(piece)
        full_b64 = base64.b64encode(raw_bytes).decode("ascii").rstrip("=")
        if len(full_b64) >= 8:
            variants.add(full_b64)
    return tuple(sorted(variants, key=len, reverse=True))


def _scrub_cookie_header_value(raw_value: str) -> str:
    """Keep cookie names visible while scrubbing every cookie value."""
    parts = raw_value.split(";")
    cleaned: list[str] = []
    for idx, part in enumerate(parts):
        stripped = part.strip()
        if idx > 0 and stripped.lower() in {"httponly", "secure"}:
            cleaned.append(part)
            continue
        match = _COOKIE_PAIR_RE.match(stripped)
        if match:
            name = match.group(1)
            if idx > 0 and name.lower() in {"path", "domain", "expires", "max-age", "samesite", "priority"}:
                cleaned.append(part)
            else:
                lead = part[: len(part) - len(part.lstrip())]
                cleaned.append(f"{lead}{name}={REDACTED}")
        else:
            cleaned.append(part)
    return ";".join(cleaned)


def redact_text(text: str, known_secrets: Iterable[str] = ()) -> str:
    """Scrub cookies, auth tokens, PEM blocks, query/JSON secrets, known values, and home paths."""
    if not text:
        return text
    out = text
    if known_secrets:
        for secret in known_secrets:
            if not isinstance(secret, str):
                continue
            for variant in _expand_secret_variants(secret):
                if variant in out:
                    out = out.replace(variant, REDACTED)
    has_colon = ":" in out
    has_eq = "=" in out
    has_pem = "-----BEGIN " in out
    has_sapisid = "SAPISID" in out
    has_home = "/Users/" in out or "/home/" in out or "\\Users\\" in out
    has_bearer = "bearer" in out.lower()
    if not (has_colon or has_eq or has_pem or has_sapisid or has_home or has_bearer):
        return out
    if has_pem:
        out = _PEM_RE.sub(REDACTED, out)
    if has_colon:
        out = _COOKIE_HEADER_RE.sub(lambda m: m.group(1) + _scrub_cookie_header_value(m.group(2)), out)
    if has_colon or has_eq:
        out = _AUTH_HEADER_RE.sub(rf"\1{REDACTED}", out)
        out = _GEMINI_COOKIE_KV_RE.sub(rf"\1{REDACTED}", out)
    if has_sapisid:
        out = _SAPISIDHASH_RE.sub(rf"\1{REDACTED}", out)
    if has_bearer:
        out = _BEARER_TOKEN_RE.sub(rf"\1{REDACTED}", out)
    if has_eq and ("?" in out or "&" in out):
        out = _QUERY_SECRET_RE.sub(rf"\1{REDACTED}", out)
    if has_colon and '"' in out:
        out = _JSON_SECRET_FIELD_RE.sub(rf"\1{REDACTED}\3", out)
    if has_home:
        out = _HOME_PATH_RE.sub(REDACTED_HOME, out)
    return out


def _redact_mapping_inner(data: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(data, str):
        return redact_text(data, secrets)
    if isinstance(data, dict):
        cleaned: dict[Any, Any] = {}
        for k, v in data.items():
            key_str = k.strip().lower() if isinstance(k, str) else str(k).strip().lower()
            if key_str in {"cookie", "set-cookie"} and isinstance(v, str):
                cleaned[k] = _scrub_cookie_header_value(v)
            elif key_str in _SECRET_MAPPING_KEYS:
                cleaned[k] = REDACTED
            else:
                cleaned[k] = _redact_mapping_inner(v, secrets)
        return cleaned
    if isinstance(data, Mapping):
        cleaned = {}
        for k, v in data.items():
            key_str = k.strip().lower() if isinstance(k, str) else str(k).strip().lower()
            if key_str in {"cookie", "set-cookie"} and isinstance(v, str):
                cleaned[k] = _scrub_cookie_header_value(v)
            elif key_str in _SECRET_MAPPING_KEYS:
                cleaned[k] = REDACTED
            else:
                cleaned[k] = _redact_mapping_inner(v, secrets)
        return cleaned
    if isinstance(data, list):
        return [_redact_mapping_inner(item, secrets) for item in data]
    if isinstance(data, tuple):
        return tuple(_redact_mapping_inner(item, secrets) for item in data)
    return data


def redact_mapping(data: Any, known_secrets: Iterable[str] = ()) -> Any:
    """Recursively redact sensitive keys and string values inside mappings and sequences."""
    secrets = tuple(s for s in known_secrets if isinstance(s, str) and s) if known_secrets else ()
    return _redact_mapping_inner(data, secrets)


__all__ = [
    "REDACTED",
    "REDACTED_HOME",
    "redact_mapping",
    "redact_text",
]
