"""Multilingual confirmation button and browser permission vocabularies."""

from __future__ import annotations

import re
from typing import Any

from gemini_auto_approver.approver import ALLOW_ONCE, CONVERSATION_ALLOW

try:
    from gemini_auto_approver.card_labels import (
        ALLOW as _GAA_ALLOW,
        ALLOW_ONCE as _GAA_ALLOW_ONCE,
        ALWAYS_ALLOW as _GAA_ALWAYS_ALLOW,
        CONVERSATION_ALLOW as _GAA_CONVERSATION_ALLOW,
        DENY_LABELS as _GAA_DENY_LABELS,
        EXTENDED_ALLOW as _GAA_EXTENDED_ALLOW,
        SKIP_LABELS as _GAA_SKIP_LABELS,
    )
except ImportError:
    _GAA_ALLOW = _GAA_ALLOW_ONCE = _GAA_ALWAYS_ALLOW = frozenset()
    _GAA_CONVERSATION_ALLOW = _GAA_DENY_LABELS = _GAA_EXTENDED_ALLOW = _GAA_SKIP_LABELS = frozenset()

_CONVERSATION_ALLOW = CONVERSATION_ALLOW | _GAA_CONVERSATION_ALLOW
_ALLOW_LABELS = _GAA_ALLOW | frozenset({"allow", "允许", "允許", "許可する"})
_ALLOW_ONCE_LABELS = (
    ALLOW_ONCE
    | _GAA_ALLOW_ONCE
    | frozenset(
        {
            "allow once",
            "允许一次",
            "允許一次",
            "1回だけ許可",
            "今回だけ許可",
            "한 번 허용",
            "permitir uma vez",
            "einmalig zulassen",
        }
    )
)
_BROWSER_PERMISSION_TITLES = frozenset(
    {
        "browser",
        "browser permission",
        "浏览器",
        "浏览器权限",
        "瀏覽器",
        "瀏覽器權限",
        "ブラウザ",
        "ブラウザの権限",
        "ブラウザ権限",
        "브라우저",
        "브라우저 권한",
        "navegador",
        "permiso del navegador",
        "permissão do navegador",
        "navigateur",
        "autorisation du navigateur",
        "browser-berechtigung",
        "browserberechtigung",
        "autorizzazione del browser",
        "браузер",
        "разрешение браузера",
    }
)
_BROWSER_ALLOW_ONCE = _ALLOW_LABELS | _ALLOW_ONCE_LABELS
_BROWSER_ALWAYS_ALLOW = _GAA_ALWAYS_ALLOW | frozenset(
    {
        "always allow",
        "始终允许",
        "一律允許",
        "總是允許",
        "常に許可する",
        "permitir sempre",
    }
)
_BROWSER_DENY = _GAA_DENY_LABELS | frozenset(
    {
        "deny",
        "do not allow",
        "don't allow",
        "不允许",
        "拒绝",
        "不允許",
        "拒絕",
        "허용하지 않음",
        "nicht erlauben",
        "не разрешать",
    }
)
_CARD_DENY_LABELS = (
    _BROWSER_DENY
    | _GAA_SKIP_LABELS
    | frozenset(
        {
            "cancel",
            "reject",
            "no",
            "decline",
            "skip",
            "stop",
            "取消",
            "否",
            "跳过",
            "跳過",
            "略过",
            "略過",
            "停止",
            "いいえ",
            "아니요",
            "non",
            "nein",
            "não",
            "нет",
        }
    )
)
_CARD_AFFIRM_PRIORITY = (
    _BROWSER_ALWAYS_ALLOW,
    _ALLOW_LABELS,
    _ALLOW_ONCE_LABELS,
    frozenset({"confirm", "确认", "確認", "确定", "確定"}),
    frozenset({"continue", "proceed", "继续", "繼續"}),
    frozenset({"approve", "批准", "同意", "accept"}),
    _GAA_EXTENDED_ALLOW
    | frozenset(
        {
            "yes",
            "ok",
            "run",
            "submit",
            "authorize",
            "grant",
            "delete",
            "send",
            "create",
            "update",
            "是",
            "执行",
            "授权",
            "提交",
            "はい",
            "예",
            "sí",
            "oui",
            "ja",
            "sim",
            "да",
        }
    ),
)

_ELICIT_URI_RE = re.compile(r"^(?:elicit:(?:remote:)?|action_card_content/)[A-Za-z0-9_.:-]{1,256}$")
_CLOSED_MANDATE_MARKERS = ("remyclosedmandatecard", "closed_mandate", "closedmandate")
_EECC_DENIED_MARKERS = ("workspacedeniedbyeecc", "workspace_denied_by_eecc")


def is_elicitation_card_uri(uri: Any) -> bool:
    """Recognize native Remy elicitation URIs (elicit:<id>, elicit:remote:<id>, action_card_content/<id>)."""
    return isinstance(uri, str) and bool(_ELICIT_URI_RE.fullmatch(uri.strip()))


def _iter_card_strings(node: Any, *, _depth: int = 0) -> list[str]:
    if _depth > 8:
        return []
    out: list[str] = []
    if isinstance(node, str):
        out.append(node)
    elif isinstance(node, list):
        for item in node:
            out.extend(_iter_card_strings(item, _depth=_depth + 1))
    elif isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str):
                out.append(k)
            out.extend(_iter_card_strings(v, _depth=_depth + 1))
    return out


def extract_elicitation_uris(candidate: list[Any]) -> list[str]:
    """Return deduplicated elicit:<id> / elicit:remote:<id> URIs found inside candidate action cards."""
    details = candidate[12] if len(candidate) > 12 else None
    cards = details[34] if isinstance(details, list) and len(details) > 34 else None
    if not isinstance(cards, list):
        return []
    seen: list[str] = []
    for text in _iter_card_strings(cards):
        stripped = text.strip()
        if is_elicitation_card_uri(stripped) and stripped not in seen:
            seen.append(stripped)
    return seen


def native_elicitation_rejection_reason(candidate: list[Any]) -> tuple[str, str] | None:
    """Return (reason_code, message) for explicitly non-approvable Remy cards."""
    details = candidate[12] if len(candidate) > 12 else None
    cards = details[34] if isinstance(details, list) and len(details) > 34 else None
    if not isinstance(cards, list):
        return None
    for text in _iter_card_strings(cards):
        lowered = text.strip().lower()
        if any(marker in lowered for marker in _CLOSED_MANDATE_MARKERS):
            return ("closed_mandate", "Approval mandate is closed (RemyClosedMandateCard) and cannot be approved.")
        if any(marker in lowered for marker in _EECC_DENIED_MARKERS):
            return (
                "workspace_denied_by_eecc",
                "Workspace EECC policy denied this approval (workspaceDeniedByEecc) and it cannot be approved.",
            )
    return None
