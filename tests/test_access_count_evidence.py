from collections import defaultdict
from dataclasses import replace

import pytest

from pv_topology.engineering.access import Row
from pv_topology.engineering.cad_wiring import CadWiringRoute
from pv_topology.workflow.fact_validation import ValidationReport
from pv_topology.workflow.fact_verification import _verify_counts


def _input(counts):
    report = ValidationReport(None, "test")
    doc = {"relations": []}
    cells, strings, geometry = {}, {}, {}
    for rank, count in enumerate(counts, 1):
        code = f"AB09-{rank:02d}"
        members = [f"{code}:{n}" for n in range(count)]
        strings[code] = dict(original_code=code)
        cells[code] = [("U2", Row("AB09", code, "MPPT1", str(rank), 14, rank,
                                 (1, rank, 2, rank+1), order_status="supported"))]
        series, link = "series:" + code, "link:" + code
        doc["relations"].extend([
            dict(id=series, subject=code, kind="series", membership=dict(value=members, refs=["E"])),
            dict(id=link, subject=code, kind="string_connections"),
        ])
        report.verification[series] = dict(membership="supported")
        report.verification[link] = dict(inverter="supported", mppt="supported", connection_order="supported")
        view = dict(code=code, label_texts=[code + "-MPPT1-14"], panel_ids=members)
        geometry[series] = dict(parts=[dict(view, unit_id="U1")], corroborating=[dict(view, unit_id="U3")])
    report.diagnostics["series_geometry"] = geometry
    return doc, strings, cells, report


@pytest.mark.parametrize("change", ["none", "missing", "other_frame", "swapped", "other_mppt",
                                    "unverified", "bad_label", "unbalanced"])
def test_count_discrepancy_requires_two_consistent_views_and_same_mppt_balance(change):
    doc, strings, cells, report = _input([13, 16 if change == "unbalanced" else 15])
    geometry = report.diagnostics["series_geometry"]["series:AB09-01"]
    view = geometry["corroborating"][0]
    if change == "missing":
        geometry["corroborating"] = []
    if change == "other_frame":
        view["unit_id"] = "U4"
    if change == "swapped":
        view["panel_ids"] = [*view["panel_ids"][:-1], "wrong"]
    if change == "other_mppt":
        cells["AB09-02"] = [("U2", replace(cells["AB09-02"][0][1], mppt="MPPT2"))]
    if change == "unverified":
        report.verification["series:AB09-02"]["membership"] = "not_checked"
    if change == "bad_label":
        view["label_texts"] = ["AB09-01-MPPT1-13"]
    _verify_counts(doc, strings, cells, defaultdict(list), {}, report)
    if change != "none":
        assert report.blocking == ["ACCESS_COUNT_CONFLICT"] * 2
        return
    assert not report.blocking
    assert [(r["table"], r["traced"]) for r in report.diagnostics["count_discrepancies"]] == [(14, 13), (14, 15)]


@pytest.mark.parametrize("handle,count", [("a", 13), ("b", 13), ("a", 14)])
def test_cad_discrepancy_needs_cited_original_label_and_matching_panel_count(handle, count):
    doc, strings, cells, report = _input([13])
    code = "AB09-01"
    route = CadWiringRoute(code, (0, 0, 13, 1), [(n, 0, n+1, 1) for n in range(13)], False,
                           evidence=dict(label=dict(count=count, handle=handle)))
    _verify_counts(doc, strings, cells, {code: [("U2", route)]},
                   {"E": dict(unit_id="U2", entity_handles=["a"])}, report)
    if (handle, count) == ("a", 13):
        assert not report.blocking
        assert report.diagnostics["count_discrepancies"][0]["label"] == "a"
    else:
        assert report.blocking == ["ACCESS_COUNT_CONFLICT"]
