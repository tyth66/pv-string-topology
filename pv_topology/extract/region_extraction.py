"""Measure and extract a single drawing region, keeping its original evidence reusable."""
from typing import Any

import base64
import binascii
import hashlib
from argparse import Namespace
from collections import defaultdict
from copy import deepcopy
from pathlib import Path
from shutil import copy2, copytree
from tempfile import TemporaryDirectory

import pv_topology.extract.calibration as calibration
from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.drawing import module_uid
from pv_topology.extract.cad.segmented import build_manifest as build_segmented_manifest
from pv_topology.extract.cad.strings import build_manifest as build_polyline_manifest
from pv_topology.extract.pdf.strings import build_manifest as build_pdf_manifest
from pv_topology.extract.pdf.strings import prepare as prepare_pdf
from pv_topology.extract.semantics import resolve_profile
from pv_topology.workspace.io import read_json, write_json_atomic as write_json
from pv_topology.extract.access.region import access_spec_error, read_region_access
from pv_topology.extract.glyph.binding import (
    GlyphBindingError, region_glyph_review, resolve_glyph_map, validate_glyph_chars,
)


_CACHE_SCHEMA = 4
_PDF_PREPROCESS_VERSION = "pdf-preprocess-v8"
_PREPARED_CACHE_PREFIX = "prepared-cache-"


def _cache_content_digest(record):
    content = {key: value for key, value in record.items()
               if key not in ("content_digest", "reused", "glyph_review")}
    region = content.get("region")
    if isinstance(region, dict):
        content["region"] = {key: value for key, value in region.items()
                             if key not in ("physical_id", "transform", "reason")}
    manifest = content.get("manifest")
    if isinstance(manifest, dict):
        manifest = dict(manifest)
        source = manifest.get("source")
        if isinstance(source, dict):
            manifest["source"] = {key: value for key, value in source.items()
                                  if key not in ("physical_id", "transform")}
        content["manifest"] = manifest
    return fingerprint(content)


def _valid_content_digest(record, *, required=False):
    digest = record.get("content_digest")
    if digest is None and not required:
        return True
    return _is_sha256(digest) and digest == _cache_content_digest(record)


def _is_sha256(value):
    return (isinstance(value, str) and len(value) == 64
            and all(char in "0123456789abcdefABCDEF" for char in value))


def _drawing_sha256(drawing, digest, drawing_digest=None):
    if drawing_digest is not None:
        return drawing_digest
    if _is_sha256(digest):
        from pv_topology.extract.sources import source_info
        return source_info(drawing)["sha256"]
    return None


def _file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_artifact_name(name):
    return (isinstance(name, str) and bool(name) and Path(name).name == name
            and name not in (".", "..") and "/" not in name and "\\" not in name)


def _validate_region_glyph_chars(region, config):
    if "glyph_chars" not in config:
        return
    glyph_chars = config["glyph_chars"]
    validate_glyph_chars({"glyph_chars": glyph_chars})
    if isinstance(glyph_chars, dict) and region["region_id"] in glyph_chars:
        validate_glyph_chars(
            {"glyph_chars": {region["region_id"]: glyph_chars[region["region_id"]]}},
            regions=[region],
        )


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
        from pv_topology.extract.cad import inline
        from pv_topology.extract.sources import load_dxf_document

        document, _ = load_dxf_document(drawing)
        sheet = inline.frame(document.layout(region["layout"]), region["bounds"])
        if (sheet and options["module_layer"] == sheet.modules[0]["layer"]
                and options["wire_layer"] == next(iter(sheet.wires.values()))["layer"]
                and arguments.label_layer == [options["wire_layer"]]):
            return inline.manifest(drawing, region, sheet)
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


def _pdf_prepare_config(region, options, config):
    settings = {**options, "page": region["page"], "region_id": region["region_id"],
                "bounds_pt": region["bounds"], "labels": region.get("labels", [])}
    settings["skip_polarity"] = True
    return {**config["calibration"], "regions": [settings]}


