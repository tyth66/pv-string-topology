import json

import pytest
pytest.importorskip("pydantic_settings")

pytest.importorskip("pydantic")
pymupdf = pytest.importorskip("pymupdf")
ezdxf = pytest.importorskip("ezdxf")

from pv_agent import coverage
from pv_agent.delivery import (
    AcceptedStation,
    Review,
    _access_row_reference,
    _decision_view_covers,
    inspect_delivery,
)
from pv_topology.extract.region_extraction import fingerprint
from pv_topology import tools
from test_minimal_pipeline import cad_config, two_page_pdf, wiring_config, wiring_pdf


WIRING = {"decision": "extract", "roles": ["wiring"], "reason": "visible string path"}
PROVENANCE = {"tool": "extract", "model": "synthetic-test", "rules": 1}


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _independent_observation(store, task, unit_id, source_ref, count, basis, review_session="test-review"):
    coverage.record_reviewer_views(store, task, [{
        "role": "reviewer",
        "unit_id": unit_id,
        "source_ref": source_ref,
        "full": True,
        "overlay": False,
        "review_session": review_session,
    }])
    return coverage.record_independent_observation(
        store, task, unit_ids=[unit_id], count=count, basis=basis, review_session=review_session
    )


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


def _confirm_pdf(store, task, meta, model):
    from pv_agent import confirmations
    rows = confirmations.review_requirements(store, task)["relations"]
    confirmations.record_batch(
        store, task, unit_ids=["P1"], region_ids=[], source_refs=[meta["source_ref"]],
        observation="Reviewed P1 original", model=model,
        decisions=[dict(target_object=r["target_object"], field=r["field"], status="confirmed",
                        evidence_class="direct", reason="fixture") for r in rows],
    )
    return confirmations.delivery_evidence(store, task)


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


def _glyph_pdf(path):
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.draw_rect((34, 30, 37, 38), fill=(0, 0, 0), color=None)
        page.draw_rect((38.5, 30, 41.5, 38), fill=(0, 0, 0), color=None)
        document.save(path)


def _glyph_config():
    config = wiring_config()
    config["parameters"]["view"]["label"] = {
        "style": "outlined_text", "id_pattern": r"(K[79])", "glyph_height_pt": [5, 9],
        "baseline_tolerance_pt": .5, "character_gap_pt": 2,
        "match_distance_pt": 12, "match_margin_pt": 2,
    }
    return config


def test_extract_delivery_accepts_completed_and_freezes_version(tmp_path):
    store, task, _, _ = _complete_pdf(tmp_path)
    review = inspect_delivery(store, task, 1, "selected the reviewed station", PROVENANCE)
    assert isinstance(review, Review)
    assert review.problems == []
    assert isinstance(review.delivery, AcceptedStation)
    assert review.delivery.status == "completed"
    assert review.delivery.version == inspect_delivery(
        store, task, 1, "selected the reviewed station", PROVENANCE).delivery.version
    assert review.delivery.input_hashes == {
        key: value["sha256"] for key, value in store.read_task(task)["sources"].items()
    }
    changed = inspect_delivery(store, task, 1, "another reviewed decision", PROVENANCE).delivery
    assert changed.version == review.delivery.version
    assert changed.decision != review.delivery.decision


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
    connection = topology["connection_observations"][0]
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
    store.write_artifact(task, "corrections", {"corrections": []})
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
    connection = tampered["connection_observations"][0]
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


