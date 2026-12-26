from copy import deepcopy
import itertools
import json

from hypothesis import given, settings
import hypothesis.strategies as st
import pytest

from pv_topology.contracts.association import (
    _associate,
    associate,
    association_reasons,
    lookup_module,
    project,
    project_space,
    validate_mapping,
)
from pv_topology.contracts.association_drawing import drawing_discrepancy, drawing_rows
from pv_topology.contracts.association_identity import _perfect_edges, inverter_choices
from pv_topology.contracts.association_scopes import inverter_scopes
from pv_topology.contracts.device_snapshot import ranked_strings, read_devices
from pv_topology.contracts.drawing import uid
from pv_topology.contracts.fact_revision import FactParent
from pv_topology.contracts.facts import facts_digest
from test_association import drawing
from test_device_snapshot import _payload


def _devices(inverters):
    return read_devices(_payload(inverters), "819")


def _inverter(identifier, name, tracks, *, active=None):
    active = active or {}
    return dict(
        id=identifier,
        sn=f"SN-{identifier}",
        name=name,
        model="M-100",
        mppts=[
            dict(
                id=f"{identifier}-m{number}",
                mpptNo=number,
                strings=[
                    dict(
                        id=string,
                        stringNo=string_no,
                        isMain=active.get(string, True),
                        componentCount=1,
                    )
                    for string_no, string in strings
                ],
            )
            for number, strings in enumerate(tracks, 1)
        ],
    )


def _rehash(mapping):
    mapping["mapping_id"] = uid("mapping", {k: v for k, v in mapping.items() if k != "mapping_id"})
    return mapping


def _unverify_membership(series):
    series["membership_reverse_status"] = "not_checked"
    series["source_checks"] = {"membership": "not_checked"}


def test_source_checks_gate_drawing_ownership_without_breaking_legacy_snapshots():
    snapshot, observations = drawing({"INV06": [["S01"]]}, access=False)
    devices = _devices([_inverter("A", "6号逆变器", [[(1, "A-s1")]])])

    legacy = associate(snapshot, devices, drawing_version="v1", observations=observations)
    assert legacy["strings"]["INV06-1"]["status"] == "confirmed"

    link = snapshot.topology["relations"]["string_connections"][0]
    link["source_checks"] = {"inverter": "not_checked", "mppt": "not_checked", "terminal": "not_checked"}
    unverified = associate(snapshot, devices, drawing_version="v1", observations=observations)
    row = unverified["strings"]["INV06-1"]
    assert row["status"] == "candidate" and row["device_string_id"] is None
    assert row["module_uids"] is None
    assert [path["device_string_id"] for path in row["candidates"]] == ["A-s1"]

    link["source_checks"]["inverter"] = "supported"
    supported = associate(snapshot, devices, drawing_version="v1", observations=observations)
    assert supported["strings"]["INV06-1"]["status"] == "confirmed"
    assert supported["strings"]["INV06-1"]["device_string_id"] == "A-s1"


def test_device_name_with_own_serial_requires_closed_equipment_scope_and_preserves_policy2():
    snapshot, _ = drawing({"N06": [["S01"]], "N07": [["S01"]]}, access=False)
    devices = [
        _inverter("B", "N7号逆变器-SN-B", [[(1, "B-s1")]]),
        _inverter("A", "N06逆变器-SN-A", [[(1, "A-s1")]]),
    ]
    inventory = _devices(devices)
    previous = _associate(snapshot, inventory, drawing_version="v1", policy_version=2)
    assert previous["summary"]["confirmed_strings"] == 0
    validate_mapping(previous, snapshot, inventory)

    mapping = associate(snapshot, inventory, drawing_version="v1")
    assert mapping["summary"]["attached_modules"] == 2
    assert mapping["strings"]["N06-1"]["device_string_id"] == "A-s1"
    assert mapping["strings"]["N07-1"]["device_string_id"] == "B-s1"
    assert mapping["inverters"]["N07"]["method"] == "inferred"
    validate_mapping(mapping, snapshot, inventory)
    assert associate(snapshot, _devices(list(reversed(devices))), drawing_version="v1") == mapping

    for other in [
        dict(devices[1], sn="other"),
        dict(devices[1], sn=""),
        dict(devices[1], name="N06逆变器-unknown-SN-A"),
        _inverter("A", "N06逆变器-SN-A", [[(1, "A-s1"), (2, "A-s2")]]),
    ]:
        result = associate(snapshot, _devices([devices[0], other]), drawing_version="v1")
        assert result["strings"]["N06-1"]["module_uids"] is None
    duplicate = _inverter("C", "N6逆变器-SN-C", [[(1, "C-s1")]])
    result = associate(snapshot, _devices([*devices, duplicate]), drawing_version="v1")
    assert result["inverters"]["N06"]["status"] == "candidate"
    snapshot.topology["relations"]["string_connections"][0]["source_checks"] = {"inverter": "not_checked"}
    assert associate(snapshot, inventory, drawing_version="v1")["strings"]["N06-1"]["module_uids"] is None


