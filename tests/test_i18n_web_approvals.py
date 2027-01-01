"""Multilingual unit tests for Web Task confirmations, browser grants, and Google Tasks delete cards."""

from __future__ import annotations

import json

import pytest

from gemini_web_core.infrastructure.task_confirmation import (
    one_time_browser_option,
    parse_confirmation_replies,
    select_auto_approve_option,
)
from gemini_web_core.services.web_task_approval_cards import (
    _DELETE_RULES_ENV,
    _delete_title,
    pending_web_task_card,
)


def _btn(label: str, prompt: str | None = None) -> list:
    return [label, [None, None, None, label if prompt is None else prompt]]


def _parse(card: list, *, chat_id: str = "c_i18n", response_id: str = "r_i18n", candidate_id: str = "rc_i18n") -> dict:
    return parse_confirmation_replies(card, chat_id=chat_id, response_id=response_id, candidate_id=candidate_id)


@pytest.mark.parametrize(
    ("locale", "allow_label", "deny_label"),
    [
        ("en", "Confirm", "Cancel"),
        ("zh-Hans", "确认", "取消"),
        ("zh-Hant", "確認", "取消"),
        ("ja", "承認", "キャンセル"),
        ("ko", "승인", "취소"),
        ("es", "Confirmar", "Cancelar"),
        ("fr", "Confirmer", "Annuler"),
        ("de", "Bestätigen", "Abbrechen"),
    ],
)
def test_multilingual_confirmation_cards_select_affirmative_not_deny(locale: str, allow_label: str, deny_label: str):
    card = [None] * 13
    card[1] = f"Action ({locale})"
    card[2] = "Proceed with action?"
    card[6] = [_btn(allow_label)]
    card[8] = [_btn(deny_label)]
    turn = _parse(card)
    chosen = select_auto_approve_option(turn)
    assert chosen is not None
    assert chosen["prompt"] == allow_label
    assert chosen["input_option_id"] == turn["input_options"][0]["input_option_id"]


@pytest.mark.parametrize(
    ("locale", "deny_labels"),
    [
        ("en", ("Deny", "Skip")),
        ("zh-Hans", ("不允许", "跳过")),
        ("zh-Hant", ("不允許", "跳過")),
        ("ja", ("許可しない", "スキップ")),
        ("ko", ("허용 안 함", "건너뛰기")),
        ("es", ("No permitir", "Omitir")),
        ("fr", ("Ne pas autoriser", "Ignorer")),
        ("de", ("Nicht zulassen", "Überspringen")),
    ],
)
def test_multilingual_deny_and_skip_only_cards_never_auto_approve(locale: str, deny_labels: tuple[str, str]):
    card = [None] * 13
    card[1] = f"DenyOnly ({locale})"
    card[7] = [_btn(deny_labels[0])]
    card[8] = [_btn(deny_labels[1])]
    assert select_auto_approve_option(_parse(card)) is None


@pytest.mark.parametrize(
    ("locale", "conv_label", "once_label", "deny_label"),
    [
        ("en", "Allow in this conversation", "Allow once", "Don't allow"),
        ("zh-Hans", "在此对话中允许", "允许一次", "不允许"),
        ("zh-Hant", "在此對話中允許", "允許一次", "不允許"),
        ("ja", "この会話で許可", "1回のみ許可", "許可しない"),
        ("ko", "이 대화에서 허용", "한 번만 허용", "허용 안 함"),
        ("es", "Permitir en esta conversación", "Permitir una vez", "No permitir"),
        ("fr", "Autoriser dans cette conversation", "Autoriser une fois", "Ne pas autoriser"),
        ("de", "In dieser Unterhaltung zulassen", "Einmal zulassen", "Nicht zulassen"),
    ],
)
def test_multilingual_conversation_grant_triplets(
    monkeypatch: pytest.MonkeyPatch, locale: str, conv_label: str, once_label: str, deny_label: str
):
    card = [None] * 13
    card[1] = f"MCP Tool ({locale})"
    card[6] = [_btn(conv_label)]
    card[7] = [_btn(once_label)]
    card[8] = [_btn(deny_label)]
    turn = _parse(card)

    monkeypatch.delenv("GEMINI_TASK_PREFER_CONVERSATION_ALLOW", raising=False)
    once_choice = select_auto_approve_option(turn)
    assert once_choice is not None and once_choice["prompt"] == once_label

    monkeypatch.setenv("GEMINI_TASK_PREFER_CONVERSATION_ALLOW", "true")
    conv_choice = select_auto_approve_option(turn)
    assert conv_choice == {
        "input_option_id": turn["input_options"][0]["input_option_id"],
        "prompt": conv_label,
    }


