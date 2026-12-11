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
    if mode == "manual_pdf":
        manifest = config.get("manifest")
        if not isinstance(manifest, dict):
            raise ValueError("manual_pdf needs extraction.manifest as an object.")
    elif mode == "pdf":
        manifest = _pdf_manifest(Path(task["source"]), config, directory)
    elif mode in ("cad_polyline", "cad_segmented"):
        manifest = _cad_manifest(task, config, mode)
    else:
        raise ValueError(f"Unsupported mode: {mode}")
    manifest.pop("schema_version", None)
    manifest.setdefault("source", {}).pop("sha256", None)
    topology = compile_manifest(manifest)
    write_json(directory / "result/manifest.json", manifest)
    write_json(directory / "result/topology.json", topology)
    result = {"status": "done", "task_id": task_id, "mode": mode, "source": task["source"],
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
