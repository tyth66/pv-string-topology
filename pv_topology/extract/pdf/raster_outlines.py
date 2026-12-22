"""Trace dark ink in a scanned PDF crop as filled paths in original display coordinates."""

from typing import Any
from itertools import pairwise
import re

from PIL import Image
import pymupdf
from shapely import box, get_parts, union_all


def ink_threshold(histogram):
    """Find the grayscale split with the greatest between-class variance."""
    pixels = sum(histogram)
    weighted_total = sum(level * count for level, count in enumerate(histogram))
    ink_count = ink_weight = 0
    best_score, threshold = 0, None
    for level, count in enumerate(histogram):
        ink_count += count
        ink_weight += level * count
        paper_count = pixels - ink_count
        if not paper_count:
            break
        if ink_count:
            score = (ink_weight * pixels - weighted_total * ink_count) ** 2 / (ink_count * paper_count)
            if score > best_score:
                best_score, threshold = score, level
    return threshold


def raster_outline_paths(page, bounds):
    scale = 4
    pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=pymupdf.Rect(bounds),
                             colorspace=pymupdf.csGRAY, alpha=False, annots=False)
    image = Image.frombytes("L", (pixmap.width, pixmap.height), pixmap.samples)
    threshold = ink_threshold(image.histogram())
    if threshold is None:
        return []

    mask = image.tobytes().translate(bytes(level <= threshold for level in range(256)))
    width, height = image.size
    # Each dark run is one strip. Their union separates ink components and preserves counters.
    strips = [box(match.start(), y, match.end(), y + 1) for y in range(height)
              for match in re.finditer(rb"\x01+", mask[y * width:(y + 1) * width])]
    paths = []
    for contour in get_parts(union_all(strips)):
        x0, y0, x1, y1 = contour.bounds
        if not (0 < x0 < x1 < width and 0 < y0 < y1 < height):
            continue
        items: list[Any] = []
        for ring in (contour.exterior, *contour.interiors):
            points = [((x + pixmap.x) / scale, (y + pixmap.y) / scale) for x, y in ring.coords]
            items.extend(("l", first, second) for first, second in pairwise(points))
        paths.append({
            "type": "f", "fill": (0, 0, 0), "items": items,
            "bbox_pt": [(x0 + pixmap.x) / scale, (y0 + pixmap.y) / scale,
                        (x1 + pixmap.x) / scale, (y1 + pixmap.y) / scale],
        })
    return paths
