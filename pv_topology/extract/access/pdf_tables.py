"""Read native or outlined MPPT tables with column dividers in the PDF display frame."""
from typing import Any

from collections import Counter, defaultdict
from itertools import pairwise
import re

from pv_topology.extract.semantics import header_field as _header_field
from pv_topology.extract.semantics import is_count_value as _is_count_value
from pv_topology.extract.semantics import is_device_value as _is_device_value
from pv_topology.extract.semantics import is_mppt_value as _is_mppt_value
from pv_topology.extract.semantics import is_named_mppt_value as _is_named_mppt_value
from pv_topology.extract.semantics import is_terminal_value as _is_terminal_value
from pv_topology.extract.semantics import is_unused_marker as _is_unused_marker
from pv_topology.extract.semantics import resolve_profile
from pv_topology.extract.semantics import string_id_for as _string_id_for


# Pick up access regions that are a single embedded raster image. Such a scan
# has no native words to parse, so the reader explains the source type instead
# of blaming the configured header text.
RASTER_ACCESS_FRACTION = 0.25
ACCESS_ROW_DESCRIPTION_FIELDS = ("seq", "location", "inverter_capacity_kw")
NATIVE_ACCESS_TITLES = ("逆变器接入表格", "直流配置表", "光伏发电侧电气连接图", "直流侧系统图", "组串接入表",
                        "inverter connection table", "dc configuration table", "string access table",
                        "string connection table", "pv electrical connection", "dc string diagram", "dc system diagram")
NATIVE_ACCESS_TOLERANCES = ((1.0, 3.0), (2.0, 4.0), (4.0, 8.0), (6.0, 8.0))


def raster_region_fraction(page, bounds):
    """Return the largest embedded-image coverage of a display-frame region, in 0..1."""
    import pymupdf

    x0, y0, x1, y1 = bounds
    area = (x1 - x0) * (y1 - y0)
    if area <= 0:
        return 0.0
    rotation = page.rotation_matrix
    fraction = 0.0
    for image in page.get_image_info():
        box = pymupdf.Rect(image["bbox"]) * rotation
        width = min(box.x1, x1) - max(box.x0, x0)
        height = min(box.y1, y1) - max(box.y0, y0)
        if width > 0 and height > 0:
            fraction = max(fraction, width * height / area)
    return fraction


def region_spec(region):
    access = region.get("access")
    if not isinstance(access, dict):
        raise ValueError("An access region needs an access table spec object.")
    spec = dict(access)
    if "page" in spec and spec["page"] != region["page"]:
        raise ValueError("The table must be on the classified page.")
    spec["page"] = region["page"]
    if spec.get("raster_table") is True or spec.get("stroked_table") is True:
        return spec
    if "data_x_bounds_pt" not in spec:
        bounds = region.get("bounds")
        if bounds is None:
            raise ValueError("An access region needs bounds or access.data_x_bounds_pt.")
        spec["data_x_bounds_pt"] = [bounds[0], bounds[2]]
    missing = [key for key in ("row_tolerance_pt", "column_tolerance_pt") if key not in spec]
    if missing:
        raise ValueError(f"PDF access spec is missing {', '.join(missing)}.")
    return spec


