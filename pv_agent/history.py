"""Per-request compaction of re-fetchable historical messages."""

from __future__ import annotations

import json
from collections.abc import Mapping, MutableMapping
from typing import Any

from deepagents.middleware.filesystem import FilesystemMiddleware
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage


_IMAGE_BLOCK_TYPES = frozenset({"image", "image_url", "input_image"})
_HISTORY_ARTIFACT_ROLES = frozenset({"topology", "manifest", "issues", "review_groups"})
_HISTORY_SELECTION_TOOLS = frozenset({"extract", "commit_candidate"})
_HISTORY_TOOLS = frozenset({"query_primitives", "read_artifact", *_HISTORY_SELECTION_TOOLS})
_HISTORY_LOCATORS = ("source_ref", "unit_id", "region_id", "issue_group", "group")
_HISTORY_QUERY_FIELDS = (
    *_HISTORY_LOCATORS,
    "kind", "page", "offset", "next_offset", "source_record_count",
    "projection", "columns", "fragment", "next_fragment",
)
_HISTORY_ARTIFACT_FIELDS = (
    *_HISTORY_LOCATORS,
    "role", "projection", "source_scope", "string_id", "route_id", "group_id",
    "issue_id", "inverter_id", "mppt", "terminal", "type", "status",
    "label_text", "label_status", "direction_basis", "module_count", "declared_module_count",
    "page", "pages", "next_page", "offset", "next_offset", "fragment", "next_fragment",
    "total", "string_total", "module_total", "issues_total", "group_total",
    "open", "open_issues", "unresolved_issues", "unresolved",
    "counts", "summary", "selection", "artifact_bytes", "module_check", "coverage",
    "topology_summary", "string_id_examples", "selectors", "part", "record_slices",
)
_HISTORY_COLLECTION_FIELDS = (
    "strings", "modules", "routes", "labels", "access_rows", "issues", "unresolved",
    "inventory", "units", "edges", "string_connections", "tables",
)
_HISTORY_MIN_SAVING_BYTES = 512
_HISTORY_CACHE_LIMIT = 2048


def _is_image_block(block: Any) -> bool:
    return isinstance(block, Mapping) and block.get("type") in _IMAGE_BLOCK_TYPES


def _image_mime_type(block: Mapping[str, Any]) -> str | None:
    mime = block.get("mime_type")
    if isinstance(mime, str) and mime:
        return mime
    image_url = block.get("image_url")
    url = image_url.get("url") if isinstance(image_url, Mapping) else image_url
    if isinstance(url, str) and url.startswith("data:"):
        prefix = url[5:].split(";", 1)[0]
        if prefix:
            return prefix
    return None


def _message_image_blocks(message: Any) -> list[Mapping[str, Any]]:
    content = getattr(message, "content", None)
    if not isinstance(content, list):
        return []
    return [block for block in content if _is_image_block(block)]


def _image_batch_key(messages: list[Any], index: int) -> tuple[str, int]:
    call_id = getattr(messages[index], "tool_call_id", None)
    if isinstance(call_id, str) and call_id:
        for ai_index in range(index - 1, -1, -1):
            candidate = messages[ai_index]
            if not isinstance(candidate, AIMessage):
                continue
            if any(isinstance(call, Mapping) and call.get("id") == call_id for call in candidate.tool_calls):
                return ("tool_batch", ai_index)
            break
    return ("message", index)


def _compact_image_message(message: BaseMessage) -> BaseMessage:
    content = message.content
    if not isinstance(content, list):
        return message
    images = [block for block in content if _is_image_block(block)]
    if not images:
        return message
    if (isinstance(message, ToolMessage) and message.name == "review_evidence"
            and isinstance(content[0], Mapping) and content[0].get("type") == "text"):
        header = _tool_payload(content[0]["text"])
        if header is not None and _tool_succeeded(message, header) and header.get("review_ref"):
            summary = {key: header[key] for key in (
                "review_ref", "mode", "page", "pages", "next_page", "overview_tiles", "tiles_returned"
            )}
            summary["groups"] = [group["review_group_id"] for group in header["groups"]]
            compact = _history_envelope("review_evidence", "按 groups、mode 和 page 重取原批次，结果变更后重新核查",
                                        summary, message.tool_call_id)
            return message.model_copy(update={"content": compact})
    mime_types = sorted({mime for block in images if (mime := _image_mime_type(block))})
    mime_text = f"（{'、'.join(mime_types)}）" if mime_types else ""
    placeholder = {
        "type": "text",
        "text": f"[已压缩 {len(images)} 张较早历史图像{mime_text}；回看时按前文原工具调用及参数重新获取]",
    }
    compacted: list[Any] = []
    inserted = False
    for block in content:
        if _is_image_block(block):
            if not inserted:
                compacted.append(placeholder)
                inserted = True
        else:
            compacted.append(block)
    return message.model_copy(update={"content": compacted})


