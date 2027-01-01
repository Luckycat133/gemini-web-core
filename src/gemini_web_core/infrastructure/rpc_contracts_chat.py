"""RPC transport builders and media/workflow contract helpers."""

from __future__ import annotations

import base64
from copy import deepcopy as deepcopy  # noqa: F401
from dataclasses import dataclass as dataclass  # noqa: F401
import re
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .rpc_parsers import RPCParseResult

from .rpc_contracts_account import (
    GRAPHQL_READ_CONTRACTS,
    execute_contract,
    get_contract,
)
from .rpc_contracts_media_transport import (  # noqa: F401
    GenerationTransportContract as GenerationTransportContract,
    VIDEO_ASPECT_RATIO_CODES as VIDEO_ASPECT_RATIO_CODES,
    VIDEO_DURATION_CODES as VIDEO_DURATION_CODES,
    VIDEO_FORMAT_CODES as VIDEO_FORMAT_CODES,
    VIDEO_GENERATION_TRANSPORT as VIDEO_GENERATION_TRANSPORT,
    VideoTransportChanged as VideoTransportChanged,
    WebWorkflowTransportChanged as WebWorkflowTransportChanged,
    _IMAGE_ASPECT_OPTIONS as _IMAGE_ASPECT_OPTIONS,
    _IMAGE_FORMAT_OPTIONS as _IMAGE_FORMAT_OPTIONS,
    _IMAGE_GIF_ALLOWED_ASPECT_OPTIONS as _IMAGE_GIF_ALLOWED_ASPECT_OPTIONS,
    _IMAGE_RESOLUTION_OPTIONS as _IMAGE_RESOLUTION_OPTIONS,
    _IMAGE_STYLE_OPTIONS as _IMAGE_STYLE_OPTIONS,
    _MUSIC_CUSTOM_GENRE_OPTIONS as _MUSIC_CUSTOM_GENRE_OPTIONS,
    _MUSIC_DURATION_OPTIONS as _MUSIC_DURATION_OPTIONS,
    _MUSIC_GENRE_OPTIONS as _MUSIC_GENRE_OPTIONS,
    _MUSIC_VOCAL_OPTIONS as _MUSIC_VOCAL_OPTIONS,
    apply_image_companion_options as apply_image_companion_options,
    apply_image_generation_transport as apply_image_generation_transport,
    apply_music_companion_options as apply_music_companion_options,
    apply_music_generation_transport as apply_music_generation_transport,
    apply_video_generation_transport as apply_video_generation_transport,
)


def _resolve_execute_contract() -> Any:
    rc_mod = sys.modules.get("gemini_web_core.infrastructure.rpc_contracts")
    return getattr(rc_mod, "execute_contract", execute_contract) if rc_mod is not None else execute_contract


async def execute_graphql_read(client: Any, contract_key: str) -> Any:
    """Execute one account-authenticated metadata query without generation."""
    contract = GRAPHQL_READ_CONTRACTS[contract_key]
    return await client.client.get(
        contract.endpoint, params={"query_signature": contract.query_signature}, headers={"Accept": "application/json"}
    )


async def read_completed_empty_media_turn(
    client: Any,
    chat_id: str,
    rid: str,
    rcid: str,
    text: str,
) -> RPCParseResult:
    """Reuse the registered exact workflow read, requiring positive empty-media evidence."""
    from .rpc_parsers import RPCParseResult, parse_completed_empty_media_turn, parse_rpc_envelope

    contract = get_contract("web_workflow.turn")
    response = await _resolve_execute_contract()(client, contract.key, chat_id=chat_id, limit=100)
    if getattr(response, "status_code", None) != 200:
        return RPCParseResult("rejected", reject_code=getattr(response, "status_code", None))
    envelope = parse_rpc_envelope(getattr(response, "text", ""), contract.rpc_id)
    if not envelope.parsed:
        return RPCParseResult("changed_shape")
    if envelope.reject_code is not None:
        return RPCParseResult("rejected", reject_code=envelope.reject_code)
    if len(envelope.bodies) != 1:
        return RPCParseResult("empty" if not envelope.bodies else "changed_shape")
    return parse_completed_empty_media_turn(envelope.bodies[0], chat_id=chat_id, rid=rid, rcid=rcid, text=text)


async def read_completed_music_failure_turn(
    client: Any,
    chat_id: str,
    rid: str,
    rcid: str,
    text: str,
) -> RPCParseResult:
    """Independently read an exact known NoTool reply with the observed music error card."""
    from .rpc_parsers import RPCParseResult, parse_completed_music_failure_turn, parse_rpc_envelope

    contract = get_contract("web_workflow.turn")
    response = await _resolve_execute_contract()(client, contract.key, chat_id=chat_id, limit=100)
    if getattr(response, "status_code", None) != 200:
        return RPCParseResult("rejected", reject_code=getattr(response, "status_code", None))
    envelope = parse_rpc_envelope(getattr(response, "text", ""), contract.rpc_id)
    if not envelope.parsed:
        return RPCParseResult("changed_shape")
    if envelope.reject_code is not None:
        return RPCParseResult("rejected", reject_code=envelope.reject_code)
    if len(envelope.bodies) != 1:
        return RPCParseResult("empty" if not envelope.bodies else "changed_shape")
    return parse_completed_music_failure_turn(envelope.bodies[0], chat_id=chat_id, rid=rid, rcid=rcid, text=text)


