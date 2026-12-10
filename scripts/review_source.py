#!/usr/bin/env python3
"""Produce source evidence for reviewing a PV drawing without editing extraction state."""

import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from drawing_regions import ordered_box
from evidence_refs import route_ref
from inspect_source import cad_entity, source_info
from pdf_review_grid import grid_candidates, locate_grid_rows
from reviewed_access import verify_reviewed_access
from review_workflow import (assemble_profile, audit_delivery, pdf_calibration_report, pdf_geometry_signatures,
                             pdf_holdout_refs, scope_template)
from topology_contract import Evidence, TASK_VERSION, expand_parameters, identity


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def review_calibration(source, path, *, tables_only=False):
    data = read(path)
    if "extraction" not in data:
        return data.get("calibration", data)
    base = path.resolve().parent
    main = identity(base, data["source"])
    if Path(main["file"]) != source.resolve():
        raise ValueError("The review command and task must refer to the same PDF.")
    evidence = Evidence({"main": main, **{key: identity(base, value) for key, value in
                                       data.get("reference_sources", {}).items()}}, base)
    extraction = data["extraction"]
    if data["schema_version"] == TASK_VERSION and not tables_only:
        import pymupdf

        with pymupdf.open(source) as document:
            pages = [{"page": number, "bounds_pt": list(page.rect)}
                     for number, page in enumerate(document, 1)]
        extraction = expand_parameters(data["scope"], extraction, "pdf", pages)
    return evidence.pdf_calibration(extraction["calibration"])


def pdf_rect(document, page, bbox):
    import pymupdf

    if type(page) is not int or not 1 <= page <= len(document):
        raise ValueError(f"PDF page must be in 1..{len(document)}")
    if not ordered_box(bbox) or not document[page - 1].rect.contains(pymupdf.Rect(bbox)):
        raise ValueError(f"Page {page}: box must be inside the displayed original page")
    return pymupdf.Rect(bbox)


def render_pdf_crop(document, identity, page, bbox, scale, output):
    import pymupdf

    if scale <= 0:
        raise ValueError("Crop scale must be positive")
    rect = pdf_rect(document, page, bbox)
    pixmap = document[page - 1].get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=rect, alpha=False)
    with output.open("xb") as stream:
        stream.write(pixmap.tobytes("png"))
    return {"source_ref": {**identity, "page": page, "bbox": bbox,
                           "coordinate_frame": "pdf_display_pt"},
            "pixels_per_point": scale, "pixel_origin": [pixmap.x, pixmap.y], "image": str(output)}


def pdf_crop(source, page, bbox, scale, output):
    import pymupdf

    identity = source_info(source.resolve())
    with pymupdf.open(source) as document:
        return render_pdf_crop(document, identity, page, bbox, scale, output)


def pdf_crops(source, requests, out_dir):
    import pymupdf

    identity = source_info(source.resolve())
    if isinstance(requests, dict) and requests.get("document_type") == "pv_topology_review_queue":
        sources = [sid for sid, item in requests["sources"].items()
                   if (item["path"], item["sha256"]) == (identity["file"], identity["sha256"])]
        if len(sources) != 1:
            raise ValueError("The PDF does not match a unique original source in the review queue.")
        requests = requests["pdf_crop_batches"].get(sources[0], [])
    out_dir.mkdir(parents=True, exist_ok=True)
    with pymupdf.open(source) as document, TemporaryDirectory(dir=out_dir) as directory:
        staging = Path(directory)
        crops = []
        for number, spec in enumerate(requests, 1):
            page, bbox = spec["page"], spec.get("bbox")
            if bbox is None and type(page) is int and 1 <= page <= len(document):
                bbox = list(document[page - 1].rect)
            name = f"crop-{number:03d}.png"
            output = out_dir / name
            if output.exists():
                raise FileExistsError(f"Crop output already exists: {output}")
            crop = render_pdf_crop(document, identity, page, bbox, spec.get("scale", 4), staging / name)
            crop["image"] = str(output)
            if "topology_issue_indices" in spec:
                crop["topology_issue_indices"] = spec["topology_issue_indices"]
            crops.append(crop)
        with ExitStack() as rollback:
            for crop in crops:
                output = Path(crop["image"])
                output.hardlink_to(staging / output.name)
                rollback.callback(output.unlink)
            rollback.pop_all()
    return {"crops": crops}


def render_preview(source, output, max_side):
    import pymupdf

    if source.suffix.lower() != ".svg" or max_side <= 0:
        raise ValueError("Preview requires an SVG and a positive maximum image side.")
    with pymupdf.open(source) as document:
        page = document[0]
        scale = max_side / max(page.rect.width, page.rect.height)
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
    with output.open("xb") as stream:
        stream.write(pixmap.tobytes("png"))
    return {"source_svg": str(source), "image": str(output), "size_px": [pixmap.width, pixmap.height]}


