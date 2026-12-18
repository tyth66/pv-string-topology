"""Whole-book coverage, electrical checks and issue review."""

from collections import Counter
from copy import deepcopy
import hashlib
from pathlib import Path

from pv_topology.contracts import ARTIFACT_PATHS as ROLES
from pv_topology.contracts.snapshot import relation_metrics
from pv_topology.extract.discovery import cad_rectangles
from pv_topology.topology.checks import collect_issues
from pv_topology.topology.corrections import review_issues
from pv_topology.workflow.glyph_evidence import glyph_review_summary
from pv_topology.workflow.units import _drawing_document, pending_review, scan_without_outlines
from pv_topology.workspace.artifacts import ArtifactCache

from .cross_page import consolidate_access_checks
from .planning import ExtractionPlan
from .reverse import reverse_check


def _label_candidates(manifest, references):
    labelled = {label["string_id"] for label in manifest["labels"] if label.get("label_text")}
    candidates = {}
    for route in manifest["routes"]:
        ref = route.get("source_ref") or {}
        if route["string_id"] in labelled or "unit_id" not in ref:
            continue
        bounds = references.get(ref["region_id"], {}).get("bbox")
        crop = ref.get("bbox") or bounds
        if not crop:
            continue
        margin = max(crop[2] - crop[0], crop[3] - crop[1]) * .3 or 1
        crop = [crop[0] - margin, crop[1] - margin, crop[2] + margin, crop[3] + margin]
        if bounds:
            crop = [max(crop[0], bounds[0]), max(crop[1], bounds[1]),
                    min(crop[2], bounds[2]), min(crop[3], bounds[3])]
        candidates.setdefault(ref["unit_id"], []).append({**ref, "route_id": route["route_id"], "bbox": crop})
    return candidates


def _unit_results(results):
    units = {}
    for record in results.values():
        entry = units.setdefault(record["unit_id"], {"status": "done", "error": None,
                                                     "modules": 0, "strings": 0, "routes": 0})
        if record["status"] != "done" and entry["status"] != "failed":
            entry.update(status=record["status"], error=record["error"])
        for key in ("modules", "strings", "routes"):
            entry[key] += record.get(key, 0)
    return units


def _module_check(topology, config, checks, complete):
    summary = topology["summary"]
    counts = [item["declared_module_count"] for item in topology["strings"]]
    totals = {"design": config.get("declared_totals", {}).get("module_count"),
              "inventory": summary["module_count"], "assigned": summary["assigned_module_count"],
              "string_total": sum(counts) if counts and None not in counts else None}
    known = {value for value in totals.values() if value is not None}
    consistent = None
    if complete:
        if len(known) > 1 or any(item["type"] == "count_mismatch" for item in checks):
            consistent = False
        elif None not in totals.values():
            consistent = True
    return {**totals, "consistent": consistent}


