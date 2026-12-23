from copy import deepcopy

from pv_topology.workflow.query import (
    STRING_DETAIL_BUDGET,
    STRINGS_PAGE_BUDGET,
    filter_topology,
    json_size,
    paged_strings,
    string_detail,
)


def _target(target_uid=None, candidates=()):
    return {
        "status": "confirmed" if target_uid else "unresolved",
        "target_uid": target_uid,
        "candidates": list(candidates),
        "evidence_uids": [],
    }


def _device(uid, code):
    return {"uid": uid, "code": code, "original_code": code, "evidence_uids": []}


def _topology():
    strings = [
        {
            "string_id": "S1", "string_uid": "str_s1", "group_id": "INV1",
            "region_id": "R1", "route_id": "route-1", "label_text": "S1",
            "member_ids": ["M1"], "ordered_module_ids": ["M1"],
            "evidence_status": {"membership": "confirmed", "order": "confirmed"},
        },
        {
            "string_id": "S2", "string_uid": "str_s2", "group_id": "INV2",
            "region_id": "R2", "route_id": "route-2", "label_text": "S2",
            "member_ids": ["M2"], "ordered_module_ids": ["M2"],
            "evidence_status": {"membership": "confirmed", "order": "confirmed"},
        },
    ]
    return {
        "source": {"regions": [{"region_id": "R1"}, {"region_id": "R2"}]},
        "summary": {"string_count": 2},
        "modules": {
            "M1": {"module_id": "M1", "source_ref": {"region_id": "R1"}},
            "M2": {"module_id": "M2", "source_ref": {"region_id": "R2"}},
        },
        "labels": [{"string_id": "S1", "source_ref": {"region_id": "R1"}}],
        "strings": strings,
        "connection_observations": [
            {"string_id": "S1", "inverter_id": "INV1", "source_ref": {"region_id": "R1"}},
            {"string_id": "S2", "inverter_id": "INV2", "source_ref": {"region_id": "R2"}},
        ],
        "unresolved": [],
        "original_paths": [{"edges": [["M1", "M2"]]}],
        "system_inverters": [
            {"inverter_id": "INV1", "source_refs": [{"region_id": "R1"}]},
            {"inverter_id": "INV2", "source_refs": [{"region_id": "R2"}]},
            {"inverter_id": "INV3", "source_refs": [{"region_id": "R3"}]},
        ],
        "cad_grids": [
            {"unit_id": "L1", "group": "INV1", "bound_strings": ["str_s1"]},
            {"unit_id": "L1", "group": "INV2", "bound_strings": ["str_s2"]},
            {"unit_id": "L1", "group": "INV3", "bound_strings": ["str_s3"]},
        ],
        "devices": {
            "inverters": [_device("inv_1", "INV1"), _device("inv_2", "INV2")],
            "mppts": [],
            "terminals": [],
        },
        "relations": {
            "series": [
                {"uid": "series_1", "string_uid": "str_s1", "module_uids": ["M1"],
                 "ordered_module_uids": ["M1"]},
                {"uid": "series_2", "string_uid": "str_s2", "module_uids": ["M2"],
                 "ordered_module_uids": ["M2"]},
            ],
            "string_connections": [
                {
                    "uid": "connection_1", "string_uid": "str_s1",
                    "inverter": _target("inv_1"), "mppt": _target(), "terminal": _target(),
                    "connection_order": {"status": "confirmed", "value": 3, "evidence_uids": []},
                },
                {
                    "uid": "connection_2", "string_uid": "str_s2",
                    "inverter": _target("inv_2"), "mppt": _target(), "terminal": _target(),
                },
            ],
            "terminal_mppts": [],
            "mppt_inverters": [],
        },
    }


def test_filter_topology_keeps_only_relevant_station_context():
    topology = _topology()
    original = deepcopy(topology)

    detail = filter_topology(topology, "S1")

    assert [row["inverter_id"] for row in detail["system_inverters"]] == ["INV1"]
    assert [row["bound_strings"] for row in detail["cad_grids"]] == [["str_s1"]]
    assert topology == original


def test_paged_string_records_expose_confirmation_uids_and_connection_order():
    topology = _topology()
    topology["devices"]["mppts"] = [
        _device("mppt_1", "MPPT1"), _device("mppt_2", "MPPT2"), _device("mppt_3", "MPPT3")
    ]
    topology["devices"]["terminals"] = [_device("terminal_1", "PV1")]
    first, second = topology["relations"]["string_connections"]
    first.update(
        mppt=_target("mppt_1"),
        terminal=_target("terminal_1"),
        connection_order={"status": "confirmed", "value": 3, "evidence_uids": []},
    )
    second.update(
        mppt=_target(candidates=("mppt_2", "mppt_3")),
        connection_order={"status": "unresolved", "evidence_uids": []},
    )
    topology["relations"]["terminal_mppts"] = [
        {"uid": "terminal_mppt_1", "source_uid": "terminal_1", "target": _target("mppt_1")}
    ]
    topology["relations"]["mppt_inverters"] = [
        {"uid": "mppt_inverter_1", "source_uid": "mppt_1", "target": _target("inv_1")},
        {"uid": "mppt_inverter_2", "source_uid": "mppt_2", "target": _target("inv_1")},
        {"uid": "mppt_inverter_3", "source_uid": "mppt_3", "target": _target("inv_2")},
    ]

    reply = paged_strings(topology, 1)
    records = {row["string_id"]: row for row in reply["records"]}

    assert json_size(reply) <= STRINGS_PAGE_BUDGET
    assert {
        key: records["S1"][key]
        for key in ("series_uid", "connection_uid", "terminal_mppt_uid", "mppt_inverter_uid",
                    "connection_order", "connection_order_status")
    } == {
        "series_uid": "series_1",
        "connection_uid": "connection_1",
        "terminal_mppt_uid": "terminal_mppt_1",
        "mppt_inverter_uid": "mppt_inverter_1",
        "connection_order": 3,
        "connection_order_status": "confirmed",
    }
    assert records["S2"]["mppt_inverter_uids"] == ["mppt_inverter_2", "mppt_inverter_3"]
    assert "mppt_inverter_uid" not in records["S2"]
    assert records["S2"]["connection_order_status"] == "unresolved"


