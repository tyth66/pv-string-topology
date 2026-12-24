from __future__ import annotations

from copy import deepcopy

import pymupdf
import pytest

from pv_agent import confirmations
from pv_topology import tools
from pv_topology.contracts.artifacts import fingerprint
from pv_topology.workspace.io import write_json_atomic


def _ref(page: int, source_id: str, bbox: list[float]) -> dict:
    return {
        "source_id": source_id,
        "page": page,
        "coordinate_frame": "pdf_display_pt",
        "bbox": bbox,
    }


def _topology() -> dict:
    p1_series_1 = _ref(1, "main", [5.0, 5.0, 30.0, 15.0])
    p1_conn = _ref(1, "main", [5.0, 20.0, 30.0, 30.0])
    p2_series_2 = _ref(2, "main", [5.0, 5.0, 30.0, 15.0])
    p2_inverter = _ref(2, "main", [35.0, 5.0, 60.0, 15.0])
    p2_mppt = _ref(2, "main", [65.0, 5.0, 90.0, 15.0])
    p2_terminal = _ref(2, "main", [95.0, 5.0, 120.0, 15.0])
    assessment = lambda target, evidence: {
        "status": "confirmed",
        "target_uid": target,
        "evidence_uids": [evidence],
    }
    return {
        "strings": [
            {"string_uid": "str-1", "source_refs": [p1_series_1]},
            {"string_uid": "str-2", "source_refs": [p2_series_2]},
        ],
        "connection_observations": [{
            "string_uid": "str-1",
            "inverter_id": "INV1",
            "mppt": "MPPT1",
            "terminal": "T1",
            "source_ref": p1_conn,
            "inverter_source_ref": p2_inverter,
            "mppt_source_ref": p2_mppt,
            "terminal_source_ref": p2_terminal,
        }],
        "devices": {
            "inverters": [
                {"uid": "inv-1", "code": "INV1", "original_code": "INV1"},
                {"uid": "inv-2", "code": "INV2", "original_code": "INV2"},
            ],
            "mppts": [
                {"uid": "mppt-1", "code": "MPPT1", "original_code": "MPPT1"},
                {"uid": "mppt-2", "code": "MPPT2", "original_code": "MPPT2"},
            ],
            "terminals": [
                {"uid": "term-1", "code": "T1", "original_code": "T1"},
                {"uid": "term-2", "code": "T2", "original_code": "T2"},
            ],
        },
        "relations": {
            "series": [
                {
                    "uid": "series-1",
                    "string_uid": "str-1",
                    "module_uids": ["m1", "m2"],
                    "ordered_module_uids": ["m1", "m2"],
                    "membership": {"status": "confirmed", "evidence_uids": ["ev-sm1"]},
                    "order": {"status": "confirmed", "evidence_uids": ["ev-so1"]},
                },
                {
                    "uid": "series-2",
                    "string_uid": "str-2",
                    "module_uids": ["m3", "m4"],
                    "ordered_module_uids": ["m3", "m4"],
                    "membership": {"status": "confirmed", "evidence_uids": ["ev-sm2"]},
                    "order": {"status": "confirmed", "evidence_uids": ["ev-so2"]},
                },
            ],
            "string_connections": [{
                "uid": "conn-1",
                "string_uid": "str-1",
                "inverter": assessment("inv-1", "ev-ci") | {"observed_code": "INV1"},
                "mppt": assessment("mppt-1", "ev-cm") | {"observed_code": "MPPT1"},
                "terminal": assessment("term-1", "ev-ct") | {"observed_code": "T1"},
                "connection_order": {
                    "status": "confirmed",
                    "value": 1,
                    "evidence_uids": ["ev-co"],
                },
            }],
            "terminal_mppts": [{
                "uid": "terminal-parent-1",
                "source_uid": "term-1",
                "target": assessment("mppt-1", "ev-tm") | {"observed_code": "MPPT1"},
            }],
            "mppt_inverters": [{
                "uid": "mppt-parent-1",
                "source_uid": "mppt-1",
                "target": assessment("inv-1", "ev-mi") | {"observed_code": "INV1"},
            }],
        },
    }


def _booklet(path):
    with pymupdf.open() as document:
        for page_number in range(2):
            page = document.new_page(width=140, height=90)
            page.draw_rect((10, 10, 50, 25), color=(0.2, 0.2, 0.2), width=0.5)
            page.insert_text((12, 12), f"PAGE-{page_number + 1}", fontsize=8)
        document.save(path)


