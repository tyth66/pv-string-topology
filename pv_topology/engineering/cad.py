"""CAD layout reading, nested-block transforms and raster review frames."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from io import BytesIO
from math import atan2, degrees, hypot, isclose, isfinite, sqrt, tau
from pathlib import Path
from typing import Any, Iterable

from ezdxf import bbox
from ezdxf import units as ezunits
from ezdxf.colors import aci2rgb
from ezdxf.math import Matrix44
from PIL import Image, ImageDraw, ImageFont

from pv_topology.extract.sources import load_dxf_document


MAX_RENDER_PIXELS = 8_000_000
CAD_SCENE_RULES = "cad-scene/3"

_UNIT_CODES: dict[int | str, int] = {0: 0}
for _unit in ezunits.InsertUnits:
    _UNIT_CODES[_unit.value] = _unit.value
    _UNIT_CODES[ezunits.unit_name(_unit.value).lower()] = _unit.value
    _symbol = ezunits.decode(_unit.value)
    if _symbol:
        _UNIT_CODES[_symbol] = _unit.value


def normalize_unit(value: int | str) -> str:
    """Return the short DXF unit name, for example ``mm`` or ``m``."""
    code = _unit_code(value)
    return ezunits.decode(code) or ezunits.unit_name(code).lower().replace(" ", "_")


def _unit_code(value: int | str) -> int:
    key = value.strip().lower() if isinstance(value, str) else value
    if key not in _UNIT_CODES:
        raise ValueError(f"Unsupported CAD unit: {value!r}")
    return _UNIT_CODES[key]


def convert_units(value: float, source: int | str, target: int | str) -> float:
    """Convert a CAD length between DXF codes or short unit names."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not isfinite(value):
        raise ValueError("CAD length must be a finite number")
    source_code = _unit_code(source)
    target_code = _unit_code(target)
    if source_code == target_code:
        return float(value)
    if source_code == 0 or target_code == 0:
        raise ValueError("Unitless CAD coordinates cannot be converted")
    return float(value) * ezunits.conversion_factor(source_code, target_code)


def map_point(matrix: list[list[float]], point: Iterable[float]) -> list[float]:
    x, y = point
    return [matrix[0][0] * x + matrix[0][1] * y + matrix[0][2],
            matrix[1][0] * x + matrix[1][1] * y + matrix[1][2]]


def invert_affine(matrix: list[list[float]]) -> list[list[float]]:
    inverse = _inverse(matrix)
    if inverse is None:
        raise ValueError("CAD block transform is not invertible")
    return inverse


def _inverse(matrix: list[list[float]]) -> list[list[float]] | None:
    a, b, tx = matrix[0]
    c, d, ty = matrix[1]
    determinant = a * d - b * c
    if abs(determinant) <= 1e-15:
        return None
    return [[d / determinant, -b / determinant, (b * ty - d * tx) / determinant],
            [-c / determinant, a / determinant, (c * tx - a * ty) / determinant],
            [0.0, 0.0, 1.0]]


def _matrix3(matrix: Matrix44) -> list[list[float]]:
    values = list(matrix)
    return [[values[0], values[4], values[12]], [values[1], values[5], values[13]], [0.0, 0.0, 1.0]]


def _transform(matrix: Matrix44, points: Iterable[Iterable[float]]) -> list[list[float]]:
    result = []
    for point in points:
        values = list(point)
        mapped = matrix.transform((values[0], values[1], values[2] if len(values) > 2 else 0.0))
        result.append([float(mapped[0]), float(mapped[1])])
    return result


def _bbox(points: list[list[float]]) -> list[float]:
    return [min(point[0] for point in points), min(point[1] for point in points),
            max(point[0] for point in points), max(point[1] for point in points)]


def _intersects(left: list[float], right: list[float]) -> bool:
    return not (left[2] < right[0] or left[0] > right[2] or left[3] < right[1] or left[1] > right[3])


