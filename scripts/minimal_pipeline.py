"""Minimal PV topology pipeline: discover one drawing, extract once, write the topology.

No locks, revisions, idempotency, gates, review or audit.
"""

import shutil
import subprocess
from argparse import Namespace
from pathlib import Path
from uuid import uuid4

from discover_topology import cad_candidates, pdf_candidates
from extract_dxf_segmented import build_manifest as build_segmented_manifest
from extract_dxf_strings import build_manifest as build_polyline_manifest
from extract_pdf_strings import build_manifest as build_pdf_manifest
from extract_pdf_strings import prepare as prepare_pdf
from merge_cad_regions import merge_cad_regions
from minimal_compile import compile_manifest, read_json, write_json
from minimal_units import build_units, classify_units as classify_ledger, render_layout

WORKSPACE = Path.cwd().resolve()
RUNS = WORKSPACE / "runs"
DRAWINGS = {".pdf", ".dxf", ".dwg"}
ROLES = {"topology": "result/topology.json", "manifest": "result/manifest.json",
         "discovery": "discovery.json", "units": "units.json",
         "labels": "result/label_candidates.json",
         "result": "result/result.json", "task": "task.json"}


def _source_path(value):
    path = (WORKSPACE / value).resolve() if not Path(value).is_absolute() else Path(value).resolve()
    if path.suffix.lower() not in DRAWINGS:
        raise ValueError(f"Unsupported drawing format: {path.suffix}")
    if not path.is_file():
        raise ValueError(f"Drawing not found: {path}")
    return path


def _task_directory(task_id):
    if not isinstance(task_id, str) or len(task_id) != 32 or not set(task_id) <= set("0123456789abcdef"):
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
    """Bind one drawing and return a task_id with its page or layout inventory."""
    original = _source_path(source)
    references = {name: _source_path(value) for name, value in (reference_sources or {}).items()}
    task_id = uuid4().hex
    directory = RUNS / task_id
    directory.mkdir(parents=True)
    drawing = original
    if original.suffix.lower() == ".pdf":
        inventory = pdf_candidates(original, directory)
    else:
        if original.suffix.lower() == ".dwg":
            drawing = _convert_dwg(original, directory)
        inventory = cad_candidates(drawing, label_pattern)
        inventory["drawing"] = str(drawing)
    write_json(directory / "task.json", {"source": str(original), "drawing": str(drawing),
                                         "references": {name: str(path) for name, path in references.items()}})
    write_json(directory / "discovery.json", inventory)
    units = build_units(inventory)
    write_json(directory / "units.json", {"units": units, "decisions": {}})
    return {"task_id": task_id, "source": str(original), "inventory": inventory, "units": units}


def classify_units(task_id, decisions):
    """Store the agent's page/layout triage decisions in units.json."""
    directory = _task_directory(task_id)
    return classify_ledger(directory, decisions)


def view_unit(task_id, unit_id, bbox=None, scale=2.0):
    """Render one page or layout as PNG so an agent can judge it visually."""
    directory = _task_directory(task_id)
    task = read_json(directory / "task.json")
    ledger = read_json(directory / "units.json")
    unit = next((item for item in ledger["units"] if item["unit_id"] == unit_id), None)
    if unit is None:
        raise ValueError(f"Unknown unit_id {unit_id!r}")
    if unit["kind"] == "page":
        import pymupdf

        with pymupdf.open(task["source"]) as document:
            page = document[unit["source_ref"]["page"] - 1]
            rect = pymupdf.Rect(bbox) if bbox else page.rect
            pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=rect,
                                     colorspace=pymupdf.csRGB)
        return pixmap.tobytes("png"), {"unit_id": unit_id, "kind": "page",
                                       "page": unit["source_ref"]["page"],
                                       "bbox": list(rect), "scale": scale}
    data, meta = render_layout(Path(task["drawing"]), unit["source_ref"]["layout"], bbox,
                               unit["signals"].get("module_layer"))
    return data, {"unit_id": unit_id, "kind": "layout", **meta}