def _coverage(ledger, pending, config, topology, units, drawings=None):
    def component_centers(unit, drawings):
        if not drawings or unit.get("kind") != "layout":
            return None
        source_ref = unit.get("source_ref") or {}
        if source_ref.get("layout") != "Model":
            return None
        layer = (unit.get("signals") or {}).get("module_layer")
        path = drawings.get(source_ref.get("source_id", "main"))
        if not layer or path is None:
            return None
        path = Path(path)
        if path.suffix.lower() != ".dxf" or not path.is_file():
            return None
        document = _drawing_document(path)
        rectangles, modules = cad_rectangles(document.layout("Model"))
        frame_sizes = {(frame["layer"], *frame["size"])
                       for frame in (unit.get("signals") or {}).get("frame_candidates") or []
                       if frame.get("size")}
        outlines = [(size, count) for size, count in modules.most_common(20) if size not in frame_sizes]
        peak = max((count for _, count in outlines), default=0)
        accepted = {(short, long) for (outline_layer, short, long), count in outlines
                    if outline_layer == layer and count >= max(1, peak * .5)}
        centers = tuple((rectangle["handle"],
                         (rectangle["bbox"][0] + rectangle["bbox"][2]) / 2,
                         (rectangle["bbox"][1] + rectangle["bbox"][3]) / 2)
                        for rectangle in rectangles
                        if rectangle["layer"] == layer
                        and (rectangle["short"], rectangle["long"]) in accepted)
        expected = (unit.get("signals") or {}).get("module_like")
        return centers if expected is None or len(centers) == expected else None

    def inside(outer, inner):
        tolerance = max(abs(outer[2] - outer[0]), abs(outer[3] - outer[1]), 1) * 1e-9
        return (inner[0] >= outer[0] - tolerance and inner[1] >= outer[1] - tolerance
                and inner[2] <= outer[2] + tolerance and inner[3] <= outer[3] + tolerance)

    def contains(region, point):
        tolerance = max(abs(region[2] - region[0]), abs(region[3] - region[1]), 1) * 1e-9
        return (region[0] - tolerance <= point[0] <= region[2] + tolerance
                and region[1] - tolerance <= point[1] <= region[3] + tolerance)

    def overlaps(left, right):
        tolerance = max(abs(left[2] - left[0]), abs(left[3] - left[1]),
                        abs(right[2] - right[0]), abs(right[3] - right[1]), 1) * 1e-9
        return (min(left[2], right[2]) - max(left[0], right[0]) > tolerance
                and min(left[3], right[3]) - max(left[1], right[1]) > tolerance)

    def explained_cad_array(unit, drawings):
        if unit.get("kind") != "layout":
            return 0
        decision = ledger["decisions"].get(unit["unit_id"], {})
        reason = decision.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return 0
        regions = [region for region in ledger["regions"] if region["unit_id"] == unit["unit_id"]]
        drawing_regions = [region["bounds"] for region in decision.get("regions") or []
                           if region["role"] == "drawing" and region.get("bounds")]
        wiring = [region["bounds"] for region in regions
                  if region["role"] == "wiring" and region.get("bounds")]
        centers = component_centers(unit, drawings)
        if centers is not None:
            seen, explained = set(), 0
            for handle, x, y in centers:
                identity = handle or ("xy", round(x, 6), round(y, 6))
                if identity in seen or any(contains(region, (x, y)) for region in wiring):
                    continue
                if any(contains(region, (x, y)) for region in drawing_regions):
                    seen.add(identity)
                    explained += 1
            return explained
        seen, explained = set(), 0
        for frame in unit["signals"].get("frame_candidates") or []:
            bbox, count = frame.get("bbox"), frame.get("component_like", 0)
            if not isinstance(bbox, list) or len(bbox) != 4 or count <= 0:
                continue
            key = tuple(round(value, 6) for value in bbox)
            if key in seen or not any(inside(region, bbox) for region in drawing_regions):
                continue
            if any(overlaps(region, bbox) for region in wiring):
                continue
            seen.add(key)
            explained += count
        return explained

    problems = [{"type": "unclassified", "unit_id": unit["unit_id"],
                 "source_ref": {**unit["source_ref"], "unit_id": unit["unit_id"]},
                 "description": ("Inspect the scan. Use reference/system for schematic connections or supply "
                                 "raster_wiring for a full-page scanned array." if scan_without_outlines(unit)
                                 else "Classify this page or layout before delivery.")}
                for unit in ledger["units"] if unit["unit_id"] in pending]
    for unit in ledger["units"]:
        decision = ledger["decisions"].get(unit["unit_id"], {})
        measured = unit["signals"].get("array_like")
        result = units.get(unit["unit_id"])
        explained = explained_cad_array(unit, drawings)
        if (result and result["status"] == "done" and measured and measured > result["modules"] + explained
                and any(entry["role"] == "wiring" and entry["unit_id"] == unit["unit_id"]
                        for entry in ledger["regions"])):
            problem = {"type": "unexplained_array", "unit_id": unit["unit_id"],
                       "source_ref": {**unit["source_ref"], "unit_id": unit["unit_id"]},
                       "outline_candidates": measured, "observed": result["modules"],
                       "description": "Check unaccounted outlines against wiring crops and repeated views."}
            if explained:
                problem.update(explained=explained,
                               unexplained=measured - result["modules"] - explained)
            problems.append(problem)
        if (decision.get("decision") in ("ignore", "reference") and not decision.get("duplicate_of")
                and not decision.get("reason") and "wiring" in unit["suggested"]["roles"]):
            problems.append({"type": "unexplained_array", "unit_id": unit["unit_id"],
                             "source_ref": {**unit["source_ref"], "unit_id": unit["unit_id"]},
                             "description": "Explain the excluded wiring candidate or add its regions."})
    declared = config.get("declared_totals", {})
    for field in ("module_count", "string_count"):
        if field in declared and declared[field] != topology["summary"][field]:
            problems.append({"type": "declared_total_mismatch", "field": field, "expected": declared[field],
                             "observed": topology["summary"][field], "source_ref": declared.get("source_ref"),
                             "description": f"Booklet {field} differs from the design total."})
    return problems


