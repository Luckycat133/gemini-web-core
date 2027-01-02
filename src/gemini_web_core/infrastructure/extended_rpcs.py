"""High-value Gemini Web extended RPC helpers (discovered via live boq104 RE).

Covers:
- BU8M4c: BatchDeleteConversations
- NkpXw: AbortGeneration
- oMH3Zd: CreateBot (17-element custom Gem schema with field 17 = [1])
- qNCTkf: SearchConversations
- jhFLFf: ListRegisteredDevices
- mQBswd: ListBlueRemyControllingDevices
- yrsZZd: GetStorageQuota
- VNbbrc: ListArtifactVersions
- vCj0tc: GetArtifactVersion
- SFvMZb: ListCustomMcpServers
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from .rpc_parsers import extract_rpc_bodies

logger = logging.getLogger(__name__)

RPC_BATCH_DELETE_CONVERSATIONS = "BU8M4c"
RPC_ABORT_GENERATION = "NkpXw"
RPC_CREATE_BOT = "oMH3Zd"
RPC_SEARCH_CONVERSATIONS = "qNCTkf"
RPC_LIST_REGISTERED_DEVICES = "jhFLFf"
RPC_LIST_CONTROLLING_DEVICES = "mQBswd"
RPC_GET_STORAGE_QUOTA = "yrsZZd"
RPC_LIST_ARTIFACT_VERSIONS = "VNbbrc"
RPC_GET_ARTIFACT_VERSION = "vCj0tc"
RPC_LIST_CUSTOM_MCP_SERVERS = "SFvMZb"


def build_create_custom_gem_payload(*, name: str, prompt: str, description: str = "") -> list[Any]:
    """Build the 17-element oMH3Zd CreateBot payload with field 17 = [1] for custom Gems."""
    clean_name = name.strip()
    if not clean_name or len(clean_name) > 256:
        raise ValueError("Gem name must be a non-empty string up to 256 characters.")
    if not isinstance(prompt, str):
        raise ValueError("Gem prompt must be a string.")
    if not isinstance(description, str) or len(description) > 800:
        raise ValueError("Gem description must be a string up to 800 characters.")
    metadata: list[Any] = [None] * 17
    for field, value in {
        1: clean_name,
        2: description,
        3: prompt,
        5: [],
        8: [],
        9: False,
        10: False,
        11: 1,
        12: [],
        17: [1],
    }.items():
        metadata[field - 1] = value
    return [metadata]


async def _exec_rpc(
    client: Any,
    rpc_id: str,
    payload: Any,
    *,
    source_path: str = "/app",
    timeout: float | None = None,
) -> list[Any]:
    from .rpc_contracts import RawRPCData

    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    coro = client._batch_execute(
        [RawRPCData(rpcid=rpc_id, payload=encoded)],
        source_path=source_path,
        close_on_error=False,
    )
    response = await (asyncio.wait_for(coro, timeout=timeout) if timeout is not None else coro)
    return extract_rpc_bodies(getattr(response, "text", ""), rpc_id)


async def create_custom_gem(
    client: Any,
    *,
    name: str,
    prompt: str,
    description: str = "",
) -> dict[str, Any]:
    """Create a custom Gem via oMH3Zd using the 17-element CreateBot schema."""
    payload = build_create_custom_gem_payload(name=name, prompt=prompt, description=description)
    bodies = await _exec_rpc(client, RPC_CREATE_BOT, payload, source_path="/gems/create")
    if not bodies or not isinstance(bodies[0], list) or not bodies[0] or not isinstance(bodies[0][0], str):
        raise RuntimeError("CreateBot (oMH3Zd) did not return a valid Gem ID.")
    gem_id = bodies[0][0]
    return {
        "id": gem_id,
        "name": name.strip(),
        "description": description,
        "prompt": prompt,
        "predefined": False,
    }


async def batch_delete_conversations_rpc(
    client: Any,
    chat_ids: list[str],
    *,
    force: bool = False,
    timeout: float | None = 20.0,
) -> bool:
    """Batch-delete remote Gemini conversations in a single BU8M4c RPC."""
    cleaned = [cid.strip() for cid in chat_ids if isinstance(cid, str) and cid.strip()]
    if not cleaned:
        return True
    payload: list[Any] = [cleaned, True] if force else [cleaned]
    await _exec_rpc(client, RPC_BATCH_DELETE_CONVERSATIONS, payload, timeout=timeout)
    return True


async def abort_generation(
    client: Any,
    chat_id: str,
    response_id: str | None = None,
    *,
    timeout: float = 3.0,
) -> bool:
    """Best-effort NkpXw AbortGeneration call; non-fatal and bounded by a short timeout."""
    if client is None or not isinstance(chat_id, str) or not chat_id.strip():
        return False
    payload: list[Any] = (
        [[chat_id.strip()], [response_id.strip()]] if response_id and response_id.strip() else [[chat_id.strip()]]
    )
    try:
        await _exec_rpc(client, RPC_ABORT_GENERATION, payload, timeout=max(0.5, float(timeout)))
        return True
    except Exception as exc:
        logger.debug("AbortGeneration (NkpXw) skipped error_type=%s", type(exc).__name__)
        return False


def _extract_strings(node: Any, *, limit: int = 8) -> list[str]:
    out: list[str] = []

    def _walk(val: Any) -> None:
        if len(out) >= limit:
            return
        if isinstance(val, str) and val.strip():
            out.append(val.strip())
        elif isinstance(val, list):
            for item in val:
                _walk(item)

    _walk(node)
    return out


async def search_conversations(
    client: Any,
    query: str,
    *,
    limit: int = 20,
    page_token: str | None = None,
) -> dict[str, Any]:
    """Search remote Gemini conversations via qNCTkf (SearchConversations)."""
    clean_query = query.strip()
    if not clean_query:
        raise ValueError("Search query must not be empty.")
    bounded_limit = max(1, min(int(limit), 100))
    payload: list[Any] = [clean_query, bounded_limit, page_token] if page_token else [clean_query, bounded_limit]
    bodies = await _exec_rpc(client, RPC_SEARCH_CONVERSATIONS, payload)
    root = bodies[0] if bodies else []
    raw_items = root[0] if isinstance(root, list) and root and isinstance(root[0], list) else []
    next_token = root[1] if isinstance(root, list) and len(root) > 1 and isinstance(root[1], str) else None
    items: list[dict[str, Any]] = []
    for entry in raw_items:
        if not isinstance(entry, list) or not entry:
            continue
        cid = next((x for x in entry if isinstance(x, str) and x.startswith("c_")), None)
        strings = [s for s in _extract_strings(entry, limit=6) if s != cid]
        items.append(
            {
                "chat_id": cid,
                "title": strings[0] if strings else "",
                "snippet": strings[1] if len(strings) > 1 else "",
            }
        )
    return {"query": clean_query, "items": items, "count": len(items), "next_page_token": next_token}


async def list_registered_devices(client: Any) -> dict[str, Any]:
    """List registered Gemini devices via jhFLFf (ListRegisteredDevices)."""
    bodies = await _exec_rpc(client, RPC_LIST_REGISTERED_DEVICES, [])
    root = bodies[0] if bodies else []
    raw_items = (
        root[0]
        if isinstance(root, list) and root and isinstance(root[0], list)
        else (root if isinstance(root, list) else [])
    )
    devices: list[dict[str, Any]] = []
    for entry in raw_items:
        if not isinstance(entry, list):
            continue
        strings = _extract_strings(entry, limit=6)
        devices.append(
            {
                "device_id": strings[0] if strings else "",
                "label": strings[1] if len(strings) > 1 else (strings[0] if strings else ""),
                "metadata": strings[2:],
            }
        )
    return {"devices": devices, "count": len(devices)}


async def list_controlling_devices(client: Any) -> dict[str, Any]:
    """List Blue Remy controlling devices (e.g. Mac Gemini.app bridge) via mQBswd."""
    bodies = await _exec_rpc(client, RPC_LIST_CONTROLLING_DEVICES, [])
    root = bodies[0] if bodies else []
    raw_items = (
        root[0]
        if isinstance(root, list) and root and isinstance(root[0], list)
        else (root if isinstance(root, list) else [])
    )
    devices: list[dict[str, Any]] = []
    for entry in raw_items:
        if not isinstance(entry, list):
            continue
        strings = _extract_strings(entry, limit=6)
        devices.append(
            {
                "device_id": strings[0] if strings else "",
                "label": strings[1] if len(strings) > 1 else (strings[0] if strings else ""),
                "metadata": strings[2:],
            }
        )
    return {"controlling_devices": devices, "count": len(devices)}


async def get_storage_quota(client: Any) -> dict[str, Any]:
    """Fetch Gemini account storage quota via yrsZZd (GetStorageQuota)."""
    bodies = await _exec_rpc(client, RPC_GET_STORAGE_QUOTA, [])
    root = bodies[0] if bodies else []
    numbers: list[int] = []

    def _collect_ints(node: Any) -> None:
        if isinstance(node, int) and not isinstance(node, bool):
            numbers.append(node)
        elif isinstance(node, list):
            for child in node:
                _collect_ints(child)

    _collect_ints(root)
    used_bytes = numbers[0] if len(numbers) >= 1 else None
    limit_bytes = numbers[1] if len(numbers) >= 2 else None
    percent_used = (
        round((used_bytes / limit_bytes) * 100.0, 2)
        if (used_bytes is not None and limit_bytes and limit_bytes > 0)
        else None
    )
    return {
        "used_bytes": used_bytes,
        "limit_bytes": limit_bytes,
        "percent_used": percent_used,
        "has_data": bool(bodies),
    }


async def list_artifact_versions(client: Any, artifact_id: str) -> dict[str, Any]:
    """List Canvas/Immersive artifact versions via VNbbrc (ListArtifactVersions)."""
    clean_id = artifact_id.strip()
    if not clean_id:
        raise ValueError("artifact_id must not be empty.")
    bodies = await _exec_rpc(client, RPC_LIST_ARTIFACT_VERSIONS, [clean_id])
    root = bodies[0] if bodies else []
    raw_items = (
        root[0]
        if isinstance(root, list) and root and isinstance(root[0], list)
        else (root if isinstance(root, list) else [])
    )
    versions: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_items):
        if isinstance(entry, list):
            strings = _extract_strings(entry, limit=6)
            versions.append(
                {
                    "index": idx,
                    "version_id": strings[0] if strings else "",
                    "title": strings[1] if len(strings) > 1 else "",
                    "metadata": strings[2:],
                }
            )
        elif isinstance(entry, str) and entry.strip():
            versions.append({"index": idx, "version_id": entry.strip(), "title": "", "metadata": []})
    return {"artifact_id": clean_id, "versions": versions, "count": len(versions)}


async def get_artifact_version(client: Any, version_id: str) -> dict[str, Any]:
    """Fetch one Canvas/Immersive artifact version via vCj0tc (GetArtifactVersion)."""
    clean_id = version_id.strip()
    if not clean_id:
        raise ValueError("version_id must not be empty.")
    bodies = await _exec_rpc(client, RPC_GET_ARTIFACT_VERSION, [clean_id])
    root = bodies[0] if bodies else []
    strings = _extract_strings(root, limit=12)
    content = max(strings, key=len) if strings else ""
    return {
        "version_id": clean_id,
        "title": strings[0] if strings and strings[0] != content else "",
        "content": content,
        "has_data": bool(bodies),
    }


async def list_custom_mcp_servers(
    client: Any,
    *,
    page_size: int = 100,
    page_token: str | None = None,
    include_inactive: bool = True,
) -> dict[str, Any]:
    """List Gemini Web native custom MCP servers via SFvMZb (ListCustomMcpServers)."""
    bounded_size = max(1, min(int(page_size), 200))
    payload = [bounded_size, page_token, bool(include_inactive), False]
    bodies = await _exec_rpc(client, RPC_LIST_CUSTOM_MCP_SERVERS, payload)
    root = bodies[0] if bodies else []
    raw_items = root[0] if isinstance(root, list) and root and isinstance(root[0], list) else []
    next_token = root[1] if isinstance(root, list) and len(root) > 1 and isinstance(root[1], str) else None
    servers: list[dict[str, Any]] = []
    for entry in raw_items:
        if not isinstance(entry, list):
            continue
        strings = _extract_strings(entry, limit=8)
        url = next((s for s in strings if s.startswith(("http://", "https://"))), "")
        non_url = [s for s in strings if s != url]
        servers.append(
            {
                "server_id": non_url[0] if non_url else "",
                "name": non_url[1] if len(non_url) > 1 else (non_url[0] if non_url else ""),
                "url": url,
                "metadata": non_url[2:],
            }
        )
    return {"servers": servers, "count": len(servers), "next_page_token": next_token}


__all__ = [
    "RPC_ABORT_GENERATION",
    "RPC_BATCH_DELETE_CONVERSATIONS",
    "RPC_CREATE_BOT",
    "RPC_GET_ARTIFACT_VERSION",
    "RPC_GET_STORAGE_QUOTA",
    "RPC_LIST_ARTIFACT_VERSIONS",
    "RPC_LIST_CONTROLLING_DEVICES",
    "RPC_LIST_CUSTOM_MCP_SERVERS",
    "RPC_LIST_REGISTERED_DEVICES",
    "RPC_SEARCH_CONVERSATIONS",
    "abort_generation",
    "batch_delete_conversations_rpc",
    "build_create_custom_gem_payload",
    "create_custom_gem",
    "get_artifact_version",
    "get_storage_quota",
    "list_artifact_versions",
    "list_controlling_devices",
    "list_custom_mcp_servers",
    "list_registered_devices",
    "search_conversations",
]
