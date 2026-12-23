"""Replay evidence-backed changes against the original regional extractions."""

import json
from typing import Any
from collections import Counter
from copy import deepcopy
from math import isfinite

from shapely.geometry import LineString, Polygon

from pv_topology.contracts.issues import (
    CORRECTION_TYPES, issue_can_defer, validate_unresolved_candidates,
)
from pv_topology.contracts.geometry import interior_passages
from pv_topology.contracts.artifacts import fingerprint
from pv_topology.topology.ids import rename_issue_ids


ACCESS_ROW_FIELDS = ("string_id", "count", "inverter_id", "mppt", "terminal")
ACCESS_ROW_INTERNAL = {"original", "corrected", "basis", "correction_status",
                       "correction_source_ref", "candidates"}
SOURCE_LOCATOR_FIELDS = ("source_id", "unit_id", "region_id", "page", "layout",
                         "coordinate_frame", "bbox", "seqnos")
SOURCE_SCOPE_FIELDS = ("source_id", "unit_id", "region_id", "page", "layout")
_MODULE_UPDATE_FIELDS = ("polygon", "bbox", "center", "original_code")


def _access_row_cells(row):
    """Keep raw cell values separate from locators and repeated source_ref payloads."""
    return {key: value for key, value in row.items()
            if key not in ACCESS_ROW_INTERNAL
            and key not in ("row_id", "source_id", "region_id")
            and not key.endswith("_ref") and not key.endswith("_refs")}


def correction_key(change):
    kind = change["type"]
    if kind not in CORRECTION_TYPES:
        raise ValueError(f"Unknown correction type {kind!r}")
    if kind == "unresolved":
        return kind, change["issue_id"]
    if kind == "continuation":
        return kind, change["from_route_id"], change["to_route_id"]
    if kind == "access_row":
        return kind, change["region_id"], change["row_id"]
    if kind in ("label", "route", "electrical"):
        return kind, change["region_id"], change["route_id"]
    raise ValueError(f"Unknown correction type {kind!r}")


def _expand_electrical_batches(changes):
    """Expand same-basis electrical batches into ordinary single-route changes."""
    expanded = []
    for index, item in enumerate(changes):
        if not isinstance(item, dict) or item.get("type") != "electrical" or "rows" not in item:
            expanded.append(item)
            continue
        target = f"corrections[{index}] electrical batch"
        if "route_id" in item:
            raise ValueError(f"{target} must use either route_id or rows, not both.")
        if "remove" in item:
            raise ValueError(f"{target} cannot use remove.")
        extra = sorted(set(item) - {"type", "rows", "region_id", "basis", "status",
                                    "source_ref", "source_refs", "inverter_id"})
        if extra:
            raise ValueError(f"{target} has unsupported fields: {extra}. Allowed: region_id, basis, status, "
                             "source_ref, source_refs, inverter_id.")
        if not isinstance(item.get("region_id"), str) or not item["region_id"]:
            raise ValueError(f"{target} requires one shared region_id.")
        rows = item["rows"]
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"{target} rows must be a non-empty list.")
        shared = {key: item[key] for key in ("region_id", "basis", "status", "source_ref", "source_refs", "inverter_id")
                  if key in item}
        seen = set()
        for row_index, row in enumerate(rows):
            row_target = f"{target} rows[{row_index}]"
            if not isinstance(row, dict):
                raise ValueError(f"{row_target} must be an object.")
            if "remove" in row:
                raise ValueError(f"{row_target} cannot use remove.")
            extra = sorted(set(row) - {"route_id", "inverter_id", "mppt", "terminal"})
            if extra:
                raise ValueError(f"{row_target} only accepts route_id and device fields (inverter_id, mppt, "
                                 f"terminal); unsupported: {extra}.")
            route_id = row.get("route_id")
            if not isinstance(route_id, str) or not route_id:
                raise ValueError(f"{row_target} requires a non-empty route_id.")
            if route_id in seen:
                raise ValueError(f"{row_target} duplicates route_id {route_id!r}.")
            seen.add(route_id)
            if ("inverter_id" in shared and "inverter_id" in row
                    and row["inverter_id"] != shared["inverter_id"]):
                raise ValueError(f"{row_target} conflicts with the shared inverter_id.")
            merged = {"type": "electrical", **shared, **row}
            if not any(field in merged for field in ("inverter_id", "mppt", "terminal")):
                raise ValueError(f"{row_target} needs at least one of inverter_id, mppt, terminal.")
            expanded.append(merged)
    return expanded


def normalize_changes(changes):
    """Expand electrical batches using the same contract as update_changes."""
    return _expand_electrical_batches(changes)