def _station_assignment_issues(ledger, topology):
    wiring = [region for region in ledger.get("regions") or [] if region["role"] == "wiring"]
    if not wiring or topology["summary"]["assigned_module_count"]:
        return []
    unit_ids = {region["unit_id"] for region in wiring}
    source_refs = [{**unit["source_ref"], "unit_id": unit["unit_id"]}
                   for unit in ledger["units"] if unit["unit_id"] in unit_ids]
    return [{"type": "station_unassigned", "unit_ids": sorted(unit_ids), "source_refs": source_refs,
             "description": "Wiring regions exist but no component has a valid string path."}]


def _coverage_ledger(ledger):
    units = []
    for unit in ledger["units"]:
        projected = {"unit_id": unit["unit_id"], "kind": unit.get("kind")}
        if "source_ref" in unit:
            projected["source_ref"] = deepcopy(unit["source_ref"])
        if "signals" in unit:
            signals = unit["signals"]
            if isinstance(signals, dict):
                projected["signals"] = {key: deepcopy(signals[key]) for key in
                                        ("array_like", "module_layer", "module_like", "raster_fraction",
                                         "frame_candidates")
                                        if key in signals}
            else:
                projected["signals"] = deepcopy(signals)
        if "suggested" in unit:
            suggested = unit["suggested"]
            if isinstance(suggested, dict) and "roles" in suggested:
                projected["suggested"] = {"roles": deepcopy(suggested["roles"])}
            elif isinstance(suggested, dict):
                projected["suggested"] = {}
            else:
                projected["suggested"] = deepcopy(suggested)
        units.append(projected)
    regions = [{"unit_id": region["unit_id"], "role": region["role"],
                "bounds": deepcopy(region.get("bounds"))} for region in ledger["regions"]]
    raw_decisions = ledger["decisions"]
    if not isinstance(raw_decisions, dict):
        return {"units": units, "decisions": deepcopy(raw_decisions), "regions": regions}
    decisions = {}
    for unit in ledger["units"]:
        unit_id = unit["unit_id"]
        if unit_id not in raw_decisions:
            continue
        decision = raw_decisions[unit_id]
        if isinstance(decision, dict):
            projected = {key: deepcopy(decision[key]) for key in
                         ("reason", "decision", "duplicate_of") if key in decision}
            if "regions" in decision:
                decision_regions = decision["regions"]
                if isinstance(decision_regions, list):
                    projected["regions"] = [
                        {"role": item["role"],
                         **({"bounds": deepcopy(item["bounds"])} if "bounds" in item else {})}
                        if isinstance(item, dict) and "role" in item else deepcopy(item)
                        for item in decision_regions
                    ]
                else:
                    projected["regions"] = deepcopy(decision_regions)
            decisions[unit_id] = projected
        else:
            decisions[unit_id] = deepcopy(decision)
    return {"units": units, "decisions": decisions, "regions": regions}