def _compact_older_images(request: Any) -> Any:
    messages = list(request.messages)
    latest_key: tuple[str, int] | None = None
    for index in range(len(messages) - 1, -1, -1):
        if _message_image_blocks(messages[index]):
            latest_key = _image_batch_key(messages, index)
            break
    if latest_key is None:
        return request
    updated: list[Any] = []
    changed = False
    for index, message in enumerate(messages):
        if not isinstance(message, BaseMessage) or not _message_image_blocks(message):
            updated.append(message)
            continue
        if _image_batch_key(messages, index) == latest_key:
            updated.append(message)
            continue
        compacted = _compact_image_message(message)
        updated.append(compacted)
        changed = changed or compacted is not message
    return request.override(messages=updated) if changed else request


def _tool_payload(content: Any) -> Mapping[str, Any] | None:
    if not isinstance(content, str):
        return None
    try:
        payload = json.loads(content)
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, Mapping) else None


def _tool_succeeded(message: ToolMessage, payload: Mapping[str, Any] | None) -> bool:
    return (getattr(message, "status", None) != "error" and payload is not None
            and "error" not in payload and not payload.get("is_error"))


def _history_envelope(kind: str, refetch: str, summary: dict[str, Any], call_id: str | None) -> str:
    compacted: dict[str, Any] = {"history_compacted": kind, "refetch": refetch, "summary": summary}
    if call_id:
        compacted["tool_call_id"] = call_id
    return json.dumps(compacted, ensure_ascii=False, separators=(",", ":"))


def _compact_query_result(payload: Mapping[str, Any], call_id: str | None) -> str:
    summary = {key: payload[key] for key in _HISTORY_QUERY_FIELDS if key in payload}
    unit_id = summary.get("unit_id")
    source_ref = summary.get("source_ref")
    if not isinstance(unit_id, str) and isinstance(source_ref, Mapping):
        unit_id = source_ref.get("unit_id")
        if isinstance(unit_id, str):
            summary["unit_id"] = unit_id
    records = payload.get("records")
    if isinstance(records, list):
        summary["returned_records"] = len(records)
        if isinstance(summary.get("source_record_count"), bool) or not isinstance(
                summary.get("source_record_count"), int):
            summary["source_record_count"] = len(records)
    return _history_envelope(
        "query_primitives",
        "按前文同 tool_call_id 的原工具调用参数重新调用 query_primitives；精确 MCP 证据传 detail=true",
        summary,
        call_id,
    )


def _compact_artifact_result(
    payload: Mapping[str, Any], args: Mapping[str, Any], call_id: str | None,
) -> str:
    summary = {
        key: payload[key] for key in _HISTORY_ARTIFACT_FIELDS
        if key in payload and not (key == "unresolved" and isinstance(payload[key], (list, Mapping)))
    }
    if not isinstance(summary.get("role"), str):
        role = args.get("role", "topology")
        if isinstance(role, str):
            summary["role"] = role
    records = payload.get("records")
    if isinstance(records, list):
        summary["returned_records"] = len(records)
    omitted = {
        key: len(payload[key]) for key in _HISTORY_COLLECTION_FIELDS
        if isinstance(payload.get(key), (list, Mapping))
    }
    if omitted:
        summary["omitted_counts"] = omitted
    return _history_envelope(
        "superseded_read_artifact",
        "后续成功的 extract/commit_candidate 已替换旧工作产物；按前文同 tool_call_id 的原参数重新调用 read_artifact",
        summary,
        call_id,
    )


def _history_compaction_entry(
    message: ToolMessage,
    name: str,
    args: Mapping[str, Any],
) -> dict[str, Any]:
    payload = _tool_payload(message.content)
    success = _tool_succeeded(message, payload)
    compacted = bool(payload and payload.get("history_compacted"))
    content_bytes = len(message.content.encode("utf-8")) if isinstance(message.content, str) else 0
    entry: dict[str, Any] = {
        "success": success,
        "compacted": compacted,
        "content_bytes": content_bytes,
        "has_query_records": False,
        "query_replacement": None,
        "extract_replacement": None,
        "artifact_replacement": None,
    }
    if not success or compacted or not isinstance(payload, Mapping):
        return entry
    call_id = message.tool_call_id
    if name == "query_primitives" and isinstance(payload.get("records"), list):
        entry["has_query_records"] = True
        entry["query_replacement"] = _compact_query_result(payload, call_id)
    elif name == "extract":
        summary = {key: payload[key] for key in (
            "status", "open_issues", "unresolved_issues", "topology_summary", "module_check"
        ) if key in payload}
        entry["extract_replacement"] = _history_envelope(
            "superseded_extract", "后续提取已替换旧结果，按最新选择核查", summary, call_id
        )
    elif name == "read_artifact" and args.get("role", "topology") in _HISTORY_ARTIFACT_ROLES:
        entry["artifact_replacement"] = _compact_artifact_result(payload, args, call_id)
    return entry