def explicit_access_rows(region):
    """Return transcribed rows from a PDF region, or None when the native-table spec is used."""
    access = region.get("access")
    if not isinstance(access, dict) or "rows" not in access:
        return None
    if "page" not in region:
        raise ValueError("Explicit access rows are only supported on a PDF page.")
    page = region["page"]
    bounds = region.get("bounds")
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise ValueError("An explicit access table needs region bounds.")
    if "source" in access:
        raise ValueError("Region access must not name another document; pass that drawing as the source.")
    rows = access["rows"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("access.rows must be a non-empty array.")

    def reference(value, field, allow_cover=False):
        if not isinstance(value, dict):
            raise ValueError(f"{field} must be an object copied from view_unit.")
        if value.get("page") != page:
            raise ValueError(f"{field}.page must equal the access region page {page}.")
        if value.get("coordinate_frame") != "pdf_display_pt":
            raise ValueError(f"{field}.coordinate_frame must be 'pdf_display_pt'.")
        if value.get("source_id") not in (None, region.get("source_id")):
            raise ValueError(f"{field}.source_id must match the access region source.")
        if value.get("unit_id") not in (None, region.get("unit_id")):
            raise ValueError(f"{field}.unit_id must match the access region unit.")
        bbox = value.get("bbox")
        if (not isinstance(bbox, (list, tuple)) or len(bbox) != 4
                or not all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in bbox)
                or bbox[0] >= bbox[2] or bbox[1] >= bbox[3]):
            raise ValueError(f"{field}.bbox must be [x0, y0, x1, y1].")
        inside = (bounds[0] <= bbox[0] and bounds[1] <= bbox[1]
                  and bbox[2] <= bounds[2] and bbox[3] <= bounds[3])
        covers = (bbox[0] <= bounds[0] and bbox[1] <= bounds[1]
                  and bbox[2] >= bounds[2] and bbox[3] >= bounds[3])
        if not (inside or (allow_cover and covers)):
            if allow_cover:
                raise ValueError(f"{field}.bbox must stay inside the access region bounds or fully cover them.")
            raise ValueError(f"{field}.bbox must stay inside the access region bounds.")
        return dict(value)

    def text(item, field):
        value = item.get(field)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Each explicit access row needs a non-empty {field}.")
        return value

    # One non-overlay view of the table region can vouch for every transcribed
    # row, so the caller states the location once instead of once per row. A row
    # may still carry its own source_ref when the caller zoomed that row.
    default_ref = access.get("source_ref")
    default_ref = (reference(default_ref, "access.source_ref", allow_cover=True)
                   if default_ref is not None else None)

    parsed: list[Any] = []
    inverters: dict[Any, Any] = {}
    inventory: dict[Any, Any] = {}
    allowed = {"string_id", "group_id", "inverter_id", "mppt", "terminal", "count", "source_ref",
               "blank", "reserved",
               *ACCESS_ROW_DESCRIPTION_FIELDS}
    columns = access.get("columns")
    if columns is not None:
        if not isinstance(columns, list) or not columns or any(not isinstance(name, str) for name in columns):
            raise ValueError("access.columns must be a non-empty array of field names.")
        if repeated := sorted(name for name, count in Counter(columns).items() if count > 1):
            raise ValueError(f"access.columns repeats {repeated}.")
        if unknown := sorted(set(columns) - allowed):
            raise ValueError(f"Unsupported access.columns {unknown}; use only {sorted(allowed)}.")
        if missing := [name for name in ("group_id", "mppt", "terminal") if name not in columns]:
            raise ValueError(f"access.columns needs the required fields {missing}.")

    def cells(item):
        if columns is None:
            if not isinstance(item, dict):
                raise ValueError("Each explicit access row must be an object.")
            return item
        if not isinstance(item, list) or len(item) != len(columns):
            raise ValueError(f"Each compact access row needs {len(columns)} values matching access.columns {columns}.")
        return dict(zip(columns, item, strict=True))

    for item in rows:
        item = cells(item)
        if unknown := sorted(set(item) - allowed):
            raise ValueError(f"Unsupported explicit access row fields {unknown}; use only source_ref for cells.")
        group_id = text(item, "group_id")
        string_id = item.get("string_id")
        if string_id is not None and not isinstance(string_id, str):
            raise ValueError("string_id must be a string, or omitted for a blank or reserved row.")
        has_string = isinstance(string_id, str) and bool(string_id.strip())
        if not has_string:
            string_id = None
        blank, reserved = item.get("blank"), item.get("reserved")
        for field, value in (("blank", blank), ("reserved", reserved)):
            if value is not None and not isinstance(value, bool):
                raise ValueError(f"{field} must be a boolean when provided.")
        if has_string and (blank is True or reserved is True):
            field = "blank" if blank is True else "reserved"
            raise ValueError(f"A row with string_id cannot also set {field}=true.")
        if blank is True and reserved is True:
            raise ValueError("An access row cannot be both blank and reserved.")
        if not has_string and blank is False and reserved is not True:
            raise ValueError("A row without string_id cannot set blank=false; omit blank or set reserved=true.")
        empty = not has_string
        mppt, terminal = text(item, "mppt"), text(item, "terminal")
        inverter_id = item.get("inverter_id")
        if inverter_id is not None and (not isinstance(inverter_id, str) or not inverter_id.strip()):
            raise ValueError("inverter_id must be a non-empty string when provided.")
        count = item.get("count")
        if isinstance(count, str) and re.fullmatch(r"[0-9]+", count):
            count = int(count)
        if empty and count is not None and (not isinstance(count, int) or isinstance(count, bool) or count != 0):
            raise ValueError("A blank or reserved row counts zero components; omit count or give 0.")
        if not empty and count is not None and (not isinstance(count, int) or isinstance(count, bool) or count < 1):
            raise ValueError("count must be a positive integer when provided.")
        if "source_ref" in item:
            raw_ref = item["source_ref"]
            if raw_ref is None:
                raise ValueError("Give each explicit access row a source_ref, or one source_ref on the access region.")
            source_ref = reference(raw_ref, "source_ref")
        elif default_ref is not None:
            source_ref = dict(default_ref)
        else:
            raise ValueError("Give each explicit access row a source_ref, or one source_ref on the access region.")
        row = {"string_id": string_id, "group_id": group_id, "mppt": mppt, "terminal": terminal,
               "count": count, "source_ref": source_ref, "mppt_source_ref": source_ref,
               "terminal_source_ref": source_ref, "count_source_ref": source_ref}
        for field in ACCESS_ROW_DESCRIPTION_FIELDS:
            if field not in item:
                continue
            value = item[field]
            if value is not None and (not isinstance(value, (str, int, float)) or isinstance(value, bool)):
                raise ValueError(f"{field} must be a scalar original value.")
            row[field] = value
        if empty:
            # A no-string visual row is a blank source slot unless explicitly reserved.
            if reserved is True:
                row["reserved"] = True
            else:
                row["blank"] = True
        if inverter_id is not None:
            row["inverter_id"] = inverter_id
        parsed.append(row)

        inverter_id = inverter_id or group_id
        previous = inverters.setdefault(group_id, {"group_id": group_id, "inverter_id": inverter_id,
                                                  "source_refs": []})
        if previous["inverter_id"] != inverter_id:
            raise ValueError(f"Inverter group {group_id!r} names more than one inverter_id.")
        previous["source_refs"].append(source_ref)
        inventory.setdefault((inverter_id, mppt), {"inverter_id": inverter_id, "mppt": mppt,
                                                   "source_ref": source_ref})
    return {"page": page, "rows": parsed, "inverters": list(inverters.values()),
            "mppt_inventory": list(inventory.values()), "unresolved": []}


