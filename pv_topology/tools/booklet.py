"""Booklet discovery, original views and evidence-backed unit decisions."""

from typing import Any
from contextlib import contextmanager
from contextvars import ContextVar
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
import re
import shutil
import signal
import subprocess
import threading
from math import isfinite
from pathlib import Path
from time import monotonic

from pv_topology.contracts import ARTIFACT_PATHS as ROLES
from pv_topology.contracts.geometry import same_bbox
from pv_topology.extract.calibration import pdf_overlap_review
from pv_topology.extract.discovery import cad_candidates, pdf_candidates
from pv_topology.extract.semantics import resolve_profile
from pv_topology.extract.region_extraction import source_ref
from pv_topology.extract.sources import source_info
from pv_topology.workflow.pdf_views import PDF_RENDER_MAX_PIXELS as PDF_RENDER_MAX_PIXELS, render_pdf_page
from pv_topology.workflow.units import (
    _resolved_unit_id, build_units, classify_units as classify_ledger,
    plan_regions, record_view, render_layout,
)
from pv_topology.workspace import TaskStore
from pv_topology.workspace.io import read_json

from pv_topology.workflow.evidence import _access_table_source_error


DRAWINGS = {".pdf", ".dxf", ".dwg"}
_DWG_POLL_SECONDS = 0.05
_DWG_STOP_GRACE_SECONDS = 1.0
_RENDER_CACHE_ENTRIES = 16
_RENDER_CACHE_BYTES = 32 * 1024 * 1024
_RENDER_CACHE: OrderedDict[tuple[object, ...], tuple[bytes, dict, dict]] = OrderedDict()
_RENDER_CACHE_SIZE = 0
_RENDER_CACHE_LOCK = threading.Lock()
_DISCOVERY_DEADLINE: ContextVar[Any] = ContextVar("pv_discovery_deadline", default=None)
_DISCOVERY_CANCEL: ContextVar[Any] = ContextVar("pv_discovery_cancel", default=None)


@contextmanager
def _discovery_budget(deadline):
    cancellation = threading.Event()
    deadline_token = _DISCOVERY_DEADLINE.set(deadline)
    cancel_token = _DISCOVERY_CANCEL.set(cancellation)
    try:
        yield cancellation
    finally:
        cancellation.set()
        _DISCOVERY_CANCEL.reset(cancel_token)
        _DISCOVERY_DEADLINE.reset(deadline_token)


def _source_path(store, value):
    path = (store.root / value).resolve()
    if path.suffix.lower() not in DRAWINGS:
        raise ValueError(f"Unsupported drawing format: {path.suffix}")
    if not path.is_file():
        raise ValueError(f"Drawing not found: {path}")
    return path


def _stop_process(process):
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=_DWG_STOP_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                return
            process.wait()
        return
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=_DWG_STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _convert_dwg(source, directory, *, timeout=None, cancel_event=None):
    if shutil.which("dwg2dxf") is None:
        raise ValueError("DWG input requires dwg2dxf from LibreDWG; convert the drawing to DXF instead.")
    if timeout is None:
        deadline = _DISCOVERY_DEADLINE.get()
        timeout = None if deadline is None else deadline - monotonic()
    if cancel_event is None:
        cancel_event = _DISCOVERY_CANCEL.get()
    if timeout is not None and timeout <= 0:
        raise TimeoutError("DWG conversion deadline has elapsed")
    if cancel_event is not None and cancel_event.is_set():
        raise TimeoutError("DWG conversion cancelled")
    target = directory / "converted.dxf"
    command = ["dwg2dxf", "--as", "r2004", "-o", str(target), str(source)]
    with (directory / "conversion.log").open("w", encoding="utf-8") as stream:
        process = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT,
                                   start_new_session=os.name == "posix")
        deadline = None if timeout is None else monotonic() + timeout
        completed = False
        try:
            if deadline is None and cancel_event is None:
                process.wait()
            else:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise TimeoutError("DWG conversion cancelled")
                    remaining = None if deadline is None else deadline - monotonic()
                    if remaining is not None and remaining <= 0:
                        raise TimeoutError("DWG conversion timed out")
                    wait = _DWG_POLL_SECONDS if remaining is None else min(_DWG_POLL_SECONDS, remaining)
                    try:
                        process.wait(timeout=wait)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, command)
            completed = True
        finally:
            if not completed:
                _stop_process(process)
    return target


