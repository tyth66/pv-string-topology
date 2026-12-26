from dataclasses import replace
from types import SimpleNamespace

from pv_topology.engineering.access import Row
from pv_topology.engineering.access_prefix import copied_prefixes, reconcile_duplicate
from pv_topology.workflow.fact_verification import Observations
from pv_topology.workflow.raster_verification import resolve_tables, unused_port_parents


def test_native_unused_input_requires_explicit_empty_mark_parent_and_unique_location():
    terminal = dict(terminal="3", mppt="MPPT2", usage_status="unused", usage_marker="/",
                    source_ref=dict(bbox=[1, 1, 2, 2]))
    track = dict(mppt="MPPT2", source_ref=dict(bbox=[3, 1, 4, 2]))
    block = dict(inverter="N1", terminals=[terminal], mppts=[track])
    sources = Observations(native_blocks={"U2": [block]})
    objects = {"T": dict(usage_status="unused", original_code="3", refs=["A"]),
               "M": dict(original_code="MPPT2", refs=["B"]), "I": dict(original_code="N1")}
    doc = dict(relations=[dict(kind="terminal_mppts", subject="T", target=dict(value="M", refs=["A"])),
                          dict(kind="mppt_inverters", subject="M", target=dict(value="I", refs=["B"]))])
    evidence = {"A": dict(unit_id="U2", bbox=[1, 1, 2, 2]), "B": dict(unit_id="U2", bbox=[3, 1, 4, 2])}
    assert set(unused_port_parents(sources, doc, objects, evidence)) == {("T", "M"), ("M", "I")}
    for change in (dict(usage_status="used"), dict(usage_marker="")):
        block["terminals"] = [dict(terminal, **change)]
        assert not list(unused_port_parents(sources, doc, objects, evidence))
    block["terminals"] = [terminal]
    sources.native_blocks["U3"] = [block]
    assert not list(unused_port_parents(sources, doc, objects, evidence))
    del sources.native_blocks["U3"]
    objects["M"]["original_code"] = "MPPT3"
    assert not list(unused_port_parents(sources, doc, objects, evidence))


def test_duplicate_number_needs_independent_annotations_of_both_mppts_and_all_nonempty_rows():
    ports = [("AB09-01", "MPPT1", 13), ("AB09-03", "MPPT2", 13), ("AB09-03", "MPPT3", 13)]
    labels = {f"AB09-0{i}": [(f"AB09-0{i}-MTTP{i}-13", 13)] for i in (1, 2, 3)}
    assert reconcile_duplicate("AB09", ports, labels) == list(labels)
    assert not reconcile_duplicate("AB09", ports, dict(list(labels.items())[:2]))
    assert not reconcile_duplicate("AB09", [ports[0], ports[2], ports[2]], labels)
    assert not reconcile_duplicate("AB09", [ports[1], ports[1], ports[2]], labels)
    for alternative in [("AB09-02-MTTP3-13", 13), ("AB09-02-MTTP2-13", 12), ("AB09-02", 13)]:
        assert not reconcile_duplicate("AB09", ports, {**labels, "AB09-02": [*labels["AB09-02"], alternative]})


def test_copied_prefix_requires_two_distinct_complete_plans_and_identical_occupied_rows():
    group = [("MPPT1", "PV02", "N1 ZC01"), ("MPPT2", "PV04", "N1 ZC02")]
    labels = ["N1ZC01", "N1ZC02", "N2ZC01", "N2ZC02"]
    blocks = {"N1": group, "N2": group}
    assert copied_prefixes(blocks, labels) == {"N2": {"N1 ZC01": "N2ZC01", "N1 ZC02": "N2ZC02"}}
    assert not copied_prefixes({"N2": group}, labels)
    assert not copied_prefixes(blocks, labels[1:])
    assert not copied_prefixes(blocks, labels[:-1])
    assert not copied_prefixes(blocks, [*labels, "N2ZC02"])
    for changed in (
        group[:1], group[::-1], [group[0], group[0]],
        [group[0], ("MPPT2", "PV03", "N1 ZC02")],
        [group[0], ("MPPT3", "PV04", "N1 ZC02")],
        [group[0], ("MPPT2", "PV04", None)],
        [("MPPT1", "PV02", "N1 ZC02"), ("MPPT2", "PV04", "N1 ZC01")],
    ):
        assert not copied_prefixes(dict(blocks, N2=changed), labels)


def test_corrected_port_order_keeps_printed_values_and_rejects_damaged_original():
    rows = [Row("N1", f"N1 ZC0{i}", f"MPPT{i}", f"PV0{i*2}", 18, i, (1, i, 2, i+1),
                unit_id="U1", order_status="supported") for i in (1, 2)]
    copies = [replace(r, inverter="N2", order=None, order_issues=("string_group_conflict",),
                      order_status="conflict", count=19) for r in rows]
    labels = ["N1ZC01", "N1ZC02", "N2ZC01", "N2ZC02"]
    table = SimpleNamespace(rows=rows+copies, slots=rows+copies)
    result = list(resolve_tables({"U1": table}, labels))
    assert [(r.code, r.order, r.count, r.order_issues) for r in result[2:]] == [
        ("N2ZC01", 1, 19, ("copied_prefix",)), ("N2ZC02", 2, 19, ("copied_prefix",))]
    assert copies[0].code == "N1 ZC01" and copies[0].order is None
    extra = SimpleNamespace(rows=[], slots=rows)
    duplicate = list(resolve_tables({"U1": table, "U2": extra}, labels))
    assert all(r.order is None for r in duplicate)
    table.rows[0] = replace(rows[0], order_status="conflict", order_issues=("duplicate_string_code",))
    assert all(r.order is None for r in list(resolve_tables({"U1": table}, labels))[2:])