def test_number_alias_closes_only_with_one_device_and_exact_active_count():
    snapshot, _ = drawing({"N13": [["S01", "S02"]]}, access=False)
    two = _devices([_inverter("A", "13号逆变器", [[(1, "A-s1"), (2, "A-s2")]] )])
    mapping = associate(snapshot, two, drawing_version="v1")
    assert mapping["inverters"]["N13"]["status"] == "confirmed"
    assert mapping["inverters"]["N13"]["method"] == "inferred"
    assert all(row["status"] == "confirmed" for row in mapping["strings"].values())

    wrong_prefix = _devices([_inverter("A", "130号逆变器", [[(1, "A-s1"), (2, "A-s2")]] )])
    rejected = associate(snapshot, wrong_prefix, drawing_version="v1")
    assert rejected["inverters"]["N13"]["status"] == "candidate"
    assert rejected["inverters"]["N13"]["candidates"] == ["A"]

    three = _devices([
        _inverter("A", "13号逆变器", [[(1, "A-s1"), (2, "A-s2"), (3, "A-s3")]] ),
    ])
    count_rejected = associate(snapshot, three, drawing_version="v1")
    assert count_rejected["inverters"]["N13"]["status"] == "candidate"

    duplicate = _devices([
        _inverter("A", "13号逆变器", [[(1, "A-s1"), (2, "A-s2")]] ),
        _inverter("B", "13号逆变器", [[(1, "B-s1"), (2, "B-s2")]] ),
    ])
    ambiguous = associate(snapshot, duplicate, drawing_version="v1")
    assert ambiguous["inverters"]["N13"]["status"] == "candidate"
    assert ambiguous["inverters"]["N13"]["candidates"] == ["A", "B"]


def test_number_alias_and_count_alone_do_not_confirm_with_unresolved_membership():
    snapshot, _ = drawing({"N13": [["S01", "S02", "S03"]]}, access=False)
    series = snapshot.topology["relations"]["series"]
    _unverify_membership(series[1])
    devices = _devices([
        _inverter("A", "13号逆变器", [[(1, "A-s1"), (2, "A-s2"), (3, "A-s3"), (4, "A-idle")]],
                  active={"A-idle": False}),
    ])

    mapping = associate(snapshot, devices, drawing_version="v1")
    assert mapping["inverters"]["N13"]["status"] == "candidate"
    assert mapping["inverters"]["N13"]["candidates"] == ["A"]
    assert mapping["summary"]["confirmed_strings"] == 0
    assert mapping["summary"]["attached_modules"] == 0


def test_free_text_inverter_scope_cannot_override_unverified_source_checks():
    snapshot, _ = drawing({"N13": [["S01"]]}, access=False)
    _unverify_membership(snapshot.topology["relations"]["series"][0])
    link = snapshot.topology["relations"]["string_connections"][0]
    link["source_checks"] = {
        "inverter": "not_checked", "mppt": "not_checked", "terminal": "not_checked",
        "connection_order": "not_checked",
    }
    devices = _devices([_inverter("A", "13号逆变器", [[(1, "A-s1")]])])
    forged = {"inverter_scopes": [dict(
        drawing_uids=["N13"], device_ids=["A"],
        basis="自由文本声称 N13 是 13 号逆变器", evidence_uids=["N13"],
    )]}

    with pytest.raises(ValueError, match="verified ownership"):
        associate(snapshot, devices, drawing_version="v1", observations=forged)

    mapping = associate(snapshot, devices, drawing_version="v1")
    assert mapping["inverters"]["N13"]["status"] == "candidate"
    assert mapping["strings"]["N13-1"]["status"] != "confirmed"

    tampered = deepcopy(mapping)
    path = dict(tampered["strings"]["N13-1"]["candidates"][0])
    tampered["strings"]["N13-1"].update(path, status="confirmed", candidates=[],
                                         membership_status="unresolved", module_uids=None,
                                         component_ids_by_module_uid={}, count_basis="membership_unresolved",
                                         effective_component_count=None)
    tampered["inverters"]["N13"].update(status="confirmed", device_inverter_id="A", method="inferred")
    _rehash(tampered)
    with pytest.raises(ValueError, match="verified drawing ownership"):
        project_space(tampered, snapshot)
    with pytest.raises(ValueError, match="verified drawing ownership"):
        lookup_module(tampered, snapshot, "MN13-1")