def access_rows(table, source_id=None, region_id=None):
    rows = []
    for row in table["rows"]:
        entry = {"string_id": row["string_id"], "group_id": row["group_id"],
                 "inverter_id": row.get("inverter_id") or row["group_id"],
                 "mppt": row.get("mppt"), "terminal": row.get("terminal"),
                 "count": row.get("count"), "source_id": source_id, "region_id": region_id,
                 "source_ref": row["source_ref"], "label_source_ref": row["source_ref"],
                 "block_source_ref": row.get("access_block_ref")}
        if row.get("reserved"):
            entry["reserved"] = True
        if row.get("blank"):
            entry["blank"] = True
        if row.get("access_column_mismatch"):
            entry["access_column_mismatch"] = list(row["access_column_mismatch"])
        entry.update({field: row[field] for field in ACCESS_ROW_DESCRIPTION_FIELDS if field in row})
        for field, key in (("mppt", "mppt_source_ref"), ("terminal", "terminal_source_ref"),
                           ("count", "count_source_ref")):
            if key in row:
                entry[key] = row[key]
        candidates = [{"field": "terminal", "value": item["terminal"], "source_ref": item["terminal_source_ref"]}
                      for item in row.get("terminal_candidates") or []]
        if candidates:
            entry["candidates"] = candidates
        rows.append(entry)
    return rows


def access_page(page):
    if page["words"]:
        return page
    from .outline_words import outline_access_words

    return {**page, "words": outline_access_words(page["paths"])}


def clip_to_bounds(page, bounds):
    x0, y0, x1, y1 = bounds

    def covered(bbox):
        return x0 <= (bbox[0] + bbox[2]) / 2 <= x1 and y0 <= (bbox[1] + bbox[3]) / 2 <= y1

    def overlaps(bbox):
        return not (bbox[2] < x0 or x1 < bbox[0] or bbox[3] < y0 or y1 < bbox[1])

    return {**page, "words": [word for word in page["words"] if covered(word["bbox_pt"])],
            "paths": [path for path in page["paths"] if overlaps(path["bbox_pt"])]}


def raster_page_access(drawing, page, source_id, region_id=None, unit_id=None):
    from pv_topology.extract.sources import load_raster_table

    table = load_raster_table(drawing, page)
    if not table:
        return None
    scope = {k: v for k, v in dict(source_id=source_id, region_id=region_id, unit_id=unit_id).items()
             if v is not None}

    def attach_scope(item):
        if isinstance(item, dict):
            if "bbox" in item and item.get("page") == page:
                item.update(scope)
            else:
                for value in item.values():
                    attach_scope(value)
        elif isinstance(item, list):
            for entry in item:
                attach_scope(entry)

    attach_scope(table)
    table.update(scope)
    return table


