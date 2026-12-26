"""Read the access table of one page or layout region and match it to extracted strings."""
from typing import Any

from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path

from pv_topology.extract.access.pdf_tables import access_rows as pdf_access_rows
from pv_topology.extract.access.pdf_tables import explicit_access_rows
from pv_topology.extract.access.pdf_tables import read_page_access
from pv_topology.extract.access.pdf_tables import region_spec
from pv_topology.extract.semantics import header_field, is_device_value, resolve_profile
from pv_topology.contracts.strings import base_string_id as _base_string_id, match_key as _match_key


FIELDS = {"inverter_id": "inverter", "mppt": "mppt", "terminal": "terminal"}
CANDIDATES = {"inverter_id": "candidate_inverter_ids", "mppt": "candidate_mppts",
              "terminal": "candidate_terminals"}
def _first_word(value):
    if not isinstance(value, str):
        return None
    words = value.split()
    return words[0] if words else None


def _marked_group(label, candidates):
    groups = {row.get("group_id") for row in candidates if row.get("group_id")}
    label_groups = groups.intersection(
        {_first_word(label.get("label_text")), _first_word(label.get("string_id"))})
    row_groups = {
        row.get("group_id") for row in candidates
        if row.get("group_id") and _first_word(row.get("string_id")) == row.get("group_id")
    }
    markers = set()
    if len(label_groups) == 1:
        markers.add(next(iter(label_groups)))
    if len(row_groups) == 1:
        markers.add(next(iter(row_groups)))
    return next(iter(markers)) if len(markers) == 1 else None


def _count_disagrees(label, group, candidates, printed):
    direct = {value for value in (printed, label.get("expected_count")) if value is not None}
    if not direct and label.get("count_claims"):
        direct = {label["count_claims"][0].get("count")} - {None}
    if not direct:
        return False
    counts = {row.get("count") for row in candidates
              if row.get("group_id") == group and row.get("count") is not None}
    return bool(counts) and any(count not in direct for count in counts)


def _group_ids(rows):
    return sorted({row.get("group_id") for row in rows if row.get("group_id")})


def _region_id_for(rows):
    regions = {row.get("region_id") for row in rows if row.get("region_id")}
    return next(iter(regions)) if len(regions) == 1 else None


def _row_identity(rows):
    return [{"row_id": row.get("row_id"), "group_id": row.get("group_id"),
             "string_id": row.get("string_id"), "region_id": row.get("region_id"),
             "source_ref": row.get("source_ref")}
            for row in sorted(rows, key=lambda item: item.get("row_id") or "")]


def _multi_group_issue_fields(rows):
    group_ids = _group_ids(rows)
    if len(group_ids) < 2:
        return {}
    return {"region_id": _region_id_for(rows), "group_ids": group_ids, "rows": _row_identity(rows)}


def _access_string_id(label):
    if label.get("equipment_zone"):
        return label["string_id"]
    return label.get("original_string_id") or label["string_id"]


def _label_base(label):
    return _base_string_id(_access_string_id(label))


def _region_ref(region):
    ref = {key: region[key] for key in ("source_id", "region_id", "unit_id", "page", "layout")
           if region.get(key) is not None}
    ref["coordinate_frame"] = "pdf_display_pt" if "page" in ref else "drawing_xy"
    if region.get("bounds"):
        ref["bbox"] = list(region["bounds"])
    return ref


def _read_page_region(drawing, region, semantics=None):
    source_id, region_id = region.get("source_id"), region.get("region_id")
    if (region.get("access") or {}).get("rows") is not None:
        table = explicit_access_rows(region)
    else:
        spec = region_spec(region)
        table = read_page_access(drawing, spec, source_id, region_id, region.get("bounds"), semantics=semantics,
                                 unit_id=region.get("unit_id"))
    rows = pdf_access_rows(table, source_id, region_id)
    inverters = [{"group_id": entry.get("group_id") or entry["inverter_id"],
                  "inverter_id": entry["inverter_id"],
                  "source_ref": entry["source_refs"][0]} for entry in table.get("inverters") or []]
    inventory = [{**entry, "source_id": source_id, "region_id": region_id}
                 for entry in table.get("mppt_inventory") or []]
    unresolved = [{**issue, "source_id": source_id, "region_id": region_id}
                  for issue in table.get("unresolved") or []]
    return {"kind": "page", "page": region["page"], "rows": rows, "inverters": inverters,
            "mppt_inventory": inventory, "terminal_inventory": table.get("terminal_inventory", []),
            "unresolved": unresolved}