def pdf_access(source, records):
    import pymupdf

    identity = source_info(source.resolve())
    fields = ("label_text", "inverter_id", "mppt", "terminal", "count")
    if not isinstance(records, list) or not records:
        raise ValueError("Provide a nonempty array of source-reviewed rows")
    rows, seen = [], set()
    with pymupdf.open(source) as document:
        for number, record in enumerate(records, 1):
            page = record["page"]
            row_box = pdf_rect(document, page, record["bbox"])
            block_box = pdf_rect(document, page, record["block_bbox"])
            if not block_box.contains(row_box):
                raise ValueError(f"Row {number}: table block must contain the row box")
            key = page, tuple(row_box)
            if key in seen:
                raise ValueError(f"Row {number}: duplicate source row; record competing claims on one unresolved row")
            seen.add(key)
            if record.get("status") == "empty" and not record.get("label_text"):
                continue
            expected = {field for field in fields if record.get(field) is not None}
            cells = record["cells"]
            if "label_text" not in expected or expected != cells.keys():
                raise ValueError(f"Row {number}: transcribe the raw label and locate every transcribed field")
            page_ref = {**identity, "page": page, "coordinate_frame": "pdf_display_pt"}
            field_refs = {}
            for field, bbox in cells.items():
                cell = pdf_rect(document, page, bbox)
                if not block_box.contains(cell) or not cell.intersects(row_box):
                    raise ValueError(f"Row {number}: {field} cell must meet the row inside its table block")
                field_refs[field] = {**page_ref, "bbox": bbox}
            row = {field: value for field, value in record.items()
                   if field in (*fields, "string_id", "plan_ref", "association_basis", "status",
                                "description", "candidate_string_ids")}
            row.update(source_ref={**page_ref, "bbox": record["bbox"]},
                       access_block_ref={**page_ref, "bbox": record["block_bbox"]}, field_refs=field_refs)
            if "status" not in row and "string_id" not in row:
                row["status"] = "match_label"
            rows.append(row)
    verify_reviewed_access({"reviewed_access": rows})
    return {"reviewed_access": rows}


def cad_proposal(drawing, manifest, proposals, handle, output, *, highlight_members=True):
    from ezdxf import recover
    from PIL import Image, ImageDraw
    from shapely.geometry import box

    source = source_info(drawing.resolve())
    if source["sha256"] != manifest["source"]["sha256"]:
        raise ValueError("DXF does not match the proposal's extraction manifest")
    proposal = next((p for p in proposals["proposals"] if p["source_line_handle"] == handle), None)
    if proposal is None:
        raise ValueError(f"No proposal for CAD handle {handle}")
    doc, _ = recover.readfile(drawing)
    line = cad_entity(doc.entitydb[handle])
    coords = [p[:2] for p in line["vertices"]]
    members = set(proposal["ordered_module_ids"])
    polygons = {m["module_id"]: m["polygon"] for m in manifest["inventory"]["modules"]}
    label_handles = {h for entry in proposal["label_candidates"] for h in entry["source_ref"]["entity_handles"]}
    terminals = [cad_entity(doc.entitydb[h]) for h in proposal["terminal_handles"]]
    labels = [cad_entity(doc.entitydb[h]) for h in sorted(label_handles)]
    table_handles = {proposal["table_header_handle"], proposal["table_row"]["label_handle"]}
    table = [cad_entity(doc.entitydb[h]) for h in sorted(table_handles)]
    locations = [*coords, *(p for mid in members for p in polygons[mid]),
                 *(entity["anchor"][:2] for entity in [*labels, *terminals])]
    xs, ys = zip(*locations)
    xmin, ymin, xmax, ymax = min(xs), min(ys), max(xs), max(ys)
    pad = .06 * max(xmax - xmin, ymax - ymin)
    if pad <= 0:
        raise ValueError("Proposal has no drawing extent")
    extent = [xmin - pad, ymin - pad, xmax + pad, ymax + pad]
    width, height = extent[2] - extent[0], extent[3] - extent[1]
    scale = 1500 / max(width, height)
    image = Image.new("RGB", (max(1, round(width * scale)), max(1, round(height * scale))), "white")
    draw = ImageDraw.Draw(image)

    def pixel(point):
        return (point[0] - extent[0]) * scale, (extent[3] - point[1]) * scale

    for mid, polygon in polygons.items():
        x, y = zip(*polygon)
        if box(*extent).intersects(box(min(x), min(y), max(x), max(y))):
            highlighted = highlight_members and mid in members
            draw.polygon([pixel(p) for p in polygon], outline="#14788d" if highlighted else "#bdc7ce",
                         width=2 if highlighted else 1)
    draw.line([pixel(p) for p in coords], fill="#cc3029", width=3)
    for entity in [*labels, *terminals]:
        x, y = pixel(entity["anchor"])
        draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill="#332268")
        draw.text((x + 5, y + 4), f"{entity.get('text', entity.get('block', ''))} [{entity['handle']}]",
                  fill="#332268")
    with output.open("xb") as stream:
        image.save(stream, format="PNG")
    return {"source": source, "image": str(output), "bounds_xy": extent,
            "proposal": proposal, "cable": line, "labels": labels, "terminals": terminals, "table_text": table}


