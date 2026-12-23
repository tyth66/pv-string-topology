"""Acceptance diagnostics derived from saved booklet artifacts."""

from unittest.mock import Mock

from pv_agent import acceptance


def test_booklet_acceptance_keeps_missing_fields_locations_and_affected_strings(monkeypatch):
    topology = {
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
    artifacts = {
        "topology": topology,
        "units": {"units": []},
        "result": {"open_issues": 0},
    }
    store = Mock()
    store.read_artifact.side_effect = lambda _task, role: artifacts[role]
    monkeypatch.setattr(acceptance.confirmations, "load_document", lambda *_: {"batches": []})
    monkeypatch.setattr(acceptance, "prune_stale_relation_decisions", lambda doc, *a, **k: doc)
    monkeypatch.setattr(acceptance, "required_relation_decisions", lambda _: {
        ("series", "membership"), ("series", "order"),
        ("conn", "inverter"), ("conn", "mppt"), ("conn", "terminal"),
    })
    monkeypatch.setattr(acceptance, "unique_decisions", lambda _: {
        ("series", "membership"): {}, ("conn", "inverter"): {},
    })

    report = acceptance.booklet_acceptance(store, "task")

    assert report["required_fields"] == 5
    assert report["confirmed_fields"] == 2
    assert report["missing_fields"] == 3
    assert report["affected_strings"] == 1
    assert report["open_issues"] == 0
    assert report["recoverable"] is True
    assert report["missing"] == [{
        "unit_id": "P1",
        "label": "S01",
        "bbox": [0, 0, 10, 10],
        "fields": ["order", "mppt", "terminal"],
        "targets": ["series", "conn"],
    }]
