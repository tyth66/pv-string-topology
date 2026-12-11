#!/usr/bin/env python3
"""Run one source-bound PV topology task and report the outcome."""

from contextlib import contextmanager
import fcntl
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
import threading

from compile_topology import ManifestError, compile_manifest, nonempty, write_json
from evidence_refs import is_locator, route_ref
from extract_topology import (CABLE_PROPOSALS_FILE, GEOMETRY_RECEIPT, HOLDOUT_PLAN_FILE, cad_drawing, discover,
                              extractor_fingerprint, freeze_holdouts, geometry_product, matches_pdf_preparation,
                              matching_preflight, pdf_preflight_access, preparation_key, prepare_holdout_plan,
                              prepare_preflight, read, run_review, verify_profile_sources)
from inspect_source import source_info
from review_checks import (holdout_issues, holdout_registration_issues, pdf_holdout_access_blocks, pdf_page_decisions,
                           scope_evidence_issues, scope_issues, scope_locator_issues)
from review_workflow import (add_pdf_sample_ids, audit_delivery, compare_pdf_calibration, path_checks,
                             pdf_holdout_refs, pdf_preflight_regions,
                             pdf_holdout_binding_issues, pdf_review_followups, pdf_shared_labels, prepared_holdout_refs,
                             scope_calibration_candidates,
                             scope_template)
from source_locators import SourceLocators
from string_review import review_queue, string_review
from topology_contract import (Evidence, GATES, TASK_VERSION, TaskError, VERSION, expand_parameters,
                               fields, identity, path_from, public_sources)
from whole_book_review import WholeBookReview, apply_book_review
from mcp_book_review import observation_first_enabled, page_checks, pending_observations


ACTIONS = ("discover", "extract", "finalize", "audit")
VECTOR_MODES = {".pdf": ("pdf",), ".dxf": ("cad_polyline", "cad_segmented"),
                ".dwg": ("cad_polyline", "cad_segmented")}
SCRIPTS = Path(__file__).resolve().parent
PRODUCTS = {
    "manifest": "extraction_manifest.json", "topology": "pv_string_topology.json",
    "validation": "validation_report.json", "coverage": "coverage.json",
    "string_review": "string-review.json",
}
RECEIPTS = {
    "discovery": "discovery.json", "effective_profile": "work/profile.json",
    "holdout_plan": f"work/{HOLDOUT_PLAN_FILE}", "conversion_receipt": "work/conversion-source.json",
    "conversion_log": "work/conversion.log", "converter_version": "work/converter-version.txt",
    "glyph_map": "work/glyph-map.json", "accepted_cables": "work/accepted-cables.json",
    "cable_proposals": f"work/{CABLE_PROPOSALS_FILE}", "candidate_manifest": "work/raw-manifest.json",
}
REVIEW_FIELDS = {
    "labels": "reviewed_labels", "access": "reviewed_access", "source_issues": "reviewed_source_issues",
    "inverter_groups": "inverter_groups", "labels_complete": "reviewed_labels_complete",
    "access_string_pattern": "access_string_pattern",
}


def digest(value):
    serialized = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


LOCKS = {}
LOCKS_GUARD = threading.Lock()


@contextmanager
def locked_directory(path):
    """Hold the task lock. Re-entrant for the thread that owns it, so one call can run several steps atomically."""
    key = str(Path(path).resolve())
    thread = threading.get_ident()
    with LOCKS_GUARD:
        holder = LOCKS.get(key)
    if holder and holder[0] == thread:
        with LOCKS_GUARD:
            LOCKS[key] = (thread, holder[1] + 1, holder[2])
        try:
            yield
        finally:
            with LOCKS_GUARD:
                depth, fd = LOCKS[key][1], LOCKS[key][2]
                if depth == 1:
                    LOCKS.pop(key)
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                else:
                    LOCKS[key] = (thread, depth - 1, fd)
        return
    path.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(fd, fcntl.LOCK_EX)  # Block before touching the registry: a waiter must never own the entry.
    with LOCKS_GUARD:
        LOCKS[key] = (thread, 1, fd)
    try:
        yield
    finally:
        with LOCKS_GUARD:
            LOCKS.pop(key, None)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def outcome(action):
    return {"document_type": "pv_topology_result", "schema_version": TASK_VERSION, "action": action, "status": "failed",
            "sources": {}, "publication_id": None,
            "diagnostics": [], "next_action": None, "artifacts": {},
            "quality_level": None, "gates_not_checked": []}


def blocked(result, code, messages, action, *fields, guide=None):
    result.update(status="needs_input", next_action={"action": action, "fields": list(fields)})
    result["diagnostics"].extend({"code": code, "message": message, **({"guide": guide} if guide else {})}
                                for message in messages)


def artifact(root, path):
    media_types = {".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png",
                   ".log": "text/plain", ".txt": "text/plain"}
    return {"path": path.relative_to(root).as_posix(), "media_type": media_types[path.suffix],
            "sha256": source_info(path)["sha256"]}


def add_artifacts(result, root, paths):
    for role, path in paths.items():
        if path.is_file():
            result["artifacts"][role] = artifact(root, path)


def publication_receipt(root, publication_id):
    if not isinstance(publication_id, str) or not re.fullmatch(r"[a-f0-9]{64}", publication_id):
        raise TaskError("invalid_publication", "Supply a publication SHA-256 identifier.")
    directory = root / "publications" / publication_id
    receipt = directory / "provenance/publication.json"
    if not receipt.is_file():
        receipt = directory / "publication.json"  # Read publications created by task v1.
    if not receipt.is_file():
        raise TaskError("artifact_not_found",
                        f"Publication {publication_id} is no longer on disk ({directory}); its artifacts were "
                        f"removed after the task recorded them.")
    info = read(receipt)
    if digest(info) != publication_id:
        raise TaskError("publication_inconsistent", "Publication metadata does not match its identity.")
    return directory, info


def page_previews(inventory):
    names = inventory.get("page_review_sheets", [])
    paths = {f"page_review_sheet_{page:03}": name for page, name in enumerate(names, 1)}
    if (contact := inventory.get("contact_sheet")) and contact not in names:
        paths["page_contact_sheet"] = contact
    return paths


def glyph_previews(prepared):
    names = read(prepared / "prepared.json")["glyph_review_sheets"]
    return {"glyph_atlas": prepared / "glyph-atlas.png",
            **{f"glyph_sheet_{i:03}": prepared / name
               for i, name in enumerate((n for n in names if n != "glyph-atlas.png"), 1)}}


def reconcile_book(book, report, config, topology, rows, coverage, engine):
    fingerprint = digest({"topology": topology, "scope": config["scope"], "pages": config["whole_book"].get("pages", []),
                          "rows": rows})
    scan_members = scanned_member_order(topology) if config["extraction"].get("mode") == "pdf" else {}
    manifest = read(engine / PRODUCTS["manifest"]) if config["whole_book"].get("guided") else None
    return book.reconciliation(report, config["whole_book"], fingerprint, topology, rows, coverage, scan_members.keys(),
                               manifest=manifest, configuration=config)


def scanned_member_order(topology):
    return {row["string_id"]: row["raster_trace"]["observed_module_ids"] for row in topology["strings"]
            if row["status"] == "partial" and row.get("raster_trace") and row["member_ids"]}


def book_sample_issues(root, source_sha):
    profile = read(root / RECEIPTS["effective_profile"])
    plan = read(root / RECEIPTS["holdout_plan"])
    topology = read(root / PRODUCTS["topology"])
    rows = read(root / PRODUCTS["string_review"])["rows"]
    return holdout_issues(profile["scope"], rows, prior_calibration_ids=plan["calibration_string_ids"],
                          modules=topology["modules"], source_sha256=source_sha,
                          source_identity=read(root / PRODUCTS["manifest"])["source"], require_coverage=False,
                          scan_members=scanned_member_order(topology),
                          require_declared_blocks=profile.get("check_declared_access_blocks", False))


