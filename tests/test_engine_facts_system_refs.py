from test_minimal_pipeline import wiring_pdf

from pv_topology.workflow.engine_facts import build_engine_facts
from pv_topology.workflow.fact_validation import DrawingInventory


def test_engine_facts_uses_topology_system_refs_when_manifest_has_no_inventory(tmp_path):
    path = tmp_path / "book.pdf"
    wiring_pdf(path)
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    unit, = inventory.units().values()
    left, top, right, bottom = unit["bbox"]
    base = dict(source_id=unit["source_id"], unit_id=f"P{unit['page']}", page=unit["page"],
                coordinate_frame="pdf_display_pt")
    inverter_ref = dict(base, bbox=[left, top, left + 20, top + 10])
    mppt_ref = dict(base, bbox=[left + 20, top, left + 40, top + 10])
    topology = {
        "modules": {},
        "strings": [],
        "connection_observations": [],
        "devices": {
            "inverters": [
                dict(uid="inv1", code="INV01", original_code="INV01", code_source="drawing",
                     evidence_uids=[], geometry=None, usage_status="used"),
            ],
            "mppts": [
                dict(uid="mppt1", code="MPPT1", original_code="MPPT1", code_source="drawing",
                     evidence_uids=[], geometry=None, usage_status="used"),
            ],
            "terminals": [],
        },
        "system_inverters": [{
            "inverter_id": "INV01",
            "source_refs": [inverter_ref],
            "tracks": [dict(code="MPPT1", strings=[], source_ref=mppt_ref)],
        }],
        "relations": {
            "mppt_inverters": [dict(source_uid="mppt1", target=dict(target_uid="inv1"))],
            "terminals": [],
        },
    }
    exported = build_engine_facts(
        task={"sources": {"main": {}}},
        artifacts={"topology": topology, "manifest": {"source": {}}, "issues": {}},
        decisions={"P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"}},
        inventory=inventory,
    )

    assert exported["conversion_issues"] == []
    evidence = {row["id"]: row for row in exported["facts"]["evidence"]}
    objects = {obj["kind"]: obj for obj in exported["facts"]["objects"]}
    assert inverter_ref["bbox"] in [evidence[ref]["bbox"] for ref in objects["inverter"]["refs"]]
    assert mppt_ref["bbox"] in [evidence[ref]["bbox"] for ref in objects["mppt"]["refs"]]
