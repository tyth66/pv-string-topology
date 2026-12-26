"""Dependency-driven region cache reuse, invalidation and corruption recovery."""

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import ezdxf
import ezdxf.recover
import pymupdf
import pytest

import pv_topology.extract.region_extraction as region_extraction
import pv_topology.extract.sources as sources
import pv_topology.tools as tools
from pv_topology.extract.region_extraction import extract_region, fingerprint, region_settings
from pv_topology.extract.semantics import DEFAULT_PROFILE
from pv_topology.tools.regions import measured_region, run_regions, source_errors
from pv_topology.tools.trials import selected_observations


@pytest.fixture(autouse=True)
def _clear_source_caches():
    for cache in (sources._source_info_cached, sources._pdf_page_cached, sources._dxf_document_cached):
        cache.cache_clear()
    yield
    for cache in (sources._source_info_cached, sources._pdf_page_cached, sources._dxf_document_cached):
        cache.cache_clear()


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _native_wiring_pdf(path, label="Q1-01(2)"):
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for left in (32, 60):
            page.draw_rect((left, 40, left + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), label, fontsize=8)
        document.save(path)
    return path


def _glyph_pdf(path):
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.draw_polyline([(34, 30), (37, 30), (37, 38), (36, 38), (36, 31), (34, 31)],
                           fill=(0, 0, 0), color=None, closePath=True)
        page.draw_polyline([(38.5, 30), (41.5, 30), (41.5, 31), (39.5, 31), (39.5, 38), (38.5, 38)],
                           fill=(0, 0, 0), color=None, closePath=True)
        document.save(path)
    return path


def _native_options(match_distance=12):
    return {
        "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
        "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                  "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
        "label": {"style": "native_text", "id_pattern": r"(Q1-\d+)\((\d+)\)",
                  "match_distance_pt": match_distance, "match_margin_pt": 2},
    }


def _glyph_options(match_margin=2):
    return {
        "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
        "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                  "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
        "label": {"style": "outlined_text", "id_pattern": r"(K[79])",
                  "glyph_height_pt": [5, 9], "baseline_tolerance_pt": .5,
                  "character_gap_pt": 2, "match_distance_pt": 12, "match_margin_pt": match_margin},
    }


def _wiring_region(parameters="view"):
    return {"source_id": "main", "unit_id": "P1", "region_id": "P1-R1", "role": "wiring",
            "page": 1, "bounds": [0, 0, 140, 90], "parameters": parameters}


def _wiring_config(match_distance=12, **extra):
    return {"mode": "pdf", "parameters": {"view": _native_options(match_distance)},
            "calibration": {}, "glyph_map": {}, **extra}


def _minimal_manifest(region_id):
    return {"source": {"region_id": region_id}, "inventory": {"type": "explicit", "modules": []},
            "routes": [], "labels": [], "unresolved": []}


def _access_pdf(path):
    with pymupdf.open() as document:
        document.new_page(width=220, height=200)
        document.save(path)
    return path


def _explicit_access_region(source_ref):
    return {
        "source_id": "main", "unit_id": "P1", "region_id": "P1-R1", "role": "access",
        "page": 1, "bounds": [0, 0, 220, 200],
        "access": {"rows": [{"group_id": "N201", "string_id": "N201 ZC01", "mppt": "MPPT1",
                              "terminal": "PV02", "count": 16, "source_ref": source_ref}]},
    }


@pytest.mark.parametrize("suffix,location", [("pdf", {"page": 1}), ("dxf", {"layout": "Model"})])
def test_semantic_dependencies_cover_effective_rules_without_remeasuring_wires(tmp_path, suffix, location):
    drawing = tmp_path / ("drawing." + suffix)
    drawing.write_bytes(b"x")
    access = dict(location, role="access", region_id="A")
    wiring = dict(location, role="wiring", region_id="W")

    def key(region, profile=None):
        return region_settings(drawing, region, {"semantic_profile": profile}, "digest")[0]

    assert key(access) == key(access, DEFAULT_PROFILE.as_dict())
    assert key(access, {"headers": {"count": ["Panel Qty"]}}) != key(access)
    assert key(wiring, {"headers": {"count": ["Panel Qty"]}}) == key(wiring)
    assert key(wiring, DEFAULT_PROFILE.as_dict()) == key(wiring)


