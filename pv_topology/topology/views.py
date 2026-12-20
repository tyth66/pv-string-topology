"""Identify detail views of a larger PDF wiring plan in original display coordinates."""

from collections import Counter, defaultdict
from dataclasses import dataclass

import numpy as np
from shapely.geometry import LineString


@dataclass
class Trace:
    route: dict
    label: dict
    boxes: np.ndarray
    line: LineString

    @property
    def center(self):
        return self.boxes.reshape(-1, 2).mean(axis=0)


def _fit(detail, overview):
    anchors = [(trace.center, overview[code].center) for code, trace in detail.items()
               if code in overview and trace.label.get("label_text") and "?" not in trace.label["label_text"]
               and trace.label["label_text"] == overview[code].label.get("label_text")
               and len(trace.boxes) == len(overview[code].boxes)]
    if len(anchors) < 3:
        return None
    x, y = np.asarray(anchors).transpose(1, 0, 2)
    result = fit_uniform_scale(x, y)
    if result is not None and result[0] < 1:
        return result


def fit_uniform_scale(x, y):
    """Median slopes keep a misplaced label from moving all other strings."""
    axis = np.ptp(x, axis=0).argmax()
    order = x[:, axis].argsort()
    left, right = order[:len(order) // 2], order[-(len(order) // 2):]
    dx = x[right, axis] - x[left, axis]
    dy = y[right, axis] - y[left, axis]
    if not dx.any():
        return None
    scale = np.median(dy[dx > 0] / dx[dx > 0])
    if scale <= 0:
        return None
    return scale, np.median(y - scale * x, axis=0)


def _match(trace, primary, scale, offset):
    if len(trace.boxes) != len(primary.boxes) or trace.route["status"] != primary.route["status"]:
        return None
    if (trace.route.get("direction_basis") == "verified_polarity"
            and primary.route.get("direction_basis") != "verified_polarity"):
        return None
    boxes = primary.boxes
    tolerance = .05 * np.min(boxes[:, 2:] - boxes[:, :2])
    projected = trace.boxes * scale + np.tile(offset, 2)
    directions = [step for step in (1, -1) if np.max(np.abs(projected[::step] - boxes)) <= tolerance]
    if len(directions) != 1:
        return None
    line = LineString(np.asarray(trace.line.coords) * scale + offset)
    if line.hausdorff_distance(primary.line) > tolerance:
        return None
    return directions[0]


def _associate(detail, overview, unlabeled):
    fit = _fit(detail, overview)
    if fit is None:
        return None
    scale, offset = fit
    matches = []
    for code, trace in detail.items():
        if not trace.label.get("label_text") or "?" in trace.label["label_text"]:
            continue
        primary = overview.get(code)
        if not primary or trace.label["label_text"] != primary.label.get("label_text"):
            continue
        step = _match(trace, primary, scale, offset)
        if step:
            matches.append((trace, primary, step))
    if len(matches) < 3:
        return None
    # A single row of equally spaced strings cannot establish two-dimensional coverage.
    centers = np.array([p.center for _, p, _ in matches])
    spread = np.linalg.svd(centers - centers.mean(axis=0), compute_uv=False)
    if spread[1] < np.median([min(p.boxes[0, 2:] - p.boxes[0, :2]) for _, p, _ in matches]):
        return None
    anchors = len(matches)
    for trace in detail.values():
        if trace.label.get("label_text") or trace.route["route_id"] not in unlabeled:
            continue
        candidates = [(trace, primary, step) for code, primary in overview.items()
                      if code not in detail and primary.label.get("label_text") and "?" not in primary.label["label_text"]
                      and (step := _match(trace, primary, scale, offset))]
        if len(candidates) == 1:
            matches.extend(candidates)
    counts = Counter(p.route["route_id"] for _, p, _ in matches)
    unique = [m for m in matches if counts[m[1].route["route_id"]] == 1]
    return unique, dict(scale=float(scale), offset_pt=offset.tolist(), anchors=anchors,
                        matched=len(unique), geometry_only=len(unique) - anchors,
                        geometry_only_codes=[p.label["string_id"] for d, p, _ in unique if not d.label.get("label_text")])


def associate_views(records, modules, unlabeled):
    """Yield only unambiguous region pairs. Explicit registrations and joins take precedence."""
    if len({src.get("page") for src, _, _ in records if src.get("mode") == "pdf"}) < 2:
        return
    boxes = {m["module_id"]: m["source_ref"]["bbox"] for m in modules
             if (m.get("source_ref") or {}).get("coordinate_frame") == "pdf_display_pt"
             and m["source_ref"].get("bbox") and len(m.get("source_refs", [])) == 1}
    owners = Counter(mid for _, _, r in records if r for mid in (r.get("ordered_module_ids") or r.get("member_ids") or []))
    regions = defaultdict(list)
    for source, label, route in records:
        if (source.get("mode") == "pdf" and source.get("page") and route
                and not source.get("physical_id") and not source.get("transform")):
            regions[source["region_id"]].append((source, label, route))
    if len(regions) < 2:
        return
    views = {}
    for region, entries in regions.items():
        counts = Counter(label["string_id"] for _, label, _ in entries)
        traces = {}
        for _, label, route in entries:
            ids = route.get("ordered_module_ids") or []
            code = label["string_id"]
            if (counts[code] != 1 or len(ids) < 2 or route.get("status") not in ("traced", "inferred")
                    or route.get("member_ids") or route.get("confirmed_segments")
                    or not route.get("source_polyline_pt") or route.get("continuations")
                    or any(mid not in boxes or owners[mid] != 1 for mid in ids)):
                continue
            traces[code] = Trace(route, label, np.array([boxes[mid] for mid in ids]), LineString(route["source_polyline_pt"]))
        views[region] = traces
    details = set()
    for region in sorted(regions, key=lambda key: -len(regions[key])):
        source = regions[region][0][0]
        candidates = []
        for key, entries in regions.items():
            other = entries[0][0]
            if (key in details or len(entries) <= len(regions[region]) or source["page"] == other["page"]
                    or source.get("source_id") != other.get("source_id") or source.get("roof") != other.get("roof")):
                continue
            if result := _associate(views[region], views[key], unlabeled):
                matches, report = result
                report.update(detail=region, overview=key, unmatched=len(regions[region]) - len(matches))
                candidates.append((matches, report))
        if len(candidates) == 1:
            details.add(region)
            yield candidates[0]
