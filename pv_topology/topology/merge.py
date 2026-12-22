"""Resolve physical module identity before matching or joining string routes."""
from typing import Any

from collections import Counter, defaultdict
from copy import deepcopy

from pv_topology.topology.views import associate_views
from pv_topology.topology.ids import rename_issue_ids
from pv_topology.topology.string_identity import ensure_string_uid


def assign_string_uids(manifests):
    """Assign stable route identities before revisions or route merging."""
    for manifest in manifests:
        region_id = (manifest.get("source") or {}).get("region_id", "")
        for route in manifest.get("routes") or []:
            ensure_string_uid(route, region_id=region_id)


def _geometry(module, transform):
    polygon = module.get("polygon")
    if not polygon:
        left, bottom, right, top = module["bbox"]
        polygon = [(left, bottom), (left, top), (right, bottom), (right, top)]
    horizontal, shear_y, shear_x, vertical, offset_x, offset_y = transform
    if horizontal * vertical == shear_x * shear_y:
        raise ValueError("A region alignment must be invertible.")
    return tuple(sorted((round(horizontal * px + shear_x * py + offset_x, 5),
                         round(shear_y * px + vertical * py + offset_y, 5)) for px, py in polygon))


def _refs(target, entry):
    references = target.setdefault("source_refs", [])
    for item in (target, entry):
        for reference in [item.get("source_ref"), *item.get("source_refs", [])]:
            if reference and reference not in references:
                references.append(reference)


def _unique(base, suffix, used):
    candidate = base
    index = 1
    while candidate in used:
        candidate = f"{base}@{suffix}" if index == 1 else f"{base}@{suffix}-{index}"
        index += 1
    used.add(candidate)
    return candidate


def _modules(manifests, output):
    locations: dict[Any, Any] = {}
    used: set[Any] = set()
    for manifest in manifests:
        source = manifest["source"]
        region_id = source["region_id"]
        transform = source.get("transform") or [1, 0, 0, 1, 0, 0]
        modules = manifest["inventory"]["modules"]
        polygons = [_geometry(module, transform) for module in modules]
        counts = Counter(polygons)
        renamed = {}
        for module, polygon in zip(modules, polygons):
            reference = module.get("source_ref") or {}
            entity = reference.get("entity_handles") or reference.get("seqnos")
            scope = source.get("source_id", "main"), source.get("page"), source.get("layout")
            keys: list[Any] = []
            if entity:
                keys.append(("entity", scope, tuple(entity), polygon))
            if counts[polygon] == 1:
                if source.get("physical_id"):
                    keys.append(("physical", source["physical_id"], polygon))
                elif source.get("visual_hash") and source.get("page"):
                    keys.append(("copy", source.get("source_id", "main"), source["visual_hash"], polygon))
            original = module["module_id"]
            if original in renamed:
                raise ValueError(f"Module {original!r} occurs twice in {region_id}.")
            previous = next((locations[key] for key in keys if key in locations), None)
            if previous is None:
                module["module_id"] = _unique(original, region_id, used)
                output.append(module)
                previous = module
            _refs(previous, module)
            renamed[original] = previous["module_id"]
            for key in keys:
                locations[key] = previous
        for route in manifest["routes"]:
            if route.get("confirmed_segments"):
                route["confirmed_segments"] = [[renamed[mid] for mid in segment]
                                               for segment in route["confirmed_segments"]]
            for field in ("ordered_module_ids", "member_ids"):
                if route.get(field):
                    route[field] = [renamed.get(member, member if len(manifests) == 1 else f"{region_id}:missing:{member}")
                                    for member in route[field]]


