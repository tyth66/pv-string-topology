"""One booklet ledger, regional extractions and a single station topology."""

import json
import re
import shutil
import subprocess
from collections import Counter
from copy import deepcopy
from math import isfinite
from pathlib import Path

from pv_topology.contracts import ARTIFACT_PATHS
from pv_topology.workspace import TaskStore, invalidate_result_files

from pv_topology.extract.calibration import pdf_overlap_review
from pv_topology.topology.corrections import apply_electrical, apply_geometry, correct_rows, review_issues, update_changes
from pv_topology.extract.discovery import cad_candidates, cad_rectangles, pdf_candidates
from pv_topology.extract.sources import source_info
from pv_topology.topology.merge import merge_manifests
from pv_topology.topology.compile import compile_manifest, expand_grid, read_json, write_json
from pv_topology.workflow.units import (access_spec_error, build_units, classify_units as classify_ledger, _drawing_document,
                           pending_review, plan_regions, record_view, render_layout, scan_without_outlines,
                           view_matches_unit)
from pv_topology.extract.access.region import apply_region_access
from pv_topology.extract.region_extraction import extract_region, locate_objects, source_ref
from pv_topology.topology.checks import collect_issues

WORKSPACE = Path.cwd().resolve()
RUNS = WORKSPACE / "runs"
DRAWINGS = {".pdf", ".dxf", ".dwg"}
ROLES = ARTIFACT_PATHS


def task_store():
    """Return a TaskStore bound to the current compatibility workspace paths."""
    return TaskStore(WORKSPACE, runs=RUNS)


def _source_path(value):
    path = (task_store().root / value).resolve()
    if path.suffix.lower() not in DRAWINGS:
        raise ValueError(f"Unsupported drawing format: {path.suffix}")
    if not path.is_file():
        raise ValueError(f"Drawing not found: {path}")
    return path


def _task_directory(task_id):
    return task_store().task_directory(task_id)


def _convert_dwg(source, directory):
    if shutil.which("dwg2dxf") is None:
        raise ValueError("DWG input requires dwg2dxf from LibreDWG; convert the drawing to DXF instead.")
    target = directory / "converted.dxf"
    with (directory / "conversion.log").open("w", encoding="utf-8") as stream:
        subprocess.run(["dwg2dxf", "--as", "r2004", "-o", str(target), str(source)],
                       stdout=stream, stderr=subprocess.STDOUT, check=True)
    return target


def discover(source, reference_sources=None, label_pattern=None):
    references = {name: _source_path(value) for name, value in (reference_sources or {}).items()}
    if "main" in references or "" in references:
        raise ValueError("Use a non-empty reference name other than main.")
    store = task_store()
    task_id = store.new_task_id()
    directory = store.task_directory(task_id, create=True)
    units, sources, inventories = [], {}, {}
    for index, (name, original) in enumerate({"main": _source_path(source), **references}.items()):
        output = directory if index == 0 else directory / f"ref{index}"
        output.mkdir(parents=True, exist_ok=True)
        drawing = _convert_dwg(original, output) if original.suffix.lower() == ".dwg" else original
        sources[name] = {"source": str(original), "drawing": str(drawing), "sha256": source_info(original)["sha256"]}
        if drawing.suffix.lower() == ".pdf":
            inventory = pdf_candidates(drawing, output)
        else:
            inventory = cad_candidates(drawing, re.compile(label_pattern) if label_pattern else None)
            inventory["drawing"] = str(drawing)
        inventories[name] = inventory
        for unit in build_units(inventory):
            unit["source_ref"]["source_id"] = name
            if index:
                unit["unit_id"] = f"ref{index}-{unit['unit_id']}"
            units.append(unit)
    inventory = {**inventories.pop("main"), "references": inventories}
    task = {**sources["main"], "sources": sources, "references": {key: str(path) for key, path in references.items()}}
    store.write_artifact(task_id, "task", task)
    store.write_artifact(task_id, "discovery", inventory)
    store.write_artifact(task_id, "units", {"units": units, "decisions": {}})
    store.write_artifact(task_id, "corrections", {"corrections": []})
    return {"task_id": task_id, "source": task["source"], "inventory": inventory, "units": units}


def _invalidate(directory):
    invalidate_result_files(directory)


