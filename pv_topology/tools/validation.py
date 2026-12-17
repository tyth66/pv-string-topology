"""Whole-book coverage, electrical checks and issue review."""

from collections import Counter
from pathlib import Path

from pv_topology.contracts import ARTIFACT_PATHS as ROLES
from pv_topology.extract.discovery import cad_rectangles
from pv_topology.topology.checks import collect_issues
from pv_topology.topology.corrections import review_issues
from pv_topology.workflow.glyph_evidence import glyph_review_summary
from pv_topology.workflow.units import _drawing_document, pending_review, scan_without_outlines

from .planning import ExtractionPlan


def _label_candidates(manifest, references):
    labelled = {label["string_id"] for label in manifest["labels"] if label.get("label_text")}
    candidates = {}
    for route in manifest["routes"]:
        ref = route.get("source_ref") or {}
        if route["string_id"] in labelled or "unit_id" not in ref:
            continue
        bounds = references.get(ref["region_id"], {}).get("bbox")
        crop = ref.get("bbox") or bounds
        if not crop:
            continue
        margin = max(crop[2] - crop[0], crop[3] - crop[1]) * .3 or 1
        crop = [crop[0] - margin, crop[1] - margin, crop[2] + margin, crop[3] + margin]
        if bounds:
            crop = [max(crop[0], bounds[0]), max(crop[1], bounds[1]),
                    min(crop[2], bounds[2]), min(crop[3], bounds[3])]
        candidates.setdefault(ref["unit_id"], []).append({**ref, "route_id": route["route_id"], "bbox": crop})
    return candidates


def _unit_results(results):
    units = {}
    for record in results.values():
        entry = units.setdefault(record["unit_id"], {"status": "done", "error": None,
                                                     "modules": 0, "strings": 0, "routes": 0})
        if record["status"] != "done" and entry["status"] != "failed":
            entry.update(status=record["status"], error=record["error"])
        for key in ("modules", "strings", "routes"):
            entry[key] += record.get(key, 0)
    return units


def _module_check(topology, config, checks, complete):
    summary = topology["summary"]
    counts = [item["declared_module_count"] for item in topology["strings"]]
    totals = {"design": config.get("declared_totals", {}).get("module_count"),
              "inventory": summary["module_count"], "assigned": summary["assigned_module_count"],
              "string_total": sum(counts) if counts and None not in counts else None}
    known = {value for value in totals.values() if value is not None}
    consistent = None
    if complete:
        if len(known) > 1 or any(item["type"] == "count_mismatch" for item in checks):
            consistent = False
        elif None not in totals.values():
            consistent = True
    return {**totals, "consistent": consistent}