def read_page_access(drawing, spec, source_id=None, region_id=None, bounds=None, *, semantics=None, unit_id=None):
    import pymupdf

    from pv_topology.extract.sources import _load_pdf_page_readonly, evidence_path

    source = {"file": evidence_path(drawing), "source_id": source_id, "region_id": region_id}
    with pymupdf.open(drawing) as document:
        number = spec["page"]
        if not 1 <= number <= len(document):
            raise ValueError(f"Access-table page must be in 1..{len(document)}: {number}")
        target = document[number - 1]
        if spec.get("raster_table") is True:
            if bounds is not None and not pymupdf.Rect(bounds).contains(target.rect):
                raise ValueError("Raster access tables require the whole original page")
            table = raster_page_access(drawing, number, source_id, region_id, unit_id)
            if not table:
                raise ValueError(f"No readable raster access table on page {number}")
            return table
        page = access_page(_load_pdf_page_readonly(drawing, number, detailed=True))
        region = list(bounds) if bounds is not None else page["display_bbox_pt"]
        raster = raster_region_fraction(target, region)
    if bounds is not None:
        page = clip_to_bounds(page, bounds)
    if spec.get("stroked_table") is True:
        from .stroked_tables import combine_stroked_tables, read_stroked_access_tables

        if unit_id is not None:
            source["unit_id"] = unit_id
        tables = read_stroked_access_tables(page, bounds=region, semantics=semantics, source=source)
        table = combine_stroked_tables(tables, number, source)
        if table is None:
            raise ValueError(f"No readable outlined access table on page {number}")
        table.update(source_id=source_id, region_id=region_id)
        return table
    table = parse_access_page(page, spec["data_x_bounds_pt"], spec["row_tolerance_pt"],
                              spec["column_tolerance_pt"], spec.get("inverter_id_pattern"),
                              spec.get("title", "逆变器接入表格"), source, spec.get("divider_fill"),
                              spec.get("divider_max_width_pt", 1.0), raster=raster, semantics=semantics)
    table.update(source_id=source_id, region_id=region_id)
    return table


def pdf_access_specs(config):
    if "access_tables" in config:
        if "access_table" in config:
            raise ValueError("Use access_tables or access_table, not both.")
        specs = config["access_tables"]
        if not isinstance(specs, list):
            raise ValueError("calibration.access_tables must be an array")
        return specs
    return [config["access_table"]] if "access_table" in config else []


