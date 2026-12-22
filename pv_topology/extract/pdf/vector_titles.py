"""Recover bounded title evidence on PDF sheets made of paths rather than text."""

from typing import Any
from pathlib import Path
import re
from unicodedata import normalize

import pymupdf
from shapely import STRtree, points


TITLE_TERMS = {
    "access": ("接入", "MPPT", "端子", "直流侧"),
    "wiring": ("组串", "串接", "线路走向", "直流接线"),
    "auxiliary": ("支架平面布置图", "接地平面布置图", "防雷平面图", "桥架平面布置图"),
    "notes": ("系统总说明", "设计说明", "保护功能配置", "低电压穿越"),
    "drawing": ("安装大样", "安装大样图", "组件安装示意图", "支架安装图"),
    "system": ("并网箱变一次接线图", "并网柜一次接线图"),
}


def _read(page, bbox):
    try:
        data = pymupdf.get_tessdata()
    except (RuntimeError, FileNotFoundError):
        return ""
    if not (Path(data) / "chi_sim.traineddata").is_file():
        return ""
    # A thin single line can disappear in page segmentation at one resolution.
    for scale in (3, 3.5):
        zoom = min(scale, 2400 / bbox.width, 420 / bbox.height)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=bbox)
        pix.set_dpi(max(1, round(72 * zoom)), max(1, round(72 * zoom)))
        pdf = pix.pdfocr_tobytes(language="chi_sim", tessdata=data)
        with pymupdf.open("pdf", pdf) as result:
            text = re.sub(r"\s+", "", normalize("NFKC", result[0].get_text()))
        if text or zoom < scale:
            return text
    return ""


def _title_cell(paths, page):
    """Find the wide right-hand cell between rules inside a lower-right title block."""
    w, h = page.rect.br
    frames, horizontal, vertical = [], [], []
    for path in paths:
        if path["type"] != "s" or len(path["items"]) != 1:
            continue
        r = path["rect"] * page.rotation_matrix
        if r.x1 < 0.55 * w or r.y0 < 0.75 * h:
            continue
        if path["items"][0][0] in ("qu", "re"):
            if r.width > 3 * r.height and r.height >= 25 and r.x1 > 0.9 * w and r.y1 > 0.9 * h:
                frames.append(r)
        elif r.height < 0.1 and r.width >= 90:
            horizontal.append(r)
        elif r.width < 0.1 and r.height >= 25:
            vertical.append(r)
    for frame in sorted(frames, key=lambda r: -r.get_area()):
        rows = sorted(
            {
                r.y0
                for r in horizontal
                if r.x0 <= frame.x0 + 1 and r.x1 >= frame.x1 - 1 and frame.y0 + 1 < r.y0 < frame.y1 - 1
            }
        )
        cols = [
            r.x0
            for r in vertical
            if r.y0 <= frame.y0 + 1
            and r.y1 >= frame.y1 - 1
            and frame.x0 + 0.25 * frame.width < r.x0 < frame.x1 - 0.25 * frame.width
        ]
        if cols and len(rows) >= 2:
            top, bottom = max(zip(rows, rows[1:]), key=lambda pair: pair[1] - pair[0])
            margin = (bottom - top) * 0.1
            cell = pymupdf.Rect(max(cols), top, frame.x1, bottom)
            if cell.height >= 10 and cell.width > 2 * cell.height and cell in page.rect:
                return cell + (margin, margin, -margin, -margin)


