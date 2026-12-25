"""From native wiring and a terminal table to a partial projection with one independently unresolved set."""
from copy import deepcopy

import pymupdf

from pv_topology.contracts.association import associate, lookup_module, project
from pv_topology.contracts.bundle import read_bundle
from pv_topology.contracts.device_snapshot import read_devices
from pv_topology.evaluation.delivery import assess_delivery
from pv_topology.workflow.fact_inventory import DrawingInventory
from pv_topology.workspace.io import write_json_atomic
from test_association import inverter
from test_device_snapshot import _payload
from test_drawing_facts import judgment
from test_engineering_access import _table_section
from test_fact_delivery import submit


def _partial_pdf(path):
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=140, height=180)
        for n in (1, 2, 3):
            y = 50 * n
            if n != 2:
                for x in (32, 60):
                    page.draw_rect((x, y-5, x+20, y+5), color=(.4, .4, .4), width=.4)
                page.draw_line((25, y), (84, y), color=(0, .5, 0), width=.65)
                page.insert_text((19, y+2), "+", fontsize=8)
                page.insert_text((86, y+2), "-", fontsize=8)
            page.insert_text((34, y-4), f"INV1-0{n}(2)", fontsize=8)
        page = pdf.new_page(width=300, height=100)
        _table_section(page, 15, "INV1", [
            dict(mppt=f"MPPT{t}", terminal=str(t), string=code, count=2 if code != "/" else None)
            for t, code in enumerate(("01", "/", "02", "03"), 1)
        ])
        pdf.save(path)
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    refs = [dict(id="A", unit_id="U2", bbox=[0, 0, 300, 100], observation="端子2空闲，端子1、3、4接入")]
    objects = [dict(id="I", kind="inverter", original_code="INV1", refs=["A"])]
    relations = []
    gaps = []
    for n, terminal in enumerate((1, 3, 4), 1):
        string, port, ref, rid = f"S{n}", f"T{terminal}", f"E{n}", f"R{n}"
        y = n * 50
        refs.append(dict(id=ref, unit_id="U1", bbox=[10, y-20, 100, y+10], observation=f"INV1-0{n}"))
        objects.append(dict(id=string, kind="string", original_code=f"INV1-0{n}", refs=[ref]))
        objects.append(dict(id=port, kind="terminal", original_code=str(terminal), refs=["A"]))
        mppt = f"MPPT{terminal}"
        objects.append(dict(id=mppt, kind="mppt", original_code=mppt, refs=["A"]))
        relations.append(dict(id=f"PI{n}", kind="mppt_inverters", subject=mppt, target=judgment("I", "A")))
        members = None
        if n != 2:
            members = [f"M{n}a", f"M{n}b"]
            for key, x in zip(members, (32, 60)):
                objects.append(dict(id=key, kind="module", refs=[ref], polygon=[
                    [x, y-5], [x+20, y-5], [x+20, y+5], [x, y+5]]))
        else:
            for field in ("membership", "order"):
                gaps.append(dict(target=rid, field=field, refs=[ref, "A"], candidates=[],
                                 attempts=["对照接入表与走线位置"], reason="只见组串标号，未画组件及走线"))
        relations.extend([
            dict(id=rid, kind="series", subject=string, membership=judgment(members, ref),
                 order=judgment(members, ref),
                 edges=[{"from": members[0], "to": members[1], "refs": [ref]}] if members else []),
            dict(id=f"C{n}", kind="string_connections", subject=string, inverter=judgment("I", "A"),
                 mppt=judgment(mppt, "A"), terminal=judgment(port, "A"),
                 connection_order=dict(judgment(n, "A"), direction="端子递增跳过空位")),
            dict(id=f"P{n}", kind="terminal_mppts", subject=port, target=judgment(mppt, "A")),
        ])
    return dict(schema="drawing-facts/1", parent=None, inventory_id=inventory.inventory_id, gaps=gaps, computations=[],
                objects=objects, relations=relations, evidence=refs,
                claims=[dict(field="access_diagram", value="present", refs=["A"], basis="端子表")],
                survey=[dict(unit_id="U1", roles=["wiring"], decision="extract", refs=["E1", "E2", "E3"], basis="走线"),
                        dict(unit_id="U2", roles=["access"], decision="extract", refs=["A"], basis="接入表")])


def test_partial_delivery_from_original_keeps_only_independently_supported_members(tmp_path):
    path = tmp_path / "main.pdf"
    gateway = submit(tmp_path, path, _partial_pdf(path))
    accepted = gateway.delivery
    task = gateway.task
    inputs = gateway.store.station_inputs(task, gateway.store.read_task(task))
    bundle = accepted.bundle(task, inputs)
    write_json_atomic(tmp_path / "bundle.json", bundle)
    snapshot = read_bundle(bundle)
    assert snapshot.report["status"] == "completed_with_unresolved"
    inv = inverter("INV1", [[1], [-2], [3], [4]])
    ports = [s for m in inv["mppts"] for s in m["strings"]]
    for port in ports:
        port["componentCount"] = 2 if port["isMain"] else 0
    component_ids = {m["uid"]: f"physical-{i}" for i, m in enumerate(snapshot.topology["modules"])}
    raw = _payload([inverter("INV2", [[1, 2, 3]]), inv])

    def publish(name, answer):
        inventory = read_devices(deepcopy(raw), "819")
        mapping = associate(snapshot, inventory, drawing_version=accepted.version, component_ids=component_ids)
        projection = project(mapping, snapshot, inventory)
        report = assess_delivery(snapshot, inventory, mapping, projection, drawing_version=accepted.version, truth=answer)
        assert report["score"] == dict(expected=2, correct=2, wrong=[], missing=[], unscored_attachments=0)
        write_json_atomic(tmp_path / f"{name}.json", dict(delivery=report, devices=raw, mapping=mapping,
                                                        projection=projection, truth=answer))
        assert report["devices"]["attached_modules"] == 4
        assert report["devices"]["confirmed"] == 3
        assert report["devices"]["idle"] == 1
        assert {row["original_code"] for row in report["strings"].values()
                if not row["attached_module_uids"]} == {"INV1-02"}
        assert report["drawing"]["supported_membership"] == 2
        for target, row in report["strings"].items():
            for mid in row["attached_module_uids"]:
                reverse = lookup_module(mapping, snapshot, mid)
                assert (reverse["drawing_string_uid"], reverse["device_string_id"]) == (target, row["device_string_id"])
                assert reverse["component_id"] == component_ids[mid]
        return mapping

    answer = {"INV1-s1": dict(original_code="INV1-01", page=1, centers=[[42, 50], [70, 50]]),
              "INV1-s4": dict(original_code="INV1-03", page=1, centers=[[42, 150], [70, 150]])}
    first = publish("first", answer)
    ports[0].update(isMain=False, componentCount=0)
    ports[1].update(isMain=True, componentCount=2)
    inv["mppts"].reverse()
    answer["INV1-s2"] = answer.pop("INV1-s1")
    second = publish("rematch", answer)
    assert first["drawing_version"] == second["drawing_version"] and first["device_version"] != second["device_version"]
