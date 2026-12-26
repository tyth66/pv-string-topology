#!/usr/bin/env python3
"""Inspect one PDF or DXF and export coordinates without classifying PV entities."""
import argparse
from collections import Counter
from ctypes import c_float
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import sys
from unicodedata import normalize


CAD_TYPES = ("LINE", "LWPOLYLINE", "POLYLINE", "ARC", "CIRCLE", "TEXT", "MTEXT", "INSERT")


_EVIDENCE_PATH: ContextVar[tuple[str, str] | None] = ContextVar("evidence_path", default=None)


@contextmanager
def recorded_drawing(local, recorded):
    """Read local bytes while keeping the original locator in reproduced evidence."""
    token = _EVIDENCE_PATH.set((str(local), recorded))
    try:
        yield
    finally:
        _EVIDENCE_PATH.reset(token)


def evidence_path(path):
    binding = _EVIDENCE_PATH.get()
    return binding[1] if binding and binding[0] == str(path) else str(path)


def _file_identity(stat):
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


@lru_cache(maxsize=32)
def _source_info_cached(resolved, identity, display):
    digest = hashlib.sha256()
    with open(resolved, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return {"file": display, "sha256": digest.hexdigest()}


def source_info(path):
    path = Path(path)
    stat = path.stat()
    return dict(_source_info_cached(str(path.resolve()), _file_identity(stat), evidence_path(path)))


def pdf_page(page, detailed, *, drawings=None, readonly=False):
    rotation = page.rotation_matrix
    words = page.get_text("words")
    paths = page.get_cdrawings() if drawings is None else drawings
    result = {
        "page": page.number + 1,
        "display_bbox_pt": list(page.rect),
        "rotation_degrees": page.rotation,
        "unrotated_to_display": list(rotation),
        "word_count": len(words),
        "image_resource_count": len(page.get_images()),
        "path_counts": dict(Counter(path["type"] for path in paths)),
    }
    if not detailed:
        return result

    import pymupdf

    identity = rotation == pymupdf.Identity

    a, b, c, d, e, f = rotation

    def display_point(point):
        if identity:
            return list(point)
        # Native PDF coordinates are single precision. Each orthogonal matrix
        # row selects one coordinate and adds a translation, rounded by MuPDF.
        x, y = point
        return [c_float(a*x + c*y + e).value, c_float(b*x + d*y + f).value]

    def display_rect(rect):
        return list(rect) if identity else list(pymupdf.Rect(rect).transform(rotation))

    def display_item(item):
        op = item[0]
        if op == "l":
            return [op, display_point(item[1]), display_point(item[2])]
        if op == "c":
            return [op, *(display_point(point) for point in item[1:])]
        if op == "qu":
            quad = pymupdf.Quad(item[1])
            return [op, *(display_point(point) for point in (quad.ul, quad.ur, quad.lr, quad.ll))]
        if op == "re":
            return [op, list(pymupdf.Rect(item[1]).normalize() * rotation), item[2]]
        raise ValueError(f"Page {page.number + 1}: unsupported PDF path operation {op!r}")

    def display_items(items):
        # Dense vector text can have millions of segments already in display coordinates.
        # Only internal readers may borrow native tuples. Rectangles and quads need conversion.
        if readonly and identity and all(item[0] in ("l", "c") and isinstance(item[1], tuple) for item in items):
            return items
        return [display_item(item) for item in items]

    result["words"] = [
        {"text": word[4], "bbox_pt": display_rect(word[:4]), "line": list(word[5:7])}
        for word in words
    ]
    result["paths"] = [
        {
            "seqno": path["seqno"],
            **({"layer": path["layer"]} if path.get("layer") else {}),
            "type": path["type"],
            "bbox_pt": display_rect(path["rect"]),
            "stroke": path.get("color"),
            "fill": path.get("fill"),
            "width_pt": path.get("width"),
            "dashes": path.get("dashes"),
            "close_path": path.get("closePath"),
            "items": display_items(path["items"]),
        }
        for path in paths
    ]
    return result


@lru_cache(maxsize=2)
def _pdf_page_cached(resolved, identity, number, detailed):
    import pymupdf

    with pymupdf.open(resolved) as document:
        return pdf_page(document[number - 1], detailed)


def _load_pdf_page_readonly(path, number, detailed=True):
    """Return the shared cached page record; callers must treat it as read-only."""
    path = Path(path)
    stat = path.stat()
    return _pdf_page_cached(str(path.resolve()), _file_identity(stat), int(number), bool(detailed))


def load_pdf_page(path, number, detailed=True):
    """Return a cached detailed PDF page record, isolated from caller mutation."""
    return deepcopy(_load_pdf_page_readonly(path, number, detailed))


@lru_cache(maxsize=8)
def _raster_table_slot(resolved, identity, page):
    # Only successful, unscoped reads populate the slot. Failed OCR remains retryable.
    return {}


def load_raster_table(path, page):
    """Share one original-page OCR across discovery, calibration and extraction."""
    from .access.raster_table import raster_access

    path = Path(path).resolve()
    slot = _raster_table_slot(path, _file_identity(path.stat()), page)
    if not slot:
        table = raster_access(path, page)
        if not table or table["unresolved"]:
            return table
        slot.update(table)
    return deepcopy(slot)


@lru_cache(maxsize=3)
def _dxf_document_cached(resolved, identity):
    from ezdxf import recover

    return recover.readfile(resolved)


def load_dxf_document(path):
    """Return a cached read-only DXF document and audit for the current file version."""
    path = Path(path)
    stat = path.stat()
    return _dxf_document_cached(str(path.resolve()), _file_identity(stat))


def clear_dxf_document_cache():
    """Drop cached DXF documents without clearing unrelated source caches."""
    _dxf_document_cached.cache_clear()


def clear_source_caches():
    """Drop drawing-derived caches when a task no longer uses the source files."""
    _source_info_cached.cache_clear()
    _pdf_page_cached.cache_clear()
    _raster_table_slot.cache_clear()
    clear_dxf_document_cache()


def inspect_pdf(path, page_number):
    import pymupdf

    with pymupdf.open(path) as doc:
        if page_number is not None and not 1 <= page_number <= len(doc):
            raise ValueError(f"--page must be in 1..{len(doc)}")
        pages = doc if page_number is None else [doc[page_number - 1]]
        return {
            "coordinate_frame": "pdf_display_pt",
            "page_count": len(doc),
            "pages": [pdf_page(page, page_number is not None) for page in pages],
        }


def cad_entity(entity):
    dxf = entity.dxf
    kind = entity.dxftype()
    result = {"type": kind, "handle": dxf.handle, "layer": dxf.layer,
              "aci_color": dxf.color, "true_color": dxf.get("true_color"), "linetype": dxf.linetype}
    if kind == "LINE":
        result.update(start=list(dxf.start), end=list(dxf.end))
    elif kind == "LWPOLYLINE":
        result.update(vertices=[list(point) for point in entity.vertices_in_wcs()],
                      bulges=[float(row[0]) for row in entity.get_points("b")],
                      closed=entity.closed, extrusion=list(dxf.extrusion))
    elif kind == "POLYLINE":
        result.update(vertices=[list(point) for point in entity.points_in_wcs()],
                      bulges=[vertex.dxf.bulge for vertex in entity.vertices],
                      closed=entity.is_closed, flags=dxf.flags, extrusion=list(dxf.extrusion))
    elif kind in ("CIRCLE", "ARC"):
        result.update(center=list(entity.ocs().to_wcs(dxf.center)), radius=dxf.radius,
                      extrusion=list(dxf.extrusion))
        if kind == "ARC":
            result.update(start=list(entity.start_point), end=list(entity.end_point))
    elif kind == "TEXT":
        align, first, second = entity.get_placement()
        ocs = entity.ocs()
        result.update(text=entity.plain_text(), anchor=list(ocs.to_wcs(first)),
                      alignment=align.name, alignment_end=list(ocs.to_wcs(second)) if second is not None else None,
                      rotation_degrees=dxf.rotation, height=dxf.height, extrusion=list(dxf.extrusion))
    elif kind == "MTEXT":
        result.update(text=entity.plain_text(), anchor=list(dxf.insert),
                      direction=list(entity.get_text_direction()),
                      attachment_point=dxf.attachment_point, height=dxf.char_height)
    elif kind == "INSERT":
        result.update(block=dxf.name, anchor=list(entity.ocs().to_wcs(dxf.insert)),
                      matrix44=[list(row) for row in entity.matrix44().rows()],
                      row_count=dxf.row_count, column_count=dxf.column_count,
                      row_spacing=dxf.row_spacing, column_spacing=dxf.column_spacing,
                      attributes=[{"handle": a.dxf.handle, "tag": a.dxf.tag, "text": a.plain_text()}
                                  for a in entity.attribs])
    return result


def inspect_dxf(path, layout_name, layers, types, text_pattern=None):
    doc, audit = load_dxf_document(path)
    result = {
        "coordinate_frame": "cad_wcs",
        "dxf_version": doc.dxfversion,
        "insunits_code": doc.units,
        "audit_errors": [item.message for item in audit.errors],
        "audit_fix_count": len(audit.fixes),
        "layouts": [],
    }
    if layout_name is not None:
        result["entity_export"] = {"layout": layout_name, "layers": layers, "types": types}
        if text_pattern is not None:
            result["entity_export"]["text_pattern"] = text_pattern.pattern
    layouts = doc.layouts if layout_name is None else [doc.layout(layout_name)]
    for layout in layouts:
        layout_info = {"layout": layout.name, "layer_type_counts": {}}
        if layout_name is not None:
            layout_info["entities"] = []
        layer_counts = layout_info["layer_type_counts"]
        for entity in layout:
            layer = entity.dxf.layer
            kind = entity.dxftype()
            layer_counts.setdefault(layer, Counter())[kind] += 1
            if layout_name is None or kind not in types or (layers and layer not in layers):
                continue
            if text_pattern is not None and (
                kind not in ("TEXT", "MTEXT") or not text_pattern.search(normalize("NFKC", entity.plain_text()))
            ):
                continue
            layout_info["entities"].append(cad_entity(entity))
        unknown_layers = set(layers) - layer_counts.keys()
        if unknown_layers:
            raise ValueError(f"No entities in layout {layout.name!r} for layers {sorted(unknown_layers)}")
        result["layouts"].append(layout_info)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("drawing", type=Path)
    parser.add_argument("--page", type=int, help="Export one PDF page, numbered from 1")
    parser.add_argument("--layout", help="Export entities from one DXF layout")
    parser.add_argument("--layer", action="append", default=[], help="Filter DXF export by layer")
    parser.add_argument("--type", action="append", choices=CAD_TYPES, help="Filter DXF export by type")
    parser.add_argument("--text-pattern", help="Search normalized native DXF TEXT/MTEXT with a regular expression")
    args = parser.parse_args()
    extension = args.drawing.suffix.lower()
    if extension == ".dwg":
        parser.error("Convert DWG to a separate DXF with LibreDWG or another local reader.")
    if extension == ".pdf":
        if args.layout is not None or args.layer or args.type or args.text_pattern is not None:
            parser.error("--layout, --layer, --type and --text-pattern require a DXF")
    elif extension == ".dxf":
        if args.page is not None or ((args.layer or args.type or args.text_pattern is not None) and args.layout is None):
            parser.error("DXF uses --layout for entity export. --layer, --type and --text-pattern require --layout.")
    else:
        parser.error("Expected a PDF or DXF source")

    try:
        pattern = re.compile(args.text_pattern) if args.text_pattern is not None else None
        identity = source_info(args.drawing)
        if extension == ".pdf":
            report = inspect_pdf(args.drawing, args.page)
        else:
            report = inspect_dxf(args.drawing, args.layout, args.layer, args.type or CAD_TYPES, pattern)
    except ModuleNotFoundError as exc:
        if exc.name not in {"ezdxf", "pymupdf"}:
            raise
        parser.exit(1, f"inspect_source: {exc.name} is required for this file type.\n")
    except (OSError, ValueError, KeyError, re.error) as exc:
        parser.exit(1, f"inspect_source: {exc}\n")
    json.dump({"source": identity, **report}, sys.stdout, ensure_ascii=False, allow_nan=False)
    print()


if __name__ == "__main__":
    main()
