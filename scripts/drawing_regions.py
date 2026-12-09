"""Describe individual extraction regions in the original coordinate frames."""

from itertools import combinations
from math import isfinite


def pdf_regions(config):
    return [{**region, "region_id": f"P{region['page']}R{i}"}
            for i, region in enumerate(config["regions"], 1)]


def cad_regions(profile):
    if "extract_regions" in profile:
        return [{"mode": profile["mode"], **options, "region_id": f"C{i}"}
                for i, options in enumerate(profile["extract_regions"], 1)]
    return [{**profile["extract"], "mode": profile["mode"], "region_id": "C1"}]


def ordered_box(values):
    return (isinstance(values, list) and len(values) == 4
            and all(type(value) in (int, float) and isfinite(value) for value in values)
            and values[0] < values[2] and values[1] < values[3])


def overlap(a, b):
    return max(a[0], b[0]) < min(a[2], b[2]) and max(a[1], b[1]) < min(a[3], b[3])


def validate_regions(regions, frame, bound_key):
    if not regions or any(not ordered_box(r.get(bound_key)) for r in regions):
        raise ValueError("Each extraction region needs ordered bounds.")
    for a, b in combinations(regions, 2):
        if frame(a) == frame(b) and overlap(a[bound_key], b[bound_key]):
            raise ValueError(f"Extraction regions {a['region_id']} and {b['region_id']} overlap in the source.")