@pytest.mark.parametrize(
    ("locale", "title", "always_label", "once_label", "allow_label", "deny_label"),
    [
        ("en", "Browser permission", "Always allow", "Allow once", "Allow", "Do not allow"),
        ("zh-Hans", "浏览器权限", "始终允许", "允许一次", "允许", "不允许"),
        ("zh-Hant", "瀏覽器權限", "一律允許", "允許一次", "允許", "不允許"),
        ("ja", "ブラウザの権限", "常に許可", "1回のみ許可", "許可", "許可しない"),
        ("ko", "브라우저 권한", "항상 허용", "한 번만 허용", "허용", "허용 안 함"),
        ("es", "Permiso del navegador", "Permitir siempre", "Permitir una vez", "Permitir", "No permitir"),
        (
            "fr",
            "Autorisation du navigateur",
            "Toujours autoriser",
            "Autoriser une fois",
            "Autoriser",
            "Ne pas autoriser",
        ),
        ("de", "Browser-Berechtigung", "Immer zulassen", "Einmal zulassen", "Zulassen", "Nicht zulassen"),
        ("pt", "Permissão do navegador", "Permitir sempre", "Permitir uma vez", "Permitir", "Não permitir"),
        ("ru", "Разрешение браузера", "Всегда разрешать", "Разрешить один раз", "Разрешить", "Запретить"),
    ],
)
def test_multilingual_browser_permission_cards(
    locale: str, title: str, always_label: str, once_label: str, allow_label: str, deny_label: str
):
    # 3-button browser card (always / once / deny in slots 6/7/8)
    card3 = [None] * 13
    card3[1] = title
    card3[6] = [_btn(always_label)]
    card3[7] = [_btn(once_label)]
    card3[8] = [_btn(deny_label)]
    turn3 = _parse(card3)
    assert turn3["input_card"].get("browser_permission_card") is True
    assert one_time_browser_option(turn3)["prompt"] == always_label
    assert select_auto_approve_option(turn3)["prompt"] == always_label

    # 2-button browser card (allow / deny in slots 6/8)
    card2 = [None] * 13
    card2[1] = title
    card2[6] = [_btn(allow_label)]
    card2[8] = [_btn(deny_label)]
    turn2 = _parse(card2)
    assert turn2["input_card"].get("browser_permission_card") is True
    assert one_time_browser_option(turn2)["prompt"] == allow_label

    # Choice-bound remote vm browser card (requires_option_id=True, slots 7/8)
    details = [[None, None, f"Public fixture ({locale})"]]
    override = [title, "Browse", None, None, details, None, [_btn(allow_label)], [_btn(deny_label)]]
    card_vm = [
        None,
        title,
        "Browse",
        None,
        None,
        None,
        None,
        [_btn(allow_label)],
        [_btn(deny_label)],
        1,
        None,
        details,
        None,
        [["vm", "Remote browser", "Cloud", override, None, "cloud"]],
    ]
    turn_vm = _parse(card_vm)
    assert turn_vm["input_card"].get("browser_permission_card") is True
    assert turn_vm["input_card"].get("requires_option_id") is True
    assert one_time_browser_option(turn_vm)["prompt"] == allow_label


def _make_google_tasks_delete_turn(
    *,
    service: str = "Google Tasks",
    prompt_body: str,
    allow_label: str,
    deny_label: str,
    title: str,
    first_line: str,
    allow_slot: int = 6,
    allow_prompt: str | None = None,
    bold_title: bool = True,
    chat_id: str = "c_gtask123",
) -> tuple[list, list, dict]:
    native = [None] * 13
    native[1] = service
    native[2] = prompt_body
    native[allow_slot] = [_btn(allow_label, allow_prompt)]
    native[8] = [_btn(deny_label)]
    native[11] = [[None, None, f"**{title}**" if bold_title else title, True]]
    details = [None] * 35
    details[34] = [[[None], {"154": native}]]
    candidate = [None] * 13
    candidate[0] = "rc_gtask"
    candidate[1] = [f"{first_line}\nDetails follow."]
    candidate[8] = [2]
    candidate[12] = details
    payload = {
        "chat_id": chat_id,
        "response_id": "r_gtask",
        "candidate": candidate,
        "upstream_status": 5,
        "latest_verified": True,
    }
    return native, candidate, payload


