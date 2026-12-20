from pv_topology.tools.validation import _quality_metrics, _relation_blockers


def _topology(*, relations=True):
    topology = {
        "summary": {"module_count": 3, "assigned_module_count": 2},
        "modules": {
            "M1": {"string_id": "S1"},
            "M2": {"string_id": "S2"},
            "M3": {"string_id": None},
        },
        "strings": [
            {"string_id": "S1", "membership_reverse_status": "supported",
             "label_binding_status": "supported"},
            {"string_id": "S2", "membership_reverse_status": "ambiguous",
             "label_binding_status": "supported"},
        ],
    }
    if relations:
        topology["relations"] = {"series": [{
            "string_uid": "S1",
            "membership": {"status": "confirmed"},
            "label_binding_status": "supported",
            "order": {"status": "confirmed"},
        }]}
    return topology


def test_component_support_separates_assignment_from_reverse_evidence():
    metrics = _quality_metrics(_topology(), {}, [], {"total": 1, "classified": 1}, [])

    assert metrics["components"] == {
        "total": 3,
        "assigned": 2,
        "membership_supported": 1,
        "membership_unresolved": 2,
        "assigned_without_reverse_support": 1,
    }
    assert metrics["strings"]["total"] == 2
    assert metrics["strings"]["formal_total"] == 1
    assert metrics["strings"]["work_membership_supported"] == 1


def test_work_draft_counts_survive_structural_relation_gate():
    issues = [{"type": "duplicate_module_ownership", "status": "open"}]
    metrics = _quality_metrics(
        _topology(relations=False), {}, issues, {"total": 1, "classified": 1},
        _relation_blockers([], [], issues),
    )

    assert metrics["strings"]["total"] == 2
    assert metrics["strings"]["formal_total"] == 0
    assert metrics["strings"]["work_membership_supported"] == 1
    assert metrics["relation_compile"] == {
        "status": "blocked",
        "available": False,
        "work_string_count": 2,
        "formal_string_count": 0,
        "blocked_by": ["duplicate_module_ownership"],
    }