def stored_change_key(change):
    """Return the stored identity of one normalized correction entry."""
    key = correction_key(change)
    if change.get("type") == "electrical":
        field = next((name for name in ("inverter_id", "mppt", "terminal") if name in change), None)
        if field is None:
            raise ValueError("An electrical correction needs at least one device field.")
        return (*key, field)
    return key


def _finite_values(values, target):
    try:
        numbers = [float(value) for value in values]
    except (TypeError, ValueError) as error:
        raise ValueError(f"{target} must contain finite numbers.") from error
    if not all(isfinite(value) for value in numbers):
        raise ValueError(f"{target} must contain finite numbers.")
    return numbers


def _validate_module_updates(change):
    updates = change.get("module_updates")
    if updates is None:
        return
    if not isinstance(updates, list) or not updates:
        raise ValueError("module_updates must be a non-empty list.")
    seen = set()
    for index, update in enumerate(updates):
        target = f"module_updates[{index}]"
        if not isinstance(update, dict):
            raise ValueError(f"{target} must be an object.")
        extra = sorted(set(update) - {"module_id", *_MODULE_UPDATE_FIELDS})
        if extra:
            raise ValueError(f"{target} has unsupported fields: {extra}.")
        module_id = update.get("module_id")
        if not isinstance(module_id, str) or not module_id:
            raise ValueError(f"{target} requires a non-empty module_id.")
        if module_id in seen:
            raise ValueError(f"{target} duplicates module_id {module_id!r}.")
        seen.add(module_id)
        if not any(field in update for field in _MODULE_UPDATE_FIELDS):
            raise ValueError(f"{target} needs polygon, bbox or center.")
        if "original_code" in update and not (
            isinstance(update["original_code"], str) and update["original_code"].strip() and change.get("source_ref")
        ):
            raise ValueError(f"{target}.original_code needs the original text and source_ref.")
        if "polygon" in update:
            points = update["polygon"]
            if not isinstance(points, list) or len(points) < 3:
                raise ValueError(f"{target}.polygon needs at least three points.")
            for point_index, point in enumerate(points):
                if not isinstance(point, (list, tuple)) or len(point) < 2:
                    raise ValueError(f"{target}.polygon[{point_index}] must be [x, y].")
                _finite_values(point[:2], f"{target}.polygon[{point_index}]")
        if "bbox" in update:
            box = update["bbox"]
            if not isinstance(box, list) or len(box) != 4:
                raise ValueError(f"{target}.bbox must be [xmin, ymin, xmax, ymax].")
            values = _finite_values(box, f"{target}.bbox")
            if values[0] >= values[2] or values[1] >= values[3]:
                raise ValueError(f"{target}.bbox must have xmin<xmax and ymin<ymax.")
        if "center" in update:
            point = update["center"]
            if not isinstance(point, (list, tuple)) or len(point) < 2:
                raise ValueError(f"{target}.center must be [x, y].")
            _finite_values(point[:2], f"{target}.center")
        if "polygon" in update and "bbox" in update:
            points = [(float(point[0]), float(point[1])) for point in update["polygon"]]
            xs = [point[0] for point in points]
            ys = [point[1] for point in points]
            box = _finite_values(update["bbox"], f"{target}.bbox")
            bounds = [min(xs), min(ys), max(xs), max(ys)]
            tolerance = max([abs(value) for value in (*box, *bounds)] + [1.0]) * 1e-9
            if any(abs(actual - expected) > tolerance for actual, expected in zip(bounds, box)):
                raise ValueError(f"{target}.bbox must match polygon bounds when both are provided.")


def _polygon_center(points):
    return [sum(point[0] for point in points) / len(points),
            sum(point[1] for point in points) / len(points)]


def apply_module_update(module, update):
    """Apply one validated geometry update while keeping polygon, bbox and center coherent."""
    if "original_code" in update:
        module["original_code"] = update["original_code"]
        if not any(key in update for key in ("polygon", "bbox", "center")):
            return
    polygon = update.get("polygon")
    bbox = update.get("bbox")
    center = update.get("center")
    if polygon is not None:
        points = [[float(point[0]), float(point[1])] for point in polygon]
    elif bbox is not None:
        left, bottom, right, top = (float(value) for value in bbox)
        points = [[left, bottom], [left, top], [right, top], [right, bottom]]
    else:
        current = module.get("polygon")
        if isinstance(current, list) and current:
            points = [[float(point[0]), float(point[1])] for point in current]
        elif isinstance(module.get("bbox"), list) and len(module["bbox"]) == 4:
            left, bottom, right, top = (float(value) for value in module["bbox"])
            points = [[left, bottom], [left, top], [right, top], [right, bottom]]
        else:
            points = None
    if points is not None:
        if center is not None:
            current_center = _polygon_center(points)
            delta_x = float(center[0]) - current_center[0]
            delta_y = float(center[1]) - current_center[1]
            points = [[point[0] + delta_x, point[1] + delta_y] for point in points]
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        module["polygon"] = points
        module["bbox"] = [min(xs), min(ys), max(xs), max(ys)]
        module["center"] = _polygon_center(points)
    elif center is not None:
        module["center"] = [float(center[0]), float(center[1])]


