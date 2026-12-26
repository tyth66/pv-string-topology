"""Original drawing pixels and spatial coverage for an independent fact submission."""
from collections import defaultdict
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from itertools import islice, pairwise
from math import ceil, floor, isfinite

import pymupdf
from shapely import box, get_coordinates, get_parts, union_all

from pv_topology.contracts.artifacts import fingerprint
from .source_cache import source_cache_key
from pv_topology.contracts.geometry import as_bbox, clamp_bbox
from .pdf_views import pdf_crops, render_pdf_page


def render_original(context, unit, *, bbox=None, scale=2):
    bounds = unit["bbox"]
    crop = as_bbox(bounds if bbox is None else bbox)
    if crop is None or clamp_bbox(crop, bounds) != crop:
        raise ValueError("Expected a nonempty rectangle inside the page in display points")
    if type(scale) not in (float, int) or not isfinite(scale) or scale <= 0:
        raise ValueError("Expected a positive finite PDF scale")
    key = unit["source_id"]
    if "layout" in unit:
        from .units import render_layout

        image, details = render_layout(context.layouts[key], unit["layout"], crop)
        return layout_view(unit, crop, details, image), image
    rect = pymupdf.Rect(crop)
    if rect.is_empty:
        raise ValueError("Empty PDF crop")
    with pymupdf.open(stream=context.originals[key], filetype="pdf") as pdf:
        pix, effective = render_pdf_page(pdf[unit["page"] - 1], rect, scale)
    image = pix.tobytes("png")
    return pdf_view(unit, crop, scale, effective, pix, image), image


def layout_view(unit, crop, details, image):
    pix = pymupdf.Pixmap(image)
    view = dict(unit_id=unit["unit_id"], source_id=unit["source_id"], layout=unit["layout"], bbox=crop,
                width=pix.width, height=pix.height, can_cite=not details["texts_omitted"],
                png_sha256=sha256(image).hexdigest())
    if "text_cluster_bbox" in details:
        view["text_cluster_bbox"] = details["text_cluster_bbox"]
    return view


def pdf_view(unit, crop, scale, effective, pix, image):
    return dict(unit_id=unit["unit_id"], source_id=unit["source_id"], page=unit["page"], bbox=crop,
                scale=float(scale), effective_scale=effective, can_cite=effective >= 1,
                width=pix.width, height=pix.height, png_sha256=sha256(image).hexdigest())


def _missing_rectangles(bounds, covered):
    if covered is None:
        yield bounds
        return
    # All observations are axis-aligned. Between consecutive y edges every gap is rectangular.
    for gap in get_parts(box(*bounds).difference(covered)):
        left, _, right, _ = gap.bounds
        levels = sorted(set(get_coordinates(gap)[:, 1]))
        for top, bottom in pairwise(levels):
            for part in get_parts(gap.intersection(box(left, top, right, bottom))):
                if part.area:
                    yield list(part.bounds)


def coverage_gaps(units, views):
    areas = defaultdict(list)
    for view in views:
        if view["can_cite"]:
            area = box(*view["bbox"])
            if "text_cluster_bbox" in view:
                area = area.difference(box(*view["text_cluster_bbox"]))
            areas[view["unit_id"]].append(area)
    coverage = {unit: union_all(rects) for unit, rects in areas.items()}
    gaps = {}
    for key, page in units.items():
        missing = sorted(_missing_rectangles(page["bbox"], coverage.get(key)))
        if missing:
            gaps[key] = missing
    return coverage, gaps


def view_requests(units, gaps):
    def requests():
        for key, rectangles in gaps.items():
            for bounds in rectangles:
                if "layout" in units[key]:
                    yield dict(action="view", unit_id=key, bbox=bounds)
                else:
                    # A seam narrower than one pixel still needs a visible crop.
                    x, y, right, bottom = bounds
                    if right - x < 1 or bottom - y < 1:
                        bounds = clamp_bbox([floor(x), floor(y), ceil(right), ceil(bottom)], units[key]["bbox"])
                    for crop in pdf_crops(bounds):
                        yield dict(action="view", unit_id=key, bbox=crop, scale=1)

    # Keep very large sheets and multi-booklet plans bounded. Coverage is recomputed on demand.
    limit = 32
    batch = list(islice(requests(), limit + 1))
    return dict(next_views=batch[:limit], has_more=len(batch) > limit)


def _render_key(context, unit, task_id, view, *, rules=None):
    key = source_cache_key(context, unit, task_id=task_id, rules=rules)
    crop = fingerprint([key.location, unit["unit_id"], view["bbox"], view.get("scale", 2)])
    return replace(key, location=("image", crop), parser="render/1:" + key.parser)


def render_review_view(context, unit, *, bbox, scale, task_id, cache):
    """Retain only the trusted renderer's receipt, isolated from the caller's view."""
    view, pixels = render_original(context, unit, bbox=bbox, scale=scale)
    if view["can_cite"]:
        cache.put(_render_key(context, unit, task_id, view), deepcopy(view))
    return view, pixels


def check_sources(report, context, doc, review, *, cache=None):
    units = context.units()
    for view in review["views"]:
        unit = units[view["unit_id"]]
        scale = view.get("scale", 2)
        # Cache the worker's render metadata only. Recheck each submitted view and coverage.
        actual = None
        if cache is not None:
            key = _render_key(context, unit, review["task_id"], view, rules=report.rules)
            actual = cache.get(key)
        if actual is None:
            actual, _ = render_original(context, unit, bbox=view["bbox"], scale=scale)
            if cache is not None:
                cache.put(key, actual)
        if view != actual:
            raise ValueError("SOURCE_REVIEW_IMAGE_MISMATCH")
    coverage, gaps = coverage_gaps(units, review["views"])
    for unit, rectangles in gaps.items():
        report.issue("INCOMPLETE_PAGE_VIEW", unit, locations=[dict(unit_id=unit, bbox=b) for b in rectangles],
                     **view_requests(units, {unit: rectangles}))
    for row in doc["evidence"]:
        unit = row["unit_id"]
        if unit not in coverage or not coverage[unit].covers(box(*row["bbox"])):
            report.issue("EVIDENCE_NOT_VIEWED", row["id"], locations=[dict(unit_id=unit, bbox=row["bbox"])])
    if context.parent_version and not review["difference_basis"].strip():
        report.issue("REVISION_BASIS_REQUIRED")
    _check_count(report, doc, review, units)
    report.checked_rules("source_review")


def _check_count(report, doc, review, units):
    count = sum(obj["kind"] == "string" for obj in doc["objects"])
    expected = review["expected_count"]
    observation = review["independent"]
    if expected is not None and expected != count:
        if not observation or not review["difference_basis"].strip():
            report.issue("INDEPENDENT_COUNT_REQUIRED", expected=expected, observed=count)
            return
    elif observation is None and review["count_record"]:
        # A repeated count inherits the evidence obligation of its last actual revision.
        revisions = reversed(review["count_record"]["revisions"])
        observation = next((r["independent_review"] for r in revisions
                            if r["previous_count"] is not None and r["previous_count"] != r["count"]), None)
    if not observation:
        return
    if observation["count"] != count:
        report.issue("INDEPENDENT_COUNT_CONFLICT", expected=count, observed=observation["count"])
    def location(ref):
        return ref["source_id"], ref.get("page"), ref.get("layout")

    pages = {location(v["source_ref"]) for v in observation["views"]}
    for row in doc["survey"]:
        unit = row["unit_id"]
        if "wiring" in row["roles"] and not row.get("duplicate_of") and location(units[unit]) not in pages:
            report.issue("INDEPENDENT_COUNT_COVERAGE", unit)