def _table_bounds_review(table, region, source_id, region_id, layout, tolerance=0.0):
    selected_bounds = region.get("bounds")
    table_bounds = table.get("bounds")
    if selected_bounds is None or not isinstance(table_bounds, list) or len(table_bounds) != 4:
        return None
    if not (table_bounds[0] < selected_bounds[0] - tolerance
            or table_bounds[1] < selected_bounds[1] - tolerance
            or table_bounds[2] > selected_bounds[2] + tolerance
            or table_bounds[3] > selected_bounds[3] + tolerance):
        return None
    return {
        "group_id": table["group_id"],
        "table_bounds": table_bounds,
        "selected_bounds": list(selected_bounds),
        "description": "Table bounds extend beyond the selected access region; review the table scope.",
        "source_ref": {
            "source_id": source_id, "region_id": region_id, "layout": layout,
            "layer": table["header_layer"], "coordinate_frame": "drawing_xy",
            "entity_handles": [table["header_handle"]], "bbox": table_bounds,
        },
    }


def _read_layout_region(drawing, region, semantics=None):
    from pv_topology.extract.access.dxf_tables import access_rows as layout_access_rows
    from pv_topology.extract.access.dxf_tables import extract_tables, region_options
    from pv_topology.extract.sources import load_dxf_document

    table_layer, text_layers, tolerance, groups = region_options(region)
    document, _ = load_dxf_document(drawing)
    layout = document.layout(region["layout"])
    tables, issues = extract_tables(layout, table_layer, {table_layer, *text_layers}, tolerance,
                                    region.get("bounds"), semantics=semantics)
    # The heading must identify one inverter and a real grid of its own numbered strings.
    frequency = Counter(t["group_id"] for t in tables)
    for table in tables:
        group = table["group_id"]
        headings = {header_field(name, semantics) for name in table.get("column_headers", [])}
        if (frequency[group] == 1 and is_device_value(group, semantics)
                and {"string", "mppt"} <= headings
                and any(r["string_id"] for r in table["rows"])
                and (table.get("physical_row_count") or all(
                    r.get("seq") == i and r["string_id"] == f"{group}-{i:02d}"
                    for i, r in enumerate(table["rows"], 1)))):
            groups.setdefault(group, group)
    source_id, region_id = region.get("source_id"), region.get("region_id")
    table_bounds_review = [
        review for table in tables
        if (review := _table_bounds_review(
            table, region, source_id, region_id, layout.name, tolerance)) is not None
    ]
    rows = layout_access_rows(layout.name, table_layer, tables, groups, source_id, region_id)
    inverters: list[Any] = []
    inventory: list[Any] = []
    for table in tables:
        group = table["group_id"]
        inverter_id = groups.get(group)
        ref = {"source_id": source_id, "region_id": region_id, "layout": layout.name,
               "layer": table["header_layer"],
               "coordinate_frame": "drawing_xy", "entity_handles": [table["header_handle"]],
               "bbox": table["block_bbox"]}
        inverters.append({"group_id": group, "inverter_id": inverter_id, "source_ref": ref})
        if inverter_id:
            inventory.extend({"inverter_id": inverter_id, "mppt": cell["mppt"],
                              "source_ref": {**ref, "layer": cell["layer"], "entity_handles": [cell["handle"]],
                                             "bbox": cell["bbox"]}}
                             for cell in table.get("mppt_cells") or [])
    if not tables:
        issues.append({"description": f"Region {region_id or layout.name} has no supported access table."})
    unresolved = [{**issue, "source_id": source_id, "region_id": region_id} for issue in issues]
    body = {"kind": "layout", "layout": layout.name, "rows": rows, "inverters": inverters,
            "mppt_inventory": inventory, "terminal_inventory": [], "unresolved": unresolved}
    if table_bounds_review:
        body["table_bounds_review"] = table_bounds_review
    return body


