"""Measure and extract a single drawing region, keeping its original evidence reusable."""

import hashlib
import json
from argparse import Namespace
from collections import defaultdict
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory

import pv_topology.extract.calibration as calibration
from pv_topology.extract.cad.segmented import build_manifest as build_segmented_manifest
from pv_topology.extract.cad.strings import build_manifest as build_polyline_manifest
from pv_topology.extract.pdf.strings import build_manifest as build_pdf_manifest
from pv_topology.extract.pdf.strings import prepare as prepare_pdf
from pv_topology.topology.compile import read_json, write_json
from pv_topology.extract.access.region import read_region_access
from pv_topology.workflow.glyph_evidence import (
    GlyphBindingError, region_glyph_review, resolve_glyph_map,
)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def source_ref(region):
    reference = {key: region[key] for key in ("source_id", "unit_id", "region_id", "page", "layout")
                 if region.get(key) is not None}
    reference["coordinate_frame"] = "pdf_display_pt" if "page" in reference else "drawing_xy"
    if region.get("bounds"):
        reference["bbox"] = region["bounds"]
    return reference


def layout_bounds(drawing, layout):
    from ezdxf import bbox

    from pv_topology.extract.sources import load_dxf_document

    document, _ = load_dxf_document(drawing)
    extent = bbox.extents(document.layout(layout), fast=True)
    if not extent.has_data:
        raise ValueError(f"Layout {layout!r} has no geometry.")
    padding = max(extent.size.x, extent.size.y) * .02 or 1
    return [extent.extmin.x - padding, extent.extmin.y - padding,
            extent.extmax.x + padding, extent.extmax.y + padding]


def _cad_manifest(drawing, region, options):
    layers = options.get("label_layer") or []
    arguments = Namespace(
        drawing=drawing, layout=region["layout"], bounds=region["bounds"],
        module_layer=options["module_layer"], wire_layer=options["wire_layer"],
        label_layer=[layers] if isinstance(layers, str) else layers,
    )
    if options["mode"] == "cad_polyline":
        arguments.terminal_blocks = options.get("terminal_blocks")
        arguments.label_distance = options.get("label_distance")
        arguments.label_margin = options.get("label_margin")
        return build_polyline_manifest(arguments)
    for key in ("module_block", "module_size", "size_tolerance", "wire_color", "label_pattern",
                "join_tolerance", "min_intersection", "max_center_offset", "match_distance", "match_margin"):
        setattr(arguments, key, options.get(key))
    arguments.label_unmatched = options.get("label_unmatched", "issue")
    arguments.min_members = options.get("min_members", 1)
    return build_segmented_manifest(arguments)


def _trial(drawing, region, options, config, output):
    if drawing.suffix.lower() != ".pdf":
        return _cad_manifest(drawing, region, options), None
    settings = {**options, "page": region["page"], "region_id": region["region_id"],
                "bounds_pt": region["bounds"], "labels": region.get("labels", [])}
    prepare_pdf(drawing, {**config["calibration"], "regions": [settings]}, output, quiet=True)
    prepared = read_json(output / "prepared.json")
    glyph_map = resolve_glyph_map(prepared, region["region_id"], config)
    manifest = build_pdf_manifest(prepared, glyph_map)
    evidence = prepared["regions"][0]
    manifest["source"]["candidates"] = {key: evidence[key] for key in (
        "crosshatched_component_candidates", "boundary_label_candidates", "width_trials") if evidence.get(key)}
    return manifest, region_glyph_review(prepared, region["region_id"], glyph_map)


def _box(points):
    horizontal, vertical = zip(*points)
    return [min(horizontal), min(vertical), max(horizontal), max(vertical)]