def test_region_settings_use_current_keys_and_add_drawing_digest_when_distinct(tmp_path):
    cad = tmp_path / "model.dxf"
    cad.write_bytes(b"x")
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(b"x")
    cad_wiring = {"source_id": "main", "unit_id": "L1", "region_id": "W1", "role": "wiring",
                  "layout": "Model", "bounds": [0, 0, 20, 20]}
    cad_geometry = {key: value for key, value in cad_wiring.items()
                    if key not in ("physical_id", "transform", "reason")}
    assert region_settings(cad, cad_wiring, {}, "digest")[0] == fingerprint(
        ["digest", cad_geometry, {"options": None}, "cad-regional-calibration-v10"])

    pdf_wiring = {"source_id": "main", "unit_id": "P1", "region_id": "P1-R1", "role": "wiring",
                  "page": 1, "bounds": [0, 0, 140, 90]}
    pdf_geometry = {key: value for key, value in pdf_wiring.items()
                    if key not in ("physical_id", "transform", "reason")}
    settings = {"options": None, "calibration": {}, "glyph_map": {}}
    assert region_settings(pdf, pdf_wiring, {"calibration": {}, "glyph_map": {}}, "digest")[0] == fingerprint(
        ["digest", pdf_geometry, settings, "pdf-regional-calibration-v16"])

    access_page = {**pdf_wiring, "role": "access"}
    access_page_geometry = {key: value for key, value in access_page.items()
                            if key not in ("physical_id", "transform", "reason")}
    assert region_settings(pdf, access_page, {}, "digest")[0] == fingerprint(
        ["digest", access_page_geometry, {"semantic_profile": DEFAULT_PROFILE.as_dict()}, "pdf-access-table-v9"])

    access_layout = {**cad_wiring, "role": "access"}
    access_layout_geometry = {key: value for key, value in access_layout.items()
                              if key not in ("physical_id", "transform", "reason")}
    assert region_settings(cad, access_layout, {}, "digest")[0] == fingerprint(
        ["digest", access_layout_geometry, {"semantic_profile": DEFAULT_PROFILE.as_dict()}, "access-table-source-v6"])

    converted = tmp_path / "converted.pdf"
    converted.write_bytes(b"first")
    actual = _sha256(converted)
    original = "a" * 64
    config = {"calibration": {}, "glyph_map": {}}
    key, _ = region_settings(converted, pdf_wiring, config, original, drawing_digest=actual)
    assert key == fingerprint([
        original, pdf_geometry, settings, "pdf-regional-calibration-v16", {"drawing_sha256": actual}])
    assert region_settings(converted, pdf_wiring, config, original)[0] == key
    assert region_settings(converted, pdf_wiring, config, actual, drawing_digest=actual)[0] == fingerprint(
        [actual, pdf_geometry, settings, "pdf-regional-calibration-v16"])
    converted.write_bytes(b"second")
    changed = _sha256(converted)
    assert region_settings(converted, pdf_wiring, config, original, drawing_digest=changed)[0] != key


def test_converted_drawing_digest_invalidates_cache_and_preserves_source_errors(tmp_path):
    original = _native_wiring_pdf(tmp_path / "source.pdf")
    drawing = _native_wiring_pdf(tmp_path / "converted.pdf")
    region = _wiring_region()
    config = _wiring_config()
    task = {"sources": {"main": {
        "source": str(original), "drawing": str(drawing),
        "sha256": _sha256(original), "drawing_sha256": _sha256(drawing)}}}
    ledger = {"units": [{"unit_id": "P1", "signals": {}}]}
    directory = tmp_path / "run"

    first = run_regions(directory, task, ledger, [region], config)
    assert first.results["P1-R1"]["status"] == "done"
    assert first.results["P1-R1"]["reused"] is False
    assert run_regions(directory, task, ledger, [region], config).results["P1-R1"]["reused"] is True

    _native_wiring_pdf(drawing, "Q2-01(2)")
    assert "main" in source_errors(task)
    with patch("pv_topology.tools.regions.extract_region", wraps=region_extraction.extract_region) as extract:
        stale = run_regions(directory, task, ledger, [region], config)
    assert extract.call_count == 0
    assert stale.results["P1-R1"]["status"] == "failed"
    assert stale.problems[0]["type"] == "source_changed"

    task["sources"]["main"]["drawing_sha256"] = _sha256(drawing)
    assert source_errors(task) == {}
    changed = run_regions(directory, task, ledger, [region], config)
    assert changed.results["P1-R1"]["status"] == "done"
    assert changed.results["P1-R1"]["reused"] is False

    task["sources"]["main"]["sha256"] = "0" * 64
    assert "main" in source_errors(task)


def test_old_workspace_and_unversioned_prepared_cold_recompute(tmp_path):
    drawing = _native_wiring_pdf(tmp_path / "book.pdf")
    region = _wiring_region()
    config = _wiring_config()
    directory = tmp_path / "run"
    digest = _sha256(drawing)
    first = extract_region(directory, drawing, region, config, digest)
    assert first["reused"] is False
    region_dir = directory / "regions" / "P1-R1"
    record_path, prepared_path = region_dir / "extraction.json", region_dir / "prepared.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record.pop("cache_schema")
    record_path.write_text(json.dumps(record), encoding="utf-8")
    prepared = json.loads(prepared_path.read_text(encoding="utf-8"))
    prepared.pop("preprocessing")
    prepared_path.write_text(json.dumps(prepared), encoding="utf-8")

    with patch.object(region_extraction, "prepare_pdf", wraps=region_extraction.prepare_pdf) as prepare, \
            patch.object(region_extraction, "_select", wraps=region_extraction._select) as select:
        cold = extract_region(directory, drawing, region, config, digest)
    assert cold["reused"] is False
    assert select.call_count == 1
    assert prepare.call_count == 1
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["cache_schema"] == 4
    assert region_extraction._valid_content_digest(record, required=True)
    assert "preprocessing" in json.loads(prepared_path.read_text(encoding="utf-8"))


