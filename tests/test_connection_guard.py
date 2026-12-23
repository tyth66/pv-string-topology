from unittest.mock import Mock

from pv_topology.contracts.access_order import survey_access
from test_association import drawing, inverter, solve


def test_unread_system_sheet_must_not_confirm_printed_number():
    snapshot, _ = drawing({"A": [["S02"], ["S01"]]})
    snapshot.topology["inverters"][0]["access_diagram"] = {
        "status": "pending", "basis": "系统图待调查", "evidence_uids": ["A"],
    }
    device = inverter("A", [[1], [2]])
    mapping = solve((snapshot, {}), device)
    assert [r["status"] for r in mapping["strings"].values()] == ["candidate", "candidate"]
    assert mapping["strings"]["A-1"]["candidates"][0]["stringNo"] == 1
    snapshot.topology["inverters"][0]["access_diagram"]["status"] = "absent"
    assert solve((snapshot, {}), device)["strings"]["A-1"]["stringNo"] == 2


def test_unclassified_original_prevents_fallback_in_old_snapshot():
    snapshot, _ = drawing({"A": [["S02", "S01"]]})
    snapshot.evidence["units"] = [{"decision": "pending"}]
    result = solve((snapshot, {}), inverter("A", [[1, 2]]))
    assert {r["status"] for r in result["strings"].values()} == {"candidate"}


def test_unread_access_page_blocks_fallback_without_overwriting_verified_positions():
    scope = dict(units=[dict(unit_id="u", signals={})],
                 decisions={"u": dict(decision="extract", roles=["access"])})
    drawing_source = Mock()
    drawing_source.observe.return_value = "e"
    inverters = [{}, {"access_diagram": {"status": "present"}}]
    survey_access(scope, drawing_source, inverters)
    assert [i["access_diagram"]["status"] for i in inverters] == ["pending", "present"]
    assert inverters[0]["access_diagram"]["evidence_uids"] == ["e"]