def module_polygon(module, module_id):
    """The area of one inventory module: its polygon, or the rectangle its bbox describes."""
    from shapely.geometry import Polygon

    polygon = module.get("polygon")
    if polygon is not None:
        return Polygon(polygon)
    bbox = module.get("bbox")
    if bbox is None:
        raise ValueError(f"{module_id}: the inventory entry keeps neither polygon nor bbox.")
    x0, y0, x1, y1 = bbox
    return Polygon([[x0, y0], [x1, y0], [x1, y1], [x0, y1]])

def path_passages(manifest, string_id, module_ids):
    from shapely.geometry import LineString

    from linework_chains import interior_passages

    route = next((r for r in manifest["routes"] if r["string_id"] == string_id), None)
    if route and "raster_trace" in route:
        return {"string_id": string_id, "route_ref": route_ref(route, manifest["source"]),
                "coordinate_frame": "pdf_display_pt", "raster_trace": route["raster_trace"]}
    if not route or not route.get("source_polyline_xy"):
        raise ValueError(f"{string_id}: no recorded source polyline")
    inventory = manifest["inventory"]
    if "modules" not in inventory:
        kind = inventory.get("type", "unknown")
        raise ValueError(f"{string_id}: a {kind} inventory keeps no per-module polygon; "
                         "read the path with an explicit inventory.")
    modules = {m["module_id"]: m for m in inventory["modules"]}
    line = LineString(route["source_polyline_xy"])
    result = []
    for mid in module_ids or route.get("ordered_module_ids", []):
        module = modules[mid]
        polygon = module_polygon(module, mid)
        crossings = interior_passages(line, line.intersection(polygon), polygon.centroid)
        result.append({"module_id": mid, "source_ref": module.get("source_ref"), "passages": [
            {"center_distance": distance, "start": start, "end": end, "length": end - start}
            for distance, start, end in crossings]})
    return {"string_id": string_id, "route_ref": route_ref(route, manifest["source"]),
            "coordinate_frame": manifest["source"]["coordinate_frame"], "modules": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="operation", required=True)
    crop = sub.add_parser("pdf-crop")
    crop.add_argument("source", type=Path)
    crop.add_argument("--page", type=int, required=True)
    crop.add_argument("--bbox", type=float, nargs=4, required=True)
    crop.add_argument("--scale", type=float, default=4)
    crop.add_argument("--out", type=Path, required=True)
    crops = sub.add_parser("pdf-crops", help="Render an original-page crop list or a publication review queue")
    crops.add_argument("source", type=Path)
    crops.add_argument("requests", type=Path)
    crops.add_argument("--out-dir", type=Path, required=True)
    grid = sub.add_parser("pdf-grid", help="Find candidate cells in reviewed ruled table blocks")
    grid.add_argument("source", type=Path)
    grid.add_argument("blocks", type=Path)
    grid.add_argument("--out-dir", type=Path, required=True)
    access = sub.add_parser("pdf-access")
    access.add_argument("source", type=Path)
    access.add_argument("rows", type=Path)
    access.add_argument("--grid", type=Path, help="Resolve block and row numbers to reviewed cell boxes")
    native = sub.add_parser("pdf-native-access", help="Read configured native tables without tracing any string paths")
    native.add_argument("source", type=Path)
    native.add_argument("calibration", type=Path)
    template = sub.add_parser("scope-template", help="Generate unanswered page or layout decisions from discovery")
    template.add_argument("discovery", type=Path)
    template.add_argument("--mode", choices=("pdf", "cad_polyline", "cad_segmented"))
    profile = sub.add_parser("assemble-profile", help="Validate and combine reviewed JSON fragments")
    profile.add_argument("discovery", type=Path)
    profile.add_argument("fragments", type=Path, nargs="+")
    profile.add_argument("--out", type=Path, required=True)
    probe = sub.add_parser("pdf-calibration", help="Review calibration counts and diagnostics without exporting string order")
    probe.add_argument("source", type=Path)
    probe.add_argument("calibration", type=Path)
    probe.add_argument("--glyph-atlas", type=Path, help="Save the candidate glyph atlas without extraction results")
    probe.add_argument("--overlay-dir", type=Path, help="Plot candidate outlines, wires and label boxes without string order")
    probe.add_argument("--locations", type=Path,
                       help="JSON list of original PDF boxes for local component centers, labels and wire locators")
    geometry = sub.add_parser("pdf-geometry", help="Measure outline and wire-strip candidates inside selected original boxes")
    geometry.add_argument("source", type=Path)
    geometry.add_argument("requests", type=Path)
    holdouts = sub.add_parser("pdf-holdout-refs", help="Resolve ordered clicks on original component outlines")
    holdouts.add_argument("source", type=Path)
    holdouts.add_argument("calibration", type=Path)
    holdouts.add_argument("scope", type=Path, nargs="?", help="Scope JSON, or omit when calibration is a task")
    audit = sub.add_parser("audit", help="Check the consistency of an existing result directory")
    audit.add_argument("result", type=Path)
    preview = sub.add_parser("preview-png", help="Render an existing SVG for a raster image viewer")
    preview.add_argument("source", type=Path)
    preview.add_argument("--out", type=Path, required=True)
    preview.add_argument("--max-side", type=int, default=2400)
    cad = sub.add_parser("cad-proposal")
    cad.add_argument("source", type=Path)
    cad.add_argument("manifest", type=Path)
    cad.add_argument("proposals", type=Path)
    cad.add_argument("handle")
    cad.add_argument("--out", type=Path, required=True)
    path = sub.add_parser("path")
    path.add_argument("manifest", type=Path)
    path.add_argument("string_id")
    path.add_argument("--module", action="append", default=[])
    args = parser.parse_args()
    try:
        if args.operation == "pdf-crop":
            result = pdf_crop(args.source, args.page, args.bbox, args.scale, args.out)
        elif args.operation == "pdf-crops":
            result = pdf_crops(args.source, read(args.requests), args.out_dir)
        elif args.operation == "pdf-grid":
            result = grid_candidates(args.source, read(args.blocks), args.out_dir, pdf_rect)
        elif args.operation == "pdf-access":
            rows = read(args.rows)
            if args.grid:
                rows = locate_grid_rows(args.source, read(args.grid), rows)
            result = pdf_access(args.source, rows)
        elif args.operation == "pdf-native-access":
            from extract_pdf_strings import read_access_tables
            from extract_topology import verify_table_sources

            calibration = review_calibration(args.source, args.calibration, tables_only=True)
            verify_table_sources({"mode": "pdf", "calibration": calibration}, args.calibration.resolve().parent)
            result = {"source": source_info(args.source.resolve()),
                      "tables": read_access_tables(args.source, calibration)}
        elif args.operation == "scope-template":
            result = scope_template(read(args.discovery), args.mode)
        elif args.operation == "assemble-profile":
            result = assemble_profile(read(args.discovery), [(path, read(path)) for path in args.fragments])
            if result["status"] == "profile_ready":
                args.out.parent.mkdir(parents=True, exist_ok=True)
                with args.out.open("x", encoding="utf-8") as stream:
                    json.dump(result.pop("profile"), stream, ensure_ascii=False, indent=2)
                result["profile"] = str(args.out)
        elif args.operation == "pdf-calibration":
            calibration = review_calibration(args.source, args.calibration)
            result = pdf_calibration_report(args.source, calibration, args.glyph_atlas,
                                            args.overlay_dir, read(args.locations) if args.locations else ())
        elif args.operation == "pdf-geometry":
            result = pdf_geometry_signatures(args.source, read(args.requests), pdf_rect)
        elif args.operation == "pdf-holdout-refs":
            calibration = review_calibration(args.source, args.calibration)
            scope = read(args.scope or args.calibration)
            if "extraction" in scope:
                holdouts = scope["holdouts"]
                resolved = pdf_holdout_refs(args.source, calibration, {"holdouts": holdouts["samples"]})
                result = {"holdouts": {**holdouts, "samples": resolved["holdouts"]}}
            elif "scope" in scope:
                result = {**scope, "scope": pdf_holdout_refs(args.source, calibration, scope["scope"])}
            else:
                result = pdf_holdout_refs(args.source, calibration, scope)
        elif args.operation == "audit":
            result = audit_delivery(args.result)
        elif args.operation == "preview-png":
            result = render_preview(args.source, args.out, args.max_side)
        elif args.operation == "cad-proposal":
            result = cad_proposal(args.source, read(args.manifest), read(args.proposals), args.handle, args.out)
        else:
            result = path_passages(read(args.manifest), args.string_id, args.module)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get("status") == "inconsistent" else 2 if result.get("status") == "review_scope" else 0


if __name__ == "__main__":
    sys.exit(main())
