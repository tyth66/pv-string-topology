"""Frozen two-page trial. Only the PDF is an input to the investigation."""
from copy import deepcopy
import json
from hashlib import sha256
from pathlib import Path

import pytest

from pv_topology.contracts.association import associate, project
from pv_topology.contracts.device_snapshot import read_devices
from pv_topology.workflow.fact_validation import DrawingInventory, validate
from pv_topology.workspace.fact_sources import observe_drawing, review_sources

FIXTURE = Path(__file__).parent / "fixtures" / "engineering"
PDF = (FIXTURE / "drawing.pdf").read_bytes()
TRUTH = json.loads((FIXTURE / "truth.json").read_bytes())
assert sha256(PDF).hexdigest() == TRUTH["input_sha256"]


def candidate(program=False):
    doc = json.loads((FIXTURE / "observations.json").read_bytes())
    if not program:
        doc["computations"].clear()
        del doc["scripts"]
    for row in doc["relations"]:
        if row["kind"] == "string_connections":
            row["connection_order"] = dict(value={"S07": 2, "S08": 1}[row["subject"]], status="confirmed",
                                           direction="端子号递增", refs=["E-T1"], basis="按端子号跳过空位")
    return doc


def rows(doc, kind):
    return [r for r in doc["relations"] if r["kind"] == kind]


def test_undirected_proof_binds_to_exact_members_and_route_evidence():
    from pv_topology.contracts.fact_snapshot import _relations
    from pv_topology.contracts.snapshot import series_edges

    doc = candidate()
    first, second = rows(doc, "series")
    first["order"].update(value=None, status="unresolved")
    first["edges"] = []
    ids = {o["id"]: o["id"] for o in doc["objects"] + doc["relations"]}
    key = first["id"]
    proof = dict(modules=first["membership"]["value"], refs=first["membership"]["refs"])

    def compile_path(item, membership="supported"):
        checked = {key: dict(membership=membership, order="unresolved")}
        result = _relations(doc, ids, lambda r: r["refs"], {}, checked, {key: item})
        return next(r for r in result["series"] if r["uid"] == key)

    series = compile_path(proof)
    assert not list(series_edges(series)) and not series["edge_observations"]
    assert [e["module_uids"] for e in series["unresolved_edges"]] == [
        sorted(pair) for pair in zip(proof["modules"], proof["modules"][1:])
    ]
    for bad in (dict(proof, refs=[]), dict(proof, refs=["foreign"]),
                dict(proof, modules=second["membership"]["value"]), dict(proof, modules=proof["modules"][:-1])):
        with pytest.raises(ValueError, match="Unbound undirected path"):
            compile_path(bad)
    with pytest.raises(ValueError, match="Unbound undirected path"):
        compile_path(proof, "unresolved")


def corrupt(doc, mode):
    first, second = rows(doc, "series")
    if mode == "owners":
        first["subject"], second["subject"] = second["subject"], first["subject"]
    elif mode == "members":
        for key in ("membership", "order", "edges"):
            first[key], second[key] = second[key], first[key]
    elif mode == "edges":
        order = first["order"]["value"]
        order[1], order[4] = order[4], order[1]
        first["edges"] = [{"from": a, "to": b, "refs": ["E-R07"]} for a, b in zip(order, order[1:])]
    elif mode == "missing":
        for row in rows(doc, "string_connections"):
            del row["connection_order"]
    elif mode == "access":
        a, b = rows(doc, "string_connections")
        for key in ("mppt", "terminal", "connection_order"):
            a[key], b[key] = b[key], a[key]
    elif mode == "ignore":
        doc["survey"][1].update(roles=["notes"], decision="ignore")
        doc["claims"][0].update(value="absent")
    elif mode == "omitted":
        missing = set(first["membership"]["value"]) | {first["subject"]}
        doc["objects"] = [o for o in doc["objects"] if o["id"] not in missing]
        doc["relations"] = [r for r in doc["relations"] if r["subject"] not in missing]


