"""Draft/geometry overlays and stable-ID draft differences for original-source review."""

from __future__ import annotations

from copy import deepcopy
from io import BytesIO
from math import atan2, cos, pi, sin
from pathlib import Path
from typing import Any, Iterable

from PIL import Image, ImageColor, ImageDraw, ImageFont

from .workspace import Page, RenderedView


_COLORS = {
    "module": "#1f77b4",
    "string": "#8e44ad",
    "series": "#8e44ad",
    "edge": "#d62728",
    "route": "#d62728",
    "path": "#d62728",
    "evidence": "#7f8c8d",
    "added": "#27ae60",
    "removed": "#c0392b",
    "changed": "#f39c12",
}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _point(value: Any) -> list[float] | None:
    if isinstance(value, (list, tuple)) and len(value) >= 2 and all(_is_number(item) for item in value[:2]):
        return [float(value[0]), float(value[1])]
    return None


def _points(value: Any) -> list[list[float]] | None:
    if not isinstance(value, (list, tuple)) or not value:
        return None
    result = []
    for item in value:
        point = _point(item)
        if point is None:
            return None
        result.append(point)
    return result


def _bbox(value: Any) -> list[float] | None:
    if isinstance(value, (list, tuple)) and len(value) == 4 and all(_is_number(item) for item in value):
        box = [float(item) for item in value]
        if box[0] <= box[2] and box[1] <= box[3]:
            return box
    return None


def _bbox_points(box: list[float], closed: bool = True) -> list[list[float]]:
    points = [[box[0], box[1]], [box[2], box[1]], [box[2], box[3]], [box[0], box[3]]]
    return [*points, points[0]] if closed else points


def _geometry_points(feature: dict[str, Any]) -> list[list[float]]:
    return [list(point) for point in feature["points"]]


def _feature_bbox(points: list[list[float]]) -> list[float]:
    return [min(point[0] for point in points), min(point[1] for point in points),
            max(point[0] for point in points), max(point[1] for point in points)]


def _geojson_shapes(kind: str, coordinates: Any) -> list[dict[str, Any]]:
    if kind == "Point":
        point = _point(coordinates)
        return [{"geometry": "point", "points": [point]}] if point else []
    if kind == "MultiPoint":
        return [{"geometry": "point", "points": [point]} for point in (_points(coordinates) or [])]
    if kind == "LineString":
        points = _points(coordinates)
        return [{"geometry": "polyline", "points": points}] if points else []
    if kind == "MultiLineString":
        return [{"geometry": "polyline", "points": points}
                for item in coordinates or [] if (points := _points(item))]
    if kind == "Polygon":
        return [{"geometry": "polygon", "points": points}
                for item in coordinates or [] if (points := _points(item))]
    if kind == "MultiPolygon":
        result = []
        for polygon in coordinates or []:
            for item in polygon or []:
                points = _points(item)
                if points:
                    result.append({"geometry": "polygon", "points": points})
        return result
    if kind == "GeometryCollection":
        result = []
        for geometry in coordinates or []:
            result.extend(_mapping_geometries(geometry))
        return result
    return []


