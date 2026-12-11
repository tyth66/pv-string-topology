#!/usr/bin/env python3
"""Discover PV drawing candidates or extract and verify calibrated four-level topology."""

import argparse
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import importlib
from importlib.metadata import version
from io import StringIO
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from contextlib import redirect_stdout

from compile_topology import compile_file, topology_output_paths, write_json
from drawing_regions import cad_regions, validate_regions
from inspect_source import source_info
from merge_cad_regions import merge_cad_regions
from pdf_access_tables import pdf_access_specs
from review_checks import (delivery_coverage, holdout_evidence_issues, holdout_preflight, original_holdout_issues,
                           record_holdout_plan, reviewed_source_issues, scope_issues)
from reviewed_access import apply_reviewed_access, verify_reviewed_access
from reviewed_labels import apply_reviewed_labels, verify_reviewed_labels
from string_review import string_review


SCRIPTS = Path(__file__).resolve().parent
FINGERPRINT_FILE = "extractor-fingerprint.json"
HOLDOUT_PLAN_FILE = "holdout-plan.json"
CABLE_PROPOSALS_FILE = "cable-proposals.json"
GEOMETRY_RECEIPT = "geometry-preparation.json"
WORK_PRODUCTS = ("prepared", "raw", "raw-manifest.json", "calibration.json", "glyph-map.json", "access.json",
                 CABLE_PROPOSALS_FILE, "accepted-cables.json", "profile.json", FINGERPRINT_FILE, HOLDOUT_PLAN_FILE,
                 GEOMETRY_RECEIPT)


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def extractor_fingerprint(mode):
    shared = ("extract_topology", "inspect_source", "drawing_regions", "linework_chains", "compile_topology")
    readers = ("extract_pdf_strings", "extract_pdf_linework", "pdf_glyph_runs", "pdf_split_shapes", "pdf_access_tables",
               "pdf_text_outlines", "pdf_raster_outlines", "pdf_raster_wiring") \
        if mode == "pdf" else ("extract_dxf_strings", "extract_dxf_segmented", "merge_cad_regions",
                               "read_dxf_access_tables", "review_dxf_candidates", "string_ids")
    digest = hashlib.sha256()
    for name in (*shared, *readers):
        digest.update(name.encode() + b"\0" + hashlib.sha256((SCRIPTS / f"{name}.py").read_bytes()).digest())
    libraries = ("shapely", "PyMuPDF", "Pillow", "opencv-python-headless") if mode == "pdf" else ("shapely", "ezdxf")
    for name in libraries:
        digest.update(f"{name}={version(name)}\n".encode())
    return digest.hexdigest()


def cache_is_current(work, fingerprint):
    stamp = work / FINGERPRINT_FILE
    return stamp.is_file() and read(stamp) == fingerprint


RUN_LOG = ContextVar("run_log", default=None)


@contextmanager
def engine_logs(path):
    token = RUN_LOG.set(path)
    try:
        yield
    finally:
        RUN_LOG.reset(token)


IN_PROCESS_SCRIPTS = {
    "extract_pdf_strings.py": ("extract_pdf_strings", "parser_for", "run"),
    "extract_dxf_strings.py": ("extract_dxf_strings", "parser_for", "run"),
    "extract_dxf_segmented.py": ("extract_dxf_segmented", "parser_for", "run"),
    "read_dxf_access_tables.py": ("read_dxf_access_tables", "parser_for", "run"),
    "review_dxf_candidates.py": ("review_dxf_candidates", "parser_for", "run"),
    "render_pdf_source_overlay.py": ("render_pdf_source_overlay", "parser_for", "run"),
}


