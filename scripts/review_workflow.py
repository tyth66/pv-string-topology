"""Build structured review inputs and check the consistency of a completed run."""

from collections import Counter, defaultdict
from itertools import combinations, pairwise
import json
from math import dist, isfinite
from pathlib import Path
import re
from statistics import median
from tempfile import TemporaryDirectory

from compile_topology import ManifestError, arr, compile_manifest, pair, require
from inspect_source import source_info
from review_checks import delivery_coverage, holdout_locator_matches, scope_issues, scope_locator_issues


def scope_template(discovery, mode=None):
    if "pages" in discovery:
        if mode not in (None, "pdf"):
            raise ValueError("PDF discovery requires PDF mode.")
        mode = "pdf"
        regions = [{"pages": [page["page"]], "decision": None, "reason": ""} for page in discovery["pages"]]
    else:
        if mode not in ("cad_polyline", "cad_segmented"):
            raise ValueError("Specify cad_polyline or cad_segmented after reviewing CAD discovery.")
        regions = [{"layout": layout["layout"], "decision": None, "reason": ""} for layout in discovery["layouts"]]
    return {"source_sha256": discovery["source_sha256"], "mode": mode,
            "scope": {"regions": regions, "calibration_string_ids": [], "holdouts": []}}


def assemble_profile(discovery, fragments):
    from extract_topology import verify_table_sources
    from reviewed_access import verify_reviewed_access
    from reviewed_labels import verify_reviewed_labels

    profile = {"source_sha256": discovery["source_sha256"]}
    origins = {}
    for path, data in fragments:
        if not isinstance(data, dict):
            raise ValueError(f"{path}: provide a profile fragment object.")
        for key, value in data.items():
            if key in profile and value != profile[key]:
                raise ValueError(f"{path}: conflicting profile field {key!r}.")
            profile[key] = value
            origins.setdefault(key, path.parent)
    original = Path(discovery["source"])
    if source_info(original)["sha256"] != profile["source_sha256"]:
        raise ValueError("Discovery no longer matches the original.")
    if original.suffix.lower() == ".pdf":
        from extract_pdf_strings import validate_calibration

        if profile["mode"] != "pdf":
            raise ValueError("PDF discovery requires PDF mode.")
        validate_calibration(profile["calibration"])
    elif profile["mode"] not in ("cad_polyline", "cad_segmented"):
        raise ValueError("CAD discovery requires a CAD extraction mode.")
    verify_table_sources(profile, origins.get("calibration", origins.get("access", original.parent)))
    verify_reviewed_access(profile, origins.get("reviewed_access", original.parent))
    verify_reviewed_labels(profile, origins.get("reviewed_labels", original.parent))
    if issues := scope_issues(profile, discovery):
        return {"status": "review_scope", "issues": issues}
    return {"status": "profile_ready", "profile": profile}


def pdf_calibration_report(source, calibration, atlas=None, overlay_dir=None, locations=()):
    from extract_pdf_strings import build_manifest, prepare

    geometry = {key: value for key, value in calibration.items() if key not in ("access_table", "access_tables")}
    sheets = []
    with TemporaryDirectory() as folder:
        output = Path(folder) / "probe"
        prepare(source, geometry, output, quiet=True)
        prepared = json.loads((output / "prepared.json").read_text(encoding="utf-8"))
        if atlas is not None and prepared["glyphs"]:
            atlas.parent.mkdir(parents=True, exist_ok=True)
            with atlas.open("xb") as stream:
                stream.write((output / "glyph-atlas.png").read_bytes())
            for name in prepared["glyph_review_sheets"]:
                if name == "glyph-atlas.png":
                    sheets.append(str(atlas))
                    continue
                page = atlas.with_name(name.replace("glyph-atlas", atlas.stem, 1))
                with page.open("xb") as stream:
                    stream.write((output / name).read_bytes())
                sheets.append(str(page))
    regions = pdf_preflight_regions(prepared)
    if not prepared["glyphs"]:
        for issue in build_manifest(prepared, {})["unresolved"]:
            ref = issue.get("source_ref", {})
            for region in regions:
                if region["region_id"] == ref.get("region_id") and issue not in region["issues"]:
                    region["issues"].append({key: value for key, value in issue.items() if key != "candidate_paths"})
    overlays = []
    if overlay_dir is not None:
        from render_pdf_source_overlay import render

        raw_regions = prepared["regions"]
        candidate_view = {"source": {**prepared["source"], "regions": raw_regions},
                          "inventory": {"modules": [m for region in raw_regions for m in region["modules"]]},
                          "routes": [route for region in raw_regions for route in region["routes"]],
                          "labels": [label for region in raw_regions for label in region["labels"]]}
        overlays = list(map(str, render(source, candidate_view, [], overlay_dir, 2400, label_boxes=True)))
    report = {"source": prepared["source"], "regions": regions, "outlined_glyph_templates": len(prepared["glyphs"]),
              "glyph_atlas": str(atlas) if atlas is not None and prepared["glyphs"] else None,
              "glyph_review_sheets": sheets, "overlays": overlays}
    if locations:
        report["local_evidence"] = pdf_local_evidence(prepared, locations)
    return report