def _pdf_preprocess_input(drawing_digest, prepare_config):
    return fingerprint([_PDF_PREPROCESS_VERSION, drawing_digest, prepare_config])


def _prepared_shape_valid(prepared, region_id):
    if not isinstance(prepared, dict):
        return False
    regions = prepared.get("regions")
    glyphs = prepared.get("glyphs")
    sheets = prepared.get("glyph_review_sheets")
    if (not isinstance(regions, list) or len(regions) != 1
            or not isinstance(regions[0], dict) or regions[0].get("region_id") != region_id
            or not isinstance(glyphs, list)
            or not isinstance(sheets, list) or not sheets
            or not all(_safe_artifact_name(name) and name.lower().endswith(".png")
                       for name in sheets)):
        return False
    if not all(isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"]
               for entry in glyphs):
        return False
    return True


def _prepared_base(prepared):
    return {key: value for key, value in prepared.items() if key != "preprocessing"}


def _prepared_metadata_valid(prepared, region_id, input_key):
    if not _prepared_shape_valid(prepared, region_id):
        return False
    metadata = prepared.get("preprocessing")
    if not isinstance(metadata, dict) or metadata.get("input") != input_key:
        return False
    products, digest = metadata.get("products"), metadata.get("digest")
    if (not isinstance(products, dict) or not _is_sha256(digest)
            or not all(_safe_artifact_name(name) and _is_sha256(expected)
                       for name, expected in products.items())):
        return False
    if any(name not in products for name in prepared["glyph_review_sheets"]):
        return False
    return fingerprint({"input": input_key, "prepared": _prepared_base(prepared),
                        "products": products}) == digest


def _write_prepared_metadata(directory, prepared, input_key):
    base = _prepared_base(prepared)
    products = {path.name: _file_sha256(path)
                for path in sorted(Path(directory).iterdir())
                if path.is_file() and path.name != "prepared.json"}
    digest = fingerprint({"input": input_key, "prepared": base, "products": products})
    prepared = {**base, "preprocessing": {"input": input_key, "digest": digest, "products": products}}
    write_json(Path(directory) / "prepared.json", prepared)
    return prepared


def _prepared_cache_path(directory, input_key):
    return Path(directory) / f"{_PREPARED_CACHE_PREFIX}{input_key}.json"


def _load_prepared_file(directory, region_id):
    directory = Path(directory)
    path = directory / "prepared.json"
    if not path.is_file():
        return None
    try:
        prepared = read_json(path)
    except (OSError, TypeError, ValueError):
        return None
    if not isinstance(prepared, dict):
        return None
    metadata = prepared.get("preprocessing")
    if not isinstance(metadata, dict):
        return None
    input_key = metadata.get("input")
    if not _is_sha256(input_key) or not _prepared_metadata_valid(prepared, region_id, input_key):
        return None
    for name, expected in metadata["products"].items():
        product = directory / name
        if not product.is_file():
            return None
        try:
            actual = _file_sha256(product)
        except OSError:
            return None
        if actual != expected:
            return None
    return prepared, input_key


def _load_prepared_artifact(directory, region_id, input_key):
    loaded = _load_prepared_file(directory, region_id)
    if loaded is None or loaded[1] != input_key:
        return None
    return loaded[0]


def _read_prepared_cache(path, region_id, input_key):
    try:
        cache = read_json(path)
    except (OSError, TypeError, ValueError):
        return None
    if not isinstance(cache, dict):
        return None
    prepared, products = cache.get("prepared"), cache.get("products")
    if (not isinstance(prepared, dict) or not isinstance(products, dict)
            or not _prepared_metadata_valid(prepared, region_id, input_key)):
        return None
    expected = prepared["preprocessing"]["products"]
    if set(products) != set(expected):
        return None
    decoded = {}
    for name, digest in expected.items():
        encoded = products.get(name)
        if not isinstance(encoded, str):
            return None
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (TypeError, ValueError, binascii.Error):
            return None
        if hashlib.sha256(raw).hexdigest() != digest:
            return None
        decoded[name] = raw
    return prepared, decoded


