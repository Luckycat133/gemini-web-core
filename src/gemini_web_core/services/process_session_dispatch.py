"""Attachment upload, account-scope guards, and dispatch helpers for processSession."""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Any

from gemini_webapi.utils.upload_file import upload_file as _sdk_upload_file

from ..infrastructure.rpc_contracts import process_session_file_attachment
from .process_session_protocol import (
    ProcessSessionAttachmentError,
    ProcessSessionAttachmentScopeChanged,
    ProcessSessionFile,
)

logger = logging.getLogger(__name__)


def supports_process_session_files(client: Any) -> bool:
    return bool(client is not None and getattr(client, "cookies", None))


def _expected_psid_hash() -> str | None:
    psid = (os.environ.get("GEMINI_PSID") or "").strip()
    if not psid:
        return None
    return hashlib.sha256(psid.encode("utf-8")).hexdigest()


def _client_psid_hash(client: Any) -> str | None:
    cookies = getattr(client, "cookies", None)
    if not isinstance(cookies, dict):
        return None
    psid = (cookies.get("__Secure-1PSID") or "").strip()
    if not psid:
        return None
    return hashlib.sha256(psid.encode("utf-8")).hexdigest()


def _assert_attachment_scope(
    client: Any,
    *,
    expected_account: str | None = None,
    expected_session: Any = None,
) -> None:
    if expected_session is not None and getattr(client, "_live_client", None) is not expected_session:
        raise ProcessSessionAttachmentScopeChanged("Chat session changed before dispatch.")
    if expected_account:
        actual_hash = _client_psid_hash(client)
        if actual_hash and actual_hash != expected_account:
            raise ProcessSessionAttachmentScopeChanged("Chat account changed before dispatch.")
    expected_env_hash = _expected_psid_hash()
    if expected_env_hash:
        actual_hash = _client_psid_hash(client)
        if actual_hash and actual_hash != expected_env_hash:
            raise ProcessSessionAttachmentScopeChanged("Chat account changed before dispatch.")


async def _upload_process_session_files(
    client: Any,
    files: list[str | Path],
    *,
    expected_account: str | None = None,
    expected_session: Any = None,
) -> list[ProcessSessionFile]:
    if not files:
        return []
    account_status = getattr(client, "account_status", None)
    status_name = getattr(account_status, "name", str(account_status or "")).upper()
    if status_name == "UNAUTHENTICATED":
        raise ProcessSessionAttachmentError(
            "Chat attachment upload requires an authenticated client session."
        )
    _assert_attachment_scope(
        client,
        expected_account=expected_account,
        expected_session=expected_session,
    )
    uploaded: list[ProcessSessionFile] = []
    for raw_path in files:
        path = Path(raw_path).expanduser()
        if not path.is_file():
            raise ProcessSessionAttachmentError(f"Attachment file not found: {path}")
        try:
            raw_ref = await _sdk_upload_file(
                path,
                proxy=getattr(client, "proxy", None),
                cookies=getattr(client, "cookies", None),
            )
            attachment = process_session_file_attachment(raw_ref, path)
        except Exception as error:
            logger.warning(
                "Chat attachment upload failed before dispatch (%s).",
                type(error).__name__,
            )
            raise ProcessSessionAttachmentError(
                f"Chat attachment upload failed before dispatch ({type(error).__name__})."
            ) from error
        uploaded.append(
            ProcessSessionFile(
                file_id=attachment.file_id,
                name=attachment.name,
                mime_type=attachment.mime_type,
                size_bytes=attachment.size_bytes,
            )
        )
    return uploaded