def _records(manifests):
    for manifest in manifests:
        labels = manifest["labels"]
        available = set(range(len(labels)))
        by_route, by_name = {}, defaultdict(list)
        for index, label in enumerate(labels):
            if label.get("route_id"):
                by_route[label["route_id"]] = index
            by_name[label["string_id"]].append(index)
        for route in manifest["routes"]:
            route_index = by_route.get(route["route_id"])
            if route_index is None:
                route_index = next((number for number in by_name[route["string_id"]] if number in available), None)
            if route_index in available:
                available.remove(route_index)
                label = labels[route_index]
            else:
                label = {"string_id": route["string_id"], "source_ref": route.get("source_ref")}
            label["route_id"] = route["route_id"]
            yield manifest["source"], label, route
        for index in sorted(available):
            yield manifest["source"], labels[index], None


def _join(records, decisions, issues, summary):
    paths = {route["route_id"]: (label, route) for _, label, route in records if route}
    removed: set[Any] = set()
    for item in decisions:
        first, second = item["from_route_id"], item["to_route_id"]
        if first not in paths or second not in paths or first == second or {first, second} & removed:
            issues.append({"type": "stale_correction", "description": "Continuation endpoints no longer match.",
                           "correction": item})
            continue
        label, route = paths[first]
        other_label, other = paths[second]
        left, right = route.get("ordered_module_ids"), other.get("ordered_module_ids")
        valid = (left and right and item.get("marker") and item.get("basis")
                 and item.get("from_module_id") == left[-1] and item.get("to_module_id") == right[0]
                 and not set(left).intersection(right) and label["string_id"] == other_label["string_id"])
        if not valid:
            issues.append({"type": "invalid_continuation", "description": "Check marker, endpoints and trace order.",
                           "correction": item, "source_refs": [route.get("source_ref"), other.get("source_ref")]})
            continue
        route["ordered_module_ids"] = left + right
        record = dict(item)
        for key, value in (("from_string_uid", route.get("string_uid")),
                           ("to_string_uid", other.get("string_uid"))):
            if value:
                record[key] = value
        route.setdefault("continuations", []).append(record)
        _refs(route, other)
        _refs(label, other_label)
        if item.get("count") is not None:
            label["expected_count"] = item["count"]
        removed.add(second)
        summary["continuations"] += 1
    return [record for record in records if not record[2] or record[2]["route_id"] not in removed]


_DUPLICATE_ELECTRICAL_FIELDS = {"inverter_id": "inverter", "mppt": "mppt", "terminal": "terminal"}
_DUPLICATE_FIELDS = ("expected_count", *_DUPLICATE_ELECTRICAL_FIELDS)


def _duplicate_value(label, field):
    if field == "expected_count":
        return label.get(field)
    status = label.get(f"{_DUPLICATE_ELECTRICAL_FIELDS[field]}_status")
    value = label.get(field)
    if status in ("conflict", "unresolved") or (status and value is None):
        return None
    if value is not None:
        return value
    return (label.get("electrical_assignment") or {}).get(field)


def _duplicate_evidence(label, field):
    if field == "expected_count":
        return None, None
    name = _DUPLICATE_ELECTRICAL_FIELDS[field]
    assignment = label.get("electrical_assignment") or {}
    status = label.get(f"{name}_status")
    if status is None and label.get(field) is None and assignment.get(field) is not None:
        status = assignment.get("status")
    return status, label.get(f"{name}_basis")


def _take_duplicate_value(kept, incoming, field):
    value = _duplicate_value(incoming, field)
    kept[field] = value
    if field == "expected_count":
        return
    name = _DUPLICATE_ELECTRICAL_FIELDS[field]
    status, basis = _duplicate_evidence(incoming, field)
    if status is not None:
        kept[f"{name}_status"] = status
    if basis is not None:
        kept[f"{name}_basis"] = basis
    assignment = kept.get("electrical_assignment")
    if assignment is not None and field in ("mppt", "terminal"):
        assignment[field] = value


def _downgrade_duplicate_field(label, field):
    label[field] = None
    if field == "expected_count":
        return
    name = _DUPLICATE_ELECTRICAL_FIELDS[field]
    label[f"{name}_status"] = "unresolved"
    label[f"{name}_basis"] = "duplicate_view_conflict"
    assignment = label.get("electrical_assignment")
    if assignment is not None and field in ("mppt", "terminal"):
        assignment[field] = None
        assignment["status"] = "conflict"


