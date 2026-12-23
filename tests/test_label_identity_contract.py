"""Inferred labels preserve their code and status into station association."""

from types import SimpleNamespace

from pv_topology.contracts.association_drawing import drawing_rows
from pv_topology.contracts.station import _entities


def test_station_entity_preserves_inferred_code_printed_code_and_status():
    work = {
        "modules": {},
        "strings": [{
            "string_id": "N05ZC02", "string_uid": "str-1", "original_code": "N04ZC02",
            "label_status": "inferred", "label_text": "N0 4ZC02",
            "label_evidence": "inferred from access table", "declared_module_count": 17,
            "source_refs": [{"unit_id": "P13", "page": 13, "bbox": [0, 0, 1, 1]}],
        }],
    }
    drawing = SimpleNamespace(observe=lambda _ref, _description: "ev1")

    _modules, strings = _entities(work, drawing)

    string = strings["N05ZC02"]
    assert string["code"] == "N05ZC02"
    assert string["original_code"] == "N04ZC02"
    assert string["label_status"] == "inferred"
    assert string["label_basis"] == "inferred from access table"


def test_association_drawing_row_uses_inferred_code_for_string_number():
    from test_association import drawing

    snapshot, observations = drawing({"N05": [["N05ZC02"]]})
    string = snapshot.topology["strings"][0]
    string.update(code="N05ZC02", original_code="N04ZC02", label_status="inferred")

    rows, _access, _series = drawing_rows(snapshot, observations)
    row = next(iter(next(iter(rows.values())).values()))

    assert row["drawing_string_no"] == 2
    assert row["original_code"] == "N04ZC02"
    assert row["label_status"] == "inferred"