def run_script(script, *args, output=None, valid=(0,)):
    """Run one extraction or review script in this process and return its exit code."""
    module_name, parser_name, run_name = IN_PROCESS_SCRIPTS[script]
    module = importlib.import_module(module_name)
    command = [sys.executable, str(SCRIPTS / script), *map(str, args)]
    log_dir = RUN_LOG.get()
    log_path = None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / (Path(script).stem + ".log")
        log_path.open("a", encoding="utf-8").write("# " + " ".join(command) + "\n")
    try:
        options = getattr(module, parser_name)().parse_args([str(value) for value in args])
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else 2
        if log_path is not None and exc.code:
            log_path.open("a", encoding="utf-8").write(f"{exc.code}\n")
        if code not in valid:
            raise subprocess.CalledProcessError(code, command, stderr=str(exc.code or "")) from None
        return code
    stream = StringIO()
    try:
        with redirect_stdout(stream):
            code = getattr(module, run_name)(options) or 0
    except SystemExit as exc:
        if not isinstance(exc.code, int):
            stream.write(f"{exc.code}\n")
        code = exc.code if isinstance(exc.code, int) else 1
    text = stream.getvalue()
    if output is not None and text:
        output.write_text(text, encoding="utf-8")
    if log_path is not None and text:
        log_path.open("a", encoding="utf-8").write(text)
    if code not in valid:
        raise subprocess.CalledProcessError(code, command, stderr=text)
    return code


def cad_options(options):
    result = []
    for name, values in options.items():
        flag = "--" + name.replace("_", "-")
        if isinstance(values, list) and name in {"label_layer", "text_layer"}:
            for value in values:
                result.extend((flag, value))
        elif isinstance(values, list):
            result.extend((flag, *values))
        else:
            result.extend((flag, values))
    return result


def cad_drawing(source, sha, work):
    if source.suffix.lower() != ".dwg":
        return source
    drawing = work / "converted.dxf"
    receipt = work / "conversion-source.json"
    if receipt.exists():
        conversion = read(receipt)
        if conversion != {"original_sha256": sha, "converted_sha256": source_info(drawing)["sha256"]}:
            raise ValueError("DWG conversion does not match the discovery receipt")
        return drawing
    with (work / "conversion.log").open("w", encoding="utf-8") as stream:
        subprocess.run(["dwg2dxf", "--as", "r2004", "-o", str(drawing), str(source)],
                       stdout=stream, stderr=subprocess.STDOUT, check=True)
    version = subprocess.check_output(["dwg2dxf", "--version"], text=True).strip()
    (work / "converter-version.txt").write_text(version + "\n", encoding="utf-8")
    write_json(receipt, {"original_sha256": sha, "converted_sha256": source_info(drawing)["sha256"]})
    return drawing


def discover(source, sha, out, work, pattern):
    from discover_topology import cad_candidates, pdf_candidates

    if source.suffix.lower() == ".pdf":
        hints = pdf_candidates(source, out)
    else:
        if source.suffix.lower() == ".dwg" and shutil.which("dwg2dxf") is None:
            raise ValueError("DWG input requires dwg2dxf from LibreDWG; install it or convert the drawing to DXF")
        drawing = cad_drawing(source, sha, work)
        hints = {"drawing": source_info(drawing), **cad_candidates(drawing, pattern)}
    path = out / "discovery.json"
    write_json(path, {"source_sha256": sha, "source": str(source), "status": "confirm_candidates", **hints})
    return {"status": "confirm_candidates", "discovery": str(path)}


def replace_generated(path, staged=None):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)
    if staged is not None and (staged.exists() or staged.is_symlink()):
        staged.replace(path)


def prepare_geometry(source, sha, profile, stage, cache):
    mode = profile["mode"]
    if mode == "pdf":
        path = stage / "calibration.json"
        write_json(path, profile["calibration"])
        run_script("extract_pdf_strings.py", "prepare", source, path, "--out-dir", stage / "prepared")
        path.unlink()
    else:
        drawing = cad_drawing(source, sha, cache)
        regions = cad_regions(profile)
        validate_regions(regions, lambda r: r.get("layout", "Model"), "bounds")
        with TemporaryDirectory(dir=stage) as folder:
            manifests = [read_cad_region(drawing, region, Path(folder)) for region in regions]
        path = stage / cad_manifest_path(profile)
        path.parent.mkdir(exist_ok=True)
        write_json(path, merge_cad_regions(regions, manifests))


def cad_manifest_path(profile):
    return "raw-manifest.json" if profile["mode"] == "cad_polyline" else "raw/extraction_manifest.json"


def read_cad_region(drawing, region, stage):
    options = {key: value for key, value in region.items() if key not in ("mode", "region_id")}
    target = stage / region["region_id"]
    if region["mode"] == "cad_polyline":
        path = target.with_suffix(".json")
        run_script("extract_dxf_strings.py", drawing, *cad_options(options), output=path)
    else:
        run_script("extract_dxf_segmented.py", drawing, *cad_options(options), "--out-dir", target, valid=(0, 1, 2))
        path = target / "extraction_manifest.json"
        if not path.is_file():
            raise ValueError(f"{region['region_id']}: segmented extraction did not produce a manifest.")
    return read(path)


