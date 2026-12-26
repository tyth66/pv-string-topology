"""Collect source evidence for selecting drawing views and calibrating extractors."""
from typing import Any

from collections import Counter, defaultdict
import hashlib
from math import dist
import re
from statistics import median
from unicodedata import normalize

from pv_topology.contracts.geometry import bbox_iou
from pv_topology.extract.sources import cad_entity
from pv_topology.extract.semantics import ACCESS_TITLE_ALIASES
from pv_topology.extract.semantics import DEFAULT_PROFILE
from pv_topology.extract.semantics import cad_access_header
from pv_topology.extract.semantics import cad_count
from pv_topology.extract.semantics import cad_mppt
from pv_topology.extract.semantics import compact_text as normalize_key
from pv_topology.extract.semantics import header_field
from pv_topology.extract.semantics import HEADER_ALIASES
from pv_topology.extract.semantics import REFERENCE_TITLE_ALIASES
from pv_topology.extract.semantics import SYSTEM_TERMS
from pv_topology.extract.semantics import WIRING_TITLE_ALIASES
from pv_topology.extract.semantics import is_string_label
from pv_topology.extract.semantics import resolve_profile
from pv_topology.extract.semantics import semantic_hits


PV_LABEL = re.compile(r"\d{2}PV\d+", re.IGNORECASE)
NUMBERED_LABEL = re.compile(r"(?:\d+#?)?[A-Z]+\d+-\d+(?:-(?:MPPT|MTTP)\d+-\d+)?", re.IGNORECASE)
PDF_HEADINGS = tuple(dict.fromkeys(token for aliases in HEADER_ALIASES.values() for token in aliases))
WIRING_TITLES = WIRING_TITLE_ALIASES
REFERENCE_TITLES = REFERENCE_TITLE_ALIASES
PDF_ACCESS_TITLES = ACCESS_TITLE_ALIASES
PDF_MPPT_PORT = re.compile(r"(?<![A-Z0-9])MPPT\s*[0-9IL]+(?![A-Z0-9])", re.IGNORECASE)
STRING_LABEL = re.compile(
    r"(?<![A-Za-z0-9-])(?:[A-Za-z]\d{0,3}-\d{1,3}(?:\(\d+\))?"
    r"|(?:PV|INV|MPPT|MTTP|STR)\d{0,3}-\d{1,3}(?:\(\d+\))?"
    r"|\d{1,2}PV\d{1,4}|[Ss]\d+\(\d+\))(?![A-Za-z0-9-])", re.IGNORECASE)
SYSTEM_TOKENS = SYSTEM_TERMS
LARGE_RASTER_FRACTION = .45


def module_size_like(size):
    try:
        short, long = sorted(float(value) for value in size)
    except (TypeError, ValueError):
        return False
    return short >= 3.0 and long >= 4.0 and long / short <= 6.0


def _pdf_wiring_scope(pages):
    # Keep ambiguous views available even when a clearer wiring page exists elsewhere.
    primary, uncertain = set(), set()
    for page in pages:
        if page["directory_page"]:
            continue
        if page.get("stroked_access_table_count"):
            continue
        outlines = sum(item["count"] for item in page["outline_signatures"])
        lines = page["linework_signatures"]
        title = page["topology_title_hints"]
        if page.get("raster_candidate") or (outlines and (
                title or (lines and page["string_label_count"] and not page["reference_title_hints"]))):
            primary.add(page["page"])
        elif (page["reference_title_hints"] or page["access_title_hints"]) and not title:
            continue
        elif outlines and lines:
            ribbons = sum(item["count"] for item in lines if item["encoding"] == "filled-stroked-ribbons")
            # Outlined lettering has no native words. Repeated multi-segment ribbons
            # distinguish string runs from the individual strips on auxiliary plans.
            triangles = sum(item["count"] for item in lines if item["encoding"] == "filled-triangles")
            repeated_runs = ribbons >= 2 and page["multisegment_ribbon_candidates"] * 2 >= ribbons
            if (page["word_count"] and page.get("vector_title", {}).get("kind") == "wiring" and outlines >= 8
                    and page["raster_coverage_fraction"] < LARGE_RASTER_FRACTION):
                primary.add(page["page"])
            elif (not page["word_count"] and page["raster_coverage_fraction"] < LARGE_RASTER_FRACTION
                    and outlines >= 8 and (repeated_runs or triangles >= outlines)):
                primary.add(page["page"])
            elif (outlines > 1 or page.get("vector_title", {}).get("kind")
                  not in ("notes", "drawing", "system", "empty_frame")):
                # A lone title block with separator lines is not evidence of an array.
                uncertain.add(page["page"])
    selected = primary or uncertain
    for page in pages:
        page["wiring_candidate"] = page["page"] in selected
        if page["page"] in primary:
            page["wiring_primary"] = True
        if page["wiring_candidate"] or page["directory_page"]:
            continue
        if (page["access_title_hints"] or len(page["access_headings"]) >= 3
                or page["mppt_port_mentions"] >= 2):
            continue
        if (page["topology_title_hints"] or page["string_label_count"]
                or page.get("vector_title", {}).get("kind") == "wiring"
                or page["raster_coverage_fraction"] >= LARGE_RASTER_FRACTION
                or (not page["reference_title_hints"]
                    and any(o["count"] >= 8 and module_size_like(o["size_pt"]) for o in page["outline_signatures"]))):
            page["wiring_review"] = True
    return selected