def locate_objects(manifest, region):
    base = source_ref(region)
    scope = {key: value for key, value in base.items() if key != "bbox"}
    source = manifest.setdefault("source", {})
    geometry_frame = source.get("coordinate_frame")
    source.update({**scope, "bounds": region["bounds"]})
    if geometry_frame is not None:
        source["coordinate_frame"] = geometry_frame
    source.pop("sha256", None)
    for key in ("visual_hash", "physical_id", "transform", "role"):
        if region.get(key) is not None:
            source[key] = region[key]
    routes = defaultdict(list)
    for module in manifest["inventory"].get("modules", []):
        reference = {**scope, **(module.get("source_ref") or {})}
        if "source_entity_handle" in module:
            reference["entity_handles"] = [module["source_entity_handle"]]
        if "bbox" not in reference:
            reference["bbox"] = module.get("bbox") or _box(module["polygon"])
        module["source_ref"] = reference
    for route in manifest["routes"]:
        reference = {**scope, **(route.get("source_ref") or {})}
        if "source_entity_handles" in route:
            reference["entity_handles"] = route["source_entity_handles"]
        elif "source_line_handle" in route:
            reference["entity_handles"] = [route["source_line_handle"]]
        if route.get("terminal_handles"):
            reference["terminal_handles"] = route["terminal_handles"]
        points = route.get("source_polyline_pt") or route.get("source_polyline_xy")
        if points:
            left, bottom, right, top = _box(points)
            pad = max(right - left, top - bottom) * .1 or 1
            reference["bbox"] = [left - pad, bottom - pad, right + pad, top + pad]
        route["source_ref"] = reference
        identity_points = points
        identity_ordered = route.get("ordered_module_ids") or route.get("member_ids")
        direction_evidence = route.get("direction_evidence")
        if (route.get("direction_basis") == "verified_polarity"
                and isinstance(direction_evidence, dict)
                and direction_evidence.get("source_direction") == "negative_to_positive"
                and reference.get("coordinate_frame") == "pdf_display_pt"):
            if points:
                identity_points = list(reversed(points))
            if identity_ordered:
                identity_ordered = list(reversed(identity_ordered))
        identity = [reference, identity_points, identity_ordered, route.get("row_runs")]
        route.setdefault("route_id", f"{region['region_id']}-{fingerprint(identity)[:16]}")
        routes[route["string_id"]].append(route)
    by_path = {fingerprint({key: route["source_ref"].get(key) for key in ("seqnos", "path_items")}): route
               for route in manifest["routes"] if route["source_ref"].get("seqnos")}
    for entry in [*manifest["labels"], *manifest["unresolved"]]:
        reference = {**scope, **(entry.get("source_ref") or {})}
        matched = routes[entry.get("string_id")]
        route = matched[0] if len(matched) == 1 else by_path.get(fingerprint(
            {key: reference.get(key) for key in ("seqnos", "path_items")}))
        if route:
            entry["route_id"] = route["route_id"]
            if "bbox" in route["source_ref"]:
                reference.setdefault("bbox", route["source_ref"]["bbox"])
        entry["source_ref"] = reference
        entry["region_id"] = region["region_id"]


