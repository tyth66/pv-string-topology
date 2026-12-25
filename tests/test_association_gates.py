"""Association gates keep independently unverified members off device strings."""
from copy import deepcopy
import json

import pytest

from pv_topology.contracts.association import (
    associate, lookup_module, project, project_space, validate_mapping,
)
from pv_topology.contracts.drawing import uid
from test_association import _payload, drawing, inverter, read_devices


def _devices(*items):
    return read_devices(_payload(list(items)), "819")


def _support_membership(series, *, order="not_checked"):
    series["membership_reverse_status"] = "supported"
    series["source_checks"] = {"membership": "supported", "order": order}
    series["order"] = dict(status="unresolved", evidence_uids=series["membership"]["evidence_uids"],
                            basis="原图未能确定方向", method="reasoned")


def _unverify_membership(series, *, reverse=None, check="not_checked"):
    if reverse is not None:
        series["membership_reverse_status"] = reverse
    series["source_checks"] = {"membership": check, "order": "not_checked"}


def test_supported_membership_attaches_the_set_when_order_is_not_checked():
    snapshot, observations = drawing({"INV06": [["S01", "S02"]]})
    for series in snapshot.topology["relations"]["series"]:
        _support_membership(series)
    devices = _devices(inverter("INV06", [[1, 2]]))

    mapping = associate(snapshot, devices, drawing_version="v1", observations=observations)
    validate_mapping(mapping, snapshot, devices)
    assert mapping["status"] == "completed"
    assert all(row["membership_status"] == "confirmed" for row in mapping["strings"].values())
    assert all(row["effective_component_count"] == 1 for row in mapping["strings"].values())
    assert all(row["module_uids"] for row in mapping["strings"].values())

    ports = project(json.loads(json.dumps(mapping)), snapshot, devices)["inverters"][0]["mppts"][0]["strings"]
    assert all(row["association"]["module_uids"] for row in ports)


@pytest.mark.parametrize(("reverse", "check"), [
    ("insufficient", "unresolved"),
    (None, "not_checked"),
    (None, "contradicted"),
])
def test_explicitly_unverified_membership_keeps_device_identity_without_components(reverse, check):
    snapshot, observations = drawing({"INV06": [["S01", "S02"]]})
    first, second = snapshot.topology["relations"]["series"]
    _unverify_membership(first, reverse=reverse, check=check)
    _support_membership(second)
    devices = _devices(inverter("INV06", [[1, 2]]))

    mapping = associate(snapshot, devices, drawing_version="v1", observations=observations)
    validate_mapping(mapping, snapshot, devices)
    by_label = {row["drawing_string_no"]: row for row in mapping["strings"].values()}
    unverified = by_label[1]
    assert unverified["status"] == "confirmed" and unverified["device_string_id"] is not None
    assert unverified["membership_status"] == "unresolved"
    assert unverified["module_uids"] is None
    assert unverified["effective_component_count"] is None
    assert unverified["count_basis"] == "membership_unresolved"
    assert "component_ids_by_module_uid" not in unverified
    assert by_label[2]["module_uids"] and by_label[2]["effective_component_count"] == 1
    assert mapping["status"] == "completed_with_unresolved"
    assert mapping["summary"]["attached_modules"] == 1

    ports = project(json.loads(json.dumps(mapping)), snapshot, devices)["inverters"][0]["mppts"][0]["strings"]
    projected = {row["stringNo"]: row["association"] for row in ports}
    assert projected[1]["status"] == "confirmed"
    assert projected[1]["membership_status"] == "unresolved"
    assert projected[1]["module_uids"] is None
    assert projected[1]["count_basis"] == "membership_unresolved"
    assert projected[2]["module_uids"] == second["module_uids"]


@pytest.mark.parametrize(("reverse", "check", "attached", "basis", "effective"), [
    ("supported", "supported", True, "drawing_corrected", 1),
    (None, None, True, "conflict", None),
    ("insufficient", "unresolved", False, "membership_unresolved", None),
    (None, "not_checked", False, "membership_unresolved", None),
    ("supported", "not_checked", False, "membership_unresolved", None),
])
def test_count_correction_requires_verified_membership(reverse, check, attached, basis, effective):
    snapshot, observations = drawing({"INV06": [["S01"]]})
    series = snapshot.topology["relations"]["series"][0]
    if check is not None:
        _unverify_membership(series, reverse=reverse, check=check)
        if reverse == "supported":
            series["membership_reverse_status"] = "supported"
    inv = inverter("INV06", [[1]])
    inv["mppts"][0]["strings"][0]["componentCount"] = 12
    devices = _devices(inv)

    mapping = associate(snapshot, devices, drawing_version="v1", observations=observations)
    row = mapping["strings"]["INV06-1"]
    assert row["device_string_id"] == "INV06-s1"
    assert row["count_basis"] == basis
    assert row["effective_component_count"] == effective
    assert bool(row["module_uids"]) is attached
    validate_mapping(mapping, snapshot, devices)