def _pdf_headings(words, aliases):
    """A heading names a column. A title or a sentence containing its name does not."""
    lines = defaultdict(list)
    hits = defaultdict(list)
    for word in words:
        lines[word[5:7]].append(word)
        if key := aliases.get(normalize_key(word[4])):
            hits[key[0]].append((key[1], word[:4]))
    for line in lines.values():
        if len(line) < 2:
            continue
        if key := aliases.get(normalize_key(" ".join(w[4] for w in line))):
            bounds = [op(w[i] for w in line) for i, op in enumerate((min, min, max, max))]
            hits[key[0]].append((key[1], bounds))
    return hits


def pdf_candidates(source, out, semantics=None):
    import pymupdf
    from shapely.geometry import box
    from shapely.ops import unary_union
    from pv_topology.extract.pdf.linework import ribbon_axes
    from pv_topology.extract.pdf.raster_calibration import measure_raster_wiring
    from pv_topology.extract.pdf.string_legend import string_legend
    from pv_topology.extract.pdf.strings import region_labels
    from pv_topology.extract.access.outline_words import outline_access_words
    from pv_topology.extract.sources import pdf_page
    from pv_topology.extract.pdf.vector_titles import array_geometry, match_auxiliary_arrays, title_evidence, _title_cell

    semantics = resolve_profile(semantics)
    headings_aliases = tuple(alias for aliases in semantics.headers.values() for alias in aliases)
    aliases = {normalize_key(alias): (field, alias)
               for field, names in semantics.headers.items() for alias in names}
    pages, arrays, oblique = [], {}, {}
    with pymupdf.open(source) as doc:
        for page in doc:
            number = page.number + 1
            words = page.get_text("words")
            normalized = normalize("NFKC", " ".join(word[4] for word in words))
            compact_text = re.sub(r"\s+", "", normalized)
            directory_page = "图纸目录" in compact_text or ("卷册" in compact_text and "图名" in compact_text)
            titles = semantic_hits(compact_text, semantics.wiring_titles, semantics)
            reference_titles = semantic_hits(compact_text, semantics.reference_titles, semantics)
            access_titles = semantic_hits(compact_text, semantics.access_titles, semantics)
            heading_bounds = None
            heading_hits = _pdf_headings(words, aliases)
            ports = sum(cad_mppt(word[4], semantics) is not None for word in words)
            headings = [hits[0][0] for hits in heading_hits.values()] if len(heading_hits) >= 2 or ports else []
            if all(len(heading_hits.get(field, ())) == 1 for field in ("inverter", "string")):
                rect = (pymupdf.Rect(heading_hits["inverter"][0][1])
                        | pymupdf.Rect(heading_hits["string"][0][1])) * page.rotation_matrix
                pad = max(rect.width, rect.height)
                crop = (rect + (-pad, -pad, pad, pad)) & page.rect
                if 0 < crop.get_area() < page.rect.get_area() / 2:
                    heading_bounds = list(pymupdf.Rect(crop.irect) & page.rect)
            signatures: Counter[Any] = Counter()
            examples: dict[Any, Any] = {}
            fills: Counter[Any] = Counter()
            fill_examples: dict[Any, Any] = {}
            stroke_counts: Counter[Any] = Counter()
            bbox_sides: Any = defaultdict(list)
            strip_widths: Any = defaultdict(list)
            strokes = multisegment = horizontal = vertical = 0
            min_span = max(8, min(page.rect.width, page.rect.height) * .018)
            # Native text pages only need path extents and occasional quadrilateral dimensions.
            paths = page.get_cdrawings() if words else page.get_drawings()
            for path in paths:
                if words:
                    path["rect"] = pymupdf.Rect(path["rect"])
                items = path["items"]
                if path["type"] == "s":
                    if len(items) == 1 and items[0][0] in ("qu", "re"):
                        rect = path["rect"] * page.rotation_matrix
                        if items[0][0] == "qu":
                            quad = pymupdf.Quad(items[0][1])
                            dimensions = (round(dist(quad.ul, quad.ur), 1), round(dist(quad.ul, quad.ll), 1))
                        else:
                            dimensions = (round(rect.width, 1), round(rect.height, 1))
                        key: Any = dimensions, path.get("color")
                        signatures[key] += 1
                        examples.setdefault(key, {"seqno": path["seqno"], "bbox_pt": list(rect)})
                    elif any(item[0] == "l" for item in items):
                        strokes += 1
                        if len(items) == 1 and (horizontal < 4 or vertical < 4):
                            rect = path["rect"]
                            horizontal += rect.width >= 20 and rect.height <= 1
                            vertical += rect.height >= 20 and rect.width <= 1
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
            # A generic equipment or material code alone is weak evidence on a sheet without an array.
            has_array = any(o["count"] >= 2 and module_size_like(o["size_pt"]) for o in outline)
            allow_generic = has_array or titles or headings or semantics.string_patterns != DEFAULT_PROFILE.string_patterns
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
                          "reference_title_hints": reference_titles,
                          **({"heading_bounds": heading_bounds} if heading_bounds else {}),
                          "access_headings": headings,
                          "mppt_port_mentions": ports,
                          "directory_page": directory_page,
                          "string_label_count": sum(
                              1 for word in words
                              if STRING_LABEL.search(normalize("NFKC", word[4]))
                              or allow_generic and is_string_label(word[4], semantics)),
                          "system_tokens": sum(compact_text.count(token) for token in semantics.system_terms),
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

            record = pages[-1]
            if (raster_coverage >= .9 and not has_array and not directory_page
                    and not (reference_titles or access_titles or headings)):
                if candidate := measure_raster_wiring(page, record["bounds_pt"], semantics):
                    record["raster_candidate"] = candidate
            if titles and not access_titles and not ports and not ({"terminal", "mppt", "count"} & heading_hits.keys()):
                info = [{"text": w[4], "bbox_pt": list(pymupdf.Rect(w[:4]) * page.rotation_matrix),
                         "line": w[5:7]} for w in words]
                if legend := string_legend(info):
                    record["string_legend"] = legend
                    record["heading_bounds"] = legend["bbox"]
                    label = dict(style="native_text", id_pattern=legend["id_pattern"], max_words_per_label=3)
                    record["string_label_count"] = len(region_labels(
                        dict(page=number, words=info), dict(region_id=None, label=label), record["bounds_pt"]))
            if raster_coverage < LARGE_RASTER_FRACTION:
                if not words and any(p["type"] == "f" and len(p["items"]) == 1 and p["items"][0][0] == "re"
                                    and min(p["rect"].width, p["rect"].height) < 1 for p in paths):
                    cells = outline_access_words(pdf_page(page, True, drawings=paths)["paths"])
                    if cells:
                        tokens = {w["text"] for w in cells}
                        record["access_headings"] = [h for h in headings_aliases if h in tokens]
                        record["mppt_port_mentions"] = sum(cad_mppt(w["text"], semantics) is not None
                                                           for w in cells)
                template = next((o for o in outline if module_size_like(o["size_pt"])), None)
                evidence = None
                cell = _title_cell(paths, page) if words and strokes >= 100 else None
                if not words or cell:
                    evidence = title_evidence(page, paths, record, template, cell=cell)
                if evidence:
                    record["vector_title"] = evidence
                    if template and evidence["kind"] in ("wiring", "auxiliary"):
                        if geometry := array_geometry(paths, template):
                            arrays[number] = geometry
            title = record.get("vector_title", {}).get("kind")
            grid_candidate = horizontal >= 4 and vertical >= 4
            if (raster_coverage < LARGE_RASTER_FRACTION and strokes >= 100 and not ports
                    and (grid_candidate or (title in ("wiring", "auxiliary") and template))
                    and any(count >= 100 for count in stroke_counts.values())):
                from pv_topology.extract.access.stroked_tables import read_stroked_access_tables

                detailed_page = pdf_page(page, True, drawings=paths, readonly=True)
                if (title in ("wiring", "auxiliary") and template and not record["string_label_count"]
                        and not fills):
                    from .pdf.vector_titles import oblique_geometry

                    layout = oblique_geometry(detailed_page, template, auxiliary=title == "auxiliary")
                    if layout is not None:
                        centers, record["string_label_count"] = layout
                        oblique[number] = min(template["size_pt"]), centers
                tables = read_stroked_access_tables(detailed_page, semantics=semantics) if grid_candidate else []
                if tables:
                    record["access_headings"] = [table["inverters"][0]["group_id"] for table in tables]
                    record["mppt_port_mentions"] = sum(len(t["mppt_inventory"]) for t in tables)
                    record["stroked_access_table_count"] = len(tables)
                del detailed_page
            del paths

    selected = _pdf_wiring_scope(pages)
    match_auxiliary_arrays(pages, arrays, oblique)
    review = [p["page"] for p in pages if p.get("wiring_review")]
    return {"mode": "pdf", "coordinate_frame": "pdf_display_pt", "pages": pages,
            "semantic_profile": semantics.as_dict(),
            "topology_page_candidates": sorted(selected), "wiring_review_pages": review,
            "topology_geometry_page_candidates": [p["page"] for p in pages
                                                  if p["linework_signatures"] and any(
                                                      o["count"] >= 8 for o in p["outline_signatures"])],
            "topology_title_page_candidates": [p["page"] for p in pages
                                               if not p["directory_page"] and (p["topology_title_hints"]
                                                   or p.get("vector_title", {}).get("kind") == "wiring")],
            "access_page_candidates": [p["page"] for p in pages
                                       if p["access_headings"] or p["access_title_hints"] or p["mppt_port_mentions"] >= 2
                                       or p.get("vector_title", {}).get("kind") == "access"],
            "visual_review_pages": [p["page"] for p in pages
                                    if not p["word_count"] or p["raster_coverage_fraction"] >= LARGE_RASTER_FRACTION]}