def test_policy2_does_not_follow_unverified_parent_edges():
    snapshot, observations = drawing({"N13": [["S01"]]})
    link = snapshot.topology["relations"]["string_connections"][0]
    edge = snapshot.topology["relations"]["mppt_inverters"][0]
    link["source_checks"] = {
        "inverter": "not_checked", "mppt": "supported", "terminal": "not_checked",
        "connection_order": "not_checked",
    }
    edge["source_checks"] = {"target": "not_checked"}
    devices = _devices([_inverter("A", "13号逆变器", [[(1, "A-s1")]])])

    mapping = associate(snapshot, devices, drawing_version="v1", observations={})
    assert mapping["inverters"]["N13"]["status"] == "candidate"
    assert mapping["strings"]["N13-1"]["status"] != "confirmed"

    edge["source_checks"]["target"] = "supported"
    resolved = associate(snapshot, devices, drawing_version="v1", observations={})
    assert resolved["inverters"]["N13"]["status"] == "confirmed"


def test_legacy_policy_is_rejected_for_station4_snapshots():
    snapshot, observations = drawing({"INV06": [["S01"]]}, access=False)
    devices = _devices([_inverter("A", "6号逆变器", [[(1, "A-s1")]])])
    legacy = _associate(snapshot, devices, drawing_version="v1", observations=observations, policy_version=1)
    snapshot.evidence["source_reviews"] = [dict(rules="drawing-facts/station-4")]
    mapping = deepcopy(legacy)
    mapping["drawing_digest"] = uid("drawing", snapshot.bodies())
    _rehash(mapping)

    with pytest.raises(ValueError, match="station-4"):
        _associate(snapshot, devices, drawing_version="v1", observations=observations, policy_version=1)
    with pytest.raises(ValueError, match="station-4"):
        validate_mapping(mapping, snapshot, devices)
    with pytest.raises(ValueError, match="station-4"):
        project(mapping, snapshot, devices)
    with pytest.raises(ValueError, match="station-4"):
        project_space(mapping, snapshot)
    with pytest.raises(ValueError, match="station-4"):
        lookup_module(mapping, snapshot, "MINV06-1")


@pytest.mark.parametrize("confirmed", [True, False])
def test_supported_worker_ownership_without_scope_delivers_two_inverter_partial_strings(confirmed):
    snapshot, _ = drawing({"N13": [["S01", "S02", "S03"]], "N14": [["S01", "S02", "S03"]]}, access=False)
    series = snapshot.topology["relations"]["series"]
    _unverify_membership(series[1])
    for link in snapshot.topology["relations"]["string_connections"]:
        if link["string_uid"].startswith("N13-"):
            link["source_checks"] = {
                "inverter": "supported" if confirmed or link["string_uid"] != "N13-2" else "not_checked",
                "mppt": "not_checked",
                "terminal": "not_checked",
            }
    devices = _devices([
        _inverter("A", "13号逆变器", [[(1, "A-s1"), (2, "A-s2"), (3, "A-s3"), (4, "A-idle")]],
                  active={"A-idle": False}),
        _inverter("B", "14号逆变器", [[(1, "B-s1"), (2, "B-s2"), (3, "B-s3")]] ),
    ])

    mapping = associate(snapshot, devices, drawing_version="v1")
    if confirmed:
        assert mapping["inverters"]["N13"]["status"] == "confirmed"
        assert mapping["inverters"]["N14"]["status"] == "confirmed"
        rows = mapping["strings"]
        assert rows["N13-1"]["module_uids"] == ["MN13-1"]
        assert rows["N13-2"]["status"] == "confirmed" and rows["N13-2"]["module_uids"] is None
        assert rows["N13-2"]["membership_status"] == "unresolved"
        assert rows["N13-3"]["module_uids"] == ["MN13-3"]
        assert mapping["summary"]["attached_modules"] == 5
    else:
        assert mapping["inverters"]["N13"]["status"] == "candidate"
        assert mapping["inverters"]["N13"]["candidates"] == ["A"]
        assert mapping["inverters"]["N14"]["status"] == "confirmed"
        assert mapping["summary"]["confirmed_strings"] == 3
        assert mapping["summary"]["attached_modules"] == 3