def test_valid_manifest_value_change_invalidates_region_cache(tmp_path):
    drawing = _native_wiring_pdf(tmp_path / "book.pdf")
    region = _wiring_region()
    config = _wiring_config()
    digest = _sha256(drawing)
    directory = tmp_path / "run"
    first = extract_region(directory, drawing, region, config, digest)
    assert first["reused"] is False
    record_path = directory / "regions" / "P1-R1" / "extraction.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert region_extraction._valid_content_digest(record, required=True)
    original_label = record["manifest"]["labels"][0]["label_text"]
    record["manifest"]["labels"][0]["label_text"] = "Q9-99(9)"
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with patch.object(region_extraction, "_select", wraps=region_extraction._select) as select:
        recomputed = extract_region(directory, drawing, region, config, digest)
    assert recomputed["reused"] is False
    assert select.call_count == 1
    assert recomputed["manifest"]["labels"][0]["label_text"] == original_label
    assert region_extraction._valid_content_digest(
        json.loads(record_path.read_text(encoding="utf-8")), required=True)

    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["region"].update(physical_id="old-physical", transform=[1, 0, 0, 1, 0, 0], reason="old reason")
    record["manifest"]["source"].update(physical_id="old-physical", transform=[1, 0, 0, 1, 0, 0])
    record_path.write_text(json.dumps(record), encoding="utf-8")
    with patch.object(region_extraction, "_select", side_effect=AssertionError("cache should be reused")):
        reused = extract_region(directory, drawing, region, config, digest)
    assert reused["reused"] is True
    assert "physical_id" not in reused["region"]
    assert "transform" not in reused["manifest"]["source"]

    record = json.loads(record_path.read_text(encoding="utf-8"))
    record.pop("glyph_review", None)
    record_path.write_text(json.dumps(record), encoding="utf-8")
    with patch.object(region_extraction, "_select", side_effect=AssertionError("cache should be reused")):
        restored = extract_region(directory, drawing, region, config, digest)
    assert restored["reused"] is True
    assert "glyph_review" in restored


def test_valid_access_table_value_change_invalidates_region_cache(tmp_path):
    drawing = _access_pdf(tmp_path / "book.pdf")
    reference = {"source_id": "main", "unit_id": "P1", "page": 1,
                 "coordinate_frame": "pdf_display_pt", "bbox": [10, 10, 100, 60]}
    region = _explicit_access_region(reference)
    directory = tmp_path / "run"
    first = extract_region(directory, drawing, region, {}, "digest")
    assert first["table"]["rows"][0]["count"] == 16
    record_path = directory / "regions" / "P1-R1" / "extraction.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert region_extraction._valid_content_digest(record, required=True)
    record["table"]["rows"][0]["count"] = 999
    record_path.write_text(json.dumps(record), encoding="utf-8")

    with patch.object(region_extraction, "read_region_access",
                      wraps=region_extraction.read_region_access) as read:
        recomputed = extract_region(directory, drawing, region, {}, "digest")
    assert recomputed["reused"] is False
    assert read.call_count == 1
    assert recomputed["table"]["rows"][0]["count"] == 16
    assert region_extraction._valid_content_digest(
        json.loads(record_path.read_text(encoding="utf-8")), required=True)


def test_valid_json_but_structurally_corrupt_wiring_records_recompute(tmp_path):
    drawing = _native_wiring_pdf(tmp_path / "book.pdf")
    region = _wiring_region()
    config = _wiring_config()
    directory = tmp_path / "run"
    selected = {"status": "done", "parameters": deepcopy(config["parameters"]["view"]),
                "manifest": _minimal_manifest("P1-R1"), "glyph_review": None}
    with patch.object(region_extraction, "_select", return_value=selected):
        assert extract_region(directory, drawing, region, config, "digest")["reused"] is False
    record_path = directory / "regions" / "P1-R1" / "extraction.json"
    base = json.loads(record_path.read_text(encoding="utf-8"))
    mutations = (
        lambda record: record.pop("manifest"),
        lambda record: record.__setitem__("parameters", []),
        lambda record: record["region"].__setitem__("region_id", "other"),
        lambda record: record["manifest"].pop("inventory"),
        lambda record: record["manifest"].__setitem__("routes", {}),
        lambda record: record["manifest"]["inventory"].__setitem__("modules", [{}]),
        lambda record: record["manifest"]["inventory"].__setitem__("modules", "bad"),
        lambda record: record["manifest"].__setitem__("labels", [{"string_id": ""}]),
    )
    for mutate in mutations:
        corrupt = deepcopy(base)
        mutate(corrupt)
        record_path.write_text(json.dumps(corrupt), encoding="utf-8")
        with patch.object(region_extraction, "_select", return_value=deepcopy(selected)) as select:
            result = extract_region(directory, drawing, region, config, "digest")
        assert result["reused"] is False
        assert select.call_count == 1


