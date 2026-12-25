"""Sandbox unit locator, source views, coordinates and diagnostic comparison."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from io import BytesIO
import json
from math import isfinite, sqrt
from pathlib import Path
from typing import Any, Iterable

import pymupdf
from PIL import Image

from pv_topology.extract.sources import load_pdf_page

from . import cad


PDF_MAX_PIXELS = 4_000_000


class InventoryError(ValueError):
    """The sandbox inventory cannot locate a requested unit."""


@dataclass(frozen=True)
class UnitRecord:
    unit_id: str
    path: Path
    source_ref: dict[str, Any]


@dataclass(frozen=True)
class AffineTransform:
    """Invertible mapping between source coordinates and raster pixels."""

    matrix: list[list[float]]
    inverse: list[list[float]]
    source_bounds: list[float]
    pixel_size: tuple[int, int]
    coordinate_frame: str
    unit: str
    rotation_deg: float

    def to_pixel(self, point: Iterable[float]) -> list[float]:
        return cad.map_point(self.matrix, point)

    def to_source(self, point: Iterable[float]) -> list[float]:
        return cad.map_point(self.inverse, point)

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_to_pixel": self.matrix,
            "pixel_to_source": self.inverse,
            "source_bounds": self.source_bounds,
            "pixel_size": list(self.pixel_size),
            "pixel_scale": [abs(self.matrix[0][0]), abs(self.matrix[1][1])],
            "coordinate_frame": self.coordinate_frame,
            "unit": self.unit,
            "rotation_deg": self.rotation_deg,
        }


@dataclass(frozen=True)
class RenderedView:
    """PNG bytes and metadata for one source or diagnostic view."""

    png: bytes
    meta: dict[str, Any]

    @property
    def width(self) -> int:
        return int(self.meta["width"])

    @property
    def height(self) -> int:
        return int(self.meta["height"])

    @property
    def transform(self) -> AffineTransform:
        transform = self.meta["transform"]
        return AffineTransform(
            matrix=deepcopy(transform["source_to_pixel"]),
            inverse=deepcopy(transform["pixel_to_source"]),
            source_bounds=list(transform["source_bounds"]),
            pixel_size=tuple(transform["pixel_size"]),
            coordinate_frame=transform["coordinate_frame"],
            unit=transform["unit"],
            rotation_deg=float(transform["rotation_deg"]),
        )

    def save(self, path: str | Path) -> Path:
        destination = Path(path)
        destination.write_bytes(self.png)
        return destination


class Workspace:
    """Unit inventory loaded from a relocated sandbox path."""

    def __init__(self, inventory: str | Path = "/inputs/inventory.json"):
        self.inventory_path = Path(inventory).resolve()
        try:
            loaded = json.loads(self.inventory_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise InventoryError(f"Cannot read inventory {self.inventory_path}: {error}") from error
        units = loaded.get("units") if isinstance(loaded, dict) else None
        if not isinstance(units, list):
            raise InventoryError(f"Inventory {self.inventory_path} needs a units array")
        self._records: dict[str, UnitRecord] = {}
        for item in units:
            if not isinstance(item, dict):
                raise InventoryError("Each inventory unit must be an object")
            unit_id, path, source_ref = item.get("unit_id"), item.get("path"), item.get("source_ref")
            if not isinstance(unit_id, str) or not unit_id or unit_id in self._records:
                raise InventoryError(f"Invalid or duplicate unit_id: {unit_id!r}")
            if not isinstance(path, str) or not Path(path).is_absolute():
                raise InventoryError(f"Unit {unit_id} path must be an absolute sandbox path")
            if not isinstance(source_ref, dict):
                raise InventoryError(f"Unit {unit_id} needs a source_ref object")
            self._records[unit_id] = UnitRecord(unit_id, Path(path), deepcopy(source_ref))

    def unit_ids(self) -> list[str]:
        return list(self._records)

    def page(self, unit_id: str) -> Page:
        if unit_id not in self._records:
            available = ", ".join(self._records) or "<none>"
            files = "; ".join(f"{key}: {record.path}" for key, record in self._records.items()) or "<none>"
            first = next(iter(self._records), None)
            if first:
                suggestion = f'workspace.page("{first}", inventory="{self.inventory_path}")'
            else:
                suggestion = f"fix the units array in {self.inventory_path}"
            raise InventoryError(
                f"Unknown unit_id {unit_id!r}. Available IDs: {available}. Source files: {files}. Next call: {suggestion}"
            )
        return Page(self, self._records[unit_id])


def page(unit_id: str, inventory: str | Path = "/inputs/inventory.json") -> Page:
    """Locate one unit from the sandbox inventory."""
    return Workspace(inventory).page(unit_id)


def _scale(scale: float) -> float:
    if not isinstance(scale, (int, float)) or isinstance(scale, bool) or not isfinite(scale) or scale <= 0:
        raise ValueError("Expected a positive finite render scale")
    return float(scale)


def _bounds(bounds: Iterable[float]) -> list[float]:
    values = list(bounds)
    if len(values) != 4 or any(not isinstance(value, (int, float)) or not isfinite(value) for value in values):
        raise ValueError("Expected finite bounds [xmin, ymin, xmax, ymax]")
    result = [float(value) for value in values]
    if result[0] >= result[2] or result[1] >= result[3]:
        raise ValueError("Bounds must have xmin < xmax and ymin < ymax")
    return result


def _intersect(bounds: list[float], outer: list[float]) -> list[float]:
    result = [max(bounds[0], outer[0]), max(bounds[1], outer[1]),
              min(bounds[2], outer[2]), min(bounds[3], outer[3])]
    if result[0] >= result[2] or result[1] >= result[3]:
        raise ValueError(f"Bounds {bounds} do not intersect {outer}")
    return result


def _hits(left: list[float] | tuple[float, ...], right: list[float]) -> bool:
    return not (left[2] < right[0] or left[0] > right[2] or left[3] < right[1] or left[1] > right[3])


def _pdf_scale(rect: pymupdf.Rect, scale: float) -> float:
    target = min(scale, sqrt(PDF_MAX_PIXELS / max(rect.width * rect.height, 1e-12)))
    pixel_rect = (rect * pymupdf.Matrix(target, target)).irect
    return target if pixel_rect.width * pixel_rect.height <= PDF_MAX_PIXELS else target * 0.999


class Page:
    """One PDF page or CAD layout from the inventory."""

    def __init__(self, workspace: Workspace, record: UnitRecord):
        self.unit_id = record.unit_id
        self.path = record.path
        self.source_ref = record.source_ref
        if not self.path.is_file():
            raise FileNotFoundError(f"Unit {self.unit_id} source file does not exist: {self.path}")
        suffix = self.path.suffix.lower()
        self.page_number: int | None = None
        self.layout_name: str | None = None
        if "page" in self.source_ref or suffix == ".pdf":
            self.kind = "pdf"
            self.page_number = int(self.source_ref.get("page", 1))
            info = load_pdf_page(self.path, self.page_number, detailed=False)
            self._bounds = [float(value) for value in info["display_bbox_pt"]]
            self.rotation_deg = float(info["rotation_degrees"])
            self.coordinate_frame = "pdf_display_pt"
            self.unit = "pt"
            self._scene: cad.CadScene | None = None
        elif "layout" in self.source_ref or suffix in {".dxf", ".dwg"}:
            self.kind = "cad"
            self.layout_name = str(self.source_ref.get("layout", "Model"))
            self._scene = cad.load_scene(
                self.path, self.layout_name, unit=self.source_ref.get("drawing_unit", self.source_ref.get("unit"))
            )
            self._bounds = list(self._scene.bounds)
            self.rotation_deg = 0.0
            self.coordinate_frame = "cad_wcs" if self.layout_name.lower() == "model" else "cad_layout"
            self.unit = self._scene.unit
        else:
            raise ValueError(
                f"Unit {self.unit_id} must identify a PDF page or CAD layout in source_ref and path"
            )

    @property
    def bounds(self) -> list[float]:
        return list(self._bounds)

    def _view_ref(self, bbox: list[float] | None = None) -> dict[str, Any]:
        result = deepcopy(self.source_ref)
        result.update(unit_id=self.unit_id, coordinate_frame=self.coordinate_frame)
        if bbox is not None:
            result["bbox"] = list(bbox)
        return result

    def _render_bounds(self, bounds: Iterable[float] | None) -> list[float]:
        if bounds is None:
            return list(self._bounds)
        selected = _bounds(bounds)
        return _intersect(selected, self._bounds) if self.kind == "pdf" else selected

    def _pdf_geometry(self, bounds: list[float], scale: float) -> tuple[pymupdf.Rect, pymupdf.Matrix, float,
                                                                     tuple[int, int], list[list[float]], list[list[float]]]:
        rect = pymupdf.Rect(bounds)
        effective = _pdf_scale(rect, scale)
        matrix = pymupdf.Matrix(effective, effective)
        pixel_rect = (rect * matrix).irect
        if pixel_rect.is_empty:
            raise ValueError("PDF crop is smaller than one pixel")
        width, height = int(pixel_rect.width), int(pixel_rect.height)
        forward = [[effective, 0.0, -float(pixel_rect.x0)],
                   [0.0, effective, -float(pixel_rect.y0)], [0.0, 0.0, 1.0]]
        inverse = [[1.0 / effective, 0.0, float(pixel_rect.x0) / effective],
                   [0.0, 1.0 / effective, float(pixel_rect.y0) / effective], [0.0, 0.0, 1.0]]
        return rect, matrix, effective, (width, height), forward, inverse

    def coordinate_transform(self, bounds: Iterable[float] | None = None, *, scale: float = 1.0) -> AffineTransform:
        """Return the exact source-to-pixel mapping used by ``render``."""
        requested = _scale(scale)
        selected = self._render_bounds(bounds)
        if self.kind == "pdf":
            _, _, effective, size, forward, inverse = self._pdf_geometry(selected, requested)
        else:
            assert self._scene is not None
            width_units, height_units = selected[2] - selected[0], selected[3] - selected[1]
            effective = min(requested, sqrt(cad.MAX_RENDER_PIXELS / (width_units * height_units)))
            width = max(1, int(round(width_units * effective)))
            height = max(1, int(round(height_units * effective)))
            sx, sy = width / width_units, height / height_units
            forward = [[sx, 0.0, -sx * selected[0]], [0.0, -sy, sy * selected[3]], [0.0, 0.0, 1.0]]
            inverse = cad.invert_affine(forward)
            size = (width, height)
        return AffineTransform(
            forward, inverse, selected, size, self.coordinate_frame, self.unit, self.rotation_deg
        )

    def to_pixel(self, point: Iterable[float], *, bounds: Iterable[float] | None = None,
                 scale: float = 1.0) -> list[float]:
        return self.coordinate_transform(bounds, scale=scale).to_pixel(point)

    def to_source(self, point: Iterable[float], *, bounds: Iterable[float] | None = None,
                  scale: float = 1.0) -> list[float]:
        return self.coordinate_transform(bounds, scale=scale).to_source(point)

    def convert_units(self, value: float, to_unit: str) -> float:
        if self.kind != "cad":
            raise ValueError("Unit conversion applies to CAD pages")
        return cad.convert_units(value, self.unit, to_unit)

    def render(self, bounds: Iterable[float] | None = None, *, scale: float = 1.0) -> RenderedView:
        """Render original pixels with crop, resolution and coordinate metadata."""
        requested = _scale(scale)
        selected = self._render_bounds(bounds)
        if self.kind == "pdf":
            assert self.page_number is not None
            rect, matrix, effective, size, forward, inverse = self._pdf_geometry(selected, requested)
            with pymupdf.open(self.path) as document:
                pixmap = document[self.page_number - 1].get_pixmap(
                    matrix=matrix, clip=rect, alpha=False, colorspace=pymupdf.csRGB
                )
                png = pixmap.tobytes("png")
            width, height = size
            can_cite = effective >= 1.0
        else:
            assert self._scene is not None
            rendered = cad.render_scene(self._scene, selected, requested)
            png, width, height = rendered["png"], rendered["width"], rendered["height"]
            effective, forward, inverse = rendered["effective_scale"], rendered["source_to_pixel"], rendered["pixel_to_source"]
            can_cite = True
        transform = AffineTransform(
            forward, inverse, selected, (width, height), self.coordinate_frame, self.unit, self.rotation_deg
        )
        return RenderedView(
            png,
            {
                "unit_id": self.unit_id,
                "source_ref": self._view_ref(selected),
                "bounds": list(selected),
                "scale": requested,
                "effective_scale": float(effective),
                "width": width,
                "height": height,
                "coordinate_frame": self.coordinate_frame,
                "unit": self.unit,
                "rotation_deg": self.rotation_deg,
                "transform": transform.as_dict(),
                "overlay": False,
                "can_cite": can_cite,
                "receipt": None,
                "evidence_kind": "original_render",
            },
        )

    def _pdf_primitives(self, bounds: list[float], kinds: set[str] | None,
                        layers: set[str] | None) -> list[dict[str, Any]]:
        selected_kinds = kinds or {"path", "text"}
        data = load_pdf_page(self.path, self.page_number, detailed=True)
        result = []
        for path in data["paths"]:
            if layers and path.get("layer") not in layers:
                continue
            closed = bool(path.get("close_path")) or any(item[0] == "re" for item in path["items"])
            semantic = {"path", "outline"} if closed else {"path"}
            if not selected_kinds.intersection(semantic) or not _hits(path["bbox_pt"], bounds):
                continue
            points: list[list[float]] = []
            for item in path["items"]:
                if item[0] == "re":
                    x0, y0, x1, y1 = item[1]
                    points.extend([[x0, y0], [x1, y0], [x1, y1], [x0, y1]])
                else:
                    points.extend(item[1:])
            result.append({
                "id": f"pdf:{self.page_number}:path:{path['seqno']}",
                "kind": "outline" if closed else "path",
                "kinds": sorted(semantic),
                "seqno": path["seqno"],
                "layer": path.get("layer"),
                "type": path.get("type"),
                "bbox": path["bbox_pt"],
                "points": points,
                "items": path["items"],
                "closed": closed,
                "fill": path.get("fill"),
                "stroke": path.get("stroke"),
                "source_ref": self._view_ref(path["bbox_pt"]),
            })
        if "text" in selected_kinds:
            for index, word in enumerate(data["words"]):
                bbox = word["bbox_pt"]
                if not _hits(bbox, bounds):
                    continue
                result.append({
                    "id": f"pdf:{self.page_number}:text:{index}",
                    "kind": "text",
                    "kinds": ["text"],
                    "text": word["text"],
                    "bbox": bbox,
                    "points": [[bbox[0], bbox[1]], [bbox[2], bbox[3]]],
                    "source_ref": self._view_ref(bbox),
                })
        return result

    def primitives(self, bounds: Iterable[float] | None = None, *, kinds: Iterable[str] | None = None,
                   layers: Iterable[str] | None = None) -> list[dict[str, Any]]:
        """Return source primitives in the displayed frame used by ``render``."""
        selected = self._render_bounds(bounds)
        selected_kinds = set(kinds) if kinds is not None else None
        selected_layers = set(layers) if layers is not None else None
        if self.kind == "pdf":
            return self._pdf_primitives(selected, selected_kinds, selected_layers)
        assert self._scene is not None
        return [
            {**deepcopy(primitive), "source_ref": self._view_ref(primitive["bbox"])}
            for primitive in cad.filter_primitives(
                self._scene, bounds=selected, kinds=selected_kinds, layers=selected_layers
            )
        ]

    def investigate(self, bounds: Iterable[float], *, scale: float = 1.0) -> dict[str, Any]:
        """Inspect competing paths before clipping. The comparison cannot serve as source evidence."""
        from . import access, wiring

        area = self._render_bounds(bounds)
        if self._scene is not None:
            return cad.local_evidence(self._scene, area, scale=scale)
        assert self.page_number is not None
        record = load_pdf_page(self.path, self.page_number, detailed=True)
        wires = wiring.inspect_record(record, self.page_number)
        routes = [asdict(r) for r in wires.routes if _hits(r.bbox, area)]
        unresolved = [asdict(r) for r in wires.unresolved if _hits(r.bbox, area)]
        rows = [asdict(r) for r in access.observe_record(record) if _hits(r.bbox, area)]
        contours = [r for r in wiring.contour_roles(record) if _hits(r["bbox"], area)]
        candidates = [dict(polyline=line, label=item["reason"]) for item in unresolved for line in item["polylines"]]
        comparison = self.compare(routes + candidates + rows, bounds=area, scale=scale, labels=False)
        return dict(unit_id=self.unit_id, bounds=area, comparison=comparison, routes=routes,
                    unresolved=unresolved, tables=rows, contours=contours)

    def overlay(self, data: Any = None, *, draft: Any = None, reference: Any = None,
                bounds: Iterable[float] | None = None, scale: float = 1.0,
                labels: bool = False, **features: Any) -> RenderedView:
        """Overlay arbitrary drafts or geometry; the result is diagnostic only."""
        from . import overlay as overlay_module

        base = self.render(bounds, scale=scale)
        sources = [value for value in (data, draft) if value is not None]
        if features:
            sources.append(features)
        current = draft if draft is not None else data if data is not None else features
        return overlay_module.render_overlay(
            base, self, sources, reference=reference, current=current, labels=labels
        )

    def compare(self, data: Any = None, *, draft: Any = None, reference: Any = None,
                bounds: Iterable[float] | None = None, scale: float = 1.0,
                labels: bool = True, **features: Any) -> RenderedView:
        """Return an original/overlay comparison that cannot be used as a receipt."""
        panel = self.overlay(
            data, draft=draft, reference=reference, bounds=bounds, scale=scale,
            labels=labels, **features
        )
        original = self.render(panel.meta["bounds"], scale=panel.meta["effective_scale"])
        left = Image.open(BytesIO(original.png)).convert("RGB")
        right = Image.open(BytesIO(panel.png)).convert("RGB")
        canvas = Image.new("RGB", (left.width + right.width, max(left.height, right.height)), "white")
        canvas.paste(left, (0, 0))
        canvas.paste(right, (left.width, 0))
        buffer = BytesIO()
        canvas.save(buffer, format="PNG")
        metadata = deepcopy(panel.meta)
        metadata.update(
            width=canvas.width,
            height=canvas.height,
            comparison=True,
            overlay=True,
            can_cite=False,
            receipt=None,
            evidence_kind="diagnostic_overlay",
            panels=[
                {"role": "source", "width": left.width, "height": left.height, "can_cite": original.meta["can_cite"]},
                {"role": "overlay", "width": right.width, "height": right.height, "can_cite": False},
            ],
        )
        return RenderedView(buffer.getvalue(), metadata)
