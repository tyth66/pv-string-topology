"""Combine regional observations into station wiring and electrical connections."""

from copy import deepcopy

from pv_topology.extract.access.region import apply_region_access
from pv_topology.extract.region_extraction import locate_objects, source_ref
from pv_topology.topology.compile import compile_manifest, expand_grid
from pv_topology.topology.corrections import apply_electrical, apply_geometry, correct_rows
from pv_topology.topology.merge import assign_string_uids, merge_manifests
from pv_topology.workspace.artifacts import ArtifactCache

from .planning import ExtractionPlan
from .regions import RegionObservations


_DEFAULT_JOIN = apply_region_access
_WIRING_CHANGE_TYPES = ("label", "route", "continuation")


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


def _merge_wiring_uncached(plan: ExtractionPlan, observations: RegionObservations) -> dict:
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
    assign_string_uids(manifests)
    problems.extend(apply_geometry(manifests, changes))
    continuations = [item for item in changes if item["type"] == "continuation"]
    manifest, merge = merge_manifests(manifests, continuations)
    return {"manifest": manifest, "merge": merge, "tables": tables, "has_wiring": bool(manifests),
            "results": results, "problems": problems, "references": references}


def _wiring_dependencies(plan: ExtractionPlan, observations: RegionObservations) -> dict:
    changes = [deepcopy(change) for change in plan.changes
               if change["type"] in _WIRING_CHANGE_TYPES]
    manual = None
    if plan.mode == "manual_pdf":
        main_units = []
        for unit in plan.ledger["units"]:
            if unit["source_ref"]["source_id"] != "main":
                continue
            main_units.append((unit, {"unit_id": unit["unit_id"],
                                      "source_ref": deepcopy(unit["source_ref"])}))
        if len(main_units) == 1:
            unit, entry = main_units[0]
            entry["bounds"] = deepcopy(unit["signals"]["bounds"])
        main_units = [entry for _, entry in main_units]
        manual = {"manifest": deepcopy(plan.config["manifest"]), "main_units": main_units}
    return {"mode": plan.mode, "manifests": deepcopy(observations.manifests),
            "changes": changes, "manual": manual}


def _build_wiring(dependencies: dict) -> dict:
    manifests = deepcopy(dependencies["manifests"])
    problems = []
    manual_reference = None
    if dependencies["mode"] == "manual_pdf":
        manual = dependencies["manual"]
        manifest = deepcopy(manual["manifest"])
        manifest.setdefault("unresolved", [])
        manifest.setdefault("routes", [])
        manifest.setdefault("labels", [])
        manifest.setdefault("inventory", {"type": "explicit", "modules": []})
        expand_grid(manifest)
        region = {"source_id": "main", "region_id": "manual", "bounds": None}
        main_units = manual["main_units"]
        if len(main_units) == 1:
            unit = main_units[0]
            region.update(deepcopy(unit["source_ref"]), unit_id=unit["unit_id"],
                          bounds=deepcopy(unit["bounds"]))
        locate_objects(manifest, region)
        manual_reference = source_ref(region)
        manifests.append(manifest)
    assign_string_uids(manifests)
    changes = deepcopy(dependencies["changes"])
    problems.extend(apply_geometry(manifests, changes))
    continuations = [item for item in changes if item["type"] == "continuation"]
    manifest, merge = merge_manifests(manifests, continuations)
    return {"manifest": manifest, "merge": merge, "has_wiring": bool(manifests),
            "problems": problems, "manual_reference": manual_reference}


def merge_wiring(plan: ExtractionPlan, observations: RegionObservations, *,
                 cache: ArtifactCache | None = None) -> dict:
    """Merge in booklet order, retaining separate access observations for matching."""
    if cache is None:
        return _merge_wiring_uncached(plan, observations)
    dependencies = _wiring_dependencies(plan, observations)
    wired = cache.compute("station.merge_wiring", dependencies,
                          lambda: _build_wiring(dependencies), version=4)
    wired = deepcopy(wired)
    problems = deepcopy(observations.problems) + deepcopy(wired["problems"])
    references = deepcopy(observations.references)
    if wired["manual_reference"] is not None:
        references["manual"] = deepcopy(wired["manual_reference"])
    return {"manifest": deepcopy(wired["manifest"]), "merge": deepcopy(wired["merge"]),
            "tables": deepcopy(observations.tables), "has_wiring": wired["has_wiring"],
            "results": deepcopy(observations.results), "problems": problems, "references": references}


def _match_access_uncached(plan: ExtractionPlan, assembly: dict, join) -> dict:
    """Match table rows and apply evidence-backed electrical corrections to a fresh assembly."""
    assembly = deepcopy(assembly)
    assign_string_uids([assembly["manifest"]])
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