def test_recorded_string_count_revises_external_expected_with_evidence(tmp_path):
    store, task, config, model_view = _bulk_booklet(tmp_path, 199)
    issues = tools.read_artifact(store, task, "issues")["issues"]
    decisions = [{
        "type": "unresolved",
        "issue_id": issue["issue_id"],
        "reason": f"checked {issue['type']} on the original synthetic array",
        "checked_refs": [model_view["source_ref"]],
    } for issue in issues]
    result = tools.extract(store, task, {**config, "corrections": decisions})
    assert result["status"] == "completed_with_unresolved"

    strict = inspect_delivery(store, task, 200, "unexplained 199-string gap", PROVENANCE)
    assert strict.delivery is None
    assert any(item["type"] == "string_coverage" and (item.get("expected"), item.get("unique")) == (200, 199)
               for item in strict.problems)

    with pytest.raises(ValueError, match="difference_basis"):
        coverage.record_count(
            store,
            task,
            count=199,
            unit_id="L1",
            source_ref=model_view["source_ref"],
            basis="Whole model-space view shows 199 continuous string paths across the booklet.",
            external_expected=200,
        )
    with pytest.raises(ValueError, match="independent_review_id"):
        coverage.record_count(
            store,
            task,
            count=199,
            unit_id="L1",
            source_ref=model_view["source_ref"],
            basis="Whole model-space view shows 199 continuous string paths across the booklet.",
            difference_basis="The external 200 count differs from the 199 visible paths; the drawing governs.",
            external_expected=200,
        )
    with pytest.raises(ValueError, match="independent_review_id"):
        coverage.record_count(
            store,
            task,
            count=199,
            unit_id="L1",
            source_ref=model_view["source_ref"],
            basis="Whole model-space view shows 199 continuous string paths across the booklet.",
            difference_basis="The external 200 count differs from the 199 visible paths; the drawing governs.",
            external_expected=200,
            independent_review_id="review-forged",
        )
    assert not coverage.record_path(store, task).exists()

    _, cropped = tools.view_unit(store, task, "L1", bbox=[0, 0, 50, 50])
    coverage.record_reviewer_views(store, task, [{
        "role": "reviewer",
        "unit_id": "L1",
        "source_ref": cropped["source_ref"],
        "full": False,
        "overlay": False,
        "review_session": "cropped-review",
    }])
    with pytest.raises(ValueError, match="full non-overlay"):
        coverage.record_independent_observation(
            store,
            task,
            unit_ids=["L1"],
            count=199,
            basis="Cropped view only.",
            review_session="cropped-review",
        )

    observation = _independent_observation(
        store,
        task,
        "L1",
        model_view["source_ref"],
        199,
        "Independent whole-model review counts 199 continuous string paths.",
    )
    with pytest.raises(ValueError, match="does not match"):
        coverage.record_count(
            store,
            task,
            count=198,
            unit_id="L1",
            source_ref=model_view["source_ref"],
            basis="Recorded count differs from the independent review.",
            difference_basis="The external count differs from the drawing.",
            external_expected=200,
            independent_review_id=observation["observation_id"],
        )

    recorded = coverage.record_count(
        store,
        task,
        count=199,
        unit_id="L1",
        source_ref=model_view["source_ref"],
        basis="Whole model-space view shows 199 continuous string paths across the booklet.",
        difference_basis="The external 200 count differs from the 199 visible paths; the drawing governs.",
        external_expected=200,
        independent_review_id=observation["observation_id"],
    )
    saved = _read(coverage.record_path(store, task))
    assert saved["digest"] == recorded["digest"]
    assert recorded["independent_review"] == observation
    assert saved["revisions"][0]["independent_review"] == observation

    review = inspect_delivery(store, task, 200, "accepted the recorded drawing count", PROVENANCE)
    assert review.problems == []
    assert review.delivery is not None
    assert review.delivery.status == "completed_with_unresolved"
    assert review.delivery.provenance["effective_expected"] == 199
    assert review.delivery.provenance["string_count"] == saved

    tampered = json.loads(json.dumps(saved))
    tampered["revisions"][0]["count"] = 200
    _write(coverage.record_path(store, task), tampered)
    digest_review = inspect_delivery(store, task, 200, "tampered count", PROVENANCE)
    assert digest_review.delivery is None
    assert any(item["type"] == "string_count_record" and "digest" in item["detail"]
               for item in digest_review.problems)

    forged = json.loads(json.dumps(saved))
    forged["revisions"][0]["source_ref"] = {**forged["revisions"][0]["source_ref"], "bbox": [0, 0, 1, 1]}
    forged["digest"] = fingerprint({"schema_version": 1, "revisions": forged["revisions"]})
    _write(coverage.record_path(store, task), forged)
    source_review = inspect_delivery(store, task, 200, "forged evidence", PROVENANCE)
    assert source_review.delivery is None
    assert any(item["type"] == "string_count_record" and "source_ref" in item["detail"]
               for item in source_review.problems)
    _write(coverage.record_path(store, task), saved)

    unreviewed = json.loads(json.dumps(saved))
    unreviewed["revisions"][0].pop("independent_review")
    unreviewed["digest"] = fingerprint({"schema_version": 1, "revisions": unreviewed["revisions"]})
    _write(coverage.record_path(store, task), unreviewed)
    unreviewed_review = inspect_delivery(store, task, 200, "unreviewed change", PROVENANCE)
    assert unreviewed_review.delivery is None
    assert any("independent_review" in item.get("detail", "")
               for item in unreviewed_review.problems)
    _write(coverage.record_path(store, task), saved)

    cropped_review = json.loads(json.dumps(saved))
    cropped_observation = cropped_review["revisions"][0]["independent_review"]
    cropped_observation["views"][0]["full"] = False
    cropped_observation["digest"] = fingerprint(
        {key: value for key, value in cropped_observation.items() if key != "digest"}
    )
    cropped_review["digest"] = fingerprint(
        {"schema_version": 1, "revisions": cropped_review["revisions"]}
    )
    _write(coverage.record_path(store, task), cropped_review)
    cropped_result = inspect_delivery(store, task, 200, "cropped independent review", PROVENANCE)
    assert cropped_result.delivery is None
    assert any("full non-overlay" in item.get("detail", "") for item in cropped_result.problems)
    _write(coverage.record_path(store, task), saved)

    forged_review = json.loads(json.dumps(saved))
    forged_observation = forged_review["revisions"][0]["independent_review"]
    forged_observation["views"][0]["source_ref"] = {
        **forged_observation["views"][0]["source_ref"], "bbox": [0, 0, 1, 1],
    }
    forged_observation["digest"] = fingerprint(
        {key: value for key, value in forged_observation.items() if key != "digest"}
    )
    forged_review["digest"] = fingerprint(
        {"schema_version": 1, "revisions": forged_review["revisions"]}
    )
    _write(coverage.record_path(store, task), forged_review)
    forged_result = inspect_delivery(store, task, 200, "forged independent source", PROVENANCE)
    assert forged_result.delivery is None
    assert any("recorded original view" in item.get("detail", "") for item in forged_result.problems)
    _write(coverage.record_path(store, task), saved)

    original_evidence = _read(coverage.review_path(store, task))
    tampered_evidence = json.loads(json.dumps(original_evidence))
    tampered_evidence["observations"][0]["basis"] = "changed after the lead adopted it"
    _write(coverage.review_path(store, task), tampered_evidence)
    evidence_review = inspect_delivery(store, task, 200, "changed reviewer evidence", PROVENANCE)
    assert evidence_review.delivery is None
    assert any(item["type"] == "string_count_record" for item in evidence_review.problems)
    _write(coverage.review_path(store, task), original_evidence)