def _classification_state(ledger):
    """Normalized saving state: decisions plus viewed records decide what is effectively covered."""
    return json.dumps({"decisions": ledger.get("decisions") or {}, "views": ledger.get("views") or []},
                      sort_keys=True, ensure_ascii=False)


VIEW_REF_FIELDS = ("source_id", "unit_id", "page", "layout", "coordinate_frame", "bbox")


def _view_records(ledger):
    return [view for view in ledger.get("views") or [] if isinstance(view, dict)]


def _reference_unit(ledger, reference):
    unit_id = reference.get("unit_id")
    region_id = reference.get("region_id")
    region_unit = next((region.get("unit_id") for region in ledger.get("regions") or []
                        if region.get("region_id") == region_id), None) if region_id is not None else None
    if region_id is not None and region_unit is None:
        return None
    if unit_id is not None:
        if not any(unit["unit_id"] == unit_id for unit in ledger["units"]):
            return None
        return unit_id if region_id is None or region_unit == unit_id else None
    page, layout = reference.get("page"), reference.get("layout")
    source_id = reference.get("source_id", "main")
    for unit in ledger["units"]:
        source = unit["source_ref"]
        if source.get("source_id", "main") != source_id:
            continue
        if page is not None and source.get("page") == page:
            return unit["unit_id"] if region_id is None or region_unit == unit["unit_id"] else None
        if layout is not None and source.get("layout") == layout:
            return unit["unit_id"] if region_id is None or region_unit == unit["unit_id"] else None
    return region_unit


def _source_matches(view, reference):
    actual = view.get("source_ref") or {}
    fields = [field for field in VIEW_REF_FIELDS if reference.get(field) is not None]
    return bool(fields) and all(reference[field] == actual.get(field) for field in fields)


def _nonoverlay_view_matches(ledger, reference):
    unit_id = _reference_unit(ledger, reference)
    return (unit_id is not None and reference.get("bbox") is not None
            and reference.get("coordinate_frame") is not None and any(
        view_matches_unit(ledger, view, unit_id)
        and view.get("overlay") is False and _source_matches(view, reference)
        for view in _view_records(ledger)))


def _bbox_distance(left, right):
    if not (isinstance(left, (list, tuple)) and isinstance(right, (list, tuple))
            and len(left) == len(right) == 4):
        return None
    try:
        pairs = [(float(a), float(b)) for a, b in zip(left, right)]
    except (TypeError, ValueError):
        return None
    if not all(isfinite(a) and isfinite(b) for a, b in pairs):
        return None
    return sum(abs(a - b) for a, b in pairs)


def _view_reference_hint(ledger, reference):
    """Select one stored source_ref for an error hint. It is never used to accept a reference."""
    if not isinstance(reference, dict) or reference.get("coordinate_frame") is None:
        return None
    unit_id = _reference_unit(ledger, reference)
    if unit_id is None:
        return None
    fields = [field for field in VIEW_REF_FIELDS if field != "bbox" and reference.get(field) is not None]
    candidates = []
    for index, view in enumerate(_view_records(ledger)):
        source = view.get("source_ref")
        if (not isinstance(source, dict) or view.get("overlay") is not False
                or not view_matches_unit(ledger, view, unit_id)
                or source.get("coordinate_frame") != reference["coordinate_frame"]
                or source.get("bbox") is None
                or any(reference[field] != source.get(field) for field in fields)
                or not _nonoverlay_view_matches(ledger, source)):
            continue
        distance = _bbox_distance(reference.get("bbox"), source.get("bbox"))
        candidates.append(((distance if distance is not None else float("inf")),
                           0 if view.get("full") is True else 1, index, source))
    return min(candidates, key=lambda item: item[:3])[3] if candidates else None


def _view_reference_error(ledger, message, reference, location):
    hint = _view_reference_hint(ledger, reference)
    detail = f"{message} (failed at {location}."
    if hint is not None:
        detail += (" Stored non-overlay source_ref on the same page and coordinate_frame: "
                   f"{hint}.")
    return detail + ")"


def _same_original_area(reference, issue_reference):
    reference_box, issue_box = reference.get("bbox"), issue_reference.get("bbox")
    if reference_box is None or issue_box is None:
        return True
    return not (reference_box[2] < issue_box[0] or reference_box[0] > issue_box[2]
                or reference_box[3] < issue_box[1] or reference_box[1] > issue_box[3])