def _coverage_drawings(ledger, drawings):
    if not isinstance(ledger["decisions"], dict):
        return {}
    names = set()
    for unit in ledger["units"]:
        if unit.get("kind") != "layout":
            continue
        decision = ledger["decisions"].get(unit["unit_id"], {})
        if not isinstance(decision, dict):
            continue
        reason = decision.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            continue
        reference = unit.get("source_ref") or {}
        if reference.get("layout") != "Model":
            continue
        signals = unit.get("signals")
        if not isinstance(signals, dict) or not signals.get("module_layer"):
            continue
        source_id = reference.get("source_id", "main")
        path = drawings.get(source_id)
        if path is None or Path(path).suffix.lower() != ".dxf":
            continue
        names.add(source_id)
    projected = {}
    for name in sorted(names, key=str):
        candidate = Path(drawings[name])
        digest = hashlib.sha256(candidate.read_bytes()).hexdigest() if candidate.is_file() else None
        projected[name] = {"path": str(candidate), "sha256": digest}
    return projected


def _coverage_units(units):
    return {unit_id: {"status": entry["status"], "modules": entry["modules"]}
            for unit_id, entry in units.items()}


def _build_coverage(dependencies):
    drawings = {name: entry["path"] for name, entry in dependencies["drawings"].items()}
    return _coverage(deepcopy(dependencies["ledger"]), deepcopy(dependencies["pending"]),
                     deepcopy(dependencies["config"]), deepcopy(dependencies["topology"]),
                     deepcopy(dependencies["units"]), drawings)


def _label_dependencies(manifest, references):
    labels = [{"string_id": label["string_id"], "label_text": label.get("label_text")}
              for label in manifest["labels"]]
    routes = []
    for route in manifest["routes"]:
        projected = {"string_id": route["string_id"]}
        if "route_id" in route:
            projected["route_id"] = deepcopy(route["route_id"])
        if "source_ref" in route:
            projected["source_ref"] = deepcopy(route["source_ref"])
        routes.append(projected)
    labelled = {label["string_id"] for label in labels if label.get("label_text")}
    region_ids = set()
    for route in routes:
        if route["string_id"] in labelled:
            continue
        reference = route.get("source_ref") or {}
        if (isinstance(reference, dict) and "unit_id" in reference
                and "region_id" in reference and reference["region_id"] is not None):
            region_ids.add(reference["region_id"])
    projected_references = {}
    for region_id in sorted(region_ids, key=str):
        if region_id not in references:
            projected_references[region_id] = {}
        elif isinstance(references[region_id], dict):
            projected_references[region_id] = {"bbox": deepcopy(references[region_id].get("bbox"))}
        else:
            projected_references[region_id] = deepcopy(references[region_id])
    return {"labels": labels, "routes": routes, "references": projected_references}


def _build_label_candidates(dependencies):
    manifest = {"labels": deepcopy(dependencies["labels"]),
                "routes": deepcopy(dependencies["routes"])}
    return _label_candidates(manifest, deepcopy(dependencies["references"]))


def _issue_references(checks, references):
    region_ids = set()
    for item in checks:
        reference = item.get("source_ref") or next(iter(item.get("source_refs") or []), {}) or {}
        region_id = item.get("region_id") or reference.get("region_id")
        if region_id is not None:
            region_ids.add(region_id)
    return {region_id: deepcopy(references.get(region_id, {}))
            for region_id in sorted(region_ids, key=str)}


