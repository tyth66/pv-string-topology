"""Original-image review evidence atlases for grouped issues."""

from __future__ import annotations

from typing import Any

from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
from math import isfinite

from pv_topology.workflow import review as review_workflow
from pv_topology.workflow.issues import issue_group
from pv_topology.workflow.units import record_view
from pv_topology.workspace import TaskStore

from .booklet import render_unit

REVIEW_TILES_PER_PAGE = 4
REVIEW_IMAGE_BUDGET = 900 * 1024
REVIEW_INITIAL_SCALE = 2.0
REVIEW_MIN_SCALE = 0.1
REVIEW_MODES = ("original", "comparison")


def _base64_size(data):
    return 4 * ((len(data) + 2) // 3)


def _image_size(tiles):
    return sum(_base64_size(tile["image"]) for tile in tiles if "image" in tile)


def _canonical(value):
    return review_workflow.canonical_json(value)


def _ref_key(reference):
    fields = ("source_id", "unit_id", "region_id", "page", "layout", "coordinate_frame", "bbox")
    return _canonical({field: reference.get(field) for field in fields if reference.get(field) is not None})


def _issue_refs(issue):
    refs = []
    def collect(value):
        if isinstance(value, dict):
            bbox = value.get("bbox")
            if (isinstance(value.get("unit_id"), str) and isinstance(value.get("coordinate_frame"), str)
                    and isinstance(bbox, list) and len(bbox) == 4
                    and all(isinstance(item, (int, float)) and not isinstance(item, bool) and isfinite(item)
                            for item in bbox)):
                ref = {field: deepcopy(value[field]) for field in
                       ("source_id", "unit_id", "region_id", "page", "layout", "coordinate_frame", "bbox")
                       if value.get(field) is not None}
                refs.append(ref)
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)
    collect(issue)
    if issue["type"] == "pdf_plan_count" and (route := issue.get("route_source_ref")) and "unit_id" not in route:
        label = issue["source_ref"]
        if (label.get("unit_id") and all(label.get(k) is not None and label[k] == route.get(k)
                                        for k in ("page", "region_id", "coordinate_frame"))
                and route.get("source_id", label.get("source_id")) == label.get("source_id")):
            collect(dict(route, unit_id=label["unit_id"], source_id=label.get("source_id")))
    unique: dict[Any, Any] = {}
    for ref in refs:
        unique.setdefault(_ref_key(ref), ref)
    return list(unique.values())


def _unit_bounds(ledger, unit_id):
    unit = next((item for item in ledger.get("units") or [] if item.get("unit_id") == unit_id), None)
    if unit is None:
        return None
    bounds = (unit.get("signals") or {}).get("bounds")
    return list(bounds) if isinstance(bounds, list) and len(bounds) == 4 else None


def _union(left, right):
    return [min(left[0], right[0]), min(left[1], right[1]), max(left[2], right[2]), max(left[3], right[3])]


def _clamp(bounds, outer):
    if outer is None:
        return bounds
    clipped = [max(bounds[0], outer[0]), max(bounds[1], outer[1]), min(bounds[2], outer[2]), min(bounds[3], outer[3])]
    return clipped if clipped[0] < clipped[2] and clipped[1] < clipped[3] else bounds


def _context_bounds(issue, ref, ledger):
    bbox = list(ref["bbox"])
    unit_id = ref["unit_id"]
    outer = _unit_bounds(ledger, unit_id)
    width, height = bbox[2] - bbox[0], bbox[3] - bbox[1]
    margin = max(max(width, height) * 0.2, 1.0)
    if "inverter_choices" in issue:
        # Wide, shallow rows need the adjacent device symbol but little vertical padding.
        pad = min(18, height)
        side = min(40, height)
        return _clamp([bbox[0]-side, bbox[1]-pad, bbox[2]+side, bbox[3]+pad], outer)
    if issue.get("reason") == "system_label_counts" and issue.get("inverter_id"):
        # Already spans the disputed labels or the owner's note. Keep adjacent devices out.
        return _clamp([bbox[0] - 5, bbox[1] - 5, bbox[2] + 5, bbox[3] + 5], outer)
    if issue.get("table_handle"):
        margin = max(width, height) * 0.05
    horizontal = margin
    if issue["type"] in review_workflow.TABLE_ISSUE_TYPES and ref["coordinate_frame"] == "pdf_display_pt":
        # Small cells need the row heading and adjacent codes as well as the number.
        margin = max(margin, min(5 * height, 20.0))
        horizontal = max(margin, min(12 * height, 50.0)) if width <= 2 * height else margin
    bbox = [bbox[0] - horizontal, bbox[1] - margin, bbox[2] + horizontal, bbox[3] + margin]
    return _clamp(bbox, outer)


