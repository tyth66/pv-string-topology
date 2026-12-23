from copy import deepcopy
import json

from pv_topology.contracts.association import associate, project, validate_mapping
from pv_topology.contracts.association_drawing import _string_number, drawing_rows
from pv_topology.contracts.device_snapshot import read_devices
from pv_topology.contracts.snapshot import StationSnapshot


def _confirmed(target_uid):
    return dict(status="confirmed", target_uid=target_uid, candidates=[], method="observed",
                basis="原图", evidence_uids=["ev"], observed_code=None)


def _unresolved(candidates=()):
    return dict(status="unresolved", target_uid=None, candidates=list(candidates), method="reasoned",
                basis="图纸未决", evidence_uids=["ev"], observed_code=None)


def _station(inverters, mppts, links):
    topology = dict(
        inverters=[dict(uid=item["uid"], original_code=item["original_code"], evidence_uids=["ev"],
                        **({ "access_diagram": item["access_diagram"] } if "access_diagram" in item else {}))
                   for item in inverters],
        mppts=[dict(uid=item["uid"], original_code=item["original_code"], evidence_uids=["ev"])
               for item in mppts],
        terminals=[],
        strings=[dict(uid=item["string_uid"], original_code=item["code"], evidence_uids=["ev"])
                 for item in links],
        modules=[dict(uid=f"M-{item['string_uid']}") for item in links],
        relations=dict(
            terminal_mppts=[],
            mppt_inverters=[dict(uid=f"rel-{item['uid']}", source_uid=item["uid"], target=item["parent"])
                            for item in mppts],
            string_connections=[],
            series=[dict(string_uid=item["string_uid"], module_uids=[f"M-{item['string_uid']}"],
                         membership=dict(status="confirmed", evidence_uids=["ev"])) for item in links],
        ),
    )
    for item in links:
        link = dict(string_uid=item["string_uid"], inverter=item["inverter"], mppt=item["mppt"],
                    terminal=item.get("terminal", _unresolved()))
        if "order" in item:
            link["connection_order"] = dict(status="confirmed", value=item["order"],
                                              basis="接入表", evidence_uids=["ev"])
        topology["relations"]["string_connections"].append(link)
    return StationSnapshot(topology, dict(evidence=[dict(uid="ev")], units=[]),
                           dict(issues=[]), dict(status="completed"))


def _devices(inverters):
    raw = []
    for item in inverters:
        raw.append(dict(
            id=item["id"], name=item.get("name", item["id"]),
            mppts=[dict(
                id=mppt["id"], mpptNo=mppt["mpptNo"],
                strings=[dict(id=string["id"], stringNo=string["stringNo"], isMain=string["isMain"],
                              componentCount=string.get("componentCount", 1)) for string in mppt["strings"]],
            ) for mppt in item["mppts"]],
        ))
    payload = dict(
        plant_id="1",
        result=dict(code=200, message="success", data=dict(
            ref_plant_id="1",
            electrical_structure=dict(plantId="1", version="1", inverters=raw),
        )),
    )
    return read_devices(payload, "1")


def test_compound_string_numbers_require_matching_inverter_context():
    assert _string_number("N205ZC03", dict(original_code="N205")) == 3
    assert _string_number("N205ZC03") is None
    assert _string_number("N205ZC03", dict(original_code="N206")) is None
    assert _string_number("N2051", dict(original_code="N205")) is None
    assert _string_number("N205MPPT03", dict(original_code="N205")) is None
    assert _string_number("N205wire03", dict(original_code="N205")) is None
    assert _string_number("07PV6", dict(original_code="N07")) == 6
    assert _string_number("N01-11", dict(original_code="N01")) == 11
    assert _string_number("NB02-01", dict(original_code="NB02")) == 1
    assert _string_number("4NB03-06", dict(original_code="4NB03")) == 6
    assert _string_number("S03") == 3