@pytest.mark.parametrize("mode,code", [
    ("members", "SERIES_OWNER_CONFLICT"), ("owners", "SERIES_OWNER_CONFLICT"),
    ("edges", "SERIES_EDGE_CONFLICT"), ("access", "ACCESS_VALUE_CONFLICT"),
    ("missing", "MISSING_CONNECTION_ORDER"), ("ignore", "ACCESS_SOURCE_CONFLICT"),
    ("omitted", "MISSING_SOURCE_STRING"),
])
def test_self_consistent_wrong_answers_cannot_be_reviewed(tmp_path, mode, code):
    context = DrawingInventory.from_bytes(PDF)
    doc = candidate()
    corrupt(doc, mode)
    raw = json.dumps(doc)
    report = validate(raw, context=context)
    assert code in report.blocking
    issue = next(i for i in report.issues if i["code"] == code)
    assert issue["locations"] and issue["next_views"]
    if mode == "omitted":
        assert report.requirements["total"] == 16 and report.requirements["missing"] == 6
    if mode == "missing":
        assert report.requirements == dict(total=16, confirmed=14, unresolved=0, missing=2, contradicted=0)
    if mode in ("members", "edges"):
        assert code in validate(raw, context=context, scope="S07").blocking
    views = [observe_drawing(tmp_path, context, "job", unit)[0]["view_id"] for unit in context.units()]
    result = review_sources(tmp_path, context, raw, task_id="job", facts_digest=report.facts_digest,
                            basis="两页", view_ids=views)
    assert "review_id" not in result and not (tmp_path / "fact-reviews").exists()


def test_inferred_string_keeps_printed_source_label_covered():
    context = DrawingInventory.from_bytes(PDF)
    doc = candidate()
    string = next(obj for obj in doc["objects"] if obj["kind"] == "string")
    printed = string["original_code"]
    string.update(label_status="inferred", original_code=printed,
                  inferred_code="S99", label_basis="duplicate")
    report = validate(json.dumps(doc), context=context)
    assert "MISSING_SOURCE_STRING" not in report.blocking


def devices():
    mppts = [dict(id=f"mppt{i}", mpptNo=i, strings=[
        dict(id=f"str{i}", stringNo=i+1, isMain=True, componentCount=6)]) for i in (2, 1)]
    mppts[1]["strings"].append(dict(id="idle", stringNo=1, isMain=False, componentCount=0))
    tree = dict(plantId="1", version="1", inverters=[dict(id="inv3", name="INV3", mppts=mppts)])
    return read_devices(dict(plant_id="1", result=dict(code=200, message="success",
                        data=dict(ref_plant_id="1", electrical_structure=tree))), "1")


def test_grounded_delivery_and_device_projection(tmp_path):
    from test_fact_delivery import submit
    path = tmp_path / "main.pdf"
    path.write_bytes(PDF)
    accepted = submit(tmp_path, path, candidate()).delivery
    assert accepted.acceptance()["confirmed_fields"] == 16
    snapshot = accepted.snapshot
    mapping = associate(snapshot, devices(), drawing_version=accepted.version)
    projected = project(mapping, snapshot, devices())
    ports = {s["id"]: s for mp in projected["inverters"][0]["mppts"] for s in mp["strings"]}
    assert not ports["idle"].get("association", {}).get("module_uids")
    top = snapshot.topology
    labels = {s["uid"]: s["code"] for s in top["strings"]}
    centers = {m["uid"]: [sum(axis)/4 for axis in zip(*m["geometry"]["polygon"])] for m in top["modules"]}
    for row in top["relations"]["series"]:
        truth = TRUTH["strings"][labels[row["string_uid"]]]
        assert row["membership_reverse_status"] == "supported"
        assert [centers[m] for m in row["ordered_module_uids"]] == truth["ordered_centers"]
        assert len(row["edge_observations"]) == 5
        assert ports[f"str{truth['connection_order']}"]["association"]["module_uids"] == row["module_uids"]