def pdf_preflight_regions(prepared, *, include_components=False):
    from shapely.geometry import LineString

    regions = []
    for region in prepared["regions"]:
        owners = Counter(mid for route in region["routes"] for mid in route["ordered_module_ids"])
        regions.append({key: region[key] for key in ("page", "region_id", "bounds_pt", "source_module_count")}
                       | {"modules": len(region["modules"]), "routes": len(region["routes"]),
                          "labels": len(region["labels"]),
                          "route_candidates": [{"source_ref": route["source_ref"],
                                                "bbox_pt": list(LineString(route["source_polyline_pt"]).bounds)}
                                               for route in region["routes"]],
                          "unassigned": sum(owners[m["module_id"]] == 0 for m in region["modules"]),
                          "shared_components": [m["source_ref"] for m in region["modules"] if owners[m["module_id"]] > 1],
                          "issues": list(region["unresolved"])})
        if include_components:
            regions[-1]["component_candidates"] = [
                {**module["source_ref"], "module_id": module["module_id"]} for module in region["modules"]
            ]
            regions[-1]["label_readings"] = [
                {key: label[key] for key in ("source_ref", "glyphs", "label_text") if key in label}
                for label in region["labels"]
            ]
            if "raster_wiring" not in region:
                cable_issues = defaultdict(list)
                for issue in region["unresolved"]:
                    if "points_pt" in issue:
                        cable_issues["no_component_crossings"].append(issue)
                    elif "cable axis requires review" in issue["description"]:
                        cable_issues["axis_requires_review"].append(issue)
                current = regions[-1]
                competing = defaultdict(list)
                shared = {mid for mid, count in owners.items() if count > 1}
                for route in region["routes"]:
                    for mid in shared.intersection(route["ordered_module_ids"]):
                        competing[mid].append(route["source_ref"])
                current["calibration_stages"] = {
                    "module_style": region["calibration"]["module"].get("style") or "closed_outlines",
                    "linework": {
                        "encoding": region["calibration"]["cable"]["encoding"],
                        "axes_with_crossings": current["routes"],
                        "axes_without_crossings": len(cable_issues["no_component_crossings"]),
                        "axes_requiring_review": len(cable_issues["axis_requires_review"]),
                        "shared_components": len(current["shared_components"]),
                        "conflict_examples": [
                            {"source_ref": module["source_ref"], "competing_axes": competing[module["module_id"]][:4]}
                            for module in region["modules"] if module["module_id"] in competing
                        ][:3],
                        "width_trials": region.get("width_trials", []),
                        "examples": {key: issues[:3] for key, issues in cable_issues.items()},
                    },
                    "labels": {"runs": current["labels"], "decoded_runs": sum(
                        "label_text" in label for label in current["label_readings"]),
                        "unmapped_runs": sum("glyphs" in label and "label_text" not in label
                                             for label in current["label_readings"])},
                }
            regions[-1]["boundary_gaps"] = {
                "label_candidates_outside_crop": region.get("boundary_label_candidates", []),
                "cable_candidates_clipped_by_crop": [issue["source_ref"] for issue in region["unresolved"]
                                                     if issue.get("source_ref", {}).get("reason") == "clipped_by_bounds"],
            }
            if "raster_wiring" in region:
                regions[-1]["raster_wiring"] = region["raster_wiring"]
            if candidates := region.get("crosshatched_component_candidates"):
                regions[-1]["crosshatched_component_candidates"] = candidates
        else:
            regions[-1]["label_candidates"] = [label["source_ref"] for label in region["labels"]]
    return regions


def pdf_shared_labels(regions):
    """Report original label overlap for checking whether pages repeat a wiring view."""
    pages = defaultdict(dict)
    for region in regions:
        labels = pages[region["page"]]
        for label in region["label_readings"]:
            if (token := label.get("label_text")) and "?" not in token:
                labels.setdefault(token, label["source_ref"])

    shared = []
    for (first, left), (second, right) in combinations(sorted(pages.items()), 2):
        common = left.keys() & right.keys()
        if common:
            shared.append({"pages": [first, second], "label_counts": [len(left), len(right)],
                           "shared_count": len(common),
                           "examples": [{"label_text": token, "source_refs": [left[token], right[token]]}
                                        for token in sorted(common)[:5]]})
    return sorted(shared, key=lambda pair: -pair["shared_count"])


def pdf_review_followups(regions, scope, shared_labels, distinct_views):
    """Compare prepared geometry and possible repeated views before freezing an extraction scope."""
    pages = defaultdict(list)
    for region in regions:
        if "calibration_stages" in region and region["modules"]:
            pages[region["page"]].append(region)
    # Pairwise shared labels are evidence even if view scales and component counts differ.
    overlaps = {tuple(pair["pages"]): pair for pair in shared_labels
                if set(pair["pages"]) <= pages.keys() and pair["shared_count"] >= min(pair["label_counts"]) * .6}
    totals = {page: sum(region["modules"] for region in group) for page, group in pages.items()}
    labels = {page: sum(region["labels"] for region in group) for page, group in pages.items()}
    views = []
    for target, total in totals.items():
        if labels[target] < 4:
            continue
        others = [page for page in totals if page != target and totals[page] < total and labels[page]]
        # A whole view may be repeated in several smaller details. Counts propose a comparison, not a match.
        if (len(others) >= 2 and sum(totals[page] for page in others) == total
                and abs(sum(labels[page] for page in others) - labels[target]) <= max(2, labels[target] * .05)):
            views.append((target, *others))
    views.extend(overlaps)
    for group in views:
        if any(set(group) < set(other) for other in views):
            continue
        refs = [{"page": page, "bbox": region["bounds_pt"]} for page in group for region in pages[page]]
        if frozenset((ref["page"], tuple(ref["bbox"])) for ref in refs) in distinct_views:
            continue
        return [{
            "kind": "review_duplicate_views", "pages": list(group), "source_refs": refs,
            "module_candidates_by_page": {page: totals[page] for page in group},
            "label_candidates_by_page": {page: labels[page] for page in group},
            "shared_label_examples": [example for pair, overlap in overlaps.items() if set(pair) <= set(group)
                                      for example in overlap["examples"]][:4],
        }]

    repairs = []
    for region in (region for group in pages.values() for region in group):
        linework = region["calibration_stages"]["linework"]
        preset = next((r.get("parameters") for r in scope["regions"]
                       if r["decision"] == "extract" and region["page"] in r.get("pages", [])
                       and r.get("bounds_pt", region["bounds_pt"]) == region["bounds_pt"]), None)
        if preset is None:
            continue
        common = {"region_id": region["region_id"], "source_refs": [{"page": region["page"], "bbox": region["bounds_pt"]}],
                  "parameter_path": ["extraction", "parameters", preset, "cable"],
                  "shared_components": linework["shared_components"], "unassigned": region["unassigned"]}
        if linework["width_trials"]:
            repairs.append({"kind": "calibrate_width", **common,
                            "parameter_path": [*common["parameter_path"], "width_range"],
                            "trials": linework["width_trials"]})
        elif linework["shared_components"]:
            repairs.append({"kind": "resolve_component_ownership", **common,
                            "examples": linework["conflict_examples"]})
    return repairs