def _unit_decisions(directory):
    ledger = read_json(directory / "units.json")
    if not ledger.get("decisions"):
        raise ValueError("Classify units first: discover, view_unit, then classify_units.")
    return ledger


def _selected_wiring(ledger):
    selected, duplicates = [], []
    for unit in ledger["units"]:
        decision = ledger["decisions"].get(unit["unit_id"], {})
        if decision.get("duplicate_of"):
            duplicates.append(unit["unit_id"])
            continue
        if decision.get("decision") == "extract" and "wiring" in (decision.get("roles") or []):
            selected.append(unit)
    if not selected:
        raise ValueError("No unit is marked decision=extract with role=wiring in units.json.")
    return selected, duplicates


def _preset(config, unit, decision):
    presets = config.get("parameters") or {}
    name = (decision.get("parameters")
            or (config.get("unit_parameters") or {}).get(unit["unit_id"])
            or (config.get("by_role") or {}).get("wiring"))
    if name is None and len(presets) == 1:
        name = next(iter(presets))
    if name is None:
        raise ValueError(f"Set by_role.wiring or one parameters group for unit {unit['unit_id']}.")
    if name not in presets:
        raise ValueError(f"Unknown parameters group {name!r} for unit {unit['unit_id']}.")
    return presets[name]


ACCESS_KEYS = ("access_table_layer", "access_text_layer", "access_line_tolerance", "inverter_group")


def _access_specs(ledger):
    specs = []
    for unit in ledger["units"]:
        decision = ledger["decisions"].get(unit["unit_id"], {})
        if "access" in (decision.get("roles") or []) and decision.get("access"):
            specs.append({"unit_id": unit["unit_id"], "page": unit["source_ref"].get("page"),
                          "layout": unit["source_ref"].get("layout"), "spec": decision["access"]})
    return specs


def _combine_manifests(manifests):
    combined = {"source": {}, "inventory": {"type": "explicit", "modules": []},
                "labels": [], "routes": [], "unresolved": []}
    for manifest in manifests:
        combined["inventory"]["modules"].extend((manifest.get("inventory") or {}).get("modules") or [])
        combined["labels"].extend(manifest.get("labels") or [])
        combined["routes"].extend(manifest.get("routes") or [])
        combined["unresolved"].extend(manifest.get("unresolved") or [])
        for key, value in (manifest.get("source") or {}).items():
            combined["source"].setdefault(key, value)
    return combined


def _unit_result(manifest=None, error=None):
    modules = (manifest.get("inventory") or {}).get("modules") if manifest else []
    return {"status": "failed" if error else "done", "modules": len(modules or []),
            "routes": len((manifest or {}).get("routes") or []),
            "strings": len((manifest or {}).get("labels") or []), "error": error}


def _pdf_manifest_from_units(source, config, directory):
    ledger = _unit_decisions(directory)
    units, duplicates = _selected_wiring(ledger)
    discovery = read_json(directory / "discovery.json")
    page_bounds = {page["page"]: page["bounds_pt"] for page in discovery["pages"]}
    calibration = config.get("calibration") or {}
    specs = list(calibration.get("access_tables") or [])
    seen = {spec.get("page") for spec in specs}
    for item in _access_specs(ledger):
        if item["page"] is not None and item["page"] not in seen:
            specs.append({"page": item["page"], **item["spec"]})
            seen.add(item["page"])
    manifests, unit_results = [], {}
    for unit in units:
        unit_id = unit["unit_id"]
        decision = ledger["decisions"].get(unit_id, {})
        options = _preset(config, unit, decision)
        if decision.get("labels"):
            label_config = {**(options.get("label") or {}), "style": "manual",
                            "labels": decision["labels"]}
            label_config.setdefault("match_distance_pt", 60)
            label_config.setdefault("match_margin_pt", 5)
            options = {**options, "label": label_config}
        region = {**options, "page": unit["source_ref"]["page"],
                  "bounds_pt": page_bounds[unit["source_ref"]["page"]]}
        unit_calibration = {**calibration, "regions": [region]}
        if specs:
            unit_calibration["access_tables"] = specs
        prepared_dir = directory / "result/work" / f"prepared-{unit_id}"
        shutil.rmtree(prepared_dir, ignore_errors=True)
        try:
            prepare_pdf(source, unit_calibration, prepared_dir, quiet=True)
            manifest = build_pdf_manifest(read_json(prepared_dir / "prepared.json"),
                                          config.get("glyph_map") or {})
            if not (manifest.get("inventory") or {}).get("modules"):
                raise ValueError("Selected unit produced no modules.")
        except Exception as exc:
            unit_results[unit_id] = _unit_result(error=str(exc))
            continue
        manifests.append(manifest)
        unit_results[unit_id] = _unit_result(manifest)
    if not manifests:
        raise ValueError("No PDF unit extracted: " + "; ".join(
            f"{unit_id}: {result['error']}" for unit_id, result in unit_results.items()))
    combined = _combine_manifests(manifests)
    combined["source"]["unit_results"] = unit_results
    for unit_id, result in unit_results.items():
        if result["status"] == "failed":
            combined["unresolved"].append({"description": f"Unit {unit_id} extraction failed: {result['error']}",
                                            "reason": "unit_failed", "unit_id": unit_id})
    return combined, [unit_id for unit_id, result in unit_results.items() if result["status"] == "done"], \
        duplicates, unit_results