def test_recorded_count_without_external_expected_is_enforced_and_legacy_none_still_works(tmp_path):
    legacy_root = tmp_path / "legacy"
    legacy_root.mkdir()
    store, task, _, _ = _complete_pdf(legacy_root)
    legacy = inspect_delivery(store, task, None, "existing no-expected entry", PROVENANCE)
    assert legacy.problems == []
    assert legacy.delivery is not None

    recorded_root = tmp_path / "recorded"
    recorded_root.mkdir()
    store, task, _, meta = _complete_pdf(recorded_root)
    recorded = coverage.record_count(
        store,
        task,
        count=2,
        unit_id="P1",
        source_ref=meta["source_ref"],
        basis="Original whole-page view shows two separate string paths.",
        external_expected=None,
    )
    assert recorded["independent_review"] is None
    assert not coverage.review_path(store, task).exists()
    with pytest.raises(ValueError, match="independent_review_id"):
        coverage.record_count(
            store,
            task,
            count=1,
            unit_id="P1",
            source_ref=meta["source_ref"],
            basis="The original view shows one complete string path.",
            difference_basis="The earlier recorded count of two differs from the visible single path.",
            external_expected=None,
        )
    strict = inspect_delivery(store, task, None, "recorded count must still cover the station", PROVENANCE)
    assert strict.delivery is None
    assert any(item["type"] == "string_coverage" and (item.get("expected"), item.get("unique")) == (2, 1)
               for item in strict.problems)

    observation = _independent_observation(
        store,
        task,
        "P1",
        meta["source_ref"],
        1,
        "Independent whole-page review counts one visible string path.",
    )
    revised = coverage.record_count(
        store,
        task,
        count=1,
        unit_id="P1",
        source_ref=meta["source_ref"],
        basis="The original view shows one complete string path.",
        difference_basis="The earlier recorded count of two differs from the visible single path.",
        external_expected=None,
        independent_review_id=observation["observation_id"],
    )
    assert revised["previous_count"] == 2
    accepted = inspect_delivery(store, task, None, "corrected by independent drawing review", PROVENANCE)
    assert accepted.problems == []
    assert accepted.delivery is not None
    assert accepted.delivery.provenance["effective_expected"] == 1