def add_pdf_sample_ids(regions, prepared, glyph_map):
    """Expose the compilation ID and original route locator without exposing member order."""
    from extract_pdf_strings import build_manifest

    manifest = build_manifest(prepared, glyph_map)
    routes = {route["string_id"]: route["source_ref"] for route in manifest["routes"]}
    ids = defaultdict(set)
    match_issues = {}
    for label in manifest["labels"]:
        if label.get("label_text") is not None:
            ids[json.dumps(label["source_ref"], sort_keys=True)].add(label["string_id"])
    for issue in manifest["unresolved"]:
        if issue.get("reason") == "pdf_label_route_match":
            match_issues[json.dumps(issue["source_ref"], sort_keys=True)] = issue["candidate_paths"]
        for label in issue.get("candidate_labels", []):
            match_issues[json.dumps(label["source_ref"], sort_keys=True)] = [issue["source_ref"]]
    for region, original in zip(regions, prepared["regions"], strict=True):
        stages = region.get("calibration_stages")
        label_config = original["calibration"]["label"]
        pattern = label_config.get("id_pattern")
        statuses = Counter()
        for label in region["label_readings"]:
            key = json.dumps(label["source_ref"], sort_keys=True)
            candidates = ids[key]
            if len(candidates) == 1:
                sid, = candidates
                label["candidate_string_id"] = sid
                if sid in routes:
                    label["candidate_route_ref"] = routes[sid]
            if stages is None:
                continue
            paths = match_issues.get(key, [])
            status = "binding_not_retained"
            if any(glyph not in glyph_map for glyph in label.get("glyphs", [])):
                status = "unmapped_glyphs"
            elif "candidate_route_ref" in label:
                status = "bound"
            elif "glyphs" in label and pattern is not None and not re.fullmatch(pattern, label["label_text"]):
                status = "configured_pattern_mismatch"
            elif key in match_issues and all(
                path.get("distance_pt", 0) > label_config["match_distance_pt"] for path in paths
            ):
                status = "no_nearby_route"
            elif paths:
                status = "route_match_requires_review"
            statuses[status] += 1
            label["calibration_match"] = {"status": status, "candidate_paths": paths[:3]}
        if stages is not None:
            stages["labels"].update(decoded_runs=region["labels"] - statuses["unmapped_glyphs"],
                                    unmapped_runs=statuses["unmapped_glyphs"], bound_runs=statuses["bound"],
                                    match_statuses=dict(statuses))


def compare_pdf_calibration(regions, prepared, glyph_distance, previous):
    previous = {(entry["page"], tuple(entry["bounds_pt"])): entry for entry in previous}
    measured = []
    for report, original in zip(regions, prepared["regions"], strict=True):
        if "calibration_stages" not in report:
            continue
        stages = report["calibration_stages"]
        params = {f"{group}.{field}": value for group in ("module", "cable", "label")
                  for field, value in original["calibration"][group].items()}
        params["glyph_distance"] = glyph_distance
        counts = {key: report[key] for key in ("modules", "routes", "labels", "unassigned")}
        counts.update({key: value for key, value in stages["linework"].items() if isinstance(value, int)})
        counts.update({key: value for key, value in stages["labels"].items() if isinstance(value, int)})
        entry = {key: report[key] for key in ("page", "bounds_pt")}
        entry.update(parameters=params, counts=counts)
        if prior := previous.get((report["page"], tuple(report["bounds_pt"]))):
            prior_params, prior_counts = prior["parameters"], prior["counts"]
            changed = sorted(key for key in params.keys() | prior_params.keys()
                             if key not in params or key not in prior_params or params[key] != prior_params[key])
            deltas = {key: counts[key] - prior_counts[key] for key in sorted(counts.keys() & prior_counts.keys())
                      if counts[key] != prior_counts[key]}
            comparison = ({"changed_parameters": changed, "count_delta": deltas} if changed or counts != prior_counts
                          else prior.get("comparison"))
            if comparison is not None:
                entry["comparison"] = report["calibration_comparison"] = comparison
        measured.append(entry)
    return measured