def test_valid_json_but_structurally_corrupt_access_records_recompute(tmp_path):
    drawing = _access_pdf(tmp_path / "book.pdf")
    reference = {"source_id": "main", "unit_id": "P1", "page": 1,
                 "coordinate_frame": "pdf_display_pt", "bbox": [10, 10, 100, 60]}
    region = _explicit_access_region(reference)
    directory = tmp_path / "run"
    first = extract_region(directory, drawing, region, {}, "digest")
    assert first["reused"] is False
    clean_table = deepcopy(first["table"])
    record_path = directory / "regions" / "P1-R1" / "extraction.json"
    base = json.loads(record_path.read_text(encoding="utf-8"))
    mutations = (
        lambda record: record.pop("table"),
        lambda record: record["table"].pop("rows"),
        lambda record: record["table"].pop("inverters"),
        lambda record: record["table"].__setitem__("mppt_inventory", "bad"),
        lambda record: record["table"].__setitem__("unresolved", [1]),
        lambda record: record["table"].__setitem__("region_id", "other"),
        lambda record: record["table"].__setitem__("kind", "bad"),
        lambda record: record["table"]["rows"][0].pop("row_id"),
        lambda record: record["table"]["rows"][0].pop("group_id"),
        lambda record: record["table"]["rows"][0].__setitem__("region_id", "other"),
    )
    for mutate in mutations:
        corrupt = deepcopy(base)
        mutate(corrupt)
        record_path.write_text(json.dumps(corrupt), encoding="utf-8")
        with patch.object(region_extraction, "read_region_access",
                          return_value=deepcopy(clean_table)) as read:
            result = extract_region(directory, drawing, region, {}, "digest")
        assert result["reused"] is False
        assert read.call_count == 1


def test_missing_or_corrupt_prepared_artifacts_regenerate(tmp_path):
    drawing = _native_wiring_pdf(tmp_path / "book.pdf")
    region = _wiring_region()
    config = _wiring_config()
    digest = _sha256(drawing)
    directory = tmp_path / "run"
    assert extract_region(directory, drawing, region, config, digest)["reused"] is False
    region_dir = directory / "regions" / "P1-R1"
    prepared_path, atlas_path = region_dir / "prepared.json", region_dir / "glyph-atlas.png"

    def tamper_digest():
        prepared = json.loads(prepared_path.read_text(encoding="utf-8"))
        prepared["preprocessing"]["digest"] = "0" * 64
        prepared_path.write_text(json.dumps(prepared), encoding="utf-8")

    corruptions = (
        prepared_path.unlink,
        lambda: prepared_path.write_text("{broken", encoding="utf-8"),
        tamper_digest,
        atlas_path.unlink,
        lambda: atlas_path.write_bytes(b"not-a-png"),
    )
    for corrupt in corruptions:
        corrupt()
        with patch.object(region_extraction, "prepare_pdf", wraps=region_extraction.prepare_pdf) as prepare:
            result = extract_region(directory, drawing, region, config, digest)
        assert result["reused"] is False
        assert prepare.call_count == 1
        prepared = json.loads(prepared_path.read_text(encoding="utf-8"))
        assert region_extraction._prepared_metadata_valid(
            prepared, "P1-R1", prepared["preprocessing"]["input"])
        assert atlas_path.is_file() and atlas_path.stat().st_size > 0


