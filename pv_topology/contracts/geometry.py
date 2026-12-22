"""Coordinate and bounding-box helpers shared by workflow and automation layers."""

from __future__ import annotations

import math
from typing import Any

from shapely import get_parts, line_merge
from shapely.geometry import Point


def as_bbox(value: Any) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    if any(not isinstance(item, (int, float)) or isinstance(item, bool) for item in value):
        return None
    numbers = [float(item) for item in value]
    if not all(math.isfinite(item) for item in numbers):
        return None
    return numbers


def clamp_bbox(bbox: list[float], outer: list[float]) -> list[float] | None:
    x0, y0 = max(bbox[0], outer[0]), max(bbox[1], outer[1])
    x1, y1 = min(bbox[2], outer[2]), min(bbox[3], outer[3])
    if x0 >= x1 or y0 >= y1:
        return None
    return [x0, y0, x1, y1]


def bbox_iou(left: list[float], right: list[float]) -> float:
    overlap = clamp_bbox(left, right)
    if not overlap:
        return 0.0
    x0, y0, x1, y1 = overlap
    inter = (x1 - x0) * (y1 - y0)
    area = ((left[2] - left[0]) * (left[3] - left[1])
            + (right[2] - right[0]) * (right[3] - right[1]) - inter)
    return inter / area if area > 0 else 0.0


def same_bbox(left: list[float] | None, right: list[float] | None) -> bool:
    return bool(left and right and all(abs(a - b) <= 1e-6 for a, b in zip(left, right)))


def expand_bbox(bbox: list[float], outer: list[float], fraction: float) -> list[float] | None:
    width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad = max(width, height) * fraction
    return clamp_bbox([bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad], outer)


def normalized_bounds(value: Any, outer: list[float], *, y_up: bool) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        numbers = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(item) for item in numbers):
        return None
    if max(numbers) <= 1.0:
        numbers = [item * 1000.0 for item in numbers]
    if any(item < 0 or item > 1000 for item in numbers):
        return None
    nx0, ny0, nx1, ny1 = numbers
    if nx0 >= nx1 or ny0 >= ny1:
        return None
    x0 = outer[0] + (outer[2] - outer[0]) * nx0 / 1000.0
    x1 = outer[0] + (outer[2] - outer[0]) * nx1 / 1000.0
    if y_up:
        y_a = outer[3] - (outer[3] - outer[1]) * ny0 / 1000.0
        y_b = outer[3] - (outer[3] - outer[1]) * ny1 / 1000.0
        y0, y1 = min(y_a, y_b), max(y_a, y_b)
    else:
        y0 = outer[1] + (outer[3] - outer[1]) * ny0 / 1000.0
        y1 = outer[1] + (outer[3] - outer[1]) * ny1 / 1000.0
    return clamp_bbox([x0, y0, x1, y1], outer)


def interior_passages(line, crossing, center):
    """Rank connected interior crossings by their distance to the component center."""
    parts = [crossing] if crossing.geom_type == "LineString" else get_parts(line_merge(crossing))
    passages = []
    for part in parts:
        if part.length > 0:
            start, end = sorted(line.project(Point(part.coords[i])) for i in (0, -1))
            passages.append((part.distance(center), start, end))
    return sorted(passages)
