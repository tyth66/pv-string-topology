#!/usr/bin/env python3
"""Merge independent PDF extraction manifests into one region-scoped topology manifest."""

import argparse
import json
from collections import Counter
from copy import deepcopy
from pathlib import Path

from string_ids import rename_issue_ids


def remap_evidence(value, region_names, module_names, identity):
    if isinstance(value, dict):
        if (value.get("file", identity[0]), value.get("sha256", identity[1])) == identity:
            if "region_id" in value:
                value["region_id"] = region_names.get(value["region_id"], value["region_id"])
        for key, item in value.items():
            if key in ("module_id", "from", "to") and isinstance(item, str):
                value[key] = module_names.get(item, item)
            elif key in ("candidate_module_ids", "ordered_module_ids", "member_ids") and isinstance(item, list):
                value[key] = [module_names.get(mid, mid) for mid in item]
            else:
                remap_evidence(item, region_names, module_names, identity)
    elif isinstance(value, list):
        for item in value:
            remap_evidence(item, region_names, module_names, identity)


def original_region(record, regions):
    ref = record.setdefault("source_ref", {})
    matches = [region for region in regions
               if ref.get("region_id", region["region_id"]) == region["region_id"]
               and ref.get("page", region.get("page")) == region.get("page")]
    if len(matches) != 1:
        record_id = record.get("string_id", record.get("module_id"))
        raise ValueError(f"{record_id}: source_ref must identify one PDF region in its input manifest")
    region = matches[0]
    ref["region_id"] = region["region_id"]
    if "page" in region:
        ref.setdefault("page", region["page"])
    return region["region_id"]


def unique_name(candidate, reserved):
    name = candidate
    suffix = 1
    while name in reserved:
        suffix += 1
        name = f"{candidate}-{suffix}"
    reserved.add(name)
    return name


def merge_pdf_regions(manifests):
    manifests = deepcopy(list(manifests))
    if not manifests:
        raise ValueError("At least one manifest is required")
    source = dict(manifests[0]["source"])
    identity = (source.get("file"), source.get("sha256"))
    for manifest in manifests[1:]:
        other = (manifest["source"].get("file"), manifest["source"].get("sha256"))
        if identity != other:
            raise ValueError("All PDF manifests must reference the same file and SHA-256")
    labels_per_id = Counter(label["string_id"] for manifest in manifests for label in manifest["labels"])
    modules_per_id = Counter(module["module_id"] for manifest in manifests
                             for module in manifest["inventory"]["modules"])
    region_lists = [manifest["source"].get("regions") or [{}] for manifest in manifests]
    for index, local in enumerate(region_lists, 1):
        if len(local) == 1:
            local[0].setdefault("region_id", f"R{index}")
        if any(not region.get("region_id") for region in local) or len({r["region_id"] for r in local}) != len(local):
            raise ValueError(f"PDF manifest {index} needs unique region IDs within that manifest")
    region_counts = Counter(r["region_id"] for local in region_lists for r in local)
    used_regions, used_modules, used_strings = set(region_counts), set(modules_per_id), set(labels_per_id)
    regions, modules, labels, routes, unresolved = [], [], [], [], []
    for index, (manifest, local) in enumerate(zip(manifests, region_lists), 1):
        region_names = {rid: unique_name(f"M{index}-{rid}", used_regions) if region_counts[rid] > 1 else rid
                        for rid in (region["region_id"] for region in local)}
        module_names = {}
        for module in manifest["inventory"]["modules"]:
            raw = module["module_id"]
            rid = region_names[original_region(module, local)]
            module_names[raw] = unique_name(f"{rid}-{raw}", used_modules) if modules_per_id[raw] > 1 else raw
        string_names = {}
        for label in manifest["labels"]:
            raw = label["string_id"]
            rid = region_names[original_region(label, local)]
            string_names[raw] = unique_name(f"{raw}@{rid}", used_strings) if labels_per_id[raw] > 1 else raw
            if string_names[raw] != raw:
                label.setdefault("original_string_id", raw)
        for route in manifest["routes"]:
            original_region(route, local)
            route["string_id"] = string_names[route["string_id"]]
            for exclusion in route.get("bridge_exclusions", []):
                exclusion["owner"] = string_names.get(exclusion["owner"], exclusion["owner"])
        for label in manifest["labels"]:
            label["string_id"] = string_names[label["string_id"]]
        remap_evidence(manifest, region_names, module_names, identity)
        regions.extend(local)
        modules.extend(manifest["inventory"]["modules"])
        labels.extend(manifest["labels"])
        routes.extend(manifest["routes"])
        unresolved.extend(rename_issue_ids(manifest.get("unresolved", []), string_names))
    source["regions"] = regions
    for key in ("geometry_completeness", "label_completeness"):
        if any(manifest["source"].get(key) != "complete" for manifest in manifests):
            source[key] = "partial"
    for key in ("inverter_groups", "mppt_inventory", "access_tables", "diagnostics"):
        merged = []
        seen = set()
        for manifest in manifests:
            for item in manifest["source"].get(key, []) or []:
                marker = json.dumps(item, sort_keys=True, ensure_ascii=False)
                if marker not in seen:
                    seen.add(marker)
                    merged.append(item)
        if merged:
            source[key] = merged
    return {"schema_version": "1.0", "source": source,
            "inventory": {"type": "explicit", "modules": modules},
            "labels": labels, "routes": routes, "unresolved": unresolved}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifests", type=Path, nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    merged = merge_pdf_regions([json.loads(path.read_text(encoding="utf-8")) for path in args.manifests])
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"modules": len(merged["inventory"]["modules"]), "labels": len(merged["labels"]),
                      "routes": len(merged["routes"]), "out": str(args.out)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