def test_drawing_rows_use_only_verified_inverter_context_for_compound_codes():
    d1, d2 = "inv-n205", "inv-n07"
    tracks = [dict(uid="d2-m1", original_code="MPPT1", parent=_confirmed(d2))]
    links = [
        dict(string_uid="none", code="N205ZC03", inverter=_unresolved(), mppt=_unresolved()),
        dict(string_uid="unique", code="N205ZC03", inverter=_unresolved([d1]), mppt=_unresolved()),
        dict(string_uid="confirmed", code="07PV6", inverter=_confirmed(d2), mppt=_confirmed("d2-m1")),
        dict(string_uid="suffix", code="N2051", inverter=_confirmed(d1), mppt=_unresolved()),
        dict(string_uid="wrong", code="N01-11", inverter=_confirmed(d1), mppt=_unresolved()),
    ]
    snapshot = _station(
        [dict(uid=d1, original_code="N205"), dict(uid=d2, original_code="N07")], tracks, links,
    )
    rows, _, _ = drawing_rows(snapshot, {})
    assert rows[None]["none"]["drawing_string_no"] is None
    assert rows[None]["unique"]["drawing_string_no"] == 3
    assert rows[None]["unique"]["_candidate_targets"][0]["drawing_string_no"] == 3
    assert rows[d2]["confirmed"]["drawing_string_no"] == 6
    assert rows[d1]["suffix"]["drawing_string_no"] is None
    assert rows[d1]["wrong"]["drawing_string_no"] is None


def test_candidate_handoff_uses_mppt_parents_active_strings_and_equivalence_groups():
    d1, d2 = "inv-d1", "inv-d2"
    tracks = [
        dict(uid="d1-m1", original_code="MPPT1", parent=_confirmed(d1)),
        dict(uid="d2-m1", original_code="MPPT1", parent=_confirmed(d2)),
        dict(uid="d1-m2", original_code="MPPT2", parent=_confirmed(d1)),
        dict(uid="d2-m2", original_code="MPPT2", parent=_confirmed(d2)),
    ]
    links = [
        dict(string_uid="a1", code="S01", inverter=_unresolved([d2, d1]),
             mppt=_unresolved(["d1-m1", "d2-m1"])),
        dict(string_uid="a2", code="S01", inverter=_unresolved([d1, d2]),
             mppt=_unresolved(["d2-m1", "d1-m1"])),
        dict(string_uid="b1", code="S02", inverter=_unresolved([d1, d2]),
             mppt=_unresolved(["d2-m2", "d1-m2"])),
        dict(string_uid="b2", code="S02", inverter=_unresolved([d2, d1]),
             mppt=_unresolved(["d1-m2", "d2-m2"])),
    ]
    snapshot = _station(
        [dict(uid=d1, original_code="INV01", access_diagram=dict(status="present")),
         dict(uid=d2, original_code="INV02", access_diagram=dict(status="present"))], tracks, links,
    )
    devices = _devices([
        dict(id="A", name="1号逆变器", mppts=[
            dict(id="A-m1", mpptNo=1, strings=[
                dict(id="A-s1", stringNo=1, isMain=True), dict(id="A-idle", stringNo=2, isMain=False)]),
            dict(id="A-m2", mpptNo=2, strings=[dict(id="A-s2", stringNo=3, isMain=True)]),
        ]),
        dict(id="B", name="2号逆变器", mppts=[
            dict(id="B-m1", mpptNo=1, strings=[
                dict(id="B-s1", stringNo=1, isMain=True), dict(id="B-idle", stringNo=2, isMain=False)]),
            dict(id="B-m2", mpptNo=2, strings=[dict(id="B-idle2", stringNo=3, isMain=False)]),
        ]),
    ])

    mapping = associate(snapshot, devices, drawing_version="v1")
    validate_mapping(mapping, snapshot, devices)
    assert mapping["strings"]["a1"]["candidates"]
    assert all(mapping["strings"][sid]["status"] == "candidate" for sid in ("a1", "a2", "b1", "b2"))
    for sid in ("a1", "a2"):
        assert {path["device_string_id"] for path in mapping["strings"][sid]["candidates"]} == {"A-s1", "B-s1"}
        assert {tuple(path["parent_pair"]) for path in mapping["strings"][sid]["candidates"]} == {
            (d1, "A"), (d2, "B")}
    for sid in ("b1", "b2"):
        row = mapping["strings"][sid]
        assert row["status"] == "candidate" and row["device_string_id"] is None
        assert [path["device_string_id"] for path in row["candidates"]] == ["A-s2"]
        assert row["candidates"][0]["parent_pair"] == [d1, "A"]
    used = {path["device_string_id"] for row in mapping["strings"].values() for path in row["candidates"]}
    assert "A-idle" not in used and "B-idle" not in used and "B-idle2" not in used
    groups = {tuple(group["drawing_uids"]): group for group in mapping["groups"]}
    assert len(groups) == 2
    assert groups[("a1", "a2")]["set_status"] == "confirmed"
    assert groups[("a1", "a2")]["member_status"] == "unresolved"
    assert set(groups[("a1", "a2")]["candidates_by_device"]) == {"A-s1", "B-s1"}
    assert groups[("b1", "b2")]["set_status"] == "unresolved"
    assert groups[("b1", "b2")]["candidates_by_device"] == {"A-s2": ["b1", "b2"]}
    assert all(mapping["strings"][sid]["group_id"] for sid in ("a1", "a2", "b1", "b2"))

    view = project(json.loads(json.dumps(mapping)), snapshot, devices)["inverters"]
    by_id = {inverter["id"]: inverter for inverter in view}
    assert by_id["A"]["mppts"][0]["strings"][0]["association"]["status"] == "candidate"
    assert by_id["A"]["mppts"][0]["strings"][1]["association"]["status"] == "idle"
    assert by_id["A"]["mppts"][1]["equivalence_groups"][0]["set_status"] == "unresolved"

    shuffled = deepcopy(snapshot)
    for link in shuffled.topology["relations"]["string_connections"]:
        link["inverter"]["candidates"].reverse()
        link["mppt"]["candidates"].reverse()
    remapped = associate(shuffled, devices, drawing_version="v1")
    assert remapped["strings"] == mapping["strings"]
    assert remapped["groups"] == mapping["groups"]


