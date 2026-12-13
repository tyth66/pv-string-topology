"""Replay evidence-backed changes against the original regional extractions."""

from collections import Counter

from region_extraction import fingerprint
from string_ids import rename_issue_ids


def correction_key(change):
    kind = change["type"]
    if kind == "unresolved":
        return kind, change["issue_id"]
    if kind == "continuation":
        return kind, change["from_route_id"], change["to_route_id"]
    if kind == "access_row":
        return kind, change["region_id"], change["row_id"]
    if kind in ("label", "route", "electrical"):
        return kind, change["region_id"], change["route_id"]
    raise ValueError(f"Unknown correction type {kind!r}")


def update_changes(previous, changes, issues):
    stored = {}
    for entry in previous:
        key = correction_key(entry)
        if entry["type"] == "electrical":
            field = next(name for name in ("inverter_id", "mppt", "terminal") if name in entry)
            key = (*key, field)
        stored[key] = entry
    open_issues = {item["issue_id"]: item for item in issues}
    for index, item in enumerate(changes):
        key = correction_key(item)
        if item.get("remove"):
            stored.pop(key, None)
            if item["type"] == "electrical":
                for field in ("inverter_id", "mppt", "terminal"):
                    stored.pop((*key, field), None)
            continue
        kind = item["type"]
        if kind == "unresolved":
            issue = open_issues.get(item["issue_id"])
            if not issue or not issue["can_defer"]:
                raise ValueError("Only an existing evidence question can be closed as unresolved.")
            references = item.get("checked_refs")
            if not (item.get("reason", "").strip() and isinstance(references, list) and references
                    and all(isinstance(ref, dict) and any(ref.get(field) for field in (
                        "page", "layout", "unit_id", "region_id", "route_id", "string_id")) for ref in references)):
                raise ValueError("An unresolved question needs reason and checked_refs with source locations.")
        elif kind == "label":
            bounds = item.get("bbox", [])
            if not item.get("string_id") or len(bounds) != 4 or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]:
                raise ValueError("A label correction requires string_id and bbox.")
            if "count" in item and (not isinstance(item["count"], int) or item["count"] < 1):
                raise ValueError("A label count must be a positive integer.")
        elif kind == "route":
            if bool(item.get("ordered_module_ids")) == bool(item.get("member_ids")) or not item.get("basis"):
                raise ValueError("A route correction requires basis and one ordered or unordered member list.")
        elif kind == "access_row":
            if not item.get("basis") or not {"string_id", "count", "inverter_id", "mppt", "terminal"}.intersection(item):
                raise ValueError("An access row correction needs a cell and its basis.")
            item = {**stored.get(key, {}), **item}
        elif kind == "electrical":
            target = f"corrections[{index}] electrical route {item['route_id']}"
            if "inverter" in item:
                raise ValueError(f"{target} has invalid field 'inverter'. Use 'inverter_id'.")
            fields = [name for name in ("inverter_id", "mppt", "terminal") if name in item]
            if not item.get("basis") or not fields:
                raise ValueError(f"{target} requires basis and at least one of inverter_id, mppt, terminal.")
            if item.get("status", "confirmed") not in ("confirmed", "inferred", "unresolved"):
                raise ValueError("Invalid electrical evidence status.")
            for field in fields:
                stored[(*key, field)] = {name: value for name, value in item.items()
                                        if name not in fields or name == field}
            continue
        stored[key] = item
    return list(stored.values())


def _stale(item):
    return {"type": "stale_correction", "region_id": item.get("region_id"), "route_id": item.get("route_id"),
            "description": "Original target no longer matches. Recheck the source, replace or remove the correction.",
            "correction": item}


def _label(manifest, route, change):
    original = route["string_id"]
    label = next((entry for entry in manifest["labels"] if entry.get("route_id") == route["route_id"]), None)
    if label is None:
        label = {"route_id": route["route_id"], "region_id": change["region_id"]}
        manifest["labels"].append(label)
    string_id = change["string_id"]
    group = change.get("group_id") or string_id.rsplit("-", 1)[0]
    reference = {key: value for key, value in route["source_ref"].items()
                 if key in ("page", "layout", "source_id", "region_id", "coordinate_frame", "unit_id")}
    reference.update(bbox=change["bbox"], manual=True)
    if original != string_id:
        for key in ("original_string_id", "electrical_assignment", "inverter_claims", "count_claims", "expected_count"):
            label.pop(key, None)
    route["string_id"] = string_id
    label.update(string_id=string_id, group_id=group, label_text=change.get("label_text", string_id),
                 source_ref=reference, evidence=change.get("basis", "Source label crop"))
    if not label.get("inverter_claims") and "-" in string_id:
        label["inverter_claims"] = [{"inverter_id": group, "source": "manual_label"}]
    if "count" in change:
        label.update(expected_count=change["count"], count_claims=[
            {"count": change["count"], "source_ref": reference, "label_text": label["label_text"]}])
    remaining = []
    for issue in manifest["unresolved"]:
        reason = issue.get("reason") or issue.get("type")
        if issue.get("route_id") == route["route_id"] and reason in ("missing_label", "pdf_plan_count"):
            continue
        if reason == "pdf_label_route_match" and issue["source_ref"].get("bbox") == change["bbox"]:
            continue
        remaining.append(rename_issue_ids(issue, {original: string_id}))
    manifest["unresolved"] = remaining