def _mapping_geometries(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    geo_type = value.get("type")
    if geo_type == "Feature":
        return _mapping_geometries(value.get("geometry"))
    if geo_type in {"Point", "MultiPoint", "LineString", "MultiLineString", "Polygon", "MultiPolygon", "GeometryCollection"}:
        return _geojson_shapes(geo_type, value.get("coordinates"))
    if "geometry" in value:
        direct = _mapping_geometries(value["geometry"])
        if direct:
            return direct
    polygon = value.get("polygon")
    if polygon is not None:
        points = _points(polygon)
        if points:
            return [{"geometry": "polygon", "points": points}]
        if isinstance(polygon, (list, tuple)):
            shapes = [{"geometry": "polygon", "points": item} for row in polygon
                      if (item := _points(row))]
            if shapes:
                return shapes
    for key in ("source_polyline_pt", "polyline", "route", "line", "points"):
        if key in value and value[key] is not None:
            points = _points(value[key])
            if points:
                closed = key == "polyline" and bool(value.get("closed"))
                return [{"geometry": "polygon" if closed else "polyline", "points": points}]
    box = _bbox(value.get("bbox"))
    if box:
        return [{"geometry": "polygon", "points": _bbox_points(box)}]
    center = _point(value.get("center")) if "center" in value else None
    if center:
        return [{"geometry": "point", "points": [center]}]
    return []


def _geometries(value: Any) -> list[dict[str, Any]]:
    if hasattr(value, "__geo_interface__"):
        return _mapping_geometries(dict(value.__geo_interface__))
    if isinstance(value, dict):
        return _mapping_geometries(value)
    points = _points(value)
    if points:
        geometry = "polygon" if len(points) > 2 and points[0] == points[-1] else "polyline"
        return [{"geometry": geometry, "points": points}]
    box = _bbox(value)
    if box:
        return [{"geometry": "polygon", "points": _bbox_points(box)}]
    return []


def _matches_page(value: Any, page: Page) -> bool:
    if not isinstance(value, dict):
        return True
    if value.get("unit_id") is not None and value["unit_id"] != page.unit_id:
        return False
    source_ref = value.get("source_ref")
    if not isinstance(source_ref, dict):
        return True
    if source_ref.get("unit_id") not in (None, page.unit_id):
        return False
    if page.kind == "pdf":
        return source_ref.get("layout") is None and source_ref.get("page") in (None, page.page_number)
    return source_ref.get("page") is None and (
        source_ref.get("layout") is None
        or str(source_ref["layout"]).lower() == (page.layout_name or "").lower()
    )


def _feature(
    shape: dict[str, Any],
    *,
    feature_id: str,
    kind: str,
    value: dict[str, Any] | None = None,
    group: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    points = _geometry_points(shape)
    result = {
        "id": feature_id,
        "group": group or feature_id,
        "kind": kind,
        "geometry": shape["geometry"],
        "points": points,
        "bbox": _feature_bbox(points),
    }
    if value is not None:
        result["source_ref"] = deepcopy(value.get("source_ref"))
        result["label"] = value.get("label") or value.get("original_code") or feature_id
    else:
        result["label"] = feature_id
    if extra:
        result.update(extra)
    return result


def _collect_generic(value: Any, page: Page, *, hint: str = "geometry", kind: str | None = None) -> list[dict[str, Any]]:
    if isinstance(value, dict) and not _matches_page(value, page):
        return []
    shapes = _geometries(value)
    direct_keys = {"geometry", "bbox", "polygon", "points", "source_polyline_pt", "center", "coordinates"}
    is_shape = not isinstance(value, dict) or any(key in value for key in direct_keys | {"id", "kind", "type"})
    if shapes and is_shape:
        value_dict = value if isinstance(value, dict) else {}
        feature_id = str(value_dict.get("id") or hint)
        feature_kind = kind or value_dict.get("kind") or "geometry"
        return [
            _feature(shape, feature_id=feature_id if len(shapes) == 1 else f"{feature_id}:{index}",
                     kind=feature_kind, value=value_dict)
            for index, shape in enumerate(shapes)
        ]
    result = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"id", "kind", "label", "source_ref", "unit_id"} or child is None:
                continue
            child_kind = kind or ({"modules": "module", "hits": "module", "routes": "route",
                                    "edges": "edge", "geometries": "geometry", "shapes": "geometry"}
                                   .get(key, key.rstrip("s")))
            result.extend(_collect_generic(child, page, hint=f"{hint}.{key}", kind=child_kind))
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            result.extend(_collect_generic(child, page, hint=f"{hint}[{index}]", kind=kind))
    return result


def _claimed_value(value: Any) -> Any:
    return value.get("value") if isinstance(value, dict) and "value" in value else value


def _edge_pair(edge: Any) -> tuple[Any, Any] | None:
    if isinstance(edge, dict):
        if "from" in edge and "to" in edge:
            return edge["from"], edge["to"]
        if "source" in edge and "target" in edge:
            return edge["source"], edge["target"]
    if isinstance(edge, (list, tuple)) and len(edge) >= 2:
        return edge[0], edge[1]
    return None


def _fact_features(draft: dict[str, Any], page: Page) -> list[dict[str, Any]]:
    objects = [item for item in draft.get("objects") or [] if isinstance(item, dict)]
    evidence = [item for item in draft.get("evidence") or [] if isinstance(item, dict)]
    relations = [item for item in draft.get("relations") or [] if isinstance(item, dict)]
    evidence_by_id = {item.get("id"): item for item in evidence if item.get("id")}
    locations: dict[str, dict[str, Any]] = {}
    features: list[dict[str, Any]] = []
    object_features = False
    for obj in objects:
        if not _matches_page(obj, page):
            continue
        shapes = _geometries(obj)
        resolved_ref = obj.get("source_ref")
        if not shapes:
            for ref in obj.get("refs") or []:
                source = evidence_by_id.get(ref)
                if source and _matches_page(source, page):
                    shapes = _geometries(source)
                    resolved_ref = source.get("source_ref")
                if shapes:
                    break
        if not shapes:
            continue
        feature_id = str(obj.get("id") or f"object:{len(locations)}")
        obj_kind = str(obj.get("kind") or "object")
        value = {**obj, "source_ref": resolved_ref}
        for index, shape in enumerate(shapes):
            item = _feature(
                shape,
                feature_id=feature_id if len(shapes) == 1 else f"{feature_id}:{index}",
                kind=obj_kind,
                value=value,
                group=feature_id,
            )
            features.append(item)
        locations[feature_id] = {"bbox": features[-1]["bbox"],
                                 "center": [(features[-1]["bbox"][0] + features[-1]["bbox"][2]) / 2,
                                            (features[-1]["bbox"][1] + features[-1]["bbox"][3]) / 2]}
        object_features = True
    if not object_features:
        for source in evidence:
            if not _matches_page(source, page):
                continue
            for index, shape in enumerate(_geometries(source)):
                features.append(_feature(shape, feature_id=str(source.get("id") or index),
                                         kind="evidence", value=source))
    for relation in relations:
        if not _matches_page(relation, page):
            continue
        rel_id = str(relation.get("id") or f"{relation.get('kind')}:{relation.get('subject')}")
        membership = list(_claimed_value(relation.get("membership")) or [])
        order = list(_claimed_value(relation.get("order")) or membership)
        edges = relation.get("edges") or list(zip(order, order[1:]))
        related_locations = [locations[item] for item in {*membership, *order} if item in locations]
        for index, raw_edge in enumerate(edges):
            pair = _edge_pair(raw_edge)
            if pair is None:
                continue
            source, target = pair
            start = locations.get(source, {}).get("center") if isinstance(source, str) else _point(source)
            end = locations.get(target, {}).get("center") if isinstance(target, str) else _point(target)
            if start is None or end is None:
                continue
            point_feature = _feature(
                {"geometry": "polyline", "points": [start, end]},
                feature_id=f"{rel_id}:edge:{index}",
                kind="edge",
                group=rel_id,
                extra={"from": source, "to": target, "label": f"{source} -> {target}"},
            )
            features.append(point_feature)
        if related_locations:
            locations[rel_id] = {
                "bbox": [min(item["bbox"][0] for item in related_locations),
                         min(item["bbox"][1] for item in related_locations),
                         max(item["bbox"][2] for item in related_locations),
                         max(item["bbox"][3] for item in related_locations)],
            }
    return features


def collect_features(value: Any, page: Page) -> list[dict[str, Any]]:
    """Normalize arbitrary facts drafts, GeoJSON, shapely geometries and plain coordinates."""
    if isinstance(value, dict) and any(key in value for key in ("objects", "relations", "evidence")):
        return _fact_features(value, page)
    return _collect_generic(value, page)


def _semantic_records(value: Any) -> dict[str, dict[str, Any]]:
    records: dict[str, dict[str, Any]] = {}
    if isinstance(value, dict) and any(key in value for key in ("objects", "relations", "evidence")):
        evidence = {item.get("id"): item for item in value.get("evidence") or []
                    if isinstance(item, dict) and item.get("id")}
        object_boxes: dict[str, list[float]] = {}
        for obj in value.get("objects") or []:
            if not isinstance(obj, dict) or not obj.get("id"):
                continue
            identifier = str(obj["id"])
            shapes = _geometries(obj)
            if not shapes:
                for ref in obj.get("refs") or []:
                    if ref in evidence:
                        shapes = _geometries(evidence[ref])
                    if shapes:
                        break
            geometry = [{"geometry": shape["geometry"], "points": _geometry_points(shape)} for shape in shapes]
            location = _feature_bbox([point for shape in shapes for point in _geometry_points(shape)]) if shapes else None
            if location:
                object_boxes[identifier] = location
            records[identifier] = {
                "kind": "object",
                "object_kind": obj.get("kind"),
                "geometry": geometry,
                "refs": sorted(obj.get("refs") or []),
                "source_ref": obj.get("source_ref"),
                "fields": {
                    key: value for key, value in obj.items()
                    if key not in {"id", "kind", "geometry", "polygon", "bbox", "points", "refs", "source_ref"}
                },
                "location": location,
            }
        for relation in value.get("relations") or []:
            if not isinstance(relation, dict):
                continue
            identifier = str(relation.get("id") or f"{relation.get('kind')}:{relation.get('subject')}")
            membership = list(_claimed_value(relation.get("membership")) or [])
            order = list(_claimed_value(relation.get("order")) or membership)
            edges = [pair for item in relation.get("edges") or [] if (pair := _edge_pair(item))]
            members = {*membership, *order, relation.get("subject")}
            boxes = [object_boxes[item] for item in members if item in object_boxes]
            location = [min(item[0] for item in boxes), min(item[1] for item in boxes),
                        max(item[2] for item in boxes), max(item[3] for item in boxes)] if boxes else None
            records[identifier] = {
                "kind": "relation",
                "relation_kind": relation.get("kind"),
                "subject": relation.get("subject"),
                "membership": membership,
                "order": order,
                "edges": [[source, target] for source, target in edges],
                "refs": sorted(relation.get("refs") or []),
                "source_ref": relation.get("source_ref"),
                "fields": {
                    key: _claimed_value(value) for key, value in relation.items()
                    if key not in {"id", "kind", "subject", "membership", "order", "edges", "refs", "source_ref"}
                },
                "location": location,
            }
        return records
    def walk(item: Any) -> None:
        if isinstance(item, dict):
            shapes = _mapping_geometries(item)
            if item.get("id") and shapes:
                points = [point for shape in shapes for point in shape["points"]]
                records[str(item["id"])] = {
                    "kind": "object",
                    "geometry": [{"geometry": shape["geometry"], "points": shape["points"]}
                                 for shape in shapes],
                    "source_ref": item.get("source_ref"),
                    "location": _feature_bbox(points),
                }
                return
            for child in item.values():
                walk(child)
        elif isinstance(item, (list, tuple)):
            for child in item:
                walk(child)

    walk(value)
    return records


def draft_diff(before: Any, after: Any) -> dict[str, Any]:
    """Compare drafts by stable local ID and locate changed objects and directed edges."""
    left, right = _semantic_records(before), _semantic_records(after)
    shared = sorted(left.keys() & right.keys())
    added = [{"id": identifier, "location": right[identifier].get("location")}
             for identifier in sorted(right.keys() - left.keys())]
    removed = [{"id": identifier, "location": left[identifier].get("location")}
               for identifier in sorted(left.keys() - right.keys())]
    changed, order_changed, membership_changed, evidence_changed = [], [], [], []
    edges_added, edges_removed = [], []
    for identifier in shared:
        old, new = left[identifier], right[identifier]
        fields: list[str] = []
        for key in sorted(set(old) | set(new)):
            if key == "location" or old.get(key) == new.get(key):
                continue
            if key == "fields":
                old_fields, new_fields = old.get("fields") or {}, new.get("fields") or {}
                fields.extend(
                    f"fields.{name}" for name in sorted(set(old_fields) | set(new_fields))
                    if old_fields.get(name) != new_fields.get(name)
                )
            else:
                fields.append(key)
        location = new.get("location") or old.get("location")
        if fields:
            changed.append({"id": identifier, "fields": fields, "location": location})
        if old.get("membership") is not None and set(old["membership"]) != set(new.get("membership") or []):
            membership_changed.append({"id": identifier, "before": old["membership"],
                                       "after": new.get("membership"), "location": location})
        if old.get("order") is not None and old["order"] != new.get("order"):
            order_changed.append({"id": identifier, "before": old["order"],
                                  "after": new.get("order"), "location": location})
        old_edges = {tuple(edge) for edge in old.get("edges") or []}
        new_edges = {tuple(edge) for edge in new.get("edges") or []}
        for source, target in sorted(new_edges - old_edges, key=str):
            edges_added.append({"id": identifier, "from": source, "to": target, "location": location})
        for source, target in sorted(old_edges - new_edges, key=str):
            edges_removed.append({"id": identifier, "from": source, "to": target, "location": location})
        if old.get("refs") != new.get("refs") or old.get("source_ref") != new.get("source_ref"):
            evidence_changed.append({"id": identifier, "location": location})
    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "order_changed": order_changed,
        "membership_changed": membership_changed,
        "edges_added": edges_added,
        "edges_removed": edges_removed,
        "evidence_changed": evidence_changed,
    }