def test_corrupt_trial_is_excluded_while_valid_trial_preprocessing_is_reused(tmp_path):
    drawing = _native_wiring_pdf(tmp_path / "book.pdf")
    region = _wiring_region(parameters=None)
    config = {"mode": "pdf", "calibration": {}, "glyph_map": {}}
    digest = _sha256(drawing)
    choices = []
    for distance in (11, 12):
        options = _native_options(distance)
        options["outline_count"] = 2
        choices.append(options)

    def make_trial(name):
        trial_dir = tmp_path / name
        with patch.object(region_extraction.calibration, "candidates", return_value=deepcopy(choices)):
            first = extract_region(trial_dir, drawing, region, config, digest)
        assert first["reused"] is False
        return trial_dir

    valid_trial = make_trial("valid-trial")
    reused_out = tmp_path / "reused-out"
    with patch.object(region_extraction.calibration, "candidates", return_value=deepcopy(choices)), \
            patch.object(region_extraction, "prepare_pdf", wraps=region_extraction.prepare_pdf) as prepare:
        reused = extract_region(reused_out, drawing, region, {**config, "glyph_map": {"renamed": "kept"}},
                                digest, cache_roots=(valid_trial,))
    assert reused["reused"] is False
    assert prepare.call_count == 0

    trial_region = valid_trial / "regions" / "P1-R1"
    (trial_region / "extraction.json").write_text(json.dumps({"status": "done"}), encoding="utf-8")
    corrupt_out = tmp_path / "corrupt-out"
    with patch.object(region_extraction.calibration, "candidates", return_value=deepcopy(choices)), \
            patch.object(region_extraction, "prepare_pdf", wraps=region_extraction.prepare_pdf) as prepare:
        corrupt = extract_region(corrupt_out, drawing, region, {**config, "glyph_map": {"renamed": "kept"}},
                                 digest, cache_roots=(valid_trial,))
    assert corrupt["reused"] is False
    assert prepare.call_count == len(choices)

    bad_prepared_trial = make_trial("bad-prepared-trial")
    (bad_prepared_trial / "regions" / "P1-R1" / "prepared.json").write_text("{broken", encoding="utf-8")
    bad_out = tmp_path / "bad-out"
    with patch.object(region_extraction.calibration, "candidates", return_value=deepcopy(choices)), \
            patch.object(region_extraction, "prepare_pdf", wraps=region_extraction.prepare_pdf) as prepare:
        bad = extract_region(bad_out, drawing, region, {**config, "glyph_map": {"renamed": "kept"}},
                             digest, cache_roots=(bad_prepared_trial,))
    assert bad["reused"] is False
    assert prepare.call_count == len(choices)

    missing_prepared_trial = make_trial("missing-prepared-trial")
    (missing_prepared_trial / "regions" / "P1-R1" / "prepared.json").unlink()
    missing_out = tmp_path / "missing-out"
    with patch.object(region_extraction.calibration, "candidates", return_value=deepcopy(choices)), \
            patch.object(region_extraction, "prepare_pdf", wraps=region_extraction.prepare_pdf) as prepare:
        missing = extract_region(missing_out, drawing, region, {**config, "glyph_map": {"renamed": "kept"}},
                                 digest, cache_roots=(missing_prepared_trial,))
    assert missing["reused"] is False
    assert prepare.call_count == len(choices)


def test_glyph_changes_reuse_all_candidate_preprocessing_without_skipping_selection(tmp_path):
    drawing = _glyph_pdf(tmp_path / "glyphs.pdf")
    region = _wiring_region(parameters=None)
    config = {"mode": "pdf", "calibration": {}, "glyph_map": {}}
    digest = _sha256(drawing)
    directory = tmp_path / "run"
    choices = []
    for margin in (2.0, 2.5, 3.0, 3.5):
        options = _glyph_options(margin)
        options["outline_count"] = 2
        choices.append(options)

    with patch.object(region_extraction.calibration, "candidates", return_value=deepcopy(choices)), \
            patch.object(region_extraction, "prepare_pdf", wraps=region_extraction.prepare_pdf) as prepare, \
            patch.object(region_extraction, "resolve_glyph_map",
                         wraps=region_extraction.resolve_glyph_map) as resolve, \
            patch.object(region_extraction, "build_pdf_manifest",
                         wraps=region_extraction.build_pdf_manifest) as build:
        first = extract_region(directory, drawing, region, config, digest)
        assert first["status"] == "done" and first["reused"] is False
        assert first["glyph_review"]["unread_glyphs"] == 2
        assert prepare.call_count == 4
        assert resolve.call_count == 4 and build.call_count == 4
        region_dir = directory / "regions" / "P1-R1"
        assert len(list(region_dir.glob("prepared-cache-*.json"))) == 3
        atlas_id = first["glyph_review"]["atlas_id"]

        glyph_config = {**config, "glyph_chars": {"P1-R1": {"atlas_id": atlas_id, "chars": "K7"}}}
        second = extract_region(directory, drawing, region, glyph_config, digest)
        assert second["status"] == "done" and second["reused"] is False
        assert second["glyph_review"] is None
        assert prepare.call_count == 4
        assert resolve.call_count == 8 and build.call_count == 8
        assert any(label.get("label_text") == "K7" for label in second["manifest"]["labels"])
        calibration = json.loads((region_dir / "calibration.json").read_text(encoding="utf-8"))
        assert len(calibration["trials"]) == 4
        assert all("error" not in trial for trial in calibration["trials"])

        changed_choices = deepcopy(choices)
        changed_choices[3]["label"]["match_margin_pt"] = 4.0
        third_config = {**glyph_config, "glyph_map": {"renamed": "kept"}}
        with patch.object(region_extraction.calibration, "candidates", return_value=changed_choices):
            third = extract_region(directory, drawing, region, third_config, digest)
        assert third["reused"] is False
        assert prepare.call_count == 5
        assert resolve.call_count == 12 and build.call_count == 12

        with pytest.raises(ValueError, match="non-whitespace"):
            extract_region(directory, drawing, region, {**glyph_config, "glyph_chars": {
                "P1-R1": {"atlas_id": atlas_id, "chars": "K 7"}}}, digest)
        with pytest.raises(ValueError, match="does not match current atlas"):
            extract_region(directory, drawing, region, {**glyph_config, "glyph_chars": {
                "P1-R1": {"atlas_id": "0" * 16, "chars": "K7"}}}, digest)


