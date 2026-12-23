"""Independent text checks using native drawing coordinates and CAD handles."""

from typing import Any
from collections import Counter, defaultdict
import re
from unicodedata import normalize

from shapely import box

from pv_topology.extract.discovery import PV_LABEL
from pv_topology.extract.glyph.recognition import COUNTED_LABEL, PLAN_LABEL, SHORT_LABEL
from pv_topology.extract.pdf.string_legend import COMPOUND_CODE, legend_leaders, string_legend
from pv_topology.extract.semantics import cad_access_header, cad_count, cad_mppt, header_field
from pv_topology.extract.semantics import is_count_value, is_device_value, is_mppt_value
from pv_topology.extract.semantics import is_string_label, is_terminal_value, resolve_profile, string_id_for


_LABEL = re.compile(r"([^()（）\s]+)[（(]([0-9]+)[）)]")


def _compound_labels(words, legend, consumed):
    # Reassemble the original printed run independently of the forward assignment.
    pattern = re.compile(legend["id_pattern"])
    for i, word in enumerate(words):
        if i in consumed or not word["text"][:1].isupper():
            continue
        parts = [word]
        for token in words[i + 1:i + 3]:
            if token["line"] != word["line"]:
                break
            parts.append(token)
        while parts:
            ink = "".join(p["text"] for p in parts)
            if match := pattern.fullmatch(ink):
                consumed.update(range(i, i + len(parts)))
                bounds = [op(p["bbox_pt"][j] for p in parts) for j, op in enumerate((min, min, max, max))]
                if bounds != legend["example"]:
                    count = int(match["count"]) if match["count"] else None
                    yield dict(code=match[1], count=count, bbox=bounds, text=ink, inverter=match["group"])
                break
            parts.pop()


def pdf_text(page, semantics=None):
    from pv_topology.extract.access.pdf_tables import access_page

    semantics = resolve_profile(semantics)
    labels, values, headings = [], [], []
    words = access_page(page)["words"]
    legend = string_legend(words)
    consumed: set[Any] = set()
    if legend:
        labels.extend(_compound_labels(words, legend, consumed))
        if proof := legend_leaders(legend, words, page["paths"]):
            legend["leaders"] = proof
    for index, entry in enumerate(words):
        word = normalize("NFKC", entry["text"])
        bbox = entry["bbox_pt"]
        if index in consumed:
            continue
        if match := _LABEL.fullmatch(word):
            code = match[1]
            # A reference view may split a printed code into words without repeating its legend.
            if not legend and index and (joined := COMPOUND_CODE.fullmatch(words[index - 1]["text"] + word)):
                prior = words[index - 1]
                x, y, u, v = bbox
                left, right = box(*prior["bbox_pt"]), box(*bbox)
                if prior["line"] == entry["line"] and left.distance(right) <= min(u - x, v - y):
                    code, bbox = joined[1], list(left.union(right).bounds)
            labels.append(dict(code=code, count=int(match[2]), bbox=bbox))
        elif header_field(word, semantics) is not None:
            headings.append(dict(text=word, bbox=bbox))
        elif (is_mppt_value(word, semantics) or is_terminal_value(word, semantics)
              or is_count_value(word, semantics) or is_device_value(word, semantics)
              or is_string_label(word, semantics)):
            values.append(dict(text=word, bbox=bbox))
    return dict(labels=labels, headings=headings, values=values, **({"string_legend": legend} if legend else {}))


def cad_text(layout, semantics=None):
    from ezdxf import bbox as dxf_bbox

    semantics = resolve_profile(semantics)
    labels, values = [], []
    for entity in layout.query("TEXT MTEXT"):
        text = normalize("NFKC", entity.plain_text().strip())
        x, y = entity.dxf.insert.x, entity.dxf.insert.y
        height = entity.dxf.height if entity.dxftype() == "TEXT" else entity.dxf.char_height
        bbox = [x, y, x + height, y + height]
        match = _LABEL.fullmatch(text)
        if match or PV_LABEL.fullmatch(text):
            extent = dxf_bbox.extents([entity])
            if not extent.has_data:
                continue
            bbox = [extent.extmin.x, extent.extmin.y, extent.extmax.x, extent.extmax.y]
            labels.append(dict(code=match[1] if match else text, count=int(match[2]) if match else None,
                               handle=entity.dxf.handle, bbox=bbox))
        elif (is_mppt_value(text, semantics) or is_terminal_value(text, semantics)
              or is_count_value(text, semantics) or cad_count(text, semantics) is not None
              or is_device_value(text, semantics) or is_string_label(text, semantics)
              or cad_mppt(text, semantics) or cad_access_header(text, semantics) is not None):
            values.append(dict(text=text, handle=entity.dxf.handle, bbox=bbox))
    return dict(labels=labels, headings=[], values=values)