def apply_task_generation_transport(
    inner_request: Any, *, conversation_id: str | None = None, action_choice_id: str | None = None
) -> None:
    """Observed Task feature50=40 and agent84=true on the SDK nonce scaffold."""
    if not isinstance(inner_request, list) or len(inner_request) <= 55:
        raise WebWorkflowTransportChanged("Task generation request shape changed.")
    if not isinstance(inner_request[0], list) or len(inner_request[0]) < 7:
        raise WebWorkflowTransportChanged("Task generation query shape changed.")
    if not isinstance(inner_request[3], str) or not inner_request[3].startswith("!"):
        raise WebWorkflowTransportChanged("Task generation nonce is unavailable.")
    if not isinstance(inner_request[4], str) or not inner_request[4]:
        raise WebWorkflowTransportChanged("Task generation context is unavailable.")
    if inner_request[49] != 1 or inner_request[54] != [[[[[1]]]]] or inner_request[55] != [[1]]:
        raise WebWorkflowTransportChanged("Task generation scaffolding changed.")
    if action_choice_id is not None and (
        conversation_id is None
        or not isinstance(action_choice_id, str)
        or not action_choice_id.strip()
        or len(action_choice_id) > 512
        or any(ord(char) < 32 for char in action_choice_id)
    ):
        raise WebWorkflowTransportChanged("Task confirmation choice identity is unavailable.")
    inner_request[49], inner_request[54], inner_request[55] = 40, [], None
    if len(inner_request) < 84:
        inner_request.extend([None] * (84 - len(inner_request)))
    inner_request[83] = 1
    if conversation_id is not None:
        if not isinstance(conversation_id, str) or not re.fullmatch(r"c_[0-9a-f]{16}", conversation_id):
            raise WebWorkflowTransportChanged("Task continuation requires its observed conversation identity.")
        inner_request[2] = None
        inner_request[71] = [conversation_id, None, None, None, None, None, None, ""]
    if action_choice_id is not None:
        if len(inner_request) > 89 and inner_request[89] is not None:
            raise WebWorkflowTransportChanged("Task confirmation context changed.")
        inner_request.extend([None] * max(0, 90 - len(inner_request)))
        inner_request[89] = [None, None, action_choice_id]


def _varint_bytes(value: int) -> bytes:
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def _proto_bytes(field: int, value: bytes) -> bytes:
    return _varint_bytes((field << 3) | 2) + _varint_bytes(len(value)) + value


def process_session_file_attachment(
    upload_reference: str,
    filename: str,
    *,
    attachment_id: str,
    upload_type: int = 1,
    mime_type: str = "text/plain",
) -> bytes:
    """Encode one ordinary File shared by ProcessSession Init and Prompt."""
    if (
        not isinstance(upload_reference, str)
        or len(upload_reference) > 8192
        or not re.fullmatch(r"/contrib_service/[A-Za-z0-9/_-]+", upload_reference)
    ):
        raise ValueError("Invalid ProcessSession upload reference.")
    if (
        not isinstance(filename, str)
        or not filename.strip()
        or len(filename) > 256
        or filename == "."
        or ".." in filename
        or "/" in filename
        or "\\" in filename
        or any(not character.isprintable() for character in filename)
    ):
        raise ValueError("Invalid ProcessSession attachment filename.")
    if not isinstance(attachment_id, str) or not re.fullmatch(
        r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}", attachment_id
    ):
        raise ValueError("Invalid ProcessSession attachment ID.")
    if type(upload_type) is not int or upload_type not in {1, 3}:
        raise ValueError("Invalid ProcessSession attachment upload type.")
    if not isinstance(mime_type, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*", mime_type
    ):
        raise ValueError("Invalid ProcessSession attachment MIME type.")

    uploaded_file = (
        _proto_bytes(1, upload_reference.encode("utf-8"))
        + _varint_bytes(2 << 3)
        + _varint_bytes(upload_type)
        + _proto_bytes(4, mime_type.encode("ascii"))
        + _proto_bytes(5, attachment_id.encode("ascii"))
    )
    return (
        _proto_bytes(1, uploaded_file)
        + _proto_bytes(2, filename.encode("utf-8"))
        + _proto_bytes(9, _varint_bytes(1 << 3) + _varint_bytes(0))
    )


def notebook_file_reference(notebook_id: str, title: str) -> str:
    """Public picker File builder, independently byte-matched to the Web request."""
    payload = (
        _proto_bytes(1, _proto_bytes(15, _proto_bytes(1, notebook_id.encode("utf-8"))))
        + b"\x10\x14"
        + _proto_bytes(3, title.encode("utf-8"))
        + b"\x48\x0e\x62\x00"
    )
    return base64.b64encode(payload).decode("ascii")


def notebook_attachment(notebook_id: str, title: str, *, as_file_reference: bool = False) -> list[Any]:
    """Observed Query.attachments notebookFile oneof; unrelated to project moves."""
    if not isinstance(notebook_id, str) or not notebook_id.strip() or not isinstance(title, str):
        raise ValueError("A resolved notebook ID and title are required.")
    if as_file_reference:
        return [[None, 20, 14, ""], title, notebook_file_reference(notebook_id, title)]
    attachment: list[Any] = [None] * 12
    attachment[1] = title
    attachment[11] = [[notebook_id]]
    return attachment


def apply_notebook_attachments(
    inner_request: Any, notebooks: tuple[tuple[str, str], ...], *, use_file_reference: bool = True
) -> None:
    """Append explicit notebook references to the observed generation query."""
    if not isinstance(inner_request, list) or not inner_request or not isinstance(inner_request[0], list):
        raise WebWorkflowTransportChanged("Notebook generation request shape changed.")
    query = inner_request[0]
    if len(query) < 4 or (query[3] is not None and not isinstance(query[3], list)):
        raise WebWorkflowTransportChanged("Notebook attachment request shape changed.")
    additions = [
        notebook_attachment(identifier, title, as_file_reference=use_file_reference) for identifier, title in notebooks
    ]
    query[3] = [*(query[3] or []), *additions]