def _color(document: Any, entity: Any, layer: str) -> str:
    true_color = entity.dxf.get("true_color")
    if true_color is not None:
        rgb = ((true_color >> 16) & 255, (true_color >> 8) & 255, true_color & 255)
    else:
        aci = entity.dxf.get("color", 256)
        if aci in (0, 256):
            aci = document.layers.get(layer).color if layer in document.layers else 7
        rgb = (0, 0, 0) if aci in (0, 256, 7) else aci2rgb(aci)
    return "#" + "".join(f"{max(0, min(255, value)):02x}" for value in rgb)


def _local_geometry(entity: Any) -> tuple[list[list[float]], list[str], bool, dict[str, Any]]:
    kind = entity.dxftype()
    extra: dict[str, Any] = {}
    if kind == "LINE":
        points = [[float(entity.dxf.start.x), float(entity.dxf.start.y)],
                  [float(entity.dxf.end.x), float(entity.dxf.end.y)]]
        return points, ["path"], False, extra
    if kind == "LWPOLYLINE":
        points = [[float(point[0]), float(point[1])] for point in entity.vertices_in_wcs()]
        closed = bool(entity.closed) or (
            len(points) >= 4 and isclose(points[0][0], points[-1][0], abs_tol=1e-9)
            and isclose(points[0][1], points[-1][1], abs_tol=1e-9)
        )
        return points, ["path", "outline"] if closed else ["path"], closed, extra
    if kind == "POLYLINE":
        points = [[float(point[0]), float(point[1])] for point in entity.points_in_wcs()]
        closed = bool(entity.is_closed) or (
            len(points) >= 4 and isclose(points[0][0], points[-1][0], abs_tol=1e-9)
            and isclose(points[0][1], points[-1][1], abs_tol=1e-9)
        )
        return points, ["path", "outline"] if closed else ["path"], closed, extra
    if kind in {"CIRCLE", "ARC", "ELLIPSE", "SPLINE"}:
        extent = bbox.extents([entity], fast=True)
        tolerance = max(extent.size.x, extent.size.y, 1.0) * 0.01 if extent.has_data else 0.01
        points = [[float(point.x), float(point.y)] for point in entity.flattening(tolerance)]
        closed = kind == "CIRCLE" or (kind == "ELLIPSE" and isclose(entity.construction_tool().param_span, tau))
        return points, ["path", "outline"] if closed else ["path"], closed, extra
    if kind == "POINT":
        point = entity.ocs().to_wcs(entity.dxf.location)
        return [[float(point.x), float(point.y)]], ["point"], False, extra
    if kind in {"TEXT", "MTEXT"}:
        if kind == "MTEXT":
            point = entity.dxf.insert
            height, rotation = entity.dxf.char_height, entity.dxf.get("rotation", 0.0)
        else:
            _, first, _ = entity.get_placement()
            point = entity.ocs().to_wcs(first)
            height, rotation = entity.dxf.height, entity.dxf.rotation
        extra.update(text=entity.plain_text(), height=float(height), rotation_deg=float(rotation))
        extent = bbox.extents([entity], fast=True)
        if extent.has_data:
            extra["_bbox_points"] = [
                [float(extent.extmin.x), float(extent.extmin.y)],
                [float(extent.extmin.x), float(extent.extmax.y)],
                [float(extent.extmax.x), float(extent.extmin.y)],
                [float(extent.extmax.x), float(extent.extmax.y)],
            ]
        return [[float(point.x), float(point.y)]], ["text"], False, extra
    extent = bbox.extents([entity], fast=True)
    if not extent.has_data:
        return [], [], False, extra
    x0, y0, x1, y1 = extent.extmin.x, extent.extmin.y, extent.extmax.x, extent.extmax.y
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]], ["path", "outline"], True, extra


