"""Queryable station coordinates derived from confirmed frame registrations."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from math import isfinite

from shapely.geometry import Polygon

from .snapshot import StationSnapshot


_TRANSFORM_TYPES = frozenset({"affine", "projective"})


def _valid_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def _matrix(transform):
    if transform.get("type") not in _TRANSFORM_TYPES:
        return None
    matrix = transform.get("matrix")
    if not isinstance(matrix, (list, tuple)) or len(matrix) != 3:
        return None
    if any(not isinstance(row, (list, tuple)) or len(row) != 3 for row in matrix):
        return None
    if any(not _valid_number(value) for row in matrix for value in row):
        return None
    value = [[float(item) for item in row] for row in matrix]
    if transform["type"] == "affine" and any(
        abs(actual - expected) > 1e-9 for actual, expected in zip(value[2], (0.0, 0.0, 1.0))
    ):
        return None
    (a, b, c), (d, e, f), (g, h, i) = value
    terms = (a * e * i, b * f * g, c * d * h, -c * e * g, -b * d * i, -a * f * h)
    determinant = sum(terms)
    if not isfinite(determinant) or abs(determinant) <= 1e-12 * sum(map(abs, terms)):
        return None
    scale = max(map(abs, value[2]))
    return [[item / scale for item in row] for row in value]


def _multiply(left, right):
    return [
        [sum(left[row][index] * right[index][column] for index in range(3)) for column in range(3)] for row in range(3)
    ]


def _polygon(points):
    if not isinstance(points, (list, tuple)) or len(points) < 3:
        return None
    if any(
        not isinstance(point, (list, tuple)) or len(point) != 2 or any(not _valid_number(value) for value in point)
        for point in points
    ):
        return None
    value = [[point[0], point[1]] for point in points]
    shape = Polygon(value)
    if not shape.is_valid or not shape.area:
        return None
    return value, shape


def _position(points, shape):
    return {
        "polygon": points,
        "bbox": [float(shape.bounds[0]), float(shape.bounds[1]), float(shape.bounds[2]), float(shape.bounds[3])],
        "centroid": [float(shape.centroid.x), float(shape.centroid.y)],
    }


def _transform_polygon(matrix, points):
    result = []
    sign = None
    for x, y in points:
        divisor = matrix[2][0] * x + matrix[2][1] * y + matrix[2][2]
        if abs(divisor) <= 1e-12 or (sign is not None and sign != (divisor > 0)):
            return None
        sign = divisor > 0
        tx = (matrix[0][0] * x + matrix[0][1] * y + matrix[0][2]) / divisor
        ty = (matrix[1][0] * x + matrix[1][1] * y + matrix[1][2]) / divisor
        if not (isfinite(tx) and isfinite(ty)):
            return None
        result.append([tx, ty])
    transformed = _polygon(result)
    return None if transformed is None else _position(*transformed)


def _frame_index(topology):
    frames: dict[str, dict] = {}
    conflicts = {}
    for frame in topology.get("coordinate_frames", []):
        uid = frame.get("uid")
        if uid in frames and frames[uid] != frame:
            conflicts[uid] = "坐标系定义重复且不一致"
        else:
            frames.setdefault(uid, frame)
    return frames, conflicts


def _confirmed_edges(topology, frames, conflicts):
    edges = defaultdict(list)
    invalid = defaultdict(list)
    for transform in topology.get("coordinate_transforms", []):
        if (transform.get("assessment") or {}).get("status") != "confirmed":
            continue
        identifier = transform.get("uid") or "未命名变换"
        source = transform.get("source_frame_uid")
        target = transform.get("target_frame_uid")
        matrix = _matrix(transform)
        if source not in frames or target not in frames:
            if source in frames:
                invalid[source].append(f"{identifier} 引用了不存在的坐标系")
            continue
        if source == target:
            invalid[source].append(f"{identifier} 不能把坐标系映射到自身")
            continue
        if matrix is None:
            invalid[source].append(f"{identifier} 的坐标变换矩阵无效")
            continue
        if frames[source].get("registration_status") == "independent":
            invalid[source].append(f"{identifier} 与独立坐标系状态冲突")
            continue
        edges[source].append({"uid": identifier, "target": target, "matrix": matrix})

    result = {}
    for source, rows in edges.items():
        signatures = {
            (row["target"], tuple(tuple(value for value in matrix_row) for matrix_row in row["matrix"])) for row in rows
        }
        if len(signatures) != 1:
            conflicts[source] = "坐标系存在多个不一致的已确认变换"
            continue
        result[source] = {
            "target": rows[0]["target"],
            "matrix": rows[0]["matrix"],
            "transform_uids": sorted({row["uid"] for row in rows}),
        }
    for source, reasons in invalid.items():
        conflicts[source] = "；".join(sorted(set(reasons)))
    return result


def _resolve_frame(source, frames, edges, conflicts):
    current = source
    matrix = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    transform_uids: list[str] = []
    visited = set()
    while True:
        if current in visited:
            return {"status": "conflict", "reason": "坐标系变换存在环路"}
        visited.add(current)
        if current in conflicts:
            return {"status": "conflict", "reason": conflicts[current]}
        frame = frames.get(current)
        if frame is None:
            return {"status": "unresolved", "reason": f"坐标系 {current} 不存在"}
        registration = frame.get("registration_status")
        edge = edges.get(current)
        if registration == "independent":
            if transform_uids:
                return {"status": "conflict", "reason": f"坐标变换指向未配准的独立坐标系 {current}"}
            return {"status": "unresolved", "reason": f"坐标系 {current} 未配准，保留局部坐标"}
        if edge is None:
            if registration == "root":
                return {
                    "status": "registered",
                    "target": current,
                    "matrix": matrix,
                    "transform_uids": transform_uids,
                }
            if registration == "registered":
                reason = f"坐标系 {current} 缺少已确认且合法的坐标变换"
            else:
                reason = f"坐标系 {current} 的配准状态未确认"
            return {"status": "unresolved", "reason": reason}
        matrix = _multiply(edge["matrix"], matrix)
        transform_uids.extend(edge["transform_uids"])
        current = edge["target"]


def _module_view(module, frames, edges, conflicts, resolutions):
    module_uid = module["uid"]
    geometry = module.get("geometry") or {}
    source_frame = geometry.get("coordinate_frame_uid")
    local = _polygon(geometry.get("polygon"))
    base = {
        "module_uid": module_uid,
        "status": "unresolved",
        "reason": None,
        "source_frame_uid": source_frame,
        "coordinate_frame_uid": source_frame,
        "coordinate_space_uid": None,
        "transform_uids": [],
    }
    if local is None:
        return {
            **base,
            "reason": "模块缺少有效几何",
            "polygon": None,
            "bbox": None,
            "centroid": None,
        }

    local_points, local_shape = local
    local_position = _position(local_points, local_shape)
    if source_frame not in frames:
        return {**base, **local_position, "reason": f"模块引用的坐标系 {source_frame} 不存在"}
    if source_frame not in resolutions:
        resolutions[source_frame] = _resolve_frame(source_frame, frames, edges, conflicts)
    resolution = resolutions[source_frame]
    if resolution["status"] != "registered":
        return {**base, **local_position, "status": resolution["status"], "reason": resolution["reason"]}

    position = _transform_polygon(resolution["matrix"], local_points)
    if position is None:
        return {
            **base,
            **local_position,
            "status": "conflict",
            "reason": "已确认坐标变换不能可靠映射模块几何",
        }
    return {
        **base,
        **position,
        "status": "registered",
        "coordinate_frame_uid": resolution["target"],
        "coordinate_space_uid": resolution["target"],
        "transform_uids": resolution["transform_uids"],
    }


def build_station_space(snapshot: StationSnapshot) -> dict:
    """Build module-indexed coordinates without inventing cross-frame registration."""
    if not isinstance(snapshot, StationSnapshot):
        raise TypeError("station space view expects a StationSnapshot")
    frames, conflicts = _frame_index(snapshot.topology)
    edges = _confirmed_edges(snapshot.topology, frames, conflicts)
    resolutions: dict[str, dict] = {}
    modules = {}
    space_modules = defaultdict(list)
    space_sources = defaultdict(set)
    for module in snapshot.topology.get("modules", []):
        uid = module["uid"]
        if uid in modules:
            raise ValueError("Repeated station module UID")
        view = _module_view(module, frames, edges, conflicts, resolutions)
        modules[uid] = view
        if view["status"] == "registered":
            space_modules[view["coordinate_space_uid"]].append(uid)
            space_sources[view["coordinate_space_uid"]].add(view["source_frame_uid"])

    spaces = {
        root: {
            "coordinate_space_uid": root,
            "frame": deepcopy(frames[root]),
            "source_frame_uids": sorted(space_sources[root]),
            "module_uids": sorted(uid for uid in space_modules[root]),
        }
        for root in sorted(space_modules)
    }
    registered = sum(view["status"] == "registered" for view in modules.values())
    unresolved = sum(view["status"] == "unresolved" for view in modules.values())
    conflict = sum(view["status"] == "conflict" for view in modules.values())
    if not modules:
        status = "empty"
    elif conflict:
        status = "conflict"
    elif registered == len(modules) and len(spaces) == 1:
        status = "complete"
    elif registered:
        status = "partial"
    else:
        status = "unresolved"
    return {
        "schema_version": 1,
        "status": status,
        "spaces": spaces,
        "modules": modules,
        "summary": {
            "module_count": len(modules),
            "registered_module_count": registered,
            "unresolved_module_count": unresolved,
            "conflict_module_count": conflict,
            "space_count": len(spaces),
        },
    }