def pdf_holdout_binding_issues(regions, samples, identity):
    """Check sample locators without comparing the independently read members or order."""
    if not isinstance(samples, list):
        return []
    by_page = defaultdict(list)
    for region in regions:
        by_page[region["page"]].extend(row for row in region["label_readings"] if "candidate_string_id" in row)
    issues = []
    for sample in samples:
        if not isinstance(sample, dict) or not (sid := sample.get("string_id")):
            continue
        ref, wire = sample.get("label_ref"), sample.get("route_ref")
        if not isinstance(ref, dict) or not isinstance(wire, dict) or not isinstance(ref.get("page"), int):
            continue
        bindings = [row for row in by_page.get(ref["page"], [])
                    if holdout_locator_matches(ref, row["source_ref"], identity)]
        if len(bindings) != 1:
            continue
        binding, = bindings
        candidate = binding["candidate_string_id"]
        route = binding.get("candidate_route_ref", {})
        if sid != candidate:
            issues.append(f"{sid}: the cited PDF label has candidate_string_id {candidate}. Confirm the original "
                          "label and use its preflight string ID.")
        if route.get("seqnos") and not wire.get("seqnos"):
            issues.append(f"{sid}: route_ref needs original PDF drawing sequences for the vector line. "
                          "Check candidate_route_ref against the original.")
        elif route.get("path_items") and wire.get("seqnos") == route["seqnos"] and not wire.get("path_items"):
            issues.append(f"{sid}: route_ref needs path_items to distinguish strokes on the same PDF drawing sequence.")
    return issues


def pdf_local_evidence(prepared, requests):
    from shapely.geometry import LineString, Point, box

    from drawing_regions import ordered_box

    if not isinstance(requests, list):
        raise ValueError("Local evidence requests must be a JSON array of page and bbox selections.")
    regions_by_page = defaultdict(list)
    for region in prepared["regions"]:
        regions_by_page[region["page"]].append(region)
    selected = []
    for number, request in enumerate(requests, 1):
        page, bounds = request["page"], request["bbox"]
        if type(page) is not int or page not in regions_by_page or not ordered_box(bounds):
            raise ValueError(f"Local selection {number}: choose a calibrated page and an ordered original PDF box.")
        crop = box(*bounds)
        components, wires, labels = [], [], []
        for region in regions_by_page[page]:
            for module in region["modules"]:
                ref = module["source_ref"]
                x0, y0, x1, y1 = ref["bbox"]
                center = (x0 + x1) / 2, (y0 + y1) / 2
                if crop.covers(Point(center)):
                    components.append({"center_pt": list(center), "source_ref": ref})
            for route in region["routes"]:
                path = LineString(route["source_polyline_pt"])
                if crop.intersects(path):
                    wires.append({"source_ref": route["source_ref"], "bbox_pt": list(path.bounds)})
            labels.extend(ref for label in region["labels"] if (ref := label["source_ref"]).get("bbox")
                          and crop.intersects(box(*ref["bbox"])))
        selected.append({"id": request.get("id", number), "page": page, "bbox": bounds,
                         "components": components, "label_candidates": labels, "route_candidates": wires})
    return selected


def pdf_geometry_signatures(source, requests, pdf_rect, *, calibration=False):
    import pymupdf

    from extract_pdf_linework import stroked_subpaths
    from inspect_source import pdf_page

    reports = [None] * len(requests)
    by_page = defaultdict(list)
    for index, spec in enumerate(requests):
        by_page[spec["page"]].append((index, spec))
    with pymupdf.open(source) as document:
        for page, selections in by_page.items():
            boxes = [pdf_rect(document, page, spec["bbox"]) for _, spec in selections]
            page_data = pdf_page(document[page - 1], detailed=True)
            drawings = page_data["paths"]
            sections = []
            for path in drawings:
                for points, ref in stroked_subpaths(path):
                    xs, ys = zip(*points)
                    bbox = [min(xs), min(ys), max(xs), max(ys)]
                    span = max(bbox[2] - bbox[0], bbox[3] - bbox[1])
                    sections.append(((tuple(path["stroke"]), round(path["width_pt"], 3)), span, ref, bbox))
            for (index, spec), bounds in zip(selections, boxes):
                report = pdf_geometry_region(page, spec["bbox"], bounds, drawings, sections)
                if calibration:
                    report.update(pdf_calibration_measurements(page_data, bounds))
                    report["outline_counts"]["split_rectangles"] = report.pop("split_rectangle_count")
                    if "scope_region_index" in spec:
                        report["scope_region_index"] = spec["scope_region_index"]
                reports[index] = report
    return {"source": source_info(source.resolve()), "regions": reports}