def test_outlined_glyph_issue_requires_real_covering_crop(tmp_path):
    _glyph_pdf(tmp_path / "array.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "array.pdf")["task_id"]
    _, full = tools.view_unit(store, task, "P1")
    _, pseudo = tools.view_unit(store, task, "P1", bbox=[-5, -5, 145, 95])
    assert any(view["full"] is False and view["source_ref"] == pseudo["source_ref"]
               for view in tools.read_artifact(store, task, "units")["views"])
    tools.classify_units(store, task, {"P1": WIRING})
    config = _glyph_config()
    tools.extract(store, task, config)
    issues = tools.read_artifact(store, task, "issues")["issues"]
    label_issue = next(issue for issue in issues if issue["type"] == "pdf_label_route_match")
    assert {issue["type"] for issue in issues} >= {
        "missing_inverter", "missing_mppt", "missing_terminal", "pdf_label_route_match",
    }

    def unresolved(ref_for):
        decisions = [{
            "type": "unresolved", "issue_id": issue["issue_id"],
            "reason": "reviewed the original drawing evidence", "checked_refs": [ref_for(issue)],
        } for issue in issues]
        tools.extract(store, task, {**config, "corrections": decisions})

    unresolved(lambda _: pseudo["source_ref"])
    rejected = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert rejected.delivery is None
    problem = next(item for item in rejected.problems if item["type"] == "unresolved_evidence")
    assert (problem["cause"], problem["region_id"], problem["count"]) == (
        "unmapped_glyphs", label_issue["region_id"], 1,
    )
    assert problem["issue_types"] == {"pdf_label_route_match": 1}
    assert problem["evidence"]["unread_glyphs"] == 1
    assert problem["examples"][0]["target_ref"]["bbox"] == label_issue["source_ref"]["bbox"]

    box = label_issue["source_ref"]["bbox"]
    _, partial = tools.view_unit(store, task, "P1", bbox=[box[0], box[1], (box[0] + box[2]) / 2, box[3]])
    unresolved(lambda issue: partial["source_ref"] if issue["type"] == "pdf_label_route_match"
               else full["source_ref"])
    partial_review = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert partial_review.delivery is None
    assert any(item.get("cause") == "unmapped_glyphs" for item in partial_review.problems)

    _, crop = tools.view_unit(store, task, "P1", bbox=[
        max(0, box[0] - 2), max(0, box[1] - 2), min(140, box[2] + 2), min(90, box[3] + 2),
    ])
    unresolved(lambda issue: crop["source_ref"] if issue["type"] == "pdf_label_route_match"
               else full["source_ref"])
    accepted = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert accepted.problems == []
    assert accepted.delivery is not None
    assert accepted.delivery.status == "completed_with_unresolved"


def test_page_scoped_unmatched_access_row_accepts_full_page_view(tmp_path):
    store, task = _prepare_pdf(tmp_path, two_page_pdf)
    _, page_one = tools.view_unit(store, task, "P1")
    _, page_two = tools.view_unit(store, task, "P2")
    tools.classify_units(store, task, {
        "P1": WIRING,
        "P2": {"decision": "extract", "roles": ["access"], "reason": "synthetic access table"},
    })
    config = {**wiring_config(), "calibration": {"access_tables": [{
        "page": 2,
        "rows": [{"string_id": "Q1-99", "group_id": "Q1", "mppt": "MPPT1",
                  "terminal": "PV1", "count": 2, "inverter_id": "INV-A",
                  "source_ref": page_two["source_ref"]}],
    }]}}
    tools.extract(store, task, config)
    issues = tools.read_artifact(store, task, "issues")["issues"]
    assert any(issue["type"] == "access_row_unmatched" for issue in issues)
    decisions = [{
        "type": "unresolved", "issue_id": issue["issue_id"],
        "reason": "reviewed the original access page",
        "checked_refs": [page_one["source_ref"] if issue.get("region_id") == "P1-R1"
                         else page_two["source_ref"]],
    } for issue in issues]
    result = tools.extract(store, task, {**config, "corrections": decisions})
    assert result["status"] == "completed_with_unresolved"
    review = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert review.problems == []
    assert review.delivery is not None


def test_local_unmatched_access_rows_accept_one_shared_crop(tmp_path):
    store, task = _prepare_pdf(tmp_path, two_page_pdf)
    _, page_one = tools.view_unit(store, task, "P1")
    _, page_two = tools.view_unit(store, task, "P2")
    _, crop = tools.view_unit(store, task, "P2", bbox=[10, 10, 40, 20])
    tools.classify_units(store, task, {
        "P1": WIRING,
        "P2": {"decision": "extract", "roles": ["access"], "reason": "synthetic access table"},
    })
    rows = [
        {"string_id": "Q1-99", "group_id": "Q1", "mppt": "MPPT1", "terminal": "PV1",
         "count": 2, "inverter_id": "INV-A", "source_ref": crop["source_ref"]},
        {"string_id": "Q1-99", "group_id": "Q1", "mppt": "MPPT2", "terminal": "PV2",
         "count": 2, "inverter_id": "INV-A", "source_ref": crop["source_ref"]},
    ]
    config = {**wiring_config(), "calibration": {"access_tables": [{"page": 2, "rows": rows}]}}
    tools.extract(store, task, config)
    issues = tools.read_artifact(store, task, "issues")["issues"]
    unmatched = [issue for issue in issues if issue["type"] == "access_row_unmatched"]
    assert len(unmatched) == 2
    assert all(issue.get("row_id") for issue in unmatched)

    def unresolved(access_ref):
        decisions = [{
            "type": "unresolved", "issue_id": issue["issue_id"],
            "reason": "reviewed the original access rows",
            "checked_refs": [access_ref if issue["type"] == "access_row_unmatched"
                             else (page_one["source_ref"] if issue.get("region_id") == "P1-R1"
                                   else page_two["source_ref"])],
        } for issue in issues]
        tools.extract(store, task, {**config, "corrections": decisions})

    unresolved(page_two["source_ref"])
    rejected = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert rejected.delivery is None
    problem = next(item for item in rejected.problems if item["type"] == "unresolved_evidence")
    assert (problem["cause"], problem["count"]) == ("unmatched_access_rows", 2)

    unresolved(crop["source_ref"])
    accepted = inspect_delivery(store, task, 1, "selected", PROVENANCE)
    assert accepted.problems == []
    assert accepted.delivery is not None


def test_access_row_reference_prefers_precise_row_evidence():
    unit_box = [0, 0, 140, 90]
    page_ref = {"page": 2, "coordinate_frame": "pdf_display_pt", "bbox": [0, 0, 140, 90]}
    label_ref = {"page": 2, "coordinate_frame": "pdf_display_pt", "bbox": [10, 10, 20, 16]}
    mppt_ref = {"page": 2, "coordinate_frame": "pdf_display_pt", "bbox": [30, 10, 40, 16]}
    assert _access_row_reference({
        "source_ref": page_ref, "label_source_ref": label_ref, "mppt_source_ref": mppt_ref,
    }, unit_box) == label_ref
    assert _access_row_reference({
        "source_ref": page_ref, "mppt_source_ref": mppt_ref,
    }, unit_box) == mppt_ref
    assert _access_row_reference({"source_ref": page_ref}, unit_box) == page_ref


def test_unlocatable_target_keeps_base_nonoverlay_boundary():
    view_ref = {"source_id": "main", "unit_id": "L1", "layout": "Model",
                "coordinate_frame": "drawing_xy", "bbox": [0, 0, 10, 10]}
    ledger = {
        "units": [{"unit_id": "L1", "source_ref": {"layout": "Model"}, "signals": {"bounds": None}}],
        "regions": [{"region_id": "L1-R1", "unit_id": "L1"}],
        "views": [{"unit_id": "L1", "source_ref": view_ref, "full": True, "overlay": False}],
    }
    target = {"source_id": "main", "unit_id": "L1", "region_id": "L1-R1",
              "layout": "Model", "coordinate_frame": "drawing_xy"}
    assert _decision_view_covers(ledger, target, {"checked_refs": [view_ref]}) is None