def _apply_diff_styles(current: list[dict[str, Any]], previous: list[dict[str, Any]],
                       diff: dict[str, Any]) -> list[dict[str, Any]]:
    added = {item["id"] for item in diff["added"]}
    removed = {item["id"] for item in diff["removed"]}
    changed = {item["id"] for key in ("changed", "order_changed", "membership_changed", "evidence_changed")
               for item in diff[key]}
    added_edges = {(item["id"], item.get("from"), item.get("to")) for item in diff["edges_added"]}
    removed_edges = {(item["id"], item.get("from"), item.get("to")) for item in diff["edges_removed"]}
    current_ids = {feature["id"] for feature in current}
    current_groups = {feature["group"] for feature in current}
    styled = []
    for feature in current:
        item = deepcopy(feature)
        if item["id"] in added or item["group"] in added:
            item["style"] = "added"
        elif item["kind"] == "edge" and (item["group"], item.get("from"), item.get("to")) in added_edges:
            item["style"] = "added"
        elif item["id"] in changed or item["group"] in changed:
            item["style"] = "changed"
        styled.append(item)
    for feature in previous:
        exact_edge = (feature["group"], feature.get("from"), feature.get("to"))
        should_show = (
            feature["id"] in removed
            or feature["group"] in removed
            or (feature["kind"] == "edge" and exact_edge in removed_edges)
            or (feature["group"] in changed and feature["id"] not in current_ids)
            or (feature["group"] in changed and feature["group"] not in current_groups)
        )
        if should_show:
            item = deepcopy(feature)
            item["style"] = "removed"
            styled.append(item)
    return styled


