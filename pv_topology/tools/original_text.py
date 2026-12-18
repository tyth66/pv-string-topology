"""Independent text checks using native drawing coordinates and CAD handles."""

from collections import Counter, defaultdict
import re
from unicodedata import normalize

from pv_topology.extract.glyph.recognition import PLAN_LABEL


_LABEL = re.compile(r"([^()（）\s]+)[（(]([0-9]+)[）)]")
_ACCESS_VALUE = re.compile(r"(?:MPPT\s*|[A-Za-z0-9]+-)?[0-9]+", re.I)


def pdf_text(page):
    import pymupdf

    labels, values, headings = [], [], []
    for *bounds, word, _, _, _ in page.get_text("words"):
        word = normalize("NFKC", word)
        bbox = list(pymupdf.Rect(bounds) * page.rotation_matrix)
        if match := _LABEL.fullmatch(word):
            labels.append(dict(code=match[1], count=int(match[2]), bbox=bbox))
        elif word in ("逆变器编号", "MPPT编号", "组串编号", "组串块数", "MPPT端子编号"):
            headings.append(dict(text=word, bbox=bbox))
        elif _ACCESS_VALUE.fullmatch(word) or re.fullmatch("[A-Z]{2}[0-9]{2}", word):
            values.append(dict(text=word, bbox=bbox))
    return dict(labels=labels, headings=headings, values=values)


def cad_text(layout):
    labels, values = [], []
    for entity in layout.query("TEXT MTEXT"):
        text = normalize("NFKC", entity.plain_text().strip())
        x, y = entity.dxf.insert.x, entity.dxf.insert.y
        height = entity.dxf.height if entity.dxftype() == "TEXT" else entity.dxf.char_height
        bbox = [x, y, x + height, y + height]
        if match := _LABEL.fullmatch(text):
            labels.append(dict(code=match[1], count=int(match[2]), bbox=bbox))
        elif _ACCESS_VALUE.fullmatch(text):
            values.append(dict(text=text, handle=entity.dxf.handle, bbox=bbox))
    return dict(labels=labels, headings=[], values=values)


def check_label(string, matches, issues):
    if len(matches) != 1:
        return "unverified"
    label, = matches
    printed = _LABEL.fullmatch(normalize("NFKC", string["label_text"].strip()))
    plan = PLAN_LABEL.fullmatch(normalize("NFKC", string["label_text"].strip()))
    declared = string.get("declared_module_count")
    if ((printed and (printed[1] != label["code"] or int(printed[2]) != label["count"]))
            or (plan and (string.get("original_code", string["string_id"]) != label["code"]
                          or plan[1] != label["code"] or int(plan[3]) != label["count"]
                          or (label.get("mppt") and "MPPT" + plan[2] != label["mppt"])))
            or (declared is not None and declared != label["count"])):
        issues.append(dict(type="original_label_review", string_id=string["string_id"],
                           source_ref={**string["source_ref"], "bbox": label["bbox"]},
                           observed_label=label.get("text", label["code"]), observed_count=label["count"],
                           label_text=string["label_text"], declared_count=declared,
                           description="Recheck the original printed code and count at the label position."))
        return "review"
    return "matched" if printed or plan else "unverified"


def _string_bands(data):
    # Read only occupied string cells. Empty columns and spare terminal numbers are not strings.
    if not any(h["text"] == "MPPT编号" for h in data["headings"]):
        return
    for heading in data["headings"]:
        if heading["text"] != "组串编号":
            continue
        _, top, right, bottom = heading["bbox"]
        cells = [v for v in data["values"] if v["bbox"][0] >= right
                 and top < (v["bbox"][1] + v["bbox"][3]) / 2 < bottom
                 and not v["text"].upper().startswith("MPPT")]
        if cells:
            yield cells


def check_access(plan, topology, observed, access_rows, issues):
    cells = {}
    handles = {}
    for uid, data in observed.items():
        for value in data["values"]:
            if "handle" in value:
                handles[uid, value["handle"]] = value["text"]
            else:
                cells[uid, tuple(value["bbox"])] = value["text"]
    claimed = defaultdict(set)
    counts = Counter()
    for row in access_rows:
        if row.get("reserved") or row.get("blank"):
            continue
        ref = row.get("label_source_ref") or row["source_ref"]
        if ref.get("bbox"):
            unit, bounds = ref.get("unit_id"), tuple(ref["bbox"])
            raw = cells.get((unit, bounds))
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
        for band in _string_bands(observed[uid]):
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
        for field in ("mppt", "terminal", "count"):
            value = declared[link["string_uid"]] if field == "count" else link[field]
            if value is None:
                continue
            ref = link.get(field + "_source_ref") or {}
            uid = ref.get("unit_id")
            raw = cells.get((uid, tuple(ref.get("bbox") or ())))
            if len(ref.get("entity_handles") or []) == 1:
                raw = handles.get((uid, ref["entity_handles"][0]))
            if raw is None:
                counts["unverified"] += 1
            elif raw.upper().replace(" ", "") == str(value).upper() or (
                    raw.isdecimal() and str(value).isdecimal() and int(raw) == int(value)):
                counts["matched"] += 1
            else:
                counts["conflict"] += 1
                issues.append(dict(type="original_access_conflict", field=field, string_id=link["string_id"],
                                   source_ref=ref, observed_value=raw, claimed_value=value,
                                   description="The source cell differs from the claimed value. Recheck its assignment."))
    return dict(unexplained_access_cells=missing, access_labels_matched=counts["row_match"],
                access_fields_matched=counts["matched"],
                access_fields_unverified=counts["unverified"], access_conflicts=counts["conflict"])