def _issue_unit(ledger, reference):
    unit_id = reference.get("unit_id")
    if unit_id is not None and any(unit["unit_id"] == unit_id for unit in ledger["units"]):
        return unit_id
    return _reference_unit(ledger, reference)


def _validate_evidence(ledger, item, issue=None):
    if item["type"] == "unresolved":
        issue_reference = (issue or {}).get("source_ref") or {}
        locatable = any(issue_reference.get(field) for field in ("unit_id", "page", "layout", "region_id"))
        issue_unit = _issue_unit(ledger, issue_reference) if locatable else None
        related = False
        for index, reference in enumerate(item["checked_refs"]):
            if not _nonoverlay_view_matches(ledger, reference):
                location = f"checked_refs[{index}]"
                issue_id = (issue or {}).get("issue_id")
                if issue_id:
                    location += f" for issue {issue_id}"
                raise ValueError(_view_reference_error(
                    ledger, f"checked_refs must match a non-overlay view_unit result: {reference}",
                    reference, location))
            related = related or (_reference_unit(ledger, reference) == issue_unit
                                  and _same_original_area(reference, issue_reference))
        if locatable and (issue_unit is None or not related):
            raise ValueError(f"checked_refs needs a view of the issue source: {issue_reference}")
    elif item["type"] == "electrical":
        reference = item.get("source_ref")
        if reference and not _nonoverlay_view_matches(ledger, reference):
            raise ValueError(_view_reference_error(
                ledger, f"electrical source_ref must match a non-overlay view_unit result: {reference}",
                reference, "electrical source_ref"))
    elif item["type"] == "route":
        reference = item.get("source_ref")
        if reference and not _nonoverlay_view_matches(ledger, reference):
            raise ValueError(_view_reference_error(
                ledger, f"route source_ref must match a non-overlay view_unit result: {reference}",
                reference, "route source_ref"))
    elif item["type"] == "access_row":
        reference = item.get("source_ref")
        if reference and not _nonoverlay_view_matches(ledger, reference):
            raise ValueError(_view_reference_error(
                ledger, f"access_row source_ref must match a non-overlay view_unit result: {reference}",
                reference, "access_row source_ref"))


def _validate_declared_total_source(config, ledger):
    totals = config.get("declared_totals")
    if not totals:
        return
    reference = totals.get("source_ref")
    if not reference:
        raise ValueError("declared_totals.source_ref must be the source_ref from a view_unit call.")
    if not _nonoverlay_view_matches(ledger, reference):
        raise ValueError(_view_reference_error(
            ledger,
            f"declared_totals.source_ref must match a non-overlay view_unit result of the original: "
            f"{reference}", reference, "declared_totals.source_ref"))


def _access_table_source_error(ledger, region):
    from pv_topology.extract.access.pdf_tables import explicit_access_rows

    if region.get("role") != "access":
        return None
    access = region.get("access") or {}
    if access.get("rows") is None:
        return None
    try:
        rows = explicit_access_rows(region)["rows"]
    except ValueError as error:
        return str(error)
    references = []
    if access.get("source_ref") is not None:
        references.append(("access.source_ref", "access.source_ref", access["source_ref"]))
    references.extend(("source_ref", f"rows[{index}].source_ref", row.get("source_ref"))
                      for index, row in enumerate(rows) if row.get("source_ref"))
    seen = set()
    for field, location, reference in references:
        identity = json.dumps(reference, sort_keys=True, ensure_ascii=False)
        if identity in seen:
            continue
        seen.add(identity)
        if not _nonoverlay_view_matches(ledger, reference):
            return _view_reference_error(
                ledger, f"{field} must match a non-overlay view_unit result: {reference}",
                reference, location)
    return None


def _validate_access_table_sources(ledger, regions):
    for region in regions:
        if error := _access_table_source_error(ledger, region):
            raise ValueError(f"{region['region_id']}: {error}")


PDF_PARAMETER_KEYS = ("module", "cable", "label")
CAD_PARAMETER_KEYS = ("module_layer", "wire_layer")
RASTER_PARAMETER_KEYS = ("raster_wiring", "label")