def _boxes_overlap(left, right):
    return not (left[2] < right[0] or right[2] < left[0] or left[3] < right[1] or right[3] < left[1])


def _tile_specs(issues, groups, ledger, regions):
    buckets: dict[Any, Any] = {}
    specs = []
    for group_id, group in groups:
        members = [issues[m["issue_id"]] for m in group["members"]]
        band = None
        if members and all(i["type"] == "missing_mppt" and i.get("inverter_uid") for i in members):
            marker = members[0]["inverter_source_ref"]
            bbox = marker["bbox"]
            for item in members:
                bbox = _union(bbox, item["source_ref"]["bbox"])
            band = dict(marker, bbox=bbox)
        for issue in sorted(members, key=lambda i: ("inverter_choices" not in i, i["status"] == "unresolved",
                                                     _priority(i))):
            outlines = []
            if issue["type"] == "no_calibration":
                outlines = regions[issue["region_id"]].get("outline_review", [])
            if outlines:
                refs = [{**item["source_ref"], "unit_id": issue["unit_id"]} for item in outlines]
            elif band:
                refs = [band]
            elif "inverter_choices" in issue:
                refs = [*issue["source_refs"], issue["source_ref"]]
            else:
                refs = _issue_refs(issue)
            for ref in refs:
                bucket = buckets.setdefault((ref["unit_id"], ref["coordinate_frame"], issue.get("table_handle")), [])
                box = _context_bounds(issue, ref, ledger)
                area = (box[2] - box[0]) * (box[3] - box[1])
                for target in bucket:
                    if not _boxes_overlap(box, target["bbox"]):
                        continue
                    unioned = _union(box, target["bbox"])
                    union_area = (unioned[2] - unioned[0]) * (unioned[3] - unioned[1])
                    # Bound chain merges by a single source crop, never a growing union.
                    if union_area <= 2.5 * max(area, target["area"], 1.0):
                        target["bbox"] = unioned
                        target["area"] = max(target["area"], area)
                        break
                else:
                    target = {"unit_id": ref["unit_id"], "source_ref": ref, "bbox": box,
                              "area": area, "issue_ids": set(), "group_ids": set(),
                              "outline_seqnos": [], "table_review": False}
                    bucket.append(target)
                    specs.append(target)
                target["issue_ids"].add(issue["issue_id"])
                target["group_ids"].add(group_id)
                if issue["type"] in review_workflow.TABLE_ISSUE_TYPES:
                    target["table_review"] = True
                if outlines:
                    target["outline_seqnos"].append(ref["seqnos"])
    return [{**spec, "issue_ids": sorted(spec["issue_ids"]), "group_ids": sorted(spec["group_ids"])}
            for spec in specs]


def _priority(issue):
    if issue["type"] == "no_calibration":
        return 0
    if not issue["can_defer"]:
        return 1
    if issue.get("reason") == "plan_table_agree_trace_differs":
        return 2
    if issue["type"] in review_workflow.TABLE_ISSUE_TYPES or issue.get("table_handle"):
        return 3
    if issue["type"] in {"original_path_boundary", "pdf_plan_count", "count_mismatch"}:
        return 4
    if issue["type"] in {"module_membership_unresolved", "original_label_review", "pdf_label_route_match",
                         "missing_label"}:
        return 5
    if (issue.get("reason") == "reference_caption_review"
            or issue["type"] == "missing_inverter" and issue.get("reason") == "interchangeable_inverters"):
        return 6
    if issue["type"] in {"duplicate_label", "code_conflict"}:
        return 7
    if issue["type"] == "missing_inverter":
        return 8
    if issue["type"] in {"missing_mppt", "missing_terminal"}:
        return 10
    return 9


