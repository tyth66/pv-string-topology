"""Public delivery and recovery must work without a region selection."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pymupdf
import pytest

pytest.importorskip("opensandbox")

from pv_agent.delivery import recover_delivery
from pv_agent.gateway import Gateway, client_for
from pv_agent.pi_booklet import BookletTools
from pv_topology.contracts.association import associate, project, validate_mapping
from pv_topology.contracts.bundle import read_bundle
from pv_topology.contracts.device_snapshot import read_devices
from pv_topology.workflow.fact_validation import DrawingInventory, validate
from test_agent_gateway import _settings
from test_drawing_facts import explain_access, judgment, read_drawing
from test_minimal_pipeline import wiring_pdf


def access_pdf(path, *, table=False):
    wiring_pdf(path, code="INV1-01" if table else "Q1-01")
    with pymupdf.open(path) as pdf:
        page = pdf.new_page(width=200, height=100)
        if table:
            from test_engineering_access import _table_section
            _table_section(page, 15, "INV1", [
                dict(mppt="MPPT2", terminal="1", string="/", count=None),
                dict(mppt="MPPT1", terminal="2", string="01", count=2),
            ])
        else:
            page.insert_text((10, 50), "INV1 MPPT1 DC2 Q1-01")
        pdf.saveIncr()
    context = DrawingInventory.from_bytes(path.read_bytes())
    doc = read_drawing(path, context.inventory_id)
    doc["survey"].append(dict(unit_id="U2", roles=["access"], decision="reference", refs=["A"], basis="接入表"))
    doc["evidence"].append(dict(id="A", unit_id="U2", bbox=[0, 0, 200, 100], observation="首行接入"))
    doc["claims"].append(dict(field="access_diagram", value="present", refs=["A"], basis="端子表"))
    for kind, code in (("inverter", "INV1"), ("mppt", "MPPT1"), ("terminal", "DC2")):
        doc["objects"].append(dict(id=code, kind=kind, original_code=code, refs=["A"]))
    doc["relations"].extend([
        dict(id="R2", kind="string_connections", subject="S1", inverter=judgment("INV1", "A"),
             mppt=judgment("MPPT1", "A"), terminal=judgment("DC2", "A"),
             connection_order=dict(judgment(1, "A"), direction="从上往下")),
        dict(id="R3", kind="mppt_inverters", subject="MPPT1", target=judgment("INV1", "A")),
        dict(id="R4", kind="terminal_mppts", subject="DC2", target=judgment("MPPT1", "A")),
    ])
    return doc


def devices():
    strings = [dict(id="idle", stringNo=1, isMain=False, componentCount=0),
               dict(id="active", stringNo=2, isMain=True, componentCount=2)]
    mppt = dict(id="mppt", mpptNo=1, strings=strings)
    tree = dict(plantId="1", version="1", inverters=[dict(id="inv", name="INV1", mppts=[mppt])])
    return dict(plant_id="1", result=dict(code=200, message="success",
                data=dict(ref_plant_id="1", electrical_structure=tree)))


def submit(root, path, doc, references=None, prepare=None, *, settings=None, difference_basis=""):
    events = []
    gateway = Gateway(root, client_for(root), settings or _settings(), None, lambda s, d: events.append((s, d)))

    async def run():
        async with gateway.client:
            await gateway.bind(path.name, references or {}, inventory_only=True)
            bridge = BookletTools(gateway, Mock(), [], path, root / "facts", None, references=references)
            sandbox = AsyncMock()

            async def call(action, **kwargs):
                reply = await bridge.invoke("drawing_facts", dict(action=action, **kwargs), sandbox)
                return reply if "error" in reply else json.loads(reply["content"][0]["text"])

            manifest = await call("inventory")
            if prepare:
                prepare(manifest)
            sandbox.read.return_value = json.dumps(doc).encode()
            result = await call("validate")
            if references and not prepare:
                assert "INVENTORY_MISMATCH" in [i["code"] for i in result["issues"]]
                assert "error" in await call("submit", review_id="0" * 64)
                assert not gateway.delivery
                return
            views = [(await call("view", unit_id=k["unit_id"]))["view_id"] for k in manifest["units"]]
            digest = result["facts_digest"]
            if references:
                missing = await call("review", view_ids=views[:-1], basis="漏查末页", facts_digest=digest)
                assert "review_id" not in missing
                assert "INCOMPLETE_PAGE_VIEW" in [issue["code"] for issue in missing["issues"]]
                assert not (root / "facts/baseline.json").exists()
            review = await call("review", view_ids=views, basis="已核对全册走线和接入", facts_digest=digest,
                                difference_basis=difference_basis)
            assert "review_id" in review, review
            assert not gateway.delivery
            assert "error" in await call("submit", review_id="../bad")
            assert review["submission"] == {"action": "submit", "review_id": review["review_id"]}
            for extra in ({"scope": "S1"}, {"facts_digest": digest, "basis": "全图"}):
                rejected = await call(**review["submission"], **extra)
                assert "INVALID_SUBMISSION" in rejected["error"]
                assert all(key in rejected["error"] for key in extra)
            assert not (root / "accepted.json").exists()
            result = await call(**review["submission"])
            assert "accepted" in result, result
            assert events[-1][1]["publication"]["version"] == result["accepted"]
            assert not gateway.receipt.exists()
    asyncio.run(run())
    return gateway


def test_accepted_facts_recover_and_attach_enabled_port(tmp_path):
    path = tmp_path / "main.pdf"
    doc = access_pdf(path, table=True)
    gateway = submit(tmp_path, path, doc)
    accepted = gateway.delivery
    task = gateway.task
    inputs = gateway.store.station_inputs(task, gateway.store.read_task(task))
    snapshot = read_bundle(accepted.bundle(task, inputs))
    assert snapshot.report["status"] == "completed"
    item = snapshot.strings(1, 1)["items"][0]
    assert item["connection"]["connection_order"]["value"] == 1
    assert [m["geometry"]["polygon"] for m in item["modules"]] == [row["polygon"] for row in doc["objects"][:2]]
    assert len({row["unit_uid"] for row in item["evidence"]}) == 2
    tree = read_devices(devices(), "1")
    mapping = associate(snapshot, tree, drawing_version=accepted.version)
    validate_mapping(mapping, snapshot, tree)
    ports = project(mapping, snapshot, tree)["inverters"][0]["mppts"][0]["strings"]
    assert ports[1]["association"]["module_uids"] == item["series"]["module_uids"]
    assert not ports[0].get("association", {}).get("module_uids")
    restored, errors = recover_delivery(tmp_path, task, None, gateway.settings)
    assert not errors and restored.version == accepted.version
    assert restored.snapshot == accepted.snapshot
    baseline = tmp_path / "facts" / "baseline.json"
    record = json.loads(baseline.read_bytes())
    record["facts"]["relations"][1]["connection_order"]["value"] = 2
    baseline.write_text(json.dumps(record))
    restored, errors = recover_delivery(tmp_path, task, None, gateway.settings)
    assert not restored and errors[0]["type"] == "stale_accepted"


def test_published_snapshot_keeps_methods_inferred_codes_and_equipment_fields(tmp_path):
    path = tmp_path / "main.pdf"
    doc = access_pdf(path)
    string = next(obj for obj in doc["objects"] if obj["kind"] == "string")
    string.update(original_code="S01", label_status="inferred", inferred_code="Q1-01",
                  label_basis="接入表与走线关系相互印证")
    inverter = next(obj for obj in doc["objects"] if obj["kind"] == "inverter")
    inverter.update(name="INV-1", model="KTL", usage_status="used",
                    polygon=[[10, 10], [30, 10], [30, 30], [10, 30]])
    connection = next(rel for rel in doc["relations"] if rel["kind"] == "string_connections")
    connection["inverter"]["method"] = "reasoned"
    connection["mppt"]["method"] = "observed"
    connection["terminal"]["method"] = "reasoned"
    connection["connection_order"]["method"] = "reasoned"
    gateway = submit(tmp_path, path, doc)
    accepted = gateway.delivery
    inputs = gateway.store.station_inputs(gateway.task, gateway.store.read_task(gateway.task))
    snapshot = read_bundle(accepted.bundle(gateway.task, inputs))
    string_row, = snapshot.topology["strings"]
    assert (string_row["code"], string_row["original_code"], string_row["inferred_code"],
            string_row["label_status"], string_row["label_basis"]) == (
        "Q1-01", "S01", "Q1-01", "inferred", "接入表与走线关系相互印证")
    inverter_row, = snapshot.topology["inverters"]
    assert (inverter_row["name"], inverter_row["model"], inverter_row["usage_status"]) == (
        "INV-1", "KTL", "used")
    assert inverter_row["geometry"]["polygon"] == [[10, 10], [30, 10], [30, 30], [10, 30]]
    link, = snapshot.topology["relations"]["string_connections"]
    assert link["inverter"]["method"] == "reasoned"
    assert link["mppt"]["method"] == "observed"
    assert link["terminal"]["method"] == "reasoned"
    assert link["connection_order"]["method"] == "reasoned"


def test_unresolved_connections_remain_unresolved(tmp_path):
    path = tmp_path / "main.pdf"
    wiring_pdf(path)
    doc = read_drawing(path, DrawingInventory.from_bytes(path.read_bytes()).inventory_id)
    explain_access(doc)
    gateway = submit(tmp_path, path, doc)
    snapshot = gateway.delivery.snapshot
    assert snapshot.report["status"] == "completed_with_unresolved"
    assert {i["field"] for i in snapshot.issues["issues"]} == {"inverter", "mppt", "terminal"}
    assert all(i["attempts"] for i in snapshot.issues["issues"])


def test_incomplete_order_preserves_both_wired_segments(tmp_path):
    path = tmp_path / "main.pdf"
    doc = access_pdf(path)
    with pymupdf.open(path) as pdf:
        page = pdf[0]
        page.add_redact_annot((34, 30, 80, 43))
        page.apply_redactions(graphics=0)
        page.insert_text((34, 41), "Q1-01(4)", fontsize=8)
        for index, obj in enumerate(doc["objects"][:2], 3):
            polygon = [[x, y + 25] for x, y in obj["polygon"]]
            page.draw_rect((*polygon[0], *polygon[2]))
            doc["objects"].append(dict(id=f"M{index}", kind="module", refs=["lower"], polygon=polygon))
        page.draw_line((25, 70), (84, 70))
        page.insert_text((34, 66), "Q1-01(4)", fontsize=8)
        page.insert_text((19, 72), "+", fontsize=8)
        page.insert_text((86, 72), "-", fontsize=8)
        pdf.saveIncr()
    context = DrawingInventory.from_bytes(path.read_bytes())
    doc["inventory_id"] = context.inventory_id
    doc["objects"][2].update(declared_module_count=4, refs=["path", "lower"])
    doc["evidence"][3]["observation"] = "Q1-01(4)"
    doc["evidence"].append(dict(id="lower", unit_id="U1", bbox=[18, 57, 92, 76], observation="下排接线"))
    series = doc["relations"][0]
    members = ["M1", "M2", "M3", "M4"]
    series["membership"] = series["order"] = judgment(members, "path", "lower")
    series["edges"].append({"from": "M3", "to": "M4", "refs": ["lower"]})
    assert "SERIES_EDGE_MISMATCH" in validate(json.dumps(doc), context=context).blocking
    series["order"] = dict(judgment(None, "path", "lower"), basis="两排之间缺少连线")
    doc["gaps"].append(dict(target="R1", field="order", refs=["path", "lower"], candidates=["M2", "M3"],
                            attempts=["沿两排追踪接线"], reason="跨排连接未标明"))
    snapshot = submit(tmp_path, path, doc).delivery.snapshot
    result, = snapshot.topology["relations"]["series"]
    assert result["ordered_module_uids"] is None
    positions = {m["uid"]: tuple(m["geometry"]["polygon"][0]) for m in snapshot.topology["modules"]}
    segments = [[positions[mid] for mid in segment] for segment in result["confirmed_segments"]]
    assert sorted(segments) == [[(32, 40), (60, 40)], [(32, 65), (60, 65)]]
    assert [edge["module_uids"] for edge in result["edge_observations"]] == result["confirmed_segments"]
    gap, = snapshot.issues["issues"]
    assert gap["field"] == "order" and len(gap["candidate_uids"]) == 2


def test_primary_only_cannot_publish_over_reference_drawings(tmp_path):
    path = tmp_path / "main.pdf"
    doc = access_pdf(path)
    wiring_pdf(tmp_path / "ref1.pdf")
    submit(tmp_path, path, doc, {"ref1": "ref1.pdf"})


def test_connection_order_requires_access_page_evidence(tmp_path):
    path = tmp_path / "main.pdf"
    doc = access_pdf(path)
    context = DrawingInventory.from_bytes(path.read_bytes())
    doc["relations"][1]["connection_order"]["refs"] = ["path"]
    assert "ACCESS_EVIDENCE_REQUIRED" in validate(json.dumps(doc), context=context).blocking


def test_access_reference_can_be_a_cad_layout(tmp_path):
    import ezdxf

    path = tmp_path / "main.pdf"
    doc = access_pdf(path)
    with pymupdf.open(path) as pdf:
        pdf.delete_page(1)
        pdf.saveIncr()
    cad = ezdxf.new()
    layout = cad.modelspace()
    frame = layout.add_lwpolyline([(0, 0), (200, 0), (200, 100), (0, 100)], close=True)
    layout.add_text("INV1 MPPT1 DC2 Q1-01", dxfattribs={"insert": (10, 50), "height": 5})
    cad.saveas(tmp_path / "ref1.dxf")

    def prepare(manifest):
        assert {u["source_id"] for u in manifest["units"]} == {"main", "ref1"}
        model, = [r for r in manifest["units"] if r.get("layout") == "Model"]
        doc["inventory_id"] = manifest["inventory_id"]
        doc["survey"][1]["unit_id"] = model["unit_id"]
        doc["evidence"][-1].update(unit_id=model["unit_id"], entity_handles=[frame.dxf.handle])
        for unit in manifest["units"]:
            if unit.get("layout") and unit != model:
                doc["survey"].append(dict(unit_id=unit["unit_id"], roles=["notes"], decision="ignore",
                                          refs=["blank"], basis="空白布局"))
                doc["evidence"].append(dict(id="blank", unit_id=unit["unit_id"], bbox=unit["bbox"], observation="空白"))

    gw = submit(tmp_path, path, doc, {"ref1": "ref1.dxf"}, prepare)
    snapshot = gw.delivery.snapshot
    assert snapshot.report["coverage"]["total_units"] == len(doc["survey"])
    assert len(snapshot.evidence["sources"]) == 2
    ev, = [e for e in snapshot.evidence["evidence"] if e.get("entity_handles")]
    assert ev["entity_handles"] == [frame.dxf.handle]
    assert snapshot.topology["relations"]["string_connections"][0]["connection_order"]["evidence_uids"] == [ev["uid"]]
    (tmp_path / "ref1.dxf").write_bytes(b"changed")
    recovered, errors = recover_delivery(tmp_path, gw.task, None, gw.settings)
    assert not recovered and errors


def test_cad_handle_must_identify_geometry_in_its_own_layout(tmp_path):
    import ezdxf

    path = tmp_path / "main.dxf"
    cad = ezdxf.new()
    frame = cad.modelspace().add_lwpolyline([(0, 0), (200, 0), (200, 100), (0, 100)], close=True)
    other = list(cad.layouts)[1].add_line((10, 10), (20, 20))
    cad.saveas(path)
    inventory = DrawingInventory.from_sources({"main": ("drawing.dxf", path.read_bytes(), path)})
    doc = access_pdf(tmp_path / "book.pdf")
    doc["inventory_id"] = inventory.inventory_id
    doc["evidence"] = [dict(id=r["id"], unit_id="L1", observation="模型空间", bbox=[0, 0, 200, 100])
                       for r in doc["evidence"]]
    for handle in (cad.layers.get("0").dxf.handle, other.dxf.handle, "BAD"):
        doc["evidence"][0]["entity_handles"] = [handle]
        assert "INVALID_PRIMITIVE" in validate(json.dumps(doc), context=inventory, scope="S1").blocking
    doc["evidence"][0]["entity_handles"] = [frame.dxf.handle]
    assert not validate(json.dumps(doc), context=inventory, scope="S1").blocking


def test_revise_published_facts_on_original_path(tmp_path):
    from copy import deepcopy
    from pv_topology.contracts.fact_revision import FactParent

    path = tmp_path / "main.pdf"
    corrected = access_pdf(path)
    # The wiring label is unavailable, so the association revision relies on the other sheet.
    with pymupdf.open(path) as pdf:
        pdf[0].add_redact_annot((34, 30, 78, 42))
        pdf[0].apply_redactions(graphics=0)
        pdf.saveIncr()
    corrected["inventory_id"] = DrawingInventory.from_bytes(path.read_bytes()).inventory_id
    original = deepcopy(corrected)
    original["objects"][2]["original_code"] = "Q1-02"
    gateway = submit(tmp_path, path, original)
    accepted = gateway.delivery
    snapshot = accepted.snapshot
    string, = snapshot.topology["strings"]
    ref, = string["evidence_uids"]
    evidence = next(row for row in snapshot.evidence["evidence"] if row["uid"] == ref)
    finding = dict(source_version=accepted.version, reason="核对原图组串标记",
                   drawing_uids=[string["uid"]], unit_uids=[evidence["unit_uid"]], evidence_uids=[ref],
                   discrepancy=dict(field="original_code", extracted="Q1-02", observed="Q1-01"))
    baseline = (tmp_path / "facts/baseline.json").read_bytes()
    settings = _settings(revision_finding=finding)
    settings._fact_parent = FactParent.load(gateway.task, snapshot, json.loads(baseline), finding)
    corrected["parent"] = accepted.version
    root = tmp_path / "revision"
    root.mkdir()
    (root / path.name).write_bytes(path.read_bytes())
    revised = submit(root, root / path.name, corrected, settings=settings, difference_basis="端子表与接线图均为 Q1-01")
    new = revised.delivery
    assert new.version != accepted.version
    assert new.snapshot.topology["strings"][0]["uid"] == string["uid"]
    assert new.snapshot.topology["strings"][0]["original_code"] == "Q1-01"
    proof, = new.snapshot.evidence["source_reviews"]
    assert proof["revision"]["parent"] == accepted.version
    assert proof["revision"]["discrepancy"] == finding["discrepancy"]
    assert proof["review_id"] != snapshot.evidence["source_reviews"][0]["review_id"]
    assert (tmp_path / "facts/baseline.json").read_bytes() == baseline
    restored, errors = recover_delivery(root, revised.task, None, settings)
    assert not errors and restored.version == new.version
    assert not recover_delivery(root, revised.task, None, gateway.settings)[0]
    parent = settings._fact_parent
    with pytest.raises(ValueError, match="REVISION_TARGET_MISMATCH"):
        parent.verify(snapshot, "")
    with pytest.raises(ValueError, match="REVISION_BASIS_REQUIRED"):
        parent.verify(new.snapshot, "")
    with pytest.raises(ValueError, match="REVISION_SOURCE_MISMATCH"):
        FactParent.load(gateway.task, snapshot, json.loads(baseline), dict(finding, drawing_uids=["other"]))
    wrong = deepcopy(new.snapshot)
    wrong.topology["strings"][0]["evidence_uids"] = wrong.topology["inverters"][0]["evidence_uids"]
    with pytest.raises(ValueError, match="REVISION_EVIDENCE_MISMATCH"):
        parent.verify(wrong, "只看了错误页")
    wrong = deepcopy(new.snapshot)
    next(e for e in wrong.evidence["evidence"] if e["uid"] == ref)["bbox"] = [0, 0, 10, 10]
    with pytest.raises(ValueError, match="REVISION_EVIDENCE_MISMATCH"):
        parent.verify(wrong, "同一页不相交的区域")
    wrong = deepcopy(new.snapshot)
    wrong.topology["relations"]["series"][0]["module_uids"].pop()
    with pytest.raises(ValueError, match="REVISION_TARGET_MISMATCH"):
        parent.verify(wrong, "成员被替换")
    from pv_agent.fact_baseline import revision_inventory

    context = revision_inventory(DrawingInventory.from_bytes(path.read_bytes()), settings)
    for version in (None, "unrelated"):
        result = validate(json.dumps(dict(corrected, parent=version)), context=context)
        assert "REVISION_PARENT_MISMATCH" in result.blocking
    other = tmp_path / "other.pdf"
    wiring_pdf(other)
    with pytest.raises(ValueError, match="REVISION_SOURCE_MISMATCH"):
        revision_inventory(DrawingInventory.from_bytes(other.read_bytes()), settings)


def test_connection_conflict_is_traceable_across_candidate_edits(tmp_path):
    path = tmp_path / "drawing.pdf"
    doc = access_pdf(path)
    context = DrawingInventory.from_bytes(path.read_bytes())
    doc["objects"].append(dict(id="INV2", kind="inverter", refs=["A"]))
    doc["relations"][1]["inverter"] = judgment("INV2", "path")
    bad = json.dumps(doc)
    issue, = validate(bad, context=context, scope="R2").issues
    assert issue["code"] == "PARENT_MISMATCH"
    assert issue["expected"] == "INV1" and issue["observed"] == "INV2"
    assert issue["fields"] == ["/relations/1/inverter", "/relations/2/target"]
    assert issue["refs"] == ["A", "path"]
    assert {v["unit_id"] for v in issue["next_views"]} == {"U1", "U2"}
    assert all(v["action"] == "view" for v in issue["next_views"])

    from pv_topology.workflow.fact_validation import diagnose

    doc["relations"].reverse()
    doc["objects"].reverse()
    doc["relations"][-1]["edges"] = []
    changed = json.dumps(doc)
    result = diagnose(changed, context=context, previous=bad)
    parent, edge = result["issues"]
    assert parent["issue_id"] == issue["issue_id"]
    assert parent["fields"] == ["/relations/2/inverter", "/relations/1/target"]
    assert edge["code"] == "SERIES_EDGE_MISMATCH"
    assert edge["fields"] == ["/relations/3/order", "/relations/3/edges"]
    assert edge["locations"] == [{"unit_id": "U1", "bbox": [24, 31, 85, 51]}]
    assert result["delta"]["persisting"] == [parent["issue_id"]]
    assert result["delta"]["added"] == [edge["issue_id"]]
    assert result["delta"]["absent"] == []
    doc["relations"][2]["inverter"] = judgment("INV1", "A")
    result = diagnose(json.dumps(doc), context=context, previous=changed)
    assert result["delta"]["absent"] == [parent["issue_id"]]
    assert result["delta"]["persisting"] == [edge["issue_id"]]
    assert result["summary"]["blocking"] == 1


def test_validation_delta_requires_comparable_candidates(tmp_path):
    from pv_topology.workflow.fact_validation import diagnose

    path = tmp_path / "drawing.pdf"
    doc = access_pdf(path)
    context = DrawingInventory.from_bytes(path.read_bytes())
    raw = json.dumps(doc)
    for invalid in ("{", json.dumps(dict(doc, inventory_id="other")), json.dumps(dict(doc, parent="other"))):
        for left, right in ((raw, invalid), (invalid, raw)):
            result = diagnose(right, context=context, previous=left)
            assert result["delta"]["unavailable"] and "absent" not in result["delta"]
    doc["objects"].append(dict(id="S2", kind="string", refs=["path"]))
    doc["relations"][0]["subject"] = "S2"
    result = diagnose(json.dumps(doc), context=context, scope="R1", previous=raw)
    assert result["delta"]["unavailable"] and "absent" not in result["delta"]


def test_unverified_access_cannot_close_a_physical_mppt(tmp_path):
    path = tmp_path / "main.pdf"
    accepted = submit(tmp_path, path, access_pdf(path)).delivery
    snapshot = accepted.snapshot
    link, = snapshot.topology["relations"]["string_connections"]
    assert set(link["source_checks"].values()) == {"not_checked"}
    tree = read_devices(devices(), "1")
    mapping = associate(snapshot, tree, drawing_version=accepted.version)
    assert not mapping["observations"].get("string_scopes")
    assert mapping["summary"]["confirmed_strings"] == mapping["summary"]["attached_modules"] == 0
    assert mapping["summary"]["candidate_device_strings"] == ["active"]
    ports = project(mapping, snapshot, tree)["inverters"][0]["mppts"][0]["strings"]
    assert all(not port.get("association", {}).get("module_uids") for port in ports)
    with pytest.raises(ValueError, match="verified terminal coverage"):
        associate(snapshot, tree, drawing_version=accepted.version, observations={"string_scopes": [
            dict(drawing_uids=[link["string_uid"]], device_ids=["active"], basis="未验证端子",
                 evidence_uids=link["terminal"]["evidence_uids"])
        ]})
