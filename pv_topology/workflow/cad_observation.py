"""Observe CAD layouts from one loaded original while preloading layout evidence bounds."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from hashlib import sha256
from struct import pack, unpack_from
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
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
    devices: dict
    occurrences: bytes
    degenerate_projections: tuple[dict, ...]
    source_model_units: tuple[str, ...] = ()

    def extent(self, handle: str):
        if not handle.startswith("cad:"):
            return self.bounds.get(handle)
        key = sha256(handle.encode()).digest()
        # Each sorted record holds the SHA-256 of one occurrence and its four doubles.
        data = self.occurrences
        records = range(0, len(data), 64)
        offset = 64 * bisect_left(records, key, key=lambda start: data[start:start + 32])
        if not data.startswith(key, offset) or data.startswith(key, offset + 64):
            return None
        return unpack_from(">4d", data, offset + 32)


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
    from pv_topology.tools.cad_devices import observe_devices

    selected = _selected_units(context, units)
    by_source: dict[str, list[tuple[str, Mapping[str, Any]]]] = defaultdict(list)
    result: dict[str, CadUnitObservation] = {}
    for unit_id, source in selected:
        source_id = source.get("source_id")
        if source_id is None:
            raise ValueError(f"CAD unit {unit_id!r} has no source_id")
        by_source[str(source_id)].append((unit_id, source))

    for source_id, source_units in by_source.items():
        models = tuple(unit for unit, src in source_units if src["layout"].lower() == "model")
        pending = []
        for unit_id, source in source_units:
            if cache is not None:
                key = source_cache.source_cache_key(context, source, task_id=task_id, rules=rules)
                cached = cache.get(key)
                if isinstance(cached, CadUnitObservation) and (
                    unit_id in models or cached.source_model_units == models
                ):
                    result[unit_id] = cached
                    continue
            pending.append((unit_id, source))
        if not pending:
            continue
        # Rebuild just the native identity set when a paper layout was evicted
        # but Model is still cached. Identity includes the full INSERT chain.
        needed = [(u, src) for u, src in source_units if u in models] + [
            (u, src) for u, src in pending if u not in models
        ]
        covered: set[tuple[str, tuple[str, ...]]] = set()
        path = context.layouts[source_id]
        with source_cache.open_dxf_document(path) as (document, _):
            for unit_id, source in needed:
                layout = str(source["layout"])
                scene = cad.scene_from_document(
                    document,
                    layout,
                    unit=source.get("drawing_unit"),
                    source_id=source_id,
                    source_sha256=context.hashes.get(source_id),
                    converted_sha256=context.converted.get(source_id),
                )
                observation_scene = scene
                if unit_id in models:
                    covered.update((p["entity_id"], tuple(p["insert_handles"])) for p in scene.primitives)
                    if unit_id in result:
                        continue
                elif covered:
                    observation_scene = replace(scene, primitives=[
                        p for p in scene.primitives if p["source"] != "viewport_modelspace"
                        or (p["entity_id"], tuple(p["insert_handles"])) not in covered
                    ])
                layout_observation = source_cache.build_layout_observation(path, layout, document=document)
                access_observation = cad_access.observe_access(observation_scene)
                access_occurrences = {
                    str(occurrence_id)
                    for table in access_observation.tables
                    for occurrence_id in table.evidence.get("occurrence_ids", ())
                }
                wiring_scene = observation_scene
                if access_occurrences:
                    wiring_scene = replace(observation_scene, primitives=[
                        primitive for primitive in observation_scene.primitives
                        if str(primitive["occurrence_id"]) not in access_occurrences
                    ])
                wiring_observation = cad_wiring.observe_wiring(wiring_scene, tables=access_observation.tables)
                result[unit_id] = CadUnitObservation(
                    bounds=layout_observation.bounds,
                    degenerate_projections=scene.degenerate_projections,
                    occurrences=b"".join(sorted(
                        sha256(item["occurrence_id"].encode()).digest() + pack(">4d", *item["bbox"])
                        for item in scene.primitives
                    )),
                    unit_id=unit_id,
                    source_id=source_id,
                    layout=layout,
                    access=access_observation,
                    wiring=wiring_observation,
                    devices=observe_devices(document.layout(layout)),
                    source_model_units=() if unit_id in models else models,
                )
                if cache is not None:
                    key = source_cache.source_cache_key(context, source, task_id=task_id, rules=rules)
                    cache.put(key, result[unit_id])
    return {uid: result[uid] for uid, _ in selected}