def parse_access_page(page, data_x_bounds, row_tolerance, column_tolerance, inverter_id_pattern, title,
                      source=None, divider_fill=None, divider_max_width_pt=1.0, raster=None, *, semantics=None):
    semantics = resolve_profile(semantics)
    low_x, high_x = data_x_bounds
    words = page["words"]
    divider = tuple(divider_fill) if divider_fill is not None else (0, 0, 0)
    dividers = [i[1] for path in page["paths"] if path["fill"] == divider
                for i in path["items"] if i[0] == "re"
                and 0 < i[1][2] - i[1][0] < divider_max_width_pt]
    starts = sorted({w["bbox_pt"][1] for w in words if title is not None and w["text"] == title})
    if title is None:
        starts = [page["display_bbox_pt"][1]]
    inverter_label = re.compile(inverter_id_pattern) if inverter_id_pattern is not None else None
    inverters, mppt_inventory, rows, issues = [], [], [], []
    terminals = []

    def center(word, axis):
        bbox = word["bbox_pt"]
        return (bbox[axis] + bbox[axis + 2]) / 2

    def ref(word):
        return {**(source or {}), "page": page["page"], "bbox": word["bbox_pt"], "coordinate_frame": "pdf_display_pt",
                **({"seqnos": word["seqnos"]} if "seqnos" in word else {})}

    page_ref = {**(source or {}), "page": page["page"]}

    raster_hit = raster is not None and raster >= RASTER_ACCESS_FRACTION
    raster_note = None
    if raster_hit:
        raster_note = {"description": f"PDF access region is {raster:.0%} covered by an embedded image and produced "
                                      "no native access-table rows. If the table is printed as an image, view the "
                                      "region without overlay and transcribe its visible rows through this region's "
                                      "access.rows, reusing the non-overlay view_unit source_ref; otherwise re-check "
                                      "the header text and region bounds.",
                       "reason": "pdf_access_raster_region", "raster_fraction": round(raster, 3),
                       "source_ref": page_ref}

    if not starts and not raster_hit:
        issues.append({"description": f"PDF access-table header title {title!r} matches no word in the region; "
                                     "check the printed header and the region bounds, then use the exact header "
                                     "text in the spec.",
                       "configured_title": title, "source_ref": page_ref})

    for top, bottom in pairwise([*starts, page["display_bbox_pt"][3]]):
        section = [w for w in words if top - 0.15 <= w["bbox_pt"][1] < bottom - 0.15]
        headings = [word for word in section if _header_field(word["text"], semantics) == "inverter"]
        location = {**page_ref, "y_range_pt": [top, bottom]}
        if len(headings) == 1:
            heading, = headings
            left, _, right, base = heading["bbox_pt"]
            location.update(ref(heading))
            candidates = [word for word in section if word["bbox_pt"][1] > base
                          and left < center(word, 0) < right and word["text"] != "/"
                          and _header_field(word["text"], semantics) is None]
            if not candidates and title is None:
                candidates = [word for word in section if word["text"] != "/"
                              and _is_device_value(word["text"])]
            valid = len(candidates) == 1 and (inverter_label is None or inverter_label.fullmatch(candidates[0]["text"]))
            if valid and "seqnos" in candidates[0]:
                valid = bool(re.fullmatch(r"[A-Z]+[0-9]+", candidates[0]["text"]))
        else:
            candidates = [word for word in section if inverter_label and inverter_label.fullmatch(word["text"])]
            valid = not headings and len({word["text"] for word in candidates}) == 1
        if not valid:
            issues.append({"description": "Check the inverter number column and any configured inverter_id_pattern.",
                           "source_ref": location, "inverter_id_pattern": inverter_id_pattern,
                           "candidates": [{"value": word["text"], "source_ref": ref(word)} for word in candidates]})
            continue
        group = candidates[0]["text"]
        inverters.append({"inverter_id": group, "source_refs": [ref(word) for word in candidates]})
        mppt_headers = sorted((w for w in section if _header_field(w["text"], semantics) == "mppt"),
                              key=lambda w: center(w, 1))
        for i, header in enumerate(mppt_headers):
            end = center(mppt_headers[i + 1], 1) if i + 1 < len(mppt_headers) else bottom
            below = [w for w in section if center(header, 1) < center(w, 1) < end]
            headers = {"mppt": header}
            for field in ("terminal", "string", "count"):
                options = [w for w in below if _header_field(w["text"], semantics) == field]
                if len(options) == 1:
                    headers[field] = options[0]
            if "string" not in headers:
                issues.append({"description": "PDF access-table block has no unique string row heading; the parser expects stacked row labels.",
                               "source_ref": ref(header)})
                continue
            bands = {name: [w for w in section if low_x < center(w, 0) < high_x
                            and abs(center(w, 1) - center(h, 1)) <= row_tolerance]
                     for name, h in headers.items()}
            cells: list[Any] = []
            clipped: list[Any] = []
            for item in bands["mppt"]:
                if not _is_mppt_value(item["text"], semantics):
                    continue
                if _is_named_mppt_value(item["text"], semantics):
                    mppt_inventory.append({"inverter_id": group, "mppt": item["text"], "source_ref": ref(item)})
                x, y = center(item, 0), center(item, 1)
                xs = {a for a, b, _, d in dividers if b < y < d}
                left = max((a for a in xs if a < x), default=None)
                right = min((a for a in xs if a > x), default=None)
                if left is not None and right is not None:
                    (cells if low_x < left and right < high_x else clipped).append((left, right, item))
            # A slash represents a free numbered input only in a populated, intact grid.
            count_row = bands.get("count", [])
            populated = any(_string_id_for(tag["text"], group, semantics) is not None
                            and any(_is_count_value(value["text"])
                                    and abs(center(value, 0) - center(tag, 0)) <= column_tolerance
                                    for value in count_row) for tag in bands["string"])
            for word in bands.get("terminal", []):
                if not _is_terminal_value(word["text"], semantics):
                    continue
                x = center(word, 0)
                parents = [item for left, right, item in cells if left < x < right]
                if len(parents) != 1:
                    continue
                if not (word["text"].isdecimal() and _is_named_mppt_value(parents[0]["text"], semantics)):
                    continue
                labels = [w for w in bands["string"] if abs(center(w, 0) - x) <= column_tolerance]
                entry = {"inverter_id": group, "mppt": parents[0]["text"], "terminal": word["text"],
                         "source_ref": ref(word), "usage_status": "unknown"}
                if len(labels) == 1:
                    tag, = labels
                    text = tag["text"]
                    if _is_unused_marker(text):
                        entry["usage_status"] = "unused"
                    elif _string_id_for(text, group, semantics) is not None:
                        entry["usage_status"] = "used"
                    elif text in {"/", "／"} and populated:
                        y = center(headers["count"], 1)
                        cuts = [a for a, b, _, d in dividers if b < center(word, 1) < y < d and low_x < a < high_x]
                        left = max((a for a in cuts if a < x), default=None)
                        right = min((a for a in cuts if a > x), default=None)
                        if left is not None and right is not None:
                            top_y = word["bbox_pt"][1]
                            bottom_y = headers["count"]["bbox_pt"][3]
                            occupied = any(w != word and w != tag and left < center(w, 0) < right
                                           and top_y <= center(w, 1) <= bottom_y for w in below)
                            if not occupied and left < center(tag, 0) < right:
                                entry["usage_status"] = "unused"
                                entry["usage_source_ref"] = {**ref(tag), "bbox": [
                                    left, top_y, right, bottom_y]}
                    if entry["usage_status"] == "unused":
                        entry.setdefault("usage_source_ref", ref(tag))
                        entry["usage_marker"] = text
                terminals.append(entry)
            for tag in bands["string"]:
                token = tag["text"]
                sid = _string_id_for(token, group, semantics)
                if sid is None:
                    if ("seqnos" in tag and not _is_unused_marker(token) and token not in {"/", "／"}
                            and any(left < center(tag, 0) < right for left, right, _ in cells)):
                        issues.append({"reason": "outline_access_code_review", "source_ref": ref(tag),
                                       "group_id": group, "observed_code": token,
                                       "description": "Check the outlined string code and its inverter heading."})
                    continue
                x = center(tag, 0)
                mppt = [item for left, right, item in cells if left < x < right]
                if len(mppt) != 1:
                    outside = [{"mppt": item["text"], "source_ref": ref(item), "divider_x_pt": [left, right]}
                               for left, right, item in clipped if left < x < right]
                    issues.append({"description": "PDF access-table string has no unique MPPT cell.",
                                   "string_id": sid, "source_ref": ref(tag), "data_x_bounds_pt": data_x_bounds,
                                   "candidate_cells_outside_configured_bounds": outside})
                    continue
                row = {"string_id": sid, "group_id": group, "mppt": mppt[0]["text"],
                       "source_ref": ref(tag), "mppt_source_ref": ref(mppt[0]), "access_block_ref": ref(header)}
                for key in ("terminal", "count"):
                    options = [w for w in bands.get(key, []) if (
                        (key == "terminal" and _is_terminal_value(w["text"], semantics))
                        or (key == "count" and _is_count_value(w["text"])))
                               and abs(center(w, 0) - x) <= column_tolerance]
                    if len(options) == 1:
                        word, = options
                        row[key] = int(word["text"]) if key == "count" else word["text"]
                        row[f"{key}_source_ref"] = ref(word)
                    elif len(options) > 1:
                        if key == "terminal" and len({word["text"] for word in options}) > 1:
                            row["terminal_candidates"] = [
                                {"terminal": word["text"], "terminal_source_ref": ref(word)} for word in options]
                        else:
                            issues.append({"description": f"PDF access-table string has ambiguous {key} values.",
                                           "string_id": sid, "source_ref": ref(tag), "candidates": list(map(ref, options))})
                mismatch = []
                if not _is_named_mppt_value(row.get("mppt") or "", semantics):
                    mismatch.append("mppt")
                if "terminal" in row and not _is_terminal_value(row["terminal"], semantics):
                    mismatch.append("terminal")
                if mismatch:
                    row["access_column_mismatch"] = mismatch
                rows.append(row)
    if not rows:
        issues.append(raster_note or {"description": "No supported PDF access-table entries found; check the row-label layout.",
                                      "source_ref": page_ref})
    return {"page": page["page"], "source_ref": page_ref, "inverters": inverters, "mppt_inventory": mppt_inventory,
            "terminal_inventory": terminals, "rows": rows, "unresolved": issues}


