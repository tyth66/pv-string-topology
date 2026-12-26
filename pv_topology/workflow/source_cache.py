"""Memory-bounded cache of observations derived directly from original sources."""
from __future__ import annotations

from array import array
from bisect import bisect_left
from collections import Counter, OrderedDict
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass
import sys
import threading
from typing import Any

from pv_topology.contracts.fact_snapshot import FACT_RULES

PDF_OBSERVER_VERSION = "pdf-page-observer/3"
DXF_OBSERVER_VERSION = "dxf-layout-observer/2"
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
_KNOWN_LIMIT = 4096


@dataclass(frozen=True)
class SourceCacheKey:
    task_id: Any
    source_id: str
    original_sha256: str
    converted_sha256: str | None
    location: tuple[str, int | str]
    transform: tuple[Any, ...]
    parser: str
    rules: str

    def identity(self) -> tuple[Any, str, tuple[str, int | str]]:
        return self.task_id, self.source_id, self.location


@dataclass(frozen=True)
class ShapeIndex:
    """Read-only compact index of a PDF page's last bbox for each seqno."""

    _seqnos: array
    _bounds: array

    @classmethod
    def from_paths(cls, paths: Iterable[Mapping[str, Any]]) -> ShapeIndex:
        by_seqno: dict[int, tuple[float, float, float, float]] = {}
        for path in paths:
            bbox = path["bbox_pt"]
            by_seqno[path["seqno"]] = (
                float(bbox[0]),
                float(bbox[1]),
                float(bbox[2]),
                float(bbox[3]),
            )
        ordered = sorted(by_seqno.items())
        return cls(
            _seqnos=array("Q", [seqno for seqno, _ in ordered]),
            _bounds=array("d", [value for _, bbox in ordered for value in bbox]),
        )

    def _position(self, seqno: object) -> int:
        if not isinstance(seqno, int) or seqno < 0:
            return -1
        position = bisect_left(self._seqnos, seqno)
        if position < len(self._seqnos) and self._seqnos[position] == seqno:
            return position
        return -1

    def __len__(self) -> int:
        return len(self._seqnos)

    def __iter__(self) -> Iterator[int]:
        return iter(self._seqnos)

    def __contains__(self, seqno: object) -> bool:
        return self._position(seqno) >= 0

    def __getitem__(self, seqno: int) -> tuple[float, float, float, float]:
        position = self._position(seqno)
        if position < 0:
            raise KeyError(seqno)
        offset = position * 4
        return (
            self._bounds[offset],
            self._bounds[offset + 1],
            self._bounds[offset + 2],
            self._bounds[offset + 3],
        )

    def select(self, seqnos: Iterable[int]) -> dict[int, tuple[float, float, float, float]]:
        selected: dict[int, tuple[float, float, float, float]] = {}
        for seqno in seqnos:
            position = self._position(seqno)
            if position < 0:
                continue
            offset = position * 4
            selected[seqno] = (
                self._bounds[offset],
                self._bounds[offset + 1],
                self._bounds[offset + 2],
                self._bounds[offset + 3],
            )
        return selected


@dataclass(frozen=True)
class PageObservation:
    shapes: ShapeIndex
    words: list[dict[str, Any]]
    routes: list[Any]
    ambiguous: list[Any]
    blocks: list[Any]
    signals: list[Any]
    raster: Any = None
    array_sheet: Any = None
    connections: dict | None = None


@dataclass(frozen=True)
class LayoutObservation:
    bounds: dict[str, tuple[float, float, float, float] | None]


