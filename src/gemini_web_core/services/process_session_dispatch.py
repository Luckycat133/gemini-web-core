"""Attachment upload, account-scope guards, and dispatch helpers for processSession."""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
from typing import Any
import uuid

from gemini_webapi.utils.upload_file import upload_file as _sdk_upload_file

from ..infrastructure.rpc_contracts import process_session_file_attachment
from .process_session_protocol import (
    ProcessSessionAttachmentError,
    ProcessSessionAttachmentScopeChanged,
    ProcessSessionFile,
)
from .process_session_shell import _process_session_attachment_mime_type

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
    expected_push_id: Any = None,
) -> None:
    if getattr(client, "_running", True) is False:
        raise ProcessSessionAttachmentScopeChanged("Chat session closed before dispatch.")
    if expected_session is not None and getattr(client, "_live_client", None) is not expected_session:
        raise ProcessSessionAttachmentScopeChanged("Chat session changed before dispatch.")
    if expected_push_id is not None and getattr(client, "push_id", None) != expected_push_id:
        raise ProcessSessionAttachmentScopeChanged("Chat push_id changed before dispatch.")
    actual_hash = _client_psid_hash(client)
    if expected_account:
        if not actual_hash or actual_hash != expected_account:
            raise ProcessSessionAttachmentScopeChanged("Chat account changed before dispatch.")
    expected_env_hash = _expected_psid_hash()
    if expected_env_hash:
        if not actual_hash or actual_hash != expected_env_hash:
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
        raise ProcessSessionAttachmentError("Chat attachment upload requires an authenticated client session.")
    _assert_attachment_scope(
        client,
        expected_account=expected_account,
        expected_session=expected_session,
    )
    resolved_paths: list[Path] = []
    for raw_path in files:
        path = Path(raw_path).expanduser()
        if not path.is_file():
            raise ProcessSessionAttachmentError(f"Attachment file not found: {path}")
        resolved_paths.append(path)

    upload_fn = getattr(client, "_upload_file", None) or _sdk_upload_file
    live_client = getattr(client, "_live_client", None)
    push_id = getattr(client, "push_id", None)
    expected_push_id = push_id
    use_live_upload = upload_fn is not _sdk_upload_file and live_client is not None and push_id is not None
    proxy = getattr(client, "proxy", None)
    cookies = getattr(client, "cookies", None)

    uploaded: list[ProcessSessionFile] = []
    for path in resolved_paths:
        _assert_attachment_scope(
            client,
            expected_account=expected_account,
            expected_session=expected_session,
            expected_push_id=expected_push_id,
        )
        try:
            if use_live_upload:
                raw_ref = await upload_fn(
                    path,
                    client=live_client,
                    push_id=push_id,
                )
            else:
                raw_ref = await upload_fn(
                    path,
                    proxy=proxy,
                    cookies=cookies,
                )
            _assert_attachment_scope(
                client,
                expected_account=expected_account,
                expected_session=expected_session,
                expected_push_id=expected_push_id,
            )
            attachment_id = str(uuid.uuid4())
            mime_type = _process_session_attachment_mime_type(path) or "text/plain"
            attachment_meta = process_session_file_attachment(
                raw_ref,
                path.name,
                attachment_id=attachment_id,
                mime_type=mime_type,
            )
            if isinstance(attachment_meta, dict) and attachment_meta.get("reference"):
                reference = str(attachment_meta["reference"]).strip()
            elif isinstance(raw_ref, str):
                reference = raw_ref.strip()
            else:
                raise ProcessSessionAttachmentError("Chat attachment upload returned an invalid reference.")
            if not reference:
                raise ProcessSessionAttachmentError("Chat attachment upload returned an empty reference.")
        except ProcessSessionAttachmentScopeChanged:
            raise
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
                reference=reference,
                filename=path.name,
                attachment_id=attachment_id,
                mime_type=mime_type,
            )
        )
    return uploaded