def prepare_cad_access(source, sha, profile, stage, cache, manifest_dir):
    if "access" not in profile:
        return
    options = dict(profile["access"])
    table_source = Path(options.pop("source", source))
    table_sha = options.pop("source_sha256", sha)
    options.pop("inverter_groups", None)
    regions = cad_regions(profile)
    main_layout = regions[0].get("layout", "Model")
    if "layout" not in options and len({r.get("layout", "Model") for r in regions}) > 1:
        raise ValueError("Select access.layout when extracting several CAD layouts.")
    layout = options.pop("layout", main_layout)
    conversion_dir = cache
    if table_source != source and table_source.suffix.lower() == ".dwg":
        conversion_dir = cache / "access-conversion" / table_sha
        conversion_dir.mkdir(parents=True, exist_ok=True)
    drawing = cad_drawing(table_source, table_sha, conversion_dir)
    run_script("read_dxf_access_tables.py", drawing, "--layout", layout,
               *cad_options(options), output=stage / "access.json")
    if len(regions) == 1 and regions[0]["mode"] == "cad_polyline" and table_source == source and layout == main_layout:
        run_script("review_dxf_candidates.py", manifest_dir / cad_manifest_path(profile), stage / "access.json",
                   output=stage / CABLE_PROPOSALS_FILE)


def calibration_parts(profile):
    if profile["mode"] != "pdf":
        return cad_regions(profile), profile.get("access")
    calibration = profile["calibration"]
    return ({key: value for key, value in calibration.items() if key not in ("access_table", "access_tables")},
            pdf_access_specs(calibration))


def preparation_key(sha, profile):
    geometry, _ = calibration_parts(profile)
    mode = profile["mode"]
    return {"source_sha256": sha, "mode": mode, "geometry": geometry,
            "extractor_fingerprint": extractor_fingerprint(mode)}


def geometry_product(profile):
    return "prepared/prepared.json" if profile["mode"] == "pdf" else cad_manifest_path(profile)


def preparation_path(cache, key):
    identity = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
    return cache / "preparations" / identity


def matching_preflight(cache, key, profile):
    probe = preparation_path(cache, key)
    if (probe / geometry_product(profile)).is_file() and read(probe / "key.json") == key:
        return probe
    return None


def matches_pdf_preparation(cache, sha, profile):
    """A glyph map belongs to the exact prepared geometry and extractor version."""
    if profile["mode"] != "pdf":
        return False
    key = preparation_key(sha, profile)
    if matching_preflight(cache, key, profile):
        return True
    prior = cache / "profile.json"
    if not prior.is_file() or not (cache / geometry_product(profile)).is_file():
        return False
    saved = read(prior)
    return (saved["mode"] == "pdf" and saved["source_sha256"] == sha
            and calibration_parts(saved)[0] == key["geometry"]
            and cache_is_current(cache, key["extractor_fingerprint"]))


def prepare_preflight(source, sha, profile, cache):
    if source.suffix.lower() == ".dwg":
        cad_drawing(source, sha, cache)
    key = preparation_key(sha, profile)
    if (existing := matching_preflight(cache, key, profile)) is not None:
        return existing, True
    with TemporaryDirectory(dir=cache) as tmp:
        stage = Path(tmp) / "geometry"
        stage.mkdir()
        geometry_profile = {**profile, "calibration": key["geometry"]} if profile["mode"] == "pdf" else profile
        with engine_logs(cache / "logs"):
            prepare_geometry(source, sha, geometry_profile, stage, cache)
        if source_info(source)["sha256"] != sha:
            raise ValueError("The original changed during preflight.")
        write_json(stage / "key.json", key)
        target = preparation_path(cache, key)
        target.parent.mkdir(exist_ok=True)
        replace_generated(target, stage)
    return target, False