def source_cache_key(context, unit: Mapping[str, Any], *, task_id: Any = None,
                     rules: str | None = None) -> SourceCacheKey:
    source_id = unit["source_id"]
    converted = getattr(context, "converted", {})
    location: tuple[str, int | str]
    transform: tuple[Any, ...]
    if "page" in unit:
        location = ("page", int(unit["page"]))
        transform = (
            "pdf_display_pt",
            tuple(float(value) for value in unit["bbox"]),
            int(unit.get("rotation_deg", 0)),
        )
        parser = PDF_OBSERVER_VERSION
    elif "layout" in unit:
        location = ("layout", str(unit["layout"]))
        transform = (
            "cad_layout",
            unit.get("drawing_unit"),
            tuple(float(value) for value in unit["bbox"]),
        )
        parser = DXF_OBSERVER_VERSION
    else:
        raise ValueError(f"Source unit {unit.get('unit_id')!r} has neither page nor layout")
    return SourceCacheKey(
        task_id=task_id,
        source_id=source_id,
        original_sha256=context.hashes[source_id],
        converted_sha256=converted.get(source_id),
        location=location,
        transform=transform,
        parser=parser,
        rules=FACT_RULES if rules is None else rules,
    )


def estimate_nbytes(value: Any) -> int:
    """Estimate retained Python-object size, counting shared references once."""
    total = 0
    seen: set[int] = set()
    stack = [value]
    while stack:
        item = stack.pop()
        if item is None:
            continue
        marker = id(item)
        if marker in seen:
            continue
        seen.add(marker)
        total += sys.getsizeof(item)
        if isinstance(item, Mapping):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            stack.extend(item)
        elif is_dataclass(item) and not isinstance(item, type):
            stack.extend(getattr(item, field.name) for field in fields(item))
        elif hasattr(item, "__dict__") and not isinstance(item, type):
            stack.extend(vars(item).values())
    return total


def build_page_observation(record: Mapping[str, Any], page_number: int, *, page=None, unit_id=None) -> PageObservation:
    from pv_topology.engineering import access, layered_wiring, plan_references, ribbon_array, wiring
    from pv_topology.tools.system_links import pdf_connections

    connections = pdf_connections(page, record)
    wiring_observation = layered_wiring.observe(record, connections["connection_notes"])
    if wiring_observation is None:
        wiring_observation = wiring.inspect_record(dict(record), page_number, identified_only=True)
    plan_references.mark_styles(record, wiring_observation.routes)
    raster = None
    if page is not None and page.get_images():
        from pv_topology.engineering.raster_access import inspect_raster

        raster = inspect_raster(page, unit_id)
    blocks, signals = access.inspect_tables(record)
    return PageObservation(
        shapes=ShapeIndex.from_paths(record["paths"]),
        words=record["words"],
        routes=list(wiring_observation.routes),
        ambiguous=wiring_observation.unresolved,
        blocks=blocks,
        signals=signals,
        raster=raster,
        array_sheet=ribbon_array.inspect_array(record),
        connections=connections,
    )


@contextmanager
def open_dxf_document(path):
    """Open one DXF source for one observation pass and release it on exit."""
    from ezdxf import recover

    yield recover.readfile(str(path))


def build_layout_observation(path, layout: str, *, document: Any = None) -> LayoutObservation:
    from ezdxf import bbox

    if document is None:
        with open_dxf_document(path) as (loaded, _):
            return build_layout_observation(path, layout, document=loaded)
    bounds: dict[str, tuple[float, float, float, float] | None] = {}
    for entity in document.layout(layout):
        extent = bbox.extents([entity], fast=True)
        bounds[entity.dxf.handle] = (
            (extent.extmin.x, extent.extmin.y, extent.extmax.x, extent.extmax.y)
            if extent.has_data else None
        )
    return LayoutObservation(bounds=bounds)


@dataclass
class _Entry:
    value: Any
    nbytes: int