def test_single_string_delivery_keeps_gap_and_position_loss_rolls_back_later_string():
    snapshot, observations = drawing({"N13": [["S01", "S02", "S03"]]})
    series = snapshot.topology["relations"]["series"]
    _unverify_membership(series[1])
    for link in snapshot.topology["relations"]["string_connections"]:
        link["source_checks"] = {
            "inverter": "supported", "mppt": "supported", "terminal": "supported",
            "connection_order": "supported",
        }
    devices = _devices([
        _inverter("A", "13号逆变器", [[(1, "A-s1"), (2, "A-s2"), (3, "A-s3"), (4, "A-idle")]],
                  active={"A-idle": False}),
        _inverter("B", "14号逆变器", [[(1, "B-s1"), (2, "B-s2"), (3, "B-s3")]] ),
    ])

    mapping = associate(snapshot, devices, drawing_version="v1", observations=observations)
    rows = mapping["strings"]
    assert rows["N13-1"]["module_uids"] == ["MN13-1"]
    assert rows["N13-2"]["device_string_id"] == "A-s2" and rows["N13-2"]["module_uids"] is None
    assert rows["N13-3"]["module_uids"] == ["MN13-3"]
    assert rows["N13-3"]["device_string_id"] == "A-s3"
    validate_mapping(mapping, snapshot, devices)

    missing_position = deepcopy(observations)
    missing_position["orders"] = [row for row in observations["orders"] if row["string_uid"] != "N13-3"]
    rolled_back = associate(snapshot, devices, drawing_version="v1", observations=missing_position)
    rows = rolled_back["strings"]
    assert rows["N13-1"]["status"] == "confirmed" and rows["N13-1"]["module_uids"]
    assert rows["N13-2"]["status"] == "confirmed" and rows["N13-2"]["module_uids"] is None
    assert rows["N13-3"]["status"] == "candidate" and rows["N13-3"]["module_uids"] is None
    assert rolled_back["summary"]["attached_modules"] == 1

    reasons = association_reasons(rolled_back, snapshot, devices)
    assert reasons["strings"]["N13-2"]["primary_gap"] == "membership_unresolved"
    assert reasons["strings"]["N13-3"]["primary_gap"] == "rank_not_confirmed"
    assert "A" in reasons["inverters"]["N13"]["retained"]
    assert "closed_identity_scope" in reasons["inverters"]["N13"]["retained"]["A"]


def test_device_update_recomputes_ranks_revokes_old_bindings_and_keeps_components():
    snapshot, _ = drawing({"N13": [["S01", "S02", "S03"]]}, access=False)
    bindings = {"MN13-1": "C1", "MN13-2": "C2", "MN13-3": "C3"}
    old_raw = _inverter(
        "A", "13号逆变器", [[(1, "A-s1"), (2, "A-s2"), (3, "A-s3"), (4, "A-idle")]],
        active={"A-idle": False},
    )
    old_devices = _devices([old_raw])
    old = associate(snapshot, old_devices, drawing_version="v1", component_ids=bindings)
    assert [old["strings"][f"N13-{i}"]["device_string_id"] for i in range(1, 4)] == [
        "A-s1", "A-s2", "A-s3",
    ]

    reordered = deepcopy(old_raw)
    reordered["mppts"][0]["strings"].reverse()
    reordered_devices = _devices([reordered])
    assert reordered_devices.version == old_devices.version
    assert associate(snapshot, reordered_devices, drawing_version="v1", component_ids=bindings) == old

    updated_raw = deepcopy(old_raw)
    by_id = {row["id"]: row for row in updated_raw["mppts"][0]["strings"]}
    by_id["A-s1"]["isMain"] = False
    by_id["A-idle"]["isMain"] = True
    updated_devices = _devices([updated_raw])
    updated = associate(snapshot, updated_devices, drawing_version="v1", component_ids=bindings)
    assert [updated["strings"][f"N13-{i}"]["device_string_id"] for i in range(1, 4)] == [
        "A-s2", "A-s3", "A-idle",
    ]
    assert updated["strings"]["N13-1"]["component_ids_by_module_uid"] == {"MN13-1": "C1"}
    assert all("A-s1" not in json.dumps(row) for row in updated["strings"].values())
    with pytest.raises(ValueError):
        project(deepcopy(old), snapshot, updated_devices)

    projected = project(deepcopy(updated), snapshot, updated_devices)["inverters"][0]["mppts"][0]["strings"]
    idle = next(row for row in projected if row["id"] == "A-s1")["association"]
    assert idle["status"] == "idle" and idle["module_uids"] is None