def update_changes(previous, changes, issues, evidence=None):
    changes = _expand_electrical_batches(changes)
    stored = {}
    for entry in previous:
        if entry.get("type") == "route":
            _route_correction_status(entry)
        key = correction_key(entry)
        if entry["type"] == "electrical":
            field = next(name for name in ("inverter_id", "mppt", "terminal") if name in entry)
            key = (*key, field)
        stored[key] = entry
    open_issues = {item["issue_id"]: item for item in issues}
    for index, item in enumerate(changes):
        key = correction_key(item)
        if item.get("remove"):
            stored.pop(key, None)
            if item["type"] == "electrical":
                for field in ("inverter_id", "mppt", "terminal"):
                    stored.pop((*key, field), None)
            continue
        kind = item["type"]
        if kind == "unresolved":
            issue = open_issues.get(item["issue_id"])
            if not issue or not issue["can_defer"]:
                raise ValueError("Only an existing evidence question can be closed as unresolved.")
            references = item.get("checked_refs")
            if not (item.get("reason", "").strip() and isinstance(references, list) and references
                    and all(isinstance(ref, dict) and any(ref.get(field) for field in (
                        "page", "layout", "unit_id", "region_id", "route_id", "string_id")) for ref in references)):
                raise ValueError("An unresolved question needs reason and checked_refs with source locations.")
            validate_unresolved_candidates(issue.get("type"), item)
            if evidence:
                evidence(item, issue)
        elif kind == "label":
            bounds = item.get("bbox", [])
            if not item.get("string_id") or len(bounds) != 4 or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
                raise ValueError("A label correction requires string_id and bbox.")
            if "count" in item and (not isinstance(item["count"], int) or item["count"] < 1):
                raise ValueError("A label count must be a positive integer.")
            if item.get("status") not in (None, "inferred"):
                raise ValueError("A label correction status may only be 'inferred'.")
            if item.get("status") == "inferred" and not (
                    isinstance(item.get("basis"), str) and item["basis"].strip()):
                raise ValueError("An inferred label correction needs a non-empty basis.")
        elif kind == "route":
            if not item.get("basis"):
                raise ValueError("A route correction requires basis and member list or module_updates.")
            _route_correction_status(item)
            _validate_module_updates(item)
            basis = item.get("direction_basis")
            if basis is not None and basis not in ("canonical", "inferred_polarity", "verified_polarity"):
                raise ValueError(f"Unknown direction_basis {basis!r}.")
            if basis == "verified_polarity" and not item.get("source_ref"):
                raise ValueError("A verified_polarity route correction needs source_ref from a viewed original.")
            prior = stored.get(key)
            if (item.get("status") is None and item.get("ordered_module_ids") and prior
                    and prior.get("status") in ("traced", "inferred")
                    and _same_ordered_path(item.get("ordered_module_ids"), prior.get("ordered_module_ids"))):
                item = {**item, "status": prior["status"]}
            if evidence:
                evidence(item, None)
        elif kind == "access_row":
            if (not isinstance(item.get("basis"), str) or not item["basis"].strip()
                    or not set(ACCESS_ROW_FIELDS).intersection(item)):
                raise ValueError("An access row correction needs a cell and a non-empty basis.")
            if item.get("status") not in (None, "confirmed", "inferred"):
                raise ValueError("An access row correction status may only be 'confirmed' or 'inferred'.")
            if evidence:
                evidence(item, None)
            item = {**stored.get(key, {}), **item}
        elif kind == "electrical":
            target = f"corrections[{index}] electrical route {item['route_id']}"
            if "inverter" in item:
                raise ValueError(f"{target} has invalid field 'inverter'. Use 'inverter_id'.")
            fields = [name for name in ("inverter_id", "mppt", "terminal") if name in item]
            if not item.get("basis") or not fields:
                raise ValueError(f"{target} requires basis and at least one of inverter_id, mppt, terminal.")
            if item.get("status", "confirmed") not in ("confirmed", "inferred", "unresolved"):
                raise ValueError("Invalid electrical evidence status.")
            if (item.get("status", "confirmed") == "confirmed"
                    and not item.get("source_ref") and not item.get("source_refs")):
                raise ValueError(f"{target} confirmed electrical evidence requires source_ref from view_unit.")
            if evidence:
                evidence(item, None)
            for field in fields:
                stored[(*key, field)] = {name: value for name, value in item.items()
                                        if name not in fields or name == field}
            continue
        elif kind == "continuation":
            required = ("from_route_id", "to_route_id", "from_module_id", "to_module_id", "marker")
            if (any(not isinstance(item.get(field), str) or not item[field].strip() for field in required)
                    or item["from_route_id"] == item["to_route_id"]
                    or not isinstance(item.get("basis"), str) or not item["basis"].strip()):
                raise ValueError("A continuation correction needs two routes, endpoint modules, marker and basis.")
            if evidence:
                evidence(item, None)
        stored[key] = item
    return list(stored.values())


