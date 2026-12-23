"""Inferred labels preserve their code and status into station association."""

from types import SimpleNamespace

from pv_topology.contracts.association_drawing import drawing_rows
from pv_topology.contracts.station import _entities, _number_strings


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
    assert string["inferred_code"] == "N05ZC02"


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


def test_same_local_number_on_two_inverters_keeps_inferred_code_and_number():
    from test_association import drawing, inverter, solve

    snapshot, observations = drawing(
        {"A": [["S01", "S02"]], "B": [["S01", "S02"]]}, access=False,
    )
    rows = []
    for string in snapshot.topology["strings"]:
        inferred = string["uid"] == "A-2"
        string_id = string["original_code"] + "@" + string["uid"]
        rows.append({
            "string_id": string_id, "string_uid": string["uid"],
            "original_code": "S01" if inferred else string["original_code"],
            "label_text": "S01" if inferred else string["original_code"],
            "label_evidence": "from trace", "label_status": "inferred" if inferred else None,
            "source_refs": [{"id": string["evidence_uids"][0]}],
        })
    _modules, strings = _entities(
        {"modules": {}, "strings": rows},
        SimpleNamespace(observe=lambda reference, _description: reference["id"]),
    )
    _number_strings(strings, snapshot.topology["relations"]["string_connections"], [], print)
    inferred = strings["S02@A-2"]
    assert inferred["code"].startswith("STR-")
    assert inferred["inferred_code"] == "S02"
    assert inferred["original_code"] == "S01"
    assert inferred["label_status"] == "inferred"
    snapshot.topology["strings"] = list(strings.values())
    row = drawing_rows(snapshot, observations)[0]["A"]["A-2"]
    assert row["drawing_string_no"] == 2
    assert row["label_status"] == "inferred"
    mapping = solve(
        (snapshot, observations), inverter("A", [[1, 2]]), inverter("B", [[1, 2]]),
    )["strings"]["A-2"]
    assert mapping["status"] == "confirmed"
    assert mapping["method"] == "drawing_string_no"
    assert mapping["stringNo"] == 2
    assert mapping["label_status"] == "inferred"