def register_drawings(store, source, reference_sources, semantic_profile=None):
    """Register originals and DWG conversions without running candidate detection."""
    references = {name: _source_path(store, value) for name, value in (reference_sources or {}).items()}
    if "main" in references or "" in references:
        raise ValueError("Use a non-empty reference name other than main.")
    task_id = store.new_task_id()
    directory = store.task_directory(task_id, create=True)
    sources = {}
    semantics = resolve_profile(semantic_profile)
    for index, (name, original) in enumerate({"main": _source_path(store, source), **references}.items()):
        output = directory if index == 0 else directory / f"ref{index}"
        output.mkdir(parents=True, exist_ok=True)
        drawing = _convert_dwg(original, output) if original.suffix.lower() == ".dwg" else original
        sources[name] = {"source": str(original), "drawing": str(drawing), "sha256": source_info(original)["sha256"]}
        sources[name]["size"] = original.stat().st_size
        if drawing != original:
            sources[name]["drawing_sha256"] = source_info(drawing)["sha256"]
    task = {"created_at": datetime.now(timezone.utc).isoformat(), **sources["main"],
            "sources": sources, "references": {key: str(path) for key, path in references.items()},
            "semantic_profile": semantics.as_dict()}
    store.write_artifact(task_id, "task", task)
    return task_id


def discover_registered(store, task_id, label_pattern=None):
    task = store.read_task(task_id)
    semantics = resolve_profile(task["semantic_profile"])
    units, inventories = [], {}
    directory = store.task_directory(task_id)
    for index, (name, row) in enumerate(task["sources"].items()):
        drawing = Path(row["drawing"])
        output = directory if index == 0 else directory / f"ref{index}"
        if drawing.suffix.lower() == ".pdf":
            inventory = pdf_candidates(drawing, output, semantics)
        else:
            inventory = cad_candidates(drawing, re.compile(label_pattern) if label_pattern else None, semantics)
            inventory["drawing"] = str(drawing)
        inventories[name] = inventory
        for unit in build_units(inventory):
            unit["source_ref"]["source_id"] = name
            if index:
                unit["unit_id"] = f"ref{index}-{unit['unit_id']}"
            units.append(unit)
    inventory = {**inventories.pop("main"), "references": inventories}
    store.write_artifact(task_id, "discovery", inventory)
    store.write_artifact(task_id, "units", {"units": units, "decisions": {}})
    store.write_artifact(task_id, "corrections", {"corrections": []})
    return {"task_id": task_id, "source": task["source"], "inventory": inventory, "units": units}


def discover(store: TaskStore, source: str | Path, reference_sources: dict | None = None,
             label_pattern: str | None = None, semantic_profile: dict | None = None) -> dict:
    """Inventory all pages and layouts of the main source and named references."""
    task_id = register_drawings(store, source, reference_sources, semantic_profile)
    return discover_registered(store, task_id, label_pattern)


def _classification_state(ledger):
    """Normalized saving state: decisions plus viewed records decide what is effectively covered."""
    return json.dumps({"decisions": ledger.get("decisions") or {}, "views": ledger.get("views") or []},
                      sort_keys=True, ensure_ascii=False)


def classify_units(store: TaskStore, task_id: str, decisions: dict, *, groups=None) -> dict:
    """Apply incremental unit decisions, invalidating results when effective coverage changes."""
    with store.lock(task_id):
        shared = {}
        for group in groups or []:
            ids = group.get("unit_ids")
            if not isinstance(ids, list) or not ids or not all(isinstance(key, str) for key in ids):
                raise ValueError("Each group needs a list of unit_ids")
            if not isinstance(group.get("decision"), dict):
                raise ValueError("Each group needs one shared decision object")
            for key in ids:
                if key in shared:
                    raise ValueError(f"Repeated group assignment for {key}")
                shared[key] = group["decision"]
        return _classify_units(task_id, {**shared, **decisions}, store)