def _validate_parameter_groups(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(
            "config.parameters must be an object of named parameter groups, for example "
            '{"roof": {"module": {...}, "cable": {...}, "label": {...}}} for PDF or '
            '{"roof": {"module_layer": "A", "wire_layer": "B"}} for CAD. '
            'Pass {"parameters": {}} to reuse automatic measurement.')
    for name, options in value.items():
        if options and not isinstance(options, dict):
            _reject_parameter_group(name, options)
    return value


def _reject_parameter_group(name, options):
    raise ValueError(
        f"config.parameters.{name} must be an object of region options, not {type(options).__name__}. "
        f'Define {{"parameters": {{"{name}": {{...}}}}}} or pass {{"parameters": {{}}}} '
        "to reuse automatic measurement.")


def _validate_parameter_contracts(config, regions, task):
    if config.get("mode") == "manual_pdf":
        return
    presets = config.get("parameters") or {}
    for region in regions:
        if region["role"] != "wiring":
            continue
        name = region.get("parameters")
        if not name:
            continue
        options = presets[name]
        if not options:
            continue
        if not isinstance(options, dict):
            _reject_parameter_group(name, options)
        drawing = Path(task["sources"][region["source_id"]]["drawing"])
        if drawing.suffix.lower() == ".pdf":
            required = RASTER_PARAMETER_KEYS if "raster_wiring" in options else PDF_PARAMETER_KEYS
        else:
            required = CAD_PARAMETER_KEYS
        missing = [key for key in required if key not in options]
        if missing:
            raise ValueError(
                f"config.parameters.{name} cannot measure {region['region_id']} on "
                f"{drawing.suffix.lower()} input: missing {missing}. A matching group needs "
                f"{list(required)}. Pass {{\"parameters\": {{}}}} to reuse automatic measurement.")


def classify_units(task_id, decisions):
    store = task_store()
    with store.lock(task_id):
        return _classify_units(task_id, decisions, store)


def _classify_units(task_id, decisions, store):
    directory = store.task_directory(task_id)
    before = _classification_state(read_json(directory / "units.json"))
    summary = classify_ledger(directory, decisions)
    changed = _classification_state(read_json(directory / "units.json")) != before
    summary["result_invalidated"] = changed
    if changed:
        _invalidate(directory)
        summary["next"] = "run extract to recompute before new issue groups or corrections"
    ledger = read_json(directory / "units.json")
    parameter_groups = {}
    for entry in (ledger.get("decisions") or {}).values():
        if not isinstance(entry, dict):
            continue
        names = [entry.get("parameters")]
        names.extend(region.get("parameters") for region in entry.get("regions") or [] if isinstance(region, dict))
        for name in names:
            if isinstance(name, str) and name:
                parameter_groups[name] = {}
    regions, _, _ = plan_regions(ledger, {"parameters": parameter_groups})
    for region in regions:
        if error := _access_table_source_error(ledger, region):
            summary.setdefault("access_review", {})[region["region_id"]] = error
    if not summary["pending"] and len(summary["wiring_units"]) >= 2:
        selected = set(summary["wiring_units"])
        pages, references = {}, {}
        for unit in ledger["units"]:
            unit_id = unit["unit_id"]
            source = unit["source_ref"]
            decision = ledger["decisions"][unit_id]
            if unit["kind"] != "page" or source["source_id"] != "main" or decision.get("regions"):
                continue
            if unit_id in selected:
                pages[unit_id] = source["page"]
            elif (decision["decision"] == "reference" and not decision.get("duplicate_of")
                  and "wiring" in unit["suggested"]["roles"]):
                references[unit_id] = source["page"]
        if len(pages) == 2 and len(references) == 1:
            pages.update(references)
        if len(pages) >= 3:
            review = pdf_overlap_review(store.read_task(task_id)["drawing"], pages)
            if review:
                summary["overlap_review"] = review
    return summary


def _overlay(directory, unit_id):
    result = read_json(directory / ROLES["result"])
    shapes = []
    for region_id, entry in result["region_results"].items():
        if entry["unit_id"] != unit_id or entry["status"] != "done" or entry["role"] != "wiring":
            continue
        extracted = read_json(directory / "regions" / region_id / "extraction.json")["manifest"]
        for module in extracted["inventory"]["modules"]:
            shapes.append({"bbox": module["source_ref"]["bbox"]})
        for route in extracted["routes"]:
            points = route.get("source_polyline_pt") or route.get("source_polyline_xy")
            if points:
                shapes.append({"points": points})
    return shapes


def view_unit(task_id, unit_id, bbox=None, scale=2.0, overlay=False):
    store = task_store()
    with store.lock(task_id):
        return _view_unit(task_id, unit_id, bbox, scale, overlay, store)


def _view_unit(task_id, unit_id, bbox, scale, overlay, store):
    directory = store.task_directory(task_id)
    task = store.read_task(task_id)
    ledger = store.read_artifact(task_id, "units")
    unit = next((item for item in ledger["units"] if item["unit_id"] == unit_id), None)
    if unit is None:
        raise ValueError(f"Unknown unit_id {unit_id!r}")
    if not scale > 0 or (bbox is not None and (len(bbox) != 4 or bbox[0] >= bbox[2] or bbox[1] >= bbox[3])):
        raise ValueError("Use positive scale and bounds [xmin, ymin, xmax, ymax].")
    drawing = Path(task["sources"][unit["source_ref"]["source_id"]]["drawing"])
    shapes = _overlay(directory, unit_id) if overlay else []
    meta = {"unit_id": unit_id, "kind": unit["kind"], **unit["source_ref"], "overlay": overlay}
    if unit["kind"] == "layout":
        data, details = render_layout(drawing, unit["source_ref"]["layout"], bbox,
                                      unit["signals"].get("module_layer"), overlay=shapes)
        reference = source_ref({**meta, **details})
        record_view(directory, unit_id, reference, bbox is None, overlay)
        return data, {**meta, **details, "source_ref": reference}
    import pymupdf

    with pymupdf.open(drawing) as document:
        page = document[unit["source_ref"]["page"] - 1]
        rect = pymupdf.Rect(bbox) & page.rect if bbox else page.rect
        if rect.is_empty:
            raise ValueError("Crop does not intersect the page.")
        for shape in shapes:
            if "points" in shape:
                page.draw_polyline([pymupdf.Point(point) * page.derotation_matrix for point in shape["points"]],
                                   color=(.9, .1, .05), width=1)
            else:
                page.draw_rect(pymupdf.Rect(shape["bbox"]) * page.derotation_matrix, color=(0, .4, 1), width=.6)
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=rect, colorspace=pymupdf.csRGB)
    reference = source_ref({**meta, "bounds": list(rect)})
    record_view(directory, unit_id, reference, bbox is None, overlay)
    return pixmap.tobytes("png"), {**meta, "bbox": reference["bbox"], "scale": scale, "source_ref": reference}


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