def _adjacent_counts(left, right):
    if (right.get("reason") != left["reason"] or left["region_id"] != right["region_id"]
            or left["traced_count"] + right["traced_count"] != left["declared_count"] + right["declared_count"]):
        return False
    return any(a.get("unit_id") and a["unit_id"] == b.get("unit_id")
               and a.get("coordinate_frame") == b.get("coordinate_frame")
               and a.get("region_id") == b.get("region_id") != left["region_id"]
               and _boxes_overlap(a["bbox"], b["bbox"])
               for a in left["source_refs"] for b in right["source_refs"])


def _count_traces(issue, proof, raw):
    """Match the individual printed row and one distinct source trace per measured view."""
    if (set(raw) != {"pdf_plan_count", "access_table_count_conflict"}
            or len(raw["access_table_count_conflict"]) != 1
            or len(raw["pdf_plan_count"]) != len(proof["units"])):
        return {}
    table, = raw["access_table_count_conflict"]
    declared, traced = proof["count"], proof["traced_count"]
    if (declared == traced or issue["declared_count"] != declared or issue["traced_count"] != traced
            or table["candidate_counts"] != issue["candidate_counts"] or issue["candidate_counts"] != [declared]
            or table["traced_count"] != traced):
        return {}
    traces = {}
    for item in raw["pdf_plan_count"]:
        ref, route = item["source_ref"], item["route_source_ref"]
        if (item["declared_count"] != declared or item["traced_count"] != traced
                or ref["page"] != route["page"] or ref["region_id"] != route["region_id"]):
            return {}
        traces[ref["unit_id"]] = route
    return traces if set(traces) == set(proof["units"]) else {}


def _paired_code_fields(issue, peer, raw):
    if issue["reason"] == "missing_access_code":
        return set(raw) == {"access_row_missing"} and len(raw["access_row_missing"]) == 1
    if set(raw) != {"access_table_conflict"} or len(raw["access_table_conflict"]) != 2:
        return False
    expected = {"candidate_mppts": sorted([issue["plan_mppt"], peer["plan_mppt"]]),
                "candidate_terminals": sorted(issue["candidate_terminals"] + peer["candidate_terminals"])}
    for item in raw["access_table_conflict"]:
        fields = [k for k in item if k.startswith("candidate_")]
        if len(fields) != 1 or "drawing_value" in item or expected.pop(fields[0], None) != item[fields[0]]:
            return False
    return not expected


