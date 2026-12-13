"""Read the access table of one page or layout region and match it to extracted strings."""

from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path
import re

from pdf_access_tables import access_rows as pdf_access_rows
from pdf_access_tables import read_page_access
from pdf_access_tables import region_spec


FIELDS = {"inverter_id": "inverter", "mppt": "mppt", "terminal": "terminal"}
CANDIDATES = {"inverter_id": "candidate_inverter_ids", "mppt": "candidate_mppts",
              "terminal": "candidate_terminals"}
COUNT_SUFFIX = re.compile(r"([^(（]+)[(（]([0-9]+)[)）]")


def _base_string_id(value):
    base = value.split("@", 1)[0]
    match = COUNT_SUFFIX.fullmatch(base)
    return (match[1], int(match[2])) if match else (base, None)


def _label_base(label):
    return _base_string_id(label.get("original_string_id") or label["string_id"])


def _region_ref(region):
    ref = {key: region[key] for key in ("source_id", "region_id", "unit_id", "page", "layout")
           if region.get(key) is not None}
    ref["coordinate_frame"] = "pdf_display_pt" if "page" in ref else "drawing_xy"
    if region.get("bounds"):
        ref["bbox"] = list(region["bounds"])
    return ref


def _read_page_region(drawing, region):
    spec = region_spec(region)
    source_id, region_id = region.get("source_id"), region.get("region_id")
    table = read_page_access(drawing, spec, source_id, region_id, region.get("bounds"))
    rows = pdf_access_rows(table, source_id, region_id)
    inverters = [{"group_id": entry["inverter_id"], "inverter_id": entry["inverter_id"],
                  "source_ref": entry["source_refs"][0]} for entry in table.get("inverters") or []]
    inventory = [{**entry, "source_id": source_id, "region_id": region_id}
                 for entry in table.get("mppt_inventory") or []]
    unresolved = [{**issue, "source_id": source_id, "region_id": region_id}
                  for issue in table.get("unresolved") or []]
    return {"kind": "page", "page": region["page"], "rows": rows, "inverters": inverters,
            "mppt_inventory": inventory, "unresolved": unresolved}


def _read_layout_region(drawing, region):
    from ezdxf import recover

    from read_dxf_access_tables import access_rows as layout_access_rows
    from read_dxf_access_tables import extract_tables, region_options

    table_layer, text_layers, tolerance, groups = region_options(region)
    document, _ = recover.readfile(drawing)
    layout = document.layout(region["layout"])
    tables, issues = extract_tables(layout, table_layer, {table_layer, *text_layers}, tolerance,
                                    region.get("bounds"))
    source_id, region_id = region.get("source_id"), region.get("region_id")
    rows = layout_access_rows(layout.name, table_layer, tables, groups, source_id, region_id)
    inverters, inventory = [], []
    for table in tables:
        group = table["group_id"]
        inverter_id = groups.get(group)
        ref = {"source_id": source_id, "region_id": region_id, "layout": layout.name, "layer": table_layer,
               "coordinate_frame": "drawing_xy", "entity_handles": [table["header_handle"]]}
        inverters.append({"group_id": group, "inverter_id": inverter_id, "source_ref": ref})
        if inverter_id:
            inventory.extend({"inverter_id": inverter_id, "mppt": cell["mppt"],
                              "source_ref": {**ref, "entity_handles": [table["header_handle"], cell["handle"]]}}
                             for cell in table.get("mppt_cells") or [])
    if not tables:
        issues.append({"description": f"Region {region_id or layout.name} has no supported access table."})
    unresolved = [{**issue, "source_id": source_id, "region_id": region_id} for issue in issues]
    return {"kind": "layout", "layout": layout.name, "rows": rows, "inverters": inverters,
            "mppt_inventory": inventory, "unresolved": unresolved}


def read_region_access(drawing, region):
    """Read one region's access table and return serializable rows and their cell sources."""
    drawing = Path(drawing)
    if "access" not in region:
        raise ValueError("An access region needs an access table spec.")
    if "source" in region["access"]:
        raise ValueError("Region access must not name another document; pass that drawing as the source.")
    if "page" in region:
        body = _read_page_region(drawing, region)
    elif "layout" in region:
        body = _read_layout_region(drawing, region)
    else:
        raise ValueError("An access region needs page or layout.")
    occurrences = Counter((row["group_id"], row["string_id"]) for row in body["rows"])
    for row in body["rows"]:
        for name, reference in row.items():
            if name.endswith("_ref") and reference and "unit_id" in region:
                reference["unit_id"] = region["unit_id"]
        row["row_id"] = f"{region.get('region_id')}-{row['group_id']}-{row['string_id']}"
        if occurrences[row["group_id"], row["string_id"]] > 1:
            location = json.dumps(row["source_ref"], sort_keys=True).encode()
            row["row_id"] += f"-{sha256(location).hexdigest()[:16]}"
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


