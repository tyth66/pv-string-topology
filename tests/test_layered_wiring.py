import pytest

from pv_topology.engineering import layered_wiring
from pv_topology.workflow.diagram_verification import diagram_rows
from pv_topology.workflow.fact_validation import ValidationReport
from pv_topology.workflow.fact_verification import _verify_access


def _wire(y, seqno):
    a, b, c, d = (6, y - 1), (6, y + 1), (48, y - 1), (48, y + 1)
    return dict(seqno=seqno, type="fs", width_pt=0, fill=(0, 0, 0), bbox_pt=(6, y-1, 48, y+1),
                items=[("l", start, end) for start, end in [(a, b), (b, c), (c, a), (b, d), (d, c), (c, b)]])


def _plan():
    paths = []
    for seqno, x in enumerate((8, 28)):
        bounds = (x, 10, x + 20, 22)
        paths.append(dict(seqno=seqno, type="s", layer="组件", width_pt=.2, bbox_pt=bounds,
                          items=[("re", bounds)]))
    paths.append(_wire(16, 2))
    record = dict(page=1, words=[dict(text="S01(2)", bbox_pt=[10, 12, 23, 16])],
                  paths=paths, display_bbox_pt=[0, 0, 100, 100])
    notes = {"INV01": [dict(code="MPPT1", strings=["S01"], bbox=(30, 60, 64, 66), heading=(12, 60, 27, 66))]}
    return record, notes


def test_complete_unordered_pdf_layer_and_overprinted_cable():
    record, notes = _plan()
    record["paths"].append(_wire(16, 3))
    route, = layered_wiring.observe(record, notes).routes
    assert not route.directed and route.code == "S01"
    assert route.seqnos == [2, 3] and len(route.panels) == 2
    assert set(route.panels) == {(8, 10, 28, 22), (28, 10, 48, 22)}


@pytest.mark.parametrize("failure", ["missing_wire", "duplicate_panel", "wrong_count", "two_wires",
                                     "stray_panel", "extra_note", "duplicate_label", "partial_overlap"])
def test_incomplete_or_contested_cover_falls_back(failure):
    record, notes = _plan()
    paths = record["paths"]
    if failure == "missing_wire":
        paths.pop()
    if failure == "duplicate_panel":
        paths.append(dict(paths[0], seqno=3))
    if failure == "wrong_count":
        record["words"][0]["text"] = "S01(3)"
    if failure == "two_wires":
        paths.append(_wire(14, 3))
    if failure == "stray_panel":
        bounds = (50, 10, 70, 22)
        paths.append(dict(paths[0], seqno=3, bbox_pt=bounds, items=[("re", bounds)]))
    if failure == "extra_note":
        notes["INV01"][0]["strings"].append("S02")
    if failure == "duplicate_label":
        record["words"].append(dict(text="S01(2)", bbox_pt=[30, 12, 42, 16]))
    if failure == "partial_overlap":
        record["words"][0]["bbox_pt"] = [1, 12, 10, 16]
    assert layered_wiring.observe(record, notes) is None


def _sources():
    record, notes = _plan()
    routes = layered_wiring.observe(record, notes).routes
    block = dict(code="INV01", rows=[dict(code="S01", bbox=[2, 12, 85, 19])])
    empty = dict(inverter_totals=[], native_devices=[], diagram_blocks=[], connection_notes={})
    observations = {"plan": dict(empty, connection_notes=notes), "system": dict(empty, diagram_blocks=[block])}
    return observations, {"plan": routes, "system": []}


def _rows(observations, routes):
    units = {"plan": {"page": 1}, "system": {"page": 2}}
    return dict(diagram_rows(units, observations, routes))


@pytest.mark.parametrize("failure", ["wrong_label", "duplicate_diagram", "duplicate_mppt", "wrong_capacity",
                                     "two_identical_zones"])
def test_no_guess_when_diagram_or_partition_is_ambiguous(failure):
    obs, routes = _sources()
    notes = obs["plan"]["connection_notes"]
    blocks = obs["system"]["diagram_blocks"]
    if failure == "wrong_label":
        blocks[0]["rows"][0]["code"] = "S02"
    if failure == "duplicate_diagram":
        blocks.append(blocks[0])
    if failure == "duplicate_mppt":
        notes["INV01"].append(dict(notes["INV01"][0], strings=["S02"]))
        blocks[0]["rows"].append(dict(blocks[0]["rows"][0], code="S02"))
    if failure == "wrong_capacity":
        obs["system"]["inverter_totals"] = [dict(code="INV01", module_count=3)]
    if failure == "two_identical_zones":
        from dataclasses import replace
        notes["INV02"] = notes["INV01"]
        blocks.append(dict(blocks[0], code="INV02"))
        obs["system"]["inverter_totals"] = [dict(code=i, module_count=2) for i in notes]
        routes["plan"].append(replace(routes["plan"][0], seqnos=[3], panels=[(8, 30, 28, 42), (28, 30, 48, 42)]))
    assert not _rows(obs, routes)


def test_diagram_verification_rejects_swapped_owner_and_requires_both_evidence_pages():
    obs, routes = _sources()
    cell = _rows(obs, routes)["plan", (2,)]
    assert cell.order == 1 and cell.terminal == ""
    evidence = dict(heading=dict(unit_id="plan", bbox=cell.heading), note=dict(unit_id="plan", bbox=cell.note),
                    system=dict(unit_id="system", bbox=cell.bbox))
    objects = dict(i=dict(original_code="INV01"), m=dict(original_code="MPPT1"))
    row = dict(id="c", subject="s", inverter=dict(value="i", refs=["heading"]),
               mppt=dict(value="m", refs=["note"]), terminal=dict(value=None),
               connection_order=dict(value=1, refs=["system", "note"]))

    def verify():
        report = ValidationReport(scope=None, inventory_id="test")
        checks = {}
        _verify_access(row, objects, evidence, [("system", cell)], "present", report, checks)
        return checks

    assert verify() == dict(inverter="supported", mppt="supported", connection_order="supported")
    objects["i"]["original_code"] = "INV02"
    row["connection_order"]["refs"] = ["system"]
    assert verify() == dict(inverter="contradicted", mppt="supported", connection_order="insufficient")