def _merge_duplicate_fields(kept, incoming, conflicts, conflict_issues, issues):
    for field in _DUPLICATE_FIELDS:
        kept_value, incoming_value = _duplicate_value(kept, field), _duplicate_value(incoming, field)
        if field in conflicts:
            issue = conflict_issues[field]
            if incoming_value is not None and incoming_value not in issue["candidates"]:
                issue["candidates"].append(incoming_value)
                issue["candidates"].sort(key=repr)
            reference = incoming.get("source_ref")
            if reference and reference not in issue["source_refs"]:
                issue["source_refs"].append(reference)
            continue
        if kept_value is None and incoming_value is not None:
            _take_duplicate_value(kept, incoming, field)
            continue
        if kept_value is None or incoming_value is None or kept_value == incoming_value:
            if kept_value == incoming_value and field != "expected_count":
                if kept_value is not None:
                    kept[field] = kept_value
                status, basis = _duplicate_evidence(incoming, field)
                name = _DUPLICATE_ELECTRICAL_FIELDS[field]
                if kept.get(f"{name}_status") is None and status is not None:
                    kept[f"{name}_status"] = status
                if kept.get(f"{name}_basis") is None and basis is not None:
                    kept[f"{name}_basis"] = basis
            continue
        issue = {"type": "duplicate_view_conflict", "description": f"Different {field} in repeated view.",
                 "string_id": kept["string_id"], "field": field,
                 "candidates": sorted((kept_value, incoming_value), key=repr),
                 "source_refs": [kept.get("source_ref"), incoming.get("source_ref")]}
        issues.append(issue)
        conflicts.add(field)
        conflict_issues[field] = issue
        _downgrade_duplicate_field(kept, field)


def _merge_assignment_claims(kept, incoming):
    claims = [claim for assignment in (kept.get("electrical_assignment") or {},
                                        incoming.get("electrical_assignment") or {})
              for claim in assignment.get("claims") or []]
    if not claims:
        return
    target = kept.setdefault("electrical_assignment", {}).setdefault("claims", [])
    for claim in claims:
        if claim not in target:
            target.append(claim)
        _refs(kept, claim)


def _deduplicate(records, issues, summary):
    unique: list[Any] = []
    signatures: dict[Any, Any] = {}
    for source, label, route in records:
        ordered = tuple(route.get("ordered_module_ids") or []) if route else ()
        members = tuple(sorted(route.get("member_ids") or [])) if route else ()
        signature = label["string_id"], min(ordered, ordered[::-1]), members
        previous = signatures.get(signature)
        if previous and (ordered or members):
            kept_label, kept_route, conflicts, conflict_issues = previous
            if (ordered and ordered != tuple(kept_route["ordered_module_ids"])
                    and route.get("direction_basis") == kept_route.get("direction_basis") == "verified_polarity"):
                issues.append({"type": "polarity_conflict", "description": "Opposite verified electrical directions.",
                               "source_refs": [kept_route["source_ref"], route["source_ref"]],
                               "string_id": label["string_id"]})
            _merge_duplicate_fields(kept_label, label, conflicts, conflict_issues, issues)
            _merge_assignment_claims(kept_label, label)
            _refs(kept_label, label)
            _refs(kept_route, route)
            summary["duplicate_routes"] += 1
            continue
        signatures[signature] = label, route, set(), {}
        unique.append((source, label, route))
    return unique


