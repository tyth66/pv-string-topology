"""A repeated printed number is not a unique string identity."""
import asyncio
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pymupdf = pytest.importorskip("pymupdf")
pytest.importorskip("opensandbox")

from pv_agent import pi_association
from pv_agent.association_review import ReviewIncomplete
from pv_agent.settings import AgentSettings
from pv_topology.contracts.association import associate, project
from pv_topology.contracts.device_snapshot import read_devices
from pv_topology.tools import plan_evidence
from test_association import drawing, inverter
from test_device_snapshot import _payload


@pytest.fixture
def pair(monkeypatch):
    snapshot, _ = drawing({"N05": [["N05-1", "N05-2", "N05-3"]],
                           "N08": [["N08-1", "N05-2", "N08-3"]]}, access=False)
    with pymupdf.open() as doc:
        doc.new_page()
        doc.new_page()
        data = doc.tobytes()
    ev = snapshot.evidence
    ev["sources"] = [dict(uid="pdf", sha256=sha256(data).hexdigest())]
    ev["units"] = [dict(uid=uid, kind="pdf_page", page=i, layout=None, source_uid="pdf",
                        decision="extract" if i == 1 else "reference")
                   for i, uid in enumerate(("wire", "overview"), 1)]
    refs = {e["uid"]: e for e in ev["evidence"]}
    marks, paths, labels = [], [], []
    for i, inv in enumerate(snapshot.topology["inverters"]):
        code = inv["uid"]
        box = [0, 20+60*i, 10, 30+60*i]
        marks.append(dict(code=code, bbox=box, fill=[0, 1, 0]))
        refs[code].update(unit_uid="wire", bbox=box)
        ev["evidence"].append(dict(uid="overview-"+code, unit_uid="overview", bbox=box))
        inv.update(access_diagram={"status": "absent"}, evidence_uids=[code, "overview-"+code])
    for i, string in enumerate(snapshot.topology["strings"]):
        sid = string["uid"]
        x, y = 20+20*(i % 3), 15+60*(i // 3)
        color = [1, 0, 0] if i < 3 else [0, 0, 1]
        label = dict(code=string["original_code"], bbox=[x, y-4, x+5, y-1], seqnos=[i+100])
        labels.append(label)
        refs["ev-"+sid].update(unit_uid="wire", bbox=label["bbox"], seqnos=label["seqnos"])
        paths.append(dict(seqno=i, bbox_pt=[x, y, x+5, y+18], stroke=color, fill=color, type="fs"))
        ev["evidence"].append(dict(uid="route-"+sid, unit_uid="wire", bbox=[x-1, y-5, x+6, y+20], seqnos=[i]))
        string["evidence_uids"].append("route-"+sid)
        row = snapshot.topology["relations"]["series"][i]
        row.update(membership_reverse_status="supported", label_binding_status="supported")
        parent = snapshot.topology["relations"]["string_connections"][i]["inverter"]
        if i % 3 == 1:
            parent.update(status="unresolved", target_uid=None, candidates=[])
            snapshot.issues["issues"].append(dict(type="duplicate_label", target_uid=sid))
        else:
            parent.update(basis="cross_page_inverter_legend")
    monkeypatch.setattr(plan_evidence, "pdf_page", lambda page, detailed: dict(paths=paths))
    monkeypatch.setattr(plan_evidence, "boxed_groups", lambda paths: iter(marks))
    monkeypatch.setattr(plan_evidence, "original_labels", lambda page: iter(labels))
    devices = read_devices(_payload([inverter("8号逆变器", [[1, -2, 3, 4]]), inverter("5号逆变器", [[1, 2, 3]])]), "819")
    mapping = associate(snapshot, devices, drawing_version="v")
    assert mapping["summary"]["confirmed_strings"] == 0
    return SimpleNamespace(snapshot=snapshot, devices=devices, original_files={"main.pdf": data},
                           drawing_version="v", run_id="r", mapping=mapping, review_checkpoint={},
                           save_review=Mock(), save_experiment=Mock(return_value={}), paths=paths, labels=labels)


def test_two_frames_and_both_routes_required_for_inference(pair, monkeypatch):
    before = pair.snapshot.version("test", "time")
    async def run(source, output, prompt, settings, *, references, validate_candidate, tools, progress, resume_from):
        candidate, = json.loads(references["case"][1])["plan_candidates"]
        locator = candidate["locator"]
        assert set(locator["routes"]) == {"route-N05-2", "route-N08-2"}
        for bad in [dict(locator, routes=locator["routes"][:1]), dict(locator, device_id="8号逆变器"),
                    dict(locator, routes=["route-N05-1", "route-N08-2"])]:
            with pytest.raises(ValueError, match="plan"):
                validate_candidate({"models": [], "plans": [bad]})
        validate_candidate({"models": [], "plans": [locator]})
        return {"model_calls": 1}
    monkeypatch.setattr(pi_association, "run_experiment", run)
    settings = AgentSettings(_env_file=None)
    facts = asyncio.run(pi_association.investigate(pair, settings))
    m = associate(pair.snapshot, pair.devices, drawing_version="v", observations=facts)
    assert m["summary"]["confirmed_strings"] == 6
    assert pair.snapshot.version("test", "time") == before
    row = m["strings"]["N08-2"]
    assert row["label_status"] == "inferred" and row["original_code"] == "N05-2"
    assert row["inferred_code"] == "N08-2"
    assert row["device_string_id"] == "8号逆变器-s3"
    assert m["strings"]["N05-2"]["device_string_id"] == "5号逆变器-s2"
    project(json.loads(json.dumps(m)), pair.snapshot, pair.devices)
    pair.review_checkpoint = pair.save_review.call_args.args[0]
    pair.paths[4]["stroke"] = [1, 0, 0]
    with pytest.raises(ReviewIncomplete, match="plan"):
        asyncio.run(pi_association.investigate(pair, settings))


@pytest.mark.parametrize("problem", ["same_colour", "crosses", "swapped", "count", "missing_label",
                                     "unsupported", "same_side", "access", "already_linked", "duplicate_seqno"])
def test_insufficient_evidence_never_closes_either_inverter(pair, problem):
    if problem == "same_colour":
        for path in pair.paths:
            path.update(stroke=[1, 0, 0], fill=[1, 0, 0])
    elif problem == "crosses":
        pair.paths[1]["bbox_pt"][3] = 85
    elif problem == "swapped":
        pair.paths[1]["seqno"], pair.paths[4]["seqno"] = 4, 1
    elif problem == "count":
        pair.devices.inverters[0]["mppts"][0]["strings"][0]["isMain"] = False
    elif problem == "missing_label":
        pair.labels.pop()
    elif problem == "unsupported":
        pair.snapshot.topology["relations"]["series"][1]["membership_reverse_status"] = "insufficient"
    elif problem == "same_side":
        pair.paths[4].update(stroke=[1, 0, 0], fill=[1, 0, 0])
    elif problem == "access":
        pair.snapshot.topology["inverters"][1]["access_diagram"]["status"] = "pending"
    elif problem == "already_linked":
        pair.snapshot.topology["relations"]["string_connections"][1]["inverter"].update(
            target_uid="N05", status="confirmed")
    elif problem == "duplicate_seqno":
        pair.paths.append(pair.paths[1])
    assert not json.loads(pi_association._inputs(pair)[2]["case"][1])["plan_candidates"]


@pytest.mark.parametrize("change", ["side", "missing", "frame", "scope", "wrong_device", "occupancy"])
def test_replay_rejects_changed_device_occupancy_and_mixed_proofs(pair, change):
    from pv_topology.tools.plan_evidence import plan_candidates

    (_, proof), = plan_candidates(pair.snapshot, pair.original_files, pair.devices, pair.mapping)
    partition = proof["route_partitions"][0]
    if change == "side":
        partition["routes"]["N05-2"]["bbox"][3] = 92
    elif change == "missing":
        partition["routes"].pop("N05-1")
    elif change == "frame":
        partition["frames"]["N05"]["overview"] = "N05"
    elif change == "scope":
        proof["inverter_scopes"].pop()
    elif change == "wrong_device":
        a, b = proof["inverter_scopes"]
        a["device_ids"], b["device_ids"] = b["device_ids"], a["device_ids"]
    elif change == "occupancy":
        pair.devices.inverters[0]["mppts"][0]["strings"][1]["isMain"] = False
    with pytest.raises(ValueError, match="partition"):
        associate(pair.snapshot, pair.devices, drawing_version="v", observations=proof)


def test_equal_active_count_rematch_uses_new_ranks_not_cached_ports(pair):
    from pv_topology.tools.plan_evidence import plan_candidates

    (_, proof), = plan_candidates(pair.snapshot, pair.original_files, pair.devices, pair.mapping)
    payload = pair.devices.raw
    inventory = payload["result"]["data"]["electrical_structure"]["inverters"]
    inv = next(i for i in inventory if i["id"] == "8号逆变器")
    ports = inv["mppts"][0]["strings"]
    ports[1]["isMain"], ports[2]["isMain"] = True, False
    inventory.reverse()
    ports.reverse()
    devices = read_devices(payload, "819")
    result = associate(pair.snapshot, devices, drawing_version="v", observations=proof)
    assert result["strings"]["N08-2"]["device_string_id"] == "8号逆变器-s2"
    project(result, pair.snapshot, devices)


def test_pi_can_analyze_routes_but_delivery_requires_full_citations(pair):
    from pv_topology.contracts.route_partition import partition_links
    from pv_topology.tools.plan_evidence import plan_candidates

    (_, facts), = plan_candidates(pair.snapshot, pair.original_files, pair.devices, pair.mapping)
    proof, = facts["route_partitions"]
    analysis = {key: proof[key] for key in ("frames", "routes")}
    assert partition_links(pair.snapshot, analysis) == {"N05-2": ("N05", 2), "N08-2": ("N08", 2)}
    proof["evidence_uids"].remove("route-N05-1")
    with pytest.raises(ValueError, match="partition"):
        associate(pair.snapshot, pair.devices, drawing_version="v", observations=facts)