def measured_access_disputes(topology, reverse, problems):
    """Defer only paired discrepancies completely accounted for by the original drawings."""
    proofs = reverse.get("verified_access_views", {})
    issues = topology["unresolved"]
    if not proofs or not issues or any(i["status"] != "open" or not i["can_defer"] for i in issues):
        return {}
    raw: Any = defaultdict(lambda: defaultdict(list))
    for item in problems:
        raw[item.get("string_id")][item.get("type") or item.get("reason")].append(item)
    by_code = {i.get("string_id"): i for i in issues}
    if len(by_code) != len(issues) or by_code.keys() != proofs.keys() or raw.keys() != proofs.keys():
        return {}
    links = {row["string_id"]: row for row in topology["connection_observations"]}
    cross = reverse["cross_page"]
    if (reverse["access_conflicts"] or reverse["unexplained_access_cells"]
            or cross["columns"] != reverse["access_labels_matched"] or cross["columns"] != len(links)
            or cross["codes"] != len(links) or not proofs.keys() <= links.keys()
            or cross["matched"] + 2 * cross.get("paired_code_conflicts", 0) != len(links)):
        return {}
    traces = {sid: _count_traces(i, proofs[sid], raw[sid]) for sid, i in by_code.items()
              if i["type"] == "access_table_count_conflict" and i["reason"] == "plan_table_agree_trace_differs"}
    if not all(traces.values()):
        return {}
    reasons = {}
    for sid, issue in by_code.items():
        proof, link = proofs[sid], links[sid]
        if (len(set(proof["units"])) < 2 or link["inverter_status"] != "confirmed"
                or link["mppt_status"] != "confirmed" or link["mppt"] != proof["mppt"]):
            return {}
        if sid in traces:
            peers = [code for code, other in traces.items() if code != sid
                     and links[code]["inverter_id"] == link["inverter_id"] and links[code]["mppt"] == link["mppt"]
                     and traces[sid].keys() == other.keys() and _adjacent_counts(issue, by_code[code])
                     and all(r["region_id"] == other[uid]["region_id"] and _boxes_overlap(r["bbox"], other[uid]["bbox"])
                             for uid, r in traces[sid].items())]
            if len(peers) != 1 or link["terminal_status"] != "confirmed":
                return {}
            reason = (f'程序核对总图、分图和接入表。{sid} 各视图的走线均经过 {issue["traced_count"]} 块，'
                      f'标注和表格均为 {proof["count"]} 块，与相邻串 {peers[0]} 合计一致。'
                      '保留实测归属，标注与走线的数量差异未决。')
        elif issue["type"] == "cross_page_review" and issue.get("related_code"):
            other = issue["related_code"]
            peer = by_code.get(other)
            if (not peer or peer.get("related_code") != sid or proofs[other]["units"] != proof["units"]
                    or links[other]["inverter_id"] != link["inverter_id"]
                    or {issue["reason"], peer["reason"]} != {"missing_access_code", "duplicate_access_code"}
                    or issue["plan_mppt"] != proof["mppt"] or proof["count"] != proof["traced_count"]
                    or issue["plan_count"] != proof["count"] or issue["disputed_fields"] != ["terminal"]
                    or len(issue["candidate_terminals"]) != 1 or not _paired_code_fields(issue, peer, raw[sid])
                    or link["terminal"] is not None or link["terminal_status"] != "unresolved"):
                return {}
            reason = (f'程序核对总图、分图和接入表。{sid} 各视图均支持 {link["inverter_id"]} 的 {link["mppt"]}。'
                      f'接入表与 {other} 存在成对重号和缺号，保留候选端子，端子归属未决。')
        else:
            return {}
        reasons[issue["issue_id"]] = reason
    allowed = {"missing_access_code": ["mppt"], "duplicate_access_code": ["count"]}
    gaps = reverse.get("unverified_access_fields", {})
    if (sum(map(len, gaps.values())) != reverse["access_fields_unverified"]
            or any(sid not in by_code or fields != allowed.get(by_code[sid]["reason"]) for sid, fields in gaps.items())):
        return {}
    return reasons if len(reasons) == len(issues) else {}


def _focus_example(issue):
    fields = ("type", "reason", "region_id", "string_id", "declared_count", "traced_count",
              "declared_module_count", "module_count", "related_code", "printed_code", "missing", "observed",
              "access_group", "mppt", "inverter_id", "original_string_id", "candidate_string_id")
    example = {k: issue[k] for k in fields if issue.get(k) is not None}
    for key in ("module_ids", "candidate_group_ids"):
        if issue.get(key):
            example[key] = issue[key][:2]
    if issue["type"] == "original_path_boundary":
        example["string_ids"] = issue["string_ids"][:2]
    if issue["type"] == "module_membership_unresolved":
        example["module_count"] = len(issue["module_ids"])
    if "inverter_choices" in issue:
        example["inverter_pair"] = sorted(issue["inverter_choices"]["orders"][0])
    if issue.get("reason") == "inverter_capacity_disagreement":
        conflicts = issue["capacities"]
        example.update({k: conflicts[0][k] for k in ("inverter_id", "design_kwp", "system_kwp")})
        example["capacity_conflicts"] = len(conflicts)
    if issue.get("reason") == "system_label_counts":
        for key in ("extra_on_plan", "extra_in_notes"):
            example[key] = dict(list(issue[key].items())[:3])
    return example