def closed_rectangle(entity, points=None):
    points = [tuple(point)[:2] for point in (points if points is not None else entity.vertices_in_wcs())]
    if len(points) < 3:
        return None
    closes = dist(points[0], points[-1]) < 1e-7
    if not (entity.closed or closes):
        return None
    if closes:
        points.pop()
    if len(points) != 4:
        return None
    sides = sorted(dist(a, b) for a, b in zip(points, points[1:] + points[:1]))
    return {"layer": entity.dxf.layer, "short": round(sides[0], 1), "long": round(sides[-1], 1),
            "bbox": (min(point[0] for point in points), min(point[1] for point in points),
                     max(point[0] for point in points), max(point[1] for point in points)),
            "handle": entity.dxf.handle}


def cad_access_tables(layout, text_candidates, grid, header_boxes, *, semantics=None):
    from pv_topology.extract.access.dxf_tables import extract_tables, region_options

    semantics = resolve_profile(semantics)
    role_layers: dict[str, Counter[Any]] = {role: Counter() for role in ("access_header", "mppt", "count")}
    for (role, layer), entry in text_candidates.items():
        if role in role_layers:
            role_layers[role][layer] += entry.get("count", 0)
    text_layers = sorted({layer for counts in role_layers.values() for layer in counts})
    table_layers = sorted(
        (layer for layer in text_layers if grid[layer]),
        key=lambda layer: (-grid[layer], layer),
    )
    evidence = {
        "access_text_layer_candidates": text_layers,
        "access_table_layer_candidates": table_layers,
        "evidence": {
            "header_layers": dict(role_layers["access_header"]),
            "mppt_layers": dict(role_layers["mppt"]),
            "count_layers": dict(role_layers["count"]),
        },
    }
    candidates: dict[Any, Any] = {}
    errors: list[Any] = []
    row_labels: set[Any] = set()
    for table_layer in table_layers:
        try:
            _, _, tolerance, _ = region_options({"access": {
                "access_table_layer": table_layer,
                "access_text_layer": text_layers,
            }})
            if semantics.as_dict() == DEFAULT_PROFILE.as_dict():
                tables, _ = extract_tables(layout, table_layer, set(text_layers), tolerance)
            else:
                tables, _ = extract_tables(layout, table_layer, set(text_layers), tolerance, semantics=semantics)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            # One malformed table layer must not suppress the rest of discover.
            errors.append(f"{table_layer}: {type(error).__name__}: {error}")
            continue
        for table in tables:
            try:
                bbox = [round(float(value), 6) for value in table["bounds"]]
                header_box = header_boxes.get(table.get("header_handle"))
                if header_box:
                    bbox[0] = round(min(bbox[0], header_box[0]), 6)
                    bbox[1] = round(min(bbox[1], header_box[1]), 6)
                    bbox[2] = round(max(bbox[2], header_box[2]), 6)
                    bbox[3] = round(max(bbox[3], header_box[3]), 6)
                candidate = {"header_text": table["header_text"], "bbox": bbox}
            except (KeyError, TypeError, ValueError) as error:
                errors.append(f"{table_layer}: {type(error).__name__}: {error}")
                continue
            candidates[table["header_text"], tuple(bbox)] = candidate
            if {"string", "mppt"} <= {header_field(name, semantics) for name in table.get("column_headers", [])}:
                row_labels.update(r["label_handle"] for r in table["rows"] if r.get("label_handle"))
    ordered = sorted(candidates.values(),
                     key=lambda item: (item["bbox"][1], item["bbox"][0], item["header_text"]))
    return ordered, errors, evidence, row_labels