def _write_prepared_cache(directory, prepared, source):
    metadata = prepared.get("preprocessing")
    if not isinstance(metadata, dict) or not _is_sha256(metadata.get("input")):
        return
    products = {}
    for name in metadata["products"]:
        products[name] = base64.b64encode((Path(source) / name).read_bytes()).decode("ascii")
    write_json(_prepared_cache_path(directory, metadata["input"]),
               {"prepared": prepared, "products": products})


def _copy_prepared(prepared, source, output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    copy2(Path(source) / "prepared.json", output / "prepared.json")
    for name in prepared["preprocessing"]["products"]:
        copy2(Path(source) / name, output / name)


def _materialize_prepared(prepared, products, output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    write_json(output / "prepared.json", prepared)
    for name, raw in products.items():
        (output / name).write_bytes(raw)


def _load_prepared_from_dir(directory, region_id, input_key):
    directory = Path(directory)
    if (directory / "prepared.json").is_file():
        loaded = _load_prepared_file(directory, region_id)
        if loaded is None:
            return None
        prepared, actual_key = loaded
        if actual_key == input_key:
            return prepared, None
    cache_path = _prepared_cache_path(directory, input_key)
    if not cache_path.is_file():
        return None
    return _read_prepared_cache(cache_path, region_id, input_key)


def _reuse_prepared(prepared_dirs, output, region_id, input_key):
    for directory in prepared_dirs:
        loaded = _load_prepared_from_dir(directory, region_id, input_key)
        if loaded is None:
            continue
        prepared, products = loaded
        if products is None:
            _copy_prepared(prepared, directory, output)
        else:
            _materialize_prepared(prepared, products, output)
        return prepared
    return None


def _prepared_dir_usable(directory, region_id):
    directory = Path(directory)
    path = directory / "extraction.json"
    if not path.is_file():
        return True
    if not (directory / "prepared.json").is_file():
        return False
    try:
        record = read_json(path)
    except (OSError, TypeError, ValueError):
        return False
    if not isinstance(record, dict) or record.get("status") not in ("done", "needs_correction", "failed"):
        return False
    if not _valid_content_digest(record):
        return False
    region = record.get("region")
    if region is not None and (not isinstance(region, dict) or region.get("region_id") != region_id):
        return False
    if "manifest" in record and not _valid_manifest(record["manifest"], region_id):
        return False
    if "table" in record and not _valid_access_table(record["table"], region_id):
        return False
    return record["status"] != "done" or "manifest" in record or "table" in record


def _prepared_region_dirs(directory, region_id, cache_root, cache_roots):
    roots = [Path(directory)]
    if cache_root is not None:
        roots.append(Path(cache_root))
    roots.extend(Path(root) for root in cache_roots or ())
    result, seen = [], set()
    for root in roots:
        candidate = root / "regions" / region_id
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if candidate.is_dir() and _prepared_dir_usable(candidate, region_id):
            result.append(candidate)
    return tuple(result)


def _pdf_trial_key(drawing, region, options, config, drawing_digest=None):
    if drawing.suffix.lower() != ".pdf":
        return None
    if drawing_digest is None:
        from pv_topology.extract.sources import source_info
        drawing_digest = source_info(drawing)["sha256"]
    return _pdf_preprocess_input(drawing_digest, _pdf_prepare_config(region, options, config))


def _trial(drawing, region, options, config, output, *, drawing_digest=None, prepared_dirs=(),
           cache_directory=None):
    if drawing.suffix.lower() != ".pdf":
        options = {**options, "terminal_blocks": None}
        return _cad_manifest(drawing, region, options), None
    prepare_config = _pdf_prepare_config(region, options, config)
    if drawing_digest is None:
        from pv_topology.extract.sources import source_info
        drawing_digest = source_info(drawing)["sha256"]
    input_key = _pdf_preprocess_input(drawing_digest, prepare_config)
    prepared = (_reuse_prepared(prepared_dirs, output, region["region_id"], input_key)
                if prepared_dirs else None)
    if prepared is None:
        prepare_pdf(drawing, prepare_config, output, quiet=True)
        prepared = _write_prepared_metadata(output, read_json(output / "prepared.json"), input_key)
    if cache_directory is not None:
        _write_prepared_cache(cache_directory, prepared, output)
    glyph_map = resolve_glyph_map(prepared, region["region_id"], config)
    manifest = build_pdf_manifest(prepared, glyph_map)
    evidence = prepared["regions"][0]
    manifest["source"]["candidates"] = {key: evidence[key] for key in (
        "crosshatched_component_candidates", "boundary_label_candidates", "width_trials", "drawing_frames",
        "closed_rectangles")
        if evidence.get(key)}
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
        if "unit_id" in reference:
            module["module_uid"] = module_uid(reference["unit_id"], reference)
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
            if entry.get("reason") == "pdf_plan_count":
                entry["route_source_ref"] = route["source_ref"]
            if "bbox" in route["source_ref"]:
                reference.setdefault("bbox", route["source_ref"]["bbox"])
        for claims in (entry.get("count_claims", []), (entry.get("electrical_assignment") or {}).get("claims", [])):
            for claim in claims:
                if entry.get("source_ref") and claim.get("source_ref") == entry["source_ref"]:
                    claim["source_ref"] = reference
        entry["source_ref"] = reference
        entry["region_id"] = region["region_id"]
        # CAD can return the route itself as evidence. Freeze its locator before station edits.
        if entry.get("reason") == "missing_label" and "candidate_paths" in entry:
            entry["candidate_paths"] = deepcopy(entry["candidate_paths"])


def _select(drawing, region, settings, directory, *, drawing_digest=None, prepared_dirs=(),
            prepared_cache_dir=None):
    options = settings["options"]
    choices = [options] if options else calibration.candidates(drawing, region)
    trials, best, winner, tied, glyph_errors = [], None, None, False, []
    with TemporaryDirectory(dir=directory) as work:
        for index, candidate in enumerate(choices):
            default = "cad_segmented" if "module_size" in candidate else "cad_polyline"
            candidate = {"mode": region.get("mode") or default, **candidate}
            output = Path(work) / str(index)
            trial: dict[str, Any] = {"parameters": candidate}
            trials.append(trial)
            try:
                manifest, glyph_review = _trial(drawing, region, candidate, settings, output,
                                                drawing_digest=drawing_digest,
                                                prepared_dirs=prepared_dirs,
                                                cache_directory=prepared_cache_dir)
                if not manifest["inventory"]["modules"] and not manifest["labels"]:
                    raise ValueError("No component or string evidence in the selected region.")
            except GlyphBindingError as error:
                glyph_errors.append(error)
                trial["error"] = str(error)
                continue
            except (ValueError, KeyError, TypeError) as error:
                trial["error"] = str(error)
                continue
            if not options and drawing.suffix.lower() == ".pdf":
                if refined := calibration.exclude_hatched_openings(drawing, region, candidate, manifest):
                    choices.append(refined)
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
            elif score == best and winner is not None and signature != winner[2]:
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
        if prepared_cache_dir is not None:
            winner_key = _pdf_trial_key(drawing, region, trial["parameters"], settings, drawing_digest)
            if winner_key is not None:
                _prepared_cache_path(prepared_cache_dir, winner_key).unlink(missing_ok=True)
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
        result = {"status": "done", "manifest": manifest, "parameters": trial["parameters"],
                  "glyph_review": glyph_review}
        if drawing.suffix.lower() == ".pdf":
            result["prepared_version"] = _PDF_PREPROCESS_VERSION
        return result


def wiring_observation(config, region_id):
    item = config.get("wiring_observations", {}).get(region_id)
    return None if item == "automatic" else item


def region_settings(drawing, region, config, digest, *, drawing_digest=None):
    """Derive a shared cache identity for the same measurement in any workspace."""
    settings: dict[str, Any] = {}
    if region["role"] == "access":
        settings["semantic_profile"] = resolve_profile(config.get("semantic_profile")).as_dict()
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
    if (observation := wiring_observation(config, region["region_id"])) is not None:
        settings["observation"] = observation
    geometry = {key: value for key, value in region.items() if key not in ("physical_id", "transform", "reason")}
    if region["role"] == "access" and "page" not in region:
        cache_scope = "access-table-source-v6"
    elif region["role"] == "wiring":
        cache_scope = ("pdf-regional-calibration-v16" if drawing.suffix.lower() == ".pdf"
                       else "cad-regional-calibration-v10")
    else:
        cache_scope = "pdf-access-table-v9"
    dependencies = [digest, geometry, settings, cache_scope]
    actual_drawing = _drawing_sha256(drawing, digest, drawing_digest)
    if actual_drawing is not None and actual_drawing != digest:
        dependencies.append({"drawing_sha256": actual_drawing})
    key = fingerprint(dependencies)
    return key, settings


def _valid_access_table(table, region_id):
    if (not isinstance(table, dict) or table.get("region_id") != region_id
            or table.get("kind") not in ("page", "layout")
            or not isinstance(table.get("source_ref"), dict)
            or not isinstance(table.get("rows"), list)):
        return False
    for field in ("inverters", "mppt_inventory", "unresolved"):
        if (not isinstance(table.get(field), list)
                or not all(isinstance(item, dict) for item in table[field])):
            return False
    for row in table["rows"]:
        if (not isinstance(row, dict) or not isinstance(row.get("row_id"), str)
                or not row["row_id"] or not isinstance(row.get("group_id"), str)
                or not row["group_id"] or row.get("region_id") != region_id
                or (row.get("string_id") is not None and not isinstance(row["string_id"], str))):
            return False
    return True


def _valid_manifest(manifest, region_id):
    if not isinstance(manifest, dict):
        return False
    source = manifest.get("source")
    inventory = manifest.get("inventory")
    if not isinstance(source, dict) or not isinstance(inventory, dict):
        return False
    modules = inventory.get("modules")
    routes, labels, unresolved = (manifest.get(field) for field in ("routes", "labels", "unresolved"))
    if (not isinstance(modules, list) or not isinstance(routes, list)
            or not isinstance(labels, list) or not isinstance(unresolved, list)):
        return False
    if source.get("region_id") not in (None, region_id):
        return False
    if any(not isinstance(item, dict) or not isinstance(item.get("module_id"), str)
           or not item["module_id"] for item in modules):
        return False
    if any(not isinstance(item, dict) or not isinstance(item.get("string_id"), str)
           or not item["string_id"] for item in routes):
        return False
    if any(not isinstance(item, dict) or not isinstance(item.get("string_id"), str)
           or not item["string_id"] for item in labels):
        return False
    return all(isinstance(item, dict) for item in unresolved)


def _cached_region(root, relative, key, role):
    directory = Path(root) / relative
    region_id = Path(relative).name
    path = directory / "extraction.json"
    if not path.is_file():
        return None, None
    try:
        record = read_json(path)
    except (OSError, TypeError, ValueError):
        return None, None
    if (not isinstance(record, dict) or type(record.get("cache_schema")) is not int
            or record["cache_schema"] != _CACHE_SCHEMA or record.get("key") != key
            or record.get("status") != "done"):
        return None, None
    if ("region" in record and (not isinstance(record["region"], dict)
                                or record["region"].get("region_id") != region_id)):
        return None, None
    payload = record.get("table" if role == "access" else "manifest")
    if not isinstance(payload, dict):
        return None, None
    if role == "access":
        if not _valid_access_table(payload, region_id):
            return None, None
    else:
        if (not isinstance(record.get("parameters"), dict)
                or not _valid_manifest(payload, region_id)):
            return None, None
    if not _valid_content_digest(record, required=True):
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


def _pdf_prepared_required(record):
    if record.get("prepared_version") == _PDF_PREPROCESS_VERSION:
        return True
    manifest = record.get("manifest")
    source = manifest.get("source") if isinstance(manifest, dict) else None
    return (isinstance(source, dict) and (source.get("units") == "PDF display pt"
                                          or source.get("mode") == "pdf"
                                          or source.get("coordinate_frame") == "pdf_display_pt"))


def _cached_glyph_review(hit_directory, drawing, region, config, settings, record, *, drawing_digest=None):
    if region["role"] != "wiring":
        return record
    if drawing.suffix.lower() != ".pdf":
        if "glyph_review" in record:
            return record if record["glyph_review"] is None or isinstance(record["glyph_review"], dict) else None
        return {**record, "glyph_review": None}
    if not _pdf_prepared_required(record):
        return record if "glyph_review" in record else None
    if drawing_digest is None:
        from pv_topology.extract.sources import source_info
        drawing_digest = source_info(drawing)["sha256"]
    parameters = record.get("parameters")
    if not isinstance(parameters, dict):
        return None
    cached_region = record.get("region") if isinstance(record.get("region"), dict) else region
    input_key = _pdf_preprocess_input(
        drawing_digest, _pdf_prepare_config(cached_region, parameters, settings))
    prepared = _load_prepared_artifact(hit_directory, region["region_id"], input_key)
    if prepared is None:
        return None
    glyph_map = resolve_glyph_map(prepared, region["region_id"], config)
    return {**record, "glyph_review": region_glyph_review(prepared, region["region_id"], glyph_map)}


def extract_region(directory, drawing, region, config, digest, document_cache=None, *,
                   cache_root=None, cache_roots=None, use_cache=True, drawing_digest=None):
    _validate_region_glyph_chars(region, config)
    if region["role"] == "access" and (error := access_spec_error(region)):
        raise ValueError(f"{region['region_id']}: {error}")
    drawing_digest = _drawing_sha256(drawing, digest, drawing_digest)
    key, settings = region_settings(drawing, region, config, digest, drawing_digest=drawing_digest)
    relative = Path("regions") / region["region_id"]
    target = Path(directory) / relative
    if "observation" in settings:
        from .observations import observed_wiring

        record = observed_wiring(drawing, region, settings["observation"])
        locate_objects(record["manifest"], region)
        record.update(key=key, region=region, reused=False, observation_digest=fingerprint(settings["observation"]))
        write_json(target / "extraction.json", record)
        return record
    prepared_dirs = ()
    if use_cache:
        primary = Path(cache_root) if cache_root is not None else Path(directory)
        hit_directory, previous = _cached_region(primary, relative, key, region["role"])
        if previous is not None:
            previous = _cached_glyph_review(hit_directory, drawing, region, config, settings, previous,
                                            drawing_digest=drawing_digest)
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
                    previous = _cached_glyph_review(hit_directory, drawing, region, config, settings, previous,
                                                    drawing_digest=drawing_digest)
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
        prepared_dirs = _prepared_region_dirs(directory, region["region_id"], cache_root, cache_roots)
    directory = target
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "extraction.json"
    if region.get("bounds") is None and drawing.suffix.lower() == ".dxf":
        region = {**region, "bounds": layout_bounds(drawing, region["layout"])}
    if region["role"] == "access":
        table = read_region_access(drawing, region, document_cache=document_cache,
                                   semantics=settings["semantic_profile"])
        if table["rows"] or table.get("terminal_inventory"):
            result = {"status": "done", "table": table}
        else:
            diagnostic = next((issue["description"] for issue in table.get("unresolved") or []
                               if issue.get("reason") == "pdf_access_raster_region"), None)
            result = {"status": "needs_correction", "table": table,
                      "error": diagnostic or "Access table parsed no rows. Check the header text and row labels "
                                             "printed in the region against the spec, then re-run; extraction.json "
                                             "keeps the parsed table and its unresolved evidence."}
    else:
        result = _select(drawing, region, settings, directory, drawing_digest=drawing_digest,
                         prepared_dirs=prepared_dirs,
                         prepared_cache_dir=directory if use_cache else None)
    result.update(key=key, region=region, reused=False, cache_schema=_CACHE_SCHEMA)
    result["content_digest"] = _cache_content_digest(result)
    write_json(path, result)
    return result