def pdf_geometry_region(page, requested_bbox, bounds, drawings, sections):
    import pymupdf

    from extract_pdf_linework import ribbon_axes, triangle_strips

    paths = [path for path in drawings if bounds.contains(pymupdf.Rect(path["bbox_pt"]))]
    outlines, samples, strips = Counter(), {}, defaultdict(list)
    for path in paths:
        ops = path["items"]
        if path["type"] == "s" and path["stroke"] and len(ops) == 1 and ops[0][0] in ("qu", "re"):
            if ops[0][0] == "qu":
                _, a, b, c, _ = ops[0]
                dimensions = dist(a, b), dist(b, c)
            else:
                rect = pymupdf.Rect(ops[0][1])
                dimensions = rect.width, rect.height
            size = tuple(round(n, 2) for n in sorted(dimensions))
            key = size, tuple(path["stroke"])
            outlines[key] += 1
            samples.setdefault(key, {"seqnos": [path["seqno"]], "bbox": path["bbox_pt"]})
        elif path["type"] == "fs" and path["width_pt"] == 0 and path["fill"]:
            for ends, width in ribbon_axes(path["items"]):
                strips["filled-stroked-ribbons", tuple(path["fill"])].append((width, dist(*ends), path["seqno"], ends))
    for seqno, fill, ends, width, area in triangle_strips(paths):
        length = dist(*ends)
        if width * length / area <= 1.55:
            strips["filled-triangles", tuple(fill)].append((width, length, seqno, ends))
    strokes = defaultdict(list)
    for key, span, ref, bbox in sections:
        if (bounds.x0 <= bbox[0] <= bbox[2] <= bounds.x1
                and bounds.y0 <= bbox[1] <= bbox[3] <= bounds.y1):
            strokes[key].append((span, ref, bbox))
    stroke_candidates = []
    for (color, width), items in sorted(strokes.items(), key=lambda entry: -len(entry[1]))[:30]:
        spans = [span for span, _, _ in items]
        sections = sorted(items, key=lambda entry: -entry[0])
        stroke_candidates.append({
            "encoding": "stroked-polylines", "stroke": color, "width_pt": width, "count": len(items),
            "span_range_pt": [min(spans), max(spans)], "span_median_pt": median(spans),
            "longest_examples": [{"source_ref": {"page": page, "seqnos": [ref["seqno"]],
                                                 "path_items": [ref], "coordinate_frame": "pdf_display_pt"},
                                  "bbox_pt": bbox} for _, ref, bbox in sections[:3]]
        })
    strip_candidates = []
    for (encoding, fill), items in strips.items():
        ranked = sorted(items, key=lambda item: item[1])

        def example(item):
            width, length, seq, ends = item
            return {"source_ref": {"page": page, "seqnos": [seq, seq + 1] if encoding == "filled-triangles" else [seq],
                                   "coordinate_frame": "pdf_display_pt"},
                    "width_pt": width, "length_pt": length, "axis_pt": sorted(ends)}

        widths = [item[0] for item in items]
        strip_candidates.append({
            "encoding": encoding, "fill": fill, "count": len(items),
            "width_median_pt": median(widths), "width_range_pt": [min(widths), max(widths)],
            "length_median_pt": median(item[1] for item in items),
            "length_range_pt": [ranked[0][1], ranked[-1][1]],
            "sample_seqnos": list(dict.fromkeys(item[2] for item in items))[:5],
            "shortest_examples": [example(item) for item in ranked[:3]],
            "longest_examples": [example(item) for item in reversed(ranked[-3:])],
        })
    return {"page": page, "bbox": requested_bbox, "path_count": len(paths),
                    "outline_counts": {"closed_paths": outlines.total()},
                    "outline_candidates": [{"size_pt": size, "stroke": color, "count": count,
                                            "sample": samples[(size, color)],
                                            "parameters": {"size_pt": size, "stroke": color},
                                            "example_parameters": {"size_pt": size, "size_tolerance_pt": .02,
                                                                   "stroke": color}}
                                           for (size, color), count in outlines.most_common(30)],
                    "strip_candidates": strip_candidates,
                    "stroke_candidates": stroke_candidates}


def pdf_calibration_measurements(page, bounds):
    from pymupdf import Rect

    from discover_topology import NUMBERED_LABEL, PV_LABEL
    from pdf_glyph_runs import fragmented_dash_candidates
    from pdf_split_shapes import rectangle_outlines

    split_rectangles, examples = Counter(), {}
    paths_by_seqno = {path["seqno"]: path for path in page["paths"]}
    for bbox, seqnos in rectangle_outlines(page["paths"], list(bounds)):
        if len(seqnos) < 2:
            continue
        a, b, c, d = bbox
        size = tuple(sorted((round(c - a, 2), round(d - b, 2))))
        stroke = tuple(paths_by_seqno[seqnos[0]]["stroke"])
        split_rectangles[size, stroke] += 1
        examples.setdefault((size, stroke), {"page": page["page"], "bbox": bbox, "seqnos": seqnos})

    native_labels = [{"label_text": w["text"], "source_ref": {"page": page["page"], "bbox": w["bbox_pt"]}}
                     for w in page["words"] if bounds.contains(Rect(w["bbox_pt"]))
                     and (NUMBERED_LABEL.search(w["text"]) or PV_LABEL.search(w["text"]))]
    glyphs = Counter()
    glyph_refs = defaultdict(list)
    for path in page["paths"]:
        a, b, c, d = path["bbox_pt"]
        if not (bounds.contains(Rect(a, b, c, d)) and 0 < d - b and c - a <= 2 * (d - b)):
            continue
        if path["type"] == "s" and len(path["items"]) == 1 and path["items"][0][0] in ("qu", "re"):
            continue
        stroke, fill = tuple(path["stroke"] or ()), tuple(path["fill"] or ())
        key = stroke, fill, path["width_pt"], round(d - b, 1)
        glyphs[key] += 1
        if len(glyph_refs[key]) < 3:
            glyph_refs[key].append({"page": page["page"], "bbox": path["bbox_pt"], "seqnos": [path["seqno"]]})
    dash_candidates = fragmented_dash_candidates(page["paths"], list(bounds), page["page"])
    for candidate in dash_candidates:
        boxes = [paths_by_seqno[seq]["bbox_pt"] for seq in candidate["example"]["seqnos"]]
        centers = [(y0 + y1) / 2 for _, y0, _, y1 in boxes]
        candidate["example"]["adjacent_center_y_deltas_pt"] = [round(b - a, 3) for a, b in pairwise(centers)]
    size_counts, colors = Counter(), defaultdict(list)
    for (size, stroke), count in split_rectangles.most_common():
        size_counts[size] += count
        colors[size].append({"stroke": stroke, "count": count, "sample": examples[size, stroke]})
    return {
        "split_rectangle_count": split_rectangles.total(),
        "segmented_outline_sizes": [{"size_pt": size, "count": count, "strokes": colors[size]}
                                    for size, count in size_counts.most_common(12)],
        "segmented_outline_candidates": [
            {"size_pt": size, "stroke": stroke, "count": count, "sample": examples[size, stroke],
             "parameters": {"style": "segmented_rectangles", "stroke": stroke, "size_bands_pt": [
                 [round(length - .01, 3), round(length + .01, 3)] for length in size]}}
            for (size, stroke), count in split_rectangles.most_common(12)],
        "native_label_candidates": native_labels[:20],
        "fragmented_dash_candidates": dash_candidates,
        "glyph_shape_candidates": [
            {"stroke": stroke or None, "fill": fill or None, "width_pt": width, "height_pt": height,
             "count": count, "sample_refs": glyph_refs[(stroke, fill, width, height)]}
            for (stroke, fill, width, height), count in glyphs.most_common(12)],
    }