def test_use_cache_false_skips_candidate_and_workspace_reuse(tmp_path):
    drawing = _glyph_pdf(tmp_path / "glyphs.pdf")
    region = _wiring_region(parameters=None)
    config = {"mode": "pdf", "calibration": {}, "glyph_map": {}}
    digest = _sha256(drawing)
    choices = []
    for margin in (2.0, 2.5):
        options = _glyph_options(margin)
        options["outline_count"] = 2
        choices.append(options)
    trial_dir = tmp_path / "trial"
    with patch.object(region_extraction.calibration, "candidates", return_value=deepcopy(choices)), \
            patch.object(region_extraction, "prepare_pdf", wraps=region_extraction.prepare_pdf) as prepare:
        assert extract_region(trial_dir, drawing, region, config, digest)["reused"] is False
        assert prepare.call_count == 2

    fresh_dir = tmp_path / "fresh"
    with patch.object(region_extraction.calibration, "candidates", return_value=deepcopy(choices)), \
            patch.object(region_extraction, "prepare_pdf", wraps=region_extraction.prepare_pdf) as prepare, \
            patch.object(region_extraction, "_reuse_prepared", wraps=region_extraction._reuse_prepared) as reuse:
        fresh = extract_region(fresh_dir, drawing, region, config, digest,
                               cache_roots=(trial_dir,), use_cache=False)
    assert fresh["reused"] is False
    assert prepare.call_count == 2
    assert reuse.call_count == 0
    assert not list(fresh_dir.rglob("prepared-cache-*.json"))


def test_trial_validation_does_not_depend_on_rebuildable_candidate_caches(tmp_path):
    drawing = _glyph_pdf(tmp_path / "glyphs.pdf")
    region = _wiring_region(parameters=None)
    config = {"mode": "pdf", "calibration": {}, "glyph_map": {}}
    digest = _sha256(drawing)
    measured = measured_region(region, drawing, config, {"P1": {}})
    choices = []
    for margin in (2.0, 2.5):
        options = _glyph_options(margin)
        options["outline_count"] = 2
        choices.append(options)
    trial_id = "a" * 32
    task_root = tmp_path / "task"
    trial_root = task_root / "trials" / trial_id
    region_dir = trial_root / "regions" / "P1-R1"
    with patch.object(region_extraction.calibration, "candidates", return_value=deepcopy(choices)):
        assert extract_region(trial_root, drawing, measured, config, digest)["reused"] is False
    assert list(region_dir.glob("prepared-cache-*.json"))

    record_path = region_dir / "extraction.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record.pop("glyph_review")
    record_path.write_text(json.dumps(record), encoding="utf-8")
    (trial_root / "digests.json").write_text(
        json.dumps({"P1-R1": _sha256(record_path)}), encoding="utf-8")
    for cache in region_dir.glob("prepared-cache-*.json"):
        cache.unlink()

    task = {"sources": {"main": {
        "source": str(drawing), "drawing": str(drawing),
        "sha256": digest, "drawing_sha256": digest}}}
    plan = SimpleNamespace(
        regions=[region], ledger={"units": [{"unit_id": "P1", "signals": {}}]},
        config=config, task=task)
    observations = selected_observations(task_root, plan, {"P1-R1": trial_id})
    assert observations.results["P1-R1"]["status"] == "done"
    assert observations.results["P1-R1"]["glyph_review"]["unread_glyphs"] == 2


def test_converted_drawing_selected_observations_validates_trial_key(tmp_path):
    source = _native_wiring_pdf(tmp_path / "source.pdf", "Q1-01(2)")
    drawing = _native_wiring_pdf(tmp_path / "converted.pdf", "Q1-02(2)")
    source_sha, drawing_sha = _sha256(source), _sha256(drawing)
    assert source_sha != drawing_sha
    store = tools.TaskStore(tmp_path / "runs")
    task_id = tools.discover(store, source)["task_id"]
    tools.view_unit(store, task_id, "P1")
    tools.classify_units(store, task_id, {"P1": {
        "decision": "extract", "roles": ["wiring"], "parameters": "view", "reason": "wiring"}})
    task = store.read_task(task_id)
    task["drawing"] = str(drawing)
    task["drawing_sha256"] = drawing_sha
    task["sources"]["main"]["drawing"] = str(drawing)
    task["sources"]["main"]["drawing_sha256"] = drawing_sha
    store.write_artifact(task_id, "task", task)
    config = _wiring_config()

    trial = tools.trial_regions(store, task_id, ["P1-R1"], config)
    assert trial["problems"] == []
    plan = tools.prepare_plan(store, task_id, config)
    observations = selected_observations(
        store.task_directory(task_id), plan, {"P1-R1": trial["trial_id"]})
    assert observations.results["P1-R1"]["status"] == "done"
    assert observations.manifests[0]["labels"][0]["label_text"] == "Q1-02(2)"


