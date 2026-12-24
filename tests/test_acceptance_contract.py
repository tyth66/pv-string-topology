"""Domain acceptance summary counts and missing-field locations."""

from pv_topology.workflow import acceptance


def _topology():
    return {
        "system_inverters": [],
        "devices": {"inverters": [{"uid": "inv", "original_code": "I"}]},
        "strings": [{
            "string_id": "S01", "string_uid": "s",
            "source_ref": {"unit_id": "P1", "bbox": [0, 0, 10, 10]},
            "ordered_module_ids": [],
        }],
        "modules": {},
        "relations": {
            "series": [{
                "uid": "series", "string_uid": "s",
                "membership": {"status": "confirmed", "evidence_uids": ["e"]},
                "order": {"status": "confirmed", "evidence_uids": ["e"]},
            }],
            "string_connections": [{
                "uid": "conn", "string_uid": "s",
                "inverter": {"status": "confirmed", "target_uid": "inv"},
                "mppt": {"status": "unresolved", "target_uid": None},
                "terminal": {"status": "unresolved", "target_uid": None},
            }],
            "mppt_inverters": [],
            "terminal_mppts": [],
        },
        "source": {},
    }


def test_acceptance_report_separates_reviewed_confirmed_inferred_unresolved_and_missing(monkeypatch):
    topology = _topology()
    decisions = {
        ("series", "membership"): {"status": "confirmed", "target_object": "series", "field": "membership"},
        ("series", "order"): {"status": "inferred", "target_object": "series", "field": "order"},
        ("conn", "inverter"): {"status": "confirmed", "target_object": "conn", "field": "inverter"},
        ("conn", "mppt"): {"status": "unresolved", "target_object": "conn", "field": "mppt"},
    }
    monkeypatch.setattr(acceptance, "prune_stale_relation_decisions", lambda doc, *a, **k: doc)
    monkeypatch.setattr(acceptance, "unique_decisions", lambda doc: decisions)

    report = acceptance.acceptance_report(
        topology, {"units": []}, {"batches": []}, {"open_issues": 0},
    )

    assert report["required_fields"] == 5
    assert report["reviewed_fields"] == 4
    assert report["confirmed_fields"] == 2
    assert report["inferred_fields"] == 1
    assert report["unresolved_fields"] == 1
    assert report["missing_fields"] == 1
    assert report["review_complete"] is False
    assert report["affected_strings"] == 1
    assert report["open_issues"] == 0
    assert report["missing_group_count"] == 1
    assert report["missing"] == [{
        "unit_id": "P1",
        "label": "S01",
        "bbox": [0, 0, 10, 10],
        "fields": ["terminal"],
        "targets": ["conn"],
    }]


def test_acceptance_report_complete_and_partial_truncation_counts(monkeypatch):
    topology = _topology()
    decisions = {
        ("series", "membership"): {"status": "confirmed"},
        ("series", "order"): {"status": "confirmed"},
        ("conn", "inverter"): {"status": "confirmed"},
        ("conn", "mppt"): {"status": "confirmed"},
        ("conn", "terminal"): {"status": "confirmed"},
    }
    monkeypatch.setattr(acceptance, "prune_stale_relation_decisions", lambda doc, *a, **k: doc)
    monkeypatch.setattr(acceptance, "unique_decisions", lambda doc: decisions)
    complete = acceptance.acceptance_report(topology, {"units": []}, {"batches": []}, {"open_issues": 0})
    assert complete["review_complete"] is True
    assert complete["missing_fields"] == 0
    assert complete["confirmed_fields"] == 5
    assert complete["missing"] == []

    monkeypatch.setattr(acceptance, "unique_decisions", lambda doc: {
        ("series", "membership"): {"status": "confirmed"},
    })
    partial = acceptance.acceptance_report(
        topology, {"units": []}, {"batches": []}, {"open_issues": 2}, max_groups=0,
    )
    assert partial["reviewed_fields"] == 1
    assert partial["missing_fields"] == 4
    assert partial["missing_group_count"] == 1
    assert partial["missing"] == []
    assert partial["missing_truncated"] is True
    assert partial["open_issues"] == 2
    assert partial["review_complete"] is False


def test_display_label_shows_printed_code_for_inferred_string():
    inferred = {
        "string_id": "N05ZC02", "original_code": "N04ZC02",
        "label_status": "inferred", "route_id": "P13-R1-B",
    }
    observed = {"string_id": "N04ZC02", "original_code": "N04ZC02", "label_status": None}
    duplicate = {"string_id": "N04ZC02@P13-wire5304", "original_code": "N04ZC02", "label_status": None}

    assert acceptance.display_label(inferred) == "N04ZC02@P13-R1-B"
    assert acceptance.display_label(observed) == "N04ZC02"
    assert acceptance.display_label(duplicate) == "N04ZC02@P13-wire5304"


def test_relation_pages_observes_printed_code_not_inferred_code():
    topology = {
        "devices": {
            "inverters": [{"uid": "inv", "original_code": "N05"}],
            "mppts": [{"uid": "mp", "original_code": "MPPT1"}],
            "terminals": [{"uid": "term", "original_code": "PV02"}],
        },
        "system_inverters": [],
        "strings": [{
            "string_id": "N05ZC02", "string_uid": "s1", "original_code": "N04ZC02",
            "label_status": "inferred", "route_id": "P13-R1-B",
            "source_ref": {"unit_id": "P13", "bbox": [0, 0, 10, 10]},
            "ordered_module_ids": [],
        }],
        "modules": {},
        "relations": {
            "series": [{"uid": "ser", "string_uid": "s1", "module_uids": ["m"],
                        "ordered_module_uids": ["m"], "membership": {"status": "confirmed"}}],
            "string_connections": [{
                "uid": "conn", "string_uid": "s1",
                "inverter": {"status": "confirmed", "target_uid": "inv"},
                "mppt": {"status": "confirmed", "target_uid": "mp"},
                "terminal": {"status": "confirmed", "target_uid": "term"},
            }],
            "mppt_inverters": [], "terminal_mppts": [],
        },
        "source": {},
    }
    facts = next(facts for records in acceptance.relation_pages(topology).values()
                  for facts, _fields in records)
    assert facts[0] == "N04ZC02@P13-R1-B"


def test_wiring_without_system_sheet_reports_outstanding_relations():
    topology = _topology()
    del topology["system_inverters"]
    topology["source"] = {
        "regions": [{"region_id": "P2-R1", "unit_id": "P2"}],
        "mppt_inventory": [{"inverter_id": "I", "mppt": "MPPT1", "source_ref": {"region_id": "P2-R1"}}],
    }
    topology["devices"]["mppts"] = [{"uid": "mppt", "original_code": "MPPT1"}]
    topology["relations"]["mppt_inverters"] = [
        {"uid": "mp-inv", "source_uid": "mppt", "target": {"status": "confirmed", "target_uid": "inv"}}]
    report = acceptance.acceptance_report(topology, {"units": []}, {"batches": []}, {})
    assert report["missing_fields"] == 6
    assert [(row["label"], row["unit_id"]) for row in report["missing"]] == [("S01", "P1"), ("MPPT1", "P2")]