def _primitive(
    document: Any,
    entity: Any,
    matrix: Matrix44,
    *,
    layer: str,
    block_path: tuple[str, ...],
    insert_handles: tuple[str, ...],
    clip: list[float] | None,
    viewport: dict[str, Any] | None,
    source_id: str,
    view_id: str,
    instance_id: str,
    source: str,
) -> dict[str, Any] | None:
    local_points, kinds, closed, extra = _local_geometry(entity)
    if not local_points:
        return None
    points = _transform(matrix, local_points)
    if closed and len(points) > 1 and points[0] != points[-1]:
        points.append(points[0])
    bounds_points = extra.pop("_bbox_points", None)
    primitive_bbox = _bbox(_transform(matrix, bounds_points)) if bounds_points else _bbox(points)
    if clip is not None and not _intersects(primitive_bbox, clip):
        return None
    local_to_unit = _matrix3(matrix)
    unit_to_local = _inverse(local_to_unit)
    effective_layer = entity.dxf.layer if entity.dxf.layer != "0" else layer
    if "text" in extra:
        a, b = local_to_unit[0][0], local_to_unit[0][1]
        c, d = local_to_unit[1][0], local_to_unit[1][1]
        extra["rotation_deg"] = float(extra["rotation_deg"]) + degrees(atan2(c, a))
        extra["height"] = float(extra["height"]) * hypot(b, d)
    entity_id = f"cad:{entity.dxf.handle}"
    occurrence_id = (
        f"cad:{source_id}:{view_id}:{instance_id}:{entity.dxf.handle}:"
        + "/".join(insert_handles)
    )
    primitive = {
        "id": entity_id,
        "entity_id": entity_id,
        "instance_id": instance_id,
        "view_id": view_id,
        "occurrence_id": occurrence_id,
        "source": source,
        "kind": "outline" if "outline" in kinds else kinds[0],
        "kinds": kinds,
        "entity_type": entity.dxftype(),
        "handle": entity.dxf.handle,
        "layer": effective_layer,
        "color": _color(document, entity, effective_layer),
        "bbox": primitive_bbox,
        "points": points,
        "local_points": local_points,
        "closed": closed,
        "block_path": list(block_path),
        "insert_handles": list(insert_handles),
        "local_to_unit": local_to_unit,
        "unit_to_local": unit_to_local,
        "transform": local_to_unit,
        "inverse_transform": unit_to_local,
        **extra,
    }
    if clip is not None:
        primitive["clip"] = list(clip)
    if viewport is not None:
        primitive["viewport"] = dict(viewport)
    return primitive


def _walk(
    document: Any,
    entities: Iterable[Any],
    parent: Matrix44,
    *,
    layer: str | None = None,
    block_path: tuple[str, ...] = (),
    insert_handles: tuple[str, ...] = (),
    block_stack: tuple[str, ...] = (),
    clip: list[float] | None = None,
    viewport: dict[str, Any] | None = None,
    source_id: str = "main",
    view_id: str = "model",
    instance_id: str | None = None,
    source: str = "modelspace",
) -> Iterable[dict[str, Any]]:
    for entity in entities:
        if entity.dxftype() == "INSERT":
            name = entity.dxf.name
            if name in block_stack:
                raise ValueError(f"Recursive CAD block reference: {' -> '.join((*block_stack, name))}")
            block = document.blocks.get(name)
            if block is None:
                raise ValueError(f"Missing CAD block definition: {name}")
            if getattr(block.block, "is_xref", False) and len(block) == 0:
                raise ValueError(f"Unresolved external CAD reference: {name}")
            child_layer = entity.dxf.layer if entity.dxf.layer != "0" else layer
            yield from _walk(
                document,
                block,
                entity.matrix44() @ parent,
                layer=child_layer,
                block_path=(*block_path, name),
                insert_handles=(*insert_handles, entity.dxf.handle),
                block_stack=(*block_stack, name),
                clip=clip,
                viewport=viewport,
                source_id=source_id,
                view_id=view_id,
                instance_id=instance_id or f"cad:instance:{entity.dxf.handle}",
                source=source,
            )
            continue
        if entity.dxftype() == "VIEWPORT":
            continue
        primitive = _primitive(
            document,
            entity,
            parent,
            layer=layer or entity.dxf.layer,
            block_path=block_path,
            insert_handles=insert_handles,
            clip=clip,
            viewport=viewport,
            source_id=source_id,
            view_id=view_id,
            instance_id=instance_id or f"cad:instance:{entity.dxf.handle}",
            source=source,
        )
        if primitive is not None:
            yield primitive


