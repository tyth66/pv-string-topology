"""A printed branch chain gives endpoints, never rank. A headerless note alone cannot."""
import json

import pymupdf
import pytest

from pv_topology.workflow.fact_validation import DrawingInventory, diagnose
from test_fact_delivery import access_pdf


def _report(path, *lines, crop=False):
    doc = access_pdf(path)
    with pymupdf.open(path) as pdf:
        for index, line in enumerate(lines):
            pdf[1].insert_text((5, 17 + 70 * index), line, fontsize=9)
        pdf.saveIncr()
    context = DrawingInventory.from_bytes(path.read_bytes())
    doc["inventory_id"] = context.inventory_id
    if crop:
        doc["evidence"][-1]["bbox"] = [0, 30, 200, 70]
    return diagnose(json.dumps(doc), context=context)


@pytest.mark.parametrize("line", ["INV1 -> MPPT1 -> DC2 -> Q1-01", "Q1-01->DC2->MPPT1->INV1"])
def test_explicit_branch_recovers_endpoints_without_inventing_order(tmp_path, line):
    result = _report(tmp_path / "w.pdf", line)
    assert not result["summary"]["blocking"]
    assert result["verification"]["R2"] == dict(inverter="supported", mppt="supported", terminal="supported",
                                               connection_order="not_checked")


@pytest.mark.parametrize("lines,crop", [
    ([], False),
    (["INV1 -> MPPT1 -> DC2 -> Q1-01"], True),
    (["INV1->MPPT1->DC2->Q1-01", "INV2->MPPT1->DC2->Q1-01"], False),
    (["EXAMPLE INV1->MPPT1->DC2->Q1-01"], False),
    (["INV1->MPPT1->DC2->Q1-010"], False),
])
def test_branch_requires_a_complete_unambiguous_cited_chain(tmp_path, lines, crop):
    result = _report(tmp_path / "w.pdf", *lines, crop=crop)
    assert "supported" not in result["verification"]["R2"].values()


def test_branch_conflict_locates_the_original_annotation(tmp_path):
    result = _report(tmp_path / "w.pdf", "INV2->MPPT1->DC2->Q1-01")
    assert result["verification"]["R2"]["inverter"] == "contradicted"
    assert "supported" not in result["verification"]["R2"].values()
    issue, = [i for i in result["issues"] if i["code"] == "ACCESS_VALUE_CONFLICT"]
    assert issue["locations"][0]["unit_id"] == "U2" and issue["expected"] == ["INV2"]