class Run:
    def __init__(self, task, base, root, original, result):
        self.task, self.base, self.root, self.original, self.result = task, base, root, original, result
        self.source = Path(original["file"])
        self.work = root / "work"
        self.engine = self.work / "engine"
        self.cache = self.engine / "work"
        self.draft = self.work / "draft.json"
        self.review_queue_path = self.work / "review-queue.json"
        self.book_report = None
        self.book = None
        self.assessment = self.work / "scope-assessment.json"
        self.preflight_report = self.work / "preflight-report.json"
        self.inventory = self.engine / "discovery.json"
        self.extraction = dict(fields(task.get("extraction", {}), "extraction",
                                      ("mode", "parameters", "calibration", "regions", "access", "expected_counts",
                                       "manifest", "label_pattern")))
        if self.source.suffix.lower() == ".pdf":
            self.extraction.setdefault("mode", "pdf")
        self.review = fields(task.get("review", {}), "review", (*REVIEW_FIELDS, "glyph_map", "cable_acceptance"))
        references = task.get("reference_sources", {})
        if not isinstance(references, dict) or references.keys() & {"", "main", "drawing"}:
            raise TaskError("invalid_task", "reference_sources must use nonempty IDs other than main or drawing.")
        self.sources = {"main": original, **{key: identity(base, spec) for key, spec in references.items()}}
        if len({item["file"] for item in self.sources.values()}) != len(self.sources):
            raise TaskError("invalid_task", "Register each source file just once.")
        self.image_source = self.source.suffix.lower() not in VECTOR_MODES
        self.manual = self.image_source or (self.source.suffix.lower() == ".pdf"
                                            and self.extraction.get("mode") == "manual_pdf")

    def load_evidence(self):
        sources = dict(self.sources)
        drawing = read(self.inventory).get("drawing")
        if self.source.suffix.lower() == ".dwg" and drawing:
            sources["drawing"] = drawing
        for key, item in self.sources.items():
            if key == "main" or Path(item["file"]).suffix.lower() != ".dwg":
                continue
            converted_id = f"{key}.dxf"
            if converted_id in sources:
                raise TaskError("invalid_task", f"The source ID {converted_id!r} is reserved for the converted reference.")
            directory = self.engine / "work/access-conversion" / item["sha256"]
            directory.mkdir(parents=True, exist_ok=True)
            converted = cad_drawing(Path(item["file"]), item["sha256"], directory)
            sources[converted_id] = source_info(converted)
        self.result["sources"] = public_sources(sources)
        self.evidence = Evidence(sources, self.base)

    def discover(self):
        if self.inventory.is_file():
            inventory = read(self.inventory)
            if inventory["source_sha256"] != self.original["sha256"]:
                raise TaskError("source_changed", "Discovery no longer matches the bound original.")
            stamp = self.engine / "work" / "task-discovery.json"
            if not stamp.is_file() or read(stamp) != self.extraction.get("label_pattern"):
                raise TaskError("discovery_changed", "Use a new task output directory for a different discovery pattern.")
        else:
            if self.engine.exists():
                # No inventory has been published. Discard an interrupted discovery in this task's private workspace.
                shutil.rmtree(self.engine)
            if self.image_source:
                from PIL import Image

                with Image.open(self.source) as image:
                    if getattr(image, "n_frames", 1) != 1:
                        raise TaskError("unsupported_source", "Manual image input must contain a single image.")
                    size = list(image.size)
                self.inventory.parent.mkdir(parents=True)
                (self.engine / "work").mkdir()
                write_json(self.inventory, {"status": "confirm_candidates", "mode": "manual_image",
                                            "source": str(self.source), "source_sha256": self.original["sha256"],
                                            "image_size_px": size, "coordinate_frame": "image_px"})
            else:
                pattern = self.extraction.get("label_pattern")
                if pattern is not None and self.source.suffix.lower() == ".pdf":
                    raise TaskError("invalid_task", "A discovery label pattern applies to CAD.")
                self.cache.mkdir(parents=True)
                try:
                    discover(self.source, self.original["sha256"], self.engine, self.cache,
                             re.compile(pattern) if pattern else None)
                except re.error as exc:
                    raise TaskError("invalid_task", f"Invalid discovery label pattern: {exc}") from exc
            write_json(self.engine / "work/task-discovery.json", self.extraction.get("label_pattern"))
        self.discovery_artifacts()
        self.load_evidence()
        self.result.update(status="needs_input",
                           next_action={"action": "extract",
                                        "fields": ["extraction.manifest"] if self.image_source else ["scope.regions"]})

    def discovery_artifacts(self):
        info = read(self.inventory)
        paths = {"discovery": self.inventory,
                 **{key: self.engine / name for key, name in page_previews(info).items()}}
        if not self.image_source:
            mode = self.extraction.get("mode", "cad_segmented") if "layouts" in info else "pdf"
            if mode in ("pdf", "cad_polyline", "cad_segmented"):
                template = scope_template(info, mode)
                path = self.work / "scope-template.json"
                write_json(path, {"scope": {"regions": template["scope"]["regions"]},
                                  "holdouts": {"calibration_string_ids": [], "samples": []}})
                paths["scope_template"] = path
        add_artifacts(self.result, self.root, paths)

    def scope(self):
        scope = fields(self.task.get("scope", {}), "scope", ("regions",))
        holdouts = fields(self.task.get("holdouts", {}), "holdouts",
                          ("calibration_string_ids", "samples", "access_blocks", "followups"))
        samples = holdouts.get("samples", [])
        if holdouts.get("followups"):
            samples = list({row["string_id"]: row for row in [*samples, *holdouts["followups"]]}.values())
        return {**scope, "holdouts": samples,
                "calibration_string_ids": holdouts.get("calibration_string_ids", []),
                "holdout_access_blocks": holdouts.get("access_blocks", [])}

    def scope_key(self, scope):
        return digest({"sources": self.evidence.sources, "regions": scope.get("regions")})

    def page_scope_key(self, decisions):
        return digest({"sources": self.evidence.sources, "page_decisions": decisions})

    def write_assessment(self, scope, regions, mode, have_wiring):
        assessment = {"scope_sha256": self.scope_key(scope), "mode": mode, "has_vector_regions": have_wiring,
                      "regions": self.evidence.output(regions["regions"])}
        if mode == "pdf":
            decisions = pdf_page_decisions(scope.get("regions"))
            assessment.update(page_decisions=decisions, page_scope_sha256=self.page_scope_key(decisions))
        write_json(self.assessment, assessment)

    def measure_scope(self, scope, regions, inventory, previous_report):
        previous = []
        identity = {}
        if "pages" in inventory:
            measurement_key = digest({"source_sha256": self.original["sha256"],
                                      "extractor": extractor_fingerprint("pdf"),
                                      "measurements": source_info(SCRIPTS / "review_workflow.py")["sha256"]})
            identity["measurement_sha256"] = measurement_key
            saved = previous_report.get("calibration_candidates", {})
            if not saved and (legacy := self.work / "calibration-candidates.json").is_file():
                saved = read(legacy)
            if saved.get("measurement_sha256") == measurement_key:
                previous = saved["regions"]
        candidates = scope_calibration_candidates(self.source, regions, inventory, previous=previous)
        return self.evidence.output({**candidates, **identity, "scope_sha256": self.scope_key(scope)})

    def write_preflight_report(self, report, *, ready_to_extract=False):
        write_json(self.preflight_report, {**report, "configuration_sha256": self.preflight_sha(),
                                          "ready_to_extract": ready_to_extract})
        add_artifacts(self.result, self.root, {"preflight_report": self.preflight_report})

    def preflight_sha(self):
        configuration = self.checked_configuration()
        configuration.pop("cable_acceptance", None)
        return digest({"configuration": configuration,
                       "extractor": self.publication_fingerprint() if self.manual or self.extraction.get("mode") else None})

    def assess_scope(self, scope):
        mode = VECTOR_MODES[self.source.suffix.lower()][0]
        regions = self.evidence.input({"regions": scope.get("regions")})
        inventory = read(self.inventory)
        issues = scope_issues({"mode": mode, "scope": regions, "source_sha256": self.original["sha256"]},
                              inventory, compare_geometry=False)
        if not issues:
            issues = scope_evidence_issues(regions)
        if issues:
            return issues
        have_wiring = any(region["decision"] == "extract" for region in regions["regions"])
        self.write_assessment(scope, regions, mode, have_wiring)
        return []

    def preflight(self, scope):
        assessment = read(self.assessment) if self.assessment.is_file() else {}
        if assessment.get("scope_sha256") != self.scope_key(scope):
            if issues := self.assess_scope(scope):
                blocked(self.result, "review_scope", issues, "extract", "scope.regions", guide="calibration")
                return
            assessment = read(self.assessment)
        mode = self.extraction.get("mode")
        report = {"mode": mode, "scope_assessment": assessment}
        if not assessment["has_vector_regions"]:
            self.write_preflight_report(report)
            fields = ("extraction.mode", "extraction.manifest") if self.source.suffix.lower() == ".pdf" else ("scope.regions",)
            blocked(self.result, "no_vector_regions", ["The assessed scope has no traceable wiring region."],
                    "extract", *fields, guide="calibration")
            return
        discovery = read(self.inventory)
        regions = self.evidence.input({"regions": scope["regions"]})
        previous = read(self.preflight_report) if self.preflight_report.is_file() else {}
        report["calibration_candidates"] = self.measure_scope(scope, regions, discovery, previous)
        if previous.get("calibration_candidates", {}).get("measurement_sha256") != (
            report["calibration_candidates"].get("measurement_sha256")
        ):
            previous = {}
        if "calibration_probe" in previous:
            report["calibration_probe"] = previous["calibration_probe"]
        needs_freeze = not self.task.get("lean") and not (self.cache / HOLDOUT_PLAN_FILE).is_file()
        required = {}

        def need(code, messages, *fields, guide=None):
            self.result["diagnostics"].extend({"code": code, "message": message, **({"guide": guide} if guide else {})}
                                              for message in messages)
            required.update(dict.fromkeys(fields))

        def report_gaps():
            self.write_preflight_report(report)
            self.result.update(status="needs_input", next_action={"action": "extract", "fields": list(required)})

        modern = self.task["schema_version"] == TASK_VERSION
        config_field = "parameters" if modern else "calibration" if mode == "pdf" else "regions"
        mode_matches = mode in VECTOR_MODES[self.source.suffix.lower()]
        configured = mode_matches and config_field in self.extraction
        if not configured:
            field = f"extraction.{config_field}" if mode_matches else "extraction.mode"
            message = ("Supply the parameters for the selected regions." if mode_matches
                       else "Select an extraction mode supported by this original.")
            need("extraction_config_required", [message], field, guide="calibration")
        if not self.task.get("lean") and not scope["holdouts"]:
            need("holdouts_required", ["Record independent source-read samples for the selected regions."], "holdouts.samples")
        if needs_freeze and "calibration_string_ids" not in self.task.get("holdouts", {}):
            need("calibration_strings_required", ["Record the source strings used for calibration, or an empty list if none."],
                 "holdouts.calibration_string_ids")
        if not configured:
            report_gaps()
            return

        try:
            profile = self.profile(scope)
        except TaskError as exc:
            need(exc.code, [str(exc)], "scope.regions", f"extraction.{config_field}")
            report_gaps()
            return
        if issues := scope_issues(profile, discovery):
            need("review_scope", issues, "scope.regions", "extraction")
            report_gaps()
            return
        if profile["mode"] == "pdf":
            from extract_pdf_strings import validate_calibration

            try:
                validate_calibration(profile["calibration"])
                for index, region in enumerate(profile["calibration"]["regions"], 1):
                    label = region["label"]
                    if label.get("style") == "fragmented_three_dashes":
                        tolerance = label.get("dash_baseline_tolerance_pt")
                        if type(tolerance) not in (int, float) or not isfinite(tolerance) or tolerance < 0:
                            raise ValueError(f"calibration.regions[{index}].label.dash_baseline_tolerance_pt "
                                             "must be a nonnegative number for fragmented_three_dashes")
            except ValueError as exc:
                message = str(exc)
                field = ("extraction.calibration.glyph_distance" if message.startswith("calibration.glyph_distance")
                         else "extraction.parameters" if modern and message.startswith("calibration.regions")
                         else "extraction.calibration")
                feedback = {"field": field, "message": message}
                if match := re.match(r"calibration\.regions\[(\d+)\]\.(\S+)", message):
                    index = int(match[1]) - 1
                    region = profile["calibration"]["regions"][index]
                    for i, measured in enumerate(report["calibration_candidates"]["regions"]):
                        if measured["page"] == region["page"] and measured["bbox"] == region["bounds_pt"]:
                            feedback["measurement_section"] = ["calibration_candidates", "regions", i]
                            feedback["measurement_ref"] = {"page": region["page"], "bbox": region["bounds_pt"]}
                            if modern:
                                name = scope["regions"][measured["scope_region_index"]]["parameters"]
                                feedback["parameter_path"] = ["extraction", "parameters", name, *match[2].split(".")]
                            break
                    if match[2] == "module.style":
                        feedback["choices"] = {"style": [None, "segmented_rectangles"]}
                last_rejection = previous.get("calibration_feedback", {})
                repeated = all(last_rejection.get(key) == value for key, value in feedback.items())
                feedback.update(repeated_rejection=repeated,
                                next_step=("Return to the original crop and use its measured candidates before retrying."
                                           if repeated else "Correct the located field and preserve unrelated parameters."))
                report["calibration_feedback"] = feedback
                self.result["calibration_feedback"] = feedback
                need("review_calibration", [message], field, guide="calibration")
                report_gaps()
                return
        try:
            directory, reused = prepare_preflight(self.source, self.original["sha256"], profile, self.cache)
        except subprocess.CalledProcessError as exc:
            script = Path(exc.cmd[1]).stem
            details = (exc.stderr or "").strip().splitlines()
            reason = details[-1] if details else f"Exited with code {exc.returncode}."
            raise TaskError("preparation_failed", f"{script}: {reason}") from exc
        prepared = read(directory / geometry_product(profile))
        missing_blocks = 0
        if profile["mode"] == "pdf":
            tables = pdf_preflight_access(self.source, self.original["sha256"], profile, self.cache)
            blocks = pdf_holdout_access_blocks(profile, tables)
            for block in blocks:
                block["holdout_status"] = ("sampled" if block["sample_ids"] else
                                           "reason_recorded" if block["unresolved_reason_recorded"] else "required")
            missing_blocks = sum(block["holdout_status"] == "required" for block in blocks)
            details = {"regions": pdf_preflight_regions(prepared, include_components=True),
                       "glyph_templates": len(prepared["glyphs"]), "glyph_index": prepared["glyphs"],
                       "access_blocks": blocks,
                       "access_diagnostics": [issue for table in tables for issue in table["unresolved"]]}
            if self.task.get("whole_book", {}).get("source_first"):
                for report_region, original_region in zip(details["regions"], prepared["regions"], strict=True):
                    # Keep source axes and unordered outlines separate for original-drawing observations.
                    for entry, route in zip(report_region["route_candidates"], original_region["routes"], strict=True):
                        entry["points_pt"] = route["source_polyline_pt"]
                    for entry, module in zip(report_region["component_candidates"], original_region["modules"], strict=True):
                        entry["outline_pt"] = [[x - original_region["offset_x_pt"], original_region["page_height_pt"] - y]
                                               for x, y in module["polygon"]]
            if prepared["glyphs"]:
                add_artifacts(self.result, self.root, glyph_previews(directory / "prepared"))
        else:
            details = {"regions": prepared["source"]["regions"],
                       "modules": len(prepared["inventory"]["modules"]), "routes": len(prepared["routes"]),
                       "labels": len(prepared["labels"])}
            if "whole_book" in self.task:
                details["cad_components"] = [{"source_ref": module["source_ref"], "polygon": module["polygon"]}
                                             for module in prepared["inventory"]["modules"]]
                details["cad_routes"] = [{"source_ref": ref,
                                          "source_polyline_xy": row.get("source_polyline_xy")}
                                         for row in prepared["routes"]
                                         if (ref := route_ref(row, prepared["source"])) is not None]
        details["declared_access_blocks"] = profile["scope"]["holdout_access_blocks"]
        point_issues = []
        self.resolve_samples(profile, prepared if profile["mode"] == "pdf" else None, issues=point_issues)
        if point_issues:
            need("review_holdouts", point_issues, "holdouts.samples", guide="review_rules")
        missing_regions = set()
        if needs_freeze:
            if missing_blocks:
                need("access_block_holdouts_required",
                     [f"{missing_blocks} access blocks still need a source-read sample or a located reason in "
                      "review.source_issues. See access_blocks with holdout_status=required in preflight_report."],
                     "holdouts.samples", "review.source_issues")
            original = discovery.get("drawing", self.original)
            if scope["holdouts"] and (issues := holdout_registration_issues(
                profile["scope"], original, self.base, missing_regions=missing_regions,
                parsed_blocks=details.get("access_blocks", ()),
            )):
                need("review_holdouts", issues, "holdouts", guide="review_rules")
        for region in details["regions"]:
            anchor = region.get("page", region.get("layout"))
            bounds = tuple(region.get("bounds_pt", region.get("bounds")) or ())
            missing = not scope["holdouts"] or (anchor, ()) in missing_regions or (anchor, bounds) in missing_regions
            region["holdout_status"] = "plan_frozen" if not needs_freeze else "required" if missing else "sampled"
        if profile["mode"] == "pdf":
            readable = True
            glyph_map = {}
            if "glyph_map" in self.review:
                from extract_pdf_strings import glyph_map_issues, raster_port_reading
                from pdf_glyph_runs import glyph_text

                try:
                    glyph_map = read(path_from(self.base, self.review["glyph_map"]))
                    issues = glyph_map_issues(prepared, glyph_map)
                except (OSError, ValueError) as exc:
                    issues = [str(exc)]
                if issues:
                    readable = False
                    need("invalid_glyph_map", issues, "review.glyph_map", guide="calibration")
                else:
                    for region in details["regions"]:
                        for label in region["label_readings"]:
                            if "glyphs" in label:
                                label["label_text"] = glyph_text(label["glyphs"], glyph_map)
                        if "raster_wiring" in region:
                            wiring = region["raster_wiring"]
                            for row in wiring["rows"]:
                                row["label_text"] = region["label_readings"][row["label_index"]]["label_text"]
                                if "port_index" in row:
                                    row["mppt_reading"] = raster_port_reading(wiring["ports"][row["port_index"]], glyph_map)
            elif any(region["label"].get("style") != "native_text" for region in profile["calibration"]["regions"]):
                readable = False
                if prepared["glyphs"]:
                    need("review_glyph_atlas", ["Read the indexed original glyph atlas and supply a glyph map."],
                         "review.glyph_map")
                else:
                    need("no_glyph_templates", ["Check the outline label settings, or submit an empty glyph map "
                                                "to inspect available geometry."],
                         "extraction.calibration", "review.glyph_map")
            if readable:
                details["shared_labels_across_pages"] = pdf_shared_labels(details["regions"])
                add_pdf_sample_ids(details["regions"], prepared, glyph_map)
                if needs_freeze and (issues := pdf_holdout_binding_issues(
                    details["regions"], profile["scope"]["holdouts"], self.original
                )):
                    need("review_holdout_binding", issues, "holdouts.samples", guide="review_rules")
            if marked := [region["region_id"] for region in details["regions"]
                          if region.get("crosshatched_component_candidates")]:
                self.result["diagnostics"].append({
                    "code": "review_crosshatched_components",
                    "message": f"Inspect crosshatched_component_candidates in {', '.join(marked)}. "
                               "Confirm any openings or obstructions in the original before excluding outlines.",
                })
            report["calibration_probe"] = compare_pdf_calibration(
                details["regions"], prepared, profile["calibration"].get("glyph_distance"),
                previous.get("calibration_probe", []),
            )
            book_policy = self.task.get("whole_book", {})
            if observation_first_enabled(book_policy):
                distinct = self.book.distinct_pdf_views(book_policy.get("view_checks", []))
                followups = pdf_review_followups(details["regions"], scope, details.get("shared_labels_across_pages", []),
                                                 distinct)
                if followups:
                    self.book_report["calibration_followups"] = self.evidence.output(followups)
                    self.write_book_report()
                    if followups[0]["kind"] == "review_duplicate_views":
                        need("review_duplicate_views", ["Compare the original views before counting both as extraction."],
                             "scope.regions", "review.whole_book.pages", "review.whole_book.view_checks", guide="workflow")
                    else:
                        need(followups[0]["kind"], ["Review the located cable calibration or component ownership."],
                             "extraction.parameters", guide="calibration")
        report.update(self.evidence.output(details), preparation="reused" if reused else "generated",
                      preparation_sha256=digest(read(directory / "key.json")))
        if required:
            report_gaps()
            return
        if needs_freeze:
            plan, registration = prepare_holdout_plan(self.engine, self.original["sha256"], profile["scope"])
            freeze_holdouts(plan, registration)
        else:
            plan = self.cache / HOLDOUT_PLAN_FILE
        self.write_preflight_report(report, ready_to_extract=True)
        add_artifacts(self.result, self.root, {"holdout_plan": plan})
        return profile

    def resolve_samples(self, profile, prepared=None, *, issues=None):
        scope = profile["scope"]
        samples = scope["holdouts"]
        plan_path = self.cache / HOLDOUT_PLAN_FILE
        if self.task.get("whole_book", {}).get("source_first") and plan_path.is_file():
            originals = read(plan_path)["initial_holdouts"]
            followups = {row["string_id"] for row in self.task.get("holdouts", {}).get("followups", [])}
            samples = [originals.get(row["string_id"], row) if row["string_id"] not in followups else row
                       for row in samples]
            scope["holdouts"] = samples
        if profile["mode"] != "pdf" or not isinstance(samples, list) or not any(
            isinstance(sample, dict) and "ordered_module_points" in sample for sample in samples
        ):
            return
        if prepared is None:
            key = preparation_key(self.original["sha256"], profile)
            if (directory := matching_preflight(self.cache, key, profile)) is not None:
                prepared = read(directory / geometry_product(profile))
        profile["scope"] = (prepared_holdout_refs(prepared, scope, issues=issues) if prepared is not None
                            else pdf_holdout_refs(self.source, profile["calibration"], scope))

    def profile(self, scope):
        evidence = self.evidence
        mode = self.extraction.get("mode")
        if mode not in VECTOR_MODES[self.source.suffix.lower()]:
            raise TaskError("invalid_task", "extraction.mode does not match the original format.")
        profile = {"mode": mode, "source_sha256": self.original["sha256"], "scope": evidence.input(scope)}
        if mode == "pdf" and self.task.get("whole_book", {}).get("guided"):
            profile["rounded_access_plan_refs"] = True
        if self.task.get("whole_book", {}).get("source_first"):
            profile["check_declared_access_blocks"] = True
        if self.task.get("lean"):
            profile["lean"] = True
        extraction = self.extraction
        if self.task["schema_version"] == TASK_VERSION:
            extraction = expand_parameters(scope, extraction, mode, read(self.inventory).get("pages", []))
        if mode == "pdf":
            if "calibration" not in extraction or "regions" in extraction or "access" in extraction:
                raise TaskError("invalid_task", "PDF extraction needs calibration with regions and optional access tables.")
            profile["calibration"] = evidence.pdf_calibration(extraction["calibration"])
        else:
            regions = extraction.get("regions")
            if not isinstance(regions, list) or not regions or "calibration" in extraction:
                raise TaskError("invalid_task", "CAD extraction needs a nonempty regions array.")
            profile["extract_regions"] = regions
            if "access" in extraction:
                profile["access"] = evidence.table(extraction["access"])
        for key, target in REVIEW_FIELDS.items():
            if key in self.review:
                profile[target] = evidence.input(self.review[key], key=key)
        if "expected_counts" in self.extraction:
            profile["expected"] = self.extraction["expected_counts"]
        return profile

    def configuration(self):
        return {"sources": self.sources, "scope": self.scope(), "extraction": self.extraction,
                **({"whole_book": self.task["whole_book"]} if "whole_book" in self.task else {}),
                "review": {key: value for key, value in self.review.items()
                           if key not in ("glyph_map", "cable_acceptance")}}

    def draft_inputs(self, scope):
        parameters = {key: value for key, value in self.extraction.items()
                      if key not in ("manifest", "expected_counts")}
        result = {"scope.regions": self.scope_key(scope), "extraction": digest(parameters)}
        policy = self.task.get("whole_book", {})
        if self.extraction.get("mode") == "pdf" and observation_first_enabled(policy):
            result["review.whole_book.view_checks"] = digest(policy.get("view_checks", []))
        return result

    def execute(self, action):
        if action == "discover":
            self.discover()
            return
        if not self.inventory.is_file():
            blocked(self.result, "discovery_required", ["Inventory the original before extraction."], "discover")
            return
        if action == "finalize":
            receipt = read(self.draft) if self.draft.is_file() else {}
            saved_inputs = receipt.get("draft_inputs")
            if saved_inputs is None and self.review_queue_path.is_file():
                # Older tasks kept the scope and drawing parameters in the review queue.
                saved_inputs = read(self.review_queue_path).get("draft_inputs")
            if saved_inputs is None:
                blocked(self.result, "draft_required", ["Run extract until the whole-drawing draft is ready for review."],
                        "extract")
                return
        if read(self.engine / "work/task-discovery.json") != self.extraction.get("label_pattern"):
            raise TaskError("discovery_changed", "Use a new task output directory for a different discovery pattern.")
        self.load_evidence()
        scope = self.scope()
        regions = self.evidence.input(scope.get("regions", []))
        original = self.evidence.sources[self.evidence.default]
        if issues := scope_locator_issues(regions, SourceLocators(original, self.base)):
            blocked(self.result, "review_scope", issues, "extract", "scope.regions", guide="calibration")
            return
        # Reviewed CAD cable acceptance is validated before the publication gate: a stale digest must be reported
        # as such instead of being masked by whole_book_required.
        if "cable_acceptance" in self.review:
            self.accepted_cable_handles()
        if action == "finalize" and "whole_book" not in self.task:
            blocked(self.result, "whole_book_required",
                    ["Publishing requires the whole-drawing review: run advance, or submit review.whole_book with the "
                     "task's pages in the extract or finalize call."], "advance", "review.whole_book.pages")
            return
        if "whole_book" in self.task:
            self.book = WholeBookReview(self.evidence, read(self.inventory), scope)
            self.book_report = self.book.scope_report(self.task["whole_book"].get("pages", []))
            if self.task["whole_book"].get("guided"):
                self.book_report["guided_pages"], self.book_report["continuation_gaps"] = page_checks(
                    self.book, self.task["whole_book"], self.book_report)
                if "blocker" in self.task["whole_book"]:
                    stop = fields(self.task["whole_book"]["blocker"], "whole_book.blocker",
                                  ("reason", "source_refs", "string_ids"), ("reason", "source_refs"))
                    if not isinstance(stop["source_refs"], list) or not stop["source_refs"] or not nonempty(stop["reason"]):
                        raise TaskError("invalid_book_review", "A blocker needs original references and the remaining gap.")
                    for ref in stop["source_refs"]:
                        self.book.locate(ref)
                    self.book_report["guided_blocker"] = stop
            self.write_book_report()
            if action == "finalize" and self.book_report["issues"]:
                blocked(self.result, "whole_book_scope", self.book_report["issues"], "extract",
                        "review.whole_book.pages", "scope.regions", guide="review_rules")
                return
            if action == "extract" and self.book_report["missing_pages"]:
                self.result["diagnostics"].append({
                    "code": "whole_book_pages_pending", "guide": "review_rules",
                    "message": f"{len(self.book_report['missing_pages'])} original pages or layouts still need their "
                               "whole-drawing review. Submit review.whole_book.pages before finalize."})
        if action == "finalize":
            changed = [field for field, fingerprint in self.draft_inputs(scope).items()
                       if saved_inputs.get(field) != fingerprint]
            if changed:
                blocked(self.result, "draft_inputs_changed",
                        ["Run extract to prepare a new whole-drawing draft for the changed scope or drawing parameters."],
                        "extract", *changed)
                return
        if self.manual:
            self.manual_extract(scope)
        else:
            self.vector_extract(scope)

    def write_book_report(self):
        path = self.work / "whole-book-review.json"
        write_json(path, self.book_report)
        add_artifacts(self.result, self.root, {"whole_book_review": path})

    def finish_draft(self, submitted_config):
        finalizing = self.result["action"] == "finalize"
        evidence = self.evidence
        topology, rows, coverage = (
            evidence.public_document(role, read(self.engine / PRODUCTS[role]))
            for role in ("topology", "string_review", "coverage")
        )
        topology_path = self.work / "topology.json"
        coverage_path = self.work / "coverage.json"
        write_json(topology_path, topology)
        write_json(coverage_path, coverage)
        write_json(self.review_queue_path, review_queue(topology, rows["rows"], coverage["gates"]))
        self.result.update(status="needs_review", next_action={"action": "finalize", "fields": []})
        add_artifacts(self.result, self.root, {"draft_topology": topology_path, "review_queue": self.review_queue_path,
                                              "coverage": coverage_path,
                                              "draft_manifest": self.engine / PRODUCTS["manifest"]})
        proposal = self.engine / RECEIPTS["cable_proposals"]
        if (not self.manual and not self.review.get("cable_acceptance") and proposal.is_file()
                and read(proposal)["proposals"]):
            add_artifacts(self.result, self.root, {role: self.engine / RECEIPTS[role]
                                                  for role in ("cable_proposals", "candidate_manifest")})
            self.result["diagnostics"].append({"code": "review_cable_proposals", "guide": "workflow",
                                               "message": "Read cable_proposals and check each candidate with cad_proposal."})
        if "whole_book" not in submitted_config:
            if finalizing:
                blocked(self.result, "whole_book_required",
                        ["Publishing requires the whole-drawing review: run advance, or submit review.whole_book with "
                         "the task's pages in the extract or finalize call."], "advance", "review.whole_book.pages")
            return
        if self.book is None:
            self.book = WholeBookReview(self.evidence, read(self.inventory), submitted_config["scope"])
            self.book_report = self.book.scope_report(submitted_config["whole_book"].get("pages", []))
            if submitted_config["whole_book"].get("guided"):
                self.book_report["guided_pages"], self.book_report["continuation_gaps"] = page_checks(
                    self.book, submitted_config["whole_book"], self.book_report)
        self.book_report = reconcile_book(self.book, self.book_report, submitted_config, topology, rows["rows"],
                                          coverage, self.engine)
        if self.manual:
            self.book_report["paths"], issues = path_checks(read(self.engine / PRODUCTS["manifest"]), topology)
        else:
            issues = [] if self.task.get("lean") else book_sample_issues(self.engine, self.original["sha256"])
        self.book_report["issues"].extend(issues)
        self.write_book_report()
        if finalizing and not self.book_report["issues"] and "guided_blocker" not in self.book_report:
            self.publish(submitted_config)
            return
        rows_path = self.work / "whole-book-strings.json"
        write_json(rows_path, rows["rows"])
        add_artifacts(self.result, self.root, {"whole_book_strings": rows_path})
        if finalizing:
            if pending_observations(self.book_report):
                blocked(self.result, "original_read_required", ["Submit the original observations before reconciliation."],
                        "finalize", "review.whole_book.string_checks", guide="review_rules")
            else:
                blocked(self.result, self.recheck_code(), self.book_report["issues"], "finalize", "review.whole_book",
                        guide="review_rules")

    def recheck_code(self):
        """Name the reason a recheck still blocks the publication."""
        checks = [*self.book_report.get("guided_pages", []), *self.book_report.get("guided_strings", [])]
        if any(row.get("status") == "stale" for row in checks):
            return "stale_revision"
        if any(row.get("status") == "needs_evidence" for row in checks):
            return "evidence_missing"
        return "whole_book_recheck"

    def draft_artifacts(self):
        snapshot = {role: self.engine / name for role, name in (PRODUCTS | RECEIPTS).items()
                    if (not self.manual or role in PRODUCTS or role == "discovery")
                    and (self.engine / name).is_file()}
        return {role: artifact(self.root, path) for role, path in snapshot.items()}

    def draft_configuration_sha(self, config):
        if config.get("whole_book", {}).get("guided"):
            return digest({key: value for key, value in config.items() if key != "whole_book"})
        return digest(config)

    def reuse_draft(self, submitted_config):
        if not self.draft.is_file():
            return False
        saved = read(self.draft)
        if (saved["config_sha256"] != self.draft_configuration_sha(submitted_config)
                or saved["extractor_fingerprint"] != self.publication_fingerprint()
                or saved["artifacts"] != self.draft_artifacts()):
            return False
        self.result["diagnostics"].append({"code": "draft_reused", "message": "Reused the current whole-drawing draft."})
        self.finish_draft(submitted_config)
        return True

    def record_draft(self, submitted_config):
        self.finish_draft(submitted_config)
        if self.result["action"] == "extract" or submitted_config.get("whole_book", {}).get("guided"):
            write_json(self.draft, {"config_sha256": self.draft_configuration_sha(submitted_config),
                                    "draft_inputs": self.draft_inputs(submitted_config["scope"]),
                                    "extractor_fingerprint": self.publication_fingerprint(),
                                    "artifacts": self.draft_artifacts()})

    def accepted_cable_handles(self):
        if self.source.suffix.lower() not in (".dwg", ".dxf"):
            raise TaskError("invalid_task", "Cable acceptance applies to CAD proposals.")
        approval = fields(self.review["cable_acceptance"], "review.cable_acceptance",
                          ("proposal_sha256", "handles"), ("proposal_sha256", "handles"))
        proposal = self.engine / RECEIPTS["cable_proposals"]
        if not proposal.is_file() or source_info(proposal)["sha256"] != approval["proposal_sha256"]:
            raise TaskError("proposal_changed", "Review the currently indexed CAD cable proposal again.")
        handles = approval["handles"]
        if not isinstance(handles, list) or not handles or any(not isinstance(h, str) or not h for h in handles):
            raise TaskError("invalid_task", "review.cable_acceptance.handles must be a nonempty array of handles.")
        return handles

    def vector_extract(self, scope):
        profile = None
        if self.result["action"] == "extract":
            report = read(self.preflight_report) if self.preflight_report.is_file() else {}
            if report.get("ready_to_extract") and report["configuration_sha256"] == self.preflight_sha():
                add_artifacts(self.result, self.root, {"preflight_report": self.preflight_report})
            else:
                profile = self.preflight(scope)
                if profile is None:
                    return
        if "mode" in self.extraction:
            submitted_config = self.checked_configuration()
            if self.reuse_publication(submitted_config) or self.reuse_draft(submitted_config):
                return
        if profile is None:
            frozen = (self.cache / HOLDOUT_PLAN_FILE).is_file()
            assessed = read(self.assessment)["scope_sha256"] if self.assessment.is_file() else None
            if not frozen or assessed != self.scope_key(scope):
                profile = self.preflight(scope)
            else:
                mode = self.extraction.get("mode")
                if mode not in VECTOR_MODES[self.source.suffix.lower()]:
                    blocked(self.result, "extraction_config_required", ["Record the extraction mode."], "extract", "extraction.mode")
                    return
                try:
                    profile = self.profile(scope)
                except TaskError:
                    profile = self.preflight(scope)
                if profile is not None and mode == "pdf":
                    outline = any(r["label"].get("style") != "native_text" for r in profile["calibration"]["regions"])
                    mapping = self.review.get("glyph_map")
                    changed_mapping = False
                    if mapping is not None:
                        try:
                            changed_mapping = read(path_from(self.base, mapping)) != read(self.cache / "glyph-map.json")
                        except (OSError, ValueError):
                            changed_mapping = True
                    if ((outline and mapping is None) or changed_mapping
                            or (mapping is not None and
                                not matches_pdf_preparation(self.cache, self.original["sha256"], profile))):
                        profile = self.preflight(scope)
        if profile is None:
            return
        self.resolve_samples(profile)
        mapping = path_from(self.base, self.review["glyph_map"]) if "glyph_map" in self.review else None
        accepted = self.accepted_cable_handles() if "cable_acceptance" in self.review else ()
        verify_profile_sources(profile)
        submitted_config = self.checked_configuration()
        _, payload = run_review(self.engine, self.source, self.original["sha256"], profile,
                                glyph_map=mapping, accepted=accepted, previews=False)
        if self.config_sha() != digest(submitted_config):
            raise TaskError("configuration_changed", "Input files changed during extraction. Submit the task again.")
        status = payload["status"]
        if status in ("review_scope", "review_holdouts"):
            blocked(self.result, status, payload["scope_review" if status == "review_scope" else "holdout_review"],
                    "extract", "scope.regions", "holdouts")
        elif status == "review_glyph_atlas":
            self.glyph_review()
        elif status in ("complete", "review_required"):
            self.record_draft(submitted_config)
        elif status == "invalid":
            if "errors" in payload:
                raise TaskError("invalid_topology", "; ".join(payload["errors"]))
            proposal = self.engine / RECEIPTS["cable_proposals"]
            if proposal.is_file() and read(proposal)["proposals"] and not self.review.get("cable_acceptance"):
                self.cable_review()
            else:
                report = read(self.engine / PRODUCTS["validation"])
                raise TaskError("invalid_topology", "; ".join(report["errors"]))
        else:
            raise TaskError("engine_error", f"Unexpected extraction result: {status}.")
        if self.result["status"] not in ("completed", "completed_with_unresolved"):
            add_artifacts(self.result, self.root, {"geometry_preparation": self.cache / GEOMETRY_RECEIPT})

    def cable_review(self):
        add_artifacts(self.result, self.root, {role: self.engine / RECEIPTS[role]
                                              for role in ("cable_proposals", "candidate_manifest")})
        blocked(self.result, "review_cable_proposals", ["Review the source-located CAD cable proposals."],
                "extract", "review.cable_acceptance", guide="workflow")

    def glyph_review(self):
        directory = self.engine / "work/prepared"
        if not read(directory / "prepared.json")["glyphs"]:
            blocked(self.result, "no_glyph_templates", ["Check the outline label settings or submit a manual manifest."],
                    "extract", "extraction.parameters")
            return
        add_artifacts(self.result, self.root, glyph_previews(directory))
        blocked(self.result, "review_glyph_atlas", ["Read the original glyph atlas and supply a glyph map."],
                "extract", "review.glyph_map")

    def manual_extract(self, scope):
        mode = "manual_image" if self.image_source else "manual_pdf"
        if self.extraction.get("mode") != mode or "manifest" not in self.extraction:
            blocked(self.result, "manifest_required", [f"Supply a source-reviewed manifest with mode {mode}."],
                    "extract", "extraction.mode", "extraction.manifest")
            return
        if self.review or self.extraction.keys() - {"mode", "manifest", "expected_counts"}:
            raise TaskError("invalid_task", "Record manual geometry, labels and access in the manifest.")
        if not self.image_source and (self.task["schema_version"] == TASK_VERSION or "scope" in self.task):
            if issues := self.assess_scope(scope):
                blocked(self.result, "review_scope", issues, "extract", "scope.regions", guide="calibration")
                return
            self.write_preflight_report({"mode": mode, "scope_assessment": read(self.assessment)},
                                        ready_to_extract=True)
        submitted_config = self.checked_configuration()
        if self.reuse_publication(submitted_config) or self.reuse_draft(submitted_config):
            return
        manifest = self.evidence.input(read(path_from(self.base, self.extraction["manifest"])))
        source = manifest["source"]
        frame = "image_px" if self.image_source else "drawing_xy"
        if source["coordinate_frame"] != frame or source.get("sha256") != self.original["sha256"]:
            raise TaskError("invalid_manifest_source", f"The manual manifest needs {frame} and this original's digest.")
        source.update(self.original)
        if self.image_source:
            size = read(self.inventory)["image_size_px"]
            if source.get("image_size_px", size) != size:
                raise TaskError("invalid_manifest_source", "Image dimensions do not match the discovered original.")
            source["image_size_px"] = size
        if "scope" in self.task or "holdouts" in self.task:
            source["reviewed_scope"] = self.evidence.input(scope)
        if "expected_counts" in self.extraction:
            source["reviewed_counts"] = self.extraction["expected_counts"]
        try:
            topology, report, coverage, index = self.compile_manual(manifest)
        except (ManifestError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise TaskError("invalid_topology", f"Invalid manual manifest: {exc}") from exc
        if report["status"] == "invalid":
            raise TaskError("invalid_topology", "; ".join(report["errors"]))
        self.check_manual_evidence(manifest)
        if self.config_sha() != digest(submitted_config):
            raise TaskError("configuration_changed", "Input files changed during extraction. Submit the task again.")
        for role, data in (("manifest", manifest), ("topology", topology), ("validation", report),
                           ("coverage", coverage), ("string_review", index)):
            write_json(self.engine / PRODUCTS[role], data)
        self.record_draft(submitted_config)

    def check_manual_evidence(self, manifest):
        source = manifest["source"]
        locators = SourceLocators(source)

        def resolve_electrical(ref, field):
            if not is_locator(ref):
                raise TaskError("invalid_electrical_evidence", f"{field} requires an original drawing locator.")
            try:
                locators.resolve(ref)
            except (OSError, ValueError) as exc:
                raise TaskError("invalid_electrical_evidence", f"{field}: {exc}") from exc

        def check_electrical_refs(record, context):
            source_refs = record.get("source_refs", [])
            field_refs = record.get("field_refs", {})
            if not isinstance(source_refs, list) or not isinstance(field_refs, dict):
                raise TaskError("invalid_electrical_evidence",
                                f"{context}: source_refs must be an array and field_refs must be an object.")
            for field, ref in record.items():
                if field.endswith("_ref"):
                    resolve_electrical(ref, f"{context}.{field}")
            for index, ref in enumerate(source_refs):
                resolve_electrical(ref, f"{context}.source_refs[{index}]")
            for field, ref in field_refs.items():
                resolve_electrical(ref, f"{context}.field_refs.{field}")

        for record in (*manifest["inventory"].get("modules", []), *manifest["labels"], *manifest["routes"]):
            if ref := record.get("source_ref"):
                locators.resolve(ref)
        for section in ("inverter_groups", "mppt_inventory"):
            for index, record in enumerate(source.get(section, [])):
                check_electrical_refs(record, f"{section}[{index}]")
        for label in manifest["labels"]:
            sid = label["string_id"]
            if "device_ref" in label:
                resolve_electrical(label["device_ref"], f"{sid}.device_ref")
            for index, claim in enumerate(label.get("inverter_claims", [])):
                resolve_electrical(claim["source_ref"], f"{sid}.inverter_claims[{index}].source_ref")
            for index, claim in enumerate(label.get("electrical_assignment", {}).get("claims", [])):
                context = f"{sid}.electrical_assignment.claims[{index}]"
                if "source_ref" not in claim:
                    raise TaskError("invalid_electrical_evidence", f"{context}.source_ref is required.")
                check_electrical_refs(claim, context)
        for index, issue in enumerate(manifest["unresolved"]):
            if issue.get("kind") == "access_evidence":
                check_electrical_refs(issue, f"unresolved[{index}]")

    def compile_manual(self, manifest):
        topology, report = compile_manifest(manifest)
        summary = report["summary"]
        electrical = report.get("electrical_summary", {})
        count = summary["string_count"]
        gates = {name: {"status": "not_checked", "messages": []} for name in GATES}
        gates["scope"]["messages"] = ["Manual manifest scope requires original-document review."]
        gates["independent_holdout"]["messages"] = ["Manual manifest holdouts require original-document review."]
        expected = manifest["source"].get("reviewed_counts", {})
        if not isinstance(expected, dict) or any(key not in summary or type(value) is not type(summary[key])
                                                 for key, value in expected.items()):
            raise TaskError("invalid_task", "extraction.expected_counts must use recognized count fields and types.")
        if expected:
            mismatches = [name for name in expected if expected[name] != summary[name]]
            gates["source_count"] = {"status": "fail" if mismatches else "pass",
                                     "messages": [f"Source count differs for {name}." for name in mismatches]}
        checks = {
            "dc": summary["module_count"] > 0 and summary["assigned_module_count"] == summary["module_count"]
                  and gates["source_count"]["status"] != "fail"
                  and all(row["ordered_module_ids"] for row in topology["strings"]),
            "electrical": count > 0 and electrical.get("strings_with_confirmed_inverter") == count
                          and electrical.get("strings_with_confirmed_mppt") == count
                          and electrical["terminal_conflict_count"] == 0,
        }
        for name, passed in checks.items():
            gates[name]["status"] = "pass" if passed else "fail"
        coverage = {"status": "review_required", "source_sha256": self.original["sha256"], "gates": gates, "expected": expected,
                    "observed": summary, "electrical_summary": electrical}
        return topology, report, coverage, {"source_sha256": self.original["sha256"],
                                            "rows": string_review(manifest, topology)}

    def manual_audit(self, directory):
        manifest = read(directory / PRODUCTS["manifest"])
        self.check_manual_evidence(manifest)
        topology, report, coverage, index = self.compile_manual(manifest)
        source = manifest["source"]
        scope = source.get("reviewed_scope", {})
        issues = scope_locator_issues(scope.get("regions", []), SourceLocators(source))
        issues.extend(f"{role} differs from the recomputed manual result."
                      for role, doc in (("topology", topology), ("validation", report),
                                        ("coverage", coverage), ("string_review", index))
                      if read(directory / PRODUCTS[role]) != doc)
        paths, path_issues = path_checks(manifest, topology)
        issues.extend(path_issues)
        return {"issues": issues, "recomputed_status": coverage["status"], "gates": coverage["gates"],
                "summary": report["summary"], "unresolved": topology["unresolved"], "paths": paths}

    def checked_configuration(self):
        config = self.configuration()
        for key, item in self.sources.items():
            if source_info(Path(item["file"])) != item:
                raise TaskError("source_changed", f"Source {key} changed during this action.")
        for name, value in (("glyph_map", self.review.get("glyph_map")), ("manifest", self.extraction.get("manifest"))):
            if value is not None:
                config[name] = source_info(path_from(self.base, value))
        if "cable_acceptance" in self.review:
            config["cable_acceptance"] = self.review["cable_acceptance"]
        return config

    def config_sha(self):
        return digest(self.checked_configuration())

    def publication_fingerprint(self, mode=None, manual=None):
        files = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                 for path in SCRIPTS.glob("*.py") if not path.name.startswith("test_")}
        manual = self.manual if manual is None else manual
        mode = self.extraction.get("mode") if mode is None else mode
        return digest({"scripts": files, "runtime": None if manual else extractor_fingerprint(mode)})

    def reuse_publication(self, submitted_config):
        current = self.work / "current.json"
        if self.result["action"] != "finalize" or not current.is_file():
            return False
        publication_id = read(current)["publication_id"]
        directory, info = publication_receipt(self.root, publication_id)
        if (info["schema_version"] != TASK_VERSION or info["config_sha256"] != digest(submitted_config)
                or info["extractor_fingerprint"] != self.publication_fingerprint()):
            return False
        self.audit(publication_id, directory, info)
        return True

    def publish(self, submitted_config):
        publications = self.root / "publications"
        publications.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=publications) as temp:
            stage = Path(temp) / "publication"
            snapshot = stage / "provenance"
            snapshot.mkdir(parents=True)
            config_path = snapshot / "submitted-config.json"
            write_json(config_path, submitted_config)
            paths = {"submitted_config": config_path}
            for role, name in (PRODUCTS | RECEIPTS).items():
                source = self.engine / name
                if role != "discovery" and role in RECEIPTS and (
                    self.manual or role == "candidate_manifest"
                ):
                    continue
                if source.is_file():
                    target = snapshot / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                    paths[f"audit_{role}" if role in PRODUCTS else role] = target
            sources = public_sources(self.evidence.sources)
            info = {"document_type": "pv_topology_publication", "schema_version": TASK_VERSION,
                    "sources": sources, "config_sha256": digest(submitted_config),
                    "extractor_fingerprint": self.publication_fingerprint(),
                    "artifacts": {role: artifact(stage, path) for role, path in paths.items()}}
            audited, issues = self.audit_snapshot(stage, info)
            if issues:
                self.audit_failed(issues)
                return
            topology, coverage, validation = (
                self.evidence.public_document(role, read(snapshot / PRODUCTS[role]))
                for role in ("topology", "coverage", "validation")
            )
            if "whole_book" in audited:
                apply_book_review(topology, audited["whole_book"])
                coverage["delivery_status"] = audited["recomputed_status"]
            topology_path = stage / "topology.json"
            report_path = stage / "report.json"
            write_json(topology_path, topology)
            audit_report = {key: value for key, value in audited.items()
                            if key not in ("unresolved", "gates", "summary", "electrical_summary")}
            if validation.get("electrical_summary") == coverage.get("electrical_summary"):
                validation.pop("electrical_summary", None)
            write_json(report_path, {"document_type": "pv_topology_report", "schema_version": TASK_VERSION,
                                     "coverage": coverage, "validation": validation,
                                     "audit": {**audit_report, "status": "consistent"}})
            info["artifacts"].update(topology=artifact(stage, topology_path), report=artifact(stage, report_path))
            publication_id = digest(info)
            write_json(snapshot / "publication.json", info)
            final = publications / publication_id
            if final.exists():
                _, saved = publication_receipt(self.root, publication_id)
                issues = self.publication_issues(final, saved)
                if saved != info or issues:
                    self.audit_failed(issues or ["Existing publication differs from the audited snapshot."], publication_id)
                    return
            else:
                stage.replace(final)
        write_json(self.work / "current.json", {"publication_id": publication_id})
        self.finish_publication(publication_id, info, audited)

    def publication_issues(self, directory, info):
        return [f"Published artifact {role!r} does not match its recorded hash."
                for role, item in info["artifacts"].items()
                if not (path := directory / item["path"]).is_file() or source_info(path)["sha256"] != item["sha256"]]

    def audit_snapshot(self, directory, info):
        issues = self.publication_issues(directory, info)
        if info["sources"]["main"] != public_sources({"main": self.original})["main"]:
            issues.append("The publication belongs to a different original.")
        for key, source in info["sources"].items():
            path = Path(source["path"])
            if not path.is_file() or source_info(path)["sha256"] != source["sha256"]:
                issues.append(f"Source {key} no longer matches its publication identity.")
        recomputed = {}
        engine_changed = None
        try:
            submitted = directory / info["artifacts"]["submitted_config"]["path"]
            config = read(submitted)
            if digest(config) != info["config_sha256"]:
                issues.append("The submitted configuration does not match the publication receipt.")
            snapshot = directory / "provenance"
            manual = "effective_profile" not in info["artifacts"]
            recomputed = self.manual_audit(snapshot) if manual else audit_delivery(snapshot)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            issues.append(f"Cannot recompute published evidence: {exc}")
        else:
            issues.extend(recomputed.pop("issues"))
            mode = config["extraction"].get("mode")
            engine = self.publication_fingerprint(mode, manual)
            if info["extractor_fingerprint"] != engine:
                engine_changed = info["extractor_fingerprint"]
                # The published snapshot is still authoritative for its recorded evidence. Refuse to pretend a
                # byte-level recomputation happened, but do not turn an older publication into a failed audit.
                recomputed["engine_changed"] = True
            evidence = Evidence({key: {"file": item["path"], "sha256": item["sha256"]}
                                 for key, item in info["sources"].items()}, self.base)
            policy = config.get("whole_book", {}) if "whole_book" in config else None
            if policy is None:
                level = "engine_only"
            elif not policy.get("guided"):
                level = "whole_book"
            elif policy.get("source_first"):
                level = "source_first"
            else:
                level = "guided"
            recomputed["quality_level"] = level
            if not manual:
                coverage = evidence.public_document("coverage", read(snapshot / PRODUCTS["coverage"]))
                recomputed["gates"] = {
                    key: {**coverage["gates"][key], "status": "not_checked" if value is None else
                          "pass" if value else "fail"}
                    for name, value in recomputed["gates"].items() if (key := name.removesuffix("_pass")) in GATES
                }
            recomputed = evidence.output(recomputed)
            if "whole_book" in config and engine_changed is None:
                book = WholeBookReview(evidence, read(snapshot / RECEIPTS["discovery"]), config["scope"])
                report = book.scope_report(config["whole_book"].get("pages", []))
                if config["whole_book"].get("guided"):
                    report["guided_pages"], report["continuation_gaps"] = page_checks(
                        book, config["whole_book"], report)
                topology, rows, coverage = (
                    evidence.public_document(role, read(snapshot / PRODUCTS[role]))
                    for role in ("topology", "string_review", "coverage")
                )
                review = reconcile_book(book, report, config, topology, rows["rows"], coverage, snapshot)
                if manual:
                    review["paths"] = recomputed["paths"]
                else:
                    path_issues = [] if self.task.get("lean") else book_sample_issues(
                        snapshot, info["sources"]["main"]["sha256"])
                    review["issues"].extend(path_issues)
                issues.extend(review["issues"])
                recomputed["whole_book"] = review
                if not review["issues"]:
                    apply_book_review(topology, review)
                    if "topology" in info["artifacts"] and read(directory / info["artifacts"]["topology"]["path"]) != topology:
                        issues.append("Published topology differs from the recomputed whole-book review.")
                    unresolved_mppt = any(decision["status"] == "unresolved" for decision in review["mppt"].values())
                    if (unresolved_mppt or review["connection_gaps"] or review["count_conflicts"]
                            or review["scanned_partial_strings"] or review.get("path_unresolved")):
                        recomputed["recomputed_status"] = "review_required"
            recomputed["gates_not_checked"] = (["whole_book"] if engine_changed is not None else []) + [
                key for key, gate in recomputed.get("gates", {}).items() if gate["status"] == "not_checked"]
        return recomputed, issues

    def audit_failed(self, issues, publication_id=None):
        self.result.update(status="failed", publication_id=publication_id, next_action=None, artifacts={})
        self.result["diagnostics"].extend({"code": "audit_failed", "message": item} for item in issues)

    def finish_publication(self, publication_id, info, audited):
        self.result.update(status="completed" if audited["recomputed_status"] == "complete" else "completed_with_unresolved",
                           sources=info["sources"], publication_id=publication_id, next_action=None,
                           artifacts={role: {**info["artifacts"][role],
                                             "path": f"publications/{publication_id}/{info['artifacts'][role]['path']}"}
                                     for role in ("topology", "report") if role in info["artifacts"]},
                           quality_level=audited.get("quality_level"),
                           gates_not_checked=audited.get("gates_not_checked", []))
        if audited.get("engine_changed"):
            self.result["diagnostics"].append({
                "code": "engine_changed",
                "message": "The extraction engine changed after this publication; only its recorded evidence "
                           "and artifact hashes were checked."})
        if self.result["action"] == "audit":
            self.result["audit"] = {key: value for key, value in audited.items() if key != "unresolved"}

    def delivered_issues(self, publication_id):
        """Check any task-index entries belonging to the publication being audited."""
        stored = self.root / "result.json"
        index = read(stored).get("artifacts") or {} if stored.is_file() else {}
        return [f"Delivered artifact {role!r} does not match the task index."
                for role, item in index.items()
                if item["path"].startswith(f"publications/{publication_id}/")
                and (not (path := self.root / item["path"]).is_file()
                     or source_info(path)["sha256"] != item["sha256"])]

    def audit(self, publication_id, directory=None, info=None):
        if directory is None:
            directory, info = publication_receipt(self.root, publication_id)
        audited, issues = self.audit_snapshot(directory, info)
        issues.extend(self.delivered_issues(publication_id))
        if issues:
            self.audit_failed(issues, publication_id)
            return
        self.finish_publication(publication_id, info, audited)