def _reviewed_connections(topology, issues):
    deferred = {(item["string_id"], item["type"].removeprefix("inferred_"))
                for item in issues if item["status"] == "unresolved"
                and item["type"] in {"inferred_inverter", "inferred_mppt", "inferred_terminal"}}
    disputed = {(sid, field) for item in issues if item["type"] == "cross_page_review"
                for sid in item["string_ids"] for field in item["disputed_fields"]}
    confirmed = {item["string_id"]: item for item in issues
                 if item["type"] == "cross_page_review" and item.get("confirmed_mppt")}
    if not deferred and not disputed and not confirmed:
        return topology
    connections = [dict(row) for row in topology["connection_observations"]]
    strings = [{**item, "evidence_status": dict(item["evidence_status"])} for item in topology["strings"]]
    evidence = {item["string_id"]: item["evidence_status"] for item in strings}
    for row in connections:
        if row["string_id"] in confirmed:
            proof = confirmed[row["string_id"]]
            row.update(mppt=proof["confirmed_mppt"], mppt_status="confirmed", mppt_basis="cross_page_agreement",
                       mppt_source_ref=proof["mppt_source_ref"])
            evidence[row["string_id"]]["mppt"] = "confirmed"
        for field in ("inverter", "mppt", "terminal"):
            pair = row["string_id"], field
            key = "inverter_id" if field == "inverter" else field
            if row[key] is not None and (pair in disputed or pair in deferred and row[field + "_status"] == "inferred"):
                if pair in disputed:
                    row[field + "_basis"] = "cross_page_review"
                row[field + "_candidate"] = row[key]
                row[key] = None
                row[field + "_status"] = "unresolved"
                evidence[row["string_id"]][key] = "unresolved"
    summary = {**topology["summary"],
               "strings_with_inverter": sum(row["inverter_id"] is not None for row in connections),
               "strings_with_mppt": sum(row["mppt"] is not None for row in connections)}
    return {**topology, "strings": strings, "connection_observations": connections, "summary": summary}


def _review_contract(plan, manifest, topology, issues):
    from pv_topology.contracts.station import required_reviews
    from pv_topology.contracts.drawing import uid

    records = {"topology": topology, "manifest": manifest, "issues": issues}
    snapshot = plan.preview_station(records)
    units = {uid("unit", unit["unit_id"]): unit for unit in plan.ledger["units"]}
    observations = {row["uid"]: row for row in snapshot.evidence["evidence"]}
    extra = []
    for item in required_reviews(snapshot.issues["issues"], topology):
        references = [observations[key] for key in item["evidence_uids"]]
        evidence = next((ref for ref in references if item["field"] in ref["description"]), references[0])
        unit = units[evidence["unit_uid"]]
        ref = {**unit["source_ref"], "unit_id": unit["unit_id"], "bbox": evidence["bbox"],
               "coordinate_frame": "pdf_display_pt" if "page" in unit["source_ref"] else "drawing_xy"}
        extra.append({"type": item["type"], "contract_issue_uid": item["uid"],
                      "target_uid": item["target_uid"], "field": item["field"],
                      "description": item["reason"], "source_ref": ref})
    if extra:
        additional = review_issues(extra, plan.changes, {})
        issues["issues"].extend(additional["issues"])
        for key in ("open", "unresolved"):
            issues[key] += additional[key]
        if additional["unresolved"]:
            snapshot = plan.preview_station(records)
    plan.station = snapshot
    business = snapshot.topology
    return {**topology, "relations": business["relations"],
            "devices": {k: business[k] for k in ("inverters", "mppts", "terminals")}}


def _validation_result(plan, assembly, topology, checks, issues, candidates, units):
    task_id, task, mode = plan.task_id, plan.task, plan.mode
    config, ledger, pending = plan.config, plan.ledger, plan.pending
    duplicates = plan.duplicates
    manifest, merge = assembly["manifest"], assembly["merge"]
    results, problems = assembly["results"], assembly["problems"]
    topology = _reviewed_connections(topology, issues["issues"])
    if not pending and not problems and not any(
            i["type"] in {"duplicate_module_ownership", "path_gap", "duplicate_member_in_route"}
            for i in issues["issues"]):
        topology = _review_contract(plan, manifest, topology, issues)
    topology = {**topology, "unresolved": issues["issues"]}
    if any(record["status"] == "failed" for record in results.values()) or any(
            item["type"] == "source_changed" for item in problems):
        status = "failed"
    elif pending:
        status = "needs_classification"
    elif issues["open"]:
        status = "needs_correction"
    else:
        status = "completed_with_unresolved" if issues["unresolved"] else "completed"
    if "relations" in topology:
        metrics, states = relation_metrics(topology["relations"])
        topology["summary"] = {**topology["summary"], **metrics}
    else:
        relations = topology["connection_observations"]
        states = {name: dict(Counter(row[f"{name}_status"] for row in relations))
                  for name in ("inverter", "mppt", "terminal")}
    reviews = {region_id: record["glyph_review"] for region_id, record in results.items()
               if record.get("glyph_review")}
    public_results = {region_id: {key: value for key, value in record.items() if key != "glyph_review"}
                      for region_id, record in results.items()}
    result = {"status": status, "task_id": task_id, "mode": mode, "source": task["source"],
              "units": [uid for uid, record in units.items() if record["status"] == "done"],
              "pending_units": pending, "duplicates": duplicates, "merge": merge,
              "coverage": {"total": len(ledger["units"]), "classified": len(ledger["units"]) - len(pending)},
              "unit_results": units, "region_results": public_results,
              "topology_summary": topology["summary"],
              "module_check": _module_check(topology, config, checks, not pending and not problems),
              "relations": states,
              "label_candidates": sum(len(items) for items in candidates.values()),
              "open_issues": issues["open"], "unresolved_issues": issues["unresolved"], "artifacts": ROLES}
    review = glyph_review_summary(reviews)
    if review:
        result["glyph_review"] = review
    if pending:
        result["pending_review"] = pending_review(ledger, pending)
    return {"manifest": manifest, "topology": topology, "issues": issues, "labels": candidates, "result": result}


