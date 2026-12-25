"""Observe CAD layouts from one loaded original while preloading layout evidence bounds."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from hashlib import sha256
from struct import pack, unpack_from
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from pv_topology.engineering import cad, cad_access, cad_wiring
from . import source_cache


@dataclass(frozen=True)
class CadUnitObservation(source_cache.LayoutObservation):
    """Compact CAD observations for one inventory layout unit."""

    unit_id: str
    source_id: str
    layout: str
    access: cad_access.CadAccessObservation
    wiring: cad_wiring.CadWiringObservation
    occurrences: tuple[bytes, ...]
    degenerate_projections: tuple[dict, ...]

    def extent(self, handle: str):
        if not handle.startswith("cad:"):
            return self.bounds.get(handle)
        key = sha256(handle.encode()).digest()
        index = bisect_left(self.occurrences, key)
        if index == len(self.occurrences) or not self.occurrences[index].startswith(key):
            return None
        if index + 1 < len(self.occurrences) and self.occurrences[index + 1].startswith(key):
            return None
        return unpack_from(">4d", self.occurrences[index], len(key))



def _selected_units(
    context: Any,
    units: Mapping[str, Mapping[str, Any]] | Iterable[Mapping[str, Any]] | None,
) -> list[tuple[str, Mapping[str, Any]]]:
    if units is None:
        values = context.units().values()
        return [(str(source["unit_id"]), source) for source in values
                if source.get("unit_id") is not None and "layout" in source]
    if isinstance(units, Mapping):
        selected = []
        for key, source in units.items():
            unit_id = str(source.get("unit_id", key))
            if "layout" in source:
                selected.append((unit_id, source))
        return selected
    return [(str(source["unit_id"]), source) for source in units
            if source.get("unit_id") is not None and "layout" in source]


def observe_cad_units(
    context: Any,
    units: Mapping[str, Mapping[str, Any]] | Iterable[Mapping[str, Any]] | None = None,
    *,
    task_id: Any = None,
    cache: source_cache.SourceCache | None = None,
    rules: str | None = None,
) -> dict[str, CadUnitObservation]:
    """Read each CAD source once and retain only compact table/route observations."""
    selected = _selected_units(context, units)
    by_source: dict[str, list[tuple[str, Mapping[str, Any]]]] = defaultdict(list)
    result: dict[str, CadUnitObservation] = {}
    for unit_id, source in selected:
        if cache is not None:
            key = source_cache.source_cache_key(context, source, task_id=task_id, rules=rules)
            existing = cache.get(key)
            if isinstance(existing, CadUnitObservation):
                result[unit_id] = existing
                continue
        source_id = source.get("source_id")
        if source_id is None:
            raise ValueError(f"CAD unit {unit_id!r} has no source_id")
        by_source[str(source_id)].append((unit_id, source))

    for source_id, source_units in sorted(by_source.items()):
        path = context.layouts[source_id]
        with source_cache.open_dxf_document(path) as (document, _):
            for unit_id, source in source_units:
                layout = str(source["layout"])
                layout_observation = source_cache.build_layout_observation(
                    path, layout, document=document,
                )
                scene = cad.scene_from_document(
                    document,
                    layout,
                    unit=source.get("drawing_unit"),
                    source_id=source_id,
                    source_sha256=context.hashes.get(source_id),
                    converted_sha256=context.converted.get(source_id),
                )
                access_observation = cad_access.observe_access(scene)
                wiring_observation = cad_wiring.observe_wiring(scene)
                result[unit_id] = CadUnitObservation(
                    bounds=layout_observation.bounds,
                    degenerate_projections=scene.degenerate_projections,
                    occurrences=tuple(sorted(
                        sha256(item["occurrence_id"].encode()).digest() + pack(">4d", *item["bbox"])
                        for item in scene.primitives
                    )),
                    unit_id=unit_id,
                    source_id=source_id,
                    layout=layout,
                    access=access_observation,
                    wiring=wiring_observation,
                )
                if cache is not None:
                    key = source_cache.source_cache_key(context, source, task_id=task_id, rules=rules)
                    cache.put(key, result[unit_id])
    return {uid: result[uid] for uid, _ in selected}