def _run_regions(directory, task, ledger, regions, config):
    manifests, tables, results, problems, references = [], [], {}, [], {}
    document_cache = {}
    signals = {unit["unit_id"]: unit["signals"] for unit in ledger["units"]}
    errors = {}
    for name, info in task["sources"].items():
        try:
            if source_info(Path(info["source"]))["sha256"] != info["sha256"]:
                errors[name] = "Drawing changed since discovery. Rediscover the booklet."
        except OSError as error:
            errors[name] = str(error)
    for name, message in errors.items():
        problems.append({"type": "source_changed", "source_ref": {"source_id": name}, "description": message})
    for region in regions:
        region_id, unit_id, name = region["region_id"], region["unit_id"], region["source_id"]
        info = task["sources"][name]
        drawing = Path(info["drawing"])
        mode = region.get("mode") or config.get("mode")
        if drawing.suffix.lower() == ".pdf":
            mode = "pdf"
        elif mode not in ("cad_polyline", "cad_segmented"):
            mode = None
        region = {**region, "visual_hash": signals[unit_id].get("visual_hash"), "mode": mode}
        try:
            if name in errors:
                raise ValueError(errors[name])
            extracted = extract_region(directory, drawing, region, config, info["sha256"],
                                       document_cache=document_cache)
        except (OSError, ValueError, KeyError, TypeError, re.error) as error:
            extracted = {"status": "failed", "error": str(error)}
        references[region_id] = source_ref(extracted.get("region", region))
        result = {"unit_id": unit_id, "role": region["role"], "status": extracted["status"],
                  "reused": extracted.get("reused", False), "error": extracted.get("error")}
        if (region["role"] == "access" and (table := extracted.get("table"))
                and table.get("table_bounds_review")):
            result["table_bounds_review"] = table["table_bounds_review"]
        results[region_id] = result
        if result["status"] != "done":
            if "outline_review" in extracted:
                result.update(outline_review=extracted["outline_review"], parameters=extracted["parameters"])
            reason = "unit_failed" if result["status"] == "failed" else "no_calibration"
            problems.append({"type": reason, "reason": reason, "region_id": region_id, "unit_id": unit_id,
                             "source_ref": references[region_id], "description": result["error"],
                             "candidates": extracted.get("candidates", [])})
        elif region["role"] == "access":
            tables.append(extracted["table"])
        else:
            manifest = extracted["manifest"]
            result.update(modules=len(manifest["inventory"]["modules"]), routes=len(manifest["routes"]),
                          strings=len(manifest["labels"]), parameters=extracted["parameters"])
            manifests.append(manifest)
    return manifests, tables, results, problems, references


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


