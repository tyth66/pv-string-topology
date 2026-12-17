"""Stable string identities and per-string incremental recomputation."""

from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import patch

import pymupdf

from pv_topology import tools
from pv_topology.tools import candidate_versions as versions
from pv_topology.tools.candidates import _revision
import pv_topology.tools.station as station
import pv_topology.tools.validation as validation
from pv_topology.topology import checks as checks_module
from pv_topology.topology import compile as compile_module
from pv_topology.topology.merge import assign_string_uids
from pv_topology.topology.string_identity import derive_string_uid, ensure_string_uid
from test_artifact_dependencies import _two_region_booklet, _two_region_config
from test_minimal_pipeline import wiring_config, wiring_pdf


def _pdf_config():
    return {"mode": "pdf", "parameters": wiring_config()["parameters"]}


def _overlap_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=160, height=90)
        for left in (32, 60, 88):
            page.draw_rect((left, 40, left + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.draw_line((56, 45), (112, 45), color=(0, .5, 0), width=.65)
        page.insert_text((30, 36), "Q1-01(2)", fontsize=8)
        page.insert_text((86, 36), "Q1-02(2)", fontsize=8)
        document.save(path)


def _two_page_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        first = document.new_page(width=140, height=90)
        for left in (32, 60):
            first.draw_rect((left, 40, left + 20, 50), color=(.4, .4, .4), width=.4)
        first.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        first.insert_text((34, 41), "Q1-01(4)", fontsize=8)
        second = document.new_page(width=160, height=90)
        for left in (40, 68):
            second.draw_rect((left, 40, left + 20, 50), color=(.4, .4, .4), width=.4)
        second.draw_line((33, 45), (92, 45), color=(0, .5, 0), width=.65)
        second.insert_text((42, 41), "Q1-01(4)", fontsize=8)
        document.save(path)


def _booklet(root: Path):
    wiring_pdf(root / "array.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "array.pdf")["task_id"]
    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {
        "decision": "extract", "roles": ["wiring"], "reason": "synthetic visible string",
    }})
    return store, task


def _source_reference(store, task, unit_id="P1"):
    ledger = store.read_artifact(task, "units")
    return next(view["source_ref"] for view in ledger["views"]
                if view["unit_id"] == unit_id and view["full"] and not view["overlay"])


def _station_artifacts(store, task):
    artifacts = {
        role: store.read_artifact(task, role)
        for role in ("manifest", "topology", "issues", "labels", "corrections", "result")
    }
    for record in artifacts["result"].get("region_results", {}).values():
        if isinstance(record, dict):
            record["reused"] = False
    return artifacts


def _cache_references(task_dir: Path, prefix: str) -> list[str]:
    references = []
    for path in sorted((task_dir / ".artifacts").glob(f"{prefix}.*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        references.extend(item["name"] for item in payload.get("references", []))
    return references


def _strip_string_uids(value):
    if isinstance(value, dict):
        value.pop("string_uid", None)
        for item in value.values():
            _strip_string_uids(item)
    elif isinstance(value, list):
        for item in value:
            _strip_string_uids(item)


def test_string_uid_is_label_independent_order_stable_and_source_scoped():
    route = {
        "string_id": "Q1-01",
        "label_text": "Q1-01(2)",
        "group_id": "Q1",
        "mppt": "MPPT1",
        "source_ref": {
            "source_id": "main", "unit_id": "P1", "region_id": "P1-R1", "page": 1,
            "seqnos": [7], "path_items": [{"seqno": 7, "start": 0, "stop": 1}],
        },
    }
    uid = derive_string_uid(route, region_id="P1-R1")
    renamed = deepcopy(route)
    renamed.update(string_id="Q1-99", label_text="Q1-99(2)", group_id="Q9", mppt="MPPT9")
    assert derive_string_uid(renamed, region_id="P1-R1") == uid
    mutable = deepcopy(renamed)
    assert ensure_string_uid(mutable, region_id="P1-R1") == uid
    assert mutable["string_uid"] == uid
    explicit = {**deepcopy(route), "string_uid": "str_legacy_keep"}
    assert derive_string_uid(explicit, region_id="P1-R1") == "str_legacy_keep"

    def secondary(source_id, page, region_id="P1-R1", seqno=5):
        return {
            "source_ref": {"source_id": "main", "unit_id": "P1", "region_id": region_id, "page": 1},
            "source_refs": [{
                "source_id": source_id, "unit_id": "P1", "region_id": region_id, "page": page,
                "seqnos": [seqno], "path_items": [{"seqno": seqno, "start": 0, "stop": 1}],
            }],
        }

    assert derive_string_uid(secondary("main", 2), region_id="") != derive_string_uid(
        secondary("other", 2), region_id="")
    assert derive_string_uid(secondary("main", 2), region_id="") != derive_string_uid(
        secondary("main", 3), region_id="")
    north = {"source_ref": {"source_id": "main", "unit_id": "P1", "region_id": "north",
                             "page": 1, "seqnos": [3]}}
    south = {"source_ref": {"source_id": "main", "unit_id": "P1", "region_id": "south",
                             "page": 1, "seqnos": [3]}}
    assert derive_string_uid(north, region_id="") != derive_string_uid(south, region_id="")

    first = {"string_id": "Q1-01", "source_ref": {"source_id": "main", "page": 1, "bbox": [0, 0, 1, 1]},
             "ordered_module_ids": ["M1", "M2"], "status": "traced"}
    second = {"string_id": "Q1-02", "source_ref": {"source_id": "main", "page": 1, "bbox": [2, 0, 3, 1]},
              "ordered_module_ids": ["M3", "M4"], "status": "traced"}
    forward = {"source": {"region_id": "P1-R1"}, "routes": [deepcopy(first), deepcopy(second)]}
    reverse = {"source": {"region_id": "P1-R1"}, "routes": [deepcopy(second), deepcopy(first)]}
    assign_string_uids([forward])
    assign_string_uids([reverse])
    forward_uids = {item["string_id"]: item["string_uid"] for item in forward["routes"]}
    reverse_uids = {item["string_id"]: item["string_uid"] for item in reverse["routes"]}
    assert forward_uids == reverse_uids
    assert len(set(forward_uids.values())) == 2


def test_real_extract_single_string_route_order_and_label_rename_reuse_other_string(tmp_path):
    store, task = _two_region_booklet(tmp_path)
    config = _two_region_config()
    tools.extract(store, task, config)
    initial = store.read_artifact(task, "topology")
    initial_uids = {item["string_id"]: item["string_uid"] for item in initial["strings"]}
    assert len(initial_uids) == 2 and all(initial_uids.values())
    reference = _source_reference(store, task)
    manifest = store.read_artifact(task, "manifest")
    target_route = manifest["routes"][-1]
    correction = {
        "type": "route", "region_id": target_route["source_ref"]["region_id"],
        "route_id": target_route["route_id"],
        "ordered_module_ids": list(reversed(target_route["ordered_module_ids"])),
        "status": "traced", "direction_basis": "canonical",
        "basis": "synthetic reversed route order", "source_ref": reference,
    }

    with patch.object(station, "merge_manifests", wraps=station.merge_manifests) as merge, \
            patch.object(station, "apply_electrical", wraps=station.apply_electrical) as electrical, \
            patch.object(validation, "collect_issues", wraps=validation.collect_issues) as collect, \
            patch.object(compile_module, "_build_string_node", wraps=compile_module._build_string_node) as compile_string, \
            patch.object(checks_module, "_build_string_checks", wraps=checks_module._build_string_checks) as check_string:
        tools.extract(store, task, {**config, "corrections": [correction]})

    assert (merge.call_count, electrical.call_count, collect.call_count) == (1, 1, 1)
    assert (compile_string.call_count, check_string.call_count) == (1, 1)
    changed = store.read_artifact(task, "topology")
    assert {item["string_id"]: item["string_uid"] for item in changed["strings"]} == initial_uids
    target_string = next(item for item in changed["strings"] if item["route_id"] == target_route["route_id"])
    assert target_string["ordered_module_ids"] == list(reversed(target_route["ordered_module_ids"]))
    cached_artifacts = _station_artifacts(store, task)
    tools.extract(store, task, {**config, "corrections": [correction]}, use_cache=False)
    assert _station_artifacts(store, task) == cached_artifacts

    manifest = store.read_artifact(task, "manifest")
    target_route = next(route for route in manifest["routes"] if route["route_id"] == target_route["route_id"])
    target_string = next(item for item in changed["strings"] if item["route_id"] == target_route["route_id"])
    rename = {
        "type": "label", "region_id": target_route["source_ref"]["region_id"],
        "route_id": target_route["route_id"], "string_id": "Q1-99", "label_text": "Q1-99(2)",
        "bbox": target_route["source_ref"]["bbox"], "count": 2,
        "basis": "synthetic label rename", "source_ref": reference,
    }
    with patch.object(compile_module, "_build_string_node", wraps=compile_module._build_string_node) as compile_string, \
            patch.object(checks_module, "_build_string_checks", wraps=checks_module._build_string_checks) as check_string:
        tools.extract(store, task, {**config, "corrections": [rename]})

    assert (compile_string.call_count, check_string.call_count) == (1, 1)
    renamed = store.read_artifact(task, "topology")
    by_route = {item["route_id"]: item for item in renamed["strings"]}
    assert by_route[target_route["route_id"]]["string_id"] == "Q1-99"
    assert by_route[target_route["route_id"]]["string_uid"] == target_string["string_uid"]
    assert {item["string_uid"] for item in renamed["strings"]} == set(initial_uids.values())
    renamed_artifacts = _station_artifacts(store, task)
    tools.extract(store, task, {**config, "corrections": [rename]}, use_cache=False)
    assert _station_artifacts(store, task) == renamed_artifacts


def test_real_extract_shared_module_member_change_invalidates_related_string(tmp_path):
    _overlap_pdf(tmp_path / "overlap.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "overlap.pdf")["task_id"]
    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {
        "decision": "extract", "roles": ["wiring"], "reason": "overlapping synthetic strings",
    }})
    config = _pdf_config()
    tools.extract(store, task, config)
    topology = store.read_artifact(task, "topology")
    assert {item["string_id"] for item in topology["strings"]} == {"Q1-01", "Q1-02"}
    assert all("P1-Q1" in item["conflict_module_ids"] for item in topology["strings"])
    manifest = store.read_artifact(task, "manifest")
    route = next(item for item in manifest["routes"] if item["string_id"] == "Q1-01")
    correction = {
        "type": "route", "region_id": route["source_ref"]["region_id"], "route_id": route["route_id"],
        "ordered_module_ids": ["P1-Q0"], "status": "traced", "direction_basis": "canonical",
        "basis": "synthetic overlap removal", "source_ref": _source_reference(store, task),
    }

    with patch.object(compile_module, "_build_string_node", wraps=compile_module._build_string_node) as compile_string, \
            patch.object(checks_module, "_build_string_checks", wraps=checks_module._build_string_checks) as check_string:
        tools.extract(store, task, {**config, "corrections": [correction]})

    assert (compile_string.call_count, check_string.call_count) == (2, 2)
    changed = store.read_artifact(task, "topology")
    related = next(item for item in changed["strings"] if item["string_id"] == "Q1-02")
    assert related["member_ids"] == ["P1-Q1", "P1-Q2"]
    assert related["ordered_module_ids"] == ["P1-Q1", "P1-Q2"]
    assert not any(item["type"] == "duplicate_module_ownership" for item in changed["unresolved"])
    cached_artifacts = _station_artifacts(store, task)
    tools.extract(store, task, {**config, "corrections": [correction]}, use_cache=False)
    assert _station_artifacts(store, task) == cached_artifacts


def test_cross_page_continuation_keeps_both_string_uids_addressable(tmp_path):
    _two_page_pdf(tmp_path / "two-pages.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "two-pages.pdf")["task_id"]
    tools.view_unit(store, task, "P1")
    tools.view_unit(store, task, "P2")
    tools.classify_units(store, task, {
        "P1": {"decision": "extract", "roles": ["wiring"], "reason": "first page"},
        "P2": {"decision": "extract", "roles": ["wiring"], "reason": "second page"},
    })
    config = _pdf_config()
    tools.extract(store, task, config)
    routes = store.read_artifact(task, "manifest")["routes"]
    assert len(routes) == 2
    first, second = routes
    assert first["string_uid"] != second["string_uid"]
    continuation = {
        "type": "continuation", "from_route_id": first["route_id"], "to_route_id": second["route_id"],
        "from_module_id": first["ordered_module_ids"][-1],
        "to_module_id": second["ordered_module_ids"][0],
        "marker": "arrow", "basis": "synthetic cross-page arrow",
        "source_ref": _source_reference(store, task, "P1"),
    }

    with patch.object(compile_module, "_build_string_node", wraps=compile_module._build_string_node) as compile_string, \
            patch.object(checks_module, "_build_string_checks", wraps=checks_module._build_string_checks) as check_string:
        tools.extract(store, task, {**config, "corrections": [continuation]})

    assert (compile_string.call_count, check_string.call_count) == (1, 1)
    manifest = store.read_artifact(task, "manifest")
    assert len(manifest["routes"]) == 1
    merged = manifest["routes"][0]
    assert merged["string_uid"] == first["string_uid"]
    assert merged["ordered_module_ids"] == first["ordered_module_ids"] + second["ordered_module_ids"]
    assert {ref["page"] for ref in merged["source_refs"]} == {1, 2}
    record = merged["continuations"][0]
    assert record["from_string_uid"] == first["string_uid"]
    assert record["to_string_uid"] == second["string_uid"]
    assert (record["from_route_id"], record["to_route_id"]) == (first["route_id"], second["route_id"])
    saved_change = store.read_artifact(task, "corrections")["corrections"][0]
    assert "from_string_uid" not in saved_change and "to_string_uid" not in saved_change
    topology = store.read_artifact(task, "topology")
    assert len(topology["strings"]) == 1
    assert topology["strings"][0]["string_uid"] == first["string_uid"]
    cached_artifacts = _station_artifacts(store, task)
    tools.extract(store, task, {**config, "corrections": [continuation]}, use_cache=False)
    assert _station_artifacts(store, task) == cached_artifacts


def test_new_aba_reuses_multiversion_station_and_string_nodes(tmp_path):
    store, task = _booklet(tmp_path)
    config = wiring_config()
    tools.extract(store, task, config)
    topology = store.read_artifact(task, "topology")
    route_id = topology["strings"][0]["route_id"]
    reference = _source_reference(store, task)

    def electrical(mppt, terminal):
        return {
            "type": "electrical", "region_id": "P1-R1", "route_id": route_id,
            "inverter_id": "INV-A", "mppt": mppt, "terminal": terminal,
            "basis": "synthetic device labels", "source_ref": reference,
        }

    correction_a = electrical("MPPT1", "PV1")
    correction_b = electrical("MPPT2", "PV2")
    tools.extract(store, task, {**config, "corrections": [correction_a]})
    artifacts_a = _station_artifacts(store, task)
    tools.extract(store, task, {**config, "corrections": [correction_b]})
    artifacts_b = _station_artifacts(store, task)
    assert artifacts_a != artifacts_b

    with patch.object(station, "merge_manifests", wraps=station.merge_manifests) as merge, \
            patch.object(station, "apply_electrical", wraps=station.apply_electrical) as apply_electrical, \
            patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest, \
            patch.object(validation, "collect_issues", wraps=validation.collect_issues) as collect, \
            patch.object(compile_module, "_build_string_node", wraps=compile_module._build_string_node) as compile_string, \
            patch.object(checks_module, "_build_string_checks", wraps=checks_module._build_string_checks) as check_string:
        tools.extract(store, task, {**config, "corrections": [correction_a]})

    assert merge.call_count == apply_electrical.call_count == compile_manifest.call_count == 0
    assert collect.call_count == compile_string.call_count == check_string.call_count == 0
    assert _station_artifacts(store, task) == artifacts_a
    task_dir = store.task_directory(task)
    assert any(name.startswith("station.string.") for name in _cache_references(task_dir, "station.compile"))
    assert any(name.startswith("validation.string.") for name in _cache_references(task_dir, "validation.raw_checks"))
    tools.extract(store, task, {**config, "corrections": [correction_a]}, use_cache=False)
    assert _station_artifacts(store, task) == artifacts_a


def test_damaged_station_compile_rebuilds_parent_and_reuses_string_nodes(tmp_path):
    store, task = _booklet(tmp_path)
    config = wiring_config()
    tools.extract(store, task, config)
    initial = _station_artifacts(store, task)
    task_dir = store.task_directory(task)
    node = next((task_dir / ".artifacts").glob("station.compile.*.json"))
    node.unlink()

    with patch.object(station, "merge_manifests", wraps=station.merge_manifests) as merge, \
            patch.object(station, "apply_electrical", wraps=station.apply_electrical) as apply_electrical, \
            patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest, \
            patch.object(validation, "collect_issues", wraps=validation.collect_issues) as collect, \
            patch.object(compile_module, "_build_string_node", wraps=compile_module._build_string_node) as compile_string, \
            patch.object(checks_module, "_build_string_checks", wraps=checks_module._build_string_checks) as check_string:
        tools.extract(store, task, config)

    assert (merge.call_count, apply_electrical.call_count, compile_manifest.call_count) == (0, 0, 1)
    assert (collect.call_count, compile_string.call_count, check_string.call_count) == (0, 0, 0)
    assert _station_artifacts(store, task) == initial
    assert node.is_file()
    assert any(name.startswith("station.string.") for name in _cache_references(task_dir, "station.compile"))


def test_old_task_and_candidate_without_string_uid_recover(tmp_path):
    old_task_root = tmp_path / "old-task"
    old_task_root.mkdir()
    store, task = _booklet(old_task_root)
    config = wiring_config()
    tools.extract(store, task, config)
    for role in ("manifest", "topology"):
        path = store.artifact_path(task, role)
        document = json.loads(path.read_text(encoding="utf-8"))
        _strip_string_uids(document)
        path.write_text(json.dumps(document), encoding="utf-8")
    tools.extract(store, task, config)
    assert all(route.get("string_uid") for route in store.read_artifact(task, "manifest")["routes"])
    assert all(item.get("string_uid") for item in store.read_artifact(task, "topology")["strings"])

    candidate_root = tmp_path / "old-candidate"
    candidate_root.mkdir()
    store, task = _booklet(candidate_root)
    tools.extract(store, task, config)
    route_id = store.read_artifact(task, "topology")["strings"][0]["route_id"]
    reference = _source_reference(store, task)
    trial = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]

    def build_candidate(mppt, terminal):
        candidate_config = {**config, "corrections": [{
            "type": "electrical", "region_id": "P1-R1", "route_id": route_id,
            "inverter_id": "INV-A", "mppt": mppt, "terminal": terminal,
            "basis": "synthetic device labels", "source_ref": reference,
        }]}
        candidate_id = tools.merge_regions(
            store, task, {"P1-R1": trial}, candidate_config)["candidate_id"]
        tools.match_candidate(store, task, candidate_id)
        tools.compile_candidate(store, task, candidate_id)
        assert tools.validate_candidate(store, task, candidate_id)["status"] == "completed"
        return candidate_id

    candidate_a = build_candidate("MPPT1", "PV1")
    candidate_b = build_candidate("MPPT2", "PV2")
    revision = _revision(store.task_directory(task))
    for candidate_id in (candidate_a, candidate_b):
        root = store.task_directory(task) / "candidates" / candidate_id
        for name in ("merged", "connected", "compiled", "validated"):
            path = root / f"{name}.json"
            document = json.loads(path.read_text(encoding="utf-8"))
            _strip_string_uids(document)
            path.write_text(json.dumps(document), encoding="utf-8")
        inputs_path = root / "inputs.json"
        inputs = json.loads(inputs_path.read_text(encoding="utf-8"))
        for key in ("schema_version", "artifacts", "cache"):
            inputs.pop(key, None)
        inputs["revision"] = revision
        inputs_path.write_text(json.dumps(inputs), encoding="utf-8")

    listed = versions.list_candidates(store, task)
    assert {candidate_a, candidate_b} <= set(listed["valid_candidate_ids"])
    diff = versions.diff_candidates(store, task, candidate_a, candidate_b)
    assert diff["changed"] is True
    assert diff["connections"]["changed"]
    assert all("string_id" in item and "string_uid" not in item
               for item in diff["connections"]["changed"])
    tools.match_candidate(store, task, candidate_a)
    tools.compile_candidate(store, task, candidate_a)
    assert tools.validate_candidate(store, task, candidate_a)["status"] == "completed"
    committed = tools.commit_candidate(store, task, candidate_a)
    assert committed["status"] == "completed"
    assert all(item.get("string_uid") for item in store.read_artifact(task, "topology")["strings"])