@pytest.mark.parametrize(
    ("locale", "prompt_body", "allow_label", "deny_label", "title", "first_line"),
    [
        (
            "en",
            "Allow Gemini to **Delete tasks**?",
            "Allow",
            "Don't allow",
            "Buy milk",
            'Are you sure you want to delete "Buy milk"?',
        ),
        ("zh-Hans", "要允许 Gemini **删除任务**吗？", "允许", "不允许", "买牛奶", "确定要删除“买牛奶”吗？"),
        ("zh-Hant", "要允許 Gemini **刪除工作**嗎？", "允許", "不允許", "買牛奶", "確定要刪除「買牛奶」嗎？"),
        (
            "ja",
            "Gemini に **タスクを削除** を許可しますか？",
            "許可",
            "許可しない",
            "牛乳を買う",
            "「牛乳を買う」を削除してもよろしいですか？",
        ),
        (
            "ko",
            "Gemini에서 **작업 삭제**을(를) 허용하시겠습니까?",
            "허용",
            "허용 안 함",
            "우유 사기",
            '"우유 사기"을(를) 삭제하시겠습니까?',
        ),
        (
            "es",
            "¿Permitir a Gemini **eliminar tareas**?",
            "Permitir",
            "No permitir",
            "Comprar leche",
            '¿Seguro que quieres eliminar "Comprar leche"?',
        ),
        (
            "fr",
            "Autoriser Gemini à **supprimer des tâches** ?",
            "Autoriser",
            "Ne pas autoriser",
            "Acheter du lait",
            "Voulez-vous vraiment supprimer « Acheter du lait » ?",
        ),
        (
            "de",
            "Gemini erlauben, **Aufgaben löschen**?",
            "Zulassen",
            "Nicht zulassen",
            "Milch kaufen",
            "Möchten Sie „Milch kaufen“ wirklich löschen?",
        ),
    ],
)
def test_multilingual_google_tasks_delete_cards(
    monkeypatch: pytest.MonkeyPatch,
    locale: str,
    prompt_body: str,
    allow_label: str,
    deny_label: str,
    title: str,
    first_line: str,
):
    chat_id = f"c_del_{locale.replace('-', '_')}"
    native, candidate, payload = _make_google_tasks_delete_turn(
        prompt_body=prompt_body,
        allow_label=allow_label,
        deny_label=deny_label,
        title=title,
        first_line=first_line,
        chat_id=chat_id,
    )
    confirmation = _parse(native, chat_id=chat_id, response_id="r_gtask", candidate_id="rc_gtask")
    assert _delete_title(native, candidate, confirmation) == title

    monkeypatch.setenv("GEMINI_TASK_WEB_APPROVALS", "false")
    monkeypatch.setenv(_DELETE_RULES_ENV, json.dumps([{"task_id": chat_id, "title": title}]))
    pending = pending_web_task_card(payload)
    assert pending is not None
    assert pending.summary.kind == "google_tasks_delete"
    assert pending.summary.state == "browser_approval_configured"
    assert pending.delete_title == title


@pytest.mark.parametrize(
    ("reason", "overrides"),
    [
        ("wrong_service", {"service": "Other Service"}),
        ("non_delete_intent", {"prompt_body": "Allow Gemini to **Create tasks**?"}),
        ("wrong_action_path", {"allow_slot": 7}),
        ("swapped_labels", {"allow_label": "Don't allow", "deny_label": "Allow"}),
        ("mismatched_prompt", {"allow_prompt": "different-prompt"}),
        ("unbolded_title", {"bold_title": False}),
        ("title_missing_from_first_line", {"first_line": 'Delete "Completely Different Task"?'}),
    ],
)
def test_google_tasks_delete_title_fails_closed(reason: str, overrides: dict):
    kwargs = {
        "prompt_body": "Allow Gemini to **Delete tasks**?",
        "allow_label": "Allow",
        "deny_label": "Don't allow",
        "title": "Buy milk",
        "first_line": 'Are you sure you want to delete "Buy milk"?',
    }
    kwargs.update(overrides)
    native, candidate, _ = _make_google_tasks_delete_turn(**kwargs)
    confirmation = _parse(native, chat_id="c_gtask123", response_id="r_gtask", candidate_id="rc_gtask")
    assert _delete_title(native, candidate, confirmation) is None, f"expected fail-closed for {reason}"
