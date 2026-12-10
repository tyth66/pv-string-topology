#!/usr/bin/env python3
"""Regression tests for the inverter, MPPT, string and module overview renderer."""
import unittest
import xml.etree.ElementTree as ET

from render_electrical_overview import render_overview


SVG = "{http://www.w3.org/2000/svg}"


def topology():
    return {
        "strings": [
            {"string_id": "S-01", "status": "traced", "ordered_module_ids": ["R01C01", "R01C02"], "member_ids": []},
            {"string_id": "S-02", "status": "inferred", "ordered_module_ids": ["R02C01"], "member_ids": []},
            {"string_id": "S-03", "status": "traced", "ordered_module_ids": [], "member_ids": ["R03C01"]},
            {"string_id": "S-04", "status": "traced", "ordered_module_ids": [], "member_ids": ["R04C01"]},
        ],
        "electrical_topology": {
            "inverters": [{"inverter_id": "INV-1", "source_refs": []}],
            "mppts": [{"inverter_id": "INV-1", "mppt": "MPPT2", "source_refs": []},
                      {"inverter_id": "INV-1", "mppt": "MPPT4", "source_refs": []}],
            "string_connections": [
                {"string_id": "S-01", "inverter_id": "INV-1", "mppt": "MPPT2", "status": "confirmed",
                 "terminal": "PV01", "terminal_status": "confirmed", "candidate_terminals": [],
                 "candidate_mppts": [], "candidate_inverter_ids": []},
                {"string_id": "S-02", "inverter_id": "INV-1", "mppt": "MPPT2", "status": "inferred",
                 "terminal": None, "terminal_status": "not_stated", "candidate_terminals": [],
                 "candidate_mppts": [], "candidate_inverter_ids": []},
                {"string_id": "S-03", "inverter_id": "INV-1", "mppt": None, "status": "ambiguous",
                 "terminal": None, "terminal_status": "unresolved", "candidate_terminals": ["PV02", "PV03"],
                 "candidate_mppts": ["MPPT3"], "candidate_inverter_ids": []},
                {"string_id": "S-04", "inverter_id": None, "mppt": None, "status": "inverter_unknown",
                 "terminal": None, "terminal_status": "not_stated", "candidate_terminals": [],
                 "candidate_mppts": [], "candidate_inverter_ids": ["INV-2"]},
            ],
        },
    }


def cards(root, value):
    """Card text follows its own <title> tooltip, so the label sits in the title tail."""
    found = []
    for node in root.iter(SVG + "text"):
        tip = node.find(SVG + "title")
        if tip is not None and (tip.tail or "") == value:
            found.append(node)
    return found


def title(node):
    return node.find(SVG + "title").text


def notes(root, value):
    return [node for node in root.iter(SVG + "text") if node.text == value]


class OverviewRenderTests(unittest.TestCase):
    def test_physical_port_card_carries_confirmed_and_inferred_strings(self):
        root = ET.fromstring(render_overview(topology()))
        self.assertEqual(len(cards(root, "MPPT2")), 1)
        self.assertEqual(len(cards(root, "S-01")), 1)
        self.assertEqual(len(cards(root, "S-02")), 1)
        self.assertEqual(title(cards(root, "S-02")[0]), "S-02")

    def test_inferred_attribution_edge_is_distinguishable(self):
        root = ET.fromstring(render_overview(topology()))
        edges = {title(path): path for path in root.iter(SVG + "path") if path.find(SVG + "title") is not None}
        self.assertEqual(edges["S-02 推断接入"].get("stroke-dasharray"), "6 4")
        self.assertIsNone(edges["S-01"].get("stroke-dasharray"))

    def test_unresolved_style_candidates_and_empty_port_note_are_preserved(self):
        root = ET.fromstring(render_overview(topology()))
        self.assertEqual(title(cards(root, "S-03")[0]), "MPPT3")
        self.assertEqual(title(cards(root, "接入待复核")[0]), "灰色项目未连接")
        self.assertEqual(title(cards(root, "S-04")[0]), "INV-2")
        self.assertEqual(title(cards(root, "逆变器待确认")[0]), "待核对原图")
        self.assertEqual(len(notes(root, "无已确认组串")), 1)
        inactive = [rect for rect in root.iter(SVG + "rect") if rect.get("x") == "248" and rect.get("fill") == "#eee"]
        self.assertEqual(len(inactive), 2)


if __name__ == "__main__":
    unittest.main()