def test_converted_drawing_trial_key_and_commit_candidate_compatibility(tmp_path):
    source = _native_wiring_pdf(tmp_path / "source.pdf", "Q1-01(2)")
    drawing = _native_wiring_pdf(tmp_path / "converted.pdf", "Q1-02(2)")
    store = tools.TaskStore(tmp_path / "runs")
    task_id = tools.discover(store, source)["task_id"]
    tools.view_unit(store, task_id, "P1")
    tools.classify_units(store, task_id, {"P1": {
        "decision": "extract", "roles": ["wiring"], "parameters": "view", "reason": "wiring"}})
    task = store.read_task(task_id)
    drawing_sha = _sha256(drawing)
    task["drawing"] = str(drawing)
    task["drawing_sha256"] = drawing_sha
    task["sources"]["main"]["drawing"] = str(drawing)
    task["sources"]["main"]["drawing_sha256"] = drawing_sha
    store.write_artifact(task_id, "task", task)
    config = _wiring_config()

    trial = tools.trial_regions(store, task_id, ["P1-R1"], config)
    assert trial["problems"] == []
    trial_id = trial["trial_id"]
    record = store.read_json(
        store.task_directory(task_id) / "trials" / trial_id / "regions" / "P1-R1" / "extraction.json")
    plan = tools.prepare_plan(store, task_id, config)
    signals = {unit["unit_id"]: unit["signals"] for unit in plan.ledger["units"]}
    measured = measured_region(plan.regions[0], drawing, plan.config, signals)
    expected = region_settings(drawing, measured, plan.config, _sha256(source), drawing_digest=drawing_sha)[0]
    assert record["key"] == expected
    assert record["key"] == region_settings(drawing, measured, plan.config, _sha256(source))[0]
    assert record["manifest"]["labels"][0]["label_text"] == "Q1-02(2)"

    candidate_id = tools.merge_regions(store, task_id, {"P1-R1": trial_id}, config)["candidate_id"]
    tools.match_candidate(store, task_id, candidate_id)
    tools.compile_candidate(store, task_id, candidate_id)
    tools.validate_candidate(store, task_id, candidate_id)
    committed = tools.commit_candidate(store, task_id, candidate_id)
    assert committed["status"] != "failed"


def test_explicit_access_rows_view_validation_is_not_bypassed_by_cache(tmp_path):
    drawing = _access_pdf(tmp_path / "book.pdf")
    view_ref = {"source_id": "main", "unit_id": "P1", "page": 1,
                "coordinate_frame": "pdf_display_pt", "bbox": [10, 10, 100, 60]}
    region = _explicit_access_region(view_ref)
    task = {"sources": {"main": {
        "source": str(drawing), "drawing": str(drawing),
        "sha256": _sha256(drawing), "drawing_sha256": _sha256(drawing)}}}
    ledger = {
        "units": [{"unit_id": "P1", "source_ref": {"source_id": "main", "page": 1}, "signals": {}}],
        "views": [{"unit_id": "P1", "source_ref": deepcopy(view_ref), "full": True, "overlay": False}],
        "regions": [{"region_id": "P1-R1", "unit_id": "P1"}],
    }
    directory = tmp_path / "run"
    first = run_regions(directory, task, ledger, [region], {})
    assert first.results["P1-R1"]["status"] == "done"
    assert first.results["P1-R1"]["reused"] is False

    with patch("pv_topology.tools.regions.extract_region", wraps=region_extraction.extract_region) as extract, \
            patch.object(region_extraction, "read_region_access",
                         wraps=region_extraction.read_region_access) as read:
        cached = run_regions(directory, task, ledger, [region], {})
    assert cached.results["P1-R1"]["reused"] is True
    assert extract.call_count == 1 and read.call_count == 0

    bad_overlay = deepcopy(ledger)
    bad_overlay["views"][0]["overlay"] = True
    bad_missing = deepcopy(ledger)
    bad_missing["views"] = []
    bad_bbox = deepcopy(ledger)
    bad_bbox["views"][0]["source_ref"]["bbox"] = [0, 0, 20, 20]
    bad_unit = deepcopy(ledger)
    bad_unit["units"] = []
    bad_row_region = deepcopy(region)
    bad_row_region["access"]["rows"][0]["source_ref"]["bbox"] = [20, 20, 80, 50]
    for bad_ledger, bad_region in (
        (bad_overlay, region), (bad_missing, region), (bad_bbox, region), (bad_unit, region),
        (ledger, bad_row_region),
    ):
        with patch("pv_topology.tools.regions.extract_region",
                   wraps=region_extraction.extract_region) as extract:
            with pytest.raises(ValueError, match="non-overlay view_unit result"):
                run_regions(directory, task, bad_ledger, [bad_region], {})
        assert extract.call_count == 0