def test_projection_rejects_rehashed_duplicate_or_unbound_confirmed_path():
    snapshot, observations = drawing({"INV06": [["S01", "S02"]]}, access=False)
    devices = _devices([_inverter("A", "6号逆变器", [[(1, "A-s1"), (2, "A-s2")]])])
    mapping = associate(snapshot, devices, drawing_version="v1", observations=observations)
    tampered = deepcopy(mapping)
    tampered["strings"]["INV06-2"]["device_string_id"] = "A-s1"
    _rehash(tampered)

    with pytest.raises(ValueError):
        project_space(tampered, snapshot)
    with pytest.raises(ValueError):
        lookup_module(tampered, snapshot, "MINV06-2")

    unbound = deepcopy(mapping)
    unbound["strings"]["INV06-2"].update(
        status="confirmed", device_string_id=None, candidates=[], module_uids=None,
    )
    _rehash(unbound)
    with pytest.raises(ValueError):
        project_space(unbound, snapshot)


def test_historical_policy1_mapping_recomputes_with_original_rules_and_rejects_rehashed_tampering():
    snapshot, observations = drawing({"INV06": [["S01"]]}, access=False)
    link = snapshot.topology["relations"]["string_connections"][0]
    link["source_checks"] = {
        "inverter": "not_checked", "mppt": "not_checked", "terminal": "not_checked",
        "connection_order": "not_checked",
    }
    devices = _devices([_inverter("A", "6号逆变器", [[(1, "A-s1")]])])
    legacy = _associate(
        snapshot, devices, drawing_version="v1", observations=observations, policy_version=1,
    )

    assert legacy["policy_version"] == 1
    validate_mapping(legacy, snapshot, devices)
    projected = project(deepcopy(legacy), snapshot, devices)["inverters"][0]["mppts"][0]["strings"][0]
    assert projected["association"]["status"] == "confirmed"
    assert project_space(legacy, snapshot)["modules"]["MINV06-1"]["association_status"] == "confirmed"
    assert lookup_module(legacy, snapshot, "MINV06-1")["status"] == "confirmed"

    current = associate(snapshot, devices, drawing_version="v1", observations=observations)
    assert current["policy_version"] == 3
    assert current["strings"]["INV06-1"]["status"] == "candidate"

    forged = deepcopy(legacy)
    forged["strings"]["INV06-1"]["module_uids"] = ["FORGED"]
    _rehash(forged)
    with pytest.raises(ValueError):
        validate_mapping(forged, snapshot, devices)
    with pytest.raises(ValueError):
        project(forged, snapshot, devices)
    with pytest.raises(ValueError):
        project_space(forged, snapshot)
    with pytest.raises(ValueError):
        lookup_module(forged, snapshot, "MINV06-1")


def test_declared_aliases_preserve_revision_path_without_confirming_identity():
    snapshot, _ = drawing({"INV06": [["S01"]]}, access=True)
    link = snapshot.topology["relations"]["string_connections"][0]
    link["source_checks"] = {
        "inverter": "not_checked", "mppt": "not_checked", "terminal": "not_checked",
        "connection_order": "not_checked",
    }
    snapshot.topology["mppts"][0]["original_code"] = "MPPT2"
    devices = _devices([_inverter("A", "6号逆变器", [[(1, "A-s1")]])])

    mapping = associate(snapshot, devices, drawing_version="v1")
    row = mapping["strings"]["INV06-1"]
    assert row["drawing_inverter_uid"] is None and row["drawing_mppt_no"] is None
    assert row["declared_drawing_inverter_uid"] == "INV06"
    assert row["declared_drawing_mppt_no"] == 2
    assert row["status"] == "unmatched" and row["device_string_id"] is None
    assert drawing_discrepancy(row, dict(field="drawing_mppt_no", observed=1)) == dict(
        field="drawing_mppt_no", extracted=2, observed=1,
    )
    assert drawing_discrepancy(
        dict(row, drawing_mppt_no=1), dict(field="drawing_mppt_no", observed=1),
    ) is None


