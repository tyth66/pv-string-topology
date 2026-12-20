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


def test_legend_inverter_identity_uses_the_key_and_code_across_newly_verified_strings():
    from pv_topology.contracts.devices import build_devices
    from pv_topology.contracts.drawing import Drawing

    ref = dict(unit_id="P1", page=1, bbox=[10, 10, 20, 20])
    legend = dict(ref, bbox=[1, 2, 3, 4], seqnos=[5, 6])
    scope = dict(units=[dict(unit_id="P1", source_ref=ref, signals={"bounds": [0, 0, 100, 100]})], decisions={})

    def devices(first):
        manifest = {"source": {}}
        drawing = Drawing("job", None, scope, manifest)
        work = dict(connection_observations=[], system_inverters=[
            dict(inverter_id=code, source_refs=[label, legend], legend_strings=[code + "S1"])
            for code, label in (("A", first), ("B", dict(ref, bbox=[50, 50, 60, 60])))])
        result, _ = build_devices(work, manifest, {}, drawing, lambda *args: None, {})
        return {device["code"]: device["uid"] for device in result["inverters"]}

    original = devices(ref)
    assert original["A"] != original["B"]
    assert original == devices(dict(ref, bbox=[30, 30, 40, 40]))


@pytest.mark.parametrize("variant", ["supported", "no_target", "unknown_label", "changed_legend", "no_peer",
                                      "other_group", "other_port", "old_candidate", "other_members", "other_parent"])
def test_only_original_compensation_can_confirm_the_existing_legend_inverter(variant):
    from copy import deepcopy
    from pv_topology.workflow.repair import _connections_preserved

    legend = dict(unit_id="P1", page=1, bbox=[1, 2, 3, 4], seqnos=[5, 6])
    connection = dict(status="confirmed", target_uid="inv", observed_code="A", candidates=[])
    empty = dict(status="unresolved", target_uid=None, observed_code=None, candidates=[])
    peer = dict(string_uid="anchor", inverter_basis="wiring_label_legend", inverter_id="A",
                inverter_source_ref=legend, inverter_status="confirmed")
    row = dict(string_uid="target", string_id="AS3", group_id="A", label_text="A S3",
               member_ids=["m1", "m2"], source_ref=dict(unit_id="P1", bbox=[10, 10, 20, 20]))
    base = dict(
        strings=[row], connection_observations=[peer, dict(string_uid="target", inverter_basis="inverter_unresolved")],
        relations=dict(string_connections=[dict(string_uid="anchor", inverter=connection),
                                           dict(string_uid="target", inverter=empty)]),
        unresolved=[dict(type="original_path_membership", string_id="AS3", observed_order=["m1", "m2", "m3"])],
    )
    revised = deepcopy(base)
    revised["strings"][0].update(member_ids=["m1", "m2", "m3"], membership_reverse_status="supported",
                                  label_binding_status="supported")
    revised["connection_observations"][1] = deepcopy(dict(peer, string_uid="target"))
    new_link = revised["relations"]["string_connections"][1]
    new_link["inverter"] = deepcopy(connection)
    if variant == "unknown_label":
        revised["strings"][0]["label_binding_status"] = "insufficient"
    elif variant == "changed_legend":
        revised["connection_observations"][1]["inverter_source_ref"]["seqnos"] = [8, 9]
    elif variant == "no_peer":
        peer["inverter_basis"] = "access_table"
    elif variant == "other_group":
        revised["strings"][0]["group_id"] = "B"
    elif variant == "other_port":
        new_link["mppt"] = dict(connection, target_uid="M")
    elif variant == "old_candidate":
        empty["candidates"] = ["inv2"]
    elif variant == "other_members":
        revised["strings"][0]["member_ids"] = ["m1", "m2", "m4"]
    elif variant == "other_parent":
        new_link["inverter"]["target_uid"] = "inv2"
    allowed = set() if variant == "no_target" else {"target"}
    assert (_connections_preserved(base, revised, allowed) is None) == (variant == "supported")
