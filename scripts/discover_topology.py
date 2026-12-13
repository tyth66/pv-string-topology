"""Collect source evidence for selecting drawing views and calibrating extractors."""

from collections import Counter, defaultdict
import hashlib
from math import dist
import re
from statistics import median
from unicodedata import normalize

from inspect_source import cad_entity


PV_LABEL = re.compile(r"\d{2}PV\d+", re.IGNORECASE)
NUMBERED_LABEL = re.compile(r"[A-Z]+\d+-\d+(?:-(?:MPPT|MTTP)\d+-\d+)?", re.IGNORECASE)
PDF_HEADINGS = ("逆变器接入", "逆变器编号", "MPPT编号", "MPPT端子编号", "组串编号", "组串块数")
PDF_TOPOLOGY_TITLES = ("组串平面布置图", "组串平面图", "组串接线图", "直流组串图", "组件串接示意图")
PDF_ACCESS_TITLES = ("光伏发电侧电气连接图", "直流侧系统图", "组串接入表")
PDF_MPPT_PORT = re.compile(r"(?<![A-Z0-9])MPPT\s*[0-9IL]+(?![A-Z0-9])", re.IGNORECASE)
STRING_LABEL = re.compile(r"[A-Za-z0-9]+-[0-9]+|[Ss]\d+\(\d+\)")
SYSTEM_TOKENS = ("逆变器", "汇流", "直流", "交流", "变压器", "母线", "MPPT", "MTTP",
                 "组串", "配电", "开关", "箱变", "电缆", "接地", "系统图", "电气连接")
LARGE_RASTER_FRACTION = .45


