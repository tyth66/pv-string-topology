import json

import pytest

pytest.importorskip("pydantic")
pytest.importorskip("pymupdf")
ezdxf = pytest.importorskip("ezdxf")

from pv_agent.delivery import Delivery, Review, inspect_delivery
from pv_topology import tools
from test_minimal_pipeline import cad_config, two_page_pdf, wiring_config, wiring_pdf


WIRING = {"decision": "extract", "roles": ["wiring"], "reason": "visible string path"}
PROVENANCE = {"tool": "extract", "model": "synthetic-test", "rules": 1}


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _prepare_pdf(root, fixture=wiring_pdf):
    fixture(root / "array.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "array.pdf")["task_id"]
    return store, task


def _complete_pdf(root):
    store, task = _prepare_pdf(root)
    _, meta = tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": WIRING})
    config = wiring_config()
    tools.extract(store, task, config)
    route_id = tools.read_artifact(store, task, "topology")["strings"][0]["route_id"]
    correction = {
        "type": "electrical",
        "region_id": "P1-R1",
        "route_id": route_id,
        "inverter_id": "INV-A",
        "mppt": "MPPT1",
        "terminal": "PV1",
        "basis": "read the visible string terminal labels",
        "source_ref": meta["source_ref"],
    }
    result = tools.extract(store, task, {**config, "corrections": [correction]})
    assert result["status"] == "completed"
    return store, task, config, meta


def _bulk_dxf(path, count):
    document = ezdxf.new()
    model = document.modelspace()
    for index in range(count):
        x, y = (index % 20) * 30, (index // 20) * 16
        for offset in (0, 10):
            model.add_lwpolyline([(x + offset, y), (x + offset + 8, y), (x + offset + 8, y + 4),
                                  (x + offset, y + 4)], close=True, dxfattribs={"layer": "MOD"})
        model.add_lwpolyline([(x + 2, y + 2), (x + 16, y + 2)], dxfattribs={"layer": "WIRE"})
        model.add_text(f"A-{index + 1:03d}(2)", dxfattribs={"layer": "TXT", "insert": (x + 4, y + 6),
                                                              "height": 1.5})
    document.saveas(path)


def _bulk_booklet(root, count):
    _bulk_dxf(root / "bulk.dxf", count)
    store = tools.TaskStore(root)
    task = tools.discover(store, "bulk.dxf")["task_id"]
    _, model_view = tools.view_unit(store, task, "L1")
    _, paper_view = tools.view_unit(store, task, "L2")
    tools.classify_units(store, task, {
        "L1": {"decision": "extract", "roles": ["wiring"], "reason": "bulk synthetic array"},
        "L2": {"decision": "ignore", "roles": [], "reason": "empty paper layout"},
    })
    config = cad_config()
    config["scope"] = {"regions": [{"layout": "Model", "bounds": [-2, -2, 610, 180],
                                      "parameters": "p"}]}
    tools.extract(store, task, config)
    return store, task, config, model_view


def test_extract_delivery_accepts_completed_and_freezes_version(tmp_path):
    store, task, _, _ = _complete_pdf(tmp_path)
    review = inspect_delivery(store, task, 1, "selected the reviewed station", PROVENANCE)
    assert isinstance(review, Review)
    assert review.problems == []
    assert isinstance(review.delivery, Delivery)
    assert review.delivery.status == "completed"
    assert review.delivery.version == inspect_delivery(
        store, task, 1, "selected the reviewed station", PROVENANCE).delivery.version
    assert review.delivery.input_hashes == {
        key: value["sha256"] for key, value in store.read_task(task)["sources"].items()
    }
    changed = inspect_delivery(store, task, 1, "another reviewed decision", PROVENANCE).delivery
    assert changed.version != review.delivery.version


def test_commit_candidate_delivery_passes(tmp_path):
    store, task = _prepare_pdf(tmp_path)
    _, meta = tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": WIRING})
    config = wiring_config()
    tools.extract(store, task, config)
    route_id = tools.read_artifact(store, task, "topology")["strings"][0]["route_id"]
    candidate_config = {
        **config,
        "corrections": [{
            "type": "electrical", "region_id": "P1-R1", "route_id": route_id,
            "inverter_id": "INV-A", "mppt": "MPPT1", "terminal": "PV1",
            "basis": "read the synthetic device labels", "source_ref": meta["source_ref"],
        }],
    }
    trial = tools.trial_regions(store, task, ["P1-R1"], candidate_config)["trial_id"]
    candidate = tools.merge_regions(store, task, {"P1-R1": trial}, candidate_config)["candidate_id"]
    tools.match_candidate(store, task, candidate)
    tools.compile_candidate(store, task, candidate)
    assert tools.validate_candidate(store, task, candidate)["status"] == "completed"
    committed = tools.commit_candidate(store, task, candidate)
    assert committed["status"] == "completed"
    review = inspect_delivery(store, task, 1, "committed the validated candidate",
                              {"tool": "commit_candidate", "rules": 1})
    assert review.problems == []
    assert review.delivery is not None
    assert review.delivery.status == "completed"


def test_completed_with_unresolved_preserves_candidates_and_checks_evidence(tmp_path):
    store, task = _prepare_pdf(tmp_path, two_page_pdf)
    _, page_one = tools.view_unit(store, task, "P1")
    _, page_two = tools.view_unit(store, task, "P2")
    tools.classify_units(store, task, {
        "P1": WIRING,
        "P2": {"decision": "extract", "roles": ["access"], "reason": "explicit access table"},
    })
    columns = ["group_id", "mppt", "terminal", "string_id", "count", "inverter_id"]
    rows = [["Q1", "MPPT1", "PV1", "Q1-01", 2, "INV-A"],
            ["Q1", "MPPT2", "PV2", "Q1-01", 2, "INV-A"]]
    config = wiring_config()
    config["calibration"] = {"access_tables": [{
        "page": 2, "source_ref": page_two["source_ref"], "columns": columns, "rows": rows,
    }]}
    initial = tools.extract(store, task, config)
    assert initial["status"] == "needs_correction"
    open_review = inspect_delivery(store, task, 1, "not ready", PROVENANCE)
    assert open_review.delivery is None
    assert any(item["type"] == "access_table_conflict" for item in open_review.problems)

    issues = tools.read_artifact(store, task, "issues")["issues"]
    decisions = []
    for issue in issues:
        reference = page_one["source_ref"] if issue.get("region_id") == "P1-R1" else page_two["source_ref"]
        decisions.append({
            "type": "unresolved", "issue_id": issue["issue_id"],
            "reason": f"checked original source for {issue['type']}", "checked_refs": [reference],
        })
    resolved = tools.extract(store, task, {**config, "corrections": decisions})
    assert resolved["status"] == "completed_with_unresolved"
    review = inspect_delivery(store, task, 1, "accepted checked ambiguity", PROVENANCE)
    assert review.problems == []
    assert review.delivery.status == "completed_with_unresolved"
    topology = tools.read_artifact(store, task, "topology")
    connection = topology["electrical_topology"]["string_connections"][0]
    assert connection["inverter_status"] == "confirmed"
    assert connection["mppt_status"] == connection["terminal_status"] == "unresolved"
    assert connection["mppt"] is None and connection["terminal"] is None
    conflicts = [item for item in tools.read_artifact(store, task, "issues")["issues"]
                 if item["type"] == "access_table_conflict"]
    assert {tuple(item["candidate_mppts"]) for item in conflicts if "candidate_mppts" in item} == {
        ("MPPT1", "MPPT2")}
    assert {tuple(item["candidate_terminals"]) for item in conflicts if "candidate_terminals" in item} == {
        ("PV1", "PV2")}

    correction_path = store.artifact_path(task, "corrections")
    original_corrections = _read(correction_path)
    tampered = json.loads(json.dumps(original_corrections))
    tampered["corrections"][0]["checked_refs"][0]["bbox"] = [900, 900, 999, 999]
    _write(correction_path, tampered)
    evidence_review = inspect_delivery(store, task, 1, "accepted checked ambiguity", PROVENANCE)
    assert evidence_review.delivery is None
    assert any("checked_refs" in item.get("detail", "")
               for item in evidence_review.problems)
    _write(correction_path, original_corrections)

    issue_path = store.artifact_path(task, "issues")
    original_issues = _read(issue_path)
    tampered_issues = json.loads(json.dumps(original_issues))
    next(item for item in tampered_issues["issues"] if item["type"] == "access_table_conflict")[
        "candidate_mppts"] = []
    _write(issue_path, tampered_issues)
    candidate_review = inspect_delivery(store, task, 1, "accepted checked ambiguity", PROVENANCE)
    assert candidate_review.delivery is None
    assert any("candidate_mppts" in item.get("detail", "") for item in candidate_review.problems)
    _write(issue_path, original_issues)


def test_replay_rejects_tampered_artifacts_and_expired_versions(tmp_path):
    store, task, _, _ = _complete_pdf(tmp_path)
    topology_path = store.artifact_path(task, "topology")
    original_topology = _read(topology_path)
    tampered = json.loads(json.dumps(original_topology))
    tampered["labels"][0]["evidence"] = "changed after validation"
    _write(topology_path, tampered)
    replay = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert replay.delivery is None
    assert {"type": "replay_mismatch", "artifact": "topology"} in replay.problems
    _write(topology_path, original_topology)

    manifest_path = store.artifact_path(task, "manifest")
    original_manifest = _read(manifest_path)
    tampered_manifest = json.loads(json.dumps(original_manifest))
    tampered_manifest["routes"][0]["trace_evidence"] = ["unrelated draft evidence"]
    _write(manifest_path, tampered_manifest)
    replay = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert replay.delivery is None
    assert {"type": "replay_mismatch", "artifact": "manifest"} in replay.problems
    _write(manifest_path, original_manifest)

    correction_path = store.artifact_path(task, "corrections")
    original_corrections = _read(correction_path)
    _write(correction_path, {"corrections": []})
    stale = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert stale.delivery is None
    assert any(item["type"] == "replay_mismatch" for item in stale.problems)
    _write(correction_path, original_corrections)

    (tmp_path / "array.pdf").write_bytes(b"replaced after extraction")
    changed = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert changed.delivery is None
    assert any(item["type"] == "source_changed" for item in changed.problems)


def test_structural_failures_are_rejected_with_locations(tmp_path):
    store, task = _prepare_pdf(tmp_path, two_page_pdf)
    _, page_one = tools.view_unit(store, task, "P1")
    _, page_two = tools.view_unit(store, task, "P2")
    tools.classify_units(store, task, {
        "P1": WIRING,
        "P2": {"decision": "extract", "roles": ["wiring"], "reason": "wrongly treated as wiring"},
    })
    result = tools.extract(store, task, wiring_config())
    assert result["region_results"]["P2-R1"]["status"] == "failed"
    review = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert review.delivery is None
    assert any(item["type"] == "region_failed" and item["region_id"] == "P2-R1"
               for item in review.problems)
    assert any(item["type"] == "unit_failed" for item in review.problems)


def test_structural_stale_correction_is_rejected_by_extract(tmp_path):
    store, task = _prepare_pdf(tmp_path)
    _, meta = tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": WIRING})
    config = wiring_config()
    stale = {"type": "electrical", "region_id": "P1-R1", "route_id": "missing-route",
             "inverter_id": "INV-A", "basis": "wrong target", "source_ref": meta["source_ref"]}
    result = tools.extract(store, task, {**config, "corrections": [stale]})
    assert result["status"] == "needs_correction"
    review = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert review.delivery is None
    assert any(item["type"] == "stale_correction" for item in review.problems)


@pytest.mark.parametrize("mutation", ["confirmed_without_basis", "inferred_without_value", "unresolved_with_value"])
def test_field_level_status_must_be_consistent(tmp_path, mutation):
    store, task, _, _ = _complete_pdf(tmp_path)
    path = store.artifact_path(task, "topology")
    original = _read(path)
    tampered = json.loads(json.dumps(original))
    connection = tampered["electrical_topology"]["string_connections"][0]
    if mutation == "confirmed_without_basis":
        connection["inverter_basis"] = ""
    elif mutation == "inferred_without_value":
        connection["mppt_status"] = "inferred"
        connection["mppt"] = None
    else:
        connection["terminal_status"] = "unresolved"
        connection["terminal"] = "PV1"
    _write(path, tampered)
    review = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert review.delivery is None
    assert any(item["type"] == "invalid_relation" for item in review.problems)
    _write(path, original)


def test_200_string_coverage_gap_and_full_coverage(tmp_path):
    gap_root = tmp_path / "gap"
    gap_root.mkdir()
    store, task, _, _ = _bulk_booklet(gap_root, 199)
    assert store.read_artifact(task, "topology")["summary"]["string_count"] == 199
    review = inspect_delivery(store, task, 200, "selected", PROVENANCE)
    assert review.delivery is None
    coverage = next(item for item in review.problems if item["type"] == "string_coverage")
    assert (coverage["expected"], coverage["unique"], coverage["rows"]) == (200, 199, 199)

    full_root = tmp_path / "full"
    full_root.mkdir()
    store, task, config, model_view = _bulk_booklet(full_root, 200)
    issues = tools.read_artifact(store, task, "issues")["issues"]
    assert len(issues) == 600
    decisions = [{
        "type": "unresolved", "issue_id": issue["issue_id"],
        "reason": f"checked {issue['type']} on the original synthetic array",
        "checked_refs": [model_view["source_ref"]],
    } for issue in issues]
    result = tools.extract(store, task, {**config, "corrections": decisions})
    assert result["status"] == "completed_with_unresolved"
    assert result["topology_summary"]["string_count"] == 200
    accepted = inspect_delivery(store, task, 200, "accepted 200 reviewed strings", PROVENANCE)
    assert accepted.problems == []
    assert accepted.delivery is not None

    topology_path = store.artifact_path(task, "topology")
    original = _read(topology_path)
    duplicate = json.loads(json.dumps(original))
    duplicate["strings"].append({**duplicate["strings"][0], "string_id": "A-DUP"})
    _write(topology_path, duplicate)
    rejected = inspect_delivery(store, task, 201, "duplicate path", PROVENANCE)
    assert rejected.delivery is None
    assert any(item["type"] in {"duplicate_route", "duplicate_membership"} for item in rejected.problems)
    _write(topology_path, original)
