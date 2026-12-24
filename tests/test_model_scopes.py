"""Evidence-backed association must never pick an arbitrary permutation."""

import pytest

from pv_topology.contracts.association import associate, validate_mapping
from pv_topology.contracts.device_snapshot import read_devices
from test_association import drawing, inverter
from test_device_snapshot import _payload


@pytest.fixture
def survey():
    snapshot, observations = drawing({"A": [["1", "2"], ["3"]], "B": [["1"], ["2", "3"]],
                                      "C": [["1"], ["2", "3"]]})
    observations["inverter_models"] = {}
    for ref in snapshot.evidence["evidence"]:
        ref["unit_uid"] = "page"
    for inv in snapshot.topology["inverters"]:
        key = inv["uid"]
        inv["access_diagram"] = {"status": "present"}
        observations["inverter_models"][key] = dict(model="MAX 110KTL3-X LV", unit_uid="page", evidence_uid=key)
        for number in (1, 2):
            for port in (1, 2):
                uid = f"{key}-{number}-{port}"
                used = number == (1 if key == "A" else 2) or port == 1
                snapshot.topology["terminals"].append(dict(uid=uid, usage_status="used" if used else "unused"))
                target = dict(status="confirmed", target_uid=f"{key}-MPPT{number}", evidence_uids=[key])
                snapshot.topology["relations"]["terminal_mppts"].append(dict(source_uid=uid, target=target))
    devices = [inverter("X", [[1, -2], [3, 4]]), inverter("Y", [[1, 2], [-3, 4]]), inverter("Z", [[1, -2], [3, 4]])]
    for inv in devices:
        inv["model"] = "MAX 110KTL3-X2 LV"
    return snapshot, observations, devices


def solve(snapshot, observations, devices):
    inventory = read_devices(_payload(devices), "819")
    mapping = associate(snapshot, inventory, drawing_version="v1", observations=observations)
    validate_mapping(mapping, snapshot, inventory)
    return mapping


def test_occupied_inputs_and_models_resolve_only_unique_profiles(survey):
    snapshot, observations, devices = survey
    mapping = solve(*survey)
    assert mapping == solve(snapshot, observations, devices[::-1])
    assert mapping["inverters"]["A"]["device_inverter_id"] == "Y"
    assert mapping["inverters"]["A"]["method"] == "inferred"
    assert "110KTL3-X2" in mapping["inverters"]["A"]["basis"]
    assert mapping["strings"]["A-3"]["stringNo"] == 4
    assert mapping["summary"]["attached_modules"] == 3
    assert mapping["groups"][0]["drawing_uids"] == ["B", "C"]
    for key in ("B", "C"):
        assert mapping["inverters"][key]["candidates"] == ["X", "Z"]
        assert not mapping["strings"][key + "-1"]["module_uids"]


@pytest.mark.parametrize("change", ["incomplete", "idle", "capacity", "usage", "voltage", "no_model", "absent"])
def test_unclosed_series_does_not_bind_even_the_unique_profile(survey, change):
    snapshot, observations, devices = survey
    if change == "incomplete":
        del observations["inverter_models"]["B"]
    elif change == "idle":
        devices[0]["mppts"][0]["strings"][1]["isMain"] = True
    elif change == "capacity":
        devices[0]["mppts"][0]["strings"].pop()
    elif change == "usage":
        snapshot.topology["terminals"][-1]["usage_status"] = "unknown"
    elif change == "voltage":
        devices[0]["model"] = "MAX 110KTL3-X2 HV"
    elif change == "no_model":
        del devices[0]["model"]
    elif change == "absent":
        snapshot.topology["inverters"][1]["access_diagram"]["status"] = "absent"
    assert solve(*survey)["summary"]["attached_modules"] == 0


def test_unrelated_evidence_cannot_authorize_identity(survey):
    survey[1]["inverter_models"]["A"]["evidence_uid"] = "C"
    with pytest.raises(ValueError, match="evidence"):
        solve(*survey)
