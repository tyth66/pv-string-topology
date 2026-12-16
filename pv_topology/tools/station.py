"""Combine regional observations into station wiring and electrical connections."""

from copy import deepcopy

from pv_topology.extract.access.region import apply_region_access
from pv_topology.extract.region_extraction import locate_objects, source_ref
from pv_topology.topology.compile import compile_manifest, expand_grid
from pv_topology.topology.corrections import apply_electrical, apply_geometry, correct_rows
from pv_topology.topology.merge import merge_manifests

from .planning import ExtractionPlan
from .regions import RegionObservations


def _table_strings(tables):
    labels = {}
    for table in tables:
        for row in table["rows"]:
            string_id = row["string_id"]
            if not string_id:
                continue
            labels.setdefault(string_id, {"string_id": string_id, "label_text": string_id,
                                          "group_id": row.get("group_id"), "source_ref": row["source_ref"],
                                          "region_id": table["region_id"], "evidence": "access_row"})
    return list(labels.values())


def merge_wiring(plan: ExtractionPlan, observations: RegionObservations) -> dict:
    """Merge in booklet order, retaining separate access observations for matching."""
    manifests, tables, results, problems, references = deepcopy(observations)
    changes = plan.changes
    if plan.mode == "manual_pdf":
        main_units = [unit for unit in plan.ledger["units"] if unit["source_ref"]["source_id"] == "main"]
        manifest = deepcopy(plan.config["manifest"])
        manifest.setdefault("unresolved", [])
        manifest.setdefault("routes", [])
        manifest.setdefault("labels", [])
        manifest.setdefault("inventory", {"type": "explicit", "modules": []})
        expand_grid(manifest)
        region = {"source_id": "main", "region_id": "manual", "bounds": None}
        if len(main_units) == 1:
            unit = main_units[0]
            region.update(unit["source_ref"], unit_id=unit["unit_id"], bounds=unit["signals"]["bounds"])
        locate_objects(manifest, region)
        references["manual"] = source_ref(region)
        manifests.append(manifest)
    problems.extend(apply_geometry(manifests, changes))
    continuations = [item for item in changes if item["type"] == "continuation"]
    manifest, merge = merge_manifests(manifests, continuations)
    return {"manifest": manifest, "merge": merge, "tables": tables, "has_wiring": bool(manifests),
            "results": results, "problems": problems, "references": references}


def match_access(plan: ExtractionPlan, assembly: dict, *, join=apply_region_access) -> dict:
    """Match table rows and apply evidence-backed electrical corrections to a fresh assembly."""
    assembly = deepcopy(assembly)
    manifest, tables = assembly["manifest"], assembly["tables"]
    references, problems = assembly["references"], assembly["problems"]
    changes = plan.changes
    problems.extend(correct_rows(tables, changes))
    if tables:
        if not assembly["has_wiring"] and not problems and not plan.pending:
            manifest["labels"] = _table_strings(tables)
        join(manifest, tables)
        manifest["source"].setdefault("regions", []).extend(
            {**references[entry["region_id"]], "role": "access"} for entry in tables if entry.get("region_id"))
    apply_electrical(manifest, changes)
    manifest["unresolved"].extend(problems)
    manifest.pop("schema_version", None)
    manifest["source"].pop("sha256", None)
    return assembly


def compile_topology(manifest: dict) -> dict:
    """Build ordered strings, serial edges and device connections from a station manifest."""
    return compile_manifest(manifest)