def _stale(item):
    return {"type": "stale_correction", "region_id": item.get("region_id"), "route_id": item.get("route_id"),
            "description": "Original target no longer matches. Recheck the source, replace or remove the correction.",
            "correction": item}


def _route_members(route):
    for field in ("ordered_module_ids", "member_ids"):
        if route.get(field) is not None:
            return list(route[field])
    return None


def _scope_compatible(left, right):
    return all(left.get(field) is None or right.get(field) is None or left.get(field) == right.get(field)
               for field in SOURCE_SCOPE_FIELDS)


def _same_scope(source, *references):
    if not references or not all(
            isinstance(ref, dict) and isinstance(ref.get("coordinate_frame"), str)
            and ref["coordinate_frame"] for ref in references):
        return False
    frame = references[0]["coordinate_frame"]
    if any(ref["coordinate_frame"] != frame for ref in references[1:]):
        return False
    if any(not _scope_compatible(left, right)
           for index, left in enumerate(references) for right in references[index + 1:]):
        return False
    candidates = [source] if isinstance(source, dict) else []
    regions = source.get("regions") if isinstance(source, dict) else None
    if isinstance(regions, list):
        candidates.extend(region for region in regions if isinstance(region, dict))
    for candidate in candidates:
        if (all(_scope_compatible(candidate, ref) for ref in references)
                and all(any(candidate.get(field) is not None and candidate.get(field) == ref.get(field)
                            for field in SOURCE_SCOPE_FIELDS) for ref in references)):
            return True
    return False


def _same_ordered_path(left, right):
    return (isinstance(left, list) and isinstance(right, list) and bool(left)
            and (left == right or left == right[::-1]))


def _route_lists(change):
    ordered, members = change.get("ordered_module_ids"), change.get("member_ids")
    if any(value is not None and not isinstance(value, list) for value in (ordered, members)):
        raise ValueError("Route member fields must be lists.")
    if ordered is not None and members is not None:
        raise ValueError("A route correction requires one ordered or unordered member list.")
    selected = ordered if ordered is not None else members
    if selected is None:
        if change.get("module_updates"):
            return [], []
        raise ValueError("A route correction requires one ordered or unordered member list or module_updates.")
    if not selected:
        raise ValueError("A route correction requires one non-empty ordered or unordered member list.")
    if not all(isinstance(module_id, str) and module_id for module_id in selected):
        raise ValueError("Route member lists must contain non-empty module ids.")
    if "confirmed_segments" in change:
        segments = change["confirmed_segments"]
        if ordered or not isinstance(segments, list) or not all(
            isinstance(segment, list) and len(segment) >= 2 for segment in segments
        ):
            raise ValueError("Confirmed segments require unordered members and at least two modules per segment.")
        flat = [mid for segment in segments for mid in segment]
        if len(flat) != len(set(flat)) or not set(flat) <= set(selected):
            raise ValueError("Confirmed segments must be disjoint paths within the members.")
    return (list(selected), []) if ordered is not None else ([], list(selected))


def _route_correction_status(change, route=None):
    """Resolve an explicit or legacy route correction without silent upgrades."""
    ordered, members = _route_lists(change)
    if not ordered and not members:
        if change.get("status") is not None:
            raise ValueError("A module geometry route correction may not set status.")
        return "module_geometry"
    status = change.get("status")
    if not ordered:
        if status not in (None, "membership_only"):
            raise ValueError("A member_ids route correction may only keep status 'membership_only'.")
        return "membership_only"
    if status not in (None, "traced", "inferred"):
        raise ValueError("An ordered route correction status may only be 'traced' or 'inferred'.")
    if status is not None:
        return status
    if (route and route.get("status") == "inferred"
            and _same_ordered_path(ordered, route.get("ordered_module_ids"))):
        return "inferred"
    return "traced"