def pdf_preflight_access(source, sha, profile, cache):
    from extract_pdf_strings import read_access_tables

    _, access = calibration_parts(profile)
    if not access:
        return []
    path = cache / "pdf-access-tables.json"
    key = {"source_sha256": sha, "access": access, "extractor": extractor_fingerprint("pdf")}
    if path.is_file() and (prior := read(path))["key"] == key:
        return prior["tables"]
    tables = read_access_tables(source, profile["calibration"])
    write_json(path, {"key": key, "tables": tables})
    return tables


def build_pdf(work, prepared_path, glyphs, tables):
    from extract_pdf_strings import build_manifest, glyph_map_issues

    prepared = read(prepared_path / "prepared.json")
    if issues := glyph_map_issues(prepared, glyphs):
        raise ValueError("\n".join(issues))
    prepared["access_table"] = tables
    raw = work / "raw"
    raw.mkdir(exist_ok=True)
    write_json(raw / "extraction_manifest.json", build_manifest(prepared, glyphs))
    write_json(work / "glyph-map.json", glyphs)


def table_specs(profile):
    if profile["mode"] != "pdf":
        return [profile["access"]] if "access" in profile else []
    return pdf_access_specs(profile["calibration"])


def verify_table_sources(profile, base=None):
    for table in table_specs(profile):
        if "source" not in table:
            continue
        path = Path(table["source"])
        if base is not None:
            path = (base / path).resolve()
        formats = (".pdf",) if profile["mode"] == "pdf" else (".dwg", ".dxf")
        if path.suffix.lower() not in formats:
            raise ValueError(f"Unsupported access-table format: {path}")
        actual = source_info(path)["sha256"]
        if base is None and actual != table["source_sha256"]:
            raise ValueError(f"Access-table original has changed: {path}. Review it and apply --profile again.")
        table.update(source=str(path), source_sha256=actual)


def verify_profile_sources(profile, base=None):
    verify_table_sources(profile, base)
    verify_reviewed_access(profile, base)
    verify_reviewed_labels(profile, base)


def prepare_holdout_plan(out, sha, scope):
    work = out / "work"
    path = work / HOLDOUT_PLAN_FILE
    plan = record_holdout_plan(scope, None)
    plan["registration"] = {"source_sha256": sha, "method": "before_extraction"}
    if path.is_file() and read(path) == plan:
        return path, None
    if (path.exists() or any((work / name).exists() for name in ("profile.json", "prepared", "raw", "raw-manifest.json"))
            or (out / "coverage.json").exists()):
        raise ValueError("Holdouts can only be registered once, before the first extraction in this directory.")
    return path, plan


def freeze_holdouts(path, plan):
    """Publish a validated plan without replacing an existing freeze."""
    if plan is not None:
        with TemporaryDirectory(dir=path.parent) as folder:
            staged = Path(folder) / path.name
            write_json(staged, plan)
            path.hardlink_to(staged)


def register_holdouts(out, sha, scope, base):
    discovery = read(out / "discovery.json")
    if discovery["source_sha256"] != sha:
        raise ValueError("The page or layout inventory refers to a different original.")
    if issues := original_holdout_issues(scope):
        print(json.dumps({"status": "review_holdouts", "holdout_review": issues}, ensure_ascii=False))
        return 2
    path, plan = prepare_holdout_plan(out, sha, scope)
    if plan is not None:
        original = discovery.get("drawing", {"file": discovery["source"], "sha256": sha})
        if issues := holdout_preflight(scope, original, base):
            print(json.dumps({"status": "review_holdouts", "holdout_review": issues}, ensure_ascii=False))
            return 2
    freeze_holdouts(path, plan)
    print(json.dumps({"status": "holdouts_registered", "plan": str(path)}, ensure_ascii=False))
    return 0