def _access_dependencies(plan: ExtractionPlan, assembly: dict) -> dict:
    manifest = assembly["manifest"]
    tables = deepcopy(assembly["tables"])
    reference_source = assembly["references"]
    upstream_problems = assembly["problems"]
    references = {}
    for table in tables:
        region_id = table.get("region_id")
        if region_id and region_id in reference_source:
            references[region_id] = deepcopy(reference_source[region_id])
    changes = [deepcopy(change) for change in plan.changes
               if change["type"] == "access_row"]
    return {"manifest": deepcopy(manifest), "tables": tables,
            "changes": changes,
            "allow_table_labels": bool(tables) and not assembly["has_wiring"]
                                 and not plan.pending and not upstream_problems,
            "references": references}


def _build_access(dependencies: dict, join) -> dict:
    manifest = deepcopy(dependencies["manifest"])
    tables = deepcopy(dependencies["tables"])
    problems = correct_rows(tables, deepcopy(dependencies["changes"]))
    if tables:
        if dependencies["allow_table_labels"] and not problems:
            manifest["labels"] = _table_strings(tables)
        join(manifest, tables)
        regions = manifest["source"].setdefault("regions", [])
        for entry in tables:
            region_id = entry.get("region_id")
            if not region_id:
                continue
            if region_id not in dependencies["references"]:
                raise KeyError(region_id)
            regions.append({**deepcopy(dependencies["references"][region_id]), "role": "access"})
    return {"manifest": manifest, "tables": tables, "problems": problems}


def _electrical_dependencies(plan: ExtractionPlan, manifest: dict) -> dict:
    return {"manifest": deepcopy(manifest),
            "changes": [deepcopy(change) for change in plan.changes
                        if change["type"] == "electrical"]}


def _build_electrical(dependencies: dict) -> dict:
    manifest = deepcopy(dependencies["manifest"])
    apply_electrical(manifest, deepcopy(dependencies["changes"]))
    return {"manifest": manifest}


def _contract_manifest(plan, assembly):
    manifest = assembly["manifest"]
    source = manifest["source"]
    for field in ("device_inventory", "registration_controls"):
        if plan.config.get(field):
            source[field] = plan.config[field]
    return assembly


def match_access(plan: ExtractionPlan, assembly: dict, *, join=apply_region_access,
                 cache: ArtifactCache | None = None) -> dict:
    """Match table rows and apply evidence-backed electrical corrections to a fresh assembly."""
    if cache is None:
        return _contract_manifest(plan, _match_access_uncached(plan, assembly, join))
    assembly = deepcopy(assembly)
    assign_string_uids([assembly["manifest"]])
    access_dependencies = _access_dependencies(plan, assembly)
    if join is _DEFAULT_JOIN:
        joined = cache.compute("station.access_match", access_dependencies,
                               lambda: _build_access(access_dependencies, join), version=1)
    else:
        joined = _build_access(access_dependencies, join)
    joined = deepcopy(joined)
    problems = deepcopy(assembly["problems"]) + deepcopy(joined["problems"])
    manifest = deepcopy(joined["manifest"])
    electrical_dependencies = _electrical_dependencies(plan, manifest)
    electrical = cache.compute("station.electrical", electrical_dependencies,
                               lambda: _build_electrical(electrical_dependencies), version=1)
    manifest = deepcopy(electrical["manifest"])
    manifest["unresolved"].extend(deepcopy(problems))
    manifest.pop("schema_version", None)
    manifest["source"].pop("sha256", None)
    result = deepcopy(assembly)
    result.update(manifest=manifest, tables=deepcopy(joined["tables"]), problems=problems)
    return _contract_manifest(plan, result)


def compile_topology(manifest: dict, *, cache: ArtifactCache | None = None) -> dict:
    """Build ordered strings, serial edges and device connections from a station manifest."""
    if cache is None:
        return compile_manifest(manifest)
    dependencies = {"manifest": deepcopy(manifest)}
    compiled = cache.compute("station.compile", dependencies,
                             lambda: compile_manifest(deepcopy(dependencies["manifest"]), cache=cache),
                             version=5)
    return deepcopy(compiled)


def station_page(store, task_id, page=1, size=10, *, string_uid=None):
    """Read the selected station, rebuilding the task-local model after recovery."""
    from .planning import prepare_plan

    with store.lock(task_id):
        current = store.stations.get(task_id)
        revision = store.station_revision(task_id)
        if current is None or current[0] != revision:
            plan = prepare_plan(store, task_id)
            records = {role: store.read_artifact(task_id, role)
                       for role in ("topology", "manifest", "issues", "result")}
            snapshot = plan.preview_station(records)
            store.stations[task_id] = revision, snapshot
        else:
            snapshot = current[1]
        if string_uid is not None:
            return deepcopy(snapshot.strings(page, size, string_uid=string_uid))
        return deepcopy({"report": snapshot.report, **snapshot.strings(page, size)})
