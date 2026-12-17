"""Behavioral regressions for artifact-dependency incremental recompute."""

import json
from pathlib import Path
from unittest.mock import patch

import pymupdf
import pytest

from pv_topology import tools
import pv_topology.extract.region_extraction as region_extraction
import pv_topology.tools.station as station
import pv_topology.tools.validation as validation
from test_minimal_pipeline import wiring_config, wiring_pdf


WIRING = {"decision": "extract", "roles": ["wiring"], "reason": "synthetic visible string"}


def _prepare_task(root: Path, *, fixture=wiring_pdf, reason=WIRING["reason"]):
    fixture(root / "array.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "array.pdf")["task_id"]
    _, meta = tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {**WIRING, "reason": reason}})
    return store, task, meta["source_ref"]


def _station_artifacts(store, task):
    artifacts = {
        role: store.read_artifact(task, role)
        for role in ("manifest", "topology", "issues", "labels", "corrections", "result")
    }
    for record in artifacts["result"].get("region_results", {}).values():
        if isinstance(record, dict):
            record["reused"] = False
    return artifacts


def _assert_full_recompute_matches(store, task, config, expected, *, trial_calls):
    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial, \
            patch.object(station, "merge_manifests", wraps=station.merge_manifests) as merge_manifests, \
            patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest, \
            patch.object(validation, "collect_issues", wraps=validation.collect_issues) as collect_issues:
        tools.extract(store, task, config, use_cache=False)
    assert trial.call_count == trial_calls
    assert merge_manifests.call_count == 1
    assert compile_manifest.call_count == 1
    assert collect_issues.call_count == 1
    assert _station_artifacts(store, task) == expected


def _electrical_correction(route_id, reference):
    return {
        "type": "electrical",
        "region_id": "P1-R1",
        "route_id": route_id,
        "inverter_id": "INV-A",
        "mppt": "MPPT1",
        "terminal": "PV1",
        "basis": "synthetic device labels",
        "status": "confirmed",
        "source_ref": reference,
    }


def _twelve_module_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=360, height=100)
        for index in range(12):
            left = 10 + index * 26
            page.draw_rect((left, 40, left + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((5, 45), (60, 45), color=(0, .5, 0), width=.65)
        page.insert_text((20, 38), "Q1-01(2)", fontsize=8)
        document.save(path)


def _unassigned_issue(store, task):
    issues = store.read_artifact(task, "issues")["issues"]
    matches = [item for item in issues if item["type"] == "unassigned_module"]
    assert len(matches) == 1, matches
    return matches[0]


def _two_region_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=180)
        for offset, string_id in ((0, "Q1-01"), (90, "Q1-02")):
            for left in (32, 60):
                page.draw_rect((left, 40 + offset, left + 20, 50 + offset),
                               color=(.4, .4, .4), width=.4)
            page.draw_line((25, 45 + offset), (84, 45 + offset), color=(0, .5, 0), width=.65)
            page.insert_text((34, 41 + offset), f"{string_id}(2)", fontsize=8)
        document.save(path)


def _two_region_options(min_span=15):
    return {
        "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
        "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                  "width_range": [.62, .67], "min_span": min_span, "join_tolerance": .05},
        "label": {"style": "native_text", "id_pattern": r"(Q1-\d+)\((\d+)\)",
                  "match_distance_pt": 12, "match_margin_pt": 2},
    }


def _two_region_config(north_min_span=15):
    return {
        "mode": "pdf",
        "parameters": {
            "north_p": _two_region_options(north_min_span),
            "south_p": _two_region_options(),
        },
    }


def _two_region_booklet(root: Path):
    _two_region_pdf(root / "two-regions.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "two-regions.pdf")["task_id"]
    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {
        "decision": "extract",
        "roles": ["wiring"],
        "reason": "two synthetic arrays",
        "regions": [
            {"region_id": "north", "role": "wiring", "bounds": [0, 0, 140, 90],
             "parameters": "north_p"},
            {"region_id": "south", "role": "wiring", "bounds": [0, 90, 140, 180],
             "parameters": "south_p"},
        ],
    }})
    return store, task