def native_access_search(page, bounds, *, include_mppt_gap_candidates=False, semantics=None):
    """Search known titles, then fall back to the table's semantic column structure."""
    from pv_topology.extract.access import native_access_conflict

    semantics = resolve_profile(semantics)
    clipped = clip_to_bounds(access_page(page), bounds)
    from .stroked_tables import combine_stroked_tables, read_stroked_access_tables

    stroked_tables = read_stroked_access_tables(clipped, bounds=bounds, semantics=semantics)
    stroked = combine_stroked_tables(stroked_tables, clipped["page"])
    if stroked is not None and stroked["rows"]:
        return {
            "access": {"stroked_table": True, "title": None, "data_x_bounds_pt": [bounds[0], bounds[2]],
                       "row_tolerance_pt": 1.0, "column_tolerance_pt": 1.0},
            "parsed": stroked, "rows": stroked["rows"], "title_found": False,
            "word_count": len(clipped["words"]), "titles_searched": 0, "tolerances_searched": 0,
        }
    data_x_bounds = [bounds[0], bounds[2]]
    best = None
    best_gap = None
    page_text = " ".join(word["text"] for word in clipped["words"])
    title_found = any(alias.replace(" ", "") in re.sub(r"\s+", "", page_text).casefold()
                      for alias in semantics.access_titles)
    titles = [title for title in semantics.access_titles
              if any(word["text"] == title for word in clipped["words"])]
    if not titles:
        titles = [None]
    elif any(_header_field(word["text"], semantics) for word in clipped["words"]):
        titles.append(None)
    for title in titles:
        matched = title is not None and any(word["text"] == title for word in clipped["words"])
        for row_tolerance, column_tolerance in NATIVE_ACCESS_TOLERANCES:
            try:
                parsed = parse_access_page(
                    clipped, data_x_bounds, row_tolerance, column_tolerance, None, title,
                    semantics=semantics)
            except (ValueError, KeyError, TypeError):
                continue
            rows = parsed.get("rows") or []
            unresolved = parsed.get("unresolved") or []
            access = {"title": title, "row_tolerance_pt": row_tolerance,
                      "column_tolerance_pt": column_tolerance, "data_x_bounds_pt": data_x_bounds}
            if rows:
                conflict = native_access_conflict(rows)
                conflicts = 0 if conflict is None else conflict["compound_strings"]
                score: tuple[Any, ...] = (conflict is None, -conflicts, -len(unresolved), len(rows))
                if best is None or score > best["score"]:
                    best = {"score": score, "access": access, "parsed": parsed, "rows": rows}
            elif include_mppt_gap_candidates and matched:
                gaps = sum("candidate_cells_outside_configured_bounds" in issue for issue in unresolved)
                if gaps:
                    score = (gaps, -(len(unresolved) - gaps), -len(unresolved))
                    if best_gap is None or score > best_gap["score"]:
                        best_gap = {"score": score, "access": access, "parsed": parsed, "rows": rows}
    chosen = best or best_gap
    return {
        "access": chosen["access"] if chosen else None,
        "parsed": chosen["parsed"] if chosen else None,
        "rows": chosen["rows"] if chosen else [],
        "title_found": title_found,
        "word_count": len(clipped["words"]),
        "titles_searched": len(titles),
        "tolerances_searched": len(NATIVE_ACCESS_TOLERANCES),
    }


