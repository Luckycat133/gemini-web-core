"""CI secret and private-path hygiene scanner (O_NOFOLLOW, bounded read)."""

from __future__ import annotations

import os
from pathlib import Path
import re

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCAN_ROOTS = (_REPO_ROOT / "src", _REPO_ROOT / "tests")
_MAX_SCAN_BYTES = 512 * 1024
_SKIP_DIRS = frozenset({"__pycache__", ".git", ".venv", ".mypy_cache", ".pytest_cache", ".ruff_cache", "node_modules"})
_TEXT_SUFFIXES = frozenset({".py", ".json", ".toml", ".yaml", ".yml", ".md", ".txt", ".cfg", ".ini", ".sh"})

_SYNTHETIC_USERS = frozenset({"alice", "bob", "demo", "example", "placeholder", "test", "user", "username", "yourname"})
_SYNTHETIC_MARKER_RE = re.compile(r"(?i)(?:test|fake|dummy|example|placeholder|sample|mock|redacted|secret_)")

_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])/(?:Users|home)/([A-Za-z0-9._-]+)(?=/|\b)")
_WIN_HOME_PATH_RE = re.compile(r"[A-Za-z]:\\Users\\([A-Za-z0-9._-]+)(?=\\|\b)")
_REAL_PSID_RE = re.compile(
    r"__Secure-(?:1|3)P(?:SID|SIDTS|SIDCC)\s*=\s*(g\.a000[A-Za-z0-9._-]{20,}|[A-Za-z0-9._-]{48,})"
)
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")
_PROVIDER_TOKEN_RE = re.compile(
    r"\b(?:ghp_[0-9A-Za-z]{36}|github_pat_[0-9A-Za-z_]{40,}|sk-ant-[0-9A-Za-z_-]{24,}|sk-proj-[0-9A-Za-z_-]{24,}|AKIA[0-9A-Z]{16})\b"
)
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----\s+[A-Za-z0-9+/=\s]{32,}-----END [A-Z0-9 ]*PRIVATE KEY-----"
)


def _read_bounded_nofollow(path: Path, *, max_bytes: int = _MAX_SCAN_BYTES) -> str | None:
    """Open file without following symlinks and read at most max_bytes."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(max_bytes)
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    return raw.decode("utf-8", errors="ignore")


def scan_text_for_leaks(text: str, *, rel_path: str, strict_home_paths: bool = False) -> list[str]:
    findings: list[str] = []
    for match in _HOME_PATH_RE.finditer(text):
        username = match.group(1).lower()
        if strict_home_paths or username not in _SYNTHETIC_USERS:
            findings.append(f"{rel_path}: private home path detected ({match.group(0)})")
    for match in _WIN_HOME_PATH_RE.finditer(text):
        username = match.group(1).lower()
        if strict_home_paths or username not in _SYNTHETIC_USERS:
            findings.append(f"{rel_path}: private Windows home path detected")
    for match in _REAL_PSID_RE.finditer(text):
        if not _SYNTHETIC_MARKER_RE.search(match.group(1)):
            findings.append(f"{rel_path}: raw Gemini cookie token detected")
    for match in _GOOGLE_API_KEY_RE.finditer(text):
        if not _SYNTHETIC_MARKER_RE.search(match.group(0)):
            findings.append(f"{rel_path}: Google API key detected")
    for match in _PROVIDER_TOKEN_RE.finditer(text):
        if not _SYNTHETIC_MARKER_RE.search(match.group(0)):
            findings.append(f"{rel_path}: provider secret token detected")
    if _PEM_BLOCK_RE.search(text):
        findings.append(f"{rel_path}: PEM private key block detected")
    return findings


def scan_directory_for_leaks(root: Path, *, strict_home_paths: bool = False) -> list[str]:
    findings: list[str] = []
    if not root.exists():
        return findings
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        base = Path(dirpath)
        for filename in filenames:
            path = base / filename
            if path.suffix.lower() not in _TEXT_SUFFIXES:
                continue
            content = _read_bounded_nofollow(path)
            if content is None:
                continue
            rel = str(path.relative_to(root.parent)) if root.parent in path.parents else str(path)
            findings.extend(scan_text_for_leaks(content, rel_path=rel, strict_home_paths=strict_home_paths))
    return findings


def test_repo_src_and_tests_have_no_leaked_secrets_or_private_home_paths() -> None:
    findings: list[str] = []
    for scan_root in _SCAN_ROOTS:
        findings.extend(scan_directory_for_leaks(scan_root, strict_home_paths=(scan_root.name == "src")))
    assert findings == [], "Secret/path hygiene violations:\n" + "\n".join(findings)


def test_secret_scanner_detects_leaks_and_ignores_symlinks(tmp_path: Path) -> None:
    fake_home = "/" + "Users/" + "realperson/dev"
    leaked_home = scan_text_for_leaks(f"path = '{fake_home}'", rel_path="a.py", strict_home_paths=False)
    assert leaked_home
    leaked_cookie = scan_text_for_leaks(
        "__Secure-1PSID=g.a000" + ("AbCdEfGh1234567890" * 2),
        rel_path="b.py",
    )
    assert leaked_cookie
    leaked_pem = scan_text_for_leaks(
        "-----BEGIN PRIVATE KEY-----\n"
        + ("MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj" * 2)
        + "\n-----END PRIVATE KEY-----",
        rel_path="c.py",
    )
    assert leaked_pem
    leaked_api_key = scan_text_for_leaks(
        "key = 'AIza" + ("B1c2D3e4F5g6H7i8J9k0L1m2N3o4P5q6R7s"[:35]) + "'", rel_path="d.py"
    )
    assert leaked_api_key

    # Symlink refusal via O_NOFOLLOW (target lives outside scan_dir).
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "secret.txt"
    target.write_text(fake_home, encoding="utf-8")
    scan_dir = tmp_path / "scan"
    scan_dir.mkdir()
    link = scan_dir / "linked.py"
    link.symlink_to(target)
    assert _read_bounded_nofollow(link) is None
    assert scan_directory_for_leaks(scan_dir) == []

    # Clean synthetic fixtures in tests do not trigger false positives.
    demo_home = "/" + "Users/" + "demo/project"
    assert scan_text_for_leaks(f"path = '{demo_home}'", rel_path="tests/t.py", strict_home_paths=False) == []
    assert scan_text_for_leaks(f"path = '{demo_home}'", rel_path="src/m.py", strict_home_paths=True)
    with pytest.raises(AssertionError):
        assert not leaked_cookie