def _layout_bounds(drawing, layout_name, module_layer, wire_layer=None, label_layers=()):
    from ezdxf import recover
    from ezdxf import bbox as ezbbox

    document, _ = recover.readfile(drawing)
    layout = document.layout(layout_name)
    points = []
    for entity in layout:
        if entity.dxftype() == "LWPOLYLINE" and entity.dxf.layer == module_layer:
            vertices = [tuple(point)[:2] for point in entity.vertices_in_wcs()]
            if len(vertices) >= 3 and (entity.closed or vertices[0] == vertices[-1]):
                points.extend(vertices)
        elif entity.dxf.layer == wire_layer and entity.dxftype() in ("LINE", "LWPOLYLINE"):
            if entity.dxftype() == "LINE":
                points.extend([(entity.dxf.start.x, entity.dxf.start.y),
                               (entity.dxf.end.x, entity.dxf.end.y)])
            else:
                points.extend(tuple(point)[:2] for point in entity.vertices_in_wcs())
        elif entity.dxftype() in ("TEXT", "MTEXT") and entity.dxf.layer in label_layers:
            extent = ezbbox.extents([entity])
            if extent.has_data:
                points.extend([(extent.extmin.x, extent.extmin.y), (extent.extmax.x, extent.extmax.y)])
            else:
                point = entity.dxf.insert
                points.append((point.x, point.y))
    if not points:
        for entity in layout:
            if entity.dxftype() == "LINE":
                points.extend([(entity.dxf.start.x, entity.dxf.start.y),
                               (entity.dxf.end.x, entity.dxf.end.y)])
    if not points:
        raise ValueError(f"Layout {layout_name!r} has no line geometry to bound.")
    xs, ys = [point[0] for point in points], [point[1] for point in points]
    pad = max(max(xs) - min(xs), max(ys) - min(ys)) * .02 or 1
    return [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad]