def execute(action, task_path, result, publication_id=None):
    base = task_path.parent
    task = fields(read(task_path), "task", ("schema_version", "source", "output_dir", "reference_sources",
                                           "scope", "holdouts", "extraction", "review", "whole_book",
                                           "task_revision", "lean"),
                  ("schema_version", "source", "output_dir"))
    if task["schema_version"] not in (VERSION, TASK_VERSION):
        raise TaskError("invalid_task", f"Use task schema_version {TASK_VERSION}.")
    root = path_from(base, task["output_dir"])
    if task_path.is_relative_to(root):
        raise TaskError("invalid_task", "Keep the task file outside the generated output directory.")
    binding = root / "work/binding.json"
    if publication_id is not None and not binding.is_file():
        raise TaskError("publication_required", "The task has no bound publication directory.")
    result_path = root / "result.json"
    with locked_directory(root):
        owned = binding.is_file()
        try:
            original = identity(base, task["source"])
            result["sources"] = public_sources({"main": original})
            if owned and read(binding) != original:
                raise TaskError("source_changed", "The output directory is bound to another original or original revision.")
            if not owned and any(root.iterdir()):
                raise TaskError("output_in_use", "Use a new or empty output directory for the unified task.")
            if not owned:
                binding.parent.mkdir(exist_ok=True)
                write_json(binding, original)
                owned = True
            if publication_id is None:
                run = Run(task, base, root, original, result)
                run.execute(action)
                if (action != "discover" and result["status"] in ("needs_input", "needs_review")
                        and run.book_report and (stop := run.book_report.get("guided_blocker"))):
                    result.update(status="needs_input", next_action=None)
                    result["diagnostics"].append({"code": "guided_source_blocked", "message": stop["reason"]})
            else:
                Run({}, base, root, original, result).audit(publication_id)
        except (OSError, KeyError, ValueError, TypeError, subprocess.CalledProcessError) as exc:
            record_error(result, exc)
        if owned and action != "audit":
            write_json(result_path, result)


def error_code(exc):
    """Map one engine exception onto the tool error taxonomy; TaskError and ToolFault both carry their own code."""
    code = getattr(exc, "code", None)
    if isinstance(code, str):
        return code
    if isinstance(exc, subprocess.TimeoutExpired):
        return "engine_timeout"
    if isinstance(exc, subprocess.CalledProcessError):
        return "engine_error"
    text = str(exc).lower()
    if isinstance(exc, (FileNotFoundError, IsADirectoryError)) or any(
            marker in text for marker in ("failed to open file", "cannot open", "no such file", "not a pdf",
                                          "is not a valid", "truncated")):
        return "source_invalid"
    return "invalid_input_or_io"


def record_error(result, exc):
    code = error_code(exc)
    result.update(status="failed", next_action=None)
    diagnostic = {"code": code, "message": str(exc)}
    for attribute in ("field", "guide"):
        if isinstance(getattr(exc, attribute, None), str):
            diagnostic[attribute] = getattr(exc, attribute)
    if code == "source_invalid" and "field" not in diagnostic:
        diagnostic["field"] = "source"
    result["diagnostics"].append(diagnostic)