def _classify_units(task_id, decisions, store):
    directory = store.task_directory(task_id)
    before = _classification_state(read_json(directory / "units.json"))
    summary = classify_ledger(directory, decisions)
    changed = _classification_state(read_json(directory / "units.json")) != before
    summary["result_invalidated"] = changed
    if changed:
        store.invalidate_results(task_id)
        summary["next"] = "run extract to recompute before new issue groups or corrections"
    ledger = read_json(directory / "units.json")
    parameter_groups: dict[Any, Any] = {}
    for entry in (ledger.get("decisions") or {}).values():
        if not isinstance(entry, dict):
            continue
        names = [entry.get("parameters")]
        names.extend(region.get("parameters") for region in entry.get("regions") or [] if isinstance(region, dict))
        for name in names:
            if isinstance(name, str) and name:
                parameter_groups[name] = {}
    regions, _, _ = plan_regions(ledger, {"parameters": parameter_groups})
    for region in regions:
        if error := _access_table_source_error(ledger, region):
            summary.setdefault("access_review", {})[region["region_id"]] = error
    if not summary["pending"] and len(summary["wiring_units"]) >= 2:
        selected = set(summary["wiring_units"])
        pages, references = {}, {}
        for unit in ledger["units"]:
            unit_id = unit["unit_id"]
            source = unit["source_ref"]
            decision = ledger["decisions"][unit_id]
            if unit["kind"] != "page" or source["source_id"] != "main" or decision.get("duplicate_of"):
                continue
            if decision.get("regions"):
                wiring = [r for r in regions if r["unit_id"] == unit_id and r["role"] == "wiring"]
                if not wiring or any(not same_bbox(r["bounds"], unit["signals"]["bounds"]) for r in wiring):
                    continue
            if unit_id in selected:
                pages[unit_id] = source["page"]
            elif (decision["decision"] == "reference" and not decision.get("duplicate_of")
                  and "wiring" in unit["suggested"]["roles"]):
                references[unit_id] = source["page"]
        if len(pages) == 2 and len(references) == 1:
            pages.update(references)
        if len(pages) >= 3:
            review = pdf_overlap_review(store.read_task(task_id)["sources"]["main"]["drawing"], pages)
            if review:
                summary["overlap_review"] = review
    return summary


def _overlay(directory, unit_id):
    result = read_json(directory / ROLES["result"])
    shapes = []
    for region_id, entry in result["region_results"].items():
        if entry["unit_id"] != unit_id or entry["status"] != "done" or entry["role"] != "wiring":
            continue
        extracted = read_json(directory / "regions" / region_id / "extraction.json")["manifest"]
        for module in extracted["inventory"]["modules"]:
            shapes.append({"bbox": module["source_ref"]["bbox"]})
        for route in extracted["routes"]:
            points = route.get("source_polyline_pt") or route.get("source_polyline_xy")
            if points:
                shapes.append({"points": points})
    return shapes


def view_unit(store: TaskStore, task_id: str, unit_id: str, bbox=None, scale=2.0, overlay=False):
    """Render the original and record only the returned view as evidence."""
    with store.lock(task_id):
        record = render_unit(store, task_id, unit_id, bbox, scale, overlay)
        record_view(store.task_directory(task_id), record["unit_id"], record["source_ref"], bbox is None, overlay,
                    overview=record["meta"].get("scale", 1) < 1)
        return record["data"], record["meta"]


