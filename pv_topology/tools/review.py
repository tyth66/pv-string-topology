"""Original-image review evidence atlases for grouped issues."""

from __future__ import annotations

from copy import deepcopy
import hashlib
from math import isfinite

from pv_topology.workflow import review as review_workflow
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
    unique = {}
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
    buckets = {}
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
    if issue["type"] in {"original_path_boundary", "module_membership_unresolved", "unexplained_wiring"}:
        return 4
    return 5


def _adjacent_counts(left, right):
    if (right.get("reason") != left["reason"] or left["region_id"] != right["region_id"]
            or left["traced_count"] + right["traced_count"] != left["declared_count"] + right["declared_count"]):
        return False
    return any(a.get("unit_id") and a["unit_id"] == b.get("unit_id")
               and a.get("coordinate_frame") == b.get("coordinate_frame")
               and a.get("region_id") == b.get("region_id") != left["region_id"]
               and _boxes_overlap(a["bbox"], b["bbox"])
               for a in left["source_refs"] for b in right["source_refs"])


def review_focus(document, issues_document, ledger, regions):
    """Plan representative crops without registering any original views."""
    issues = {issue["issue_id"]: issue for issue in issues_document["issues"]}
    ready = []
    for group in document["groups"]:
        if group["open"]:
            lead = min((issues[m["issue_id"]] for m in group["members"] if m["status"] != "unresolved"),
                       key=_priority)
            ready.append((group, lead))
    ready.sort(key=lambda item: _priority(item[1]))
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
        fields = ("type", "reason", "region_id", "string_id", "declared_count", "traced_count",
                  "related_code", "printed_code", "missing", "observed", "access_group", "mppt")
        focus.append({"groups": [gid for gid, _ in requested], "blocking": not lead["can_defer"],
                      "examples": [{k: i[k] for k in fields if i.get(k) is not None} for _, i in batch[:2]],
                      "tiles": len(specs), "first_units": [s["unit_id"] for s in specs[:REVIEW_TILES_PER_PAGE]]})
        if len(focus) == 3:
            break
    return focus


def _render_tiles(store, task_id, specs, mode):
    overlay = mode == "comparison"
    factor = 1.0
    while True:
        tiles = []
        for spec in specs:
            scale = REVIEW_INITIAL_SCALE
            if ((spec["table_review"] or spec["outline_seqnos"])
                    and spec["source_ref"]["coordinate_frame"] == "pdf_display_pt"):
                x0, y0, x1, y1 = spec["bbox"]
                scale = max(scale, min(8.0, 600 / max(x1 - x0, y1 - y0)))
            scale = max(REVIEW_MIN_SCALE, scale * factor)
            record = render_unit(store, task_id, spec["unit_id"], spec["bbox"], scale, overlay)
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