def test_fact_parent_load_uses_declared_difference_while_verify_reads_real_field():
    namespace = "revision-ns"
    snapshot, _ = drawing({"INV06": [["S01"]]}, access=True)
    topology = snapshot.topology
    link = topology["relations"]["string_connections"][0]
    source = topology["relations"]["series"][0]
    string_uid = uid("string", namespace, "S1")
    topology["strings"][0]["uid"] = string_uid
    link["string_uid"] = string_uid
    source["string_uid"] = string_uid
    topology["mppts"][0]["original_code"] = "MPPT2"
    link["source_checks"] = {
        "inverter": "not_checked", "mppt": "not_checked", "terminal": "not_checked",
        "connection_order": "not_checked",
    }
    ref = link["mppt"]["evidence_uids"][0]
    evidence = next(item for item in snapshot.evidence["evidence"] if item["uid"] == ref)
    evidence.update(unit_uid="U1", bbox=[0, 0, 10, 10])
    facts = {"objects": [dict(id="S1", kind="string", original_code="S01")], "relations": []}
    snapshot.evidence["source_reviews"] = [dict(
        facts_digest=facts_digest(facts), review_id="review-1", revision=dict(namespace=namespace),
    )]
    baseline = {"facts": facts, "receipt": {"review_id": "review-1"}}
    finding = dict(
        source_version="v1", reason="核对原图 MPPT", drawing_uids=[string_uid], unit_uids=["U1"],
        evidence_uids=[ref], discrepancy=dict(field="drawing_mppt_no", extracted=2, observed=1),
    )

    parent = FactParent.load("job", snapshot, baseline, finding)
    corrected = deepcopy(snapshot)
    corrected.topology["mppts"][0]["original_code"] = "MPPT1"
    corrected.topology["relations"]["string_connections"][0]["source_checks"] = {
        "inverter": "supported", "mppt": "supported", "terminal": "supported",
        "connection_order": "supported",
    }
    assert parent.verify(corrected, "仅按更正后的真实字段核验")["discrepancy"] == finding["discrepancy"]

    declared_only = deepcopy(corrected)
    declared_only.topology["relations"]["string_connections"][0]["source_checks"]["inverter"] = "not_checked"
    declared_only.topology["relations"]["string_connections"][0]["source_checks"]["mppt"] = "not_checked"
    with pytest.raises(ValueError, match="REVISION_TARGET_MISMATCH"):
        parent.verify(declared_only, "未核实的声明不能替代真实字段")


def test_association_reasons_reports_duplicate_active_string_number_without_raising():
    snapshot, _ = drawing({"INV06": [["S01"]]}, access=False)
    devices = _devices([
        _inverter("A", "6号逆变器", [[(1, "A-s1"), (1, "A-s2")]]),
    ])
    mapping = associate(snapshot, devices, drawing_version="v1")
    assert any(item.get("device_id") == "A" for item in mapping["issues"])

    reasons = association_reasons(mapping, snapshot, devices)
    assert "duplicate active stringNo" in reasons["device_conflicts"]["A"]
    assert reasons["strings"]["INV06-1"]["primary_gap"] == "no_device_string_candidate"


def test_inverter_scopes_keeps_legacy_positional_signature_for_compatibility():
    snapshot, _ = drawing({"N13": [["S01"]]}, access=False)
    devices = _devices([_inverter("A", "13号逆变器", [[(1, "A-s1")]])])
    rows, _, _ = drawing_rows(snapshot, {})
    choices, fixed = inverter_choices(snapshot.topology["inverters"], devices.inverters)
    active = {"A": ranked_strings(devices.inverters[0])}
    scopes = list(inverter_scopes(snapshot.topology["inverters"], devices.inverters,
                                  rows, active, choices, fixed))
    assert len(scopes) == 1 and scopes[0]["device_ids"] == ["A"]