def update_profile(source, sha, profile, old, work, cache):
    geometry, access = calibration_parts(profile)
    old_geometry, old_access = calibration_parts(old) if old else (None, None)
    geometry_file = geometry_product(profile)
    key = preparation_key(sha, profile)
    fingerprint = key["extractor_fingerprint"]
    probe = matching_preflight(cache, key, profile)
    alias = Path(geometry_file).parts[0]
    pdf = profile["mode"] == "pdf"
    geometry_changed = (not old or old["mode"] != profile["mode"] or geometry != old_geometry
                        or not (cache / geometry_file).is_file() or not (cache / alias).is_symlink()
                        or not cache_is_current(work, fingerprint))
    access_changed = geometry_changed or access != old_access
    geometry_origin = "previous_extraction"
    with TemporaryDirectory(dir=work) as tmp:
        stage = Path(tmp)
        names = []
        if geometry_changed:
            geometry_origin = "preflight" if probe is not None else "extraction"
            if probe is None:
                probe, _ = prepare_preflight(source, sha, profile, cache)
            target = probe / alias
            (stage / alias).symlink_to(target.relative_to(cache), target_is_directory=target.is_dir())
            write_json(stage / FINGERPRINT_FILE, fingerprint)
            names.extend(("prepared", "raw", "raw-manifest.json", "calibration.json", "glyph-map.json", FINGERPRINT_FILE))
        if access_changed:
            if pdf and not geometry_changed:
                names.append("raw")
            elif not pdf:
                prepare_cad_access(source, sha, profile, stage, cache, probe if geometry_changed else cache)
                names.extend(("access.json", CABLE_PROPOSALS_FILE, "accepted-cables.json"))
        for name in names:
            replace_generated(work / name, stage / name)
    write_json(work / "profile.json", profile)
    write_json(work / GEOMETRY_RECEIPT, {"origin": geometry_origin, "extractor_fingerprint": fingerprint})


def staged_geometry(work, cache, name):
    path = Path(name)
    alias = work / path.parts[0]
    if alias.is_symlink():
        return cache / alias.readlink() / path.relative_to(path.parts[0])
    return work / path