def _select(drawing, region, settings, directory):
    options = settings["options"]
    choices = [options] if options else calibration.candidates(drawing, region)
    trials, best, winner, tied, glyph_errors = [], None, None, False, []
    with TemporaryDirectory(dir=directory) as work:
        for index, candidate in enumerate(choices):
            default = "cad_segmented" if "module_size" in candidate else "cad_polyline"
            candidate = {"mode": region.get("mode") or default, **candidate}
            output = Path(work) / str(index)
            trial = {"parameters": candidate}
            trials.append(trial)
            try:
                manifest, glyph_review = _trial(drawing, region, candidate, settings, output)
                if not manifest["inventory"]["modules"] and not manifest["labels"]:
                    raise ValueError("No component or string evidence in the selected region.")
            except GlyphBindingError as error:
                glyph_errors.append(error)
                trial["error"] = str(error)
                continue
            except (ValueError, KeyError, TypeError) as error:
                trial["error"] = str(error)
                continue
            score = calibration.score(manifest, candidate.get("outline_count"))
            trial.update(score=score, modules=len(manifest["inventory"]["modules"]), routes=len(manifest["routes"]),
                         issues=len(manifest["unresolved"]))
            trial["sample_paths"] = [{"source_ref": route.get("source_ref"), "string_id": route["string_id"],
                                      "members": route.get("ordered_module_ids") or route.get("member_ids")}
                                     for route in manifest["routes"][:2]]
            signature = fingerprint([
                sorted(item["module_id"] for item in manifest["inventory"]["modules"]),
                sorted((route["string_id"], route.get("ordered_module_ids") or route.get("member_ids") or [])
                       for route in manifest["routes"]),
                sorted((entry["string_id"], str(entry.get("expected_count"))) for entry in manifest["labels"]),
            ])
            if best is None or score < best:
                best, winner, tied = score, (manifest, trial, signature, output, glyph_review), False
            elif score == best and signature != winner[2]:
                tied = True
        write_json(directory / "calibration.json", {"trials": trials, "ambiguous": tied,
                                                     "selected": winner[1] if winner else None})
        if winner is None:
            if glyph_errors:
                raise GlyphBindingError("; ".join(dict.fromkeys(str(error) for error in glyph_errors)))
            if not trials:
                return {"status": "needs_correction", "error": "No calibrated candidate. Check region and parameters.",
                        "candidates": []}
            return {"status": "failed", "error": "; ".join(dict.fromkeys(item["error"] for item in trials)),
                    "candidates": trials}
        manifest, trial, _, output, glyph_review = winner
        if output.is_dir():
            for artifact in output.iterdir():
                artifact.replace(directory / artifact.name)
        manifest["source"]["mode"] = trial["parameters"]["mode"]
        locate_objects(manifest, region)
        if tied:
            manifest["unresolved"].append({"type": "ambiguous_calibration", "region_id": region["region_id"],
                                           "description": "Equally ranked parameters produce different traces.",
                                           "source_ref": source_ref(region), "candidates": trials})
        if not manifest["routes"]:
            if manifest["labels"]:
                return {"status": "needs_correction",
                        "error": "String labels found but no traced cable path. Check the selected cable layer "
                                 "and label parameters.",
                        "manifest": manifest, "parameters": trial["parameters"], "candidates": trials,
                        "glyph_review": glyph_review}
            if not options:
                return {"status": "needs_correction", "error": "Only outlines found. Check cable and label parameters.",
                        "manifest": manifest, "parameters": trial["parameters"], "candidates": trials,
                        "glyph_review": glyph_review}
        marked = manifest["source"].get("candidates", {}).get("crosshatched_component_candidates")
        if not options and marked:
            return {"status": "needs_correction", "error": "Review crosshatched outlines before counting modules.",
                    "parameters": trial["parameters"], "outline_review": marked, "manifest": manifest,
                    "glyph_review": glyph_review}
        return {"status": "done", "manifest": manifest, "parameters": trial["parameters"],
                "glyph_review": glyph_review}


def region_settings(drawing, region, config, digest):
    """Derive a shared cache identity for the same measurement in any workspace."""
    settings = {}
    if region["role"] == "wiring":
        settings["options"] = config["parameters"][region["parameters"]] if region.get("parameters") else None
        if drawing.suffix.lower() == ".pdf":
            reviewed = config.get("reviewed_outlines", {}).get(region["region_id"])
            if reviewed and not region.get("parameters") and reviewed["source_ref"] == source_ref(region):
                settings["options"] = reviewed["parameters"]
            settings["calibration"] = {key: value for key, value in config.get("calibration", {}).items()
                                       if key not in ("access_table", "access_tables")}
            settings["glyph_map"] = config.get("glyph_map", {})
            glyph_chars = config.get("glyph_chars")
            if isinstance(glyph_chars, dict) and region["region_id"] in glyph_chars:
                settings["glyph_chars"] = {region["region_id"]: glyph_chars[region["region_id"]]}
    geometry = {key: value for key, value in region.items() if key not in ("physical_id", "transform", "reason")}
    if region["role"] == "access" and "page" not in region:
        cache_scope = "access-table-source-v2"
    elif region["role"] == "wiring":
        cache_scope = ("pdf-regional-calibration-v8" if drawing.suffix.lower() == ".pdf"
                       else "cad-regional-calibration-v7")
    else:
        cache_scope = "regional-calibration-v6"
    key = fingerprint([digest, geometry, settings, cache_scope])
    return key, settings


