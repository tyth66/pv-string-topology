"""Keep CAD entity provenance when combining independent extraction regions."""

from collections import Counter

from string_ids import rename_issue_ids


def merge_cad_regions(regions, manifests):
    manifests = list(manifests)
    source = dict(manifests[0]["source"])
    source["regions"] = [{"region_id": region["region_id"], "layout": region.get("layout", "Model"),
                          "bounds": region["bounds"], "mode": region["mode"]} for region in regions]
    for key in ("geometry_completeness", "label_completeness"):
        if any(m["source"][key] != "complete" for m in manifests):
            source[key] = "partial"
    names = Counter(label["string_id"] for manifest in manifests for label in manifest["labels"])
    modules, labels, routes, issues = [], [], [], []
    for region, manifest in zip(source["regions"], manifests):
        rid, layout = region["region_id"], region["layout"]
        renamed = {}
        for module in manifest["inventory"]["modules"]:
            module["source_ref"] = {"region_id": rid, "layout": layout,
                                    "entity_handles": [module["source_entity_handle"]]}
            modules.append(module)
        for label in manifest["labels"]:
            raw_id = label["string_id"]
            original_id = label.get("original_string_id", raw_id)
            sid = f"{raw_id}@{rid}" if names[raw_id] > 1 else raw_id
            renamed[raw_id] = sid
            label["string_id"] = sid
            label["original_string_id"] = original_id
            label["source_ref"]["region_id"] = rid
            labels.append(label)
            if sid != raw_id:
                issues.append({"description": f"CAD string label {raw_id} appears in more than one extracted region.",
                               "string_id": sid, "original_string_id": original_id,
                               "source_ref": label["source_ref"]})
        for route in manifest["routes"]:
            route["string_id"] = renamed[route["string_id"]]
            handles = route["source_entity_handles"] if "source_entity_handles" in route else [route["source_line_handle"]]
            route["source_ref"] = {"region_id": rid, "layout": layout, "entity_handles": handles}
            if "terminal_handles" in route:
                route["source_ref"]["terminal_handles"] = route["terminal_handles"]
            routes.append(route)
        for issue in manifest["unresolved"]:
            issues.append({**rename_issue_ids(issue, renamed), "region_id": rid})
    return {"schema_version": "1.0", "source": source, "inventory": {"type": "explicit", "modules": modules},
            "labels": labels, "routes": routes, "unresolved": issues}