def _check_external_count(checks, config, topology):
    expected = config.get("external_expected")
    actual = topology["summary"]["string_count"]
    if expected is not None and expected != actual and config.get("declared_totals", {}).get("string_count") != expected:
        checks.append({"type": "declared_total_mismatch", "field": "string_count", "expected": expected,
                       "observed": actual, "source_ref": next((s["source_ref"] for s in topology["strings"]), None),
                       "description": "External expected count differs from confirmed strings. Review full booklet."})


def _validate_station_uncached(plan: ExtractionPlan, assembly: dict, topology: dict) -> dict:
    task, ledger, pending = plan.task, plan.ledger, plan.pending
    config, changes = plan.config, plan.changes
    manifest = assembly["manifest"]
    results, references, problems = assembly["results"], assembly["references"], assembly["problems"]
    checks = collect_issues(topology, manifest)
    required = {region["region_id"] for region in ledger["regions"]
                if plan.mode != "manual_pdf" or region["role"] == "access"}
    if set(results) != required:
        raise ValueError("Station validation needs observations from every planned region.")
    units = _unit_results(results)
    drawings = {name: entry["drawing"] for name, entry in (task.get("sources") or {}).items()
                if entry.get("drawing")}
    drawings.setdefault("main", task["drawing"])
    checks.extend(_coverage(ledger, pending, config, topology, units, drawings))
    checks.extend(_station_assignment_issues(ledger, topology))
    checks.extend(assembly["reverse_issues"])
    checks = consolidate_access_checks(checks, topology)
    if not pending and not problems and not topology["strings"] and not topology["modules"]:
        checks.append({"type": "empty_scope", "description": "No wiring or string observations. Check scope."})
    candidates = _label_candidates(manifest, references)
    crops = {entry["route_id"]: entry["bbox"] for entries in candidates.values() for entry in entries}
    for issue in checks:
        if issue.get("type") == "missing_label" and issue.get("route_id") in crops:
            issue["source_ref"] = {**(issue.get("source_ref") or {}), "bbox": crops[issue["route_id"]]}
    _check_external_count(checks, config, topology)
    issues = review_issues(checks, changes, references)
    return _validation_result(plan, assembly, topology, checks, issues, candidates, units)


