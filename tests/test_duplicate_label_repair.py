"""Duplicate printed labels can be corrected only from multiple independent evidence sources."""

from copy import deepcopy
from types import SimpleNamespace

from pv_topology.topology import corrections
from pv_topology.topology.compile import _string_record
from pv_topology.workflow import repair


def _fixture():
    def source_ref(page, bbox):
        return {
            "source_id": "main", "unit_id": "P13", "region_id": "P13-R1",
            "page": page, "coordinate_frame": "pdf_display_pt", "bbox": bbox,
        }
    def label(string_id, original, text, group, route_id, bbox):
        return {
            "string_id": string_id, "original_string_id": original, "label_text": text,
            "group_id": group, "route_id": route_id, "source_ref": source_ref(13, bbox),
        }
    labels = [
        label("N04ZC02@P13-wire5304", "N04ZC02", "N04 ZC02", "N04", "P13-R1-A", [867, 156, 888, 219]),
        label("N04ZC02@P13-wire5318", "N04ZC02", "N0 4ZC02", "N04", "P13-R1-B", [495, 369, 516, 432]),
        label("N04ZC01", None, "N04 ZC01", "N04", "P13-R1-C", [887, 246, 908, 309]),
        label("N04ZC03", None, "N04 ZC03", "N04", "P13-R1-D", [907, 158, 928, 221]),
        label("N05ZC01", None, "N05 ZC01", "N05", "P13-R1-E", [516, 369, 537, 433]),
        label("N05ZC03", None, "N05 ZC03", "N05", "P13-R1-F", [472, 371, 493, 434]),
    ]
    routes = [{
        "route_id": item["route_id"], "string_id": item["string_id"],
        "source_ref": dict(item["source_ref"], seqnos=[1]), "status": "traced",
        "ordered_module_ids": [f"{item['route_id']}-{index}" for index in range(17 if item["route_id"] == "P13-R1-B" else 18)],
    } for item in labels]
    rows = [
        {"row_id": "P16-N04", "string_id": "N04 ZC02", "group_id": "N04", "count": 18, "source_ref": source_ref(16, [936, 388, 974, 395])},
        {"row_id": "P16-N05", "string_id": "N05 ZC02", "group_id": "N05", "count": 17, "source_ref": source_ref(16, [936, 471, 974, 479])},
    ]
    unresolved = [{
        "reason": "duplicate_label", "original_string_id": "N04ZC02",
        "string_id": item["string_id"], "label_text": item["label_text"],
        "route_id": item["route_id"], "candidate_group_ids": ["N04", "N05"],
        "source_ref": item["source_ref"],
    } for item in labels[:2]]
    issues = [
        {"issue_id": "dup-a", "type": "duplicate_label", "status": "open", "original_string_id": "N04ZC02",
         "string_id": labels[0]["string_id"], "candidate_group_ids": ["N04", "N05"], "source_ref": labels[0]["source_ref"]},
        {"issue_id": "dup-b", "type": "duplicate_label", "status": "open", "original_string_id": "N04ZC02",
         "string_id": labels[1]["string_id"], "candidate_group_ids": ["N04", "N05"], "source_ref": labels[1]["source_ref"]},
        {"issue_id": "shared", "type": "shared_access_row", "status": "open", "original_string_id": "N04ZC02",
         "string_id": labels[0]["string_id"], "candidate_string_ids": [labels[0]["string_id"], labels[1]["string_id"]],
         "source_ref": rows[0]["source_ref"]},
        {"issue_id": "unmatched", "type": "access_row_unmatched", "status": "open",
         "string_id": "N05 ZC02", "source_ref": rows[1]["source_ref"]},
    ]
    manifest = {
        "source": {"region_id": "P13-R1"}, "labels": labels, "routes": routes,
        "access_rows": rows, "unresolved": unresolved,
    }
    topology = {"strings": [
        {"string_uid": "uid-a", "string_id": labels[0]["string_id"]},
        {"string_uid": "uid-b", "string_id": labels[1]["string_id"]},
    ]}
    return manifest, topology, issues


def test_duplicate_label_repair_requires_access_counts_and_neighbor_groups():
    manifest, topology, issues = _fixture()
    artifacts = {"manifest": manifest, "topology": topology, "issues": {"issues": issues}, "result": {}}
    plan = SimpleNamespace(revisions=[], changes=[])

    candidates = repair.repair_candidates(plan, artifacts)
    matches = [item for item in candidates if item["rule"] == repair.DUPLICATE_LABEL_RULE]

    assert len(matches) == 1
    candidate = matches[0]
    assert candidate["targets"][0]["string_uid"] == "uid-b"
    assert candidate["targets"][0]["string_id"] == "N05ZC02"
    assert set(candidate["issue_ids"]) == {"dup-a", "dup-b", "shared", "unmatched"}
    correction = candidate["corrections"][0]
    assert correction["type"] == "label"
    assert correction["route_id"] == "P13-R1-B"
    assert correction["string_id"] == "N05ZC02"
    assert correction["group_id"] == "N05"
    assert correction["label_text"] == "N0 4ZC02"
    assert correction["printed_string_id"] == "N04ZC02"
    assert correction["count"] == 17
    assert correction["status"] == "inferred"
    assert "成员数" in correction["basis"] and "相邻标注" in correction["basis"]
    assert candidate["evidence_refs"]