def apply_geometry(manifests, changes):
    routes = {(manifest["source"]["region_id"], route["route_id"]): (manifest, route)
              for manifest in manifests for route in manifest["routes"]}
    problems = []
    for change in changes:
        if change["type"] not in ("label", "route"):
            continue
        target = routes.get((change["region_id"], change["route_id"]))
        if not target:
            problems.append(_stale(change))
            continue
        manifest, route = target
        if change["type"] == "label":
            _label(manifest, route, change)
            continue
        members = change.get("ordered_module_ids") or change["member_ids"]
        known = {module["module_id"] for module in manifest["inventory"]["modules"]}
        if set(members) - known:
            problems.append(_stale(change))
            continue
        route.pop("row_runs", None)
        route.pop("member_ids", None)
        route.pop("ordered_module_ids", None)
        if "ordered_module_ids" in change:
            route.update(ordered_module_ids=change["ordered_module_ids"], status="traced",
                         direction_basis=change.get("direction_basis", "canonical"))
        else:
            route.update(member_ids=change["member_ids"], status="membership_only")
        route["trace_evidence"] = [change["basis"]]
        for label in manifest["labels"]:
            if label.get("route_id") == route["route_id"] and label.get("count_claims"):
                label["expected_count"] = label["count_claims"][0]["count"]
        manifest["unresolved"] = [issue for issue in manifest["unresolved"]
                                  if not (issue.get("route_id") == route["route_id"]
                                          and issue.get("reason") in ("ambiguous_crossings", "pdf_plan_count"))]
    for manifest in manifests:
        if manifest["routes"] and all(label.get("label_text") for label in manifest["labels"]):
            manifest["unresolved"] = [item for item in manifest["unresolved"] if item.get("reason") != "no_labels"]
    return problems


def correct_rows(tables, changes):
    rows = {}
    for table in tables:
        for row in table.get("rows", []):
            rows[table["region_id"], row["row_id"]] = row
    problems = []
    for change in changes:
        if change["type"] != "access_row":
            continue
        row = rows.get((change["region_id"], change["row_id"]))
        if not row:
            problems.append(_stale(change))
            continue
        row["original"] = dict(row)
        for field in ("string_id", "count", "inverter_id", "mppt", "terminal"):
            if field in change:
                row[field] = change[field]
        row["basis"] = change["basis"]
        row["candidates"] = [entry for entry in row.get("candidates", []) if entry["field"] not in change]
    return problems


def apply_electrical(manifest, changes):
    labels = {item["route_id"]: item for item in manifest["labels"] if item.get("route_id")}
    for change in changes:
        if change["type"] != "electrical":
            continue
        label = labels.get(change["route_id"])
        if not label or label["source_ref"].get("region_id") != change["region_id"]:
            manifest["unresolved"].append(_stale(change))
            continue
        for field, name in (("inverter_id", "inverter"), ("mppt", "mppt"), ("terminal", "terminal")):
            if field not in change:
                continue
            label[field] = change[field]
            label[f"{name}_status"] = change.get("status", "confirmed") if change[field] is not None else "unresolved"
            label[f"{name}_basis"] = change["basis"]
            if field == "inverter_id":
                label.pop("inverter_claims", None)
            else:
                label.setdefault("electrical_assignment", {})[field] = change[field]
        if change.get("source_ref"):
            label.setdefault("source_refs", []).append(change["source_ref"])


def review_issues(problems, changes, references):
    resolved = {item["issue_id"]: item for item in changes if item["type"] == "unresolved"}
    results = {}
    for problem in problems:
        item = dict(problem)
        kind = item.get("type") or item.get("reason") or "source_review"
        reference = item.get("source_ref") or next(iter(item.get("source_refs") or []), {}) or {}
        region_id = item.get("region_id") or reference.get("region_id")
        item.update(type=kind, region_id=region_id, source_ref={**references.get(region_id, {}), **reference})
        item.setdefault("question", item.get("description") or kind)
        item["can_defer"] = kind not in {"unit_failed", "unclassified", "stale_correction", "empty_scope",
                                         "missing_result", "source_changed", "no_calibration", "invalid_continuation",
                                         "membership_inconsistency", "order_inconsistency", "edge_inconsistency",
                                         "module_string_mismatch", "series_index_mismatch"}
        issue_id = f"{region_id or 'book'}-{fingerprint(item)[:16]}"
        item["issue_id"] = issue_id
        item["status"] = "open"
        if item["can_defer"] and issue_id in resolved:
            decision = resolved[issue_id]
            item.update(status="unresolved", checked_refs=decision["checked_refs"], resolution=decision["reason"])
        results[issue_id] = item
    counts = Counter(item["status"] for item in results.values())
    return {"issues": list(results.values()), "open": counts["open"], "unresolved": counts["unresolved"]}
