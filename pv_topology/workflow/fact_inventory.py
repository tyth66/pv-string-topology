"""Objective source inventory for drawing review, replay and publication."""
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Any

import pymupdf

from pv_topology.contracts.artifacts import fingerprint
from .source_cache import SourceCache, open_dxf_document


def layout_bounds(layout):
    from ezdxf import bbox

    extent = bbox.extents(layout, fast=True)
    if extent.has_data:
        low, high = extent.extmin, extent.extmax
        pad = max(extent.size.x, extent.size.y, 1) * .01
        bounds = [low.x - pad, low.y - pad, high.x + pad, high.y + pad]
    else:
        low, high = layout.dxf.limmin, layout.dxf.limmax
        if low.x >= high.x or low.y >= high.y:
            raise ValueError(f"Unknown CAD layout extent: {layout.name}")
        bounds = [low.x, low.y, high.x, high.y]
    return bounds


@lru_cache(maxsize=16)
def _layouts(path, converted_sha256):
    """Only immutable layout metadata is reusable. The caller hashes the current file on every pass."""
    with open_dxf_document(path) as (document, _):
        unit = {1: "in", 2: "ft", 4: "mm", 5: "cm", 6: "m"}.get(document.units, "drawing_unit")
        return tuple((layout.name, unit, tuple(layout_bounds(layout))) for layout in document.layouts)


@dataclass(frozen=True)
class DrawingInventory:
    inventory_id: str
    hashes: dict[str, str]
    filenames: dict[str, str]
    originals: dict[str, bytes] = field(repr=False)
    layouts: dict[str, Path] = field(repr=False)
    _units: dict[str, dict] = field(repr=False)

    parent_version: str | None = None
    converted: dict[str, str] = field(default_factory=dict, repr=False)
    _engine_ids: dict[str, str] = field(default_factory=dict, repr=False)
    source_cache: SourceCache = field(default_factory=SourceCache, repr=False, compare=False)

    def __reduce__(self):
        # Observations and their locks stay in the process that created them.
        return DrawingInventory, (self.inventory_id, self.hashes, self.filenames, self.originals,
                                  self.layouts, self._units, self.parent_version, self.converted, self._engine_ids)

    @property
    def source(self):
        return self.originals["main"]

    @classmethod
    def from_bytes(cls, source: bytes):
        return cls.from_sources({"main": ("drawing.pdf", source, None)})

    @classmethod
    def from_sources(cls, sources):
        originals = {}
        hashes = {}
        filenames = {}
        layouts = {}
        units = {}
        converted = {}
        engine_ids = {}
        reference_number = 0
        for key, (filename, data, cad_path) in sources.items():
            if key != "main":
                reference_number += 1
            originals[key] = data
            hashes[key] = sha256(data).hexdigest()
            filenames[key] = filename
            prefix = "" if key == "main" else f"ref{reference_number}-"
            if cad_path is not None:
                layouts[key] = cad_path
                converted[key] = sha256(cad_path.read_bytes()).hexdigest()
                for index, (layout, unit, bounds) in enumerate(_layouts(cad_path, converted[key]), 1):
                    name = f"{prefix}L{index}"
                    units[name] = dict(unit_id=name, source_id=key, layout=layout, drawing_unit=unit, bbox=list(bounds))
                    engine_ids[name] = name
            else:
                with pymupdf.open(stream=data, filetype="pdf") as pdf:
                    for index, page in enumerate(pdf, 1):
                        name = f"{prefix}U{index}"
                        units[name] = dict(unit_id=name, source_id=key, page=index, bbox=list(page.rect),
                                           rotation_deg=page.rotation)
                        engine_ids[name] = f"{prefix}P{index}"
        digest = hashes["main"] if len(sources) == 1 and not layouts else fingerprint(
            dict(hashes=hashes, converted=converted, filenames=filenames))
        return cls(digest, hashes, filenames, originals, layouts, units, converted=converted, _engine_ids=engine_ids)

    def units(self):
        return self._units

    def manifest(self):
        return dict(inventory_id=self.inventory_id, files=self.filenames, units=list(self.units().values()))

    def engine_unit_ids(self) -> dict[str, str]:
        """Return the inventory-derived mapping from public unit IDs to local engine IDs."""
        return dict(self._engine_ids)

    def resolve_unit_id(self, unit_id: Any) -> str | None:
        """Resolve either a public unit ID or a legacy engine alias to the public ID."""
        if not isinstance(unit_id, str):
            return None
        if unit_id in self._units:
            return unit_id
        return next((canonical for canonical, engine in self._engine_ids.items() if engine == unit_id), None)

    def engine_unit_id(self, unit_id: Any) -> str | None:
        canonical = self.resolve_unit_id(unit_id)
        return self._engine_ids.get(canonical) if canonical is not None else None

    def unit_info(self, unit_id: Any) -> dict | None:
        canonical = self.resolve_unit_id(unit_id)
        return self._units.get(canonical) if canonical is not None else None

    def unit_error(self, unit_id: Any, *, allowed=None, label: str = "unit_id") -> str:
        """Explain an unknown or out-of-scope unit with valid IDs and a usable next call."""
        if allowed is None:
            allowed_engines = set(self._engine_ids.values())
        else:
            allowed_engines = {
                self._engine_ids[canonical]
                for value in allowed
                if (canonical := self.resolve_unit_id(value)) is not None
            }
        valid = [
            canonical for canonical, engine in self._engine_ids.items()
            if engine in allowed_engines
        ]

        def describe(canonical):
            row = self._units[canonical]
            source_id = row.get("source_id")
            filename = self.filenames.get(source_id, "<unknown>") if isinstance(source_id, str) else "<unknown>"
            path = row.get("path") or "/inputs/" + filename
            if "page" in row:
                place = f"page {row['page']}"
            elif "layout" in row:
                place = f"layout {row['layout']}"
            else:
                place = "source"
            return f"{canonical} ({path}, {place})"

        available = "; ".join(describe(canonical) for canonical in valid) or "<none>"
        requested = self.resolve_unit_id(unit_id)
        next_unit = valid[0] if valid else None
        next_call = (
            f'view_unit(unit_id="{next_unit}") or drawing_facts(action="inventory")'
            if next_unit else 'drawing_facts(action="inventory")'
        )
        if requested is not None:
            return (
                f"{label} {unit_id!r} is outside assigned scope; it refers to {describe(requested)}. "
                f"Assigned units: {available}. Next call: {next_call}."
            )
        return f"Unknown {label} {unit_id!r}. Valid units: {available}. Next call: {next_call}."
