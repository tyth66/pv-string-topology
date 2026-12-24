"""Objective source inventory for drawing review, replay and publication."""
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

import pymupdf

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.extract.sources import load_dxf_document


def _layouts(path):
    from ezdxf import bbox

    document, _ = load_dxf_document(path)
    unit = {1: "in", 2: "ft", 4: "mm", 5: "cm", 6: "m"}.get(document.units, "drawing_unit")
    for layout in document.layouts:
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
        yield dict(layout=layout.name, drawing_unit=unit, bbox=bounds)


@dataclass(frozen=True)
class DrawingInventory:
    inventory_id: str
    hashes: dict[str, str]
    filenames: dict[str, str]
    originals: dict[str, bytes] = field(repr=False)
    layouts: dict[str, Path] = field(repr=False)
    _units: dict[str, dict] = field(repr=False)

    parent_version: str | None = None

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
        for key, (filename, data, cad_path) in sources.items():
            originals[key] = data
            hashes[key] = sha256(data).hexdigest()
            filenames[key] = filename
            prefix = "" if key == "main" else key + "-"
            if cad_path is not None:
                layouts[key] = cad_path
                converted[key] = sha256(cad_path.read_bytes()).hexdigest()
                for index, row in enumerate(_layouts(cad_path), 1):
                    name = f"{prefix}L{index}"
                    units[name] = dict(unit_id=name, source_id=key, **row)
            else:
                with pymupdf.open(stream=data, filetype="pdf") as pdf:
                    for index, page in enumerate(pdf, 1):
                        name = f"{prefix}U{index}"
                        units[name] = dict(unit_id=name, source_id=key, page=index, bbox=list(page.rect),
                                           rotation_deg=page.rotation)
        digest = hashes["main"] if len(sources) == 1 and not layouts else fingerprint(
            dict(hashes=hashes, converted=converted, filenames=filenames))
        return cls(digest, hashes, filenames, originals, layouts, units)

    def units(self):
        return self._units

    def manifest(self):
        return dict(inventory_id=self.inventory_id, files=self.filenames, units=list(self.units().values()))