def test_source_caches_invalidate_on_same_size_and_mtime_replacement(tmp_path):
    first_pdf = tmp_path / "first.pdf"
    second_pdf = tmp_path / "second.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=100, height=60)
        page.insert_text((10, 20), "AAAA", fontsize=8)
        first_bytes = document.tobytes(deflate=False)
    assert b"<41414141>" in first_bytes
    second_bytes = first_bytes.replace(b"<41414141>", b"<42424242>")
    assert len(first_bytes) == len(second_bytes)
    first_pdf.write_bytes(first_bytes)
    second_pdf.write_bytes(second_bytes)
    assert first_pdf.stat().st_size == second_pdf.stat().st_size
    original = first_pdf.stat()
    os.utime(second_pdf, ns=(original.st_atime_ns, original.st_mtime_ns))
    before_sha = sources.source_info(first_pdf)["sha256"]
    before_page = sources.load_pdf_page(first_pdf, 1, detailed=True)
    assert any(word["text"] == "AAAA" for word in before_page["words"])
    os.replace(second_pdf, first_pdf)
    replaced = first_pdf.stat()
    assert (replaced.st_size, replaced.st_mtime_ns) == (original.st_size, original.st_mtime_ns)
    assert sources.source_info(first_pdf)["sha256"] != before_sha
    after_page = sources.load_pdf_page(first_pdf, 1, detailed=True)
    assert any(word["text"] == "BBBB" for word in after_page["words"])
    assert not any(word["text"] == "AAAA" for word in after_page["words"])

    first_dxf, second_dxf = tmp_path / "first.dxf", tmp_path / "second.dxf"
    for path, layer in ((first_dxf, "LAYERA"), (second_dxf, "LAYERB")):
        document = ezdxf.new()
        document.layers.new(layer)
        document.modelspace().add_line((0, 0), (10, 0), dxfattribs={"layer": layer})
        document.saveas(path)
    assert first_dxf.stat().st_size == second_dxf.stat().st_size
    original = first_dxf.stat()
    os.utime(second_dxf, ns=(original.st_atime_ns, original.st_mtime_ns))
    before_doc, _ = sources.load_dxf_document(first_dxf)
    assert "LAYERA" in {layer.dxf.name for layer in before_doc.layers}
    os.replace(second_dxf, first_dxf)
    after_doc, _ = sources.load_dxf_document(first_dxf)
    assert "LAYERB" in {layer.dxf.name for layer in after_doc.layers}
    assert "LAYERA" not in {layer.dxf.name for layer in after_doc.layers}


def test_unlabelled_cad_path_keeps_same_evidence_after_region_cache_round_trip():
    from pv_topology.topology.merge import assign_string_uids

    route = {"string_id": "W97", "source_line_handle": "97", "ordered_module_ids": ["a", "b"],
             "source_polyline_xy": [[0, 0], [10, 0]]}
    manifest = {"inventory": {"modules": []}, "labels": [], "routes": [route],
                "unresolved": [{"reason": "missing_label", "string_id": "W97", "candidate_paths": [route]}]}
    region = dict(source_id="main", unit_id="L1", layout="Model", region_id="L1-R1", bounds=[0, 0, 10, 10])
    region_extraction.locate_objects(manifest, region)
    cached = json.loads(json.dumps(manifest))
    assign_string_uids([manifest])
    assign_string_uids([cached])
    assert manifest == cached
    path, = manifest["unresolved"][0]["candidate_paths"]
    assert path["route_id"] == route["route_id"] and path["source_ref"]["entity_handles"] == ["97"]


@pytest.mark.parametrize("changed", ["source", "drawing"])
def test_acceptance_rechecks_content_when_file_metadata_is_unchanged(tmp_path, changed):
    paths = {key: tmp_path / f"{key}.pdf" for key in ("source", "drawing")}
    for path in paths.values():
        path.write_bytes(b"one")
    info = {**paths, "sha256": _sha256(paths["source"]), "drawing_sha256": _sha256(paths["drawing"])}
    task = {"sources": {"main": info}}
    with patch.object(sources, "_file_identity", return_value=(1, 2, 3, 4, 5)):
        sources.source_info(paths[changed])
        assert not source_errors(task)
        paths[changed].write_bytes(b"two")
        assert "main" in source_errors(task)