def _coverage(ledger, pending, config, topology, units, drawings=None):
    def component_centers(unit, drawings):
        if not drawings or unit.get("kind") != "layout":
            return None
        source_ref = unit.get("source_ref") or {}
        if source_ref.get("layout") != "Model":
            return None
        layer = (unit.get("signals") or {}).get("module_layer")
        path = drawings.get(source_ref.get("source_id", "main"))
        if not layer or path is None:
            return None
        path = Path(path)
        if path.suffix.lower() != ".dxf" or not path.is_file():
            return None
        document = _drawing_document(path)
        rectangles, modules = cad_rectangles(document.layout("Model"))
        frame_sizes = {(frame["layer"], *frame["size"])
                       for frame in (unit.get("signals") or {}).get("frame_candidates") or []
                       if frame.get("size")}
        outlines = [(size, count) for size, count in modules.most_common(20) if size not in frame_sizes]
        peak = max((count for _, count in outlines), default=0)
        accepted = {(short, long) for (outline_layer, short, long), count in outlines
                    if outline_layer == layer and count >= max(1, peak * .5)}
        centers = tuple((rectangle["handle"],
                         (rectangle["bbox"][0] + rectangle["bbox"][2]) / 2,
                         (rectangle["bbox"][1] + rectangle["bbox"][3]) / 2)
                        for rectangle in rectangles
                        if rectangle["layer"] == layer
                        and (rectangle["short"], rectangle["long"]) in accepted)
        expected = (unit.get("signals") or {}).get("module_like")
        return centers if expected is None or len(centers) == expected else None

    def inside(outer, inner):
        tolerance = max(abs(outer[2] - outer[0]), abs(outer[3] - outer[1]), 1) * 1e-9
        return (inner[0] >= outer[0] - tolerance and inner[1] >= outer[1] - tolerance
                and inner[2] <= outer[2] + tolerance and inner[3] <= outer[3] + tolerance)

    def contains(region, point):
        tolerance = max(abs(region[2] - region[0]), abs(region[3] - region[1]), 1) * 1e-9
        return (region[0] - tolerance <= point[0] <= region[2] + tolerance
                and region[1] - tolerance <= point[1] <= region[3] + tolerance)

    def overlaps(left, right):
        tolerance = max(abs(left[2] - left[0]), abs(left[3] - left[1]),
                        abs(right[2] - right[0]), abs(right[3] - right[1]), 1) * 1e-9
        return (min(left[2], right[2]) - max(left[0], right[0]) > tolerance
                and min(left[3], right[3]) - max(left[1], right[1]) > tolerance)

    def explained_cad_array(unit, drawings):
        if unit.get("kind") != "layout":
            return 0
        decision = ledger["decisions"].get(unit["unit_id"], {})
        reason = decision.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return 0
        regions = [region for region in ledger["regions"] if region["unit_id"] == unit["unit_id"]]
        drawing_regions = [region["bounds"] for region in decision.get("regions") or []
                           if region["role"] == "drawing" and region.get("bounds")]
        wiring = [region["bounds"] for region in regions
                  if region["role"] == "wiring" and region.get("bounds")]
        centers = component_centers(unit, drawings)
        if centers is not None:
            seen, explained = set(), 0
            for handle, x, y in centers:
                identity = handle or ("xy", round(x, 6), round(y, 6))
                if identity in seen or any(contains(region, (x, y)) for region in wiring):
                    continue
                if any(contains(region, (x, y)) for region in drawing_regions):
                    seen.add(identity)
                    explained += 1
            return explained
        seen, explained = set(), 0
        for frame in unit["signals"].get("frame_candidates") or []:
            bbox, count = frame.get("bbox"), frame.get("component_like", 0)
            if not isinstance(bbox, list) or len(bbox) != 4 or count <= 0:
                continue
            key = tuple(round(value, 6) for value in bbox)
            if key in seen or not any(inside(region, bbox) for region in drawing_regions):
                continue
            if any(overlaps(region, bbox) for region in wiring):
                continue
            seen.add(key)
            explained += count
        return explained

    problems = [{"type": "unclassified", "unit_id": unit["unit_id"],
                 "source_ref": {**unit["source_ref"], "unit_id": unit["unit_id"]},
                 "description": ("Inspect the scan. Use reference/system for schematic connections or supply "
                                 "raster_wiring for a full-page scanned array." if scan_without_outlines(unit)
                                 else "Classify this page or layout before delivery.")}
                for unit in ledger["units"] if unit["unit_id"] in pending]
    for unit in ledger["units"]:
        decision = ledger["decisions"].get(unit["unit_id"], {})
        measured = unit["signals"].get("array_like")
        result = units.get(unit["unit_id"])
        explained = explained_cad_array(unit, drawings)
        if (result and result["status"] == "done" and measured and measured > result["modules"] + explained
                and any(entry["role"] == "wiring" and entry["unit_id"] == unit["unit_id"]
                        for entry in ledger["regions"])):
            problem = {"type": "unexplained_array", "unit_id": unit["unit_id"],
                       "source_ref": {**unit["source_ref"], "unit_id": unit["unit_id"]},
                       "outline_candidates": measured, "observed": result["modules"],
                       "description": "Check unaccounted outlines against wiring crops and repeated views."}
            if explained:
                problem.update(explained=explained,
                               unexplained=measured - result["modules"] - explained)
            problems.append(problem)
        if (decision.get("decision") in ("ignore", "reference") and not decision.get("duplicate_of")
                and not decision.get("reason") and "wiring" in unit["suggested"]["roles"]):
            problems.append({"type": "unexplained_array", "unit_id": unit["unit_id"],
                             "source_ref": {**unit["source_ref"], "unit_id": unit["unit_id"]},
                             "description": "Explain the excluded wiring candidate or add its regions."})
    declared = config.get("declared_totals", {})
    for field in ("module_count", "string_count"):
        if field in declared and declared[field] != topology["summary"][field]:
            problems.append({"type": "declared_total_mismatch", "field": field, "expected": declared[field],
                             "observed": topology["summary"][field], "source_ref": declared.get("source_ref"),
                             "description": f"Booklet {field} differs from the design total."})
    return problems


