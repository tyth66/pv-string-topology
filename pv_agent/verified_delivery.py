"""Process-local proof for independently verified regional observations."""

from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
import json
import threading
from typing import Any

import pv_topology.extract.region_extraction as region_extraction
from pv_topology.extract.region_extraction import fingerprint


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))


def complete_region_record(record: Any, dependency: dict) -> bool:
    """Return whether a record is a complete observation for this exact dependency."""
    try:
        if not isinstance(record, dict) or record.get("status") != "done":
            return False
        region = dependency.get("region") if isinstance(dependency, dict) else None
        if not isinstance(region, dict):
            return False
        region_id = region.get("region_id")
        stored_region = record.get("region")
        if (not isinstance(region_id, str) or not region_id
                or not isinstance(stored_region, dict)
                or stored_region.get("region_id") != region_id
                or record.get("key") != dependency.get("measurement_key")
                or not region_extraction._valid_content_digest(record, required=True)):
            return False
        role = region.get("role")
        if role == "access":
            return region_extraction._valid_access_table(record.get("table"), region_id)
        if role != "wiring":
            return False
        if (not isinstance(record.get("parameters"), dict)
                or not region_extraction._valid_manifest(record.get("manifest"), region_id)
                or "glyph_review" not in record
                or (record["glyph_review"] is not None and not isinstance(record["glyph_review"], dict))):
            return False
        drawing = (dependency.get("source") or {}).get("drawing")
        if isinstance(drawing, str) and drawing.lower().endswith(".pdf"):
            return record.get("prepared_version") == region_extraction._PDF_PREPROCESS_VERSION
        return True
    except (KeyError, TypeError, ValueError):
        return False


@dataclass
class _VerifiedEntry:
    dependency: dict
    record: dict
    record_digest: str
    size: int


class VerifiedRegionCache:
    """Bounded in-memory store for independently measured, complete region observations."""

    def __init__(self, *, max_entries: int = 64, max_bytes: int = 64 * 1024 * 1024) -> None:
        if isinstance(max_entries, bool) or not isinstance(max_entries, int) or max_entries <= 0:
            raise ValueError("max_entries must be a positive integer")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._entries: OrderedDict[str, _VerifiedEntry] = OrderedDict()
        self._bytes = 0
        self._lock = threading.RLock()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._bytes

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._bytes = 0

    def _remove(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._bytes -= entry.size

    def get(self, dependency: dict) -> dict | None:
        key = fingerprint(dependency)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if (entry.dependency != dependency
                    or fingerprint(entry.record) != entry.record_digest
                    or not complete_region_record(entry.record, dependency)):
                self._remove(key)
                return None
            self._entries.move_to_end(key)
            return deepcopy(entry.record)

    def put(self, dependency: dict, record: dict) -> bool:
        if not complete_region_record(record, dependency):
            return False
        normalized = deepcopy(record)
        normalized.pop("reused", None)
        try:
            record_digest = fingerprint(normalized)
            size = _json_size(dependency) + _json_size(normalized)
        except (TypeError, ValueError):
            return False
        if size > self.max_bytes:
            return False
        key = fingerprint(dependency)
        entry = _VerifiedEntry(deepcopy(dependency), normalized, record_digest, size)
        with self._lock:
            self._remove(key)
            self._entries[key] = entry
            self._bytes += size
            while len(self._entries) > self.max_entries or self._bytes > self.max_bytes:
                _, evicted = self._entries.popitem(last=False)
                self._bytes -= evicted.size
        return True