def _font(size: int = 12) -> ImageFont.ImageFont:
    path = "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"
    return ImageFont.truetype(path, size=size) if Path(path).exists() else ImageFont.load_default()


def _dashed(draw: ImageDraw.ImageDraw, points: list[list[float]], color: str, width: int) -> None:
    for start, end in zip(points, points[1:]):
        dx, dy = end[0] - start[0], end[1] - start[1]
        length = max((dx * dx + dy * dy) ** 0.5, 1e-9)
        position = 0.0
        while position < length:
            stop = min(position + 8.0, length)
            draw.line(
                [(start[0] + dx * position / length, start[1] + dy * position / length),
                 (start[0] + dx * stop / length, start[1] + dy * stop / length)],
                fill=color,
                width=width,
            )
            position += 13.0


def _arrow(draw: ImageDraw.ImageDraw, start: list[float], end: list[float], color: str, dashed: bool) -> None:
    if dashed:
        _dashed(draw, [start, end], color, 2)
    else:
        draw.line([start, end], fill=color, width=2)
    angle = atan2(end[1] - start[1], end[0] - start[0])
    length = 8.0
    wing = pi / 7
    left = [end[0] - length * cos(angle - wing), end[1] - length * sin(angle - wing)]
    right = [end[0] - length * cos(angle + wing), end[1] - length * sin(angle + wing)]
    draw.polygon([end, left, right], fill=color)