def _finite_points(points, minimum):
    if not isinstance(points, (list, tuple)) or len(points) < minimum:
        return None
    coordinates = []
    for point in points:
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            return None
        try:
            x, y = float(point[0]), float(point[1])
        except (TypeError, ValueError):
            return None
        if not (isfinite(x) and isfinite(y)):
            return None
        coordinates.append((x, y))
    return coordinates


def _native_line(manifest, route):
    """Return the native vector path in the same drawing frame as module polygons."""
    source = manifest.get("source") or {}
    ref = route.get("source_ref") or {}
    if (source.get("coordinate_frame") != "drawing_xy"
            or not _same_scope(source, ref)
            or route.get("status") not in ("traced", "inferred")
            or route.get("ambiguous_crossings")):
        return None
    points = _finite_points(route.get("source_polyline_xy"), 2)
    if points is None:
        return None
    line = LineString(points)
    if (line.length <= 0 or line.is_ring or not line.is_simple
            or not all(isfinite(value) for value in line.bounds)):
        return None
    return line


def _module_polygon(module):
    points = _finite_points(module.get("polygon"), 3)
    if points is None:
        return None
    polygon = Polygon(points)
    if (polygon.area <= 0 or not polygon.is_valid
            or not all(isfinite(value) for value in polygon.bounds)):
        return None
    return polygon


def _interior_margin(polygon):
    x0, y0, x1, y1 = polygon.bounds
    return max(abs(x0), abs(y0), abs(x1), abs(y1), x1 - x0, y1 - y0, 1.0) * 1e-9


def _interior_passages(line, polygon):
    margin = _interior_margin(polygon)
    interior = polygon.buffer(-margin, join_style="mitre")
    if interior.is_empty:
        return []
    crossing = line.intersection(interior)
    if crossing.is_empty or crossing.length <= margin:
        return []
    return interior_passages(line, crossing, polygon.centroid)


def _interior_crossing(line, polygon):
    """Require a real pass through the module interior, not a border touch or graze."""
    return bool(_interior_passages(line, polygon))


def _unique_interior_passage(line, polygon):
    passages = _interior_passages(line, polygon)
    if len(passages) != 1:
        return None
    _, start, end = passages[0]
    return (start, end) if end - start > _interior_margin(polygon) else None


def _source_locator(reference):
    return {field: reference[field] for field in SOURCE_LOCATOR_FIELDS
            if reference.get(field) is not None}


def _drawing_scope(source, route_ref, module_ref):
    return (source.get("coordinate_frame") == "drawing_xy"
            and _same_scope(source, route_ref, module_ref))


def _ordered_crossings(line, ordered, modules):
    """Return the unambiguous order along the native path, or None when it cannot be trusted."""
    intervals = []
    for module_id in ordered:
        module = modules.get(module_id)
        if module is None:
            return None
        polygon = _module_polygon(module)
        if polygon is None:
            return None
        passage = _unique_interior_passage(line, polygon)
        if passage is None:
            return None
        intervals.append((*passage, module_id))
    intervals.sort(key=lambda item: (item[0], item[1], str(item[2])))
    tolerance = max(line.length, 1.0) * 1e-9
    for (_, previous_end, _), (next_start, _, _) in zip(intervals, intervals[1:]):
        if next_start <= previous_end + tolerance:
            return None
    return [module_id for _, _, module_id in intervals]


def _order_conflict_detail(route, route_ref, modules, observed, submitted):
    detail = {
        "reason": "revised route order contradicts the original native vector crossings",
        "description": "The original vector path crosses these component interiors in source order; keep "
                       "that order or reverse the whole path.",
        "original_route_id": route.get("route_id"),
        "revised_route_id": route.get("route_id"),
        "source_ordered_module_ids": observed,
        "submitted_ordered_module_ids": submitted,
        "route_source_ref": _source_locator(route_ref),
        "module_source_refs": [
            {"module_id": module_id, **_source_locator(modules[module_id].get("source_ref") or {})}
            for module_id in observed
        ],
    }
    for key in ("source_line_handle", "source_entity_handles"):
        if route.get(key):
            detail[key] = route[key]
    return detail