class SourceCache:
    """Thread-safe LRU cache bounded by estimated retained bytes."""

    def __init__(self, max_bytes: int = DEFAULT_MAX_BYTES):
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
            raise ValueError("max_bytes must be a non-negative integer")
        self.max_bytes = max_bytes
        self._entries: OrderedDict[SourceCacheKey, _Entry] = OrderedDict()
        self._known: OrderedDict[tuple[Any, str, tuple[str, int | str]], tuple[SourceCacheKey, str]] = OrderedDict()
        self._bytes = 0
        self._peak_bytes = 0
        self._hits = 0
        self._misses = 0
        self._stores = 0
        self._evictions = 0
        self._rejections = 0
        self._miss_reasons: Counter[str] = Counter()
        self._lock = threading.RLock()

    def _remember(self, identity, key: SourceCacheKey, state: str) -> None:
        self._known[identity] = (key, state)
        self._known.move_to_end(identity)
        while len(self._known) > _KNOWN_LIMIT:
            self._known.popitem(last=False)

    @staticmethod
    def _changed_reason(previous: SourceCacheKey, current: SourceCacheKey) -> str:
        if previous.original_sha256 != current.original_sha256:
            return "source_changed"
        if previous.converted_sha256 != current.converted_sha256:
            return "converted_changed"
        if previous.transform != current.transform:
            return "transform_changed"
        if previous.parser != current.parser:
            return "parser_changed"
        if previous.rules != current.rules:
            return "rules_changed"
        return "missing"

    def lookup(self, key: SourceCacheKey) -> tuple[Any | None, str | None]:
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                self._entries.move_to_end(key)
                self._hits += 1
                self._remember(key.identity(), key, "present")
                return entry.value, None
            self._misses += 1
            known = self._known.get(key.identity())
            if known is None:
                reason = "cold"
            else:
                previous, state = known
                reason = (
                    self._changed_reason(previous, key)
                    if previous != key else
                    state if state in {"evicted", "rejected", "cleared"} else "missing"
                )
            self._miss_reasons[reason] += 1
            return None, reason

    def get(self, key: SourceCacheKey) -> Any | None:
        return self.lookup(key)[0]

    def put(self, key: SourceCacheKey, value: Any, *, nbytes: int | None = None) -> bool:
        size = estimate_nbytes(value) if nbytes is None else int(nbytes)
        if size < 0:
            raise ValueError("nbytes must be non-negative")
        with self._lock:
            identity = key.identity()
            if size > self.max_bytes or self.max_bytes == 0:
                self._rejections += 1
                self._remember(identity, key, "rejected")
                return False
            previous = self._entries.pop(key, None)
            if previous is not None:
                self._bytes -= previous.nbytes
            while self._entries and self._bytes + size > self.max_bytes:
                old_key, old_entry = self._entries.popitem(last=False)
                self._bytes -= old_entry.nbytes
                self._evictions += 1
                old_identity = old_key.identity()
                if known := self._known.get(old_identity):
                    if known[0] == old_key:
                        self._known[old_identity] = (old_key, "evicted")
                    self._known.move_to_end(old_identity)
            self._entries[key] = _Entry(value, size)
            self._entries.move_to_end(key)
            self._bytes += size
            self._peak_bytes = max(self._peak_bytes, self._bytes)
            self._stores += 1
            self._remember(identity, key, "present")
            return True

    def clear(self) -> None:
        with self._lock:
            for key in self._entries:
                identity = key.identity()
                if known := self._known.get(identity):
                    if known[0] == key:
                        self._known[identity] = (key, "cleared")
            self._entries.clear()
            self._bytes = 0

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return dict(
                max_bytes=self.max_bytes,
                bytes=self._bytes,
                peak_bytes=self._peak_bytes,
                entries=len(self._entries),
                hits=self._hits,
                misses=self._misses,
                stores=self._stores,
                evictions=self._evictions,
                rejections=self._rejections,
                miss_reasons=dict(self._miss_reasons),
            )


def stats_delta(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    reasons = Counter(after.get("miss_reasons", {}))
    reasons.subtract(before.get("miss_reasons", {}))
    return dict(
        max_bytes=after["max_bytes"],
        bytes=after["bytes"],
        peak_bytes=after["peak_bytes"],
        entries=after["entries"],
        hits=after["hits"] - before["hits"],
        misses=after["misses"] - before["misses"],
        stores=after["stores"] - before["stores"],
        evictions=after["evictions"] - before["evictions"],
        rejections=after["rejections"] - before["rejections"],
        miss_reasons={key: value for key, value in sorted(reasons.items()) if value},
    )