def _frame_only(paths, page):
    w, h = page.rect.br
    edges: set[Any] = set()
    for path in paths:
        r = path["rect"] * page.rotation_matrix
        if len(path["items"]) == 1 and path["type"] == "s" and r.width >= 0.9 * w and r.height >= 0.9 * h:
            item = path["items"][0]
            if item[0] == "qu":
                rect = path["rect"]
                corners = {(x, y) for x in (rect.x0, rect.x1) for y in (rect.y0, rect.y1)}
                if {tuple(point) for point in item[1]} != corners:
                    return False
            elif item[0] != "re":
                return False
            edges.update("LTRB")
        elif r.height <= 1 and (r.y1 < 0.05 * h or r.y0 > 0.95 * h):
            if r.width >= 0.9 * w:
                edges.add("T" if r.y1 < 0.05 * h else "B")
        elif r.width <= 1 and (r.x1 < 0.05 * w or r.x0 > 0.95 * w):
            if r.height >= 0.9 * h:
                edges.add("L" if r.x1 < 0.05 * w else "R")
        else:
            return False
    return len(edges) == 4


def title_evidence(page, paths, record, template):
    w, h = page.rect.br
    if not record["has_raster"] and _frame_only(paths, page):
        return {"kind": "empty_frame", "bbox_pt": list(page.rect)}
    cell = _title_cell(paths, page)
    if cell:
        text = _read(page, cell)
        if not text:
            return None
        # Never use OCR for building identifiers, quantities or electrical labels.
        for kind, terms in TITLE_TERMS.items():
            for term in terms:
                matched = term in text if kind in ("wiring", "access") else text.endswith(term)
                if matched:
                    return {"kind": kind, "bbox_pt": list(cell), "text": term}
        return None
    if record["has_raster"] or (template and template["count"] >= 8):
        return None
    if not record["stroke_paths"] and paths and all(p["type"] in ("f", "fs") for p in paths):
        cell = pymupdf.Rect(0.25 * w, 0.25 * h, 0.75 * w, 0.75 * h)
        text = _read(page, cell)
        if text in ("竣工图", "施工图"):
            return {"kind": "notes", "bbox_pt": list(cell), "text": text}
    if record["stroke_paths"] >= 20:
        matrix = page.rotation_matrix
        rows = set()
        for path in paths:
            if path["type"] != "s":
                continue
            for item in path["items"]:
                if item[0] == "l":
                    a, b = item[1] * matrix, item[2] * matrix
                    if abs(a.y - b.y) < 0.3 and abs(a.x - b.x) > 0.25 * w:
                        rows.add(round(a.y))
        if len(rows) >= 10:
            cell = pymupdf.Rect(0.3 * w, 0.03 * h, 0.97 * w, 0.16 * h)
            if "图纸目录" in _read(page, cell):
                return {"kind": "notes", "bbox_pt": list(cell), "text": "图纸目录"}


def array_geometry(paths, signature):
    """Compare complete module centres up to translation, retaining drawing scale."""
    short, long = sorted(signature["size_pt"])
    centers = []
    for path in paths:
        if path["type"] != "s" or len(path["items"]) != 1 or path["items"][0][0] not in ("re", "qu"):
            continue
        r = path["rect"]
        a, b = sorted((r.width, r.height))
        if abs(a - short) <= 0.2 and abs(b - long) <= 0.2:
            centers.append(((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2))
    if len(centers) >= 8:
        left = min(p[0] for p in centers)
        top = min(p[1] for p in centers)
        return short, long, points([(x - left, y - top) for x, y in centers])


def match_auxiliary_arrays(pages, arrays):
    wiring = [
        p["page"]
        for p in pages
        if p.get("wiring_primary") and p["page"] in arrays and p.get("vector_title", {}).get("kind") == "wiring"
    ]
    for page in pages:
        title = page.get("vector_title")
        if not title or title["kind"] != "auxiliary" or page["page"] not in arrays or page["wiring_candidate"]:
            continue
        short, long, centers = arrays[page["page"]]
        tree = STRtree(centers)
        for other in wiring:
            a, b, targets = arrays[other]
            if len(centers) != len(targets) or abs(a - short) > 0.2 or abs(b - long) > 0.2:
                continue
            left, right = tree.query(targets, predicate="dwithin", distance=0.05 * short)
            if len(left) == len(set(left)) == len(set(right)) == len(centers):
                title.update(matched_wiring_page=other, matched_modules=len(centers))
                page.pop("wiring_review", None)
                break