def scope_calibration_candidates(source, scope, discovery, *, previous=()):
    selected = [(index, region) for index, region in enumerate(scope["regions"]) if region["decision"] == "extract"]
    if "pages" not in discovery:
        layouts = {layout["layout"]: layout for layout in discovery["layouts"]}
        return {"format": "cad", "regions": [
            {"scope_region_index": index, "bounds": region["bounds"], "measurement_scope": "layout",
             **{key: layouts[region["layout"]][key] for key in (
                 "layout", "outline_candidates", "insert_candidates", "wire_candidates", "text_candidates")}}
            for index, region in selected]}

    from review_source import pdf_rect

    bounds = {page["page"]: page["bounds_pt"] for page in discovery["pages"]}
    requests = [{"page": page, "bbox": region.get("bounds_pt", bounds[page]), "scope_region_index": index}
                for index, region in selected for page in region["pages"]]
    def crop_key(region):
        return region["page"], tuple(region["bbox"])

    cached = {crop_key(region): region for region in previous}
    pending = [request for request in requests if crop_key(request) not in cached]
    identity = {"file": discovery["source"], "sha256": discovery["source_sha256"]}
    measured = {}
    if pending:
        fresh = pdf_geometry_signatures(source, pending, pdf_rect, calibration=True)
        if fresh["source"] != identity:
            raise ValueError("The original PDF changed during measurement. Discover the current revision again.")
        measured = {crop_key(region): region for region in fresh["regions"]}
    measurements = {**cached, **measured}
    report = {"source": identity, "regions": []}
    for request in requests:
        key = crop_key(request)
        report["regions"].append({**measurements[key], "scope_region_index": request["scope_region_index"],
                                  "measurement": "reused" if key in cached else "measured"})
    signatures = defaultdict(list)
    for region in report["regions"]:
        for candidate in region["strip_candidates"]:
            candidate["parameters"] = {"encoding": candidate["encoding"], "fill": [candidate["fill"]],
                                       "width_range": candidate["width_range_pt"]}
        for candidate in region["stroke_candidates"]:
            # The measured stroke family is grouped at .001 pt precision.
            width = candidate["width_pt"]
            candidate["parameters"] = {"encoding": candidate["encoding"], "stroke": [candidate["stroke"]],
                                       "width_range": [max(0, round(width - .0005, 5)), round(width + .0005, 5)]}
        signature = (
            tuple(sorted((tuple(item["size_pt"]), tuple(item["stroke"])) for item in region["outline_candidates"])),
            tuple(sorted((tuple(item["size_pt"]), tuple(item["stroke"]))
                         for item in region["segmented_outline_candidates"])),
            tuple(sorted((item["encoding"], tuple(item["fill"]), round(item["width_median_pt"], 2))
                         for item in region["strip_candidates"])),
            tuple(sorted((tuple(item["stroke"]), item["width_pt"]) for item in region["stroke_candidates"])),
            bool(region["native_label_candidates"]),
            tuple(sorted((tuple(item["stroke"] or ()), tuple(item["fill"] or ()), item["width_pt"] or 0, item["height_pt"])
                         for item in region["glyph_shape_candidates"])),
        )
        if any(signature):
            signatures[signature].append({"page": region["page"], "scope_region_index": region["scope_region_index"]})
    return {"format": "pdf", **report,
            "matching_measurement_groups": [locations for locations in signatures.values() if len(locations) > 1]}


def pdf_holdout_refs(source, calibration, scope):
    import pymupdf
    from shapely.geometry import Polygon

    from drawing_regions import pdf_regions
    from extract_pdf_strings import module_outlines, prepare, validate_calibration
    from inspect_source import pdf_page

    validate_calibration(calibration)
    if any("raster_wiring" in region for region in calibration["regions"]):
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "prepared"
            geometry = {key: value for key, value in calibration.items() if key not in ("access_table", "access_tables")}
            prepare(source, geometry, output, quiet=True)
            return prepared_holdout_refs(json.loads((output / "prepared.json").read_text()), scope)
    samples = scope["holdouts"]
    pages = {sample["label_ref"]["page"] for sample in samples if "ordered_module_points" in sample}
    outlines = {page: [] for page in pages}
    with pymupdf.open(source) as document:
        if any(type(number) is not int or not 1 <= number <= len(document) for number in pages):
            raise ValueError("Each sampled outline must be on an original PDF page.")
        geometries = {number: pdf_page(document[number - 1], detailed=True) for number in pages}
        for region in pdf_regions(calibration):
            number = region["page"]
            if number not in pages:
                continue
            module = region["module"]
            excluded = {tuple(sorted(item["seqnos"])) for item in module.get("exclude_outlines", [])}
            for corners, seqnos, bounds in module_outlines(geometries[number]["paths"], module, region["bounds_pt"]):
                if tuple(sorted(seqnos)) not in excluded:
                    outlines[number].append((Polygon(corners), {"page": number, "seqnos": seqnos, "bbox": bounds}))
    return resolve_pdf_holdout_points(scope, outlines)