def _cached_history_entry(
    cache: MutableMapping[Any, Any] | None,
    message: ToolMessage,
    name: str,
    args: Mapping[str, Any],
) -> dict[str, Any]:
    key = None
    if cache is not None and isinstance(message.tool_call_id, str) and isinstance(message.content, str):
        key = (message.tool_call_id, name, len(message.content))
        cached = cache.get(key)
        if cached is not None:
            return cached
    entry = _history_compaction_entry(message, name, args)
    if key is not None and cache is not None:
        if len(cache) >= _HISTORY_CACHE_LIMIT:
            cache.pop(next(iter(cache)))
        cache[key] = entry
    return entry


def _compact_older_tool_history(
    request: Any,
    cache: MutableMapping[Any, Any] | None = None,
) -> Any:
    messages = list(request.messages)
    if len(messages) < 3:
        return request
    calls: dict[str, tuple[str, Mapping[str, Any], int]] = {}
    for ai_index, message in enumerate(messages):
        if not isinstance(message, AIMessage):
            continue
        for call in message.tool_calls:
            if not isinstance(call, Mapping):
                continue
            call_id = call.get("id")
            name = call.get("name")
            args = call.get("args")
            if isinstance(call_id, str) and call_id and isinstance(name, str):
                calls.setdefault(call_id, (name, args if isinstance(args, Mapping) else {}, ai_index))
    if not calls:
        return request

    current_batch: int | None = None
    for message in reversed(messages):
        if isinstance(message, ToolMessage):
            info = calls.get(message.tool_call_id)
            current_batch = info[2] if info is not None else None
            break

    rows: list[tuple[int, ToolMessage, str, Mapping[str, Any], int, dict[str, Any]]] = []
    latest_query_batch = -1
    latest_selection_batch = -1
    for index, message in enumerate(messages):
        if not isinstance(message, ToolMessage):
            continue
        info = calls.get(message.tool_call_id)
        if info is None or info[0] not in _HISTORY_TOOLS:
            continue
        name, args, ai_index = info
        entry = _cached_history_entry(cache, message, name, args)
        rows.append((index, message, name, args, ai_index, entry))
        if not entry["success"] or entry["compacted"]:
            continue
        if name in _HISTORY_SELECTION_TOOLS:
            latest_selection_batch = max(latest_selection_batch, ai_index)
        elif name == "query_primitives" and entry["has_query_records"]:
            latest_query_batch = max(latest_query_batch, ai_index)
    if latest_query_batch < 0 and latest_selection_batch < 0:
        return request

    replacements: dict[int, str] = {}
    for index, message, name, args, ai_index, entry in rows:
        if ai_index == current_batch or not entry["success"] or entry["compacted"]:
            continue
        replacement = None
        if name == "query_primitives" and ai_index < latest_query_batch and entry["has_query_records"]:
            replacement = entry["query_replacement"]
        elif name == "extract" and ai_index < latest_selection_batch:
            replacement = entry["extract_replacement"]
        elif (name == "read_artifact" and args.get("role", "topology") in _HISTORY_ARTIFACT_ROLES
              and ai_index < latest_selection_batch):
            replacement = entry["artifact_replacement"]
        if (replacement is not None
                and entry["content_bytes"] - len(replacement.encode("utf-8"))
                > _HISTORY_MIN_SAVING_BYTES):
            replacements[index] = replacement
    if not replacements:
        return request
    updated = list(messages)
    for index, replacement in replacements.items():
        updated[index] = messages[index].model_copy(update={"content": replacement})
    return request.override(messages=updated)


class _HistoryImageFilesystemMiddleware(FilesystemMiddleware):
    """Keep the latest image batch and compact re-fetchable textual history."""

    def __init__(self, *args: Any, compact_history: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._compact_history = compact_history
        self._history_cache: dict[Any, Any] = {}

    @property
    def name(self) -> str:
        return "FilesystemMiddleware"

    def _prepare(self, request: Any) -> Any:
        request = _compact_older_images(request)
        if not self._compact_history:
            return request
        return _compact_older_tool_history(request, self._history_cache)

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        return super().wrap_model_call(self._prepare(request), handler)

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        return await super().awrap_model_call(self._prepare(request), handler)