def _merge_views(records, modules, manifests, summary):
    inventory = {m["module_id"]: m for m in modules}
    aliases = {}
    unlabeled = {i["route_id"] for manifest in manifests for i in manifest["unresolved"]
                 if i.get("reason") == "missing_label" and i.get("route_id") and i.get("candidate_labels") == []}
    for matches, report in associate_views(records, modules, unlabeled):
        summary.setdefault("view_matches", []).append(report)
        for detail, primary, step in matches:
            ids = primary.route["ordered_module_ids"][::step]
            for old, new in zip(detail.route["ordered_module_ids"], ids, strict=True):
                _refs(inventory[new], inventory.pop(old))
            detail.route["ordered_module_ids"] = ids
            detail.label["string_id"] = primary.label["string_id"]
            aliases[detail.route["route_id"]] = primary.route
    if not aliases:
        return
    modules[:] = inventory.values()
    for manifest in manifests:
        retained = []
        for issue in manifest["unresolved"]:
            target = aliases.get(issue.get("route_id"))
            if target:
                if issue.get("reason") == "missing_label":
                    continue
                issue["route_id"] = target["route_id"]
            retained.append(issue)
        manifest["unresolved"] = retained
    records.sort(key=lambda record: bool(record[2] and record[2]["route_id"] in aliases))


def merge_manifests(manifests, continuations=()):
    manifests = deepcopy(manifests)
    assign_string_uids(manifests)
    frames = {manifest["source"].get("coordinate_frame") for manifest in manifests}
    frames.discard(None)
    if len(frames) > 1:
        raise ValueError(f"Mixed geometry coordinate frames: {sorted(frames)}")
    source: dict[str, Any] = {"regions": [], "inverter_groups": []}
    if frames:
        source["coordinate_frame"] = frames.pop()
    merged: dict[str, Any] = {"source": source, "inventory": {"type": "explicit", "modules": []},
                             "routes": [], "labels": [], "unresolved": []}
    summary: dict[str, Any] = {"duplicate_routes": 0, "continuations": 0, "conflicts": 0, "renamed": []}
    for manifest in manifests:
        current = manifest["source"]
        region = {**next(iter(current.get("regions", [])), {}),
                  **{key: value for key, value in current.items() if key not in ("regions", "inverter_groups")}}
        source["regions"].append(region)
        source["inverter_groups"].extend(current.get("inverter_groups", []))
    _modules(manifests, merged["inventory"]["modules"])
    issues = merged["unresolved"]
    records = _join(list(_records(manifests)), continuations, issues, summary)
    _merge_views(records, merged["inventory"]["modules"], manifests, summary)
    records = _deduplicate(records, issues, summary)
    counts = Counter(label["string_id"] for _, label, _ in records)
    names: Any = defaultdict(dict)
    used: set[Any] = set()
    repeated: Any = defaultdict(list)
    for region, label, route in records:
        region_id = region["region_id"]
        raw = label["string_id"]
        preferred = f"{raw}@{region_id}" if counts[raw] > 1 else raw
        string_id = _unique(preferred, region_id, used)
        names[region_id][raw] = string_id
        if string_id != raw:
            label.setdefault("original_string_id", raw)
            summary["renamed"].append(string_id)
            repeated[raw].append({"string_id": string_id, "region_id": region_id,
                                  "route_id": label.get("route_id"), "source_ref": label.get("source_ref"),
                                  "inverter_id": label.get("inverter_id"), "physical_id": region.get("physical_id")})
        label["string_id"] = string_id
        merged["labels"].append(label)
        if route:
            route["string_id"] = string_id
            merged["routes"].append(route)
    for raw, candidates in repeated.items():
        if any(all(item[key] for item in candidates) and len({item[key] for item in candidates}) == len(candidates)
               for key in ("inverter_id", "physical_id")):
            continue
        issues.append({"type": "repeated_string", "description": f"Check repeated label {raw} for version or continuation.",
                       "original_string_id": raw, "source_refs": [item["source_ref"] for item in candidates],
                       "candidates": candidates})
        summary["conflicts"] += 1
    for manifest in manifests:
        region_id = manifest["source"]["region_id"]
        for item in manifest["unresolved"]:
            issues.append({"region_id": region_id, **rename_issue_ids(item, names[region_id])})
    source["unit_merge"] = summary
    return merged, summary