def test_unresolved_positions_do_not_disappear(tmp_path):
    from test_fact_delivery import submit
    doc = candidate()
    for row in rows(doc, "string_connections"):
        row["connection_order"].update(value=None, status="unresolved")
        del row["connection_order"]["direction"]
        doc["gaps"].append(dict(target=row["id"], field="connection_order", candidates=[], refs=["E-T1"],
                                attempts=["核对端子方向"], reason="待核对续表"))
    path = tmp_path / "main.pdf"
    path.write_bytes(PDF)
    accepted = submit(tmp_path, path, doc).delivery
    assert accepted.acceptance()["confirmed_fields"] == 14
    assert accepted.acceptance()["unresolved_fields"] == 2
    assert accepted.acceptance()["affected_strings"] == 2


def test_accepted_inference_is_counted_separately_from_gaps(tmp_path):
    from test_fact_delivery import submit
    doc = candidate()
    rows(doc, "string_connections")[0]["inverter"]["method"] = "reasoned"
    path = tmp_path / "main.pdf"
    path.write_bytes(PDF)
    receipt = submit(tmp_path, path, doc).delivery.acceptance()
    assert receipt["review_complete"] and receipt["reviewed_fields"] == receipt["confirmed_fields"] == 16
    assert receipt["inferred_fields"] == 1 and receipt["inferred_labels"] == 0
    assert receipt["affected_strings"] == 0


def test_holdout_keeps_physical_labels_and_direction(tmp_path):
    from pv_topology.evaluation.engineering import score_engineering
    from test_fact_delivery import submit
    path = tmp_path / "main.pdf"
    path.write_bytes(PDF)
    top = submit(tmp_path, path, candidate()).delivery.snapshot.topology
    score = score_engineering(top, TRUTH)
    assert score["counts"] == dict(correct_members=12, correct_directed_edges=10, correct=12, unmatched_strings=0)
    first, second = top["relations"]["series"]
    first["string_uid"], second["string_uid"] = second["string_uid"], first["string_uid"]
    swapped = score_engineering(top, TRUTH)["counts"]
    assert swapped["correct_members"] == swapped["correct_directed_edges"] == 0
    assert swapped["false_confirmation"] == 4
    first["string_uid"], second["string_uid"] = second["string_uid"], first["string_uid"]
    first["ordered_module_uids"].reverse()
    reversed_score = score_engineering(top, TRUTH)["counts"]
    assert reversed_score["correct_directed_edges"] == 5 and reversed_score["false_confirmation"] == 1


def test_program_identity_is_not_reassigned_when_receipt_is_regenerated():
    from dataclasses import replace
    import runpy

    import pymupdf
    from pv_topology.contracts.facts import facts_digest
    from pv_topology.workflow.fact_replay import ReplayRecord
    from pv_topology.workflow.fact_validation import RULES

    context = DrawingInventory.from_bytes(PDF)
    doc = candidate(program=True)
    with pymupdf.open(stream=PDF) as pdf:
        output = runpy.run_path(str(FIXTURE / "analysis.py"))["compute"]("U1", pdf[0])
    replay = ReplayRecord("job", context.inventory_id, facts_digest(doc), RULES, "0"*64, {}, {"C1": output})

    def check(record):
        return validate(json.dumps(doc), task_id="job", context=context, replay=record).blocking

    assert not check(replay)
    field = output["/relations/Ser07/membership"]
    field["identity"]["code"] = "INV3-08"
    assert "REPLAY_TARGET" in check(replay)
    output["/relations/Ser07/membership"] = field["value"]
    assert not check(replay)
    corrupt(doc, "owners")
    assert "REPLAY_BINDING" in check(replay)
    fresh = replace(replay, facts_digest=facts_digest(doc))
    assert "SERIES_OWNER_CONFLICT" in check(fresh)
    doc["computations"].clear()
    del doc["scripts"]
    for series in rows(doc, "series"):
        series["membership"]["method"] = "reasoned"
    assert "SERIES_OWNER_CONFLICT" in check(None)


