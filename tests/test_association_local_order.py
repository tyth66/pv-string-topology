import pytest

from pv_topology.contracts.association import associate
from pv_topology.contracts.device_snapshot import read_devices
from pv_topology.contracts.snapshot import StationSnapshot


def _confirmed(target_uid):
    return dict(status="confirmed", target_uid=target_uid, candidates=[], method="observed",
                basis="原图", evidence_uids=["ev"], observed_code=None)


def _unresolved():
    return dict(status="unresolved", target_uid=None, candidates=[], method="reasoned",
                basis="图纸未决", evidence_uids=["ev"], observed_code=None)


def _station(rows):
    topology = dict(
        inverters=[dict(uid="inv", original_code="INV01", evidence_uids=["ev"],
                        access_diagram=dict(status="present"))],
        mppts=[dict(uid=f"inv-m{number}", original_code=f"MPPT{number}", evidence_uids=["ev"])
               for number in sorted({row["mppt"] for row in rows if row["mppt"] is not None})],
        terminals=[],
        strings=[dict(uid=row["uid"], original_code=row["uid"], evidence_uids=["ev"]) for row in rows],
        modules=[dict(uid=f"M-{row['uid']}") for row in rows],
        relations=dict(
            terminal_mppts=[],
            mppt_inverters=[dict(uid=f"rel-inv-m{number}", source_uid=f"inv-m{number}",
                                 target=_confirmed("inv"))
                            for number in sorted({row["mppt"] for row in rows if row["mppt"] is not None})],
            string_connections=[],
            series=[dict(string_uid=row["uid"], module_uids=[f"M-{row['uid']}"],
                         membership=dict(status="confirmed", evidence_uids=["ev"])) for row in rows],
        ),
    )
    for row in rows:
        mppt = _confirmed(f"inv-m{row['mppt']}") if row["mppt"] is not None else _unresolved()
        link = dict(string_uid=row["uid"], inverter=_confirmed("inv"), mppt=mppt, terminal=_unresolved())
        if row["order"] is not None:
            link["connection_order"] = dict(status="confirmed", value=row["order"],
                                              basis="接入表", evidence_uids=["ev"])
        topology["relations"]["string_connections"].append(link)
    return StationSnapshot(topology, dict(evidence=[dict(uid="ev")], units=[]),
                           dict(issues=[]), dict(status="completed"))


def _devices(mppts):
    raw = dict(id="A", name="INV01", mppts=[dict(
        id=f"A-m{mppt_no}", mpptNo=mppt_no,
        strings=[dict(id=uid, stringNo=string_no, isMain=active, componentCount=1)
                 for uid, string_no, active in strings],
    ) for mppt_no, strings in mppts])
    payload = dict(plant_id="1", result=dict(code=200, message="success", data=dict(
        ref_plant_id="1", electrical_structure=dict(plantId="1", version="1", inverters=[raw]),
    )))
    return read_devices(payload, "1")


def test_unrelated_order_gap_keeps_independent_mppt_rank_and_ignores_stopped_port():
    rows = [
        dict(uid="s1", mppt=1, order=1),
        dict(uid="s2", mppt=1, order=2),
        dict(uid="s3", mppt=1, order=None),
        dict(uid="s4", mppt=2, order=4),
    ]
    devices = _devices([
        (1, [("A-s1", 1, True), ("A-stopped", 2, False)]),
        (2, [("A-s4", 4, True)]),
    ])

    mapping = associate(_station(rows), devices, drawing_version="v1")

    assert mapping["strings"]["s1"]["status"] == "confirmed"
    assert mapping["strings"]["s1"]["device_string_id"] == "A-s1"
    assert mapping["strings"]["s4"]["status"] == "confirmed"
    assert mapping["strings"]["s4"]["device_string_id"] == "A-s4"
    assert mapping["strings"]["s4"]["method"] == "mppt_connection_order"
    assert mapping["strings"]["s2"]["status"] == "unmatched"
    assert mapping["strings"]["s3"]["status"] == "unmatched"
    assert "A-stopped" not in mapping["summary"]["candidate_device_strings"]


def test_same_mppt_missing_order_does_not_confirm_order_across_ambiguous_slot():
    rows = [
        dict(uid="s1", mppt=1, order=1),
        dict(uid="s2", mppt=None, order=2),
        dict(uid="s3", mppt=1, order=3),
    ]
    devices = _devices([(1, [("A-s1", 1, True), ("A-s2", 2, True)])])

    mapping = associate(_station(rows), devices, drawing_version="v1")

    assert mapping["strings"]["s1"]["status"] == "confirmed"
    assert mapping["strings"]["s3"]["status"] == "candidate"
    assert [path["device_string_id"] for path in mapping["strings"]["s3"]["candidates"]] == ["A-s2"]


def test_unknown_order_with_same_mppt_blocks_later_local_rank():
    rows = [
        dict(uid="s1", mppt=1, order=1),
        dict(uid="s3", mppt=1, order=3),
        dict(uid="u1", mppt=1, order=None),
        dict(uid="u2", mppt=2, order=None),
    ]
    devices = _devices([
        (1, [("A-s1", 1, True), ("A-s2", 2, True)]),
        (2, [("A-s3", 3, True)]),
    ])

    mapping = associate(_station(rows), devices, drawing_version="v1")

    assert mapping["strings"]["s1"]["status"] == "confirmed"
    assert mapping["strings"]["s3"]["status"] == "candidate"
    assert [path["device_string_id"] for path in mapping["strings"]["s3"]["candidates"]] == ["A-s2"]


def test_duplicate_connection_order_is_rejected_as_conflict():
    rows = [
        dict(uid="s1", mppt=1, order=1),
        dict(uid="s2", mppt=2, order=1),
    ]
    devices = _devices([
        (1, [("A-s1", 1, True)]),
        (2, [("A-s2", 2, True)]),
    ])

    with pytest.raises(ValueError, match="Duplicate connection order on inverter"):
        associate(_station(rows), devices, drawing_version="v1")