def test_equivalence_group_preserves_only_reliable_drawing_sets_and_never_binds_devices():
    snapshot, observations = drawing({"A": [["S01", "S02", "S03"]]})
    observations["orders"] = observations["orders"][:1]
    observations["string_scopes"] = [dict(
        drawing_uids=["A-2", "A-3"], device_ids=["A-s2", "A-s3"],
        basis="MPPT1其余两串完整", evidence_uids=["ev-A-2", "ev-A-3"],
    )]
    first, second, third = snapshot.topology["relations"]["series"]
    _support_membership(first)
    _support_membership(second)
    _unverify_membership(third, check="not_checked")
    devices = _devices(inverter("A", [[1, 2, 3]]))

    mapping = associate(snapshot, devices, drawing_version="v1", observations=observations)
    validate_mapping(mapping, snapshot, devices)
    assert mapping["strings"]["A-2"]["status"] == "candidate"
    assert mapping["strings"]["A-2"]["module_uids"] is None
    group = next(item for item in mapping["groups"] if item["kind"] == "string")
    assert group["members_by_drawing_uid"] == {"A-2": second["module_uids"], "A-3": None}

    mppt = project(json.loads(json.dumps(mapping)), snapshot, devices)["inverters"][0]["mppts"][0]
    assert mppt["equivalence_groups"][0]["members_by_drawing_uid"] == {
        "A-2": second["module_uids"], "A-3": None,
    }
    assert all(row["association"]["module_uids"] is None for row in mppt["strings"][1:])


def test_mapping_and_device_free_projections_reject_tampered_membership():
    snapshot, observations = drawing({"INV06": [["S01"]]})
    series = snapshot.topology["relations"]["series"][0]
    _unverify_membership(series, check="not_checked")
    devices = _devices(inverter("INV06", [[1]]))
    mapping = associate(snapshot, devices, drawing_version="v1", observations=observations)

    module_uid = series["module_uids"][0]
    view = project_space(mapping, snapshot)["modules"][module_uid]
    assert view["association_status"] == "unmatched"
    assert view["drawing_string_uid"] is None and view["device_string_id"] is None
    assert lookup_module(mapping, snapshot, module_uid)["status"] == "unmatched"

    tampered = deepcopy(mapping)
    row = tampered["strings"]["INV06-1"]
    row.update(module_uids=list(series["module_uids"]), membership_status="confirmed",
               component_ids_by_module_uid={}, drawing_component_count=1,
               count_basis="matched", effective_component_count=1)
    with pytest.raises(ValueError):
        validate_mapping(tampered, snapshot, devices)
    with pytest.raises(ValueError):
        project(tampered, snapshot, devices)

    rehashed = deepcopy(tampered)
    rehashed["mapping_id"] = uid("mapping", {k: v for k, v in rehashed.items() if k != "mapping_id"})
    with pytest.raises(ValueError):
        project_space(rehashed, snapshot)
    with pytest.raises(ValueError):
        lookup_module(rehashed, snapshot, module_uid)


def test_legacy_snapshot_stays_readable_without_gaining_count_correction_trust():
    snapshot, observations = drawing({"INV06": [["S01"]]})
    series = snapshot.topology["relations"]["series"][0]
    assert "membership_reverse_status" not in series and "source_checks" not in series
    inv = inverter("INV06", [[1]])
    inv["mppts"][0]["strings"][0]["componentCount"] = 12
    devices = _devices(inv)

    mapping = associate(snapshot, devices, drawing_version="v1", observations=observations)
    validate_mapping(mapping, snapshot, devices)
    row = mapping["strings"]["INV06-1"]
    assert row["device_string_id"] == "INV06-s1"
    assert row["module_uids"] == series["module_uids"]
    assert row["count_basis"] == "conflict" and row["effective_component_count"] is None
    assert mapping["status"] == "completed_with_unresolved"


def test_device_update_cannot_turn_unverified_membership_into_a_binding():
    snapshot, observations = drawing({"INV06": [["S01"]]})
    _unverify_membership(snapshot.topology["relations"]["series"][0], check="not_checked")
    before = inverter("INV06", [[1]])
    before["mppts"][0]["strings"][0]["componentCount"] = 12
    before_devices = _devices(before)
    mapping = associate(snapshot, before_devices, drawing_version="v1", observations=observations)

    after_devices = _devices(inverter("INV06", [[1]]))
    assert after_devices.version != before_devices.version
    updated = associate(snapshot, after_devices, drawing_version="v1", observations=observations)
    row = updated["strings"]["INV06-1"]
    assert row["status"] == "confirmed" and row["device_string_id"] == "INV06-s1"
    assert row["membership_status"] == "unresolved"
    assert row["module_uids"] is None and row["effective_component_count"] is None
    assert row["count_basis"] == "membership_unresolved"
    with pytest.raises(ValueError):
        project(mapping, snapshot, after_devices)
