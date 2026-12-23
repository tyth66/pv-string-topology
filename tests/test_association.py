import itertools
import json

import pytest

from pv_topology.contracts.association import associate, lookup_module, project, validate_mapping
from pv_topology.contracts.association_identity import _perfect_edges
from pv_topology.contracts.device_snapshot import read_devices
from pv_topology.contracts.snapshot import StationSnapshot
from test_device_snapshot import _payload


def drawing(inverters, *, access=True):
    relations = dict(terminal_mppts=[], mppt_inverters=[], string_connections=[], series=[])
    topology = dict(inverters=[], mppts=[], terminals=[], strings=[], modules=[], relations=relations)
    evidence = []
    observations = dict(orders=[])

    def target(key, ref):
        return dict(status="confirmed" if key else "unresolved", target_uid=key, evidence_uids=[ref],
                    method="observed", basis="drawing", observed_code=None)

    for name, tracks in inverters.items():
        evidence.append(dict(uid=name, description="inverter"))
        topology["inverters"].append(dict(uid=name, original_code=name, evidence_uids=[name]))
        index = 0
        for number, labels in enumerate(tracks, 1):
            track = f"{name}-MPPT{number}" if access else None
            if track:
                topology["mppts"].append(dict(uid=track, original_code=f"MPPT{number}", evidence_uids=[name]))
                relations["mppt_inverters"].append(dict(source_uid=track, target=target(name, name)))
            for label in labels:
                index += 1
                key = f"{name}-{index}"
                ref = f"ev-{key}"
                evidence.append(dict(uid=ref, description="source"))
                topology["strings"].append(dict(uid=key, code=f"generated-{index}", original_code=label,
                                                evidence_uids=[ref]))
                relations["string_connections"].append(dict(string_uid=key, inverter=target(name, ref),
                                                             mppt=target(track, ref), terminal=target(None, ref)))
                topology["modules"].append(dict(uid=f"M{key}"))
                relations["series"].append(dict(string_uid=key, module_uids=[f"M{key}"],
                                                membership=dict(status="confirmed", evidence_uids=[ref])))
                if access:
                    observations["orders"].append(dict(string_uid=key, number=index, basis="接入行", evidence_uids=[ref]))
    return StationSnapshot(topology, dict(evidence=evidence), dict(issues=[]), dict(status="completed")), observations


def inverter(name, tracks):
    return dict(id=name, name=name, mppts=[
        dict(id=f"{name}-m{n}", mpptNo=n, strings=[
            dict(id=f"{name}-s{abs(i)}", stringNo=abs(i), isMain=i > 0, componentCount=1) for i in strings
        ]) for n, strings in enumerate(tracks, 1)
    ])


def solve(case, *devices):
    snapshot, observations = case
    return associate(snapshot, read_devices(_payload(list(devices)), "819"),
                     drawing_version="v1", observations=observations)


def test_projection_reverse_lookup_versions_and_count_correction():
    snapshot, obs = drawing({"INV06": [["S02", "S01"]]})
    inv = inverter("6号逆变器（屋顶）", [[-1, 2], [3]])
    inv["mppts"][1]["strings"][0]["componentCount"] = 12
    devices = read_devices(_payload([inv]), "819")
    mapping = solve((snapshot, obs), inv)
    assert mapping["strings"]["INV06-2"]["effective_component_count"] is None
    snapshot.topology["relations"]["series"][1]["membership_reverse_status"] = "supported"
    bindings = {"MINV06-1": "C1", "MINV06-2": "C2"}
    mapping = associate(snapshot, devices, drawing_version="v2", component_ids=bindings, observations=obs)
    assert mapping["status"] == "completed"
    result = lookup_module(mapping, snapshot, "MINV06-2")
    assert (result["component_id"], result["stringNo"], result["drawing_string_no"]) == ("C2", 3, 1)
    assert result["active_rank"] == result["connection_order"] == 2
    assert result["mppt_check"] == "different" and result["device_mppt_no"] == 2
    mppts = project(json.loads(json.dumps(mapping)), snapshot, devices)["inverters"][0]["mppts"]
    assert mppts[0]["strings"][0]["association"]["status"] == "idle"
    view = mppts[1]["strings"][0]
    assert view["componentCount"] == 12
    assert view["association"]["effective_component_count"] == 1
    assert view["association"]["count_basis"] == "drawing_corrected"
    assert "association" not in devices.raw["result"]["data"]["electrical_structure"]["inverters"][0]
    with pytest.raises(KeyError):
        lookup_module(mapping, snapshot, "unknown")
    mapping["strings"]["INV06-2"]["active_rank"] = 1
    with pytest.raises(ValueError):
        validate_mapping(mapping, snapshot, devices)
    with pytest.raises(ValueError):
        lookup_module(mapping, snapshot, "MINV06-2")