def _viewport_rect(viewport: Any) -> list[float]:
    center = viewport.dxf.center
    width, height = float(viewport.dxf.width), float(viewport.dxf.height)
    return [center.x - width / 2, center.y - height / 2, center.x + width / 2, center.y + height / 2]


def _viewports(layout: Any) -> list[Any]:
    return [item for item in layout.query("VIEWPORT")
            if item.dxf.get("id", 0) != 1 and item.dxf.status >= 0 and item.is_top_view
            and item.dxf.width > 0 and item.dxf.height > 0 and item.get_scale() > 0]


@dataclass(frozen=True)
class CadScene:
    layout: str
    unit: str
    bounds: list[float]
    primitives: list[dict[str, Any]]
    source_id: str = "main"
    source_sha256: str | None = None
    converted_sha256: str | None = None
    rules: str = CAD_SCENE_RULES
    degenerate_projections: tuple[dict[str, Any], ...] = ()


def scene_from_document(
    document: Any,
    layout: str = "Model",
    *,
    unit: int | str | None = None,
    source_id: str = "main",
    source_sha256: str | None = None,
    converted_sha256: str | None = None,
) -> CadScene:
    """Expand one already-loaded DXF document into an identity-preserving scene."""
    model = layout.lower() == "model"
    if not model and layout not in document.layouts:
        raise ValueError(f"Unknown CAD layout {layout!r}; available: {[item.name for item in document.layouts]}")
    identity = Matrix44()
    primitives: list[dict[str, Any]] = []
    extent_boxes: list[list[float]] = []
    layout_view = f"{source_id}:model" if model else f"{source_id}:layout:{layout}"
    if model:
        primitives.extend(_walk(
            document, document.modelspace(), identity,
            source_id=source_id, view_id=layout_view, source="modelspace",
        ))
    else:
        paper = document.layouts.get(layout)
        primitives.extend(_walk(
            document, paper, identity,
            source_id=source_id, view_id=layout_view, source="layout",
        ))
        for viewport in _viewports(paper):
            rectangle = _viewport_rect(viewport)
            extent_boxes.append(rectangle)
            descriptor = {"handle": viewport.dxf.handle, "scale": float(viewport.get_scale()), "bounds": rectangle}
            viewport_view = f"{layout_view}:viewport:{viewport.dxf.handle}"
            primitives.extend(_walk(
                document, document.modelspace(), viewport.get_transformation_matrix(),
                clip=rectangle, viewport=descriptor,
                source_id=source_id, view_id=viewport_view, source="viewport_modelspace",
            ))
    # Edge-on 3D blocks can collapse onto a line in this view. Keep their locations
    # for investigation without treating the collapsed geometry as a wire.
    degenerate = tuple(
        {key: item[key] for key in ("occurrence_id", "handle", "block_path", "bbox", "local_to_unit")}
        for item in primitives if item["unit_to_local"] is None
    )
    if degenerate:
        primitives = [item for item in primitives if item["unit_to_local"] is not None]
    boxes = [primitive["bbox"] for primitive in primitives] + extent_boxes
    if boxes:
        bounds = [min(item[0] for item in boxes), min(item[1] for item in boxes),
                  max(item[2] for item in boxes), max(item[3] for item in boxes)]
        pad = max(bounds[2] - bounds[0], bounds[3] - bounds[1], 1.0) * 0.01
        bounds = [bounds[0] - pad, bounds[1] - pad, bounds[2] + pad, bounds[3] + pad]
    else:
        bounds = [0.0, 0.0, 1.0, 1.0]
    return CadScene(
        layout,
        normalize_unit(document.units if unit is None or unit == "drawing_unit" else unit),
        bounds,
        primitives,
        source_id=source_id,
        source_sha256=source_sha256,
        converted_sha256=converted_sha256,
        rules=CAD_SCENE_RULES,
        degenerate_projections=degenerate,
    )


