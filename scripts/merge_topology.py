"""Resolve physical module identity before matching or joining string routes."""

from collections import Counter, defaultdict
from copy import deepcopy

from string_ids import rename_issue_ids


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
    locations, used = {}, set()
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
            keys = []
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
            index = by_route.get(route["route_id"])
            if index is None:
                index = next((number for number in by_name[route["string_id"]] if number in available), None)
            if index in available:
                available.remove(index)
                label = labels[index]
            else:
                label = {"string_id": route["string_id"], "source_ref": route.get("source_ref")}
            label["route_id"] = route["route_id"]
            yield manifest["source"], label, route
        for index in sorted(available):
            yield manifest["source"], labels[index], None


def _join(records, decisions, issues, summary):
    paths = {route["route_id"]: (label, route) for _, label, route in records if route}
    removed = set()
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
        route.setdefault("continuations", []).append(item)
        _refs(route, other)
        _refs(label, other_label)
        if item.get("count") is not None:
            label["expected_count"] = item["count"]
        removed.add(second)
        summary["continuations"] += 1
    return [record for record in records if not record[2] or record[2]["route_id"] not in removed]


def _deduplicate(records, issues, summary):
    unique, signatures = [], {}
    for source, label, route in records:
        ordered = tuple(route.get("ordered_module_ids") or []) if route else ()
        members = tuple(sorted(route.get("member_ids") or [])) if route else ()
        signature = label["string_id"], min(ordered, ordered[::-1]), members
        previous = signatures.get(signature)
        if previous and (ordered or members):
            kept_label, kept_route = previous
            if (ordered and ordered != tuple(kept_route["ordered_module_ids"])
                    and route.get("direction_basis") == kept_route.get("direction_basis") == "verified_polarity"):
                issues.append({"type": "polarity_conflict", "description": "Opposite verified electrical directions.",
                               "source_refs": [kept_route["source_ref"], route["source_ref"]],
                               "string_id": label["string_id"]})
            for key in ("expected_count", "inverter_id", "mppt", "terminal", "electrical_assignment"):
                if label.get(key) is not None and kept_label.get(key) is None:
                    kept_label[key] = label[key]
                elif label.get(key) is not None and label[key] != kept_label.get(key):
                    issues.append({"type": "duplicate_view_conflict", "description": f"Different {key} in repeated view.",
                                   "string_id": label["string_id"], "candidates": [kept_label[key], label[key]],
                                   "source_refs": [kept_label.get("source_ref"), label.get("source_ref")]})
            _refs(kept_label, label)
            _refs(kept_route, route)
            summary["duplicate_routes"] += 1
            continue
        signatures[signature] = label, route
        unique.append((source, label, route))
    return unique


def merge_manifests(manifests, continuations=()):
    manifests = deepcopy(manifests)
    source = {"regions": [], "inverter_groups": []}
    merged = {"source": source, "inventory": {"type": "explicit", "modules": []},
              "routes": [], "labels": [], "unresolved": []}
    summary = {"duplicate_routes": 0, "continuations": 0, "conflicts": 0, "renamed": []}
    for manifest in manifests:
        current = manifest["source"]
        region = {**next(iter(current.get("regions", [])), {}),
                  **{key: value for key, value in current.items() if key not in ("regions", "inverter_groups")}}
        source["regions"].append(region)
        source["inverter_groups"].extend(current.get("inverter_groups", []))
    _modules(manifests, merged["inventory"]["modules"])
    issues = merged["unresolved"]
    records = _join(list(_records(manifests)), continuations, issues, summary)
    records = _deduplicate(records, issues, summary)
    counts = Counter(label["string_id"] for _, label, _ in records)
    names, used, repeated = defaultdict(dict), set(), defaultdict(list)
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