def cad_rectangles(layout):
    rectangles: list[Any] = []
    modules: Counter[Any] = Counter()
    for entity in layout:
        if entity.dxftype() != "LWPOLYLINE":
            continue
        rectangle = closed_rectangle(entity)
        if rectangle is None:
            continue
        rectangles.append(rectangle)
        modules[rectangle["layer"], rectangle["short"], rectangle["long"]] += 1
    return rectangles, modules


def _cad_wiring_frames(frames, rectangles, template, occurrences, titles, wiring_titles=WIRING_TITLES):
    """Use co-located labels or a wiring title, never outline density alone."""

    def inside(point, bounds):
        return bounds[0] <= point[0] <= bounds[2] and bounds[1] <= point[1] <= bounds[3]

    def labels_in(bounds):
        return [text for text, hits in occurrences.items() for hit in hits if inside(hit["anchor_xy"], bounds)]

    layer, _, long = template
    selected: list[Any] = []
    # Assess the titled sheet before inner roof borders that enclose the same array.
    for frame in sorted(frames, key=lambda f: -f["size"][0] * f["size"][1]):
        bounds = frame["bbox"]
        local_titles = [title for point, title in titles if inside(point, bounds)]
        hints = [title for title in local_titles if any(token in title for token in wiring_titles)]
        if not hints and (frame["layer"] == layer or local_titles):
            continue
        labels = labels_in(bounds)
        if not hints and not (labels and frame["line_layers"]):
            continue
        if not hints and any(other["title_hints"] and frame["component_like"] == other["component_like"]
                             and len(labels) == other["label_count"]
                             and inside(bounds[:2], other["bbox"]) and inside(bounds[2:], other["bbox"])
                             for other in selected):
            continue
        if any(bbox_iou(bounds, other["bbox"]) >= .95
               and frame["component_like"] == other["component_like"]
               and len(labels) == other["label_count"] for other in selected):
            continue
        if any(bbox_iou(bounds, other["bbox"]) for other in selected):
            # Nested or overlapping sheets cannot be extracted independently.
            return []
        selected.append(dict(bbox=bounds, component_like=frame["component_like"], label_count=len(labels),
                             title_hints=hints, handle=frame["handle"]))
    if selected or len(occurrences) < 2 or not all(len(hits) > 1 for hits in occurrences.values()):
        return selected

    # Borderless repeated views: only use the module envelope when it isolates
    # exactly one occurrence of every repeated label.
    boxes = [r["bbox"] for r in rectangles if (r["layer"], r["short"], r["long"]) == template]
    bounds = [min(b[0] for b in boxes) - long, min(b[1] for b in boxes) - long,
              max(b[2] for b in boxes) + long, max(b[3] for b in boxes) + long]
    labels = labels_in(bounds)
    if len(labels) == len(occurrences) and set(labels) == set(occurrences):
        region = dict(bbox=bounds, component_like=len(boxes), label_count=len(labels), basis="module_envelope")
        shifts = []
        for hits in occurrences.values():
            anchor, = [h["anchor_xy"] for h in hits if inside(h["anchor_xy"], bounds)]
            shifts.append(sorted((p[0] - anchor[0], p[1] - anchor[1]) for h in hits
                                 if not inside(p := h["anchor_xy"], bounds)))
        if (len(shifts) >= 3 and all(len(offsets) == len(shifts[0])
                and all(dist(a, b) <= long * .001 for a, b in zip(offsets, shifts[0])) for offsets in shifts)
                and all(not bbox_iou(bounds, [v + d for v, d in zip(bounds, shift * 2)]) for shift in shifts[0])):
            region["label_view_offsets"] = shifts[0]
        return [region]
    return []