def prepared_holdout_refs(prepared, scope, *, issues=None):
    from shapely.geometry import Polygon

    pages = {ref["page"] for sample in scope["holdouts"] if isinstance(sample, dict)
             and "ordered_module_points" in sample and isinstance((ref := sample.get("label_ref")), dict)
             and type(ref.get("page")) is int}
    outlines = {number: [] for number in pages}
    for region in prepared["regions"]:
        if region["page"] not in pages:
            continue
        for module in region["modules"]:
            ref = {key: module["source_ref"][key] for key in ("page", "seqnos", "bbox") if key in module["source_ref"]}
            polygon = Polygon([(x - region["offset_x_pt"], region["page_height_pt"] - y)
                               for x, y in module["polygon"]])
            outlines[region["page"]].append((polygon, ref))
    return resolve_pdf_holdout_points(scope, outlines, issues=issues)


def resolve_pdf_holdout_points(scope, outlines, *, issues=None):
    from shapely.geometry import Point
    from shapely.strtree import STRtree

    indices = {number: STRtree([polygon for polygon, _ in entries]) for number, entries in outlines.items()}
    resolved, errors = [], []
    for sample in scope["holdouts"]:
        if not isinstance(sample, dict) or "ordered_module_points" not in sample:
            resolved.append(sample)
            continue
        sid = sample.get("string_id", "<sample>")
        label = sample.get("label_ref")
        number = label.get("page") if isinstance(label, dict) else None
        points = sample["ordered_module_points"]
        if type(number) is not int or number not in indices or not isinstance(points, list) or not points:
            errors.append(f"{sid}: record a label on a calibrated PDF page and a nonempty sequence of component points.")
            resolved.append({key: value for key, value in sample.items() if key != "ordered_module_refs"})
            continue
        locations, seen = [], {}
        start = len(errors)
        for position, point in enumerate(points, 1):
            if (not isinstance(point, list) or len(point) != 2
                    or any(type(value) not in (int, float) or not isfinite(value) for value in point)):
                errors.append(f"{sid}: point {position} must contain two finite PDF coordinates.")
                continue
            hits = indices[number].query(Point(point), predicate="within")
            if len(hits) != 1:
                errors.append(f"{sid}: point {position} {point} must be inside one original component outline.")
                continue
            ref = outlines[number][hits[0]][1]
            key = ("seqnos", tuple(ref["seqnos"])) if "seqnos" in ref else ("bbox", tuple(ref["bbox"]))
            if key in seen:
                errors.append(f"{sid}: points {seen[key]} and {position} identify the same original component "
                              f"outline ({key[0]} {list(key[1])}).")
                continue
            locations.append(ref)
            seen[key] = position
        entry = {key: value for key, value in sample.items() if key not in ("ordered_module_points", "ordered_module_refs")}
        if len(errors) == start:
            entry["ordered_module_refs"] = locations
        resolved.append(entry)
    if issues is None and errors:
        raise ValueError("; ".join(errors))
    if issues is not None:
        issues.extend(errors)
    return {**scope, "holdouts": resolved}


def path_checks(manifest, topology):
    from shapely.geometry import LineString, Polygon

    from linework_chains import interior_passages

    routes = {row["string_id"]: row for row in manifest["routes"]}
    modules = topology["modules"]
    visited, checked, unavailable, issues = 0, 0, [], []
    for string in topology["strings"]:
        sid, order = string["string_id"], string["ordered_module_ids"]
        points = routes.get(sid, {}).get("source_polyline_xy")
        if not order or points is None:
            unavailable.append(sid)
            continue
        field = f"{sid}.source_polyline_xy"
        try:
            points = [pair(point, field) for point in arr(points, field)]
            require(len(set(map(tuple, points))) >= 2, f"{field} needs at least two distinct points")
        except ManifestError as exc:
            issues.append(str(exc))
            continue
        line = LineString(points)
        stations = []
        for mid in order:
            polygon = Polygon(modules[mid]["polygon"])
            crossing = line.intersection(polygon).difference(polygon.boundary)
            passages = interior_passages(line, crossing, polygon.centroid)
            if passages:
                stations.append(passages[0][1])
                visited += 1
            else:
                issues.append(f"{sid}/{mid}: no interior crossing on the recorded source path.")
        forward = all(a < b for a, b in pairwise(stations))
        reverse_allowed = string["direction_basis"] == "canonical"
        if not forward and not (reverse_allowed and all(a > b for a, b in pairwise(stations))):
            issues.append(f"{sid}: component order differs from crossings along the recorded source path.")
        checked += 1
    return {"checked_strings": checked, "checked_crossings": visited, "unavailable": unavailable}, issues