def test_local_rank_only_and_rematching_changes_device():
    case = drawing({"A": [["S01", "S02"], ["S03"], ["S04"]]})
    inv = inverter("A", [[1, -2], [3], [-5]])
    mapping = solve(case, inv)
    assert mapping["strings"]["A-3"]["stringNo"] == 3
    assert mapping["strings"]["A-3"]["method"] == "mppt_connection_order"
    assert [s["status"] for s in mapping["strings"].values()] == ["confirmed", "unmatched", "confirmed", "unmatched"]
    updated = inverter("A", [[-1, 2], [3], [-5]])
    assert solve(case, updated)["strings"]["A-1"]["stringNo"] == 2
    assert lookup_module(mapping, case[0], "MA-1")["stringNo"] == 1
    with pytest.raises(ValueError):
        project(mapping, case[0], read_devices(_payload([updated]), "819"))


def test_layout_only_never_compacts_missing_numbers_or_uses_generated_codes():
    case = drawing({"A": [["S01", None, "S03"]]}, access=False)
    inv = inverter("A", [[1, -2, 3, 4]])
    mapping = solve(case, inv)
    assert mapping["strings"]["A-3"]["stringNo"] == 4
    assert mapping["strings"]["A-2"]["status"] == "candidate"
    case[1]["labels"] = [dict(string_uid="A-2", number=2, basis="原图连续编号", evidence_uids=["ev-A-2"])]
    row = solve(case, inv)["strings"]["A-2"]
    assert row["label_status"] == "inferred" and row["stringNo"] == 3
    assert case[0].topology["strings"][1]["original_code"] is None
    case[1]["labels"][0]["evidence_uids"] = ["unknown"]
    with pytest.raises(ValueError):
        solve(case, inv)


def test_closed_inverters_keep_conditional_paths_and_no_duplicate_members():
    case = drawing({name: [["01", "02"], ["03"], ["04"]] for name in ["NB11", "NB12"]})
    devices = [inverter(i, [[1, -2], [3, -4], []]) for i in ("X", "Y")]
    assert not solve(case, *devices)["groups"]
    case[1]["inverter_scopes"] = [dict(drawing_uids=["NB11", "NB12"], device_ids=["X", "Y"],
                                        basis="同区完整接入表", evidence_uids=["NB11", "NB12"])]
    mapping = solve(case, *reversed(devices))
    assert mapping == solve(case, *devices)
    assert len(mapping["groups"]) == 1
    assert mapping["summary"]["attached_modules"] == 0
    row = lookup_module(mapping, case[0], "MNB11-3")
    assert [p["device_string_id"] for p in row["candidates"]] == ["X-s3", "Y-s3"]
    assert all(p["mppt_active_rank"] == 1 and p["active_rank"] == 2 for p in row["candidates"])
    assert mapping["strings"]["NB11-2"]["status"] == "unmatched"


def test_unresolved_order_does_not_use_printed_numbers_and_closed_group_is_not_projected_twice():
    case = drawing({"A": [["S01", "S02", "S03"]]})
    case[1]["orders"] = case[1]["orders"][:1]
    inv = inverter("A", [[1, 2, 3]])
    case[1]["string_scopes"] = [dict(drawing_uids=["A-2", "A-3"], device_ids=["A-s2", "A-s3"],
                                      basis="MPPT1其余两串完整", evidence_uids=["ev-A-2", "ev-A-3"])]
    mapping = solve(case, inv)
    row = lookup_module(mapping, case[0], "MA-3")
    assert row["device_mppt_no"] == 1 and row["status"] == "candidate"
    mppt = project(mapping, case[0], read_devices(_payload([inv]), "819"))["inverters"][0]["mppts"][0]
    assert len(mppt["equivalence_groups"]) == 1
    assert all(s["association"]["module_uids"] is None for s in mppt["strings"][1:])


