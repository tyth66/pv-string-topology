"""Unattended extraction runner: program orchestration with a multimodal VLM worker."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Callable

from PIL import Image

import pv_topology.workflow.pipeline as pipeline
from pv_topology.extract.access.pdf_tables import explicit_access_rows
from pv_topology.contracts.issues import (
    ACCESS_REVIEW_TYPES,
    DEFER_AFTER_REVIEW_TYPES,
    ELECTRICAL_ISSUE_FIELDS as ELECTRICAL_FIELDS,
    GENERIC_REVIEW_TYPES,
    HANDLED_ISSUE_TYPES,
    IGNORED_ISSUE_TYPES,
)

from pv_topology import __version__ as PIPELINE_VERSION
from pv_topology.automation.consistency import read_consistent, read_keyed_consistent
from pv_topology.automation.prompts import (
    ACCESS_SYSTEM,
    ELECTRICAL_SYSTEM,
    GLYPH_SYSTEM as GLYPH_SYSTEM,
    LABEL_SYSTEM,
    OUTLINE_SYSTEM,
    OVERLAP_SYSTEM,
    PROMPT_VERSIONS,
    SCAN_SYSTEM,
    TRIAGE_SYSTEM,
    access_prompt as _access_prompt,
    electrical_prompt as _electrical_prompt,
    label_prompt as _label_prompt,
    outline_prompt as _outline_prompt,
    overlap_prompt as _overlap_prompt,
    scan_prompt as _scan_prompt,
    triage_prompt as _triage_prompt,
)
from pv_topology.automation.tasks import (
    access_payload as _access_payload,
    electrical_payload as _electrical_payload,
    label_payload as _label_payload,
    outline_payload as _outline_payload,
    overlap_payload as _overlap_payload,
    scan_payload as _scan_payload,
    triage_payload as _triage_payload,
)
from pv_topology.extract.access import (
    access_image_slices as _access_image_slices,
    canonical_access_rows as _canonical_access_rows,
    dedupe_tiled_access_rows as _dedupe_tiled_access_rows,
    native_access_conflict as _native_access_conflict,
)

from pv_topology.automation.glyphs import glyph_atlas_jobs, merge_glyph_maps, read_glyph_map
from pv_topology.model.vision_client import VisionClientError
from pv_topology.contracts.geometry import (
    as_bbox as _as_bbox,
    expand_bbox as _expand_bbox,
    normalized_bounds as _normalized_bounds,
    same_bbox as _same_bbox,
)
from pv_topology.contracts.units import EXTRACTION_ROLES, UNIT_ROLES as ROLES
from pv_topology.workflow.issues import issue_counts, issue_groups_summary, open_issues
from pv_topology.workflow.overlap import overlap_review_from_ledger

DEFAULT_ACCESS_SPEC = {"row_tolerance_pt": 4, "column_tolerance_pt": 4}
NATIVE_ACCESS_TITLES = ("逆变器接入表格", "直流配置表", "光伏发电侧电气连接图", "直流侧系统图", "组串接入表")
NATIVE_ACCESS_TOLERANCES = ((1.0, 3.0), (2.0, 4.0), (4.0, 8.0), (6.0, 8.0))


class _BudgetExceeded(Exception):
    """Internal signal that the wall-clock budget for this run is exhausted."""


def _chunks(items: list[Any], size: int) -> list[list[Any]]:
    return [items[index:index + size] for index in range(0, len(items), size)]


def _resize_png(data: bytes, max_side: int) -> bytes:
    with Image.open(BytesIO(data)) as image:
        width, height = image.size
        if max(width, height) <= max_side:
            return data
        ratio = max_side / max(width, height)
        size = (max(1, round(width * ratio)), max(1, round(height * ratio)))
        resized = image.resize(size, Image.Resampling.LANCZOS)
        output = BytesIO()
        resized.save(output, format="PNG")
        return output.getvalue()


class AutoRunner:
    """Program-owned loop that uses only bounded VLM questions for uncertain judgments."""

    def __init__(self, vlm: Any, *, budget_seconds: float = 900.0, max_issue_rounds: int = 2,
                 triage_batch_size: int = 4, image_max_px: int = 1600, access_image_max_px: int = 3200,
                 concurrency: int = 4,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if budget_seconds < 0:
            raise ValueError("budget_seconds must be non-negative")
        if max_issue_rounds < 0:
            raise ValueError("max_issue_rounds must be non-negative")
        if triage_batch_size < 1:
            raise ValueError("triage_batch_size must be at least 1")
        if image_max_px < 64:
            raise ValueError("image_max_px must be at least 64")
        if access_image_max_px < image_max_px:
            raise ValueError("access_image_max_px must be at least image_max_px")
        if concurrency < 1 or concurrency > 32:
            raise ValueError("concurrency must be between 1 and 32")
        self.vlm = vlm
        self.budget_seconds = float(budget_seconds)
        self.max_issue_rounds = int(max_issue_rounds)
        self.triage_batch_size = int(triage_batch_size)
        self.image_max_px = int(image_max_px)
        self.access_image_max_px = int(access_image_max_px)
        self.concurrency = int(concurrency)
        self.clock = clock
        self._started: float | None = None
        self.vlm_calls = 0
        self._units_by_id: dict[str, dict] = {}
        self._full_views: dict[str, tuple[bytes, dict]] = {}
        self._access_views: list[dict] = []
        self._attempted: set[str] = set()
        self._evidence_refs: dict[str, list[dict]] = {}
        self._label_checked_units: set[str] = set()
        self._access_reviewed = False
        self._call_lock = threading.Lock()
        self._view_lock = threading.Lock()
        self._state_lock = threading.Lock()

    # ---- run control -----------------------------------------------------------------

    def _now(self) -> float:
        return float(self.clock())

    def _check_budget(self) -> None:
        if self._started is None:
            raise RuntimeError("AutoRunner run has not started")
        if self._now() - self._started >= self.budget_seconds:
            raise _BudgetExceeded()

    def _ask(self, *, system: str, prompt: str, images: list[bytes]) -> dict:
        self._check_budget()
        with self._call_lock:
            self.vlm_calls += 1
        response = self.vlm.ask_json(system=system, prompt=prompt, images=images)
        if not isinstance(response, dict):
            raise ValueError("VLM response must be a JSON object")
        return response

    def _append_report(self, report: dict, key: str, entry: dict) -> None:
        with self._state_lock:
            report.setdefault(key, []).append(entry)

    def _increment_report(self, report: dict, key: str) -> None:
        with self._state_lock:
            report[key] = report.get(key, 0) + 1

    def run_file(self, source: str, reference_sources: dict[str, str] | None = None,
                 label_pattern: str | None = None) -> dict:
        found = pipeline.discover(source, reference_sources, label_pattern)
        return self.run_task(found["task_id"])

    def run_task(self, task_id: str) -> dict:
        self._started = self._now()
        self.vlm_calls = 0
        self._attempted = set()
        self._full_views = {}
        self._access_views = []
        self._evidence_refs = {}
        self._label_checked_units = set()
        self._access_reviewed = False
        self._units_by_id = {unit["unit_id"]: unit for unit in pipeline.read_artifact(task_id, "units")["units"]}
        model_name = getattr(self.vlm, "model", None)
        report: dict[str, Any] = {
            "task_id": task_id, "budget_seconds": self.budget_seconds, "vlm_calls": 0,
            "pipeline_version": PIPELINE_VERSION, "prompt_versions": dict(PROMPT_VERSIONS),
            "model": model_name if isinstance(model_name, str) else None,
            "triage_errors": [], "access_errors": [], "label_attempts": [],
            "electrical_attempts": [], "rounds": [],
            "budget_exhausted": False, "unresolved_deferred": 0,
        }
        result: dict | None = None
        try:
            phase = self._now()
            try:
                self._triage(task_id, report)
            except _BudgetExceeded:
                report["budget_exhausted"] = True
            report["triage_seconds"] = round(self._now() - phase, 3)
            if not report["budget_exhausted"]:
                phase = self._now()
                try:
                    self._resolve_cad_frames(task_id, report)
                except _BudgetExceeded:
                    report["budget_exhausted"] = True
                report["cad_frames_seconds"] = round(self._now() - phase, 3)
            phase = self._now()
            result = pipeline.extract(task_id)
            report["initial_extract_seconds"] = round(self._now() - phase, 3)
            report["initial"] = self._summarize(result)
            if not report["budget_exhausted"]:
                phase = self._now()
                try:
                    if self._resolve_outline_reviews(task_id, result, report):
                        result = pipeline.extract(task_id)
                        report["initial"] = self._summarize(result)
                except _BudgetExceeded:
                    report["budget_exhausted"] = True
                report["outline_seconds"] = round(self._now() - phase, 3)
            if not report["budget_exhausted"]:
                phase = self._now()
                try:
                    glyph_map = self._resolve_glyph_map(task_id, result, report)
                    if glyph_map:
                        result = pipeline.extract(task_id, {"glyph_map": glyph_map})
                        report["initial"] = self._summarize(result)
                except _BudgetExceeded:
                    report["budget_exhausted"] = True
                report["glyph_seconds"] = round(self._now() - phase, 3)
            if not report["budget_exhausted"]:
                phase = self._now()
                try:
                    self._resolve_issues(task_id, report)
                except _BudgetExceeded:
                    report["budget_exhausted"] = True
                if not report["budget_exhausted"]:
                    try:
                        self._defer_exhausted_issues(task_id, report)
                    except _BudgetExceeded:
                        report["budget_exhausted"] = True
                report["issue_loop_seconds"] = round(self._now() - phase, 3)
            try:
                result = pipeline.read_artifact(task_id, "result")
            except ValueError:
                pass
            report["result"] = self._summarize(result)
        except Exception as error:
            report["error"] = f"{type(error).__name__}: {error}"
            try:
                report["result"] = self._summarize(pipeline.read_artifact(task_id, "result"))
            except ValueError:
                report["result"] = None
            raise
        finally:
            report["vlm_calls"] = self.vlm_calls
            report["elapsed_seconds"] = round(self._now() - self._started, 3)
            try:
                issues_document = pipeline.read_artifact(task_id, "issues")
            except ValueError:
                issues_document = None
            report["issues_by_type"] = issue_counts(issues_document)
            if issues_document is not None:
                report["issue_groups"] = issue_groups_summary(issues_document)
            self._write_report(task_id, report)
        return report

    def _write_report(self, task_id: str, report: dict) -> None:
        store = pipeline.task_store()
        store.write_json(store.task_directory(task_id) / "auto_report.json", report)

    @staticmethod
    def _summarize(result: dict | None) -> dict | None:
        if not isinstance(result, dict):
            return None
        keys = ("status", "pending_units", "open_issues", "unresolved_issues", "topology_summary",
                "module_check", "relations", "coverage", "mode", "label_candidates")
        return {key: result.get(key) for key in keys}

    def _open_issues(self, task_id: str) -> list[dict]:
        return open_issues(pipeline.read_artifact(task_id, "issues"), IGNORED_ISSUE_TYPES)

    # ---- rendering and coordinate helpers -------------------------------------------

    @staticmethod
    def _y_up(full_meta: dict) -> bool:
        reference = full_meta.get("source_ref") or {}
        return "page" not in reference and reference.get("coordinate_frame") != "pdf_display_pt"

    def _render_full(self, task_id: str, unit: dict) -> tuple[bytes, dict]:
        unit_id = unit["unit_id"]
        scale = 1.0
        if unit.get("kind") == "page":
            bounds = _as_bbox((unit.get("signals") or {}).get("bounds"))
            if bounds:
                span = max(bounds[2] - bounds[0], bounds[3] - bounds[1], 1.0)
                scale = max(0.25, min(2.0, self.image_max_px / span))
        with self._view_lock:
            png, meta = pipeline.view_unit(task_id, unit_id, scale=scale)
        return _resize_png(png, self.image_max_px), meta

    def _render_region(self, task_id: str, unit: dict, bounds: list[float],
                       full_image: bytes, full_meta: dict, max_side: int | None = None) -> tuple[bytes, dict]:
        outer = _as_bbox((full_meta.get("source_ref") or {}).get("bbox"))
        if _same_bbox(bounds, outer) and (max_side is None or max_side <= self.image_max_px):
            return full_image, full_meta
        limit = self.image_max_px if max_side is None else max_side
        scale = 1.0
        if unit.get("kind") == "page":
            span = max(bounds[2] - bounds[0], bounds[3] - bounds[1], 1.0)
            scale = max(0.25, min(6.0, limit / span))
        with self._view_lock:
            png, meta = pipeline.view_unit(task_id, unit["unit_id"], bbox=bounds, scale=scale)
        return _resize_png(png, limit), meta

    # ---- triage ---------------------------------------------------------------------

    def _parse_triage(self, response: dict, expected: set[str], report: dict) -> dict[str, dict]:
        parsed, errors = _triage_payload(response, expected, roles=ROLES, extraction_roles=EXTRACTION_ROLES)
        for error in errors:
            self._append_report(report, "triage_errors", error)
        return parsed

    def _triage(self, task_id: str, report: dict) -> None:
        units = list(self._units_by_id.values())
        for unit in units:
            self._check_budget()
            full_image, full_meta = self._render_full(task_id, unit)
            self._full_views[unit["unit_id"]] = (full_image, full_meta)
        batches = list(_chunks(units, self.triage_batch_size))
        requests = [
            (batch, _triage_prompt(batch), [self._full_views[unit["unit_id"]][0] for unit in batch])
            for batch in batches
        ]
        if len(requests) > 1 and self.concurrency > 1:
            with ThreadPoolExecutor(max_workers=min(self.concurrency, len(requests))) as pool:
                futures = [pool.submit(self._ask, system=TRIAGE_SYSTEM, prompt=prompt, images=images)
                           for _, prompt, images in requests]
                responses = [future.result() for future in futures]
        else:
            responses = [self._ask(system=TRIAGE_SYSTEM, prompt=prompt, images=images)
                         for _, prompt, images in requests]
        summary = None
        for (batch, _, _), response in zip(requests, responses):
            expected = {unit["unit_id"] for unit in batch}
            parsed = self._parse_triage(response, expected, report)
            missing = [unit for unit in batch if unit["unit_id"] not in parsed]
            for unit in missing:
                unit_id = unit["unit_id"]
                retry = self._ask(
                    system=TRIAGE_SYSTEM, prompt=_triage_prompt([unit]),
                    images=[self._full_views[unit_id][0]],
                )
                parsed.update(self._parse_triage(retry, {unit_id}, report))
                if unit_id not in parsed:
                    report["triage_errors"].append({"unit_id": unit_id, "error": "unit missing from triage response"})
            decisions = {}
            unit_items = [(unit, parsed[unit["unit_id"]]) for unit in batch
                          if unit["unit_id"] in parsed]
            if len(unit_items) > 1 and self.concurrency > 1:
                with ThreadPoolExecutor(max_workers=min(self.concurrency, len(unit_items))) as pool:
                    futures = [pool.submit(self._decision_for_unit, task_id, unit, item, report)
                               for unit, item in unit_items]
                    values = [future.result() for future in futures]
            else:
                values = [self._decision_for_unit(task_id, unit, item, report)
                          for unit, item in unit_items]
            for (unit, _), decision in zip(unit_items, values):
                if decision is not None:
                    decisions[unit["unit_id"]] = decision
            if decisions:
                summary = pipeline.classify_units(task_id, decisions)
                report["classification"] = {key: summary.get(key) for key in
                                             ("units", "classified", "pending", "wiring_units", "access_units")}
        if summary and summary.get("overlap_review"):
            report["overlap_review"] = summary["overlap_review"]
            self._resolve_overlap_review(task_id, summary["overlap_review"], report)
        else:
            review = self._overlap_review_from_ledger(task_id)
            if review:
                report["overlap_review"] = review
                self._resolve_overlap_review(task_id, review, report)
        scan_review = (summary or {}).get("scan_review") or []
        if scan_review:
            report["scan_review"] = scan_review
            self._resolve_scan_review(task_id, scan_review, report)

    def _overlap_review_from_ledger(self, task_id: str) -> dict | None:
        return overlap_review_from_ledger(task_id, self._full_views, store=pipeline.task_store(),
                                          review_pages=pipeline.pdf_overlap_review)

    def _resolve_scan_review(self, task_id: str, unit_ids: list[str], report: dict) -> None:
        ledger = pipeline.read_artifact(task_id, "units")
        decisions = ledger.get("decisions") or {}
        candidates = []
        for unit_id in unit_ids:
            entry = decisions.get(unit_id) or {}
            if (entry.get("decision") == "extract" and "wiring" in (entry.get("roles") or [])
                    and unit_id in self._full_views):
                candidates.append(unit_id)
        if not candidates:
            return
        response = self._ask(system=SCAN_SYSTEM, prompt=_scan_prompt(candidates),
                             images=[self._full_views[unit_id][0] for unit_id in candidates])
        parsed, error = _scan_payload(response, candidates)
        if error:
            self._append_report(report, "triage_errors", {"error": error})
            return
        updates = {}
        for unit_id, entry in parsed.items():
            roles = ["wiring"] if entry["decision"] == "extract" else ([] if entry["decision"] == "ignore" else ["system"])
            updates[unit_id] = {"decision": entry["decision"], "roles": roles, "reason": entry["reason"]}
        summary = pipeline.classify_units(task_id, updates)
        report["classification"] = {key: summary.get(key) for key in
                                     ("units", "classified", "pending", "wiring_units", "access_units")}
        report["scan_resolution"] = parsed

    def _resolve_glyph_map(self, task_id: str, result: dict, report: dict) -> dict[str, str] | None:
        jobs = glyph_atlas_jobs(pipeline.task_store(), task_id, result)
        if not jobs:
            return None
        region_maps: dict[str, dict[str, str]] = {}
        reads: dict[str, int] = {}
        for job in jobs:
            mapping, count = self._glyph_map_for_job(job.glyphs, job.images)
            reads[job.region_id] = count
            if mapping:
                region_maps[job.region_id] = mapping
        if not region_maps:
            report["glyph_mapping"] = {"glyphs": 0, "reads": reads}
            return None
        merged, conflicts = merge_glyph_maps(region_maps)
        if not merged:
            report["glyph_mapping"] = {"glyphs": 0, "reads": reads,
                                       "conflicts": conflicts}
            return None
        report["glyph_mapping"] = {"glyphs": len(merged), "reads": reads,
                                   "conflicts": conflicts}
        return merged

    def _glyph_map_for_job(self, glyphs: list, images: list[bytes]) -> tuple[dict[str, str] | None, int]:
        return read_glyph_map(self._ask, glyphs, images)

    def _resolve_outline_reviews(self, task_id: str, result: dict, report: dict) -> bool:
        regions = result.get("region_results") or {}
        reviews: dict[str, list] = {}
        entries = report.setdefault("outline_reviews", [])
        for region_id, record in regions.items():
            if not isinstance(record, dict) or record.get("role") != "wiring":
                continue
            candidates = record.get("outline_review") or []
            if not candidates:
                continue
            self._check_budget()
            unit_id = record.get("unit_id")
            images: list[bytes] = []
            refs: list[dict] = []
            for item in candidates:
                source = item.get("source_ref") or {}
                bbox = _as_bbox(source.get("bbox"))
                seqnos = source.get("seqnos")
                if (not isinstance(unit_id, str) or bbox is None
                        or not isinstance(seqnos, list) or not seqnos):
                    images = []
                    break
                width = max(bbox[2] - bbox[0], bbox[3] - bbox[1], 1.0)
                pad = width * 0.75
                crop = [bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad]
                scale = max(1.0, min(4.0, 360.0 / max(width + 2 * pad, 1.0)))
                png, _meta = pipeline.view_unit(task_id, unit_id, bbox=crop, scale=scale)
                images.append(png)
                refs.append({"seqnos": list(seqnos)})
            if len(images) != len(candidates) or not images:
                continue

            def read_outline():
                response = self._ask(system=OUTLINE_SYSTEM, prompt=_outline_prompt(len(images)), images=images)
                return _outline_payload(response, len(images))

            parsed, reads = read_keyed_consistent(
                read_outline, lambda value: None if value is None else tuple(item["is_module"] for item in value),
                attempts=3, ignore_none=True)
            entry = {"region_id": region_id, "unit_id": unit_id, "candidates": len(candidates),
                     "reads": reads, "resolved": parsed is not None}
            entries.append(entry)
            if parsed is None:
                self._append_report(report, "outline_errors",
                                    {"region_id": region_id, "error": "outline review reads did not agree"})
                continue
            exclusions = [{"seqnos": ref["seqnos"], "reason": item["reason"]}
                          for ref, item in zip(refs, parsed) if not item["is_module"]]
            reviews[region_id] = exclusions
            entry["excluded"] = len(exclusions)
            entry["kept"] = len(parsed) - len(exclusions)
        if not reviews:
            return False
        pipeline.extract(task_id, {"outline_reviews": reviews})
        report["outline_review_resolution"] = reviews
        return True

    def _resolve_overlap_review(self, task_id: str, review: dict, report: dict) -> None:
        counts = review.get("outline_counts") or {}
        candidates = [unit_id for unit_id in counts if unit_id in self._full_views]
        if len(candidates) < 2 or set(candidates) != set(counts):
            self._append_report(report, "triage_errors",
                                {"error": "overlap review candidates lack full-page views"})
            return
        images = [self._full_views[unit_id][0] for unit_id in candidates]
        prompt = _overlap_prompt(review)
        try:
            parsed, reads = read_consistent(
                lambda: _overlap_payload(self._ask(system=OVERLAP_SYSTEM, prompt=prompt, images=images), candidates))
        except VisionClientError as error:
            self._append_report(report, "triage_errors",
                                {"error": f"overlap review model call failed: {error}"})
            parsed, reads = None, 0
        report["overlap_reads"] = reads
        if parsed is None:
            parsed = self._overlap_fallback(review)
            if parsed is None:
                self._append_report(report, "triage_errors",
                                    {"error": "overlap review did not reach a stable majority"})
                return
            self._append_report(report, "triage_errors",
                                {"error": "overlap review did not reach a stable majority; used overview counts fallback"})
            report["overlap_fallback"] = True
        updates = {unit_id: {"decision": entry["decision"], "duplicate_of": entry["duplicate_of"],
                             "reason": entry["reason"]}
                   for unit_id, entry in parsed.items()}
        resolved = pipeline.classify_units(task_id, updates)
        report["classification"] = {key: resolved.get(key) for key in
                                     ("units", "classified", "pending", "wiring_units", "access_units")}
        report["overlap_resolution"] = parsed

    @staticmethod
    def _bbox_iou(left: list[float], right: list[float]) -> float:
        x0, y0 = max(left[0], right[0]), max(left[1], right[1])
        x1, y1 = min(left[2], right[2]), min(left[3], right[3])
        if x0 >= x1 or y0 >= y1:
            return 0.0
        inter = (x1 - x0) * (y1 - y0)
        area = ((left[2] - left[0]) * (left[3] - left[1])
                + (right[2] - right[0]) * (right[3] - right[1]) - inter)
        return inter / area if area > 0 else 0.0

    def _cad_frame_candidates(self, unit: dict) -> list[dict]:
        signals = unit.get("signals") or {}
        module_layer = signals.get("module_layer")
        frames = []
        for frame in signals.get("frame_candidates") or []:
            if not isinstance(frame, dict):
                continue
            bbox = _as_bbox(frame.get("bbox"))
            count = frame.get("component_like") or 0
            if bbox is None or frame.get("layer") == module_layer or count <= 0:
                continue
            frames.append({**frame, "bbox": bbox, "component_like": count})
        if not frames:
            return []
        peak = max(frame["component_like"] for frame in frames)
        eligible = [frame for frame in frames if frame["component_like"] >= max(20, peak * 0.5)]
        kept = []
        for frame in eligible:
            if any(self._bbox_iou(frame["bbox"], other["bbox"]) >= 0.95 for other in kept):
                continue
            kept.append(frame)
        kept.sort(key=lambda frame: -frame["component_like"])
        return kept[:8]

    def _resolve_cad_frames(self, task_id: str, report: dict) -> None:
        ledger = pipeline.read_artifact(task_id, "units")
        decisions = ledger.get("decisions") or {}
        updates = {}
        records = report.setdefault("cad_frame_triage", [])
        for unit in ledger.get("units") or []:
            unit_id = unit["unit_id"]
            if unit.get("kind") != "layout" or unit_id not in self._full_views:
                continue
            frames = self._cad_frame_candidates(unit)
            if len(frames) < 2:
                continue
            full_image, full_meta = self._full_views[unit_id]
            pseudo_units = []
            images = []
            for index, frame in enumerate(frames):
                image, _meta = self._render_region(
                    task_id, unit, frame["bbox"], full_image, full_meta, max_side=self.image_max_px)
                images.append(image)
                pseudo_units.append({"unit_id": f"{unit_id}-F{index + 1}", "kind": "layout",
                                     "signals": {"module_like": frame["component_like"]}})
            predictions: dict[str, dict] = {}
            for start in range(0, len(pseudo_units), self.triage_batch_size):
                batch = pseudo_units[start:start + self.triage_batch_size]
                batch_images = images[start:start + self.triage_batch_size]
                expected_ids = {item["unit_id"] for item in batch}

                def read_frame_triage():
                    self._check_budget()
                    response = self._ask(system=TRIAGE_SYSTEM, prompt=_triage_prompt(batch), images=batch_images)
                    parsed, _errors = _triage_payload(response, expected_ids)
                    return parsed if set(parsed) == expected_ids else None

                def frame_key(parsed):
                    return None if parsed is None else tuple(sorted(
                        (unit_id, item["decision"], tuple(sorted(item["roles"])))
                        for unit_id, item in parsed.items()))

                parsed, reads = read_keyed_consistent(
                    read_frame_triage, frame_key, attempts=3, ignore_none=True)
                if parsed is None:
                    self._append_report(report, "triage_errors",
                                        {"unit_id": unit_id, "frames": sorted(expected_ids),
                                         "error": "CAD frame triage did not reach a stable majority"})
                    continue
                predictions.update(parsed)
            entries = []
            roles: list[str] = []
            details = []
            for index, frame in enumerate(frames):
                crop_id = f"{unit_id}-F{index + 1}"
                item = predictions.get(crop_id)
                if not item:
                    continue
                details.append({"crop": crop_id, "decision": item["decision"], "roles": item["roles"],
                                "reason": item["reason"]})
                if item["decision"] != "extract":
                    continue
                for role in [name for name in item["roles"] if name in EXTRACTION_ROLES]:
                    if role == "access":
                        spec = self._cad_access_spec(unit)
                        if spec is None:
                            self._append_report(report, "triage_errors",
                                                {"unit_id": unit_id, "error": f"{crop_id} access layers were not identified"})
                            continue
                        entries.append({"region_id": f"{crop_id}-access", "role": "access",
                                        "bounds": list(frame["bbox"]), "access": spec})
                    else:
                        entries.append({"region_id": f"{crop_id}-wiring", "role": "wiring",
                                        "bounds": list(frame["bbox"])})
                    if role not in roles:
                        roles.append(role)
            records.append({"unit_id": unit_id, "frames": details})
            if not entries:
                continue
            table_candidates = (unit.get("signals") or {}).get("access_table_candidates") or []
            access_spec = self._cad_access_spec(unit)
            if access_spec is not None:
                for index, table in enumerate(table_candidates[:12]):
                    bbox = _as_bbox((table or {}).get("bbox")) if isinstance(table, dict) else None
                    if bbox is None:
                        continue
                    entries.append({"region_id": f"{unit_id}-A{index + 1}", "role": "access",
                                    "bounds": bbox, "access": access_spec})
                    if "access" not in roles:
                        roles.append("access")
            previous_regions = (decisions.get(unit_id) or {}).get("regions") or []
            removals = [{"region_id": region["region_id"], "remove": True}
                        for region in previous_regions if isinstance(region, dict) and region.get("region_id")]
            reason = "图框级分诊：" + "；".join(
                f"{entry['crop']} {entry['decision']}/{','.join(entry['roles'])}" for entry in details)
            updates[unit_id] = {"decision": "extract", "roles": roles, "reason": reason,
                                "regions": [*removals, *entries]}
            if unit_id in self._units_by_id:
                self._units_by_id[unit_id] = {**self._units_by_id[unit_id], "signals": unit.get("signals") or {}}
        if updates:
            summary = pipeline.classify_units(task_id, updates)
            report["classification"] = {key: summary.get(key) for key in
                                        ("units", "classified", "pending", "wiring_units", "access_units")}

    @staticmethod
    def _overlap_fallback(review: dict) -> dict[str, dict] | None:
        counts = review.get("outline_counts") or {}
        overview = review.get("overview")
        if overview not in counts or len(counts) < 2:
            return None
        others = [unit_id for unit_id in counts if unit_id != overview]
        labels = review.get("label_counts") or {}
        if labels:
            overview_labels = labels.get(overview)
            if overview_labels is None or overview_labels < sum(labels.get(unit_id, 0) for unit_id in others):
                return None
        elif counts[overview] < sum(counts[unit_id] for unit_id in others):
            return None
        return {
            overview: {"decision": "extract", "duplicate_of": None,
                       "reason": "模型重叠判断未形成多数，按组件/标签数量保留覆盖更完整的图页"},
            **{unit_id: {"decision": "reference", "duplicate_of": None,
                         "reason": "模型重叠判断未形成多数，按数量暂以总览页为准作为参考"}
               for unit_id in others},
        }

    def _decision_for_unit(self, task_id: str, unit: dict, item: dict, report: dict) -> dict | None:
        unit_id = unit["unit_id"]
        full_image, full_meta = self._full_views[unit_id]
        outer = _as_bbox((full_meta.get("source_ref") or {}).get("bbox"))
        if outer is None:
            self._append_report(report, "triage_errors",
                                {"unit_id": unit_id, "error": "missing full-page bounds"})
            return None
        decision = item["decision"]
        roles = list(item["roles"])
        reason = item["reason"]
        regions: list[dict] = []
        for raw in item["regions"]:
            role = raw["role"]
            if role not in roles:
                roles.append(role)
            bounds = _normalized_bounds(raw["bounds"], outer, y_up=self._y_up(full_meta))
            if bounds is None:
                self._append_report(report, "triage_errors",
                                    {"unit_id": unit_id, "error": f"invalid {role} region bounds"})
                continue
            regions.append({"role": role, "bounds": bounds})
        if decision == "ignore":
            return {"decision": "ignore", "roles": roles, "reason": reason}
        if decision not in ("extract", "reference"):
            return None
        extraction_roles = [role for role in roles if role in EXTRACTION_ROLES]
        if decision == "extract" and not extraction_roles:
            decision = "reference"
        if not regions:
            needed = extraction_roles if decision == "extract" else [role for role in extraction_roles if role == "access"]
            for role in needed:
                regions.append({"role": role, "bounds": list(outer)})
        if decision == "extract":
            present = {region["role"] for region in regions}
            for role in extraction_roles:
                if role not in present:
                    regions.append({"role": role, "bounds": list(outer)})
                    self._append_report(report, "triage_errors",
                                        {"unit_id": unit_id, "error": f"missing region bounds for {role}; using full unit"})
        if (decision == "extract" and unit.get("kind") == "page"
                and len(regions) == 1 and regions[0]["role"] == "wiring"):
            regions[0]["bounds"] = list(outer)
        entries: list[dict] = []
        supported_roles: set[str] = set()
        for region in regions:
            role = region["role"]
            bounds = region["bounds"]
            if decision == "reference" and role == "wiring":
                continue
            region_id = f"{unit_id}-R{len(entries) + 1}"
            if role == "access":
                if unit.get("kind") == "page":
                    bounds, access = self._prepare_pdf_access(task_id, unit, bounds, full_image, full_meta, report)
                else:
                    spec = self._cad_access_spec(unit)
                    if spec is None:
                        self._append_report(report, "triage_errors",
                                            {"unit_id": unit_id, "error": "CAD access layers were not identified"})
                        continue
                    access = spec
                self._access_reviewed = True
                entries.append({"region_id": region_id, "role": role, "bounds": bounds, "access": access})
            else:
                entries.append({"region_id": region_id, "role": role, "bounds": bounds})
            supported_roles.add(role)
        roles = [role for role in roles if role not in EXTRACTION_ROLES or role in supported_roles]
        if decision == "extract" and not entries:
            self._append_report(report, "triage_errors",
                                {"unit_id": unit_id, "error": "no supported extraction regions"})
            return None
        if decision == "reference" and "access" in item["roles"] and "access" not in supported_roles:
            self._append_report(report, "triage_errors",
                                {"unit_id": unit_id, "error": "access region was not supported"})
            return None
        result = {"decision": decision, "roles": roles, "reason": reason}
        if entries:
            result["regions"] = entries
        return result

    def _cad_access_spec(self, unit: dict) -> dict | None:
        signals = unit.get("signals") or {}
        candidates = signals.get("access_layer_candidates") or {}
        table_layers = candidates.get("access_table_layer_candidates") or []
        text_layers = candidates.get("access_text_layer_candidates") or []
        if not table_layers or not text_layers:
            return None
        return {"access_table_layer": table_layers[0], "access_text_layer": list(text_layers)}

    def _prepare_pdf_access(self, task_id: str, unit: dict, bounds: list[float],
                            full_image: bytes, full_meta: dict, report: dict) -> tuple[list[float], dict]:
        unit_id = unit["unit_id"]
        image, meta = self._render_region(task_id, unit, bounds, full_image, full_meta,
                                          max_side=self.access_image_max_px)
        source_ref = meta["source_ref"]
        accepted = _as_bbox(source_ref.get("bbox")) or bounds

        def remember_view():
            with self._state_lock:
                self._access_views.append({"unit_id": unit_id, "image": image, "source_ref": source_ref})

        native = self._try_native_access(task_id, unit, accepted)
        native_conflict = None
        if native is not None:
            spec, native_rows = native
            conflict = _native_access_conflict(native_rows)
            if conflict:
                native_conflict = conflict
                self._append_report(report, "access_errors", {
                    "unit_id": unit_id,
                    "error": "native access table has conflicting duplicate string rows; using VLM transcription",
                    **conflict,
                })
            else:
                self._increment_report(report, "access_native")
                remember_view()
                return accepted, spec
        images = _access_image_slices(image)
        attempt_number = 0

        def read_access_table() -> tuple[dict, tuple] | None:
            nonlocal attempt_number
            attempt_number += 1
            response = self._ask(system=ACCESS_SYSTEM, prompt=_access_prompt(len(images), native_conflict),
                                 images=images)
            try:
                columns, rows = _access_payload(response)
                if len(images) > 1:
                    rows = _dedupe_tiled_access_rows(columns, rows)
                    columns = None
                access: dict[str, Any] = {"rows": rows, "source_ref": source_ref}
                if columns is not None:
                    access["columns"] = columns
                probe = {"page": unit["source_ref"]["page"], "bounds": accepted, "access": access,
                         "source_id": unit["source_ref"].get("source_id", "main"), "unit_id": unit_id}
                parsed = explicit_access_rows(probe)
                conflict = _native_access_conflict(parsed["rows"])
                if conflict:
                    raise ValueError(
                        f"access table has conflicting duplicate string rows for {conflict['compound_strings']} IDs")
                canonical = _canonical_access_rows(parsed["rows"])
            except (ValueError, TypeError, KeyError) as error:
                self._append_report(report, "access_errors",
                                    {"unit_id": unit_id, "error": str(error), "attempt": attempt_number})
                return None
            return access, canonical

        try:
            result, _reads = read_keyed_consistent(read_access_table, lambda item: item[1],
                                                   attempts=3, ignore_none=True)
        except VisionClientError as error:
            self._append_report(report, "access_errors",
                                {"unit_id": unit_id, "error": f"VLM access reads failed: {error}"})
            result = None
        if result is not None:
            self._increment_report(report, "access_tables")
            remember_view()
            return accepted, result[0]
        if native is not None:
            self._append_report(report, "access_errors",
                                {"unit_id": unit_id,
                                 "error": "VLM access reads failed; falling back to native access table"})
            remember_view()
            return accepted, native[0]
        self._append_report(report, "access_errors",
                            {"unit_id": unit_id, "error": "VLM access reads did not reach a stable majority"})
        return accepted, dict(DEFAULT_ACCESS_SPEC)

    def _try_native_access(self, task_id: str, unit: dict, bounds: list[float]) -> tuple[dict, list[dict]] | None:
        """Prefer deterministic native table parsing for vector PDF access regions."""
        from pv_topology.extract.sources import load_pdf_page
        from pv_topology.extract.access.pdf_tables import clip_to_bounds, parse_access_page
        source_id = unit["source_ref"].get("source_id", "main")
        task = pipeline.read_artifact(task_id, "task")
        drawing = task["sources"][source_id]["drawing"]
        number = unit["source_ref"]["page"]
        try:
            page = load_pdf_page(drawing, number, detailed=True)
        except (OSError, ValueError, IndexError):
            return None
        page = clip_to_bounds(page, bounds)
        data_x_bounds = [bounds[0], bounds[2]]
        best = None
        best_rows = None
        best_score = None
        for title in NATIVE_ACCESS_TITLES:
            for row_tolerance, column_tolerance in NATIVE_ACCESS_TOLERANCES:
                try:
                    parsed = parse_access_page(page, data_x_bounds, row_tolerance, column_tolerance, None, title)
                except (ValueError, KeyError, TypeError):
                    continue
                rows = parsed.get("rows") or []
                if not rows:
                    continue
                conflict = _native_access_conflict(rows)
                conflicts = 0 if conflict is None else conflict["compound_strings"]
                score = (conflict is None, -conflicts, -len(parsed.get("unresolved") or []), len(rows))
                if best_score is None or score > best_score:
                    best = {"title": title, "row_tolerance_pt": row_tolerance,
                            "column_tolerance_pt": column_tolerance, "data_x_bounds_pt": data_x_bounds}
                    best_rows = rows
                    best_score = score
        return (best, best_rows) if best is not None and best_rows is not None else None

    # ---- issue handling -------------------------------------------------------------

    def _resolve_issues(self, task_id: str, report: dict) -> None:
        for round_number in range(1, self.max_issue_rounds + 1):
            issues = [issue for issue in self._open_issues(task_id)
                      if issue.get("type") in HANDLED_ISSUE_TYPES
                      and issue.get("issue_id") not in self._attempted]
            if not issues:
                break
            blocked = self._conflicted_string_ids(pipeline.read_artifact(task_id, "issues"))
            corrections = []
            label_issues, electrical_issues = [], []
            for issue in issues:
                self._check_budget()
                self._attempted.add(str(issue.get("issue_id")))
                if issue.get("type") in ELECTRICAL_FIELDS:
                    electrical_issues.append(issue)
                else:
                    label_issues.append(issue)
            if len(label_issues) > 1 and self.concurrency > 1:
                with ThreadPoolExecutor(max_workers=min(self.concurrency, len(label_issues))) as pool:
                    futures = [pool.submit(self._label_correction, task_id, issue, report)
                               for issue in label_issues]
                    label_corrections = [future.result() for future in futures]
            else:
                label_corrections = [self._label_correction(task_id, issue, report) for issue in label_issues]
            for correction in label_corrections:
                if correction is not None:
                    corrections.append(correction)
            electrical_groups: dict[tuple, list[tuple[dict, dict]]] = {}
            for issue in electrical_issues:
                self._check_budget()
                prepared = self._prepare_electrical_issue(task_id, issue, report)
                if prepared is not None:
                    key, pair = prepared
                    if str(issue.get("string_id")) in blocked:
                        pair[1]["error"] = "access table conflict"
                        continue
                    electrical_groups.setdefault(key, []).append(pair)
            keys = list(electrical_groups)
            if len(keys) > 1 and self.concurrency > 1:
                with ThreadPoolExecutor(max_workers=min(self.concurrency, len(keys))) as pool:
                    futures = [pool.submit(self._lookup_electrical, key[2]) for key in keys]
                    found_results = [future.result() for future in futures]
            else:
                found_results = [self._lookup_electrical(key[2]) for key in keys]
            for key, found in zip(keys, found_results):
                for issue, attempt in electrical_groups[key]:
                    correction = self._finish_electrical_issue(issue, attempt, found)
                    if correction is not None:
                        corrections.append(correction)
            if not corrections:
                break
            result = pipeline.extract(task_id, {"corrections": corrections})
            report["rounds"].append({
                "round": round_number, "attempted": len(issues), "corrections": len(corrections),
                "status": result.get("status"), "open_issues": result.get("open_issues"),
                "unresolved_issues": result.get("unresolved_issues"),
            })
            if not self._open_issues(task_id):
                break

    def _record_evidence(self, issue: dict, unit_id: str | None) -> None:
        issue_id = issue.get("issue_id")
        if not isinstance(issue_id, str) or unit_id not in self._full_views:
            return
        source_ref = (self._full_views[unit_id][1].get("source_ref") or {})
        if not source_ref:
            return
        refs = self._evidence_refs.setdefault(issue_id, [])
        if source_ref not in refs:
            refs.append(source_ref)

    @staticmethod
    def _conflicted_string_ids(issues_document: dict | None) -> set[str]:
        conflict_types = {"access_table_conflict", "access_table_count_conflict", "shared_access_row"}
        return {str(issue["string_id"]) for issue in (issues_document or {}).get("issues") or []
                if issue.get("type") in conflict_types and issue.get("string_id")}

    def _defer_exhausted_issues(self, task_id: str, report: dict) -> None:
        corrections = []
        for issue in self._open_issues(task_id):
            issue_id = issue.get("issue_id")
            kind = issue.get("type")
            if not issue.get("can_defer"):
                continue
            if kind in HANDLED_ISSUE_TYPES:
                refs = self._evidence_refs.get(str(issue_id)) if issue_id is not None else None
                reason = "自动检查原图与接入表可用证据后仍无法确认"
            elif kind in DEFER_AFTER_REVIEW_TYPES:
                unit_id = self._unit_id_for_issue(task_id, issue)
                refs = ([self._full_views[unit_id][1].get("source_ref")]
                        if unit_id in self._label_checked_units and unit_id in self._full_views else None)
                refs = [ref for ref in refs or [] if isinstance(ref, dict)] or None
                reason = "自动查看局部原图后仍未读出可确认标注"
            elif kind in ACCESS_REVIEW_TYPES:
                if not self._access_reviewed:
                    continue
                unit_id = self._unit_id_for_issue(task_id, issue)
                refs = ([self._full_views[unit_id][1].get("source_ref")]
                        if unit_id in self._full_views else None)
                refs = [ref for ref in refs or [] if isinstance(ref, dict)] or None
                reason = "自动读取接入表后仍无法与图面标识唯一对应"
            elif kind in GENERIC_REVIEW_TYPES:
                unit_id = self._unit_id_for_issue(task_id, issue)
                refs = ([self._full_views[unit_id][1].get("source_ref")]
                        if unit_id in self._full_views else None)
                refs = [ref for ref in refs or [] if isinstance(ref, dict)] or None
                reason = "自动提取未能将问题定位到唯一对象，保留为未决"
            else:
                unit_id = self._unit_id_for_issue(task_id, issue)
                refs = ([self._full_views[unit_id][1].get("source_ref")]
                        if unit_id in self._full_views else None)
                refs = [ref for ref in refs or [] if isinstance(ref, dict)] or None
                reason = "自动流程尚未覆盖该问题类型，保留整页原图供复核"
            if not refs:
                continue
            corrections.append({
                "type": "unresolved", "issue_id": issue_id,
                "reason": reason,
                "checked_refs": refs,
            })
        if not corrections:
            return
        pipeline.extract(task_id, {"corrections": corrections})
        report["unresolved_deferred"] = len(corrections)

    def _prepare_electrical_issue(self, task_id: str, issue: dict, report: dict) -> tuple[tuple, tuple[dict, dict]] | None:
        attempt: dict[str, Any] = {
            "issue_id": issue.get("issue_id"), "route_id": issue.get("route_id"),
            "string_id": issue.get("string_id"), "type": issue.get("type"), "found": False,
        }
        report["electrical_attempts"].append(attempt)
        self._record_evidence(issue, self._unit_id_for_issue(task_id, issue))
        string_id, region_id, route_id = issue.get("string_id"), issue.get("region_id"), issue.get("route_id")
        if not all(isinstance(value, str) and value for value in (string_id, region_id, route_id)):
            attempt["error"] = "missing target"
            return None
        return (region_id, route_id, string_id), (issue, attempt)

    def _lookup_electrical(self, string_id: str) -> tuple[dict[str, str], dict] | None:
        for view in self._access_views:
            response = self._ask(
                system=ELECTRICAL_SYSTEM, prompt=_electrical_prompt(string_id), images=[view["image"]])
            parsed = _electrical_payload(response)
            if parsed is not None:
                return parsed, view
        return None

    @staticmethod
    def _finish_electrical_issue(issue: dict, attempt: dict, found: tuple[dict[str, str], dict] | None) -> dict | None:
        if found is None:
            return None
        fields, view = found
        target = ELECTRICAL_FIELDS[issue["type"]]
        value = fields.get(target)
        if not value:
            return None
        attempt.update(found=True, field=target, value=value)
        return {
            "type": "electrical", "region_id": issue["region_id"], "route_id": issue["route_id"],
            target: value, "status": "confirmed", "basis": "自动读取接入表",
            "source_ref": view["source_ref"],
        }

    def _unit_id_for_issue(self, task_id: str, issue: dict) -> str | None:
        reference = issue.get("source_ref") or {}
        unit_id = reference.get("unit_id")
        if isinstance(unit_id, str) and unit_id in self._full_views:
            return unit_id
        with self._view_lock:
            ledger = pipeline.read_artifact(task_id, "units")
        region_id = issue.get("region_id") or reference.get("region_id")
        for region in ledger.get("regions") or ():
            if region.get("region_id") == region_id:
                return region.get("unit_id")
        for unit in ledger.get("units") or ():
            source = unit.get("source_ref") or {}
            if any(reference.get(key) is not None and reference.get(key) == source.get(key)
                   for key in ("page", "layout")):
                return unit.get("unit_id")
        return None

    def _label_correction(self, task_id: str, issue: dict, report: dict) -> dict | None:
        attempt: dict[str, Any] = {"issue_id": issue.get("issue_id"), "route_id": issue.get("route_id"),
                                   "unit_id": None, "found": False}
        report["label_attempts"].append(attempt)
        reference = issue.get("source_ref") or {}
        unit_id = self._unit_id_for_issue(task_id, issue)
        attempt["unit_id"] = unit_id
        if unit_id is None or unit_id not in self._full_views:
            attempt["error"] = "missing unit view"
            return None
        self._label_checked_units.add(unit_id)
        self._record_evidence(issue, unit_id)
        if not issue.get("region_id") or not issue.get("route_id"):
            attempt["error"] = "missing region_id or route_id"
            return None
        unit = self._units_by_id[unit_id]
        full_image, full_meta = self._full_views[unit_id]
        outer = _as_bbox((full_meta.get("source_ref") or {}).get("bbox"))
        if outer is None:
            attempt["error"] = "missing full-page bounds"
            return None
        issue_bounds = _as_bbox(reference.get("bbox"))
        bounds = list(outer)
        if issue_bounds is not None:
            expanded = _expand_bbox(issue_bounds, outer, 0.25)
            if expanded is not None:
                bounds = expanded
        image, meta = self._render_region(task_id, unit, bounds, full_image, full_meta)
        view_ref = meta["source_ref"]
        def read_label():
            response = self._ask(system=LABEL_SYSTEM, prompt=_label_prompt(), images=[image])
            return _label_payload(response)

        parsed, reads = read_keyed_consistent(
            read_label, lambda value: None if value is None else (value[0], value[2]),
            attempts=3, ignore_none=False,
        )
        attempt["reads"] = reads
        if parsed is None:
            return None
        string_id, text, count = parsed
        attempt.update(found=True, string_id=string_id, count=count)
        correction: dict[str, Any] = {
            "type": "label", "region_id": issue["region_id"], "route_id": issue["route_id"],
            "string_id": string_id, "bbox": view_ref["bbox"], "basis": "自动看原图读取串标",
        }
        if text is not None:
            correction["label_text"] = text
        if count is not None:
            correction["count"] = count
        return correction


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Unattended PV topology extraction runner")
    parser.add_argument("source", help="Main PDF, DXF or DWG drawing path")
    parser.add_argument("--reference", action="append", default=[], metavar="NAME=PATH",
                        help="Named reference drawing; repeatable")
    parser.add_argument("--label-pattern", help="Optional CAD string-label regex hint")
    parser.add_argument("--budget-seconds", type=float, default=900.0)
    parser.add_argument("--max-issue-rounds", type=int, default=2)
    parser.add_argument("--triage-batch-size", type=int, default=4)
    parser.add_argument("--image-max-px", type=int, default=1600)
    parser.add_argument("--access-image-max-px", type=int, default=3200,
                        help="Max side for high-resolution access-table crops sent to the model")
    parser.add_argument("--concurrency", type=int, default=4, help="Parallel model calls for page triage")
    parser.add_argument("--output", type=Path, help="Also write the run report JSON to this path")
    return parser


def _references(values: list[str]) -> dict[str, str]:
    references: dict[str, str] = {}
    for value in values:
        name, separator, path = value.partition("=")
        if not separator or not name.strip() or not path.strip():
            raise ValueError("Each --reference must use NAME=PATH")
        references[name.strip()] = path.strip()
    return references


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        from pv_topology.model.vision_client import DeepSeekVisionClient
        client = DeepSeekVisionClient()
        references = _references(args.reference)
    except Exception as error:
        print(f"auto_runner: {error}")
        return 2
    runner = AutoRunner(client, budget_seconds=args.budget_seconds, max_issue_rounds=args.max_issue_rounds,
                        triage_batch_size=args.triage_batch_size, image_max_px=args.image_max_px,
                        access_image_max_px=args.access_image_max_px, concurrency=args.concurrency)
    try:
        report = runner.run_file(args.source, references, args.label_pattern)
    except Exception as error:
        print(f"auto_runner failed: {type(error).__name__}: {error}")
        return 1
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output is not None:
        args.output.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
