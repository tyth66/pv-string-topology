"""Read native-word MPPT tables with column dividers in the PDF display frame."""

from collections import Counter, defaultdict
from itertools import pairwise
import re


def region_spec(region):
    access = region.get("access")
    if not isinstance(access, dict):
        raise ValueError("An access region needs an access table spec object.")
    spec = dict(access)
    if "page" in spec and spec["page"] != region["page"]:
        raise ValueError("The table must be on the classified page.")
    spec["page"] = region["page"]
    if "data_x_bounds_pt" not in spec:
        bounds = region.get("bounds")
        if bounds is None:
            raise ValueError("An access region needs bounds or access.data_x_bounds_pt.")
        spec["data_x_bounds_pt"] = [bounds[0], bounds[2]]
    missing = [key for key in ("row_tolerance_pt", "column_tolerance_pt") if key not in spec]
    if missing:
        raise ValueError(f"PDF access spec is missing {', '.join(missing)}.")
    return spec


def access_rows(table, source_id=None, region_id=None):
    rows = []
    for row in table["rows"]:
        entry = {"string_id": row["string_id"], "group_id": row["group_id"],
                 "inverter_id": row["group_id"], "mppt": row.get("mppt"), "terminal": row.get("terminal"),
                 "count": row.get("count"), "source_id": source_id, "region_id": region_id,
                 "source_ref": row["source_ref"], "label_source_ref": row["source_ref"],
                 "block_source_ref": row.get("access_block_ref")}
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


def clip_to_bounds(page, bounds):
    x0, y0, x1, y1 = bounds

    def covered(bbox):
        return x0 <= (bbox[0] + bbox[2]) / 2 <= x1 and y0 <= (bbox[1] + bbox[3]) / 2 <= y1

    def overlaps(bbox):
        return not (bbox[2] < x0 or x1 < bbox[0] or bbox[3] < y0 or y1 < bbox[1])

    return {**page, "words": [word for word in page["words"] if covered(word["bbox_pt"])],
            "paths": [path for path in page["paths"] if overlaps(path["bbox_pt"])]}


def read_page_access(drawing, spec, source_id=None, region_id=None, bounds=None):
    import pymupdf

    from inspect_source import pdf_page

    source = {"file": str(drawing), "source_id": source_id, "region_id": region_id}
    with pymupdf.open(drawing) as document:
        number = spec["page"]
        if not 1 <= number <= len(document):
            raise ValueError(f"Access-table page must be in 1..{len(document)}: {number}")
        page = pdf_page(document[number - 1], detailed=True)
    if bounds is not None:
        page = clip_to_bounds(page, bounds)
    table = parse_access_page(page, spec["data_x_bounds_pt"], spec["row_tolerance_pt"],
                              spec["column_tolerance_pt"], spec.get("inverter_id_pattern"),
                              spec.get("title", "逆变器接入表格"), source, spec.get("divider_fill"),
                              spec.get("divider_max_width_pt", 1.0))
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
                      source=None, divider_fill=None, divider_max_width_pt=1.0):
    low_x, high_x = data_x_bounds
    words = page["words"]
    divider = tuple(divider_fill) if divider_fill is not None else (0, 0, 0)
    dividers = [i[1] for path in page["paths"] if path["fill"] == divider
                for i in path["items"] if i[0] == "re"
                and 0 < i[1][2] - i[1][0] < divider_max_width_pt]
    starts = sorted({w["bbox_pt"][1] for w in words if w["text"] == title})
    inverter_label = re.compile(inverter_id_pattern) if inverter_id_pattern is not None else None
    inverters, mppt_inventory, rows, issues = [], [], [], []

    def center(word, axis):
        bbox = word["bbox_pt"]
        return (bbox[axis] + bbox[axis + 2]) / 2

    def ref(word):
        return {**(source or {}), "page": page["page"], "bbox": word["bbox_pt"], "coordinate_frame": "pdf_display_pt"}

    page_ref = {**(source or {}), "page": page["page"]}

    if not starts:
        issues.append({"description": f"PDF access-table header title {title!r} matches no word in the region; "
                                     "check the printed header and the region bounds, then use the exact header "
                                     "text in the spec.",
                       "configured_title": title, "source_ref": page_ref})

    for top, bottom in pairwise([*starts, page["display_bbox_pt"][3]]):
        section = [w for w in words if top - 0.15 <= w["bbox_pt"][1] < bottom - 0.15]
        headings = [word for word in section if word["text"] == "逆变器编号"]
        location = {**page_ref, "y_range_pt": [top, bottom]}
        if len(headings) == 1:
            heading, = headings
            left, _, right, base = heading["bbox_pt"]
            location.update(ref(heading))
            candidates = [word for word in section if word["bbox_pt"][1] > base
                          and left < center(word, 0) < right and word["text"] != "/"]
            valid = len(candidates) == 1 and (inverter_label is None or inverter_label.fullmatch(candidates[0]["text"]))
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
        mppt_headers = sorted((w for w in section if w["text"] == "MPPT编号"), key=lambda w: center(w, 1))
        for i, header in enumerate(mppt_headers):
            end = center(mppt_headers[i + 1], 1) if i + 1 < len(mppt_headers) else bottom
            below = [w for w in section if center(header, 1) < center(w, 1) < end]
            headers = {"MPPT编号": header}
            for heading in ("MPPT端子编号", "组串编号", "组串块数"):
                options = [w for w in below if w["text"] == heading]
                if len(options) == 1:
                    headers[heading] = options[0]
            if "组串编号" not in headers:
                issues.append({"description": "PDF access-table block has no unique string row heading; the parser expects stacked row labels (see vector-workflow.md).",
                               "source_ref": ref(header)})
                continue
            bands = {name: [w for w in section if low_x < center(w, 0) < high_x
                            and abs(center(w, 1) - center(h, 1)) <= row_tolerance]
                     for name, h in headers.items()}
            cells, clipped = [], []
            for item in bands["MPPT编号"]:
                if not re.fullmatch(r"MPPT[0-9]+", item["text"]):
                    continue
                mppt_inventory.append({"inverter_id": group, "mppt": item["text"], "source_ref": ref(item)})
                x, y = center(item, 0), center(item, 1)
                xs = {a for a, b, _, d in dividers if b < y < d}
                left = max((a for a in xs if a < x), default=None)
                right = min((a for a in xs if a > x), default=None)
                if left is not None and right is not None:
                    (cells if low_x < left and right < high_x else clipped).append((left, right, item))
            for tag in bands["组串编号"]:
                token = tag["text"]
                if token.isdecimal():
                    sid = f"{group}-{token}"
                elif token.startswith(f"{group}-") and token.removeprefix(f"{group}-").isdecimal():
                    sid = token
                else:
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
                for name, key in (("MPPT端子编号", "terminal"), ("组串块数", "count")):
                    options = [w for w in bands.get(name, []) if w["text"].isdecimal()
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
                rows.append(row)
    if not rows:
        issues.append({"description": "No supported PDF access-table entries found; check the row-label layout.", "source_ref": page_ref})
    return {"page": page["page"], "source_ref": page_ref, "inverters": inverters, "mppt_inventory": mppt_inventory,
            "rows": rows, "unresolved": issues}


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