def _route_geometry_conflict(manifest, route, change):
    ordered, member_ids = _route_lists(change)
    if not ordered and not member_ids:
        return None
    members = ordered or member_ids
    original = _route_members(route)
    if original is None:
        return None
    original_members = set(original)
    added = [module_id for module_id in dict.fromkeys(members) if module_id not in original_members]
    current_ordered = route.get("ordered_module_ids")
    reordered = (bool(ordered)
                 and len(set(ordered)) == len(ordered)
                 and route.get("status") in ("traced", "inferred")
                 and isinstance(current_ordered, list) and bool(current_ordered)
                 and _same_ordered_path(ordered, current_ordered) is False)
    if not added and not reordered:
        return None
    source = manifest.get("source") or {}
    modules = {module["module_id"]: module for module in manifest["inventory"]["modules"]}
    if not set(members) <= modules.keys():
        return None
    route_ref = route.get("source_ref") or {}
    target_line = None
    line_loaded = False

    def get_target_line():
        nonlocal target_line, line_loaded
        if not line_loaded:
            target_line = _native_line(manifest, route)
            line_loaded = True
        return target_line

    if added:
        for module_id in added:
            module = modules[module_id]
            module_ref = module.get("source_ref") or {}
            if not _drawing_scope(source, route_ref, module_ref):
                continue
            owners = [
                owner for owner in manifest["routes"]
                if owner is not route
                and module_id in (_route_members(owner) or [])
            ]
            if not owners:
                continue
            if get_target_line() is None:
                return None
            polygon = _module_polygon(module)
            if polygon is None or _interior_crossing(target_line, polygon):
                continue
            for owner in sorted(owners, key=lambda item: str(item.get("route_id"))):
                owner_ref = owner.get("source_ref") or {}
                if not _drawing_scope(source, owner_ref, module_ref):
                    continue
                owner_line = _native_line(manifest, owner)
                if owner_line is None or not _interior_crossing(owner_line, polygon):
                    continue
                detail = {
                    "reason": "revised route does not cross this component, while its original route does",
                    "original_route_id": owner.get("route_id"),
                    "revised_route_id": route.get("route_id"),
                    "module_id": module_id,
                    "module_source_ref": _source_locator(module_ref),
                    "original_route_source_ref": _source_locator(owner_ref),
                    "revised_route_source_ref": _source_locator(route_ref),
                }
                return "drawing_route_conflict: " + json.dumps(detail, sort_keys=True, ensure_ascii=False)
    if reordered:
        line = get_target_line()
        if line is None or not all(_drawing_scope(source, route_ref, modules[module_id].get("source_ref") or {})
                                   for module_id in ordered):
            return None
        observed = _ordered_crossings(line, ordered, modules)
        if observed is not None and ordered not in (observed, observed[::-1]):
            detail = _order_conflict_detail(route, route_ref, modules, observed, ordered)
            return "drawing_route_conflict: " + json.dumps(detail, sort_keys=True, ensure_ascii=False)
    return None


def _label(manifest, route, change):
    original = route["string_id"]
    label = next((entry for entry in manifest["labels"] if entry.get("route_id") == route["route_id"]), None)
    if label is None:
        label = {"route_id": route["route_id"], "region_id": change["region_id"]}
        manifest["labels"].append(label)
    printed_before = label.get("original_string_id") or original.split("@", 1)[0]
    string_id = change["string_id"]
    group = change.get("group_id") or string_id.rsplit("-", 1)[0]
    reference = {key: value for key, value in route["source_ref"].items()
                 if key in ("page", "layout", "source_id", "region_id", "coordinate_frame", "unit_id")}
    reference.update(bbox=change["bbox"], manual=True)
    renamed = original != string_id
    if renamed:
        for key in ("original_string_id", "label_text", "electrical_assignment", "inverter_claims",
                    "count_claims", "expected_count"):
            label.pop(key, None)
    route["string_id"] = string_id
    inferred = change.get("status") == "inferred"
    prior_inferred = label.get("status") == "inferred"
    if inferred:
        label["status"] = "inferred"
        label["basis"] = change["basis"]
        evidence = change["basis"]
        if proof := change.get("cad_access"):
            reference = proof["label_ref"]
            label["match_evidence"] = proof["evidence"]
    elif prior_inferred:
        if change.get("basis"):
            label["basis"] = change["basis"]
        evidence = label.get("evidence") or label.get("basis")
    else:
        evidence = change.get("basis", "Source label crop")
    label.update(string_id=string_id, group_id=group,
                 label_text=change.get("label_text", label.get("label_text") or string_id),
                 source_ref=reference, evidence=evidence)
    if change.get("printed_string_id"):
        label["printed_string_id"] = change["printed_string_id"]
    if not change.get("cad_access") and not label.get("inverter_claims") and "-" in string_id:
        label["inverter_claims"] = [{"inverter_id": group, "source": "manual_label"}]
    if "count" in change and not change.get("cad_access"):
        label.update(expected_count=change["count"], count_claims=[
            {"count": change["count"], "source_ref": reference, "label_text": label["label_text"]}])
    remaining = []
    for issue in manifest["unresolved"]:
        reason = issue.get("reason") or issue.get("type")
        if issue.get("route_id") == route["route_id"] and reason == "missing_label":
            continue
        if (issue.get("route_id") == route["route_id"] and reason == "pdf_plan_count"
                and (renamed or "count" in change)):
            continue
        if reason == "pdf_label_route_match" and issue["source_ref"].get("bbox") == change["bbox"]:
            continue
        if (change.get("resolves_duplicate") and reason == "duplicate_label"
                and (issue.get("route_id") == route["route_id"]
                     or issue.get("original_string_id") == printed_before)):
            continue
        remaining.append(rename_issue_ids(issue, {original: string_id}))
    manifest["unresolved"] = remaining