def _draw_features(image: Image.Image, features: list[dict[str, Any]], transform: Any, labels: bool) -> None:
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    for feature in features:
        points = [transform.to_pixel(point) for point in feature["points"]]
        style = feature.get("style")
        color = (_COLORS.get(style) if isinstance(style, str) else None) or _COLORS.get(
            feature["kind"], "#34495e"
        )
        dashed = style == "removed"
        if feature["geometry"] == "polygon" and len(points) >= 3:
            if not dashed:
                draw.polygon(points, fill=(*ImageColor.getrgb(color), 42))
            if dashed:
                _dashed(draw, [*points, points[0]], color, 2)
            else:
                draw.line([*points, points[0]], fill=color, width=2, joint="curve")
        elif feature["geometry"] == "point":
            x, y = points[0]
            draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=color)
        elif len(points) >= 2:
            if feature["kind"] == "edge":
                _arrow(draw, points[0], points[-1], color, dashed)
            elif dashed:
                _dashed(draw, points, color, 2)
            else:
                draw.line(points, fill=color, width=2, joint="curve")
        if labels and feature.get("label"):
            x, y = points[0]
            text = str(feature["label"])[:48]
            font = _font()
            boundaries = draw.textbbox((x + 4, y - 18), text, font=font)
            draw.rectangle(boundaries, fill=(255, 255, 255, 220))
            draw.text((x + 4, y - 18), text, fill=color, font=font)
    image.alpha_composite(overlay)


def render_overlay(base: RenderedView, page: Page, sources: Iterable[Any], *, reference: Any = None,
                   current: Any = None, labels: bool = False) -> RenderedView:
    """Render arbitrary drafts/geometry over an original view as a non-citable diagnostic."""
    source_list = list(sources)
    features = [feature for source in source_list for feature in collect_features(source, page)]
    diff = None
    if reference is not None:
        diff = draft_diff(reference, current if current is not None else (source_list[-1] if source_list else {}))
        previous = collect_features(reference, page)
        features = _apply_diff_styles(features, previous, diff)
    image = Image.open(BytesIO(base.png)).convert("RGBA")
    _draw_features(image, features, base.transform, labels)
    buffer = BytesIO()
    image.convert("RGB").save(buffer, format="PNG")
    metadata = deepcopy(base.meta)
    metadata.update(
        overlay=True,
        can_cite=False,
        receipt_eligible=False,
        receipt=None,
        evidence_kind="diagnostic_overlay",
        feature_count=len(features),
    )
    if diff is not None:
        metadata["diff"] = diff
    return RenderedView(buffer.getvalue(), metadata)