def check_label(string, matches, issues, semantics=None):
    semantics = resolve_profile(semantics)
    if len(matches) != 1:
        return "unverified"
    label, = matches
    text = normalize("NFKC", string["label_text"].strip())
    if label.get("inverter"):
        text = "".join(text.split())
    printed = COUNTED_LABEL.fullmatch(text) or _LABEL.fullmatch(text)
    plan = PLAN_LABEL.fullmatch(text)
    semantic_code = string_id_for(label["code"], string.get("group_id"), semantics)
    short = label["count"] is None and (SHORT_LABEL.fullmatch(label["code"]) or PV_LABEL.fullmatch(label["code"])
                                         or label.get("inverter") or semantic_code is not None
                                         or is_string_label(label["code"], semantics))
    declared = string.get("declared_module_count")
    if ((short or printed or plan) and string.get("original_code", string["string_id"]) != label["code"]
            or (short and text != label["code"])
            or (label.get("text") and COUNTED_LABEL.fullmatch(label["text"]) and text != label["text"])
            or (printed and (printed[1] != label["code"] or int(printed[2]) != label["count"]))
            or (plan and (plan[1] != label["code"] or int(plan[3]) != label["count"]
                          or (label.get("mppt") and "MPPT" + plan[2] != label["mppt"])))
            or (not short and label.get("count") is not None and declared is not None
                and declared != label["count"])):
        issues.append(dict(type="original_label_review", string_id=string["string_id"],
                           source_ref={**string["source_ref"], "bbox": label["bbox"]},
                           observed_label=label.get("text", label["code"]), observed_count=label["count"],
                           label_text=string["label_text"], declared_count=declared,
                           description="Recheck the original printed code and count at the label position."))
        return "review"
    return "matched" if printed or plan or short else "unverified"


def _string_bands(data, semantics=None):
    semantics = resolve_profile(semantics)
    # Read only occupied string cells. Empty columns and spare terminal numbers are not strings.
    if not any(header_field(h["text"], semantics) == "mppt" for h in data["headings"]):
        return
    for heading in data["headings"]:
        if header_field(heading["text"], semantics) != "string":
            continue
        _, top, right, bottom = heading["bbox"]
        cells = [v for v in data["values"] if v["bbox"][0] >= right
                 and top < (v["bbox"][1] + v["bbox"][3]) / 2 < bottom
                 and not v["text"].upper().startswith("MPPT")]
        if cells:
            yield cells


def _read_rendered_cells(path, number, boxes):
    """Re-read display coordinates independently of the embedded image extraction."""
    import cv2
    import numpy as np
    import pymupdf
    from pv_topology.extract.access.raster_table import _ocr_frames

    with pymupdf.open(path) as doc:
        page = doc[number - 1]
        scale = min(6, (40_000_000 / page.rect.get_area()) ** .5)
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csGRAY)
        gray: np.ndarray = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    frames = []
    for index, (bbox, numeric) in enumerate(boxes):
        left, top, right, bottom = [round(v * scale) for v in bbox]
        crop = gray[max(0, top):bottom, max(0, left):right]
        if crop.size:
            if numeric and min(crop.shape) > 1:
                crop = cv2.resize(crop, None, fx=.8, fy=.8, interpolation=cv2.INTER_AREA)
            frame = cv2.copyMakeBorder(crop, 15, 15, 20, 20, cv2.BORDER_CONSTANT, value=255)
            frames.append((index, frame))
    words, error = _ocr_frames(frames, language="eng", psm="7", whitelist="MPV0123456789T")
    if error:
        raise ValueError(f"Raster cell verification failed on page {number}: {error}")
    return [words.get(index) for index in range(len(boxes))]


def _raster_cells(plan, rows, cache):
    groups = defaultdict(set)
    for row in rows:
        for field in ("mppt_source_ref", "terminal_source_ref", "count_source_ref"):
            ref = row.get(field)
            if ref and ref.get("raster_xref"):
                groups[ref["source_id"], ref["page"], ref["unit_id"]].add(
                    (tuple(ref["bbox"]), field == "count_source_ref"))
    for (source_id, page, unit), locations in groups.items():
        source = plan.task["sources"][source_id]
        boxes = sorted(locations)
        if cache and cache.enabled:
            deps = dict(source=source["sha256"], page=page, boxes=boxes)
            words = cache.compute("validation.raster_cells", deps,
                                  lambda: _read_rendered_cells(source["drawing"], page, boxes), version=1)
        else:
            words = _read_rendered_cells(source["drawing"], page, boxes)
        for (bounds, _), text in zip(boxes, words, strict=True):
            if text:
                yield (unit, bounds), text