def audit_delivery(result):
    from source_locators import SourceLocators, independent_device_location
    from string_review import string_review

    def load(name):
        return json.loads((result / name).read_text(encoding="utf-8"))

    discovery, coverage, index = (load(name) for name in ("discovery.json", "coverage.json", "string-review.json"))
    manifest, topology, report = (load(name) for name in
                                  ("extraction_manifest.json", "pv_string_topology.json", "validation_report.json"))
    source = source_info(Path(discovery["source"]))
    digest = source["sha256"]
    issues = []
    if any(document["source_sha256"] != digest for document in (discovery, coverage, index)):
        issues.append("Discovery, coverage or string review source identity does not match the original.")
    if "drawing" in discovery:
        drawing = source_info(Path(discovery["drawing"]["file"]))
        if drawing["sha256"] != discovery["drawing"]["sha256"]:
            issues.append("Extraction drawing no longer matches discovery.")
    else:
        drawing = source
    if Path(source["file"]).suffix.lower() == ".dwg":
        receipt = load("work/conversion-source.json")
        if receipt != {"original_sha256": digest, "converted_sha256": drawing["sha256"]}:
            issues.append("DWG conversion receipt does not connect the original and extraction drawing.")
    if manifest["source"]["sha256"] != drawing["sha256"]:
        issues.append("Extraction manifest source identity does not match the extraction drawing.")
    rebuilt, rebuilt_report = compile_manifest(manifest)
    rows = string_review(manifest, rebuilt)
    if rebuilt != topology or rebuilt_report != report or index["rows"] != rows:
        issues.append("Topology, validation report or review index differ from the manifest.")
    profile = load("work/profile.json")
    if profile["source_sha256"] != digest:
        issues.append("Reviewed profile belongs to another original.")
    plan = load("work/holdout-plan.json")
    recomputed = delivery_coverage(profile, discovery, manifest, rebuilt, rebuilt_report, plan, rows, digest)
    if differences := [key for key, value in recomputed.items() if key not in coverage or coverage[key] != value]:
        issues.append("Saved coverage differs from recomputed coverage for: " + ", ".join(differences) + ".")
    locators = SourceLocators(drawing)
    issues.extend(scope_locator_issues(profile["scope"].get("regions", []), locators))
    for field in ("reviewed_labels", "reviewed_access", "reviewed_source_issues"):
        for position, entry in enumerate(profile.get(field, []), 1):
            refs = [entry[key] for key in ("source_ref", "route_ref", "plan_ref", "access_ref",
                                         "device_ref", "access_block_ref") if entry.get(key)]
            refs.extend(entry.get("source_refs", []))
            refs.extend(entry.get("field_refs", {}).values())
            for ref in refs:
                try:
                    locators.resolve(ref)
                except (OSError, ValueError) as exc:
                    issues.append(f"{field}[{position}]: invalid original evidence: {exc}")
    for label in manifest["labels"]:
        for claim in label.get("inverter_claims", []):
            try:
                locators.resolve(claim["source_ref"])
            except (OSError, ValueError) as exc:
                issues.append(f"{label['string_id']}: invalid per-string inverter evidence: {exc}")
        if device_ref := label.get("device_ref"):
            try:
                if not independent_device_location(locators.resolve(label["source_ref"]), locators.resolve(device_ref)):
                    raise ValueError("Device and printed label share the same source location.")
            except (OSError, ValueError) as exc:
                issues.append(f"{label['string_id']}: invalid device evidence: {exc}")
    if "pages" in discovery:
        import pymupdf
        from shapely.geometry import LineString, MultiLineString

        sequences = {page: set() for page in range(1, len(discovery["pages"]) + 1)}
        tolerances = {region["region_id"]: region["calibration"]["cable"]["join_tolerance"]
                      for region in manifest["source"].get("regions", [])
                      if region.get("calibration", {}).get("cable", {}).get("encoding") == "stroked-polylines"}
        raster_regions = {region["region_id"] for region in manifest["source"].get("regions", [])
                          if "raster_wiring" in region.get("calibration", {})}
        for entry in (*manifest["inventory"]["modules"], *manifest["labels"], *manifest["routes"]):
            locator = entry.get("source_ref", {})
            if locator.get("region_id") in raster_regions:
                refs = [locator]
                trace = entry.get("raster_trace")
                if trace:
                    refs.append(trace["bracket_ref"])
                    refs.extend(gap["source_ref"] for span in trace["spans"] for gap in span["gaps"])
                for claim in entry.get("electrical_assignment", {}).get("claims", []):
                    refs.extend(claim[key] for key in ("source_ref", "bracket_ref", "route_ref") if key in claim)
                try:
                    for ref in refs:
                        locators.resolve(ref)
                except (OSError, ValueError) as exc:
                    issues.append(f"Invalid scanned PDF evidence: {exc}")
            if locator.get("seqnos"):
                sequences[locator["page"]].update(locator["seqnos"])
            if "path_items" in locator:
                try:
                    resolved = locators.resolve(locator)
                    if points := entry.get("source_polyline_pt"):
                        cited = MultiLineString(resolved["stroke_sections"])
                        tolerance = tolerances[locator["region_id"]]
                        if LineString(points).hausdorff_distance(cited) > tolerance / 2 + .002:
                            raise ValueError(f"{entry['string_id']}: path differs from the cited original PDF strokes.")
                except (OSError, KeyError, ValueError) as exc:
                    issues.append(f"Invalid PDF stroke evidence: {exc}")
        with pymupdf.open(source["file"]) as original:
            for page, refs in sequences.items():
                if refs and refs - {drawing["seqno"] for drawing in original[page - 1].get_drawings()}:
                    issues.append(f"PDF page {page}: a compiled drawing reference is absent from the original.")
    path_result, path_issues = path_checks(manifest, rebuilt)
    issues.extend(path_issues)
    gates = {key: value for key, value in recomputed.items() if key.endswith("_pass")}
    return {"status": "inconsistent" if issues else recomputed["status"], "recomputed_status": recomputed["status"],
            "source_sha256": digest,
            "gates": gates, "scope_issues": recomputed["scope_review"], "issues": issues,
            "summary": rebuilt_report["summary"], "paths": path_result,
            "electrical_summary": recomputed["electrical_summary"], "unresolved": rebuilt["unresolved"]}