def _apply_module_updates(manifest, change):
    """Apply geometry overrides and return undo records plus any stale problem."""
    updates = change.get("module_updates") or []
    modules = {module.get("module_id"): module
               for module in (manifest.get("inventory") or {}).get("modules", [])
               if isinstance(module, dict) and module.get("module_id")}
    for update in updates:
        if update["module_id"] not in modules:
            return [], _stale(change)
    backups = []
    for update in updates:
        module = modules[update["module_id"]]
        for field in _MODULE_UPDATE_FIELDS:
            backups.append((module, field, field in module, deepcopy(module.get(field))))
        apply_module_update(module, update)
    return backups, None


def _restore_module_updates(backups):
    for module, field, existed, value in reversed(backups):
        if existed:
            module[field] = value
        else:
            module.pop(field, None)


def apply_geometry(manifests, changes):
    routes = {(manifest["source"]["region_id"], route["route_id"]): (manifest, route)
              for manifest in manifests for route in manifest["routes"]}
    resolved = {}
    skipped = {}
    module_backups = []
    completed = False
    try:
        for index, change in enumerate(changes):
            if change["type"] != "route":
                continue
            target = routes.get((change["region_id"], change["route_id"]))
            if target is None:
                continue
            manifest, route = target
            if change.get("module_updates"):
                _validate_module_updates(change)
                backups, problem = _apply_module_updates(manifest, change)
                module_backups.extend(backups)
                if problem:
                    skipped[index] = problem
                    continue
            resolved[index] = _route_correction_status(change, route)
            conflict = _route_geometry_conflict(manifest, route, change)
            if conflict:
                raise ValueError(conflict)
        completed = True
    finally:
        if not completed:
            _restore_module_updates(module_backups)
    problems = []
    for index, change in enumerate(changes):
        if index in skipped:
            problems.append(skipped[index])
            continue
        if change["type"] not in ("label", "route"):
            continue
        target = routes.get((change["region_id"], change["route_id"]))
        if not target:
            problems.append(_stale(change))
            continue
        manifest, route = target
        if change["type"] == "label":
            _label(manifest, route, change)
            continue
        ordered, members = _route_lists(change)
        if not ordered and not members:
            continue
        selected = ordered or members
        known = {module["module_id"] for module in manifest["inventory"]["modules"]}
        if set(selected) - known:
            problems.append(_stale(change))
            continue
        route.pop("row_runs", None)
        route.pop("confirmed_segments", None)
        route.pop("member_ids", None)
        route.pop("ordered_module_ids", None)
        route.pop("direction_evidence", None)
        if ordered:
            basis = change.get("direction_basis", "canonical")
            route.update(ordered_module_ids=ordered, status=resolved[index], direction_basis=basis)
            if basis == "verified_polarity":
                route["direction_evidence"] = {"basis": change["basis"], "source_ref": change["source_ref"]}
            elif basis == "inferred_polarity":
                route["direction_evidence"] = {"basis": change["basis"]}
        else:
            route.update(member_ids=members, status="membership_only")
            if change.get("confirmed_segments"):
                route["confirmed_segments"] = change["confirmed_segments"]
        route["trace_evidence"] = [change["basis"]]
        for label in manifest["labels"]:
            if label.get("route_id") == route["route_id"] and label.get("count_claims"):
                label["expected_count"] = label["count_claims"][0]["count"]
        manifest["unresolved"] = [issue for issue in manifest["unresolved"]
                                  if not (issue.get("route_id") == route["route_id"]
                                          and issue.get("reason") in ("ambiguous_crossings", "pdf_plan_count"))]
    for manifest in manifests:
        if manifest["routes"] and all(label.get("label_text") for label in manifest["labels"]):
            manifest["unresolved"] = [item for item in manifest["unresolved"] if item.get("reason") != "no_labels"]
    return problems