def finish(out, source, sha, profile, accepted, discovery, cache, reviewed_proposals, source_issues, *, previews=True):
    work = out / "work"
    plan = read(work / HOLDOUT_PLAN_FILE)
    access_config = profile.get("access")
    if access_config is not None and not isinstance(access_config, dict):
        raise ValueError("profile.access must be an object")
    access_map = (access_config or {}).get("inverter_groups") or {}
    if not isinstance(access_map, dict) or not all(
            isinstance(group, str) and group.strip() and isinstance(inverter, str) and inverter.strip()
            for group, inverter in access_map.items()):
        raise ValueError("profile.access.inverter_groups must map group IDs to inverter IDs")
    inverter_groups = {}
    explicit_groups = profile.get("inverter_groups", [])
    if not isinstance(explicit_groups, list):
        raise ValueError("profile.inverter_groups must be an array")
    for entry in explicit_groups:
        if not isinstance(entry, dict) or not isinstance(entry.get("group_id"), str) \
                or not isinstance(entry.get("inverter_id"), str):
            raise ValueError("Each profile.inverter_groups entry needs group_id and inverter_id")
        inverter_groups[entry["group_id"]] = entry["inverter_id"]
    inverter_groups.update(access_map)
    if profile["mode"] == "pdf":
        if accepted:
            raise ValueError("Cable proposals apply to single-polyline CAD only")
        manifest = read(work / "raw" / "extraction_manifest.json")
        if profile.get("reviewed_labels"):
            apply_reviewed_labels(manifest, profile["reviewed_labels"])
        from review_checks import confirm_reviewed_label_completeness
        confirm_reviewed_label_completeness(manifest, profile.get("reviewed_labels_complete"))
        if access_config:
            from review_checks import filter_excluded_access_rows
            filter_excluded_access_rows(manifest, access_config)
    else:
        from read_dxf_access_tables import apply_access_tables
        from review_dxf_candidates import apply_review, propose

        manifest = read(staged_geometry(work, cache, cad_manifest_path(profile)))
        if profile.get("reviewed_labels"):
            apply_reviewed_labels(manifest, profile["reviewed_labels"])
        if "access" in profile:
            access = read(work / "access.json")
            if accepted:
                if not (work / CABLE_PROPOSALS_FILE).is_file():
                    raise ValueError("Cable proposals require single-polyline CAD and an access table in the same drawing layout")
                candidates = propose(manifest, access)
                if missing := set(accepted) - candidates.keys():
                    raise ValueError("No unique cable proposal for " + ", ".join(sorted(missing)))
                if changed := [handle for handle in accepted if candidates[handle] != reviewed_proposals.get(handle)]:
                    raise ValueError("Review the current cable evidence before accepting: " + ", ".join(changed))
                apply_review(manifest, access, list(dict.fromkeys(accepted)), candidates,
                             inverter_groups=inverter_groups or None,
                             source=access["source"] if source.suffix.lower() == ".dwg" else None)
            else:
                # Entity handles refer to the DXF actually read, including when the table was supplied as DWG.
                ref = access["source"]
                apply_access_tables(manifest, access["tables"], access["unresolved"], access["layout"],
                                    access["table_layer"], ref,
                                    inverter_groups=inverter_groups or None)
        elif accepted:
            raise ValueError("Cable proposals require a reviewed access table")

    identity = manifest["source"]
    if source.suffix.lower() == ".dwg":
        identity["original_source"] = {"name": source.name, **source_info(source)}
        identity["conversion"] = {"version": (cache / "converter-version.txt").read_text().strip(),
                                  "target": "r2004", "log": "work/conversion.log"}
    identity["reviewed_scope"] = profile["scope"]
    if explicit_groups:
        explicit = explicit_groups
        explicit_map = {entry["group_id"]: entry["inverter_id"] for entry in explicit
                        if entry.get("group_id") and entry.get("inverter_id")}
        existing = identity.get("inverter_groups", [])
        previous = {entry.get("group_id"): entry.get("inverter_id") for entry in existing
                    if entry.get("group_id") and entry.get("inverter_id")}
        remap = {previous[group]: inverter for group, inverter in explicit_map.items()
                 if group in previous and previous[group] != inverter}
        identity["inverter_groups"] = [entry for entry in existing
                                       if entry.get("group_id") not in explicit_map] + explicit
        if remap:
            for entry in identity.get("mppt_inventory", []):
                if entry.get("inverter_id") in remap:
                    entry["inverter_id"] = remap[entry["inverter_id"]]
    if profile.get("reviewed_access"):
        apply_reviewed_access(manifest, profile["reviewed_access"], profile.get("access_string_pattern"),
                              rounded_pdf_refs=profile.get("rounded_access_plan_refs", False))
    manifest["unresolved"].extend(source_issues)
    path = out / "extraction_manifest.json"
    write_json(path, manifest)
    status = compile_file(path, topology_output_paths(out), overwrite=True, quiet=True, preview=previews)
    report = read(out / "validation_report.json")
    topology = read(out / "pv_string_topology.json") if status in (0, 2) else None
    rows = string_review(manifest, topology) if topology is not None else []
    coverage = delivery_coverage(profile, discovery, manifest, topology, report, plan, rows, sha)
    coverage.update(extractor_fingerprint=read(work / FINGERPRINT_FILE),
                    accepted_cables=list(dict.fromkeys(accepted)))
    if topology is not None:
        write_json(out / "string-review.json", {"source_sha256": sha, "rows": rows})
        write_json(work / "accepted-cables.json", coverage["accepted_cables"])
    outcome = {"complete": 0, "invalid": 1, "review_required": 2}[coverage["status"]]
    write_json(out / "coverage.json", coverage)
    if previews and status in (0, 2) and profile["mode"] == "pdf":
        run_script("render_pdf_source_overlay.py", source, path, "--out-dir", out / "overlays")
    if previews and "electrical_summary" in report and status in (0, 2):
        from render_electrical_overview import render_overview
        (out / "electrical_overview.svg").write_text(render_overview(topology), encoding="utf-8")
    return outcome


def publish_review(out, stage, products):
    previous = stage / "previous"
    (previous / "work").mkdir(parents=True)
    backed_up, installed = [], []
    try:
        for name in products:
            live, pending, backup = out / name, stage / name, previous / name
            if live.exists() or live.is_symlink():
                live.replace(backup)
                backed_up.append(name)
            if pending.exists() or pending.is_symlink():
                pending.replace(live)
                installed.append(name)
    except OSError:
        for name in reversed(installed):
            (out / name).replace(stage / name)
        for name in reversed(backed_up):
            (previous / name).replace(out / name)
        raise


