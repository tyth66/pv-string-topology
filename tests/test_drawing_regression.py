"""Drawing-only regression metrics keep the two electrical orders separate."""
import pytest
pytest.importorskip("opensandbox")

from pv_agent.drawing_regression import measure


def test_series_order_is_not_inverter_connection_order():
    result = dict(status="needs_correction", open_issues=2, unresolved_issues=1,
                  topology_summary=dict(string_count=3, module_count=12, assigned_module_count=11),
                  reverse_check=dict(membership_supported=2))
    topology = dict(relations=dict(
        series=[dict(order=dict(status=s)) for s in ("confirmed", "confirmed", "unresolved")],
        string_connections=[
            dict(inverter=dict(status="confirmed", target_uid="inv"),
                 connection_order=dict(status="confirmed", value=n)) for n in (1, True, None)
        ]))
    row = measure(result, topology)
    assert row["confirmed_series_orders"] == 2
    assert row["confirmed_connection_orders"] == 1
    assert row["membership_supported"] == 2
    assert row["assigned_module_count"] == 11
    assert row["status"] == "needs_correction"


def test_no_extractable_region_remains_unclassified():
    result = dict(status="needs_classification", open_issues=1, unresolved_issues=0,
                  topology_summary=dict(string_count=0, module_count=0, assigned_module_count=0),
                  reverse_check=dict(membership_supported=0))
    row = measure(result, {})
    assert row["status"] == "needs_classification"
    assert row["confirmed_connection_orders"] == 0
    result["topology_summary"]["string_count"] = 1
    with pytest.raises(ValueError, match="relation"):
        measure(result, {})


def test_blocked_draft_reports_work_membership_without_claiming_compiled_orders():
    result = dict(status="needs_classification", open_issues=1, unresolved_issues=0,
                  topology_summary=dict(string_count=1, module_count=2, assigned_module_count=2),
                  reverse_check=dict(membership_supported=1),
                  quality_metrics=dict(relation_compile=dict(status="blocked", blocked_by=["pending_units"],
                                                              work_string_count=1, formal_string_count=0)))
    draft = dict(strings=[dict(string_id="A")])
    row = measure(result, draft)
    assert row["membership_supported"] == 1
    assert row["relation_blockers"] == ["pending_units"]
    assert row["confirmed_series_orders"] == row["confirmed_connection_orders"] == 0
    with pytest.raises(ValueError, match="relation"):
        measure(result, {**draft, "relations": {"series": [], "string_connections": []}})