def read_region_access(drawing, region, document_cache=None, *, semantics=None):
    """Read one region's access table and return serializable rows and their cell sources."""
    drawing = Path(drawing)
    if "access" not in region:
        raise ValueError("An access region needs an access table spec.")
    if "source" in region["access"]:
        raise ValueError("Region access must not name another document; pass that drawing as the source.")
    if "rows" in region["access"] and "page" not in region:
        raise ValueError("Explicit access rows are only supported on a PDF page.")
    semantics = resolve_profile(semantics)
    if "page" in region:
        body = _read_page_region(drawing, region, semantics)
    elif "layout" in region:
        body = _read_layout_region(drawing, region, semantics)
    else:
        raise ValueError("An access region needs page or layout.")

    def stem(row):
        # reserved-* is the legacy opaque row_id stem for rows without a string.
        # Keep it for blank rows too so existing access_row corrections stay valid.
        if row.get("string_id") is not None and not (row.get("blank") or row.get("reserved")):
            return row["string_id"]
        if row.get("seq") is not None:
            return f"reserved-seq-{row['seq']}"
        return f"reserved-{row.get('mppt')}-{row.get('terminal')}"

    occurrences = Counter((row["group_id"], stem(row)) for row in body["rows"])
    explicit = (region.get("access") or {}).get("rows") is not None
    row_ids = set()
    for row in body["rows"]:
        for name, reference in row.items():
            if name.endswith("_ref") and reference and "unit_id" in region:
                reference["unit_id"] = region["unit_id"]
        row["row_id"] = f"{region.get('region_id')}-{row['group_id']}-{stem(row)}"
        if occurrences[row["group_id"], stem(row)] > 1:
            location = ({key: row.get(key) for key in ("source_ref", "mppt", "terminal", "count")}
                        if explicit else row["source_ref"])
            if "layout" in region:
                location = {k: v for k, v in location.items() if k != "bbox"}
            row["row_id"] += f"-{sha256(json.dumps(location, sort_keys=True).encode()).hexdigest()[:16]}"
        if explicit:
            if row["row_id"] in row_ids:
                raise ValueError(f"Explicit access rows share row_id {row['row_id']}; "
                                 "give each row a distinct source_ref or electrical value.")
            row_ids.add(row["row_id"])
    return {"source_id": region.get("source_id"), "region_id": region.get("region_id"),
            "bounds": region.get("bounds"), "source_ref": _region_ref(region),
            "coordinate_frame": "pdf_display_pt" if "page" in region else "drawing_xy", **body}


def _current(label, field):
    if label.get(field) is not None:
        return label[field]
    return (label.get("electrical_assignment") or {}).get(field)


def _write(label, field, value, status, basis):
    name = FIELDS[field]
    current = _current(label, field)
    if current is not None and basis in ("access_table_cell_missing", "access_table_group_unmapped", "label_prefix"):
        assignment = label.get("electrical_assignment") or {}
        value = current
        status = label.get(f"{name}_status") or assignment.get("status", "confirmed")
        basis = label.get(f"{name}_basis") or "drawing"
    elif current is not None and status == "unresolved":
        value = current
    label[field] = value
    label[f"{name}_status"] = status
    label[f"{name}_basis"] = basis


def _claim(row, candidate=None):
    claim = {key: row.get(key) for key in ("row_id", "string_id", "mppt", "terminal", "source_ref", "mppt_source_ref",
                                           "terminal_source_ref", "block_source_ref", "source_id", "region_id")}
    if candidate is not None:
        claim[candidate["field"]] = candidate["value"]
        claim[f"{candidate['field']}_source_ref"] = candidate["source_ref"]
    return {key: value for key, value in claim.items() if value is not None}


def _row_inferred_fields(row):
    if row.get("correction_status") != "inferred":
        return set()
    corrected = row.get("corrected") or {}
    if "string_id" in corrected:
        return set(FIELDS)
    return set(corrected).intersection(FIELDS)