def _table_strings(tables):
    labels = {}
    for table in tables:
        for row in table["rows"]:
            string_id = row["string_id"]
            if not string_id:
                continue
            labels.setdefault(string_id, {"string_id": string_id, "label_text": string_id,
                                          "group_id": row.get("group_id"), "source_ref": row["source_ref"],
                                          "region_id": table["region_id"], "evidence": "access_row"})
    return list(labels.values())


def _station_assignment_issues(ledger, topology):
    wiring = [region for region in ledger.get("regions") or [] if region["role"] == "wiring"]
    if not wiring or topology["summary"]["assigned_module_count"]:
        return []
    unit_ids = {region["unit_id"] for region in wiring}
    source_refs = [{**unit["source_ref"], "unit_id": unit["unit_id"]}
                   for unit in ledger["units"] if unit["unit_id"] in unit_ids]
    return [{"type": "station_unassigned", "unit_ids": sorted(unit_ids), "source_refs": source_refs,
             "description": "Wiring regions exist but no component has a valid string path."}]


def _review_outlines(directory, regions, reviews):
    active = {region["region_id"]: region for region in regions if region["role"] == "wiring"}
    resolved = {}
    for region_id, exclusions in reviews.items():
        region = active.get(region_id)
        if not region or region.get("parameters"):
            raise ValueError(f"{region_id}: select an automatically measured wiring region.")
        path = directory / "regions" / region_id / "extraction.json"
        record = read_json(path) if path.exists() else {}
        if not record.get("outline_review") or source_ref(record["region"]) != source_ref(region):
            raise ValueError(f"{region_id}: no pending outline review for this region.")
        candidates = [item["source_ref"]["seqnos"] for item in record["outline_review"]]
        if not isinstance(exclusions, list) or any(
                not isinstance(item, dict) or item.get("seqnos") not in candidates or not item.get("reason")
                for item in exclusions):
            raise ValueError(f"{region_id}: give each reviewed outline's seqnos and reason.")
        options = record["parameters"]
        options["module"]["exclude_outlines"] = exclusions
        resolved[region_id] = {"source_ref": source_ref(region), "parameters": options}
    return resolved


def extract(task_id, config=None):
    store = task_store()
    with store.lock(task_id):
        return _extract_task(task_id, config, store)


