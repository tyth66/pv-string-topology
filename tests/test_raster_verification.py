from dataclasses import replace
from types import SimpleNamespace

from pv_topology.engineering.access import Row
from pv_topology.engineering.access_prefix import copied_prefixes
from pv_topology.workflow.raster_verification import resolve_tables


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
