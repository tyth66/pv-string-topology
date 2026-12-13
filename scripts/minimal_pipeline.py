"""One booklet ledger, regional extractions and a single station topology."""

import re
import shutil
import subprocess
from collections import Counter
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from calibration import pdf_overlap_review
from corrections import apply_electrical, apply_geometry, correct_rows, review_issues, update_changes
from discover_topology import cad_candidates, pdf_candidates
from inspect_source import source_info
from merge_topology import merge_manifests
from minimal_compile import compile_manifest, expand_grid, read_json, write_json
from minimal_units import (access_spec_error, build_units, classify_units as classify_ledger, plan_regions, record_view,
                           render_layout, scan_without_outlines)
from region_access import apply_region_access
from region_extraction import extract_region, locate_objects, source_ref
from topology_checks import collect_issues

WORKSPACE = Path.cwd().resolve()
RUNS = WORKSPACE / "runs"
DRAWINGS = {".pdf", ".dxf", ".dwg"}
ROLES = {"topology": "result/topology.json", "manifest": "result/manifest.json",
         "discovery": "discovery.json", "units": "units.json", "issues": "result/issues.json",
         "labels": "result/label_candidates.json", "corrections": "corrections.json",
         "result": "result/result.json", "task": "task.json"}


def _source_path(value):
    path = (WORKSPACE / value).resolve()
    if path.suffix.lower() not in DRAWINGS:
        raise ValueError(f"Unsupported drawing format: {path.suffix}")
    if not path.is_file():
        raise ValueError(f"Drawing not found: {path}")
    return path


def _task_directory(task_id):
    if not isinstance(task_id, str) or not re.fullmatch("[0-9a-f]{32}", task_id):
        raise ValueError("Use the task_id returned by discover.")
    directory = RUNS / task_id
    if not directory.is_dir():
        raise ValueError("Unknown task_id.")
    return directory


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
    task_id = uuid4().hex
    directory = RUNS / task_id
    units, sources, inventories = [], {}, {}
    for index, (name, original) in enumerate({"main": _source_path(source), **references}.items()):
        output = directory if index == 0 else directory / f"ref{index}"
        output.mkdir(parents=True)
        drawing = _convert_dwg(original, output) if original.suffix.lower() == ".dwg" else original
        sources[name] = {"source": str(original), "drawing": str(drawing), "sha256": source_info(original)["sha256"]}
        if drawing.suffix.lower() == ".pdf":
            inventory = pdf_candidates(drawing, output)
            if index:
                inventory["contact_sheet"] = f"ref{index}/pages.png"
                inventory["page_review_sheets"] = [f"ref{index}/{path}" for path in inventory["page_review_sheets"]]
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
    write_json(directory / "task.json", task)
    write_json(directory / "discovery.json", inventory)
    write_json(directory / "units.json", {"units": units, "decisions": {}})
    write_json(directory / "corrections.json", {"corrections": []})
    return {"task_id": task_id, "source": task["source"], "inventory": inventory, "units": units}


def _invalidate(directory):
    for path in ROLES.values():
        if path.startswith("result/"):
            (directory / path).unlink(missing_ok=True)


def classify_units(task_id, decisions):
    directory = _task_directory(task_id)
    summary = classify_ledger(directory, decisions)
    _invalidate(directory)
    if not summary["pending"] and len(summary["wiring_units"]) >= 2:
        ledger = read_json(directory / "units.json")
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
            review = pdf_overlap_review(read_json(directory / "task.json")["drawing"], pages)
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
    directory = _task_directory(task_id)
    task = read_json(directory / "task.json")
    ledger = read_json(directory / "units.json")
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
        record_view(directory, unit_id)
        return data, {**meta, **details, "source_ref": source_ref({**meta, **details})}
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
    record_view(directory, unit_id)
    reference = source_ref({**meta, "bounds": list(rect)})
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
            extracted = extract_region(directory, drawing, region, config, info["sha256"])
        except (OSError, ValueError, KeyError, TypeError, re.error) as error:
            extracted = {"status": "failed", "error": str(error)}
        references[region_id] = source_ref(extracted.get("region", region))
        result = {"unit_id": unit_id, "role": region["role"], "status": extracted["status"],
                  "reused": extracted.get("reused", False), "error": extracted.get("error")}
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


def _coverage(ledger, pending, config, topology, units):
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
        if (result and result["status"] == "done" and measured and measured > result["modules"]
                and any(entry["role"] == "wiring" and entry["unit_id"] == unit["unit_id"]
                        for entry in ledger["regions"])):
            problems.append({"type": "unexplained_array", "unit_id": unit["unit_id"],
                             "source_ref": {**unit["source_ref"], "unit_id": unit["unit_id"]},
                             "outline_candidates": measured, "observed": result["modules"],
                             "description": "Check unaccounted outlines against wiring crops and repeated views."})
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
            labels.setdefault(string_id, {"string_id": string_id, "label_text": string_id,
                                          "group_id": row.get("group_id"), "source_ref": row["source_ref"],
                                          "region_id": table["region_id"], "evidence": "access_row"})
    return list(labels.values())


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
    directory = _task_directory(task_id)
    task = read_json(directory / "task.json")
    settings_path = directory / "settings.json"
    previous = read_json(settings_path) if settings_path.exists() else {}
    config = {**previous, **deepcopy(config or {})}
    if config.get("parameters"):
        config["parameters"] = {**previous.get("parameters", {}), **config["parameters"]}
    mode = config.get("mode", "pdf" if Path(task["drawing"]).suffix.lower() == ".pdf" else "cad_auto")
    if mode not in ("manual_pdf", "pdf", "cad_auto", "cad_polyline", "cad_segmented"):
        raise ValueError(f"Unsupported mode: {mode}")
    if mode == "manual_pdf" and not isinstance(config.get("manifest"), dict):
        raise ValueError("manual_pdf needs manifest as an object.")
    issues_path = directory / ROLES["issues"]
    corrections_path = directory / ROLES["corrections"]
    changes = update_changes(read_json(corrections_path)["corrections"], config.pop("corrections", []),
                             read_json(issues_path)["issues"] if issues_path.exists() else [])
    if mode == "manual_pdf":
        ledger = read_json(directory / "units.json")
        main_units = [unit for unit in ledger["units"] if unit["source_ref"]["source_id"] == "main"]
    regions, pending, duplicates = plan_regions(directory, config)
    for region in regions:
        if region["role"] == "access" and "page" in region and (error := access_spec_error(region)):
            raise ValueError(f"{region['region_id']}: {error}")
    reviews = config.pop("outline_reviews", {})
    if reviews:
        config["reviewed_outlines"] = {**previous.get("reviewed_outlines", {}),
                                       **_review_outlines(directory, regions, reviews)}
    ledger = read_json(directory / "units.json")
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
    checks.extend(_coverage(ledger, pending, config, topology, units))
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
    config.pop("scope", None)
    config.pop("unit_bounds", None)
    if "calibration" in config:
        config["calibration"].pop("access_tables", None)
    write_json(settings_path, config)
    for role, data in (("corrections", {"corrections": changes}), ("manifest", manifest), ("topology", topology),
                       ("issues", issues), ("labels", candidates), ("result", result)):
        write_json(directory / ROLES[role], data)
    return result


def read_artifact(task_id, role):
    if role not in ROLES:
        raise ValueError(f"Unknown role {role!r}. Use one of: {', '.join(ROLES)}")
    path = _task_directory(task_id) / ROLES[role]
    if not path.is_file():
        raise ValueError(f"Artifact {role!r} has not been produced yet.")
    return read_json(path)
