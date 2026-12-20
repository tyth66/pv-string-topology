from types import SimpleNamespace

import pytest

from pv_topology.extract.pdf.strings import region_labels
from pv_topology.tools.original_text import pdf_text
from pv_topology.tools.system_links import apply_system_links, legend_devices


def page_with_key(case):
    words = [dict(text=word, line=[1, row], bbox_pt=[x, y, x + width, y + 10])
             for word, row, x, y, width in [
                 ("图例", 1, 0, 0, 20), ("逆变器编号", 2, 0, 40, 40), ("组串编号", 3, 0, 60, 35),
                 ("PV7", 4, 45, 18, 20), ("ST03", 4, 70, 18, 25),
                 ("PV7", 5, 115, 38, 20), ("ST03", 5, 140, 38, 25)]]
    if case == "duplicate":
        words.append(dict(text="PV7ST03", line=[1, 6], bbox_pt=[150, 70, 195, 80]))
    paths = []
    for index, (x, y) in enumerate(zip((82, 55) if case == "swapped" else (55, 82), (53, 73))):
        paths.append(dict(type="s", seqno=100 + index, bbox_pt=[0, 30, x, y],
                          items=[["l", [x, 30], [x, y]], ["l", [x, y], [0, y]]]))
    if case == "missing":
        paths.pop()
    elif case == "ambiguous":
        paths.append(dict(paths[0], seqno=103))
    return dict(page=2, words=words, paths=paths)


@pytest.mark.parametrize("case", ["printed", "swapped", "missing", "ambiguous", "duplicate",
                                   "unverified", "conflict", "count", "pending", "other_parent"])
def test_inverter_assignment_requires_printed_key_leaders_and_verified_path(case):
    page = page_with_key(case)
    data = pdf_text(page)
    label = data["labels"][0]
    assert label["code"] == "PV7ST03" and label["bbox"] == [115, 38, 165, 48]
    assert len(data["labels"]) == (2 if case == "duplicate" else 1)
    config = dict(style="native_text", id_pattern=data["string_legend"]["id_pattern"])
    primary = region_labels(page, dict(region_id="R", label=config), [0, 0, 200, 100])
    assert primary[0]["parsed_id"] == "PV7ST03" and primary[0]["source_ref"]["bbox"] == label["bbox"]
    assert len(primary) == len(data["labels"])
    plan = SimpleNamespace(ledger=dict(
        units=[dict(unit_id="U", source_ref=dict(source_id="main", page=2))],
        decisions={"U": dict(roles=["wiring"])}), pending=["X"] if case == "pending" else [])
    ref = dict(unit_id="U", source_id="main", page=2, bbox=label["bbox"])
    s = dict(string_uid="uid", string_id=label["code"], group_id="PV8" if case == "other_parent" else "PV7",
             label_text="PV7 ST03", source_ref=ref, member_ids=["a", "b"],
             declared_module_count=4 if case == "count" else None, evidence_status={})
    row = dict(string_uid="uid", string_id=s["string_id"], source_ref=ref, inverter_status="unresolved",
               inverter_basis="inverter_unresolved", inverter_id=None, mppt=None, terminal=None)
    if case == "conflict":
        row.update(inverter_status="confirmed", inverter_basis="access_table", inverter_id="PV8")
    topology = dict(strings=[s], connection_observations=[row], summary={})
    verified = set() if case == "unverified" else {"uid"}
    devices = list(legend_devices(plan, {"U": data}, topology, verified))
    issues = []
    result = apply_system_links(plan, topology, dict(routes=[]), [], verified, issues, devices)
    link, = result["connection_observations"]
    assert link["mppt"] is link["terminal"] is None
    if case == "printed":
        assert link["inverter_id"] == "PV7"
        assert link["inverter_source_ref"]["seqnos"] == [100, 101]
        assert link["inverter_basis"] == "wiring_label_legend"
    elif case == "conflict":
        assert link["inverter_id"] == "PV8" and issues[0]["type"] == "original_access_conflict"
    else:
        assert link["inverter_id"] is None