def test_duplicate_label_repair_keeps_printed_text_and_removes_duplicate_issues_on_apply():
    manifest, _topology, _issues = _fixture()
    plan = SimpleNamespace(revisions=[], changes=[])
    candidate = repair._diagnose_duplicate_labels(
        plan, {"manifest": manifest, "topology": {"strings": [
            {"string_uid": "uid-a", "string_id": "N04ZC02@P13-wire5304"},
            {"string_uid": "uid-b", "string_id": "N04ZC02@P13-wire5318"},
        ]}, "issues": {"issues": _fixture()[2]}, "result": {}},
    )[0]
    updated = deepcopy(manifest)
    for item in updated["routes"]:
        item["source_ref"] = dict(item["source_ref"], region_id="P13-R1")

    corrections.apply_geometry([updated], [candidate["corrections"][0]])

    route = next(item for item in updated["routes"] if item["route_id"] == "P13-R1-B")
    label = next(item for item in updated["labels"] if item["string_id"] == "N05ZC02")
    assert route["string_id"] == "N05ZC02"
    assert label["string_id"] == "N05ZC02"
    assert label["printed_string_id"] == "N04ZC02"
    assert label["label_text"] == "N0 4ZC02"
    assert label["group_id"] == "N05"
    assert label["status"] == "inferred"
    assert label["expected_count"] == 17
    assert not label.get("original_string_id")
    assert not [item for item in updated["unresolved"] if item.get("reason") == "duplicate_label"]
    record = _string_record(
        "N05ZC02", label, route, list(route["ordered_module_ids"]),
        list(route["ordered_module_ids"]), [], [], [], {}, string_uid="uid-b",
    )
    assert record["original_code"] == "N04ZC02"


def test_duplicate_label_connection_updates_only_improve_allowed_strings():
    def topology(status, target):
        return {"relations": {"string_connections": [{
            "string_uid": "s1", "inverter": status, "mppt": status, "terminal": status,
        }]}}
    unresolved = {"status": "unresolved", "target_uid": None, "observed_code": None, "candidates": []}
    confirmed = {"status": "confirmed", "target_uid": "inv", "observed_code": None, "candidates": []}
    assert repair._label_connection_problem(topology(unresolved, None), topology(confirmed, None), {"s1"}) is None
    assert repair._label_connection_problem(topology(confirmed, None), topology(unresolved, None), {"s1"})
    assert repair._label_connection_problem(topology(unresolved, None), topology(confirmed, None), set())


def test_duplicate_label_repair_requires_same_pdf_neighbors_and_table_sources():
    baseline = _fixture()
    plan = SimpleNamespace(revisions=[], changes=[])

    def candidates(manifest, topology, issues):
        return repair._diagnose_duplicate_labels(
            plan, {"manifest": manifest, "topology": topology, "issues": {"issues": issues}},
        )

    assert candidates(*baseline)

    other_source = deepcopy(baseline)
    for item in other_source[0]["labels"][4:]:
        item["source_ref"].update(source_id="ref1", unit_id="ref1-P13")
    assert candidates(*other_source) == []

    no_table_source = deepcopy(baseline)
    for row in no_table_source[0]["access_rows"]:
        row.pop("source_ref", None)
    assert candidates(*no_table_source) == []

    other_group = deepcopy(baseline)
    other_group[2][1]["candidate_group_ids"] = ["N04", "N06"]
    other_group[0]["unresolved"][1]["candidate_group_ids"] = ["N04", "N06"]
    assert candidates(*other_group) == []


def test_duplicate_label_repair_protects_unrelated_confirmed_connection_order():
    def topology(order):
        return {"relations": {"string_connections": [{
            "string_uid": "unrelated",
            "connection_order": {"status": "confirmed", "value": order},
            **{name: {"status": "confirmed", "target_uid": name}
               for name in ("inverter", "mppt", "terminal")},
        }]}}

    assert "connection order" in repair._label_connection_problem(topology(1), topology(2), {"s1"})
    assert repair._label_connection_problem(
        topology(1), topology(1), {"s1"},
    ) is None


def test_connection_order_evidence_refresh_is_not_a_semantic_change():
    def topology(uid, value, evidence, status="confirmed"):
        return {"relations": {"string_connections": [{
            "string_uid": uid,
            "connection_order": {
                "status": status, "value": value, "evidence_uids": list(evidence),
            },
            **{name: {"status": "confirmed", "target_uid": name}
               for name in ("inverter", "mppt", "terminal")},
        }]}}

    before = topology("other", 3, ["old"])
    refreshed = topology("other", 3, ["new"])
    assert repair._label_connection_problem(before, refreshed, {"target"}) is None
    assert repair._connection_order_problem(before, refreshed, {"target"}) is None
    assert repair._connection_order_problem(
        topology("target", 2, ["old"]), topology("target", 3, ["new"]), {"target"},
    ) == "confirmed connection order changed for target"
    assert repair._connection_order_problem(
        topology("other", 3, ["old"]), topology("other", 2, ["new"]), {"target"},
    ) == "confirmed connection order changed for other"
    assert repair._connection_order_problem(
        topology("other", 3, ["old"], status="unresolved"),
        topology("other", 2, ["new"], status="confirmed"), {"target"},
    ) == "connection order changed"
    assert repair._connection_order_problem(
        topology("target", None, [], status="unresolved"),
        topology("target", 2, ["new"], status="confirmed"), {"target"},
    ) is None
