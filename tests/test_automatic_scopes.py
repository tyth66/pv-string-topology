from test_association import drawing, inverter, read_devices, _payload
from pv_topology.contracts.association import associate, validate_mapping
from pv_agent.association_review import _requested_fields


def test_alias_scopes_use_unique_equipment_code_and_verified_connected_paths():
    snapshot, _ = drawing({"N01": [["01PV1", "01PV2"]], "N02": [["02PV1"]]}, access=False)
    devices = [inverter("3号楼NB01", [[1, -2, 3]]), inverter("2号逆变器", [[1]])]
    def run():
        dev = read_devices(_payload(devices), "819")
        result = associate(snapshot, dev, drawing_version="v1")
        validate_mapping(result, snapshot, dev)
        return result
    result = run()
    assert result["summary"]["confirmed_strings"] == 3
    assert result["strings"]["N01-2"]["stringNo"] == 3
    assert not any(_requested_fields(result["strings"].values()).values())
    assert len(result["observations"]["inverter_scopes"]) == 2
    devices.reverse()
    assert run() == result
    devices[1]["mppts"][0]["strings"][1]["isMain"] = True
    assert run()["inverters"]["N01"]["status"] == "candidate"
    devices[1]["mppts"][0]["strings"][1]["isMain"] = False
    devices.append(inverter("5号楼NB01", [[1, 3]]))
    assert run()["inverters"]["N01"]["status"] == "candidate"


def test_real_mppt_inventory_closes_only_its_occupied_terminal_set():
    snapshot, _ = drawing({"A": [["S01", "S02"]]}, access=True)
    topology = snapshot.topology
    topology["inverters"][0]["access_diagram"] = {"status": "present"}
    dev = read_devices(_payload([inverter("A", [[1, -2, 3]])]), "819")
    def solve():
        result = associate(snapshot, dev, drawing_version="v1")
        validate_mapping(result, snapshot, dev)
        return result
    assert solve()["groups"] == []
    for n, link in enumerate(topology["relations"]["string_connections"]):
        name = f"PV{n+1}"
        topology["terminals"].append(dict(uid=name, usage_status="used"))
        topology["relations"]["terminal_mppts"].append(dict(source_uid=name, target=dict(link["mppt"])))
        link["terminal"] = dict(link["mppt"], target_uid=name)
    result = solve()
    assert result["observations"]["string_scopes"][0]["device_ids"] == ["A-s1", "A-s3"]
    assert result["groups"][0]["set_status"] == "confirmed"
    assert result["summary"]["attached_modules"] == 0
    topology["terminals"][0]["usage_status"] = "unknown"
    assert solve()["groups"] == []


def test_repeated_number_requires_a_unique_global_assignment_or_retains_group():
    snap, _ = drawing({"N1": [["S1"]], "N01": [["S1"]]}, access=False)
    devices = [dict(inverter("3号楼NB01", [[1]]), model="M1"), dict(inverter("4号楼NB01", [[1]]), model="M2")]
    dev = read_devices(_payload(devices), "819")
    result = associate(snap, dev, drawing_version="v1")
    assert result["groups"][0]["kind"] == "inverter"
    assert result["summary"]["attached_modules"] == 0
    snap.topology["inverters"][0]["model"] = "M1"
    result = associate(snap, dev, drawing_version="v1")
    validate_mapping(result, snap, dev)
    assert result["inverters"]["N01"]["device_inverter_id"] == "4号楼NB01"
    assert result["summary"]["attached_modules"] == 2


def test_contradictory_building_numbers_do_not_infer_inverter():
    snap, _ = drawing({"2号楼NB01": [["S1"]]}, access=False)
    dev = read_devices(_payload([inverter("3号楼NB01", [[1]])]), "819")
    assert associate(snap, dev, drawing_version="v1")["summary"]["confirmed_strings"] == 0