def review_focus(document, issues_document, ledger, regions):
    """Plan representative crops without registering any original views."""
    issues = {issue["issue_id"]: issue for issue in issues_document["issues"]}
    ready = []
    for group in document["groups"]:
        if group["open"]:
            lead = min((issues[m["issue_id"]] for m in group["members"] if m["status"] != "unresolved"),
                       key=_priority)
            ready.append((group, lead))
    wiring = {uid for uid, decision in ledger.get("decisions", {}).items() if "wiring" in decision["roles"]}
    ready.sort(key=lambda item: (_priority(item[1]), (item[1].get("source_ref") or {}).get("unit_id") not in wiring))
    counts = Counter((i["type"], i.get("reason")) for _, i in ready)
    focus = []
    seen = set()
    for group, lead in ready:
        cause = "cad_table" if lead.get("table_handle") else (lead["type"], lead.get("reason"))
        if cause in seen:
            continue
        seen.add(cause)
        batch = [(group, lead)]
        if lead.get("table_handle"):
            # Request the inverter first so its table covers the MPPT rows in a single crop.
            batch = [(g, i) for g, i in ready if i.get("table_handle") == lead["table_handle"]
                     and i["source_ref"]["unit_id"] == lead["source_ref"]["unit_id"]]
            batch.sort(key=lambda pair: bool(pair[1].get("mppt")))
            batch = batch[:12]
        elif lead.get("reason") == "plan_table_agree_trace_differs":
            for other, issue in ready:
                if other is not group and _adjacent_counts(lead, issue):
                    batch.append((other, issue))
                    break
        requested = [(g["review_group_id"], g) for g, _ in batch]
        specs = _tile_specs(issues, requested, ledger, regions)
        if lead["type"] == "pdf_plan_count" and len(specs) == 1:
            # Share a single local crop, keeping ownership and count decisions independent.
            for other, issue in ready:
                if issue["type"] != "module_membership_unresolved":
                    continue
                together = [*requested, (other["review_group_id"], other)]
                combined = _tile_specs(issues, together, ledger, regions)
                if len(combined) == 1 and len(combined[0]["group_ids"]) == 2:
                    batch.append((other, issue))
                    requested, specs = together, combined
                    seen.add((issue["type"], issue.get("reason")))
                    break
        examples = [_focus_example(i) for _, i in batch[:2]]
        if lead["type"] == "original_order_conflict":
            examples.extend(_focus_example(issues[m["issue_id"]]) for m in group["members"]
                            if m["type"] == "original_path_boundary" and m["status"] != "unresolved")
        entry = {"groups": [gid for gid, _ in requested], "blocking": not lead["can_defer"],
                 "examples": examples[:2], "tiles": len(specs),
                 "first_units": [s["unit_id"] for s in specs[:REVIEW_TILES_PER_PAGE]]}
        same_cause = 0 if isinstance(cause, str) else counts[cause]
        if same_cause > 1:
            entry["same_cause_groups"] = same_cause
        focus.append(entry)
        if len(focus) == 3:
            break
    return focus


def _tile_scale(spec):
    if ((spec["table_review"] or spec["outline_seqnos"])
            and spec["source_ref"]["coordinate_frame"] == "pdf_display_pt"):
        x0, y0, x1, y1 = spec["bbox"]
        return max(REVIEW_INITIAL_SCALE, min(8.0, 600 / max(x1 - x0, y1 - y0)))
    return REVIEW_INITIAL_SCALE


def _render_tiles(store, task_id, specs, mode):
    overlay = mode == "comparison"
    factor = 1.0
    while True:
        tiles = []
        for spec in specs:
            scale = max(REVIEW_MIN_SCALE, _tile_scale(spec) * factor)
            record = render_unit(store, task_id, spec["unit_id"], spec["bbox"], scale, overlay)
            scale = record["meta"].get("scale", scale)
            overview = scale < 1.0
            meta = {**record["meta"], "full": False, "overlay": overlay, "overview": overview,
                    "clarity": "overview" if overview else "detail",
                    "scale": scale, "issue_ids": spec["issue_ids"], "review_group_ids": spec["group_ids"]}
            if spec["outline_seqnos"]:
                meta["outline_seqnos"] = spec["outline_seqnos"]
            tiles.append({"meta": meta, "image": record["data"], "source_ref": record["source_ref"]})
        size = _image_size(tiles)
        if size <= REVIEW_IMAGE_BUDGET or all(tile["meta"]["scale"] <= REVIEW_MIN_SCALE for tile in tiles):
            break
        factor *= min(0.95, (REVIEW_IMAGE_BUDGET / size) ** 0.5)
    return tiles


