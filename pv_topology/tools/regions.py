"""Regional measurement, source integrity and evidence collection."""

import re
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple

from pv_topology.extract.region_extraction import extract_region, source_ref
from pv_topology.extract.sources import source_info
from pv_topology.workflow.glyph_evidence import GlyphBindingError
from pv_topology.workflow.units import _safe_region_id

from .planning import ExtractionPlan


class RegionObservations(NamedTuple):
    """Original regional evidence in booklet order. Individual fields remain available for analysis."""

    manifests: list[dict]
    tables: list[dict]
    results: dict
    problems: list[dict]
    references: dict


def task_cache_roots(task_directory):
    directory = Path(task_directory)
    roots = [directory]
    trials = directory / "trials"
    if trials.is_dir():
        roots.extend(sorted(
            (path for path in trials.iterdir() if (path / "regions").is_dir()),
            key=lambda path: path.stat().st_mtime_ns,
            reverse=True,
        ))
    return roots


def measure_regions(plan: ExtractionPlan, *, use_cache=False) -> RegionObservations:
    """Measure a Python plan in temporary storage and return full in-memory observations."""
    roots = task_cache_roots(plan.cache_root) if use_cache and plan.cache_root is not None else ()
    with TemporaryDirectory() as work:
        return run_regions(Path(work), plan.task, plan.ledger, plan.regions, plan.config,
                           cache_roots=roots, use_cache=use_cache)


def source_errors(task):
    errors = {}
    for name, info in task["sources"].items():
        try:
            if (source_info(Path(info["source"]))["sha256"] != info["sha256"]
                    or (info.get("drawing_sha256")
                        and source_info(info["drawing"])["sha256"] != info["drawing_sha256"])):
                errors[name] = "Drawing changed since discovery. Rediscover the booklet."
        except OSError as error:
            errors[name] = str(error)
    return errors


def measured_region(region, drawing, config, signals):
    unit_id = region["unit_id"]
    mode = region.get("mode") or config.get("mode")
    if drawing.suffix.lower() == ".pdf":
        mode = "pdf"
    elif mode not in ("cad_polyline", "cad_segmented"):
        mode = None
    return {**region, "visual_hash": signals[unit_id].get("visual_hash"), "mode": mode}


def run_regions(directory, task, ledger, regions, config, *,
                cache_root=None, cache_roots=None, use_cache=True):
    problems = []
    document_cache = {}
    cache_roots = tuple(cache_roots or ())
    signals = {unit["unit_id"]: unit["signals"] for unit in ledger["units"]}
    errors = source_errors(task)
    for name, message in errors.items():
        problems.append({"type": "source_changed", "source_ref": {"source_id": name}, "description": message})
    records = []
    for region in regions:
        if not _safe_region_id(region["region_id"]):
            raise ValueError("Unsafe region_id.")
        name = region["source_id"]
        info = task["sources"][name]
        drawing = Path(info["drawing"])
        region = measured_region(region, drawing, config, signals)
        try:
            if name in errors:
                raise ValueError(errors[name])
            extracted = extract_region(directory, drawing, region, config, info["sha256"],
                                       document_cache=document_cache, cache_root=cache_root,
                                       cache_roots=cache_roots, use_cache=use_cache)
        except GlyphBindingError:
            raise
        except (OSError, ValueError, KeyError, TypeError, re.error) as error:
            extracted = {"status": "failed", "error": str(error)}
        records.append((region, extracted))
    return collect_regions(records, problems)


def collect_regions(records, problems):
    manifests, tables, results, references = [], [], {}, {}
    for region, extracted in records:
        region_id, unit_id = region["region_id"], region["unit_id"]
        references[region_id] = source_ref(extracted.get("region", region))
        result = {"unit_id": unit_id, "role": region["role"], "status": extracted["status"],
                  "reused": extracted.get("reused", False), "error": extracted.get("error")}
        if extracted.get("glyph_review"):
            result["glyph_review"] = extracted["glyph_review"]
        if (region["role"] == "access" and (table := extracted.get("table"))
                and table.get("table_bounds_review")):
            result["table_bounds_review"] = table["table_bounds_review"]
        results[region_id] = result
        if result["status"] != "done":
            if "outline_review" in extracted:
                result.update(outline_review=extracted["outline_review"], parameters=extracted["parameters"])
            reason = "unit_failed" if result["status"] == "failed" else "no_calibration"
            problems.append({"type": reason, "reason": reason, "region_id": region_id, "unit_id": unit_id,
                             "source_ref": references[region_id], "description": result["error"],
                             "candidates": extracted.get("candidates", [])})
        elif region["role"] == "access":
            tables.append(extracted["table"])
            result["rows"] = len(extracted["table"]["rows"])
        else:
            manifest = extracted["manifest"]
            result.update(modules=len(manifest["inventory"]["modules"]), routes=len(manifest["routes"]),
                          strings=len(manifest["labels"]), parameters=extracted["parameters"])
            manifests.append(manifest)
    return RegionObservations(manifests, tables, results, problems, references)