def check_access(plan, topology, observed, access_rows, issues, *, cache=None):
    semantics = resolve_profile(getattr(plan, "config", {}).get("semantic_profile"))
    cells = dict(_raster_cells(plan, access_rows, cache))
    handles = {}
    for uid, data in observed.items():
        for value in data["values"]:
            if "handle" in value:
                handles[uid, value["handle"]] = value["text"]
            else:
                cells[uid, tuple(value["bbox"])] = value["text"]
    claimed = defaultdict(set)
    counted_rows = set()
    unverified = defaultdict(list)
    counts: Any = Counter()
    for row in access_rows:
        if row.get("reserved") or row.get("blank"):
            continue
        if row.get("count") is not None:
            counted_rows.add(row["string_id"])
        ref = row.get("label_source_ref") or row["source_ref"]
        if ref.get("bbox"):
            unit, bounds = ref.get("unit_id"), tuple(ref["bbox"])
            raw = cells.get((unit, bounds))
            if "layout" in ref and len(ref.get("entity_handles", [])) == 1:
                raw = handles.get((unit, ref["entity_handles"][0]))
            if raw is not None and "string_id" not in (row.get("corrected") or {}):
                code = str(row["string_id"])
                if raw not in (code, code.rsplit("-", 1)[-1]):
                    counts["conflict"] += 1
                    issues.append(dict(type="original_access_conflict", string_id=code, field="string_id",
                                       observed_value=raw, claimed_value=code, source_ref=ref,
                                       description="Printed string number differs from its access row."))
                else:
                    counts["row_match"] += 1
            claimed[unit].add(bounds)
    missing = 0
    for unit in plan.ledger["units"]:
        uid = unit["unit_id"]
        if uid in plan.pending:
            continue
        primary = plan.ledger["decisions"].get(uid, {}).get("duplicate_of")
        for band in _string_bands(observed[uid], semantics):
            unexplained = [v for v in band if tuple(v["bbox"]) not in claimed[uid]
                           and not (primary and tuple(v["bbox"]) in claimed[primary]
                                    and cells.get((primary, tuple(v["bbox"]))) == v["text"])]
            if not unexplained:
                continue
            missing += len(unexplained)
            xs, ys, xe, ye = zip(*(v["bbox"] for v in unexplained))
            ref = {**unit["source_ref"], "unit_id": uid, "coordinate_frame": "pdf_display_pt",
                   "bbox": [min(xs), min(ys), max(xe), max(ye)]}
            issues.append(dict(type="unexplained_access", unit_id=uid, source_ref=ref, missing=len(unexplained),
                               observed_codes=[v["text"] for v in unexplained],
                               description="Printed string numbers outside the measured access rows. Check table scope."))
    declared = {row["string_uid"]: row.get("declared_module_count") for row in topology["strings"]}
    for link in topology["connection_observations"]:
        title = link.get("inverter_source_ref") or {}
        if ("layout" in title and link.get("inverter_basis") == "access_table"
                and len(title.get("entity_handles", [])) == 1):
            raw = handles.get((title["unit_id"], title["entity_handles"][0]), "")
            header = cad_access_header(raw, semantics)
            if header and header[1] == link["inverter_id"]:
                counts["header_match"] += 1
            else:
                counts["conflict"] += 1
                issues.append(dict(type="original_access_conflict", field="inverter_id", string_id=link["string_id"],
                                   source_ref=title, observed_value=raw, claimed_value=link["inverter_id"],
                                   description="逆变器编号与原图接入表标题不一致。"))
        for field in ("mppt", "terminal", "count"):
            value = declared[link["string_uid"]] if field == "count" else link[field]
            if value is None:
                continue
            ref = link.get(field + "_source_ref") or {}
            # Wiring label counts are verified by check_label, outside the access table.
            if field == "count" and not ref and link["string_id"] not in counted_rows:
                continue
            uid = ref.get("unit_id")
            raw = cells.get((uid, tuple(ref.get("bbox") or ())))
            if len(ref.get("entity_handles") or []) == 1:
                raw = handles.get((uid, ref["entity_handles"][0]))
            if field == "count" and raw:
                raw = str(cad_count(raw, semantics) or raw)
            if field == "mppt" and raw and "layout" in ref:
                raw = cad_mppt(raw, semantics) or raw
            if raw is None:
                counts["unverified"] += 1
                unverified[link["string_id"]].append(field)
            elif raw.upper().replace(" ", "") == str(value).upper() or (
                    raw.isdecimal() and str(value).isdecimal() and int(raw) == int(value)):
                counts["matched"] += 1
            else:
                counts["conflict"] += 1
                issues.append(dict(type="original_access_conflict", field=field, string_id=link["string_id"],
                                   source_ref=ref, observed_value=raw, claimed_value=value,
                                   description="The source cell differs from the claimed value. Recheck its assignment."))
    return dict(unexplained_access_cells=missing, access_labels_matched=counts["row_match"],
                access_inverter_headers_matched=counts["header_match"],
                access_fields_matched=counts["matched"],
                access_fields_unverified=counts["unverified"], access_conflicts=counts["conflict"],
                **({"unverified_access_fields": dict(unverified)} if unverified else {}))