def _store(tmp_path):
    _booklet(tmp_path / "book.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "book.pdf")["task_id"]
    topology = _topology()
    store.write_artifact(task, "topology", topology)
    ledger = store.read_artifact(task, "units")
    requirements = confirmations.relation_confirmation_requirements(topology, ledger)
    views = {}
    for requirement in requirements:
        for locator in requirement["source_refs"]:
            key = (locator["unit_id"], tuple(locator["bbox"]))
            if key not in views:
                _, meta = tools.view_unit(store, task, locator["unit_id"], bbox=locator["bbox"])
                views[key] = meta["source_ref"]
    ledger = store.read_artifact(task, "units")
    return store, task, topology, ledger, requirements, views


def _decision(requirement, views):
    return {
        "target_object": requirement["target_object"],
        "field": requirement["field"],
        "status": requirement["status"],
        "evidence_class": "direct",
        "reason": "按原图核对关系值。",
        "value": deepcopy(requirement["value"]),
        "source_refs": [
            deepcopy(views[(locator["unit_id"], tuple(locator["bbox"]))])
            for locator in requirement["source_refs"]
        ],
    }


def _batch(requirements, views):
    unique = {}
    for refs in (view for requirement in requirements for view in [
        views[(locator["unit_id"], tuple(locator["bbox"]))]
        for locator in requirement["source_refs"]
    ]):
        unique[(refs["source_id"], refs["unit_id"], tuple(refs["bbox"]))] = refs
    unit_ids = sorted({ref["unit_id"] for ref in unique.values()})
    return {
        "unit_ids": unit_ids,
        "region_ids": [],
        "source_refs": [deepcopy(ref) for ref in unique.values()],
        "observation": "按原图核对全部关系。",
        "decisions": [_decision(requirement, views) for requirement in requirements],
        "model": "test-model",
    }


def _record_all(store, task, requirements, views):
    batch = _batch(requirements, views)
    return confirmations.record_batch(store, task, **batch), batch


def test_relation_requirements_include_values_dependencies_and_recorded_order(tmp_path):
    _, _, topology, ledger, requirements, _ = _store(tmp_path)
    by_key = {(row["target_object"], row["field"]): row for row in requirements}

    assert ("conn-1", "connection_order") in by_key
    assert by_key[("series-1", "order")]["value"] == ["m1", "m2"]
    assert by_key[("series-1", "order")]["dependencies"] == [{
        "field": "membership", "status": "confirmed", "value": ["m1", "m2"],
    }]
    assert [row["field"] for row in by_key[("conn-1", "connection_order")]["dependencies"]] == [
        "inverter", "mppt", "terminal",
    ]
    assert sorted(by_key[("conn-1", "mppt")]["unit_ids"]) == ["P1", "P2"]
    assert confirmations.relation_value(topology, "conn-1", "connection_order") == 1

    selected = confirmations.relation_confirmation_requirements(topology, ledger, unit_ids=["P1"])
    mppt = next(row for row in selected if (row["target_object"], row["field"]) == ("conn-1", "mppt"))
    assert mppt["unit_ids"] == ["P1", "P2"]


def test_known_inverter_does_not_borrow_another_inverters_mppt_area():
    topology = _topology()
    del topology["connection_observations"][0]["mppt_source_ref"]
    other_ref = _ref(1, "main", [100.0, 5.0, 120.0, 15.0])
    topology["source"] = {"mppt_inventory": [{
        "inverter_id": "INV2",
        "mppt": "MPPT1",
        "source_ref": other_ref,
    }]}

    requirement = next(
        row for row in confirmations.relation_confirmation_requirements(topology)
        if (row["target_object"], row["field"]) == ("conn-1", "mppt")
    )
    assert other_ref not in requirement["source_refs"]


def test_exact_values_and_recorded_connection_order_are_required():
    topology = _topology()
    required = confirmations.required_relation_decisions(topology)
    decisions = [{
        "target_object": target,
        "field": field,
        "status": "confirmed",
        "evidence_class": "direct",
        "reason": "已核对",
    } for target, field in required]
    document = {"batches": [{"decisions": decisions}]}
    assert confirmations.validate_relation_coverage(document, topology)["required_relation_count"] == 10

    missing_order = deepcopy(document)
    missing_order["batches"][0]["decisions"] = [
        row for row in missing_order["batches"][0]["decisions"]
        if (row["target_object"], row["field"]) != ("conn-1", "connection_order")
    ]
    with pytest.raises(confirmations.RelationConfirmationError, match="missing topology relations"):
        confirmations.validate_relation_coverage(missing_order, topology)

    wrong_value = deepcopy(decisions)
    next(row for row in wrong_value if row["field"] == "connection_order")["value"] = 2
    with pytest.raises(confirmations.RelationConfirmationError, match="Confirmation value"):
        confirmations.validate_relation_decisions(wrong_value, topology)

    wrong_type = deepcopy(decisions)
    next(row for row in wrong_type if row["field"] == "connection_order")["value"] = True
    with pytest.raises(confirmations.RelationConfirmationError, match="Confirmation value"):
        confirmations.validate_relation_decisions(wrong_type, topology)


def test_cross_page_evidence_is_allowed_but_wrong_page_and_unrelated_area_are_rejected(tmp_path):
    store, task, topology, ledger, requirements, views = _store(tmp_path)
    by_key = {(row["target_object"], row["field"]): row for row in requirements}
    requirement = by_key[("conn-1", "mppt")]
    batch = _batch(requirements, views)
    decision = _decision(requirement, views)

    assert confirmations.validate_relation_decisions(
        [decision], topology, ledger=ledger, batch=batch,
    )["validated_relation_count"] == 1

    missing_page = deepcopy(decision)
    missing_page["source_refs"] = decision["source_refs"][-1:]
    with pytest.raises(confirmations.RelationConfirmationError, match="does not cover original drawing location"):
        confirmations.validate_relation_decisions([missing_page], topology, ledger=ledger, batch=batch)

    _, wrong_meta = tools.view_unit(store, task, "P2", bbox=[5.0, 70.0, 25.0, 80.0])
    ledger = store.read_artifact(task, "units")
    wrong_batch = deepcopy(batch)
    wrong_batch["source_refs"].append(wrong_meta["source_ref"])
    wrong_decision = _decision(by_key[("series-1", "membership")], views)
    wrong_decision["source_refs"] = [deepcopy(wrong_meta["source_ref"])]
    with pytest.raises(confirmations.RelationConfirmationError, match="does not cover original drawing location"):
        confirmations.validate_relation_decisions([wrong_decision], topology, ledger=ledger, batch=wrong_batch)


def test_target_value_and_evidence_changes_invalidate_binding(tmp_path):
    store, task, topology, _, requirements, views = _store(tmp_path)
    _record_all(store, task, requirements, views)

    changed = deepcopy(topology)
    changed["relations"]["string_connections"][0]["mppt"]["target_uid"] = "mppt-2"
    store.write_artifact(task, "topology", changed)
    with pytest.raises(ValueError, match="Topology changed after confirmation"):
        confirmations.delivery_evidence(store, task)

    changed = deepcopy(topology)
    changed["connection_observations"][0]["mppt_source_ref"]["bbox"] = [66.0, 6.0, 91.0, 16.0]
    store.write_artifact(task, "topology", changed)
    with pytest.raises(ValueError, match="Topology changed after confirmation"):
        confirmations.delivery_evidence(store, task)


def test_dependency_value_change_prunes_dependents_but_keeps_unrelated(tmp_path):
    store, task, topology, ledger, requirements, views = _store(tmp_path)
    _record_all(store, task, requirements, views)

    changed = deepcopy(topology)
    changed["relations"]["string_connections"][0]["mppt"]["target_uid"] = "mppt-2"
    store.write_artifact(task, "topology", changed)
    changed_requirements = {
        (row["target_object"], row["field"]): row
        for row in confirmations.relation_confirmation_requirements(changed, ledger)
    }
    mppt = changed_requirements[("conn-1", "mppt")]
    confirmations.record_batch(store, task, **_batch([mppt], views))

    document = confirmations.load_document(store, task)
    retained = {
        (row["target_object"], row["field"])
        for row in document["batches"][0]["decisions"]
    }
    assert len(retained) == 7
    assert ("conn-1", "inverter") in retained
    assert ("series-1", "membership") in retained
    assert ("conn-1", "mppt") not in retained
    assert ("conn-1", "terminal") not in retained
    assert ("conn-1", "connection_order") not in retained

    with pytest.raises(confirmations.RelationConfirmationError, match="missing topology relations"):
        confirmations.delivery_evidence(store, task)
    dependents = [
        changed_requirements[("conn-1", "terminal")],
        changed_requirements[("conn-1", "connection_order")],
    ]
    confirmations.record_batch(store, task, **_batch(dependents, views))
    assert confirmations.delivery_evidence(store, task)["model_relation_confirmation"][
        "required_relation_count"
    ] == 10


def test_evidence_change_requires_new_view_and_prunes_affected_confirmations(tmp_path):
    store, task, topology, ledger, requirements, views = _store(tmp_path)
    _record_all(store, task, requirements, views)
    old_mppt = next(row for row in requirements if row["field"] == "mppt")

    changed = deepcopy(topology)
    changed["connection_observations"][0]["mppt_source_ref"]["bbox"] = [66.0, 6.0, 91.0, 16.0]
    store.write_artifact(task, "topology", changed)
    changed_requirements = {
        (row["target_object"], row["field"]): row
        for row in confirmations.relation_confirmation_requirements(changed, ledger)
    }
    new_mppt = changed_requirements[("conn-1", "mppt")]
    new_locator = next(
        locator for locator in new_mppt["source_refs"] if locator["unit_id"] == "P2"
        and locator["bbox"] == [66.0, 6.0, 91.0, 16.0]
    )
    store.write_artifact(task, "issues", {"issues": [
        {"type": "missing_mppt", "status": "open"}, {"type": "missing_mppt", "status": "unresolved"},
    ]})
    pending = confirmations.review_requirements(store, task, unit_id="P2", pending_only=True)
    assert pending["summary"]["open_issues_by_type"] == {"missing_mppt": 1}
    request, = pending["missing_views"]
    assert request == {"unit_id": "P2", "bbox": [18.0, -42.0, 139.0, 64.0], "scale": 6}
    assert new_locator in next(row for row in pending["relations"] if row["field"] == "mppt")["source_refs"]
    assert all(row["needs_confirmation"] for row in pending["relations"])
    _, new_meta = tools.view_unit(store, task, "P2", bbox=new_locator["bbox"])
    assert not confirmations.review_requirements(store, task, pending_only=True)["missing_views"]
    new_ref = new_meta["source_ref"]
    ledger = store.read_artifact(task, "units")
    new_views = {**views, ("P2", (66.0, 6.0, 91.0, 16.0)): new_ref}

    before = confirmations.load_document(store, task)
    with pytest.raises(confirmations.RelationConfirmationError, match="does not cover original drawing location"):
        confirmations.record_batch(store, task, **_batch([old_mppt], views))
    assert confirmations.load_document(store, task) == before

    confirmations.record_batch(store, task, **_batch([new_mppt], new_views))
    first_decisions = confirmations.load_document(store, task)["batches"][0]["decisions"]
    retained = {(row["target_object"], row["field"]) for row in first_decisions}
    affected = {
        ("conn-1", "mppt"),
        ("conn-1", "terminal"),
        ("conn-1", "connection_order"),
        ("mppt-parent-1", "target"),
        ("terminal-parent-1", "target"),
    }
    assert len(retained) == 5
    assert {(row["target_object"], row["field"]) for row in pending["relations"]} == affected
    assert retained.isdisjoint(affected)
    remaining = [changed_requirements[key] for key in sorted(affected - {("conn-1", "mppt")})]
    confirmations.record_batch(store, task, **_batch(remaining, new_views))
    assert confirmations.delivery_evidence(store, task)["model_relation_confirmation"][
        "required_relation_count"
    ] == 10


def test_local_change_prunes_dependents_keeps_unrelated_and_rejects_repeat(tmp_path):
    store, task, topology, _, requirements, views = _store(tmp_path)
    first, _ = _record_all(store, task, requirements, views)

    changed = deepcopy(topology)
    series = next(row for row in changed["relations"]["series"] if row["uid"] == "series-2")
    series["module_uids"] = ["m3", "m4", "m5"]
    series["ordered_module_uids"] = ["m3", "m5", "m4"]
    store.write_artifact(task, "topology", changed)

    by_key = {(row["target_object"], row["field"]): row for row in requirements}
    changed_requirements = [by_key[("series-2", "membership")], by_key[("series-2", "order")]]
    for requirement in changed_requirements:
        if requirement["field"] == "membership":
            requirement["value"] = ["m3", "m4", "m5"]
        else:
            requirement["value"] = ["m3", "m5", "m4"]
    second_batch = _batch(changed_requirements, views)
    confirmations.record_batch(store, task, **second_batch)

    document = confirmations.load_document(store, task)
    assert document["batches"][0]["confirmation_id"] == first["confirmation_id"]
    assert len(document["batches"][0]["decisions"]) == 8
    assert len(document["batches"][1]["decisions"]) == 2
    retained = {
        (row["target_object"], row["field"])
        for row in document["batches"][0]["decisions"]
    }
    assert ("series-1", "membership") in retained
    assert ("conn-1", "connection_order") in retained
    assert ("series-2", "membership") not in retained
    assert ("series-2", "order") not in retained
    assert confirmations.delivery_evidence(store, task)["model_relation_confirmation"][
        "required_relation_count"
    ] == 10

    digest = document["digest"]
    with pytest.raises(confirmations.RelationConfirmationError, match="repeated decisions"):
        confirmations.record_batch(store, task, **second_batch)
    assert confirmations.load_document(store, task)["digest"] == digest


def test_legacy_five_field_confirmation_document_remains_compatible(tmp_path):
    store, task, topology, ledger, requirements, views = _store(tmp_path)
    batch = _batch(requirements, views)
    decisions = [{
        key: value
        for key, value in decision.items()
        if key not in {"value", "source_refs"}
    } for decision in batch["decisions"]]
    legacy = {
        "confirmation_id": "legacy-confirmation",
        "unit_ids": batch["unit_ids"],
        "region_ids": [],
        "source_refs": batch["source_refs"],
        "observation": "历史五字段确认。",
        "decisions": decisions,
        "model": "legacy-model",
        "relations_digest": fingerprint(topology["relations"]),
    }
    document = {
        "schema_version": 1,
        "batches": [legacy],
        "digest": confirmations.confirmation_digest([legacy]),
    }
    write_json_atomic(confirmations.record_path(store, task), document)

    assert confirmations.validate_document(document, ledger)["decision_count"] == 10
    evidence = confirmations.delivery_evidence(store, task)
    assert evidence["model_relation_confirmation"]["required_relation_count"] == 10


def test_path_proof_is_derived_and_rechecked_after_export_and_local_edits(tmp_path):
    store, task, top, ledger, requirements, views = _store(tmp_path)
    row = top["relations"]["series"][0]
    row.update(reverse_status="supported", membership_reverse_status="supported", label_binding_status="supported",
               edge_observations=[dict(module_uids=["m1", "m2"], evidence_uids=["ev-sm1"])])
    for k in ("membership", "order"):
        row[k]["method"] = "computed"
    store.write_artifact(task, "topology", top)
    batch, args = _record_all(store, task, requirements, views)
    proved = [d for d in batch["decisions"] if "path_proof" in d["binding"]]
    assert {d["field"] for d in proved} == {"membership", "order"}
    assert all(d["binding"]["path_proof"]["trace_uids"] == ["ev-sm1"] for d in proved)
    args["decisions"] = proved
    with pytest.raises(ValueError, match="derived by the server"):
        confirmations.record_batch(store, task, **args)
    doc = confirmations.load_document(store, task)
    confirmations.validate_relation_coverage(doc, top)
    row["edge_observations"][0]["evidence_uids"] = ["unrelated"]
    with pytest.raises(confirmations.RelationConfirmationError, match="Topology changed"):
        confirmations.validate_relation_coverage(doc, top)
    retained = confirmations.prune_stale_relation_decisions(doc, top, ledger=ledger)
    assert set(confirmations.unique_decisions(doc)) - set(confirmations.unique_decisions(retained)) == {
        ("series-1", "membership"), ("series-1", "order")}


@pytest.mark.parametrize("gap", ["disjoint", "reverse", "missing", "duplicate", "reasoned", "label", "order"])
def test_path_proof_requires_one_complete_observation(gap):
    from pv_topology.contracts.confirmations import series_path_proof

    assessment = dict(method="computed", status="confirmed", evidence_uids=["a", "b"])
    edges = [dict(module_uids=[a, b], evidence_uids=["a"]) for a, b in [(1, 2), (2, 3)]]
    row = dict(reverse_status="supported", membership_reverse_status="supported", label_binding_status="supported",
               membership=assessment.copy(), order=assessment.copy(), edge_observations=edges,
               module_uids=[1, 2, 3], ordered_module_uids=[1, 2, 3])
    assert series_path_proof(row)
    if gap == "disjoint":
        edges[1]["evidence_uids"] = ["b"]
    elif gap == "reverse":
        row["reverse_status"] = "conflict"
    elif gap == "missing":
        edges.pop()
    elif gap == "duplicate":
        row["ordered_module_uids"][1] = 1
    elif gap == "reasoned":
        row["order"]["method"] = "reasoned"
    elif gap == "label":
        row["label_binding_status"] = "insufficient"
    elif gap == "order":
        edges.reverse()
    assert series_path_proof(row) is None
