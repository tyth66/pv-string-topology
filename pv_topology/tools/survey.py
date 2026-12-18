"""Neutral booklet groups and isolated first measurements over original drawings."""

from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

from pv_topology.workflow.units import _plan_region
from .inspection import _pdf_access_calibration
from .planning import ExtractionPlan
from .regions import collect_regions, run_regions, RegionObservations
from .station import merge_wiring, match_access, compile_topology


def observation_groups(units):
    groups = defaultdict(list)
    for unit in units:
        s = unit["signals"]
        key = (unit["kind"], bool(s.get("array_like") or s.get("module_like") or s.get("module_layer")),
               bool(s.get("linework") or s.get("wire_layer")),
               bool(s.get("label_count")), bool(s.get("access_headings") or s.get("mppt_tokens")),
               bool(s.get("raster_fraction", 0) > .5))
        groups[key].append(unit)
    result = []
    for (kind, outline, line, labels, table, raster), entries in groups.items():
        # Sparse or dense outliers get a closer look, never an automatic exclusion.
        attention = set()
        for feature in ("array_like", "linework", "label_count"):
            values = [u["signals"].get(feature) or 0 for u in entries]
            typical = median(values)
            if typical and len(entries) >= 3:
                attention.update(u["unit_id"] for u, n in zip(entries, values)
                                 if n < typical / 2 or n > typical * 2)
        for i in range(0, len(entries), 8):
            ids = [u["unit_id"] for u in entries[i:i + 8]]
            detail = ids if raster or table and outline else [uid for uid in ids if uid in attention]
            result.append(dict(kind=kind, outlines=outline, lines=line, labels=labels, table_text=table,
                               raster=raster, units=ids, inspect_detail=detail))
    return result


def trial_plan(task_id, task, units, *, inputs):
    regions = []
    counters, registry = {}, set()
    for unit in units:
        signals = unit["signals"]
        if unit["kind"] == "page" and (signals.get("access_headings") or signals.get("mppt_tokens")):
            regions.append(_plan_region(unit, {"decision": "extract"}, {"role": "access"}, counters, registry))
        if unit["kind"] == "layout":
            layers = signals.get("access_layer_candidates", {})
            tables = layers.get("access_table_layer_candidates", [])
            texts = layers.get("access_text_layer_candidates", [])
            if len(tables) == 1 and texts:
                spec = {"access_table_layer": tables[0], "access_text_layer": texts}
                regions.append(_plan_region(unit, {"decision": "extract"}, {"role": "access", "access": spec},
                                            counters, registry))
        if not (((signals.get("array_like") or signals.get("module_like")) and signals.get("linework"))
                or signals.get("module_layer") or "wiring" in unit["suggested"]["roles"]):
            continue
        regions.append(_plan_region(unit, {"decision": "extract"}, {"role": "wiring"}, counters, registry))
    mode = "pdf" if Path(task["drawing"]).suffix.lower() == ".pdf" else "cad_auto"
    return ExtractionPlan(task_id, task, {}, mode, {"units": units, "decisions": {}}, regions, [], [], [], inputs=inputs)


def trial_summary(plan, batches):
    observations = RegionObservations([], [], {}, [], {})
    for batch in batches:
        observations.manifests.extend(batch.manifests)
        observations.tables.extend(batch.tables)
        observations.problems.extend(batch.problems)
        observations.results.update(batch.results)
        observations.references.update(batch.references)
    results = observations.results
    summary = {"regions": [{"unit_id": r["unit_id"], "region_id": key, "status": r["status"],
                            "role": r["role"], "routes": r.get("routes"), "modules": r.get("modules"), "rows": r.get("rows"),
                            "source_ref": observations.references[key]} for key, r in results.items()],
               "problems": observations.problems, "topology": None}
    if observations.manifests or observations.tables:
        try:
            assembly = match_access(plan, merge_wiring(plan, observations))
            summary["topology"] = compile_topology(assembly["manifest"])
            summary["problems"] = assembly["manifest"].get("unresolved", [])
        except ValueError as error:
            summary["problems"].append({"type": "merge_failed", "description": str(error)})
    return summary


def measure_batch(plan, directory, regions):
    units = {u["unit_id"]: u for u in plan.ledger["units"]}
    prepared, failures = [], []
    for region in regions:
        if region["role"] == "access" and "page" in region:
            source = plan.task["sources"][region["source_id"]]
            key = region["unit_id"]
            try:
                calibration = _pdf_access_calibration(units[key], Path(source["drawing"]), key, None, 0, 1, 0)
            except (ValueError, OSError) as error:
                failures.append((region, {"status": "failed", "error": str(error)}))
                continue
            if calibration["access"]:
                region = {**region, "access": calibration["access"]}
        prepared.append(region)
    measured = run_regions(directory, plan.task, plan.ledger, prepared, plan.config)
    if failures:
        failed = collect_regions(failures, [])
        measured.results.update(failed.results)
        measured.references.update(failed.references)
        measured.problems.extend(failed.problems)
    return measured


def compare_scope(trial, scope):
    selected = {key for key, d in scope["decisions"].items()
                if d["decision"] == "extract" and not d.get("duplicate_of")
                and ("wiring" in d["roles"] or any(r["role"] == "wiring" for r in d.get("regions", [])))}
    measured = {r["unit_id"] for r in trial["regions"] if r["status"] == "done" and r["routes"]}
    chosen_access = {key for key, d in scope["decisions"].items()
                     if not d.get("duplicate_of") and d["decision"] != "ignore"
                     and ("access" in d["roles"] or any(r["role"] == "access" for r in d.get("regions", [])))}
    measured_access = {r["unit_id"] for r in trial["regions"] if r["status"] == "done" and r["rows"]}
    count = scope["count"]["revisions"][-1]["count"] if scope.get("count") else None
    candidate_count = (trial["topology"] or {}).get("summary", {}).get("string_count")
    groups = Counter(p.get("type") or p.get("reason") or "unknown" for p in trial["problems"])
    conflicts = sorted({p["string_id"] for p in trial["problems"] if p.get("string_id")
                        and p.get("type") in {"access_table_conflict", "access_table_count_conflict", "shared_access_row"}})
    return {"access_conflict_count": len(conflicts), "access_conflict_examples": conflicts[:10],
            "access_outside_scope": sorted(measured_access - chosen_access),
            "access_not_measured": sorted(chosen_access - measured_access),
            "independent_count": count,
            "count_difference": candidate_count - count if candidate_count is not None and count is not None else None,
            "problem_groups": dict(groups), "outside_scope": sorted(measured - selected), "not_measured": sorted(selected - measured),
            "summary": (trial["topology"] or {}).get("summary"), "regions": trial["regions"][:20],
            "region_count": len(trial["regions"]), "problems": [{k: p[k] for k in ("unit_id", "region_id", "type", "reason", "string_id", "source_ref")
                                                      if k in p} for p in trial["problems"][:5]],
            "problem_count": len(trial["problems"])}