def apply_region_access(manifest, tables):
    """Match access rows to extracted string labels and update the manifest in place."""
    tables = list(tables)
    rows, inverters = [], []
    manifest.setdefault("unresolved", [])
    manifest.setdefault("labels", [])
    for table in tables:
        rows.extend(table.get("rows") or [])
        manifest["unresolved"].extend(table.get("unresolved") or [])
        inverters.extend(table.get("inverters") or [])
    manifest.setdefault("access_rows", []).extend(rows)
    source = manifest.setdefault("source", {})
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
        by_string[_base_string_id(row["string_id"])[0]].append(row)
    claimed = defaultdict(list)
    for label in manifest["labels"]:
        claimed[_label_base(label)[0]].append(label)
    route_counts = {route["string_id"]: len(route.get("ordered_module_ids") or route.get("member_ids") or [])
                    for route in manifest.get("routes") or []}
    used, reported = set(), set()
    for label in manifest["labels"]:
        base, printed = _label_base(label)
        matched = by_string.get(base, [])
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
        if len(claimed[base]) > 1:
            for field in FIELDS:
                _write(label, field, None, "unresolved", "shared_access_row")
            label["electrical_assignment"] = {"status": "conflict", "mppt": None, "terminal": None, "claims": claims}
            if base not in reported:
                reported.add(base)
                manifest["unresolved"].append({
                    "description": f"Access-table row {base} matches more than one extracted string.",
                    "reason": "shared_access_row", "string_id": label["string_id"], "original_string_id": base,
                    "candidate_string_ids": [item["string_id"] for item in claimed[base]],
                    "source_ref": matched[0].get("source_ref")})
            continue
        ids = {row["inverter_id"] for row in matched if row.get("inverter_id")}
        mppts = {row["mppt"] for row in matched if row.get("mppt")}
        terminals = {row["terminal"] for row in matched if row.get("terminal")}
        contested = any(len(values) > 1 for values in (ids, mppts, terminals))
        for field, values in (("inverter_id", ids), ("mppt", mppts), ("terminal", terminals)):
            original = _current(label, field)
            prior = label.get(f"{FIELDS[field]}_status") or (label.get("electrical_assignment") or {}).get("status")
            if original is not None and prior == "confirmed" and values and original not in values:
                contested = True
                _write(label, field, None, "unresolved", "access_table_conflict")
                manifest["unresolved"].append({
                    "description": f"Drawing and access table disagree on {FIELDS[field]} for {label['string_id']}.",
                    "reason": "access_table_conflict", "string_id": label["string_id"],
                    "drawing_value": original, CANDIDATES[field]: sorted(values),
                    "source_refs": [label.get("source_ref"), *[row.get(f"{field}_source_ref") or row["source_ref"]
                                                              for row in matched]]})
                continue
            if len(values) == 1:
                _write(label, field, next(iter(values)), "confirmed", "access_table")
            elif len(values) > 1:
                _write(label, field, None, "unresolved", "access_table_conflict")
                manifest["unresolved"].append({
                    "description": f"Access-table rows disagree on the {FIELDS[field]} of {label['string_id']}.",
                    "reason": "access_table_conflict", "string_id": label["string_id"],
                    CANDIDATES[field]: sorted(values),
                    "source_refs": [row.get(f"{field}_source_ref") or row["source_ref"] for row in matched]})
            elif field == "inverter_id" and label.get("group_id"):
                _write(label, field, label["group_id"], "inferred", "label_prefix")
            else:
                _write(label, field, None, "unresolved",
                       "access_table_group_unmapped" if field == "inverter_id" else "access_table_cell_missing")
        status = "conflict" if contested else ("confirmed" if label["mppt_status"] == "confirmed" else "unknown")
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
            "candidate_counts": sorted(counts), "declared_count": declared, "traced_count": traced,
            "source_refs": [row.get("count_source_ref") for row in counted]})
    for row in rows:
        if id(row) in used:
            continue
        manifest["unresolved"].append({
            "description": f"Access-table row {row['string_id']} has no matched extracted string.",
            "reason": "access_row_unmatched", "string_id": row["string_id"], "source_ref": row.get("source_ref")})