def _cad_manifest_from_units(task, config, mode, directory):
    ledger = _unit_decisions(directory)
    units, duplicates = _selected_wiring(ledger)
    overrides = config.get("unit_bounds") or {}
    access_by_layout = {}
    for item in _access_specs(ledger):
        if item["layout"]:
            access_by_layout.setdefault(item["layout"], {}).update(
                {key: value for key, value in item["spec"].items() if key in ACCESS_KEYS})
    builder = build_polyline_manifest if mode == "cad_polyline" else build_segmented_manifest
    manifests, unit_results = [], {}
    for unit in units:
        unit_id = unit["unit_id"]
        layout = unit["source_ref"]["layout"]
        decision = ledger["decisions"].get(unit_id, {})
        options = {**_preset(config, unit, decision), **access_by_layout.get(layout, {})}
        labels = options.get("label_layer")
        labels = [labels] if isinstance(labels, str) else list(labels or [])
        try:
            bounds = overrides.get(unit_id) or _layout_bounds(
                task["drawing"], layout, options.get("module_layer") or unit["signals"].get("module_layer"),
                options.get("wire_layer"), labels)
            manifest = builder(_cad_options(task["drawing"], {**options, "layout": layout, "bounds": bounds}, mode))
            if not (manifest.get("inventory") or {}).get("modules"):
                raise ValueError("Selected unit produced no modules.")
        except Exception as exc:
            unit_results[unit_id] = _unit_result(error=str(exc))
            continue
        manifests.append(manifest)
        unit_results[unit_id] = _unit_result(manifest)
    if not manifests:
        raise ValueError("No CAD unit extracted: " + "; ".join(
            f"{unit_id}: {result['error']}" for unit_id, result in unit_results.items()))
    combined = _combine_manifests(manifests)
    combined["source"]["unit_results"] = unit_results
    for unit_id, result in unit_results.items():
        if result["status"] == "failed":
            combined["unresolved"].append({"description": f"Unit {unit_id} extraction failed: {result['error']}",
                                            "reason": "unit_failed", "unit_id": unit_id})
    return combined, [unit_id for unit_id, result in unit_results.items() if result["status"] == "done"], \
        duplicates, unit_results


def _label_for(route, string_id):
    return {"string_id": string_id, "group_id": None, "expected_count": None,
            "label_text": None, "source_ref": route.get("source_ref")}


def _merge_strings(manifest):
    """Drop identical duplicate strings and rename conflicting/continued IDs before compile."""
    labels = manifest.get("labels") or []
    routes = manifest.get("routes") or []
    labels_by_id, routes_by_id = {}, {}
    for label in labels:
        labels_by_id.setdefault(label["string_id"], []).append(label)
    for route in routes:
        routes_by_id.setdefault(route["string_id"], []).append(route)
    known = set(labels_by_id) | set(routes_by_id)
    kept_labels, kept_routes = [], []
    duplicates, continuations, conflicts = [], [], []
    for string_id in [*labels_by_id, *routes_by_id]:
        if string_id not in known:
            continue
        known.discard(string_id)
        id_labels = labels_by_id.get(string_id, [])
        id_routes = routes_by_id.get(string_id, [])
        if not id_routes:
            kept_labels.append(id_labels[0])
            if len(id_labels) > 1:
                duplicates.append({"string_id": string_id, "kind": "label", "count": len(id_labels) - 1})
            continue
        base = id_routes[0]
        base_ids = tuple(base.get("ordered_module_ids") or base.get("member_ids") or [])
        kept_routes.append(base)
        kept_labels.append(id_labels[0] if id_labels else _label_for(base, string_id))
        for index in range(1, len(id_routes)):
            route = id_routes[index]
            module_ids = tuple(route.get("ordered_module_ids") or route.get("member_ids") or [])
            if module_ids == base_ids:
                duplicates.append({"string_id": string_id, "kind": "route",
                                   "source_ref": route.get("source_ref")})
                continue
            suffix = index + 1
            new_id = f"{string_id}@{suffix}"
            while new_id in known:
                suffix += 1
                new_id = f"{string_id}@{suffix}"
            known.add(new_id)
            route["string_id"] = new_id
            label = id_labels[index] if index < len(id_labels) else _label_for(route, new_id)
            label["string_id"] = new_id
            kept_labels.append(label)
            kept_routes.append(route)
            kind = "continuation" if not set(module_ids) & set(base_ids) else "conflict"
            entry = {"string_id": string_id, "renamed_to": new_id, "kind": kind,
                     "module_count": len(module_ids),
                     "source_ref": route.get("source_ref"), "base_source_ref": base.get("source_ref")}
            (continuations if kind == "continuation" else conflicts).append(entry)
            manifest.setdefault("unresolved", []).append({
                "description": f"String {string_id} appears with a different module set; renamed to {new_id}.",
                "reason": f"string_id_{kind}", "string_id": string_id, "renamed_to": new_id,
                "source_refs": [base.get("source_ref"), route.get("source_ref")]})
    manifest["labels"] = kept_labels
    manifest["routes"] = kept_routes
    merge = {"duplicates": duplicates, "continuations": continuations, "conflicts": conflicts}
    manifest.setdefault("source", {})["unit_merge"] = merge
    return {"duplicate_routes": len([item for item in duplicates if item["kind"] == "route"]),
            "duplicate_labels": len([item for item in duplicates if item["kind"] == "label"]),
            "continuations": len(continuations), "conflicts": len(conflicts),
            "renamed": [item["renamed_to"] for item in continuations + conflicts]}