def _issue_brief(issue, modules):
    fields = (
        "issue_id", "type", "status", "can_defer", "region_id", "string_id", "string_uid",
        "route_id", "row_id", "module_ids", "source_ref", "description", "question",
        "reason", "declared_count", "traced_count", "plan_count", "plan_mppt", "disputed_fields",
        "string_ids", "related_code", "printed_code", "missing", "observed", "unsupported_edges",
        "unexplained_edges", "field", "target_uid", "inverter_id", "extra_on_plan", "extra_in_notes", "access_group", "mppt", "observed_string_id", "table_handle",
    )
    brief = {field: deepcopy(issue[field]) for field in fields if field in issue}
    if issue["type"] == "original_path_boundary":
        order = issue["observed_order"]
        brief["ownership_boundaries"] = [
            {"module_ids": [a, b], "current_strings": [modules[a]["string_id"], modules[b]["string_id"]]}
            for a, b in zip(order, order[1:]) if modules[a]["string_id"] != modules[b]["string_id"]
        ]
    for field, value in issue.items():
        if isinstance(field, str) and field.startswith("candidate_") and field not in brief:
            if isinstance(value, list):
                brief[field] = deepcopy(value[:8])
            elif isinstance(value, (str, int, float, bool)) or value is None:
                brief[field] = deepcopy(value)
    return brief


def candidate_investigation(validated, ledger):
    """Locate open questions on the original drawing without marking any views as seen."""
    issues = {i["issue_id"]: i for i in validated["issues"]["issues"] if i["status"] == "open"}
    if not issues:
        return []
    topology, result = validated["topology"], validated["result"]
    findings = measured_access_disputes(topology, result["reverse_check"], validated["manifest"]["unresolved"])
    document = review_workflow.build_review_groups({"issues": list(issues.values())})
    groups = [(g["review_group_id"], g) for g in document["groups"]]
    views = defaultdict(list)
    for tile in _tile_specs(issues, groups, ledger, result["region_results"]):
        for key in tile["issue_ids"]:
            views[key].append({"unit_id": tile["unit_id"], "bbox": tile["bbox"], "scale": _tile_scale(tile)})
    targets = defaultdict(list)
    for row in topology["strings"]:
        if row.get("region_id") and row.get("route_id"):
            targets[row["string_id"]].append({field: row[field] for field in
                                              ("string_id", "string_uid", "region_id", "route_id")})
    records = []
    for issue in sorted(issues.values(), key=_priority):
        key = issue["issue_id"]
        record = _issue_brief(issue, topology["modules"])
        record["group"] = issue_group(issue)
        record["wiring_targets"] = [
            target for target in targets.get(issue.get("string_id"), [])
            if all(not issue.get(field) or issue[field] == target[field] for field in ("string_uid", "route_id"))
        ]
        record["views"] = views[key]
        if key in findings:
            record["finding"] = findings[key]
        records.append(record)
    return records