def test_local_string_number_uses_active_rank_only_when_access_does_not_forbid_labels():
    inverter = dict(uid="d1", original_code="N01")
    track = dict(uid="d1-m1", original_code="MPPT1", parent=_confirmed("d1"))
    link = dict(string_uid="s1", code="N01-05", inverter=_unresolved(["d1"]), mppt=_unresolved())
    snapshot = _station([inverter], [track], [link])
    devices = _devices([dict(id="A", name="1号逆变器", mppts=[
        dict(id="A-m1", mpptNo=1, strings=[
            dict(id="A-s1", stringNo=1, isMain=True),
            dict(id="A-idle", stringNo=2, isMain=False),
            dict(id="A-s3", stringNo=3, isMain=True),
            dict(id="A-s4", stringNo=4, isMain=True),
            dict(id="A-s5", stringNo=5, isMain=True),
            dict(id="A-s6", stringNo=6, isMain=True),
        ]),
    ])])

    mapping = associate(snapshot, devices, drawing_version="v1")
    row = mapping["strings"]["s1"]
    assert row["drawing_string_no"] == 5
    assert [path["device_string_id"] for path in row["candidates"]] == ["A-s6"]
    assert row["candidates"][0]["method"] == "drawing_string_no"
    assert row["candidates"][0]["status"] == "candidate"

    snapshot.topology["inverters"][0]["access_diagram"] = dict(status="present")
    mapping = associate(snapshot, devices, drawing_version="v1")
    row = mapping["strings"]["s1"]
    assert {path["device_string_id"] for path in row["candidates"]} == {
        "A-s1", "A-s3", "A-s4", "A-s5", "A-s6"}
    assert all(path["method"] == "inferred" for path in row["candidates"])
    assert all(path["status"] == "candidate" for path in row["candidates"])