def _label_candidates(manifest, directory):
    labels = {label["string_id"]: label for label in manifest.get("labels") or []}
    page_bounds = {}
    discovery_path = directory / "discovery.json"
    if discovery_path.is_file():
        page_bounds = {page["page"]: page["bounds_pt"] for page in read_json(discovery_path).get("pages") or []}
    candidates = {}
    for route in manifest.get("routes") or []:
        label = labels.get(route.get("string_id"))
        if label and label.get("label_text"):
            continue
        points = route.get("source_polyline_pt") or []
        if not points:
            continue
        x, y = min(points, key=lambda point: point[0])
        page = (route.get("source_ref") or {}).get("page")
        bbox = [x - 12, y - 10, x + 90, y + 10]
        if page in page_bounds:
            x0, y0, x1, y1 = page_bounds[page]
            bbox = [max(x0, bbox[0]), max(y0, bbox[1]), min(x1, bbox[2]), min(y1, bbox[3])]
        unit_id = f"P{page}" if page else "L?"
        candidates.setdefault(unit_id, []).append({"route_id": route.get("string_id"),
                                                   "bbox": [round(value, 2) for value in bbox],
                                                   "page": page})
    return candidates


def _pdf_manifest(source, config, directory):
    discovery = read_json(directory / "discovery.json")
    page_bounds = {page["page"]: page["bounds_pt"] for page in discovery["pages"]}
    presets = config.get("parameters") or {}
    regions = []
    for region in (config.get("scope") or {}).get("regions", []):
        name = region.get("parameters")
        if not name:
            continue
        options = presets[name]
        for page in region.get("pages") or []:
            bounds = region.get("bounds_pt") or page_bounds[page]
            regions.append({**options, "page": page, "bounds_pt": bounds})
    if not regions:
        raise ValueError("No extraction regions: give scope.regions[].parameters for at least one page.")
    calibration = {**(config.get("calibration") or {}), "regions": regions}
    prepared_dir = directory / "result/work/prepared"
    shutil.rmtree(prepared_dir, ignore_errors=True)
    prepare_pdf(source, calibration, prepared_dir, quiet=True)
    glyph_map = config.get("glyph_map") or {}
    return build_pdf_manifest(read_json(prepared_dir / "prepared.json"), glyph_map)


def _cad_options(drawing, region, mode):
    bounds = region.get("bounds")
    if bounds is None:
        raise ValueError("Each CAD extraction region needs bounds [xmin, ymin, xmax, ymax].")
    labels = region.get("label_layer")
    labels = [labels] if isinstance(labels, str) else list(labels or [])
    access_text = region.get("access_text_layer")
    access_text = [access_text] if isinstance(access_text, str) else list(access_text or [])
    values = {"drawing": Path(drawing), "layout": region.get("layout") or "Model", "bounds": bounds,
              "module_layer": region["module_layer"], "wire_layer": region["wire_layer"],
              "label_layer": labels, "access_table_layer": region.get("access_table_layer"),
              "access_text_layer": access_text,
              "access_line_tolerance": region.get("access_line_tolerance", 0.05),
              "inverter_group": list(region.get("inverter_group") or [])}
    if mode == "cad_polyline":
        values.update(terminal_blocks=region.get("terminal_blocks"),
                      label_distance=region.get("label_distance"),
                      label_margin=region.get("label_margin"))
    else:
        values.update(module_block=region.get("module_block"), module_size=region.get("module_size"),
                      size_tolerance=region.get("size_tolerance"), wire_color=region.get("wire_color"),
                      label_pattern=region.get("label_pattern"),
                      label_unmatched=region.get("label_unmatched", "issue"),
                      join_tolerance=region.get("join_tolerance"),
                      min_intersection=region.get("min_intersection"),
                      max_center_offset=region.get("max_center_offset"),
                      min_members=region.get("min_members", 1),
                      match_distance=region.get("match_distance"),
                      match_margin=region.get("match_margin"))
    return Namespace(**values)