def _station_assignment_issues(ledger, topology):
    wiring = [region for region in ledger.get("regions") or [] if region["role"] == "wiring"]
    if not wiring or topology["summary"]["assigned_module_count"]:
        return []
    unit_ids = {region["unit_id"] for region in wiring}
    source_refs = [{**unit["source_ref"], "unit_id": unit["unit_id"]}
                   for unit in ledger["units"] if unit["unit_id"] in unit_ids]
    return [{"type": "station_unassigned", "unit_ids": sorted(unit_ids), "source_refs": source_refs,
             "description": "Wiring regions exist but no component has a valid string path."}]


def validate_station(plan: ExtractionPlan, assembly: dict, topology: dict) -> dict:
    """Check a compiled candidate against every page, layout and declared total."""
    task_id, task, mode = plan.task_id, plan.task, plan.mode
    config, ledger, pending = plan.config, plan.ledger, plan.pending
    changes, duplicates = plan.changes, plan.duplicates
    manifest, merge = assembly["manifest"], assembly["merge"]
    results, references, problems = assembly["results"], assembly["references"], assembly["problems"]
    checks = collect_issues(topology, manifest)
    required = {region["region_id"] for region in ledger["regions"]
                if plan.mode != "manual_pdf" or region["role"] == "access"}
    if set(results) != required:
        raise ValueError("Station validation needs observations from every planned region.")
    units = _unit_results(results)
    drawings = {name: entry["drawing"] for name, entry in (task.get("sources") or {}).items()
                if entry.get("drawing")}
    drawings.setdefault("main", task["drawing"])
    checks.extend(_coverage(ledger, pending, config, topology, units, drawings))
    checks.extend(_station_assignment_issues(ledger, topology))
    if not pending and not problems and not topology["strings"] and not topology["modules"]:
        checks.append({"type": "empty_scope", "description": "No wiring or string observations. Check scope."})
    candidates = _label_candidates(manifest, references)
    crops = {entry["route_id"]: entry["bbox"] for entries in candidates.values() for entry in entries}
    for issue in checks:
        if issue.get("type") == "missing_label" and issue.get("route_id") in crops:
            issue["source_ref"] = {**(issue.get("source_ref") or {}), "bbox": crops[issue["route_id"]]}
    issues = review_issues(checks, changes, references)
    topology = {**topology, "unresolved": issues["issues"]}
    if any(record["status"] == "failed" for record in results.values()) or any(
            item["type"] == "source_changed" for item in problems):
        status = "failed"
    elif pending:
        status = "needs_classification"
    elif issues["open"]:
        status = "needs_correction"
    else:
        status = "completed_with_unresolved" if issues["unresolved"] else "completed"
    relations = topology["electrical_topology"]["string_connections"]
    reviews = {region_id: record["glyph_review"] for region_id, record in results.items()
               if record.get("glyph_review")}
    public_results = {region_id: {key: value for key, value in record.items() if key != "glyph_review"}
                      for region_id, record in results.items()}
    result = {"status": status, "task_id": task_id, "mode": mode, "source": task["source"],
              "units": [uid for uid, record in units.items() if record["status"] == "done"],
              "pending_units": pending, "duplicates": duplicates, "merge": merge,
              "coverage": {"total": len(ledger["units"]), "classified": len(ledger["units"]) - len(pending)},
              "unit_results": units, "region_results": public_results,
              "topology_summary": topology["summary"],
              "module_check": _module_check(topology, config, checks, not pending and not problems),
              "relations": {name: dict(Counter(row[f"{name}_status"] for row in relations))
                            for name in ("inverter", "mppt", "terminal")},
              "label_candidates": sum(len(items) for items in candidates.values()),
              "open_issues": issues["open"], "unresolved_issues": issues["unresolved"], "artifacts": ROLES}
    review = glyph_review_summary(reviews)
    if review:
        result["glyph_review"] = review
    if pending:
        result["pending_review"] = pending_review(ledger, pending)
    return {"manifest": manifest, "topology": topology, "issues": issues, "labels": candidates, "result": result}