def _extract_task(task_id, config, store):
    directory = store.task_directory(task_id)
    task = store.read_task(task_id)
    settings_path = directory / "settings.json"
    previous = read_json(settings_path) if settings_path.exists() else {}
    config = {**previous, **deepcopy(config or {})}
    parameters = _validate_parameter_groups(config.get("parameters"))
    if config.get("parameters"):
        prior = previous.get("parameters")
        config["parameters"] = {**prior, **parameters} if isinstance(prior, dict) else parameters
    mode = config.get("mode", "pdf" if Path(task["drawing"]).suffix.lower() == ".pdf" else "cad_auto")
    if mode not in ("manual_pdf", "pdf", "cad_auto", "cad_polyline", "cad_segmented"):
        raise ValueError(f"Unsupported mode: {mode}")
    if mode == "manual_pdf" and not isinstance(config.get("manifest"), dict):
        raise ValueError("manual_pdf needs manifest as an object.")
    ledger = read_json(directory / "units.json")
    _validate_declared_total_source(config, ledger)
    issues_path = directory / ROLES["issues"]
    corrections_path = directory / ROLES["corrections"]
    changes = update_changes(read_json(corrections_path)["corrections"], config.pop("corrections", []),
                             read_json(issues_path)["issues"] if issues_path.exists() else [],
                             lambda item, issue: _validate_evidence(ledger, item, issue))
    if mode == "manual_pdf":
        ledger = read_json(directory / "units.json")
        main_units = [unit for unit in ledger["units"] if unit["source_ref"]["source_id"] == "main"]
    regions, pending, duplicates = plan_regions(ledger, config)
    for region in regions:
        if region["role"] == "access" and (error := access_spec_error(region)):
            raise ValueError(f"{region['region_id']}: {error}")
    _validate_access_table_sources(ledger, regions)
    _validate_parameter_contracts(config, regions, task)
    reviews = config.pop("outline_reviews", {})
    if reviews:
        config["reviewed_outlines"] = {**previous.get("reviewed_outlines", {}),
                                       **_review_outlines(directory, regions, reviews)}
    write_json(directory / "units.json", ledger)
    _invalidate(directory)
    if mode == "manual_pdf":
        regions = [region for region in regions if region["role"] == "access"]
    manifests, tables, results, problems, references = _run_regions(directory, task, ledger, regions, config)
    if mode == "manual_pdf":
        manifest = deepcopy(config["manifest"])
        manifest.setdefault("unresolved", [])
        manifest.setdefault("routes", [])
        manifest.setdefault("labels", [])
        manifest.setdefault("inventory", {"type": "explicit", "modules": []})
        expand_grid(manifest)
        region = {"source_id": "main", "region_id": "manual", "bounds": None}
        if len(main_units) == 1:
            unit = main_units[0]
            region.update(unit["source_ref"], unit_id=unit["unit_id"], bounds=unit["signals"]["bounds"])
        locate_objects(manifest, region)
        references["manual"] = source_ref(region)
        manifests.append(manifest)
    problems.extend(apply_geometry(manifests, changes))
    continuations = [item for item in changes if item["type"] == "continuation"]
    manifest, merge = merge_manifests(manifests, continuations)
    problems.extend(correct_rows(tables, changes))
    if tables:
        if not manifests and not problems and not pending:
            manifest["labels"] = _table_strings(tables)
        apply_region_access(manifest, tables)
        manifest["source"].setdefault("regions", []).extend(
            {**references[entry["region_id"]], "role": "access"} for entry in tables if entry.get("region_id"))
    apply_electrical(manifest, changes)
    manifest["unresolved"].extend(problems)
    manifest.pop("schema_version", None)
    manifest["source"].pop("sha256", None)
    topology = compile_manifest(manifest)
    checks = collect_issues(topology, manifest)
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
    topology["unresolved"] = issues["issues"]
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
    result = {"status": status, "task_id": task_id, "mode": mode, "source": task["source"],
              "units": [uid for uid, record in units.items() if record["status"] == "done"],
              "pending_units": pending, "duplicates": duplicates, "merge": merge,
              "coverage": {"total": len(ledger["units"]), "classified": len(ledger["units"]) - len(pending)},
              "unit_results": units, "region_results": results, "topology_summary": topology["summary"],
              "module_check": _module_check(topology, config, checks, not pending and not problems),
              "relations": {name: dict(Counter(row[f"{name}_status"] for row in relations))
                            for name in ("inverter", "mppt", "terminal")},
              "label_candidates": sum(len(items) for items in candidates.values()),
              "open_issues": issues["open"], "unresolved_issues": issues["unresolved"], "artifacts": ROLES}
    if pending:
        result["pending_review"] = pending_review(ledger, pending)
    config.pop("scope", None)
    config.pop("unit_bounds", None)
    if "calibration" in config:
        config["calibration"].pop("access_tables", None)
    store.write_json(settings_path, config)
    for role, data in (("corrections", {"corrections": changes}), ("manifest", manifest), ("topology", topology),
                       ("issues", issues), ("labels", candidates), ("result", result)):
        stored = store.write_artifact(task_id, role, data)
        if role == "result":
            result = stored
    return result


def read_artifact(task_id, role):
    if role not in ROLES:
        raise ValueError(f"Unknown role {role!r}. Use one of: {', '.join(ROLES)}")
    store = task_store()
    with store.lock(task_id):
        return store.read_artifact(task_id, role)