def _cad_manifest(task, config, mode):
    drawing = task["drawing"]
    presets = config.get("parameters") or {}
    regions = []
    for region in (config.get("scope") or {}).get("regions", []):
        name = region.get("parameters")
        if not name:
            continue
        regions.append({**presets[name], "layout": region.get("layout") or "Model",
                        "bounds": region.get("bounds")})
    if not regions:
        raise ValueError("No extraction regions: give scope.regions[].parameters for at least one layout.")
    builder = build_polyline_manifest if mode == "cad_polyline" else build_segmented_manifest
    manifests = [builder(_cad_options(drawing, region, mode)) for region in regions]
    if len(manifests) == 1:
        return manifests[0]
    for manifest in manifests:
        for module in manifest["inventory"]["modules"]:
            module.setdefault("source_entity_handle", module["module_id"])
    labelled = [{"region_id": f"C{index}", **region} for index, region in enumerate(regions, 1)]
    return merge_cad_regions(labelled, manifests)


def _mode(task, config):
    suffix = Path(task["source"]).suffix.lower()
    mode = config.get("mode")
    if mode:
        return mode
    if suffix == ".pdf":
        return "pdf"
    return "cad_segmented"


def extract(task_id, config=None):
    """Extract one task and write its manifest and topology under result/."""
    directory = _task_directory(task_id)
    task = read_json(directory / "task.json")
    config = dict(config or {})
    mode = _mode(task, config)
    used_units, duplicates = [], []
    unit_results = None
    regions = (config.get("scope") or {}).get("regions")
    if mode == "manual_pdf":
        manifest = config.get("manifest")
        if not isinstance(manifest, dict):
            raise ValueError("manual_pdf needs extraction.manifest as an object.")
    elif mode == "pdf":
        if regions:
            manifest = _pdf_manifest(Path(task["source"]), config, directory)
        else:
            manifest, used_units, duplicates, unit_results = _pdf_manifest_from_units(
                Path(task["source"]), config, directory)
    elif mode in ("cad_polyline", "cad_segmented"):
        if regions:
            manifest = _cad_manifest(task, config, mode)
        else:
            manifest, used_units, duplicates, unit_results = _cad_manifest_from_units(
                task, config, mode, directory)
    else:
        raise ValueError(f"Unsupported mode: {mode}")
    merge = None
    if not regions and mode != "manual_pdf":
        merge = _merge_strings(manifest)
    label_candidates = _label_candidates(manifest, directory)
    write_json(directory / "result/label_candidates.json", label_candidates)
    manifest.pop("schema_version", None)
    manifest.setdefault("source", {}).pop("sha256", None)
    topology = compile_manifest(manifest)
    write_json(directory / "result/manifest.json", manifest)
    write_json(directory / "result/topology.json", topology)
    status = "partial" if unit_results and any(
        item["status"] == "failed" for item in unit_results.values()) else "done"
    result = {"status": status, "task_id": task_id, "mode": mode, "source": task["source"],
              "units": used_units, "duplicates": duplicates, "merge": merge,
              "unit_results": unit_results,
              "label_candidates": sum(len(items) for items in label_candidates.values()),
              "artifacts": {"topology": "result/topology.json", "manifest": "result/manifest.json"}}
    write_json(directory / "result/result.json", result)
    return {**result, "topology_summary": topology["summary"]}


def read_artifact(task_id, role):
    """Read one saved task artifact."""
    if role not in ROLES:
        raise ValueError(f"Unknown role {role!r}. Use one of: {', '.join(ROLES)}")
    path = _task_directory(task_id) / ROLES[role]
    if not path.is_file():
        raise ValueError(f"Artifact {role!r} has not been produced yet.")
    return read_json(path)