def test_string_detail_filters_station_context_and_pages_modules_without_dropping_evidence():
    topology = _topology()
    string = topology["strings"][0]
    modules = {}
    for index in range(90):
        module_id = f"M1-{index:03d}"
        modules[module_id] = {
            "module_id": module_id,
            "source_ref": {"region_id": "R1", "page": 1},
            "geometry": [[index, 0], [index + 1, 0], [index + 1, 1], [index, 1]],
            "evidence": f"module-{index}:" + "x" * 360,
        }
    string["member_ids"] = list(modules)
    string["ordered_module_ids"] = list(modules)
    topology["modules"] = modules
    topology["original_paths"] = [{"edges": [["M1-000", "M1-001"]]}]
    topology["system_inverters"].extend(
        {"inverter_id": f"OTHER-{index}", "padding": "i" * 400} for index in range(120)
    )
    topology["cad_grids"].extend(
        {"unit_id": "L2", "group": f"OTHER-{index}", "bound_strings": [f"other-{index}"],
         "padding": "g" * 400}
        for index in range(120)
    )
    original = deepcopy(topology)

    first = string_detail(topology, "topology", "S1", None)

    assert first["projection"] == "string_modules"
    assert first["pages"] > 1
    assert "detail_scope" not in first
    assert first["labels"]
    assert first["original_paths"]
    assert first["connection_observations"]
    assert [row["inverter_id"] for row in first["system_inverters"]] == ["INV1"]
    assert [row["bound_strings"] for row in first["cad_grids"]] == [["str_s1"]]
    recovered = {}
    for page in range(1, first["pages"] + 1):
        reply = string_detail(topology, "topology", "S1", page)
        assert json_size(reply) <= STRING_DETAIL_BUDGET
        recovered.update(reply["modules"])
    assert recovered == modules
    assert topology == original


def test_oversized_candidate_evidence_uses_station_reference_and_pages_modules():
    topology = _topology()
    topology["modules"] = {
        f"M1-{index}": {
            "module_id": f"M1-{index}", "source_ref": {"region_id": "R1"},
            "evidence": "m" * 5_000,
        }
        for index in range(12)
    }
    topology["strings"] = [topology["strings"][0]]
    topology["strings"][0]["member_ids"] = list(topology["modules"])
    topology["strings"][0]["ordered_module_ids"] = list(topology["modules"])
    topology["devices"]["mppts"] = [_device(f"mppt_{index}", f"MPPT{index}") for index in range(10)]
    for index, device in enumerate(topology["devices"]["mppts"]):
        device["access_diagram"] = {
            "status": "present", "basis": "original table",
            "evidence_uids": [f"ev_{index:02d}_{item:03d}" for item in range(240)],
        }
    topology["devices"]["inverters"] = [_device(f"inv_{index}", f"INV{index}") for index in range(10)]
    topology["relations"]["string_connections"] = [{
        "uid": "connection_1", "string_uid": "str_s1",
        "inverter": _target(candidates=tuple(f"inv_{i}" for i in range(10))),
        "mppt": _target(candidates=tuple(f"mppt_{i}" for i in range(10))),
        "terminal": _target(),
    }]
    topology["relations"]["series"] = topology["relations"]["series"][:1]
    topology["relations"]["mppt_inverters"] = [
        {"uid": f"mppt_inverter_{index}", "source_uid": f"mppt_{index}",
         "target": _target(f"inv_{index}")}
        for index in range(10)
    ]
    original = deepcopy(topology)

    first = string_detail(topology, "topology", "S1", None)

    assert first["detail_scope"] == "station_relations"
    assert first["source_scope"] == "string_refs"
    assert first["pages"] > 1
    assert json_size(first) <= STRING_DETAIL_BUDGET
    assert all("evidence_uids" not in device for device in first["devices"]["mppts"])
    assert {row["target"]["target_uid"] for row in first["relations"]["mppt_inverters"]} == {
        f"inv_{index}" for index in range(10)
    }
    recovered = {}
    for page in range(1, first["pages"] + 1):
        reply = string_detail(topology, "topology", "S1", page)
        assert json_size(reply) <= STRING_DETAIL_BUDGET
        recovered.update(reply["modules"])
    assert recovered == topology["modules"]
    assert topology == original