def render_unit(store: TaskStore, task_id: str, unit_id: str, bbox=None, scale=2.0, overlay=False):
    """Render without recording a view, e.g. before MCP delivery size checks."""
    directory = store.task_directory(task_id)
    task = store.read_task(task_id)
    ledger = store.read_artifact(task_id, "units")
    unit_id = _resolved_unit_id(ledger, unit_id)
    unit = next((item for item in ledger["units"] if item["unit_id"] == unit_id), None)
    if unit is None:
        raise ValueError(f"Unknown unit_id {unit_id!r}")
    if not isfinite(scale) or scale <= 0 or (bbox is not None and (
            len(bbox) != 4 or not all(map(isfinite, bbox)) or bbox[0] >= bbox[2] or bbox[1] >= bbox[3])):
        raise ValueError("Use positive scale and bounds [xmin, ymin, xmax, ymax].")
    drawing = Path(task["sources"][unit["source_ref"]["source_id"]]["drawing"])
    cache_key = None if overlay else _render_cache_key(drawing, unit, bbox, scale, unit_id)
    if cache_key is not None:
        cached = _cached_render(cache_key)
        if cached is not None:
            return cached
    shapes = _overlay(directory, unit_id) if overlay else []
    meta = {"unit_id": unit_id, "kind": unit["kind"], **unit["source_ref"], "overlay": overlay}
    if unit["kind"] == "layout":
        data, details = render_layout(
            drawing, unit["source_ref"]["layout"], bbox, unit["signals"].get("module_layer") if overlay else None,
            overlay=shapes, inventory_bounds=not overlay)
        reference = source_ref({**meta, **details})
        record = {"unit_id": unit_id, "data": data, "source_ref": reference,
                  "meta": {**meta, **details, "source_ref": reference}}
        return _remember_render(cache_key, record)
    import pymupdf

    with pymupdf.open(drawing) as document:
        page = document[unit["source_ref"]["page"] - 1]
        rect = pymupdf.Rect(bbox) & page.rect if bbox is not None else page.rect
        if rect.is_empty:
            raise ValueError("Crop does not intersect the page.")
        if shapes:
            shape = page.new_shape()
            for item in shapes:
                if "points" in item:
                    shape.draw_polyline([pymupdf.Point(point) * page.derotation_matrix for point in item["points"]])
                    shape.finish(color=(.9, .1, .05), width=1, closePath=False)
                else:
                    shape.draw_rect(pymupdf.Rect(item["bbox"]) * page.derotation_matrix)
                    shape.finish(color=(0, .4, 1), width=.6)
            shape.commit(overlay=True)
        pixmap, effective_scale = render_pdf_page(page, rect, scale)
    reference = source_ref({**meta, "bounds": list(rect)})
    record = {"unit_id": unit_id, "data": pixmap.tobytes("png"),
              "source_ref": reference,
              "meta": {**meta, "bbox": reference["bbox"], "scale": effective_scale, "source_ref": reference}}
    return _remember_render(cache_key, record)


def _render_cache_key(drawing, unit, bbox, scale, unit_id):
    try:
        resolved = drawing.resolve(strict=True)
        stats = resolved.stat()
    except OSError:
        return None
    identity = (stats.st_dev, stats.st_ino, stats.st_size, stats.st_mtime_ns, stats.st_ctime_ns)
    reference = unit["source_ref"]
    if unit["kind"] == "layout":
        return ("layout", str(resolved), identity, unit_id, reference.get("layout"),
                (unit.get("signals") or {}).get("module_layer"),
                tuple(bbox) if bbox is not None else None, float(scale))
    return ("page", str(resolved), identity, unit_id, reference.get("page"),
            tuple(bbox) if bbox is not None else None, float(scale))


def _cached_render(key):
    global _RENDER_CACHE_SIZE
    with _RENDER_CACHE_LOCK:
        cached = _RENDER_CACHE.get(key)
        if cached is None:
            return None
        _RENDER_CACHE.move_to_end(key)
        data, reference, meta = cached
    return {"unit_id": meta["unit_id"], "data": data,
            "source_ref": deepcopy(reference), "meta": deepcopy(meta)}


def _remember_render(key, record):
    global _RENDER_CACHE_SIZE
    if key is None:
        return record
    size = len(record["data"]) + 1024
    if size <= _RENDER_CACHE_BYTES:
        with _RENDER_CACHE_LOCK:
            previous = _RENDER_CACHE.pop(key, None)
            if previous is not None:
                _RENDER_CACHE_SIZE -= len(previous[0]) + 1024
            _RENDER_CACHE[key] = (record["data"], deepcopy(record["source_ref"]),
                                  deepcopy(record["meta"]))
            _RENDER_CACHE_SIZE += size
            while (len(_RENDER_CACHE) > _RENDER_CACHE_ENTRIES
                   or _RENDER_CACHE_SIZE > _RENDER_CACHE_BYTES):
                _, evicted = _RENDER_CACHE.popitem(last=False)
                _RENDER_CACHE_SIZE -= len(evicted[0]) + 1024
    return record


def clear_render_cache():
    """Release cached rendered images at a task boundary."""
    global _RENDER_CACHE_SIZE
    with _RENDER_CACHE_LOCK:
        _RENDER_CACHE.clear()
        _RENDER_CACHE_SIZE = 0


def read_artifact(store: TaskStore, task_id: str, role: str):
    """Load a saved booklet artifact."""
    if role == "review_groups":
        from pv_topology.workflow import review as review_workflow

        with store.lock(task_id):
            issues_doc = store.read_artifact(task_id, "issues")
            return review_workflow.ensure_review_groups(
                store.task_directory(task_id), issues_doc, task_id=task_id)
    with store.lock(task_id):
        return store.read_artifact(task_id, role)