def test_unpolarized_route_keeps_the_set_without_attaching_a_direction(tmp_path):
    import pymupdf
    from test_fact_delivery import submit

    doc = candidate()
    with pymupdf.open(stream=PDF) as pdf:
        page = pdf[0]
        for x, y, right, bottom, word, *_ in page.get_text("words"):
            if word in ("+", "-") and x == 60:
                page.add_redact_annot((x+2, y+5, right, bottom))
        page.apply_redactions(graphics=0)
        data = pdf.tobytes()
    context = DrawingInventory.from_bytes(data)
    doc["inventory_id"] = context.inventory_id
    for evidence in doc["evidence"]:
        evidence.pop("seqnos", None)
    assert "SERIES_DIRECTION_REQUIRED" in validate(json.dumps(doc), context=context).blocking
    series = rows(doc, "series")[0]
    series["order"].update(value=None, status="unresolved", basis="原图无极性")
    series["edges"] = []
    doc["gaps"].append(dict(target=series["id"], field="order", attempts=["复查端点"], candidates=["m01", "m06"],
                            reason="无极性", refs=["E-R07"]))
    path = tmp_path / "main.pdf"
    path.write_bytes(data)
    delivery = submit(tmp_path, path, doc).delivery
    snapshot = delivery.snapshot
    mapping = associate(snapshot, devices(), drawing_version=delivery.version)
    row, = [r for r in snapshot.topology["relations"]["series"] if r["ordered_module_uids"] is None]
    assert len(mapping["strings"][row["string_uid"]]["module_uids"]) == 6
    assert not row["edge_observations"]
    from pv_topology.evaluation.engineering import score_engineering
    truth = deepcopy(TRUTH)
    truth["strings"]["INV3-07"]["ambiguous"] = ["order"]
    score = score_engineering(snapshot.topology, dict(truth, category="ambiguous"))
    assert score["counts"]["reasonable_gap"] == 1 and score["false_confirmation_rate"] == 0


def test_real_clean_replay_and_relocated_archive(tmp_path):
    import asyncio
    import os
    from unittest.mock import AsyncMock, Mock

    if not os.getenv("PV_TEST_PI_SANDBOX_DOMAIN"):
        pytest.skip("Pi integration sandbox not configured")
    from pv_agent.fact_replay import replay_archive, replay_facts
    from pv_agent.settings import AgentSettings

    settings = AgentSettings(_env_file=None, sandbox_domain=os.environ["PV_TEST_PI_SANDBOX_DOMAIN"])
    context = DrawingInventory.from_bytes(PDF)
    doc = candidate(program=True)
    space = AsyncMock()
    space.read.return_value = (FIXTURE / "analysis.py").read_bytes()

    def run():
        return asyncio.run(replay_facts(settings, space, context, json.dumps(doc),
                                        task_id="job", output=tmp_path, budget=Mock()))

    result = run()
    assert "replay_id" in result, result["issues"]
    folder = tmp_path / "fact-replays" / result["replay_id"]
    relocated = folder.rename(tmp_path / result["replay_id"])
    checked = asyncio.run(replay_archive(settings, context, json.dumps(doc), task_id="job", folder=relocated,
                                         budget=Mock()))
    assert checked["replay_id"] == result["replay_id"]
    corrupt(doc, "owners")
    rerun = run()
    assert "replay_id" not in rerun
    assert "SERIES_OWNER_CONFLICT" in {issue["code"] for issue in rerun["issues"]}