def correct_rows(tables, changes):
    rows = {}
    for table in tables:
        for row in table.get("rows", []):
            rows[table["region_id"], row["row_id"]] = row
    problems = []
    for change in changes:
        if change["type"] != "access_row":
            continue
        row = rows.get((change["region_id"], change["row_id"]))
        if not row:
            problems.append(_stale(change))
            continue
        had_original = "original" in row
        raw = _access_row_cells(row)
        original = row.setdefault("original", {})
        for key, value in raw.items():
            original.setdefault(key, value)
        for field in ACCESS_ROW_FIELDS:
            if field in row or field in change:
                original.setdefault(field, row.get(field))
        corrected = {}
        for field in ACCESS_ROW_FIELDS:
            if field in change and change[field] != original.get(field):
                row[field] = change[field]
                corrected[field] = change[field]
        remapped = {}
        for field in ("mppt", "terminal", "count"):
            source_key = f"{field}_source_ref"
            if source_key in change and isinstance(change[source_key], dict):
                row[source_key] = deepcopy(change[source_key])
                if field in corrected:
                    remapped[field] = deepcopy(change[source_key])
        if remapped:
            row["corrected_source_refs"] = remapped
        else:
            row.pop("corrected_source_refs", None)
        if corrected:
            row["corrected"] = corrected
            row["basis"] = change["basis"]
            row["correction_status"] = "inferred" if change.get("status") == "inferred" else "confirmed"
            if change.get("source_ref") is not None:
                row["correction_source_ref"] = change["source_ref"]
            else:
                row.pop("correction_source_ref", None)
            row["candidates"] = [entry for entry in row.get("candidates", [])
                                 if entry.get("field") not in corrected]
        else:
            for key in ("corrected", "basis", "correction_status", "correction_source_ref"):
                row.pop(key, None)
            if not had_original:
                row.pop("original", None)
    return problems


def apply_electrical(manifest, changes):
    labels = {item["route_id"]: item for item in manifest["labels"] if item.get("route_id")}
    for change in changes:
        if change["type"] != "electrical":
            continue
        label = labels.get(change["route_id"])
        if not label or label["source_ref"].get("region_id") != change["region_id"]:
            manifest["unresolved"].append(_stale(change))
            continue
        for field, name in (("inverter_id", "inverter"), ("mppt", "mppt"), ("terminal", "terminal")):
            if field not in change:
                continue
            label[field] = change[field]
            label[f"{name}_status"] = change.get("status", "confirmed") if change[field] is not None else "unresolved"
            label[f"{name}_basis"] = change["basis"]
            if field == "inverter_id":
                label.pop("inverter_claims", None)
            else:
                label.setdefault("electrical_assignment", {})[field] = change[field]
        for ref in [change.get("source_ref"), *change.get("source_refs", [])]:
            if ref and ref not in label.setdefault("source_refs", []):
                label["source_refs"].append(ref)


def review_issues(problems, changes, references):
    resolved = {item["issue_id"]: item for item in changes if item["type"] == "unresolved"}
    results = {}
    for problem in problems:
        item = dict(problem)
        kind = item.get("type") or item.get("reason") or "source_review"
        reference: dict[str, Any] = item.get("source_ref") or next(iter(item.get("source_refs") or []), {}) or {}
        region_id = item.get("region_id") or reference.get("region_id")
        item.update(type=kind, region_id=region_id, source_ref={**references.get(region_id, {}), **reference})
        item.setdefault("question", item.get("description") or kind)
        item["can_defer"] = issue_can_defer(kind, item)
        issue_id = f"{region_id or 'book'}-{fingerprint(item)[:16]}"
        item["issue_id"] = issue_id
        item["status"] = "open"
        if item["can_defer"] and issue_id in resolved:
            decision = resolved[issue_id]
            candidates = validate_unresolved_candidates(kind, decision)
            item.update(status="unresolved", checked_refs=decision["checked_refs"], resolution=decision["reason"])
            if candidates:
                field, values = candidates
                if field in item and item[field] != values:
                    raise ValueError(f"Unresolved decision would overwrite native {field}.")
                item.setdefault(field, values)
        results[issue_id] = item
    counts = Counter(item["status"] for item in results.values())
    return {"issues": list(results.values()), "open": counts["open"], "unresolved": counts["unresolved"]}