def review_evidence(store: TaskStore, task_id: str, groups: list[str], mode: str = "original",
                    page: int = 1):
    """Return grouped issues together with original or comparison review tiles."""
    if mode not in REVIEW_MODES:
        raise ValueError("mode must be original or comparison")
    if not isinstance(groups, list) or not groups or not all(isinstance(item, str) and item for item in groups):
        raise ValueError("groups must be a non-empty list of review group ids")
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError("page must be a positive integer")
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        issues_document = store.read_artifact(task_id, "issues")
        ledger = store.read_artifact(task_id, "units")
        groups_doc = review_workflow.ensure_review_groups(directory, issues_document, task_id=task_id)
        group_index = review_workflow.review_group_index(groups_doc)
        requested = []
        for group_id in dict.fromkeys(groups):
            if group_id not in group_index:
                raise ValueError(f"Unknown review group {group_id!r}")
            requested.append((group_id, group_index[group_id]))
        issues = {issue["issue_id"]: issue for issue in issues_document.get("issues", [])
                  if isinstance(issue, dict) and isinstance(issue.get("issue_id"), str)}
        regions = (store.read_artifact(task_id, "result")["region_results"]
                   if any(member["type"] == "no_calibration" for _, group in requested
                          for member in group["members"]) else {})
        specs = _tile_specs(issues, requested, ledger, regions)
        pages = max(1, (len(specs) + REVIEW_TILES_PER_PAGE - 1) // REVIEW_TILES_PER_PAGE)
        if page > pages:
            raise ValueError(f"page must be between 1 and {pages}")
        start = (page - 1) * REVIEW_TILES_PER_PAGE
        page_specs = specs[start:start + REVIEW_TILES_PER_PAGE]
        tiles = _render_tiles(store, task_id, page_specs, mode) if page_specs else []
        tile_records = []
        image_bytes = sum(len(tile.get("image") or b"") for tile in tiles)
        overview_tiles = sum(1 for tile in tiles if tile["meta"].get("overview"))
        for tile in tiles:
            meta = tile["meta"]
            record_view(directory, meta["unit_id"], meta["source_ref"], bool(meta.get("full")),
                        bool(meta.get("overlay")), overview=bool(meta.get("overview")))
            tile_records.append({"source_ref": deepcopy(meta["source_ref"]), "unit_id": meta["unit_id"],
                                 "full": bool(meta.get("full")), "overlay": bool(meta.get("overlay")),
                                 "overview": bool(meta.get("overview")), "clarity": meta.get("clarity"),
                                 "scale": meta.get("scale"),
                                 "issue_ids": list(meta.get("issue_ids") or [])})
        review_ref = None
        if tile_records:
            identity = {"task_id": task_id, "groups": [group_id for group_id, _ in requested],
                        "issues_digest": groups_doc["issues_digest"], "mode": mode,
                        "tiles": [{"source_ref": record["source_ref"], "scale": record.get("scale"),
                                   "overview": bool(record.get("overview"))} for record in tile_records]}
            review_ref = "rv_" + hashlib.sha256(_canonical(identity).encode("utf-8")).hexdigest()[:24]
            review_workflow.save_review_view(directory, {
                "schema_version": 1, "task_id": task_id, "review_ref": review_ref,
                "review_group_ids": [group_id for group_id, _ in requested],
                "issues_digest": groups_doc["issues_digest"], "mode": mode,
                "page": page, "pages": pages, "image_bytes": image_bytes,
                "overview_tiles": overview_tiles, "tiles": tile_records,
            })
        located = {issue_id for spec in specs for issue_id in spec["issue_ids"]}
        group_meta = []
        modules = (store.read_artifact(task_id, "topology")["modules"]
                   if any(member["type"] == "original_path_boundary" for _, group in requested
                          for member in group["members"]) else {})
        for group_id, group in requested:
            members = [_issue_brief(issues[member["issue_id"]], modules) for member in group.get("members", [])
                       if member.get("issue_id") in issues]
            members.sort(key=_priority)
            group_meta.append({
                "review_group_id": group_id, "title": group.get("title"),
                **({"inverter_choices": group["inverter_choices"]} if "inverter_choices" in group else {}),
                "cause_keys": group.get("cause_keys"), "issue_count": group.get("issue_count"),
                "open": group.get("open"), "unresolved": group.get("unresolved"),
                "objects": group.get("objects"), "issues": members,
                "unlocated_issue_ids": [i["issue_id"] for i in members if i["issue_id"] not in located],
            })
        meta = {
            "task_id": task_id, "review_ref": review_ref, "mode": mode,
            "page": page, "pages": pages, "next_page": page + 1 if page < pages else None,
            "tiles_total": len(specs), "tiles_returned": len(tiles), "image_bytes": image_bytes,
            "overview_tiles": overview_tiles,
            "groups": group_meta, "tiles": [tile["meta"] for tile in tiles],
            "evidence": ("Original tiles are recorded as viewed evidence and may be cited through review_ref "
                         "on unresolved_group decisions. Comparison tiles are diagnostic only.")
        }
        return {"meta": meta, "tiles": tiles}


__all__ = ["review_evidence"]