def cad_candidates(drawing, pattern=None, semantics=None):
    from ezdxf import bbox

    from pv_topology.extract.cad import inline, views
    from pv_topology.extract.cad.strings import LABEL
    from pv_topology.extract.sources import load_dxf_document

    semantics = resolve_profile(semantics)

    def frames(rectangles, outlines, wire_centers, titles):
        if not rectangles:
            return []
        repeat_sizes = Counter((item["layer"], item["short"], item["long"]) for item in rectangles)
        template = max(((key, count) for key, count in outlines.items() if count >= 1),
                       key=lambda item: item[1], default=None)
        if template is None:
            return []
        (_, module_short, module_long), peak = template
        module_area = module_short * module_long
        minimum_area = module_area * 16
        module_sizes = {size for size, count in outlines.items()
                        if count >= max(1, peak * .5) and size[1] * size[2] < minimum_area}
        found = []
        for outer in rectangles:
            size = outer["layer"], outer["short"], outer["long"]
            area = outer["short"] * outer["long"]
            if area < minimum_area:
                continue
            x0, y0, x1, y1 = outer["bbox"]
            if repeat_sizes[size] < 2 and not any(
                    x0 <= x <= x1 and y0 <= y <= y1 for (x, y), _ in titles):
                continue
            children = []
            for inner in rectangles:
                if inner["handle"] == outer["handle"] or inner["short"] * inner["long"] >= area / 8:
                    continue
                cx = (inner["bbox"][0] + inner["bbox"][2]) / 2
                cy = (inner["bbox"][1] + inner["bbox"][3]) / 2
                if x0 <= cx <= x1 and y0 <= cy <= y1:
                    children.append(inner)
            groups = Counter((item["layer"], item["short"], item["long"]) for item in children)
            component_like = sum(count for size, count in groups.items() if size in module_sizes)
            if component_like >= 1:
                line_counts = Counter(layer for layer, cx, cy in wire_centers
                                      if x0 <= cx <= x1 and y0 <= cy <= y1)
                found.append({**outer, "component_like": component_like,
                              "line_layers": [{"layer": layer, "count": count}
                                              for layer, count in line_counts.most_common(3)]})
        same_size = Counter((item["layer"], item["short"], item["long"]) for item in found)
        return [{"layer": item["layer"], "size": [item["short"], item["long"]],
                 "bbox": [round(value, 6) for value in item["bbox"]],
                 "component_like": item["component_like"],
                 "line_layers": item["line_layers"],
                 "same_size_frames": repeat_sizes[item["layer"], item["short"], item["long"]],
                 "same_component_frames": same_size[item["layer"], item["short"], item["long"]],
                 "handle": item["handle"]}
                for item in sorted(found, key=lambda item: (-item["component_like"], item["bbox"][1],
                                                            item["bbox"][0]))]

    doc, audit = load_dxf_document(drawing)
    layouts = []
    for layout in doc.layouts:
        text_candidates: dict[Any, Any] = {}
        modules: Counter[Any] = Counter()
        wires: Counter[Any] = Counter()
        blocks: Counter[Any] = Counter()
        grid: Counter[Any] = Counter()
        rectangles = []
        wire_centers = []
        titles = []
        block_samples: Any = defaultdict(list)
        occurrences: Any = defaultdict(list)
        generic_codes = set()
        access_header_boxes = {}
        system_tokens = 0
        signature: list[Any] = []
        for entity in layout:
            kind, layer, handle = entity.dxftype(), entity.dxf.layer, entity.dxf.handle
            if kind in ("TEXT", "MTEXT"):
                raw = normalize("NFKC", entity.plain_text()).strip()
                system_tokens += sum(raw.casefold().count(token.casefold()) for token in semantics.system_terms)
                signature.append(("text", layer, raw))
                compact = re.sub(r"\s+", "", raw)
                if len(compact) <= 50 and any(token in compact for token in semantics.wiring_titles
                                              + semantics.reference_titles + views.REFERENCE_TITLES):
                    titles.append((tuple(entity.dxf.insert)[:2], compact))
                roles = []
                if cad_access_header(raw, semantics):
                    roles.append("access_header")
                if cad_count(raw, semantics) is not None:
                    roles.append("count")
                if cad_mppt(raw, semantics):
                    roles.append("mppt")
                if LABEL.fullmatch(raw) or PV_LABEL.fullmatch(raw) or NUMBERED_LABEL.fullmatch(raw):
                    roles.append("string_label")
                elif is_string_label(raw, semantics):
                    roles.append("string_label")
                    if semantics.string_patterns == DEFAULT_PROFILE.string_patterns and not (pattern and pattern.search(raw)):
                        generic_codes.add(handle)
                if pattern and pattern.search(raw):
                    roles.append("custom_label")
                if not roles:
                    continue
                source = cad_entity(entity)
                hit = {"text": source["text"], "handle": handle, "anchor_xy": source["anchor"][:2]}
                if "access_header" in roles:
                    try:
                        extent = bbox.extents([entity], fast=True)
                    except (ValueError, TypeError, AttributeError, RuntimeError):
                        extent = None
                    if extent is not None and extent.has_data:
                        access_header_boxes[handle] = [
                            extent.extmin.x, extent.extmin.y, extent.extmax.x, extent.extmax.y,
                        ]
                    else:
                        x, y = source["anchor"][:2]
                        access_header_boxes[handle] = [x, y, x, y + source.get("height", 0)]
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
                    wire_centers.append((layer, (a.x + b.x) / 2, (a.y + b.y) / 2))
                else:
                    points = [tuple(v)[:2] for v in entity.vertices_in_wcs()]
                    signature.append(("poly", layer, tuple((round(v[0], 3), round(v[1], 3)) for v in points)))
                    closes = len(points) > 2 and dist(points[0], points[-1]) < 1e-7
                    if entity.closed or closes:
                        rectangle = closed_rectangle(entity, points)
                        if rectangle:
                            rectangles.append(rectangle)
                            modules[rectangle["layer"], rectangle["short"], rectangle["long"]] += 1
                        continue
                    if points:
                        wire_centers.append((layer, (min(p[0] for p in points) + max(p[0] for p in points)) / 2,
                                             (min(p[1] for p in points) + max(p[1] for p in points)) / 2))
                wires[layer, kind, entity.dxf.color] += 1

        def ranked(counter, fields):
            return [dict(zip(fields, key), count=count) for key, count in counter.most_common(20)]

        access_tables, access_errors, access_layers, excluded_anchors = cad_access_tables(
            layout, text_candidates, grid, access_header_boxes, semantics=semantics)
        if generic_codes and modules:
            from shapely import Point, STRtree, box

            template, peak = modules.most_common(1)[0]
            nearby = STRtree([box(*r["bbox"]) for r in rectangles
                              if modules[r["layer"], r["short"], r["long"]] >= peak / 2])
            for hits in occurrences.values():
                for hit in hits:
                    if hit["handle"] not in generic_codes:
                        continue
                    if not nearby.query(Point(hit["anchor_xy"]), predicate="dwithin", distance=2 * template[2]).size:
                        excluded_anchors.add(hit["handle"])
        if excluded_anchors:
            occurrences = {text: remaining for text, hits in occurrences.items()
                           if (remaining := [hit for hit in hits if hit["handle"] not in excluded_anchors])}
        # Text extents are locators, with the full vertices and terminals needed for crop selection.
        frame_candidates = frames(rectangles, modules, wire_centers, titles)
        wiring_frames = _cad_wiring_frames(
            frame_candidates, rectangles, modules.most_common(1)[0][0], occurrences, titles,
            semantics.wiring_titles) if modules else []
        repeats_of_wiring = views.repeated_arrays(
            frame_candidates, wiring_frames, rectangles, modules.most_common(1)[0][0],
            titles, occurrences, semantics.reference_titles + views.REFERENCE_TITLES
        ) if wiring_frames and modules.most_common(1)[0][0][1] > 0 else []
        if layout.is_modelspace and wiring_frames:
            template, total = modules.most_common(1)[0]
            accounted = (sum(r["component_like"] for r in wiring_frames)
                         + sum(r["matched_modules"] for r in repeats_of_wiring))
            if total > accounted and template[1] > 0:
                repeats_of_wiring.extend(views.viewport_arrays(
                    doc, rectangles, template, wiring_frames, repeats_of_wiring, titles, occurrences))
        if not wiring_frames and not occurrences and (sheets := inline.drawing(layout)[0]):
            direct = {r["handle"]: r for r in rectangles}
            for sheet in sheets:
                for legend in sheet.legends:
                    if marker := direct.get(legend["handle"]):
                        modules[marker["layer"], marker["short"], marker["long"]] -= 1
                wiring_frames.append(dict(bbox=sheet.bounds, handle=sheet.handle, title_hints=[sheet.title],
                                          component_like=len(sheet.modules), label_count=len(sheet.labels),
                                          legend_symbols=sheet.legends))
                for code, label in sheet.labels.items():
                    occurrences.setdefault(code, []).append(dict(text=label["text"], layer=label["layer"],
                                                  handle=label["handle"], anchor_xy=label["points"][0]))
                for other in sheet.copies:
                    repeats_of_wiring.append(dict(bbox=other.bounds, title=other.title, wiring_handle=sheet.handle,
                                                  matched_modules=len(other.modules)))
                for p in sheet.modules:
                    if not p["block_path"] and p["handle"] in direct:
                        continue
                    x, y, u, v = p["bbox"]
                    short, long = sorted((round(u-x, 1), round(v-y, 1)))
                    modules[p["layer"], short, long] += 1
        # Unused sheets still need a coordinate frame when compiling a trial
        # before any original views have been recorded.
        sheet_bounds = None
        if not layout.is_modelspace and not wiring_frames and not occurrences:
            extent = bbox.extents(layout, fast=True)
            if extent.has_data and extent.size.x > 0 and extent.size.y > 0:
                sheet_bounds = [extent.extmin.x, extent.extmin.y, extent.extmax.x, extent.extmax.y]
            else:
                lo, hi = layout.dxf.limmin, layout.dxf.limmax
                if lo.x < hi.x and lo.y < hi.y:
                    sheet_bounds = [lo.x, lo.y, hi.x, hi.y]
        repeats = [{"text": token, "matches": hits[:8], "count": len(hits)}
                   for token, hits in occurrences.items() if len(hits) > 1]
        samples = sorted(occurrences.values(), key=lambda hits: (len(hits) != 1, LABEL.fullmatch(
            normalize("NFKC", hits[0]["text"]).strip()) is None))
        empty_sheet = sheet_bounds and all(e.dxftype() == "VIEWPORT" and e.dxf.id == 1 for e in layout)
        viewport = views.paper_view(layout) if sheet_bounds and not empty_sheet and not modules else None
        layouts.append({
            "layout": layout.name,
            "string_label_count": sum(len(hits) for hits in occurrences.values()),
            "system_tokens": system_tokens,
            "visual_hash": hashlib.blake2b(repr(sorted(signature, key=repr)).encode("utf-8"),
                                           digest_size=16).hexdigest(),
            "text_candidates": [{"role": role, "layer": layer, **entry}
                                for (role, layer), entry in sorted(text_candidates.items())],
            "sample_string_candidates": [{"occurrence_count": len(hits), **hits[0]} for hits in samples[:8]],
            "repeated_string_examples": repeats[:8],
            "string_anchors": [hit for hits in occurrences.values() for hit in hits],
            "outline_candidates": ranked(modules, ("layer", "short", "long")),
            "frame_candidates": frame_candidates[:20],
            "wiring_frames": wiring_frames,
            **({"repeated_arrays": repeats_of_wiring} if repeats_of_wiring else {}),
            "sheet_bounds": sheet_bounds,
            **({"empty_sheet": True} if empty_sheet else {}),
            **({"paper_view": viewport} if viewport else {}),
            "access_table_candidates": access_tables,
            "access_layer_candidates": access_layers,
            **({"access_table_candidate_errors": access_errors} if access_errors else {}),
            "insert_candidates": [{**entry, "samples": block_samples[entry["layer"], entry["block"]]}
                                  for entry in ranked(blocks, ("layer", "block"))],
            "wire_candidates": ranked(wires, ("layer", "entity_type", "aci")),
            "grid_candidates": [{"layer": layer, "axis_aligned_line_count": count} for layer, count in grid.most_common(20)],
        })
    if any(layout["wiring_frames"] for layout in layouts):
        for layout in layouts:
            if not layout["wiring_frames"] and not layout["string_anchors"] and layout["outline_candidates"]:
                layout["wiring_review"] = True
    return {"mode": "cad", "coordinate_frame": "cad_wcs", "insunits_code": doc.units,
            "semantic_profile": semantics.as_dict(),
            "audit_errors": [item.message for item in audit.errors], "audit_fix_count": len(audit.fixes),
            "layouts": layouts}