def _validate_station_cached(plan: ExtractionPlan, assembly: dict, topology: dict,
                             cache: ArtifactCache) -> dict:
    task, ledger, pending = plan.task, plan.ledger, plan.pending
    config = plan.config
    manifest = assembly["manifest"]
    results, references, problems = assembly["results"], assembly["references"], assembly["problems"]
    raw_dependencies = {"topology": deepcopy(topology), "manifest": deepcopy(manifest)}
    raw_checks = cache.compute(
        "validation.raw_checks", raw_dependencies,
        lambda: collect_issues(deepcopy(raw_dependencies["topology"]),
                               deepcopy(raw_dependencies["manifest"]), cache=cache),
        version=3)
    raw_checks = deepcopy(raw_checks)
    required = {region["region_id"] for region in ledger["regions"]
                if plan.mode != "manual_pdf" or region["role"] == "access"}
    if set(results) != required:
        raise ValueError("Station validation needs observations from every planned region.")
    units = _unit_results(results)
    drawings = {name: entry["drawing"] for name, entry in (task.get("sources") or {}).items()
                if entry.get("drawing")}
    drawings.setdefault("main", task["drawing"])
    coverage_ledger = _coverage_ledger(ledger)
    declared_totals = config.get("declared_totals", {})
    raw_summary = topology["summary"]
    if isinstance(declared_totals, dict) and isinstance(raw_summary, dict):
        coverage_summary = {key: deepcopy(raw_summary[key]) for key in
                            ("module_count", "string_count")
                            if key in declared_totals and key in raw_summary}
    elif isinstance(raw_summary, dict):
        coverage_summary = {}
    else:
        coverage_summary = deepcopy(raw_summary)
    coverage_dependencies = {
        "ledger": coverage_ledger,
        "pending": sorted(set(pending)),
        "config": {"declared_totals": deepcopy(declared_totals)},
        "topology": {"summary": coverage_summary},
        "units": _coverage_units(units),
        "drawings": _coverage_drawings(coverage_ledger, drawings),
    }
    coverage_checks = cache.compute("validation.coverage", coverage_dependencies,
                                    lambda: _build_coverage(coverage_dependencies), version=1)
    coverage_checks = deepcopy(coverage_checks)
    checks = raw_checks + coverage_checks
    checks.extend(_station_assignment_issues(ledger, topology))
    checks.extend(assembly["reverse_issues"])
    checks = consolidate_access_checks(checks, topology)
    if not pending and not problems and not topology["strings"] and not topology["modules"]:
        checks.append({"type": "empty_scope", "description": "No wiring or string observations. Check scope."})
    label_dependencies = _label_dependencies(manifest, references)
    candidates = cache.compute("validation.label_candidates", label_dependencies,
                               lambda: _build_label_candidates(label_dependencies), version=1)
    candidates = deepcopy(candidates)
    crops = {entry["route_id"]: entry["bbox"] for entries in candidates.values() for entry in entries}
    for issue in checks:
        if issue.get("type") == "missing_label" and issue.get("route_id") in crops:
            issue["source_ref"] = {**(issue.get("source_ref") or {}), "bbox": crops[issue["route_id"]]}
    unresolved_changes = [deepcopy(change) for change in plan.changes
                          if change["type"] == "unresolved"]
    _check_external_count(checks, config, topology)
    issue_dependencies = {"checks": deepcopy(checks), "changes": unresolved_changes,
                          "references": _issue_references(checks, references)}
    issues = cache.compute(
        "validation.issues", issue_dependencies,
        lambda: review_issues(deepcopy(issue_dependencies["checks"]),
                              deepcopy(issue_dependencies["changes"]),
                              deepcopy(issue_dependencies["references"])),
        version=1)
    issues = deepcopy(issues)
    return _validation_result(plan, assembly, topology, checks, issues, candidates, units)


def validate_station(plan: ExtractionPlan, assembly: dict, topology: dict, *,
                     cache: ArtifactCache | None = None) -> dict:
    """Check a compiled candidate against every page, layout and declared total."""
    plan.station = None
    paths, outcomes = [], {}
    issues, report = reverse_check(plan, topology, cache, paths=paths, outcomes=outcomes,
                                   access_rows=assembly["manifest"].get("access_rows", []))
    topology = {**topology, "original_paths": paths, "strings": [
        {**row, "reverse_status": outcomes[row["string_uid"]]} for row in topology["strings"]
    ]}
    assembly = {**assembly, "reverse_issues": issues}
    if cache is None:
        artifacts = _validate_station_uncached(plan, assembly, topology)
    else:
        artifacts = _validate_station_cached(plan, assembly, topology, cache)
    artifacts["result"]["reverse_check"] = report
    if plan.station is not None:
        plan.station.report["reverse_check"] = report
    return artifacts
