from types import SimpleNamespace

import cv2
import numpy as np

from pv_topology.extract.pdf.system_diagram import _branches, _match
from pv_topology.tools.system_links import note_devices


def test_physical_branches_ignore_module_labels_and_close_short_scan_gaps():
    img = np.full((600, 720), 255, np.uint8)
    cv2.line(img, (260, 40), (420, 40), 0, 1)
    cv2.line(img, (420, 40), (420, 540), 0, 1)
    for y in (90, 160, 245):
        cv2.line(img, (320, y), (460, y), 0, 1)
        img[y, 370:373] = 255
    cv2.line(img, (60, 220), (300, 220), 0, 1)
    block, = _branches(img)
    assert block[-1] == [90, 160, 245]


def test_indistinguishable_digit_has_no_match():
    glyph = np.zeros((12, 20), np.uint8)
    assert _match({"1": [glyph], "7": [glyph]}, glyph) == "?"


def _note(rows):
    area = [1, 1, 5, 5]
    plan = SimpleNamespace(pending=[], ledger={
        "units": [{"unit_id": uid, "source_ref": {"source_id": "main", "page": n}}
                  for n, uid in enumerate(("P1", "P2"), 1)],
        "decisions": {"P1": {"roles": ["wiring"]}, "P2": {"roles": ["system"]}},
    })
    data = {
        "P1": {
            "native_devices": [{"code": "INV01", "bbox": area}],
            "connection_notes": {"INV01": [
                {"code": "MPPT1", "strings": ["S01", "S02"], "heading": area, "bbox": area}
            ]},
            "labels": [{"code": "S01"}, {"code": "S02"}],
        },
        "P2": {"diagram_blocks": [{"code": "INV01", "bbox": area, "rows": [
            {"code": code, "bbox": [1, i, 10, i+1]} for i, code in enumerate(rows, 1)
        ]}]},
    }
    note, = note_devices(plan, data, [], [])
    return note


def test_actual_cable_order_overrides_note_listing_and_keeps_source_rows():
    rows = _note(["S02", "S01"])["diagram_rows"]
    assert [r["code"] for r in rows] == ["S02", "S01"]
    assert rows[0]["source_ref"]["unit_id"] == "P2"
    assert rows[1]["source_ref"]["bbox"] == [1, 2, 10, 3]
    for labels in (["S01"], ["S01", "S01"], ["S01", "S03"]):
        assert "diagram_rows" not in _note(labels)