def test_matching_against_all_three_by_three_bipartite_graphs():
    nodes = "abc"
    targets = "123"
    for mask in range(512):
        edges = {n: {t for j, t in enumerate(targets) if mask & (1 << (3 * i + j))}
                 for i, n in enumerate(nodes)}
        solutions = [p for p in itertools.permutations(targets) if all(t in edges[n] for n, t in zip(nodes, p))]
        expected = {n: {p[i] for p in solutions} for i, n in enumerate(nodes)} if solutions else None
        assert _perfect_edges(edges) == expected


@pytest.mark.parametrize("configured", [1, 18])
def test_open_drawing_count_conflict_prevents_effective_count(configured):
    snapshot, obs = drawing({"INV06": [["S01", "S02"]]})
    inv = inverter("6号逆变器", [[1, 2]])
    inv["mppts"][0]["strings"][0]["componentCount"] = configured
    snapshot.topology["relations"]["series"][0]["membership_reverse_status"] = "supported"
    snapshot.issues["issues"].append(dict(type="access_table_count_conflict", status="unresolved",
                                           target_uid="INV06-1"))
    result = solve((snapshot, obs), inv)
    row = result["strings"]["INV06-1"]
    assert row["device_string_id"] == "6号逆变器-s1"
    assert row["drawing_component_count"] == 1
    assert row["count_basis"] == "conflict" and row["effective_component_count"] is None
    assert result["strings"]["INV06-2"]["count_basis"] == "matched"
    assert result["status"] == "completed_with_unresolved"


@pytest.mark.parametrize("kind", ["count_mismatch", "access_table_count_conflict"])
def test_compiled_count_issue_remains_disputed_in_projected_device(kind):
    from types import SimpleNamespace
    from pv_topology.contracts.station import _reviews

    snapshot, observations = drawing({"INV06": [["S01", "S02"]]})
    snapshot.topology["relations"]["series"][0]["membership_reverse_status"] = "supported"
    raw = dict(type=kind, string_id="S01", status="unresolved", checked_refs=[{"page": 1}],
               resolution="接入表与已核实的走线不一致")
    def emit(issue_type, target, field, reason, refs):
        snapshot.issues["issues"].append(dict(type=issue_type, field=field, target_uid=target["uid"],
                                               evidence_uids=refs, status="unresolved"))
    _reviews({"issues": {"issues": [raw]}}, {"S01": snapshot.topology["strings"][0]}, {},
             SimpleNamespace(observe=lambda ref, reason: "ev-INV06-1"), emit, False)
    inv = inverter("INV06", [[1, 2]])
    inv["mppts"][0]["strings"][0]["componentCount"] = 18
    devices = read_devices(_payload([inv]), "819")
    mapping = associate(snapshot, devices, drawing_version="v1", observations=observations)
    projected = project(mapping, snapshot, devices)["inverters"][0]["mppts"][0]["strings"]
    assert projected[0]["componentCount"] == 18
    assert projected[0]["association"]["count_basis"] == "conflict"
    assert projected[0]["association"]["effective_component_count"] is None
    assert projected[1]["association"]["count_basis"] == "matched"


@pytest.mark.parametrize("fault", ["idle", "parent", "rank", "duplicate", "count", "evidence", "plant", "order", "binding"])
def test_business_checks_reject_even_when_recomputation_repeats_the_same_fault(monkeypatch, fault):
    from pv_topology.contracts import association
    snapshot, observations = drawing({"A": [["S01", "S02"]]})
    inv = inverter("A", [[1, -2, 3]])
    devices = read_devices(_payload([inv]), "819")
    mapping = solve((snapshot, observations), inv)
    row = mapping["strings"]["A-1"]
    if fault == "idle":
        row["device_string_id"] = "A-s2"
    elif fault == "parent":
        row["device_mppt_id"] = "foreign"
    elif fault == "rank":
        row["active_rank"] = 3
    elif fault == "duplicate":
        row["module_uids"] = mapping["strings"]["A-2"]["module_uids"]
    elif fault == "count":
        snapshot.issues["issues"].append(dict(type="module_count_mismatch", target_uid="A-1"))
    elif fault == "evidence":
        row["evidence_refs"] = []
    elif fault == "order":
        mapping["observations"]["orders"][0]["number"] = 2
    elif fault == "binding":
        row["component_ids_by_module_uid"] = {"MA-1": "foreign"}
    else:
        mapping["plant_id"] = "another"
    monkeypatch.setattr(association, "associate", lambda *a, **kw: mapping)
    with pytest.raises(ValueError):
        validate_mapping(mapping, snapshot, devices)