def _access_booklet(root: Path):
    wiring_pdf(root / "array.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "array.pdf")["task_id"]
    _, meta = tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {
        "decision": "extract",
        "roles": ["wiring", "access"],
        "reason": "synthetic wiring and access table",
    }})
    reference = meta["source_ref"]
    config = wiring_config()
    config["calibration"] = {"access_tables": [{
        "page": 1,
        "source_ref": reference,
        "rows": [{
            "string_id": "Q1-01",
            "group_id": "Q1",
            "mppt": "MPPT1",
            "terminal": "PV1",
            "count": 2,
        }],
    }]}
    tools.extract(store, task, config)
    return store, task, reference


def _compiled_topology_cache_node(task_dir: Path) -> Path:
    artifacts = task_dir / ".artifacts"
    assert artifacts.is_dir(), f"missing artifact cache directory: {artifacts}"
    candidates = []
    for path in sorted(artifacts.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        result = payload.get("result") if isinstance(payload, dict) else None
        if isinstance(result, dict) and {"summary", "strings", "electrical_topology"} <= set(result):
            candidates.append(path)
    assert len(candidates) == 1, (
        f"expected one compiled-topology cache node under {artifacts}, found {candidates}")
    return candidates[0]


def test_electrical_correction_skips_region_measurement_and_matches_full_recompute(tmp_path):
    store, task, reference = _prepare_task(tmp_path)
    tools.extract(store, task, wiring_config())
    route_id = tools.read_artifact(store, task, "topology")["strings"][0]["route_id"]
    correction = _electrical_correction(route_id, reference)

    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial, \
            patch.object(station, "merge_manifests", wraps=station.merge_manifests) as merge_manifests, \
            patch.object(station, "apply_electrical", wraps=station.apply_electrical) as apply_electrical, \
            patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest, \
            patch.object(validation, "collect_issues", wraps=validation.collect_issues) as collect_issues:
        result = tools.extract(store, task, {"corrections": [correction]})

    assert trial.call_count == 0
    assert merge_manifests.call_count == 0
    assert apply_electrical.call_count == 1
    assert compile_manifest.call_count == 1
    assert collect_issues.call_count == 1
    assert result["status"] == "completed"
    assert result["region_results"]["P1-R1"]["reused"] is True
    connection = tools.read_artifact(store, task, "topology")[
        "electrical_topology"]["string_connections"][0]
    assert (connection["inverter_id"], connection["mppt"], connection["terminal"]) == (
        "INV-A", "MPPT1", "PV1")
    assert (connection["inverter_status"], connection["mppt_status"], connection["terminal_status"]) == (
        "confirmed", "confirmed", "confirmed")

    expected = _station_artifacts(store, task)
    _assert_full_recompute_matches(
        store, task, {"corrections": [correction]}, expected, trial_calls=1)


def test_unresolved_only_decision_skips_region_measurement_and_matches_full_recompute(tmp_path):
    store, task, reference = _prepare_task(tmp_path)
    tools.extract(store, task, wiring_config())
    initial_topology = tools.read_artifact(store, task, "topology")
    stable_fields = ("source", "summary", "modules", "labels", "strings", "electrical_topology")
    before = {field: initial_topology[field] for field in stable_fields}
    issues = tools.read_artifact(store, task, "issues")["issues"]
    assert issues
    decisions = [{
        "type": "unresolved",
        "issue_id": issue["issue_id"],
        "reason": "checked original synthetic drawing",
        "checked_refs": [reference],
    } for issue in issues]

    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial, \
            patch.object(station, "merge_manifests", wraps=station.merge_manifests) as merge_manifests, \
            patch.object(station, "apply_electrical", wraps=station.apply_electrical) as apply_electrical, \
            patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest, \
            patch.object(validation, "collect_issues", wraps=validation.collect_issues) as collect_issues:
        result = tools.extract(store, task, {"corrections": decisions})

    assert trial.call_count == 0
    assert merge_manifests.call_count == 0
    assert apply_electrical.call_count == 0
    assert compile_manifest.call_count == 0
    assert collect_issues.call_count == 0
    assert result["status"] == "completed_with_unresolved"
    assert result["region_results"]["P1-R1"]["reused"] is True
    issues_doc = tools.read_artifact(store, task, "issues")
    assert (issues_doc["open"], issues_doc["unresolved"]) == (0, len(decisions))
    assert all(issue["status"] == "unresolved" for issue in issues_doc["issues"])
    topology = tools.read_artifact(store, task, "topology")
    assert {field: topology[field] for field in stable_fields} == before
    assert topology["unresolved"] == issues_doc["issues"]

    expected = _station_artifacts(store, task)
    _assert_full_recompute_matches(
        store, task, {"corrections": decisions}, expected, trial_calls=1)


def test_same_input_rerun_skips_region_measurement_and_keeps_artifacts_stable(tmp_path):
    store, task, _ = _prepare_task(tmp_path)
    tools.extract(store, task, wiring_config())
    initial = _station_artifacts(store, task)

    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial, \
            patch.object(station, "merge_manifests", wraps=station.merge_manifests) as merge_manifests, \
            patch.object(station, "apply_electrical", wraps=station.apply_electrical) as apply_electrical, \
            patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest, \
            patch.object(validation, "collect_issues", wraps=validation.collect_issues) as collect_issues:
        second = tools.extract(store, task, wiring_config())
        second_artifacts = _station_artifacts(store, task)
        third = tools.extract(store, task)
        third_artifacts = _station_artifacts(store, task)

    assert trial.call_count == 0
    assert merge_manifests.call_count == 0
    assert apply_electrical.call_count == 0
    assert compile_manifest.call_count == 0
    assert collect_issues.call_count == 0
    assert second["region_results"]["P1-R1"]["reused"] is True
    assert third["region_results"]["P1-R1"]["reused"] is True
    assert second_artifacts == initial
    assert third_artifacts == initial
    _assert_full_recompute_matches(store, task, wiring_config(), initial, trial_calls=1)


def test_changed_region_parameters_recompute_only_affected_region_and_match_full_recompute(tmp_path):
    store, task = _two_region_booklet(tmp_path)
    tools.extract(store, task, _two_region_config())
    changed = _two_region_config(north_min_span=80)

    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial, \
            patch.object(station, "merge_manifests", wraps=station.merge_manifests) as merge_manifests, \
            patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest, \
            patch.object(validation, "collect_issues", wraps=validation.collect_issues) as collect_issues:
        result = tools.extract(store, task, changed)

    assert trial.call_count == 1
    assert merge_manifests.call_count == 1
    assert compile_manifest.call_count == 1
    assert collect_issues.call_count == 1
    assert result["region_results"]["north"]["reused"] is False
    assert result["region_results"]["south"]["reused"] is True
    assert result["region_results"]["north"]["routes"] == 0
    assert result["region_results"]["south"]["routes"] == 1

    expected = _station_artifacts(store, task)
    _assert_full_recompute_matches(store, task, changed, expected, trial_calls=2)


@pytest.mark.parametrize(
    ("case", "access_reused", "read_calls"),
    [("row_correction", True, 0), ("table_change", False, 1)],
)
def test_access_row_or_table_change_skips_wiring_merge_and_matches_full_recompute(
        tmp_path, case, access_reused, read_calls):
    store, task, reference = _access_booklet(tmp_path)
    if case == "row_correction":
        row = tools.read_artifact(store, task, "manifest")["access_rows"][0]
        changed = {"corrections": [{
            "type": "access_row",
            "region_id": row["region_id"],
            "row_id": row["row_id"],
            "mppt": "MPPT9",
            "terminal": "PV9",
            "basis": "synthetic access row change",
            "status": "confirmed",
        }]}
    else:
        changed = {"calibration": {"access_tables": [{
            "page": 1,
            "source_ref": reference,
            "rows": [{
                "string_id": "Q1-01",
                "group_id": "Q1",
                "mppt": "MPPT9",
                "terminal": "PV9",
                "count": 2,
            }],
        }]}}

    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial, \
            patch.object(region_extraction, "read_region_access",
                         wraps=region_extraction.read_region_access) as read_access, \
            patch.object(station, "merge_manifests", wraps=station.merge_manifests) as merge_manifests, \
            patch.object(station, "correct_rows", wraps=station.correct_rows) as correct_rows, \
            patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest, \
            patch.object(validation, "collect_issues", wraps=validation.collect_issues) as collect_issues:
        result = tools.extract(store, task, changed)

    assert trial.call_count == 0
    assert read_access.call_count == read_calls
    assert merge_manifests.call_count == 0
    if case == "row_correction":
        assert correct_rows.call_count == 1
    assert compile_manifest.call_count == 1
    assert collect_issues.call_count == 1
    assert result["region_results"]["P1-R1"]["reused"] is True
    assert result["region_results"]["P1-R2"]["reused"] is access_reused
    connection = tools.read_artifact(store, task, "topology")[
        "electrical_topology"]["string_connections"][0]
    assert (connection["mppt"], connection["terminal"]) == ("MPPT9", "PV9")

    expected = _station_artifacts(store, task)
    _assert_full_recompute_matches(store, task, changed, expected, trial_calls=1)


@pytest.mark.parametrize("damage", ["delete", "corrupt"])
def test_damaged_station_artifact_rebuilds_only_that_node_and_reuses_downstream(tmp_path, damage):
    store, task, _ = _prepare_task(tmp_path)
    tools.extract(store, task, wiring_config())
    initial = _station_artifacts(store, task)
    node = _compiled_topology_cache_node(store.task_directory(task))
    if damage == "delete":
        node.unlink()
    else:
        node.write_text("{damaged", encoding="utf-8")

    with patch.object(region_extraction, "_trial", wraps=region_extraction._trial) as trial, \
            patch.object(station, "merge_manifests", wraps=station.merge_manifests) as merge_manifests, \
            patch.object(station, "correct_rows", wraps=station.correct_rows) as correct_rows, \
            patch.object(station, "apply_electrical", wraps=station.apply_electrical) as apply_electrical, \
            patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest, \
            patch.object(validation, "collect_issues", wraps=validation.collect_issues) as collect_issues, \
            patch.object(validation, "_coverage", wraps=validation._coverage) as coverage:
        result = tools.extract(store, task, wiring_config())

    assert trial.call_count == 0
    assert merge_manifests.call_count == 0
    assert correct_rows.call_count == 0
    assert apply_electrical.call_count == 0
    assert compile_manifest.call_count == 1
    assert collect_issues.call_count == 0
    assert coverage.call_count == 0
    assert result["region_results"]["P1-R1"]["reused"] is True
    assert _compiled_topology_cache_node(store.task_directory(task)) == node
    assert _station_artifacts(store, task) == initial
    _assert_full_recompute_matches(store, task, wiring_config(), initial, trial_calls=1)


def test_twelve_module_cache_preserves_unassigned_order_and_candidate_commits(tmp_path):
    store, task, _ = _prepare_task(
        tmp_path,
        fixture=_twelve_module_pdf,
        reason="12 modules with one traced string",
    )
    config = wiring_config()

    cold = tools.extract(store, task, config, use_cache=True)
    cold_issue = _unassigned_issue(store, task)
    cold_topology = store.read_artifact(task, "topology")

    warm = tools.extract(store, task, config, use_cache=True)
    warm_issue = _unassigned_issue(store, task)
    warm_topology = store.read_artifact(task, "topology")

    full = tools.extract(store, task, config, use_cache=False)
    full_issue = _unassigned_issue(store, task)
    full_topology = store.read_artifact(task, "topology")

    expected_modules = [f"P1-Q{index}" for index in range(2, 12)]
    assert full["status"] == cold["status"] == warm["status"] == "needs_correction"
    assert full_issue["module_ids"] == expected_modules
    for result, issue, topology in (
        (cold, cold_issue, cold_topology),
        (warm, warm_issue, warm_topology),
    ):
        assert result["status"] == full["status"]
        assert issue["module_ids"] == full_issue["module_ids"]
        assert issue["issue_id"] == full_issue["issue_id"]
        assert topology["modules"] == full_topology["modules"]

    trial_id = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]
    candidate_id = tools.merge_regions(store, task, {"P1-R1": trial_id}, config)["candidate_id"]
    tools.match_candidate(store, task, candidate_id)
    tools.compile_candidate(store, task, candidate_id)
    validated = tools.validate_candidate(store, task, candidate_id)
    assert validated["status"] == "needs_correction"
    committed = tools.commit_candidate(store, task, candidate_id)
    assert committed["status"] == "needs_correction"