@settings(max_examples=120, deadline=None)
@given(st.integers(min_value=1, max_value=5), st.data())
def test_perfect_matching_candidate_edges_match_brute_force(n, data):
    masks = data.draw(st.lists(st.integers(0, (1 << n) - 1), min_size=n, max_size=n))
    nodes = [f"d{i}" for i in range(n)]
    targets = [f"t{i}" for i in range(n)]
    choices = {
        node: {target for j, target in enumerate(targets) if masks[i] & (1 << j)}
        for i, node in enumerate(nodes)
    }
    solutions = [
        permutation for permutation in itertools.permutations(targets)
        if all(target in choices[node] for node, target in zip(nodes, permutation))
    ]
    expected = (
        {node: {perm[i] for perm in solutions} for i, node in enumerate(nodes)}
        if solutions else None
    )
    assert _perfect_edges(choices) == expected


@settings(max_examples=80, deadline=None)
@given(
    st.lists(st.integers(min_value=0, max_value=5), min_size=1, max_size=4),
    st.integers(min_value=1, max_value=5),
)
def test_local_rank_candidates_against_independent_enumeration(labels, active_count):
    numbers = [None if label == 0 else label for label in labels]
    raw_labels = [None if label is None else f"S{label:02d}" for label in numbers]
    snapshot, observations = drawing({"INV06": [raw_labels]}, access=False)
    devices = _devices([
        _inverter("A", "6号逆变器", [[(i, f"A-s{i}") for i in range(1, active_count + 1)]] ),
    ])
    mapping = associate(snapshot, devices, drawing_version="v1", observations=observations)

    positions = {i: f"A-s{i}" for i in range(1, active_count + 1)}
    counts = {label: numbers.count(label) for label in set(numbers)}
    fixed = {
        i: positions[label]
        for i, label in enumerate(numbers, 1)
        if label in positions and counts[label] == 1
    }
    remaining = set(positions.values()) - set(fixed.values())
    choices = {}
    for i, label in enumerate(numbers, 1):
        if i in fixed:
            choices[i] = {fixed[i]}
        elif label is None:
            choices[i] = set(remaining)
        elif label in positions:
            choices[i] = {positions[label]}
        else:
            choices[i] = set()

    pending = {i for i, targets in choices.items() if len(targets) > 1} if fixed else set()
    while pending:
        members = {min(pending)}
        while True:
            candidates = set().union(*(choices[node] for node in members))
            connected = {node for node in pending if choices[node] & candidates}
            if connected == members:
                break
            members = connected
        pending -= members
        candidates = sorted(set().union(*(choices[node] for node in members)))
        if len(members) != len(candidates):
            continue
        ordered = sorted(members)
        solutions = [
            product for product in itertools.permutations(candidates)
            if all(target in choices[node] for node, target in zip(ordered, product))
        ]
        if solutions:
            for index, node in enumerate(ordered):
                choices[node] = {product[index] for product in solutions}

    for i in range(1, len(numbers) + 1):
        row = mapping["strings"][f"INV06-{i}"]
        if i in fixed:
            assert row["status"] == "confirmed" and row["device_string_id"] == fixed[i]
        elif choices[i]:
            assert row["status"] == "candidate" and row["device_string_id"] is None
            assert {path["device_string_id"] for path in row["candidates"]} == choices[i]
        else:
            assert row["status"] == "unmatched" and not row["candidates"]


@settings(max_examples=30, deadline=None)
@given(st.permutations(range(4)))
def test_device_array_and_port_order_are_not_solver_evidence(order):
    labels = [["S01", "S02"], ["S03"]]
    snapshot, observations = drawing({"INV06": labels}, access=False)
    raw_rows = [(1, "A-s1"), (2, "A-s2"), (3, "A-s3"), (4, "A-idle")]
    active = {"A-idle": False}
    baseline_raw = _inverter("A", "6号逆变器", [raw_rows], active=active)
    shuffled = [raw_rows[index] for index in order]
    shuffled_raw = _inverter("A", "6号逆变器", [shuffled], active=active)
    baseline = _devices([baseline_raw])
    changed = _devices([shuffled_raw])

    assert changed.version == baseline.version
    assert associate(snapshot, changed, drawing_version="v1", observations=observations) == associate(
        snapshot, baseline, drawing_version="v1", observations=observations,
    )