def load_scene(
    path: str | Path,
    layout: str = "Model",
    *,
    unit: int | str | None = None,
    source_id: str = "main",
    source_sha256: str | None = None,
    converted_sha256: str | None = None,
) -> CadScene:
    """Load one model or paper layout and expand nested blocks and viewports."""
    source = Path(path)
    if source.suffix.lower() == ".dwg":
        raise ValueError("DWG requires a converted DXF path while retaining the source conversion chain")
    document, _ = load_dxf_document(source)
    return scene_from_document(
        document,
        layout,
        unit=unit,
        source_id=source_id,
        source_sha256=source_sha256,
        converted_sha256=converted_sha256,
    )


def filter_primitives(
    scene: CadScene,
    *,
    bounds: list[float] | None,
    kinds: set[str] | None,
    layers: set[str] | None,
) -> list[dict[str, Any]]:
    return [primitive for primitive in scene.primitives
            if (not kinds or kinds.intersection(primitive["kinds"]))
            and (not layers or primitive["layer"] in layers)
            and (bounds is None or _intersects(primitive["bbox"], bounds))]


def _font(size: int) -> ImageFont.ImageFont:
    path = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
    return ImageFont.truetype(path, size=max(6, size)) if Path(path).exists() else ImageFont.load_default()


def _draw_primitive(draw: ImageDraw.ImageDraw, primitive: dict[str, Any], matrix: list[list[float]]) -> None:
    points = [map_point(matrix, point) for point in primitive["points"]]
    color = primitive.get("color") or "#000000"
    if primitive["kind"] == "text":
        x, y = points[0]
        scale_y = abs(matrix[1][1])
        size = max(7, min(32, round(float(primitive.get("height", 1.0)) * scale_y)))
        draw.text((x, y), primitive.get("text", ""), fill=color, font=_font(size), anchor="ls")
    elif len(points) == 1:
        draw.ellipse((points[0][0] - 2, points[0][1] - 2, points[0][0] + 2, points[0][1] + 2), fill=color)
    elif primitive.get("closed") and len(points) >= 3:
        draw.line([*points, points[0]], fill=color, width=1, joint="curve")
    else:
        draw.line(points, fill=color, width=1, joint="curve")


def render_scene(scene: CadScene, bounds: list[float], scale: float) -> dict[str, Any]:
    """Rasterize one CAD crop and return its exact pixel transform."""
    if not all(isfinite(value) for value in bounds) or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
        raise ValueError("Expected a nonempty finite CAD bounds rectangle")
    if not isfinite(scale) or scale <= 0:
        raise ValueError("Expected a positive finite CAD scale")
    width_units, height_units = bounds[2] - bounds[0], bounds[3] - bounds[1]
    effective = min(float(scale), sqrt(MAX_RENDER_PIXELS / (width_units * height_units)))
    width = max(1, int(round(width_units * effective)))
    height = max(1, int(round(height_units * effective)))
    sx, sy = width / width_units, height / height_units
    source_to_pixel = [[sx, 0.0, -sx * bounds[0]], [0.0, -sy, sy * bounds[3]], [0.0, 0.0, 1.0]]

    image = Image.new("RGBA", (width, height), "white")
    unclipped = Image.new("RGBA", (width, height), (255, 255, 255, 0))
    draw = ImageDraw.Draw(unclipped)
    clipped: dict[tuple[float, ...], Image.Image] = {}
    for primitive in filter_primitives(scene, bounds=bounds, kinds=None, layers=None):
        clip = primitive.get("clip")
        if clip is None:
            _draw_primitive(draw, primitive, source_to_pixel)
            continue
        layer = clipped.setdefault(tuple(clip), Image.new("RGBA", (width, height), (255, 255, 255, 0)))
        _draw_primitive(ImageDraw.Draw(layer), primitive, source_to_pixel)
    image.alpha_composite(unclipped)
    for clip, layer in clipped.items():
        left, top = map_point(source_to_pixel, (clip[0], clip[3]))
        right, bottom = map_point(source_to_pixel, (clip[2], clip[1]))
        mask = Image.new("L", (width, height), 0)
        ImageDraw.Draw(mask).rectangle(
            (max(0, int(left)), max(0, int(top)), min(width - 1, int(right)), min(height - 1, int(bottom))),
            fill=255,
        )
        layer.putalpha(mask)
        image.alpha_composite(layer)
    buffer = BytesIO()
    image.convert("RGB").save(buffer, format="PNG")
    return {
        "png": buffer.getvalue(),
        "width": width,
        "height": height,
        "bounds": bounds,
        "effective_scale": float(effective),
        "source_to_pixel": source_to_pixel,
        "pixel_to_source": invert_affine(source_to_pixel),
    }