def run_review(out, source, sha, profile, *, finish_only=False, glyph_map=None, accepted=(), previews=True):
    cache = out / "work"
    profile_path = cache / "profile.json"
    old = read(profile_path) if not finish_only and profile_path.is_file() else None
    discovery = read(out / "discovery.json") if (out / "discovery.json").is_file() else {}
    if discovery and discovery["source_sha256"] != sha:
        raise ValueError("Drawing inventory refers to another original. Discover this drawing in a new output directory.")
    if not finish_only and profile["mode"] == "pdf":
        from extract_pdf_strings import validate_calibration

        validate_calibration(profile["calibration"])
    if issues := scope_issues(profile, discovery):
        return 2, {"status": "review_scope", "scope_pass": False, "scope_review": issues}
    if not finish_only and not profile.get("lean") and (issues := holdout_evidence_issues(profile["scope"])):
        return 2, {"status": "review_holdouts", "holdout_review": issues}
    source_issues = reviewed_source_issues(profile)
    proposal_path = cache / CABLE_PROPOSALS_FILE
    reviewed_proposals = ({item["source_line_handle"]: item for item in read(proposal_path)["proposals"]}
                          if accepted and proposal_path.is_file() else {})
    cache.mkdir(exist_ok=True)
    with engine_logs(cache / "logs"), TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        work = stage / "work"
        work.mkdir()
        for name in WORK_PRODUCTS:
            original = cache / name
            if original.is_symlink():
                (work / name).symlink_to(original.readlink(), target_is_directory=original.is_dir())
            elif original.is_dir():
                shutil.copytree(original, work / name)
            elif original.is_file():
                shutil.copy2(original, work / name)
        products = [*(f"work/{name}" for name in WORK_PRODUCTS), "extraction_manifest.json", "coverage.json",
                    "string-review.json", "electrical_overview.svg", "overlays",
                    *(path.name for path in topology_output_paths(out))]

        if not finish_only:
            plan_path = work / HOLDOUT_PLAN_FILE
            prior_plan = read(plan_path) if plan_path.is_file() else None
            legacy = any((cache / name).exists() for name in ("prepared", "raw", "raw-manifest.json"))
            legacy_scope = (old or {}).get("scope", {}) if legacy else None
            write_json(plan_path, record_holdout_plan(profile["scope"], prior_plan, legacy_scope))
            update_profile(source, sha, profile, old, work, cache)
        if profile["mode"] == "pdf":
            mapping = work / "glyph-map.json"
            if glyph_map is None and not mapping.is_file() and any(
                region["label"].get("style") != "native_text" for region in profile["calibration"]["regions"]
            ):
                publish_review(out, stage, products)
                return 2, {"status": "review_glyph_atlas", "atlas": str(cache / "prepared/glyph-atlas.png")}
            glyphs = read(glyph_map) if glyph_map is not None else read(mapping) if mapping.is_file() else {}
            if not (work / "raw").exists() or (glyph_map is not None and glyphs != read(mapping)):
                build_pdf(work, staged_geometry(work, cache, "prepared"), glyphs,
                          pdf_preflight_access(source, sha, profile, cache))

        status = finish(stage, source, sha, profile, accepted, discovery, cache, reviewed_proposals, source_issues,
                        previews=previews)
        report = out / "validation_report.json"
        if status == 1 and report.is_file() and read(report)["status"] in ("complete", "review_required"):
            return 1, read(stage / report.name)
        publish_review(out, stage, products)
        return status, read(out / "coverage.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--out-dir", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--finish", action="store_true", help="Compile the current run after source review")
    mode.add_argument("--discover", action="store_true", help="List candidate views and entities from the original")
    mode.add_argument("--profile", type=Path, help="Source-verified calibration for a newly discovered drawing")
    mode.add_argument("--register-holdouts", type=Path, metavar="SCOPE",
                      help="Lock source-read sample expectations after discovery and before extraction")
    parser.add_argument("--accept", nargs="+", metavar="CABLE", help="Explicit CAD cable selection for this compilation")
    parser.add_argument("--glyph-map", type=Path, help="Reviewed PDF glyph map for --finish or matching prepared geometry")
    parser.add_argument("--label-pattern", help="Additional CAD string pattern for --discover")
    parser.add_argument("--no-previews", action="store_true", help="Skip rendering compiled results")
    args = parser.parse_args()
    source = args.source.resolve()
    out = args.out_dir.resolve()
    suffix = source.suffix.lower()
    if suffix not in (".pdf", ".dwg", ".dxf"):
        parser.error("Expected a PDF, DWG or DXF drawing")
    if args.accept and (suffix == ".pdf" or not (args.profile or args.finish)):
        parser.error("--accept requires a CAD --profile or --finish after reviewing the current proposals")
    if suffix == ".dwg" and shutil.which("dwg2dxf") is None:
        parser.error("DWG input requires dwg2dxf from LibreDWG; install it or convert the drawing to DXF")
    sha = source_info(source)["sha256"]
    work = out / "work"
    if any(path and path.resolve().is_relative_to(work) for path in (args.profile, args.glyph_map)):
        parser.error("Submit profile and glyph-map inputs outside the generated work directory")
    if args.register_holdouts is not None:
        try:
            if args.glyph_map or args.label_pattern:
                raise ValueError("--register-holdouts only needs the original, output directory and reviewed scope JSON.")
            scope = read(args.register_holdouts)
            if not isinstance(scope, dict) or not isinstance(scope.get("scope", scope), dict):
                raise ValueError("Reviewed holdout scope must be a JSON object.")
            return register_holdouts(out, sha, scope.get("scope", scope), args.register_holdouts.resolve().parent)
        except (OSError, ValueError) as exc:
            print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1
    profile_path = work / "profile.json"
    if args.finish:
        if not profile_path.is_file():
            parser.error("No reviewed profile for this run. Discover the drawing and apply --profile first.")
        profile = read(profile_path)
        if profile["source_sha256"] != sha:
            parser.error("Output directory was prepared from another source")
        if not cache_is_current(work, extractor_fingerprint(profile["mode"])):
            parser.error("Saved extraction uses a different extractor version. Review and apply --profile again.")
        try:
            verify_profile_sources(profile)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        if profile["mode"] == "pdf":
            if args.glyph_map is None and not (work / "raw").exists():
                parser.error("--finish requires the reviewed --glyph-map for this PDF")
        elif args.glyph_map is not None:
            parser.error("--glyph-map requires a PDF")
    else:
        if args.glyph_map is not None and (args.profile is None or suffix != ".pdf"):
            parser.error("--glyph-map is used with --finish or a PDF profile with matching prepared geometry")
        if args.profile is not None:
            profile = read(args.profile)
            if profile.get("source_sha256") != sha:
                parser.error("Reviewed profile must reference the current original SHA-256")
            valid_modes = ("pdf",) if suffix == ".pdf" else ("cad_segmented", "cad_polyline")
            if profile.get("mode") not in valid_modes:
                parser.error("Profile mode does not match the drawing type")
            if not isinstance(profile.get("scope"), dict) or not profile["scope"]:
                parser.error("Profile must record the reviewed view and source evidence in scope")
            if suffix == ".pdf" and not isinstance(profile.get("calibration"), dict):
                parser.error("A PDF profile must contain its reviewed calibration object")
            if suffix != ".pdf":
                if ("extract" in profile) == ("extract_regions" in profile):
                    parser.error("A CAD profile needs either extract or extract_regions")
                if any(r["mode"] not in valid_modes for r in cad_regions(profile)):
                    parser.error("A CAD extraction region has an unsupported mode")
            try:
                verify_profile_sources(profile, args.profile.resolve().parent)
            except (OSError, ValueError) as exc:
                parser.error(str(exc))
            if args.glyph_map is not None and not matches_pdf_preparation(work, sha, profile):
                parser.error("A glyph map submitted with --profile needs matching prepared geometry.")
        if args.label_pattern and (suffix == ".pdf" or args.profile is not None):
            parser.error("--label-pattern requires CAD discovery")
        out.mkdir(parents=True, exist_ok=True)
        discovery = out / "discovery.json"
        old = read(profile_path) if args.profile is not None and profile_path.is_file() else None
        receipt = old or (read(discovery) if args.profile is not None and discovery.is_file() else None)
        if any(out.iterdir()) and (receipt is None or receipt["source_sha256"] != sha):
            parser.error("--out-dir must be new, empty, or already bound to this original")
        if args.profile is None:
            work.mkdir()
            result = discover(source, sha, out, work, re.compile(args.label_pattern) if args.label_pattern else None)
            print(json.dumps(result, ensure_ascii=False))
            return 2
    try:
        status, result = run_review(out, source, sha, profile, finish_only=args.finish, glyph_map=args.glyph_map,
                                    accepted=args.accept or (), previews=not args.no_previews)
        print(json.dumps(result, ensure_ascii=False), file=sys.stderr if status == 1 and "errors" in result else sys.stdout)
        return status
    except (subprocess.CalledProcessError, ValueError, OSError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
