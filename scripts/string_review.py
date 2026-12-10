"""Index each physical string and its original label, cable and access evidence."""

from collections import defaultdict
import json

from drawing_regions import ordered_box
from evidence_refs import is_locator, route_ref


def string_review(manifest, topology):
    labels = {entry["string_id"]: entry for entry in topology["labels"]}
    routes = {entry["string_id"]: entry for entry in manifest["routes"]}
    electrical = topology.get("electrical_topology", {})
    connections = {entry["string_id"]: entry for entry in electrical.get("string_connections", [])}
    devices = {entry["inverter_id"]: entry["source_refs"] for entry in electrical.get("inverters", [])}
    issues = defaultdict(list)
    for issue in topology["unresolved"]:
        ids = set(issue.get("candidate_string_ids", []))
        if issue.get("string_id") is not None:
            ids.add(issue["string_id"])
        for sid in ids:
            issues[sid].append(issue["description"])

    rows = []
    for string in topology["strings"]:
        sid = string["string_id"]
        label = labels[sid]
        route = routes.get(sid, {})
        ref = route_ref(route, manifest["source"])
        region_id = (ref or label.get("source_ref") or {}).get("region_id")
        if region_id is None and len(manifest["source"].get("regions", [])) == 1:
            region_id = manifest["source"]["regions"][0].get("region_id")
        connection = connections.get(sid, {"status": "inverter_unknown"})
        row = {"string_id": sid, "group_id": string["group_id"], "region_id": region_id,
               "raw_label": label.get("label_text"),
               "original_string_id": label.get("original_string_id"),
               "label_ref": label.get("source_ref"), "route_status": string["status"],
               "route_ref": ref, "module_count": string["module_count"],
               "ordered_module_ids": string["ordered_module_ids"],
               "direction_basis": string["direction_basis"], "direction_evidence": string["direction_evidence"],
               "declared_count": string["expected_count"], "count_claims": label.get("count_claims", []),
               "connection": {**connection, "inverter_refs": (connection.get("inverter_refs")
                                                               or devices.get(connection.get("inverter_id"), []))},
               "issues": issues[sid]}
        priority = []
        if string["status"] != "traced" or not row["label_ref"] or not row["route_ref"]:
            priority.append("route_or_label")
        if issues[sid]:
            priority.append("source_issue")
        if connection["status"] in ("ambiguous", "conflict") or connection.get("terminal_status") == "conflict":
            priority.append("access_conflict")
        elif connection["status"] != "confirmed":
            priority.append("access_not_confirmed")
        row["review_topics"] = priority
        rows.append(row)
    return rows


def review_queue(topology, rows, gates):
    """Collect the published issues and group missing electrical evidence by drawing region."""
    by_string = {row["string_id"]: row for row in rows}
    items, shared = [], {}
    for index, issue in enumerate(topology["unresolved"]):
        string_ids = sorted({sid for sid in [issue.get("string_id"), *issue.get("candidate_string_ids", [])]
                             if sid is not None})
        refs = list(issue["source_refs"])
        common_refs = [*refs, *(candidate["access_block_ref"] for candidate in issue.get("access_table_candidates", [])
                                if candidate.get("access_block_ref"))]
        for sid in string_ids:
            row = by_string.get(sid)
            if row:
                for ref in (row["label_ref"], row["route_ref"]):
                    if ref and ref not in refs:
                        refs.append(ref)
                connection = row["connection"]
                if (issue["code"] == "pdf_access_count_conflict" or connection["status"] in ("ambiguous", "conflict")
                        or connection["terminal_status"] == "conflict"):
                    common_refs.extend(claim["access_block_ref"] for claim in connection["claims"]
                                       if claim.get("access_block_ref"))
        items.append({"topology_issue_index": index, "code": issue["code"], "message": issue["message"],
                      "string_ids": string_ids, "source_refs": refs})
        for ref in common_refs:
            if not is_locator(ref):
                continue
            locator = {key: ref[key] for key in ("source_id", "page", "layout", "coordinate_frame", "bbox",
                                                  "seqnos", "path_items", "entity_handles") if key in ref}
            locator.setdefault("source_id", topology["source"]["source_id"])
            key = json.dumps(locator, sort_keys=True)
            shared.setdefault(key, (locator, set()))[1].add(index)

    conflict_groups = [
        {"source_ref": locator, "topology_issue_indices": sorted(indices),
         "string_ids": sorted({sid for index in indices for sid in items[index]["string_ids"]})}
        for locator, indices in shared.values() if len(indices) > 1
    ]
    crop_issues = defaultdict(set)
    for group in conflict_groups:
        ref = group["source_ref"]
        if ref.get("page") is None:
            continue
        source_id, page = ref["source_id"], ref["page"]
        related_refs = [ref, *(candidate for index in group["topology_issue_indices"]
                               for candidate in topology["unresolved"][index]["source_refs"])]
        boxes = [candidate["bbox"] for candidate in related_refs
                 if candidate.get("page") == page and candidate.get("source_id", topology["source"]["source_id"]) == source_id
                 and candidate.get("coordinate_frame", "pdf_display_pt") == "pdf_display_pt"
                 and ordered_box(candidate.get("bbox"))]
        if boxes:
            bbox = tuple(operation(box[axis] for box in boxes)
                         for axis, operation in enumerate((min, min, max, max)))
            crop_issues[source_id, page, bbox].update(group["topology_issue_indices"])
    pdf_crop_batches = defaultdict(list)
    for (source_id, page, bbox), indices in crop_issues.items():
        pdf_crop_batches[source_id].append({"page": page, "bbox": list(bbox), "topology_issue_indices": sorted(indices)})

    missing = defaultdict(list)
    for row in rows:
        connection = row["connection"]
        if connection["status"] in ("ambiguous", "conflict") or connection["terminal_status"] == "conflict":
            continue
        if connection["mppt"] is None and not connection["claims"]:
            ref = row["route_ref"] or row["label_ref"] or {}
            key = (ref.get("source_id", topology["source"]["source_id"]), ref.get("page"), ref.get("layout"),
                   row["region_id"])
            missing[key].append(row)
    groups = []
    for (source_id, page, layout, region), entries in missing.items():
        groups.append({"code": "no_recorded_per_string_mppt_evidence", "source_id": source_id, "page": page,
                       "layout": layout, "region_id": region, "count": len(entries),
                       "string_ids": [row["string_id"] for row in entries],
                       "example_refs": [ref for row in entries[:3] if (ref := row["label_ref"] or row["route_ref"])]})

    return {"document_type": "pv_topology_review_queue", "schema_version": topology["schema_version"],
            "sources": topology.get("sources", {}),
            "failed_gates": {key: value for key, value in gates.items() if value["status"] == "fail"},
            "source_issues": items, "shared_evidence_groups": conflict_groups, "pdf_crop_batches": dict(pdf_crop_batches),
            "missing_evidence_groups": groups}