def attach_pdf_access(manifest, access):
    tables = access if isinstance(access, list) else [access]
    manifest["source"]["access_table_pages"] = [table.get("source_ref", {"page": table["page"]})
                                                for table in tables]
    if len(tables) == 1:
        manifest["source"]["access_table_page"] = tables[0]["page"]
    rows = []
    for table in tables:
        for entry in table.get("inverters", []):
            manifest["source"].setdefault("inverter_groups", []).append(
                {**entry, "group_id": entry["inverter_id"]})
        if table.get("mppt_inventory"):
            manifest["source"].setdefault("mppt_inventory", []).extend(table["mppt_inventory"])
        manifest["unresolved"].extend(table["unresolved"])
        rows.extend(table["rows"])
    by_string, by_group = defaultdict(list), defaultdict(list)
    for row in rows:
        by_string[row["string_id"]].append(row)
        by_group[row["group_id"]].append(row)
    plan_uses = Counter(label["string_id"].split("@", 1)[0] for label in manifest["labels"])
    traced_counts = {route["string_id"]: len(route["ordered_module_ids"])
                     for route in manifest.get("routes", []) if "ordered_module_ids" in route}
    label_matches = []
    for label in manifest["labels"]:
        sid = label["string_id"].split("@", 1)[0]
        group = label["group_id"]
        plan = label.get("electrical_assignment")
        candidates = by_string[sid]
        if not candidates and plan is None:
            continue
        claims = label.get("count_claims", [])
        plan_count = claims[0]["count"] if claims else label.get("expected_count")
        plan_mppt = plan["mppt"] if plan is not None else None
        exact = [r for r in candidates if r["group_id"] == group and (plan_mppt is None or r["mppt"] == plan_mppt)]
        if len(exact) > 1 and plan_count is not None:
            exact = [r for r in exact if r.get("count") in (None, plan_count)]
        alternatives = []
        if plan_mppt is not None and (len(exact) != 1 or plan_uses[sid] != 1):
            alternatives = [r for r in by_group[group] if r["mppt"] == plan_mppt
                            and (plan_count is None or r.get("count") in (None, plan_count))]
        if not candidates and not alternatives:
            manifest["unresolved"].append({"description": "PDF plan string has no corresponding access-table row.",
                                           "string_id": label["string_id"], "source_ref": label["source_ref"]})
            continue
        label_matches.append((label, sid, plan_count, exact, alternatives))

    # Reserve compatible exact-ID rows before considering any misnumbered rows.
    exact_uses = Counter(id(row) for _, _, _, exact, _ in label_matches for row in exact)
    fallback_uses = Counter(id(row) for _, _, _, exact, alternatives in label_matches if not exact
                            for row in alternatives if id(row) not in exact_uses)
    reported_rows = set()
    for label, sid, plan_count, exact, alternatives in label_matches:
        matches = exact or [r for r in alternatives if id(r) not in exact_uses]
        plan = label.setdefault("electrical_assignment", {"claims": []})
        if exact:
            unique = len(exact) == 1 and exact_uses[id(exact[0])] == 1
        else:
            unique = (len(matches) == 1 and plan_uses[sid] == 1 and fallback_uses[id(matches[0])] == 1
                      and plan_count is not None and matches[0].get("count") == plan_count)
        shared_mppt = (len(exact) > 1 and all(exact_uses[id(row)] == 1 for row in exact)
                       and len({row["mppt"] for row in exact}) == 1)
        if unique or shared_mppt:
            terminals = {row["terminal"] for row in matches if row.get("terminal") is not None}
            terminals.update(candidate["terminal"] for row in matches for candidate in row.get("terminal_candidates", []))
            plan.update(status="confirmed", mppt=matches[0]["mppt"],
                        terminal=next(iter(terminals)) if len(terminals) == 1 else None)
            counted = [row for row in matches if "count" in row]
            if counted:
                counts = {row["count"] for row in counted}
                label.setdefault("count_claims", []).extend(
                    {"count": row["count"], "source_ref": row["count_source_ref"]} for row in counted)
                traced_count = traced_counts.get(label["string_id"])
                comparison = [n for n in (plan_count, traced_count) if n is not None]
                if len(counts) > 1 or any(n not in counts for n in comparison):
                    label["expected_count"] = None
                    manifest["unresolved"].append({
                        "description": "PDF access-table counts disagree with each other, the plan, or the traced count.",
                        "reason": "pdf_access_count_conflict", "string_id": label["string_id"],
                        "source_refs": [row["count_source_ref"] for row in counted],
                        "candidate_counts": sorted(counts), "declared_count": next(iter(counts)) if len(counts) == 1 else None,
                        "plan_count": plan_count, "traced_count": traced_count,
                    })
                elif comparison:
                    label["expected_count"] = next(iter(counts))
        else:
            matches = by_string[sid] + [r for r in alternatives if r["string_id"] != sid]
            plan.update(status="conflict", mppt=None, terminal=None)
            manifest["unresolved"].append({"description": "PDF plan and access-table claims do not uniquely agree.",
                                           "string_id": label["string_id"], "source_ref": label["source_ref"],
                                           "access_table_candidates": matches})
        for row in matches:
            reported_rows.add(id(row))
            claim = {key: row[key] for key in (
                "string_id", "mppt", "terminal", "source_ref", "mppt_source_ref", "terminal_source_ref", "access_block_ref",
            ) if key in row}
            if candidates := row.get("terminal_candidates"):
                plan["claims"].extend({**claim, **candidate} for candidate in candidates)
            else:
                plan["claims"].append(claim)
    for row in rows:
        if id(row) not in reported_rows:
            manifest["unresolved"].append({"description": "PDF access-table row has no matched plan claim.",
                                           "string_id": row["string_id"], "source_ref": row["source_ref"]})