def _cached_region(root, relative, key, role):
    directory = Path(root) / relative
    path = directory / "extraction.json"
    if not path.is_file():
        return None, None
    try:
        record = read_json(path)
    except (OSError, TypeError, ValueError):
        return None, None
    if (not isinstance(record, dict) or record.get("key") != key
            or record.get("status") != "done"):
        return None, None
    if "region" in record and not isinstance(record["region"], dict):
        return None, None
    payload = record.get("table" if role == "access" else "manifest")
    if not isinstance(payload, dict):
        return None, None
    if role == "access":
        if not isinstance(payload.get("rows"), list):
            return None, None
    else:
        inventory = payload.get("inventory")
        if (not isinstance(record.get("parameters"), dict)
                or not isinstance(inventory, dict)
                or not isinstance(inventory.get("modules"), list)
                or not isinstance(payload.get("routes"), list)
                or not isinstance(payload.get("labels"), list)):
            return None, None
    return directory, record


def _apply_registration(record, region):
    result = dict(record)
    cached_region = dict(record.get("region") or region)
    for field in ("physical_id", "transform", "reason"):
        cached_region.pop(field, None)
        if field in region:
            cached_region[field] = region[field]
    result["region"] = cached_region
    manifest = result.get("manifest")
    if isinstance(manifest, dict):
        source = manifest.get("source")
        if not isinstance(source, dict):
            source = {}
            manifest["source"] = source
        for field in ("physical_id", "transform"):
            source.pop(field, None)
            if field in region:
                source[field] = region[field]
    return result


def _cached_glyph_review(hit_directory, drawing, region, config, record):
    if region["role"] != "wiring" or "glyph_review" in record:
        return record
    if drawing.suffix.lower() != ".pdf":
        return {**record, "glyph_review": None}
    prepared_path = hit_directory / "prepared.json"
    if not prepared_path.is_file():
        return None
    try:
        prepared = read_json(prepared_path)
    except (OSError, TypeError, ValueError):
        return None
    glyph_map = resolve_glyph_map(prepared, region["region_id"], config)
    return {**record, "glyph_review": region_glyph_review(prepared, region["region_id"], glyph_map)}


def extract_region(directory, drawing, region, config, digest, document_cache=None, *,
                   cache_root=None, cache_roots=None, use_cache=True):
    key, settings = region_settings(drawing, region, config, digest)
    relative = Path("regions") / region["region_id"]
    target = Path(directory) / relative
    if use_cache:
        primary = Path(cache_root) if cache_root is not None else Path(directory)
        hit_directory, previous = _cached_region(primary, relative, key, region["role"])
        if previous is not None:
            previous = _cached_glyph_review(hit_directory, drawing, region, config, previous)
        from_fallback = False
        if previous is None:
            seen = {primary.resolve()}
            for root in cache_roots or ():
                root = Path(root)
                resolved = root.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                hit_directory, previous = _cached_region(root, relative, key, region["role"])
                if previous is not None:
                    previous = _cached_glyph_review(hit_directory, drawing, region, config, previous)
                    if previous is not None:
                        from_fallback = True
                        break
        if previous is not None:
            record = _apply_registration(previous, region)
            if from_fallback and hit_directory.resolve() != target.resolve():
                target.parent.mkdir(parents=True, exist_ok=True)
                copytree(hit_directory, target, dirs_exist_ok=True)
                write_json(target / "extraction.json", {**record, "reused": False})
            return {**record, "reused": True}
    directory = target
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "extraction.json"
    if region.get("bounds") is None and drawing.suffix.lower() == ".dxf":
        region = {**region, "bounds": layout_bounds(drawing, region["layout"])}
    if region["role"] == "access":
        table = read_region_access(drawing, region, document_cache=document_cache)
        if table["rows"]:
            result = {"status": "done", "table": table}
        else:
            diagnostic = next((issue["description"] for issue in table.get("unresolved") or []
                               if issue.get("reason") == "pdf_access_raster_region"), None)
            result = {"status": "needs_correction", "table": table,
                      "error": diagnostic or "Access table parsed no rows. Check the header text and row labels "
                                             "printed in the region against the spec, then re-run; extraction.json "
                                             "keeps the parsed table and its unresolved evidence."}
    else:
        result = _select(drawing, region, settings, directory)
    result.update(key=key, region=region, reused=False)
    write_json(path, result)
    return result