def test_required_fields_include_missing_relation_and_exclude_absent_table():
    from pv_topology.contracts.facts import upgrade_facts

    context = DrawingInventory.from_bytes(PDF)
    doc = upgrade_facts(json.dumps(candidate()))
    doc["claims"].append(dict(doc["claims"][0], inverter_id="INV3"))
    removed = rows(doc, "string_connections")[0]
    doc["relations"].remove(removed)
    report = validate(json.dumps(doc), context=context)
    assert "MISSING_STRING_CONNECTIONS" in report.blocking
    assert report.requirements["total"] == 16 and report.requirements["missing"] == 4
    doc["relations"].append(removed)
    doc["claims"][1]["value"] = "absent"
    assert "ACCESS_SCOPE_CONFLICT" in validate(json.dumps(doc), context=context).blocking
    doc["claims"][1]["value"] = "present"
    next(obj for obj in doc["objects"] if obj["id"] == "T2")["usage_status"] = "unused"
    assert "UNUSED_DEVICE_CONNECTED" in validate(json.dumps(doc), context=context).blocking


def test_inverter_scopes_can_mix_absent_and_present_without_shrinking_the_other_scope(tmp_path):
    from test_fact_delivery import submit
    from pv_topology.contracts.facts import upgrade_facts

    doc = upgrade_facts(json.dumps(candidate()))
    doc["objects"].append(dict(id="INV4", kind="inverter", original_code="INV4", refs=["E-R08"]))
    doc["claims"] += [dict(doc["claims"][0], inverter_id="INV3"),
                      dict(doc["claims"][0], inverter_id="INV4", value="absent", refs=["E-R08"], basis="仅布置图")]
    path = tmp_path / "main.pdf"
    path.write_bytes(PDF)
    snapshot = submit(tmp_path, path, doc).delivery.snapshot
    assert {inv["original_code"]: inv["access_diagram"]["status"] for inv in snapshot.topology["inverters"]} == {
        "INV3": "present", "INV4": "absent"}
    doc["claims"].pop()
    assert "INVALID_ACCESS_SCOPE" in validate(json.dumps(doc), context=DrawingInventory.from_bytes(PDF)).blocking


def test_publication_rejects_dropped_rank_and_reverse_status(tmp_path):
    from pv_topology.contracts.integrity import validate_references
    from test_fact_delivery import submit
    path = tmp_path / "main.pdf"
    path.write_bytes(PDF)
    snapshot = submit(tmp_path, path, candidate()).delivery.snapshot
    bodies = deepcopy(snapshot.bodies())
    bodies["evidence"].pop("source_reviews")
    with pytest.raises(ValueError, match="source review"):
        validate_references(bodies)
    bodies = deepcopy(snapshot.bodies())
    del bodies["topology"]["relations"]["string_connections"][0]["connection_order"]
    with pytest.raises(ValueError, match="field verification"):
        validate_references(bodies)
    bodies = deepcopy(snapshot.bodies())
    del bodies["topology"]["relations"]["series"][0]["membership_reverse_status"]
    with pytest.raises(ValueError, match="reverse status"):
        validate_references(bodies)


def test_unreadable_bitmap_is_reported_and_cannot_supply_members(tmp_path):
    import pymupdf
    from test_fact_delivery import submit

    with pymupdf.open(stream=PDF) as source, pymupdf.open() as pdf:
        page = pdf.new_page(width=source[0].rect.width, height=source[0].rect.height)
        page.insert_image(page.rect, pixmap=source[0].get_pixmap())
        pdf.insert_pdf(source, from_page=1, to_page=1)
        data = pdf.tobytes()
    doc = candidate()
    doc["inventory_id"] = sha256(data).hexdigest()
    for e in doc["evidence"]:
        e.pop("seqnos", None)
    path = tmp_path / "main.pdf"
    path.write_bytes(data)
    accepted = submit(tmp_path, path, doc).delivery
    from pv_topology.evaluation.engineering import score_engineering
    score = score_engineering(accepted.snapshot.topology, dict(TRUTH, category="unsupported"))
    assert score["source_status"] == {"supported": 8, "not_checked": 4}
    assert accepted.acceptance()["not_checked_fields"] == 4
    assert accepted.acceptance()["source_checked_fields"] == 12
    assert accepted.acceptance()["reviewed_fields"] == 16 and accepted.acceptance()["review_complete"]
    assert accepted.acceptance()["confirmed_fields"] == 12
    mapping = associate(accepted.snapshot, devices(), drawing_version=accepted.version)
    assert all(not row["module_uids"] for row in mapping["strings"].values())
    assert all(not port.get("association", {}).get("module_uids")
               for mppt in project(mapping, accepted.snapshot, devices())["inverters"][0]["mppts"]
               for port in mppt["strings"])