def apply_region_access(manifest, tables):
    """Match access rows to extracted string labels and update the manifest in place."""
    tables = list(tables)
    rows: list[Any] = []
    inverters: list[Any] = []
    manifest.setdefault("unresolved", [])
    manifest.setdefault("labels", [])
    for table in tables:
        rows.extend(table.get("rows") or [])
        manifest["unresolved"].extend(table.get("unresolved") or [])
        inverters.extend(table.get("inverters") or [])
    manifest.setdefault("access_rows", []).extend(rows)
    source = manifest.setdefault("source", {})
    terminals = [entry for table in tables for entry in table.get("terminal_inventory", [])]
    if terminals:
        source.setdefault("terminal_inventory", []).extend(terminals)
    source.setdefault("mppt_inventory", []).extend(
        entry for table in tables for entry in table.get("mppt_inventory", []))
    if tables:
        source.setdefault("access_tables", []).extend(
            {"source_id": table.get("source_id"), "region_id": table.get("region_id"), "kind": table.get("kind"),
             "source_ref": table.get("source_ref"), "rows": len(table.get("rows") or [])} for table in tables)
    mapped = {entry.get("group_id") for entry in source.get("inverter_groups") or []}
    additions = []
    for entry in inverters:
        if not entry.get("inverter_id") or entry.get("group_id") in mapped:
            continue
        mapped.add(entry["group_id"])
        additions.append({"group_id": entry["group_id"], "inverter_id": entry["inverter_id"],
                          "source_ref": entry.get("source_ref")})
    if additions:
        source.setdefault("inverter_groups", []).extend(additions)
    by_string = defaultdict(list)
    for row in rows:
        if row.get("reserved") or row.get("blank"):
            continue
        by_string[_match_key(row["string_id"])].append(row)
    claimed = defaultdict(list)
    for label in manifest["labels"]:
        claimed[_match_key(_access_string_id(label))].append(label)
    route_counts = {route["string_id"]: len(route.get("ordered_module_ids") or route.get("member_ids") or [])
                    for route in manifest.get("routes") or []}
    def narrowed(label):
        base, printed = _label_base(label)
        candidates = by_string.get(_match_key(base), [])
        groups = {row.get("group_id") for row in candidates}
        if len(groups) > 1:
            explicit = label.get("group_id") or None
            if explicit and explicit in groups:
                return [row for row in candidates if row.get("group_id") == explicit]
            if explicit:
                return []
            marked = _marked_group(label, candidates)
            if marked is not None and not _count_disagrees(label, marked, candidates, printed):
                return [row for row in candidates if row.get("group_id") == marked]
        return candidates

    matched_by_label = [narrowed(label) for label in manifest["labels"]]
    # A row is only shared when more than one extracted string still points at
    # it after group narrowing. Two labels that narrow to distinct rows keep
    # their own device evidence instead of blanking both.
    row_uses = Counter(id(row) for matched in matched_by_label for row in matched)
    used, reported = set(), set()
    for label, matched in zip(manifest["labels"], matched_by_label):
        base, printed = _label_base(label)
        key = _match_key(base)
        if not matched:
            manifest["unresolved"].append({"description": f"No access-table row found for {label['string_id']}.",
                                           "reason": "access_row_missing", "string_id": label["string_id"],
                                           "source_ref": label.get("source_ref")})
            continue
        for row in matched:
            used.add(id(row))
        claims = list((label.get("electrical_assignment") or {}).get("claims", []))
        for row in matched:
            if row.get("source_ref"):
                label.setdefault("source_refs", []).append(row["source_ref"])
            claims.append(_claim(row))
            claims.extend(_claim(row, candidate) for candidate in row.get("candidates") or [])
        correction_ids = [row["row_id"] for row in matched if row.get("corrected") and row.get("row_id")]
        if correction_ids:
            existing = label.setdefault("access_row_correction_ids", [])
            existing.extend(item for item in correction_ids if item not in existing)
        if any(row_uses[id(row)] > 1 for row in matched):
            for field in FIELDS:
                _write(label, field, None, "unresolved", "shared_access_row")
            label["electrical_assignment"] = {"status": "conflict", "mppt": None, "terminal": None, "claims": claims}
            if key not in reported:
                reported.add(key)
                manifest["unresolved"].append({
                    "description": f"Access-table row {base} matches more than one extracted string.",
                    "reason": "shared_access_row", "string_id": label["string_id"], "original_string_id": base,
                    "candidate_string_ids": [item["string_id"] for item in claimed[key]],
                    "candidate_group_ids": sorted({row["group_id"] for row in matched if row.get("group_id")}),
                    **_multi_group_issue_fields(matched),
                    "source_ref": matched[0].get("source_ref")})
            continue
        mismatch_fields = set()
        for row in matched:
            corrected = row.get("corrected") or {}
            for field in row.get("access_column_mismatch") or []:
                if field in FIELDS and field not in corrected:
                    mismatch_fields.add(field)
        if mismatch_fields:
            refs = []
            for row in matched:
                for field in mismatch_fields:
                    reference = row.get(f"{field}_source_ref") or row.get("source_ref")
                    if reference and reference not in refs:
                        refs.append(reference)
            manifest["unresolved"].append({
                "description": f"Access-table columns for {label['string_id']} contain values whose content does not match the column heading.",
                "reason": "access_column_mismatch", "string_id": label["string_id"],
                "mismatch_fields": sorted(mismatch_fields),
                "source_refs": refs, **_multi_group_issue_fields(matched)})
        id_values = {row["inverter_id"] for row in matched if row.get("inverter_id")}
        mppt_values = {row["mppt"] for row in matched if row.get("mppt")}
        terminal_values = {row["terminal"] for row in matched if row.get("terminal")}
        if "inverter_id" in mismatch_fields:
            id_values = set()
        if "mppt" in mismatch_fields:
            mppt_values = set()
        if "terminal" in mismatch_fields:
            terminal_values = set()
        contested = any(len(values) > 1 for values in (id_values, mppt_values, terminal_values))
        inferred_by_row = {id(row): _row_inferred_fields(row) for row in matched}
        for field, values in (("inverter_id", id_values), ("mppt", mppt_values), ("terminal", terminal_values)):
            if field in mismatch_fields:
                _write(label, field, None, "unresolved", "access_column_mismatch")
                continue
            original = _current(label, field)
            prior = label.get(f"{FIELDS[field]}_status") or (label.get("electrical_assignment") or {}).get("status")
            if original is not None and prior == "confirmed" and values and original not in values:
                contested = True
                _write(label, field, None, "unresolved", "access_table_conflict")
                manifest["unresolved"].append({
                    "description": f"Drawing and access table disagree on {FIELDS[field]} for {label['string_id']}.",
                    "reason": "access_table_conflict", "string_id": label["string_id"],
                    **_multi_group_issue_fields(matched),
                    "drawing_value": original, CANDIDATES[field]: sorted(values),
                    "source_refs": [label.get("source_ref"), *[row.get(f"{field}_source_ref") or row["source_ref"]
                                                              for row in matched]]})
                continue
            if len(values) == 1:
                value = next(iter(values))
                sources = [row for row in matched if row.get(field) == value]
                inferred = (bool(sources) and not (original == value and prior == "confirmed")
                            and all(field in inferred_by_row[id(row)] for row in sources))
                _write(label, field, value, "inferred" if inferred else "confirmed",
                       "access_row_inferred" if inferred else "access_table")
            elif len(values) > 1:
                _write(label, field, None, "unresolved", "access_table_conflict")
                manifest["unresolved"].append({
                    "description": f"Access-table rows disagree on the {FIELDS[field]} of {label['string_id']}.",
                    "reason": "access_table_conflict", "string_id": label["string_id"],
                    **_multi_group_issue_fields(matched),
                    CANDIDATES[field]: sorted(values),
                    "source_refs": [row.get(f"{field}_source_ref") or row["source_ref"] for row in matched]})
            elif field == "inverter_id" and label.get("group_id"):
                _write(label, field, label["group_id"], "inferred", "label_prefix")
            else:
                _write(label, field, None, "unresolved",
                       "access_table_group_unmapped" if field == "inverter_id" else "access_table_cell_missing")
        if contested:
            status = "conflict"
        elif label.get("mppt_status") in ("confirmed", "inferred"):
            status = label["mppt_status"]
        else:
            status = "unknown"
        label["electrical_assignment"] = {"status": status, "mppt": _current(label, "mppt"),
                                          "terminal": _current(label, "terminal"), "claims": claims}
        counted = [row for row in matched if row.get("count") is not None]
        if not counted:
            continue
        counts = {row["count"] for row in counted}
        if label.get("expected_count") is not None and not label.get("count_claims"):
            label["count_claims"] = [{"count": label["expected_count"], "source_ref": label.get("source_ref")}]
        label.setdefault("count_claims", []).extend(
            {"count": row["count"], "source_ref": row.get("count_source_ref")} for row in counted)
        declared = label["expected_count"] if label.get("expected_count") is not None else printed
        traced = route_counts.get(label["string_id"])
        compared = [value for value in (declared, traced) if value is not None]
        if len(counts) == 1 and all(value == next(iter(counts)) for value in compared):
            label["expected_count"] = next(iter(counts))
            continue
        if label.get("expected_count") is not None:
            label["expected_count"] = None
        manifest["unresolved"].append({
            "description": f"Access-table counts for {label['string_id']} disagree with the plan or the trace.",
            "reason": "access_table_count_conflict", "string_id": label["string_id"],
            **_multi_group_issue_fields(matched),
            "candidate_counts": sorted(counts), "declared_count": declared, "traced_count": traced,
            "source_refs": [row.get("count_source_ref") for row in counted]})
    for row in rows:
        if id(row) in used or row.get("reserved") or row.get("blank"):
            continue
        issue = {
            "description": f"Access-table row {row['string_id']} has no matched extracted string.",
            "reason": "access_row_unmatched", "string_id": row["string_id"]}
        if len(by_string[_match_key(row["string_id"])]) > 1:
            issue.update(row_id=row.get("row_id"), group_id=row.get("group_id"),
                         region_id=row.get("region_id"))
        issue["source_ref"] = row.get("source_ref")
        manifest["unresolved"].append(issue)


def access_spec_error(region):
    try:
        if "page" in region:
            if (region.get("access") or {}).get("rows") is not None:
                explicit_access_rows(region)
            else:
                region_spec({"access": {}, **region})
        else:
            from pv_topology.extract.access.dxf_tables import region_options
            region_options(region)
    except ValueError as error:
        return str(error)