def pdf_candidates(source, out):
    import pymupdf
    from PIL import Image, ImageDraw
    from shapely.geometry import box
    from shapely.ops import unary_union
    from extract_pdf_linework import ribbon_axes

    pages = []
    with pymupdf.open(source) as doc:
        columns = min(4, len(doc))
        sheet = Image.new("RGB", (columns * 300, ((len(doc) + columns - 1) // columns) * 228), "#f0f0f0")
        labels = ImageDraw.Draw(sheet)
        for page in doc:
            number = page.number + 1
            words = page.get_text("words")
            normalized = normalize("NFKC", " ".join(word[4] for word in words))
            compact_text = re.sub(r"\s+", "", normalized)
            headings = [token for token in PDF_HEADINGS if token in compact_text]
            titles = [token for token in PDF_TOPOLOGY_TITLES if token in compact_text]
            access_titles = [token for token in PDF_ACCESS_TITLES if token in compact_text]
            signatures, examples, fills, fill_examples = Counter(), {}, Counter(), {}
            stroke_counts = Counter()
            bbox_sides, strip_widths = defaultdict(list), defaultdict(list)
            strokes = multisegment = 0
            min_span = max(8, min(page.rect.width, page.rect.height) * .018)
            for path in page.get_drawings():
                items = path["items"]
                if path["type"] == "s":
                    if len(items) == 1 and items[0][0] in ("qu", "re"):
                        rect = path["rect"] * page.rotation_matrix
                        if items[0][0] == "qu":
                            quad = items[0][1]
                            dimensions = (round(dist(quad.ul, quad.ur), 1), round(dist(quad.ul, quad.ll), 1))
                        else:
                            dimensions = (round(rect.width, 1), round(rect.height, 1))
                        key = dimensions, path.get("color")
                        signatures[key] += 1
                        examples.setdefault(key, {"seqno": path["seqno"], "bbox_pt": list(rect)})
                    elif any(item[0] == "l" for item in items):
                        strokes += 1
                        stroke_counts[path.get("color"), path.get("width")] += 1
                elif max(path["rect"].width, path["rect"].height) >= min_span and all(item[0] == "l" for item in items):
                    if path["type"] == "f" and len(items) == 3:
                        key = "filled-triangles", path["fill"]
                    elif path["type"] == "fs" and path.get("width") == 0 and len(items) >= 6 and len(items) % 6 == 0:
                        axes = ribbon_axes(items)
                        if not axes:
                            continue
                        key = "filled-stroked-ribbons", path["fill"]
                        multisegment += len(items) > 6
                        strip_widths[key].extend(width for _, width in axes)
                    else:
                        continue
                    fills[key] += 1
                    fill_examples.setdefault(key, {"seqno": path["seqno"], "bbox_pt": list(path["rect"] * page.rotation_matrix)})
                    bbox_sides[key].append(min(path["rect"].width, path["rect"].height))
            outline = [{"size_pt": size, "stroke": stroke, "count": count, "sample": examples[(size, stroke)]}
                       for (size, stroke), count in signatures.most_common(5)]
            images = page.get_image_info()
            page_area = page.rect.get_area()
            image_boxes = [(pymupdf.Rect(image["bbox"]) * page.rotation_matrix) & page.rect for image in images]
            raster_fraction = max((rect.get_area() / page_area for rect in image_boxes), default=0)
            raster_coverage = unary_union([box(*rect) for rect in image_boxes if not rect.is_empty]).area / page_area
            scale = min(286 / page.rect.width, 201 / page.rect.height)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB)
            pages.append({"page": number, "bounds_pt": list(page.rect), "rotation": page.rotation, "word_count": len(words),
                          "has_raster": bool(images), "largest_image_fraction": round(raster_fraction, 3),
                          "raster_coverage_fraction": round(raster_coverage, 3),
                          "topology_title_hints": titles, "access_title_hints": access_titles,
                          "access_headings": headings, "mppt_port_mentions": len(PDF_MPPT_PORT.findall(normalized)),
                          "string_label_count": sum(1 for word in words if STRING_LABEL.search(word[4])),
                          "system_tokens": sum(compact_text.count(token) for token in SYSTEM_TOKENS),
                          "visual_hash": hashlib.blake2b(pix.samples, digest_size=16).hexdigest(),
                          "outline_signatures": outline, "stroke_paths": strokes,
                          "multisegment_ribbon_candidates": multisegment,
                          "linework_signatures": [{"encoding": mode, "fill": fill, "count": count,
                                                   "bbox_short_side_range_pt": [round(min(bbox_sides[(mode, fill)]), 3),
                                                                                round(max(bbox_sides[(mode, fill)]), 3)],
                                                   **({"strip_width_median_pt": round(median(strip_widths[(mode, fill)]), 3)}
                                                      if (mode, fill) in strip_widths else {}),
                                                   "sample": fill_examples[(mode, fill)]}
                                                  for (mode, fill), count in fills.most_common(8)]
                                                 + [{"encoding": "stroked-polylines", "stroke": color,
                                                     "width_pt": width, "count": count}
                                                    for (color, width), count in stroke_counts.most_common(8)]})
            x, y = (number - 1) % columns * 300, (number - 1) // columns * 228
            sheet.paste(Image.frombytes("RGB", (pix.width, pix.height), pix.samples),
                        (x + (300 - pix.width) // 2, y + 4))
            labels.text((x + 10, y + 209), str(number), fill="#222")
        sheet.save(out / "pages.png")
        review_sheets = ["pages.png"]
        if len(pages) > 16:
            review_sheets = []
            rows = (len(pages) + columns - 1) // columns
            for row in range(0, rows, 4):
                end = min(row + 4, rows)
                first, last = row * columns + 1, min(end * columns, len(pages))
                name = f"pages-{first:03d}-{last:03d}.png"
                sheet.crop((0, row * 228, sheet.width, end * 228)).save(out / name)
                review_sheets.append(name)

    # Independent native hints keep image and outlined-text pages visible for review.
    def strength(page):
        repeated = page["outline_signatures"][0]["count"] if page["outline_signatures"] else 0
        axes = sum(item["count"] for item in page["linework_signatures"])
        return (bool(page["topology_title_hints"] and (axes or repeated >= 8)),
                bool(repeated >= 8 and (axes or page["stroke_paths"])),
                bool(axes and page["raster_coverage_fraction"] < LARGE_RASTER_FRACTION),
                page["multisegment_ribbon_candidates"], axes, repeated)

    topology = [page["page"] for page in sorted(pages, key=strength, reverse=True)
                if page["topology_title_hints"] or any(strength(page))]
    return {"mode": "pdf", "coordinate_frame": "pdf_display_pt", "pages": pages,
            "topology_page_candidates": topology,
            "topology_geometry_page_candidates": [p["page"] for p in pages if strength(p)[1]],
            "topology_title_page_candidates": [p["page"] for p in pages if p["topology_title_hints"]],
            "access_page_candidates": [p["page"] for p in pages
                                       if p["access_headings"] or p["access_title_hints"] or p["mppt_port_mentions"] >= 2],
            "visual_review_pages": [p["page"] for p in pages
                                    if not p["word_count"] or p["raster_coverage_fraction"] >= LARGE_RASTER_FRACTION],
            "contact_sheet": "pages.png", "page_review_sheets": review_sheets}


def cad_candidates(drawing, pattern=None):
    from ezdxf import recover

    from extract_dxf_strings import LABEL
    from read_dxf_access_tables import COUNT, HEADER, MPPT

    doc, audit = recover.readfile(drawing)
    layouts = []
    for layout in doc.layouts:
        text_candidates = {}
        modules, wires, blocks, grid = Counter(), Counter(), Counter(), Counter()
        block_samples = defaultdict(list)
        occurrences = defaultdict(list)
        system_tokens = 0
        signature = []
        for entity in layout:
            kind, layer, handle = entity.dxftype(), entity.dxf.layer, entity.dxf.handle
            if kind in ("TEXT", "MTEXT"):
                raw = normalize("NFKC", entity.plain_text()).strip()
                system_tokens += sum(raw.count(token) for token in SYSTEM_TOKENS)
                signature.append(("text", layer, raw))
                roles = []
                if HEADER.fullmatch(raw):
                    roles.append("access_header")
                if COUNT.fullmatch(raw):
                    roles.append("count")
                if MPPT.fullmatch(raw):
                    roles.append("mppt")
                if LABEL.fullmatch(raw) or PV_LABEL.fullmatch(raw) or NUMBERED_LABEL.fullmatch(raw):
                    roles.append("string_label")
                if pattern and pattern.search(raw):
                    roles.append("custom_label")
                if not roles:
                    continue
                source = cad_entity(entity)
                hit = {"text": source["text"], "handle": handle, "anchor_xy": source["anchor"][:2]}
                for role in roles:
                    entry = text_candidates.setdefault((role, layer), {"count": 0, "samples": []})
                    entry["count"] += 1
                    if len(entry["samples"]) < 6:
                        entry["samples"].append(hit)
                if "string_label" in roles or "custom_label" in roles:
                    occurrences[raw].append({"layer": layer, **hit})
            elif kind == "INSERT":
                blocks[layer, entity.dxf.name] += 1
                insertion = entity.dxf.insert
                signature.append(("insert", layer, entity.dxf.name, round(insertion.x, 3), round(insertion.y, 3)))
                if len(block_samples[layer, entity.dxf.name]) < 4:
                    block_samples[layer, entity.dxf.name].append(cad_entity(entity)["anchor"][:2])
            elif kind in ("LINE", "LWPOLYLINE"):
                if kind == "LINE":
                    a, b = entity.dxf.start, entity.dxf.end
                    signature.append(("line", layer, round(a.x, 3), round(a.y, 3), round(b.x, 3), round(b.y, 3)))
                    if (a.x == b.x) != (a.y == b.y):
                        grid[layer] += 1
                else:
                    points = [tuple(v)[:2] for v in entity.vertices_in_wcs()]
                    signature.append(("poly", layer, tuple((round(v[0], 3), round(v[1], 3)) for v in points)))
                    closes = len(points) > 2 and dist(points[0], points[-1]) < 1e-7
                    if entity.closed or closes:
                        if closes:
                            points.pop()
                        if len(points) == 4:
                            sides = sorted(dist(a, b) for a, b in zip(points, points[1:] + points[:1]))
                            modules[layer, round(sides[0], 1), round(sides[-1], 1)] += 1
                        continue
                wires[layer, kind, entity.dxf.color] += 1

        def ranked(counter, fields):
            return [dict(zip(fields, key), count=count) for key, count in counter.most_common(20)]

        # Text extents are locators, with the full vertices and terminals needed for crop selection.
        repeats = [{"text": token, "matches": hits[:8], "count": len(hits)}
                   for token, hits in occurrences.items() if len(hits) > 1]
        samples = sorted(occurrences.values(), key=lambda hits: (len(hits) != 1, LABEL.fullmatch(
            normalize("NFKC", hits[0]["text"]).strip()) is None))
        layouts.append({
            "layout": layout.name,
            "string_label_count": sum(entry["count"] for (role, _), entry in text_candidates.items()
                                       if role == "string_label"),
            "system_tokens": system_tokens,
            "visual_hash": hashlib.blake2b(repr(sorted(signature, key=repr)).encode("utf-8"),
                                           digest_size=16).hexdigest(),
            "text_candidates": [{"role": role, "layer": layer, **entry}
                                for (role, layer), entry in sorted(text_candidates.items())],
            "sample_string_candidates": [{"occurrence_count": len(hits), **hits[0]} for hits in samples[:8]],
            "repeated_string_examples": repeats[:8],
            "string_anchors": [hit for hits in occurrences.values() for hit in hits],
            "outline_candidates": ranked(modules, ("layer", "short", "long")),
            "insert_candidates": [{**entry, "samples": block_samples[entry["layer"], entry["block"]]}
                                  for entry in ranked(blocks, ("layer", "block"))],
            "wire_candidates": ranked(wires, ("layer", "entity_type", "aci")),
            "grid_candidates": [{"layer": layer, "axis_aligned_line_count": count} for layer, count in grid.most_common(20)],
        })
    return {"mode": "cad", "coordinate_frame": "cad_wcs", "insunits_code": doc.units,
            "audit_errors": [item.message for item in audit.errors], "audit_fix_count": len(audit.fixes),
            "layouts": layouts}