def _evidence_bounds(bounds: Iterable[float]) -> list[float]:
    values = list(bounds)
    if (len(values) != 4
            or any(not isinstance(value, (int, float)) or isinstance(value, bool)
                   or not isfinite(value) for value in values)):
        raise ValueError("Expected four finite CAD evidence bounds")
    result = [float(value) for value in values]
    if result[0] >= result[2] or result[1] >= result[3]:
        raise ValueError("CAD evidence bounds need xmin < xmax and ymin < ymax")
    return result


def local_evidence(
    scene: CadScene,
    bounds: Iterable[float],
    *,
    scale: float = 1.0,
    kinds: Iterable[str] | None = None,
    layers: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Return traceable CAD primitives and one auxiliary local render.

    Every primitive and line segment keeps its entity handle, nested block path,
    insert handles, layer, geometry and viewport clip. ``render`` uses the same
    source bounds and exposes the exact pixel transform. This function reports
    geometry only; it performs no OCR, semantic interpretation or ranking, so a
    Worker must retain ``not_checked`` unless a separate source rule confirms it.
    """

    selected = _evidence_bounds(bounds)
    selected_kinds = set(kinds) if kinds is not None else None
    selected_layers = set(layers) if layers is not None else None
    coordinate_frame = "cad_wcs" if scene.layout.lower() == "model" else "cad_layout"
    primitives = []
    for primitive in filter_primitives(
        scene, bounds=selected, kinds=selected_kinds, layers=selected_layers,
    ):
        item = deepcopy(primitive)
        item.update(layout=scene.layout, unit=scene.unit, coordinate_frame=coordinate_frame)
        primitives.append(item)

    line_segments = [
        {
            "id": item["id"],
            "handle": item["handle"],
            "layer": item["layer"],
            "bbox": list(item["bbox"]),
            "points": [list(point) for point in item["points"]],
            "block_path": list(item["block_path"]),
            "insert_handles": list(item["insert_handles"]),
            "clip": list(item["clip"]) if "clip" in item else None,
            "viewport": deepcopy(item.get("viewport")),
            "layout": scene.layout,
            "unit": scene.unit,
            "coordinate_frame": coordinate_frame,
            "source": (
                "viewport_modelspace" if item.get("viewport") is not None
                else "modelspace" if scene.layout.lower() == "model"
                else "layout"
            ),
        }
        for item in primitives
        if "path" in item["kinds"] and len(item["points"]) >= 2
    ]
    block_paths = []
    seen_paths: set[tuple[str, ...]] = set()
    for item in primitives:
        path = tuple(item["block_path"])
        if path not in seen_paths:
            seen_paths.add(path)
            block_paths.append(list(path))

    return {
        "layout": scene.layout,
        "unit": scene.unit,
        "coordinate_frame": coordinate_frame,
        "bounds": selected,
        "primitives": primitives,
        "line_segments": line_segments,
        "block_paths": block_paths,
        "render": render_scene(scene, list(selected), scale),
        "auxiliary_only": True,
    }