def test_unique_candidate_path_stays_candidate_and_does_not_create_single_group():
    d1, d2 = "inv-d1", "inv-d2"
    tracks = [
        dict(uid="d1-m1", original_code="MPPT1", parent=_confirmed(d1)),
        dict(uid="d1-m2", original_code="MPPT2", parent=_confirmed(d1)),
        dict(uid="d2-m2", original_code="MPPT2", parent=_confirmed(d2)),
        dict(uid="d2-m3", original_code="MPPT3", parent=_confirmed(d2)),
    ]
    links = [dict(string_uid="s07", code="S07", inverter=_unresolved([d1]),
                  mppt=_unresolved(["d2-m2", "d1-m1", "d2-m3", "d1-m2"]))]
    snapshot = _station(
        [dict(uid=d1, original_code="INV01", access_diagram=dict(status="present")),
         dict(uid=d2, original_code="INV02", access_diagram=dict(status="present"))], tracks, links,
    )
    devices = _devices([
        dict(id="A", name="1号逆变器", mppts=[
            dict(id="A-m1", mpptNo=1, strings=[dict(id="A-idle", stringNo=1, isMain=False)]),
            dict(id="A-m2", mpptNo=2, strings=[dict(id="A-s2", stringNo=3, isMain=True)]),
        ]),
        dict(id="B", name="2号逆变器", mppts=[
            dict(id="B-m2", mpptNo=2, strings=[dict(id="B-s2", stringNo=1, isMain=True)]),
            dict(id="B-m3", mpptNo=3, strings=[dict(id="B-s3", stringNo=2, isMain=True)]),
        ]),
    ])

    mapping = associate(snapshot, devices, drawing_version="v1")
    row = mapping["strings"]["s07"]
    assert row["status"] == "candidate" and row["device_string_id"] is None
    assert row.get("device_inverter_id") is None
    assert len(row["candidates"]) == 1
    path = row["candidates"][0]
    assert path["parent_pair"] == [d1, "A"]
    assert path["device_string_id"] == "A-s2" and path["status"] == "candidate"
    assert mapping["groups"] == [] and "group_id" not in row


def test_unresolved_candidates_exclude_already_confirmed_device_strings():
    d1 = "inv-d1"
    tracks = [dict(uid="d1-m1", original_code="MPPT1", parent=_confirmed(d1))]
    links = [
        dict(string_uid="s1", code="S01", inverter=_confirmed(d1), mppt=_confirmed("d1-m1"), order=1),
        dict(string_uid="s2", code="S02", inverter=_unresolved([d1]), mppt=_unresolved(["d1-m1"])),
    ]
    snapshot = _station([dict(uid=d1, original_code="INV01")], tracks, links)
    devices = _devices([dict(id="A", name="1号逆变器", mppts=[
        dict(id="A-m1", mpptNo=1, strings=[
            dict(id="A-s1", stringNo=1, isMain=True),
            dict(id="A-s2", stringNo=2, isMain=True),
        ]),
    ])])

    mapping = associate(snapshot, devices, drawing_version="v1")
    assert mapping["strings"]["s1"]["status"] == "confirmed"
    assert mapping["strings"]["s1"]["device_string_id"] == "A-s1"
    row = mapping["strings"]["s2"]
    assert row["status"] == "candidate"
    assert [path["device_string_id"] for path in row["candidates"]] == ["A-s2"]
    assert "s2" in mapping["strings"] and mapping["summary"]["confirmed_strings"] == 1


def test_association_pdf_crop_contains_both_disputed_labels_and_excludes_unrelated_area():
    import pymupdf
    from pv_agent.association_review import _original

    with pymupdf.open() as doc:
        page = doc.new_page(width=1000, height=800)
        for x, color in [(100, (1, 0, 0)), (200, (0, 1, 0)), (800, (0, 0, 1))]:
            page.draw_rect((x, 200, x+10, 210), color=color, fill=color)
        image = _original(doc.tobytes(), "drawing.pdf", dict(kind="pdf_page", page=1),
                          [[100, 200, 110, 210], [200, 200, 210, 210]])
    pixmap = pymupdf.Pixmap(image)
    assert pixmap.width < 1000 and pixmap.height < 800
    line = {pixmap.pixel(x, pixmap.height//2) for x in range(pixmap.width)}
    assert {(255, 0, 0), (0, 255, 0)} <= line and (0, 0, 255) not in line