def test_declared_duplicate_must_match_every_physical_route():
    import pymupdf

    with pymupdf.open(stream=PDF) as pdf:
        pdf.fullcopy_page(0)
        context = DrawingInventory.from_bytes(pdf.tobytes())
    doc = candidate()
    doc["inventory_id"] = context.inventory_id
    doc["evidence"].append(dict(id="repeat", unit_id="U3", bbox=context.units()["U3"]["bbox"],
                                observation="重复接线详图"))
    doc["survey"].append(dict(unit_id="U3", roles=["wiring"], decision="reference", duplicate_of="U1",
                              refs=["repeat"], basis="编号、轮廓位置、接线与极性均一致"))
    assert not validate(json.dumps(doc), context=context).blocking
    doc["survey"][-1]["duplicate_of"] = "U2"
    errors = validate(json.dumps(doc), context=context).blocking
    assert "DUPLICATE_SOURCE_CONFLICT" in errors and "MISSING_SOURCE_STRING" in errors


def test_dwg_and_reference_manifest_never_exposes_worker_paths(tmp_path):
    import ezdxf
    from pv_agent.pi_sandbox import sandbox_references
    from pv_topology.engineering import workspace

    path = tmp_path / "converted.dxf"
    cad = ezdxf.new()
    cad.modelspace().add_line((0, 0), (10, 20))
    cad.saveas(path)
    context = DrawingInventory.from_sources({"main": ("drawing.dwg", b"original", path),
                                             "sheet": ("ref0.pdf", PDF, None)})
    refs = sandbox_references(context)
    manifest = json.loads(refs["inventory"][1])
    assert str(tmp_path) not in str(manifest)
    assert refs["converted:main"] == ("/inputs/drawing.dwg.dxf", path.read_bytes())
    assert refs["sheet"] == ("/inputs/ref0.pdf", PDF)
    for row in manifest["units"]:
        if row["unit_id"] == "L1":
            assert row["source_ref"]["original_path"] == "/inputs/drawing.dwg"
            assert row["source_ref"]["drawing_sha256"] == sha256(path.read_bytes()).hexdigest()
        row["path"] = str(tmp_path / Path(row["path"]).name)
    for location, contents in refs.values():
        (tmp_path / Path(location).name).write_bytes(contents)
    index = tmp_path / "inventory.json"
    index.write_text(json.dumps(manifest))
    assert workspace.page("ref1-U2", inventory=index).page_number == 2
    assert workspace.page("L1", inventory=index).primitives()
    path.write_bytes(b"replacement")
    with pytest.raises(ValueError, match="INVENTORY_MISMATCH"):
        sandbox_references(context)


@pytest.mark.parametrize("field", ["membership", "order", "edges"])
def test_label_can_locate_the_owner_but_cannot_prove_the_wire(field):
    doc = candidate()
    series = rows(doc, "series")[0]
    item = series["edges"][0] if field == "edges" else series[field]
    item["refs"] = ["E-L07"]
    report = validate(json.dumps(doc), context=DrawingInventory.from_bytes(PDF))
    expected = "SERIES_MEMBERSHIP_EVIDENCE" if field == "membership" else "SERIES_EDGE_EVIDENCE"
    assert expected in report.blocking
    assert report.verification["Ser07"]["membership" if field == "membership" else "order"] == "insufficient"
