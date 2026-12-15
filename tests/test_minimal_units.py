import io
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pv_topology.extract.discovery import STRING_LABEL
from pv_topology.extract.pdf.regions import pdf_regions
from pv_topology.workflow.units import (_read_last_drawing, _visible_points, _visible_texts, build_units, classify_units,
                           pending_review, plan_regions as plan_ledger, record_view, render_layout,
                           view_matches_unit)


HAS_MPL = importlib.util.find_spec("matplotlib") is not None


DISCOVERY = {"mode": "pdf", "pages": [
    {"page": 1, "bounds_pt": [0, 0, 100, 100],
     "outline_clusters": [{"size_pt": [20, 10], "count": 60}],
     "linework_signatures": [{"count": 120}], "string_label_count": 0,
     "access_headings": [], "mppt_port_mentions": 0, "system_tokens": 0,
     "word_count": 10, "raster_coverage_fraction": 0, "stroke_paths": 120,
     "filled_rect_count": 0, "visual_hash": "0", "topology_title_hints": []},
    {"page": 2, "bounds_pt": [0, 0, 100, 100],
     "outline_clusters": [], "linework_signatures": [], "string_label_count": 0,
     "access_headings": ["组串编号", "MPPT"], "mppt_port_mentions": 4, "system_tokens": 0,
     "word_count": 30, "raster_coverage_fraction": 0, "stroke_paths": 0,
     "filled_rect_count": 0, "visual_hash": "1", "topology_title_hints": []},
]}


def _view(unit):
    return {"unit_id": unit["unit_id"], "source_ref": unit["source_ref"], "full": True, "overlay": False}


def _write(directory, discovery, decisions=None, units=None, views=None):
    resolved = units if units is not None else build_units(discovery)
    if views is None:
        views = [_view(unit) for unit in resolved]
    view_ids = {view["unit_id"] for view in views if isinstance(view, dict)}
    for unit_id, item in (decisions or {}).items():
        item.setdefault("viewed", unit_id in view_ids)
    (directory / "discovery.json").write_text(json.dumps(discovery))
    (directory / "units.json").write_text(json.dumps(
        {"units": resolved, "decisions": decisions or {}, "views": views}))


def _read(directory):
    return json.loads((directory / "units.json").read_text())


def _plan_on_disk(directory, config):
    """Test-only adapter for legacy directory-based planning cases."""
    ledger = _read(directory)
    planned = plan_ledger(ledger, config)
    (directory / "units.json").write_text(json.dumps(ledger))
    return planned


class UnitLedgerTests(unittest.TestCase):
    def test_view_ids_are_persisted_as_actual_and_legacy_aliases_keep_source_binding(self):
        units = build_units(DISCOVERY)
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY, views=[])
            record_view(directory, '"P1"', units[0]["source_ref"], True, False)
            ledger = _read(directory)
            self.assertEqual(ledger["views"][0]["unit_id"], "P1")

            legacy = {"unit_id": '"P1"', "source_ref": {**units[0]["source_ref"], "unit_id": "P1"},
                      "full": True, "overlay": False}
            self.assertTrue(view_matches_unit(ledger, legacy, "P1"))
            self.assertFalse(view_matches_unit(
                ledger, {**legacy, "source_ref": {**units[1]["source_ref"], "unit_id": "P2"}}, "P1"))
            ledger["views"] = [legacy]
            (directory / "units.json").write_text(json.dumps(ledger))
            classify_units(directory, {"P1": {
                "roles": ["wiring"], "decision": "extract", "reason": "module array"}})
            self.assertTrue(_read(directory)["decisions"]["P1"]["viewed"])

    def test_pdf_units_carry_signals_and_suggestions(self):
        units = build_units(DISCOVERY)
        self.assertEqual([unit["unit_id"] for unit in units], ["P1", "P2"])
        self.assertEqual(units[0]["suggested"]["roles"], ["wiring"])
        self.assertEqual(units[0]["suggested"]["priority"], 0)
        self.assertEqual(units[1]["suggested"]["roles"], ["access"])
        self.assertEqual(units[1]["suggested"]["priority"], 1)
        self.assertNotIn("decision", units[0]["suggested"])

    def test_pdf_signals_ignore_sparse_cover_and_drawing_directory(self):
        discovery = {"mode": "pdf", "pages": [
            {"page": 1, "bounds_pt": [0, 0, 100, 100],
             "outline_clusters": [{"size_pt": [20, 10], "count": 2}],
             "linework_signatures": [{"count": 256}], "string_label_count": 2,
             "access_headings": [], "access_title_hints": [], "mppt_port_mentions": 0,
             "system_tokens": 0, "word_count": 13, "raster_coverage_fraction": 0,
             "stroke_paths": 11, "topology_title_hints": []},
            {"page": 2, "bounds_pt": [0, 0, 100, 100],
             "outline_clusters": [{"size_pt": [20, 10], "count": 1}],
             "linework_signatures": [{"count": 1363}], "string_label_count": 0,
             "access_headings": [], "access_title_hints": ["光伏发电侧电气连接图"],
             "mppt_port_mentions": 0, "system_tokens": 20, "word_count": 354,
             "raster_coverage_fraction": 0, "stroke_paths": 1359,
             "topology_title_hints": ["组串平面布置图"], "directory_page": True},
        ]}
        units = build_units(discovery)
        self.assertEqual(len(units), 2)
        self.assertNotIn("wiring", units[0]["suggested"]["roles"])
        self.assertEqual(units[1]["suggested"]["roles"], ["system"])

    def test_pdf_signals_keep_dense_wiring_arrays(self):
        discovery = {"mode": "pdf", "pages": [
            {"page": 9, "bounds_pt": [0, 0, 100, 100],
             "outline_clusters": [{"size_pt": [20, 10], "count": 20}],
             "linework_signatures": [{"count": 50}], "string_label_count": 0,
             "raster_coverage_fraction": .28, "topology_title_hints": []},
            {"page": 10, "bounds_pt": [0, 0, 100, 100],
             "outline_clusters": [{"size_pt": [20, 10], "count": 8}],
             "linework_signatures": [], "string_label_count": 0,
             "raster_coverage_fraction": .8, "topology_title_hints": ["组串平面布置图"]},
        ]}
        units = build_units(discovery)
        self.assertEqual([unit["unit_id"] for unit in units], ["P9", "P10"])
        self.assertEqual([unit["suggested"]["roles"] for unit in units], [["wiring"], ["wiring"]])

    def test_string_labels_exclude_contact_and_drawing_numbers(self):
        for text in ("0769-81000089", "133-8017-1876", "P240305S-A0101-10",
                     "PV1-F-1*4", "KYN28-12", "JN15-12"):
            self.assertIsNone(STRING_LABEL.search(text), text)
        for text in ("A-01", "Q1-01(2)", "PV1-2", "INV12-3", "S1(20)"):
            self.assertIsNotNone(STRING_LABEL.search(text), text)

    def test_cad_layout_counts_modules_wires_and_labels(self):
        discovery = {"mode": "cad", "layouts": [{
            "layout": "Model", "outline_candidates": [{"layer": "组件", "short": 1, "long": 2, "count": 100}],
            "wire_candidates": [{"layer": "0直流电缆", "count": 70}],
            "string_anchors": [{"text": "A-01"}],
            "insert_candidates": [
                {"layer": "0直流电缆", "block": "正", "count": 70,
                 "samples": [[10, 20], [30, 40]]},
                {"layer": "0直流电缆", "block": "负", "count": 70,
                 "samples": [[50, 60]]},
            ],
            "text_candidates": [{"role": "access_header", "layer": "01", "count": 6, "samples": []}],
            "access_layer_candidates": {
                "access_text_layer_candidates": ["01", "07-文字"],
                "access_table_layer_candidates": ["01"],
                "evidence": {"header_layers": {"01": 6}, "mppt_layers": {},
                             "count_layers": {"07-文字": 70}},
            },
            "access_table_candidates": [
                {"header_text": "A1逆变器接入组串参数", "bbox": [10, 0, 30, 20]},
            ],
        }]}
        unit = build_units(discovery)[0]
        self.assertEqual(unit["signals"]["module_layer"], "组件")
        self.assertEqual(unit["signals"]["module_like"], 100)
        self.assertEqual(unit["signals"]["label_count"], 1)
        self.assertEqual(unit["signals"]["insert_blocks"], [
            {"layer": "0直流电缆", "block": "正", "count": 70},
            {"layer": "0直流电缆", "block": "负", "count": 70},
        ])
        self.assertEqual(unit["signals"]["access_table_candidates"], [
            {"header_text": "A1逆变器接入组串参数", "bbox": [10, 0, 30, 20]},
        ])
        self.assertEqual(unit["signals"]["access_layer_candidates"]["evidence"]["count_layers"], {"07-文字": 70})
        self.assertLess(
            list(unit["signals"]).index("insert_blocks"),
            list(unit["signals"]).index("frame_candidates"),
        )
        self.assertEqual(unit["suggested"]["roles"][0], "wiring")
        self.assertEqual(unit["suggested"]["priority"], 0)
        self.assertNotIn("decision", unit["suggested"])

    def test_cad_discovery_caps_table_candidates_but_keeps_full_artifact_data(self):
        candidates = [{"header_text": f"A{index}逆变器接入组串参数", "bbox": [index, 0, index + 1, 1]}
                      for index in range(21)]
        discovery = {"mode": "cad", "layouts": [{
            "layout": "Model",
            "access_table_candidates": candidates,
        }]}
        unit = build_units(discovery)[0]
        self.assertEqual(len(unit["signals"]["access_table_candidates"]), 20)
        self.assertEqual(unit["signals"]["access_table_candidate_count"], 21)
        self.assertTrue(unit["signals"]["access_table_candidates_truncated"])
        self.assertNotIn("access_layer_candidates", unit["signals"])
        self.assertEqual(len(discovery["layouts"][0]["access_table_candidates"]), 21)

    def test_decisions_are_validated_and_written(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            (directory / "units.json").write_text(json.dumps(
                {"units": build_units(DISCOVERY), "decisions": {},
                 "views": [_view(unit) for unit in build_units(DISCOVERY)]}))
            summary = classify_units(directory, {
                "P1": {"roles": ["wiring"], "decision": "extract", "reason": "modules"},
                "P2": {"roles": ["access"], "decision": "reference", "duplicate_of": "P1",
                       "access": {"title": "直流配置表"}, "reason": "table"},
            })
            self.assertEqual((summary["extract"], summary["reference"]), (1, 1))
            self.assertEqual(summary["wiring_units"], ["P1"])
            self.assertEqual(summary["access_units"], [])
            self.assertEqual(summary["duplicate_of"], {"P2": "P1"})
            ledger = json.loads((directory / "units.json").read_text())
            self.assertEqual(ledger["decisions"]["P2"]["duplicate_of"], "P1")
            self.assertEqual(ledger["decisions"]["P2"]["access"]["title"], "直流配置表")
            with self.assertRaises(ValueError):
                classify_units(directory, {"P1": {"roles": ["cover"], "decision": "ignore"}})

    def test_classification_reports_current_scope_across_updates(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY)
            summary = classify_units(directory, {
                "P1": {"decision": "extract", "reason": "folded wires and table", "regions": [
                    {"region_id": "roof", "role": "wiring"},
                    {"region_id": "detail", "role": "wiring", "duplicate_of": "roof"},
                    {"region_id": "table", "role": "access"}]},
                "P2": {"decision": "reference", "roles": ["access"]},
            })
            self.assertEqual(summary["wiring_units"], ["P1"])
            self.assertEqual(summary["access_units"], ["P1"])
            self.assertIn("row_tolerance_pt", summary["access_review"]["table"])
            self.assertEqual(summary["duplicate_of"], {"detail": "roof"})
            self.assertEqual(summary["pending"], 1)
            summary = classify_units(directory, {"P2": {"reason": "terminal table"}})
            self.assertEqual(summary["access_units"], ["P1", "P2"])
            summary = classify_units(directory, {"P1": {"decision": "reference"}})
            self.assertEqual(summary["wiring_units"], [])
            self.assertEqual(summary["access_units"], ["P1", "P2"])
            regions, pending, duplicates = _plan_on_disk(directory, {})
            self.assertEqual([region["unit_id"] for region in regions], summary["access_units"])
            self.assertEqual(duplicates, list(summary["duplicate_of"]))
            self.assertEqual(pending, [])

    def test_pending_review_names_the_blocking_condition(self):
        self.assertEqual(pending_review({"decisions": {}}, ["P9"])["unclassified"]["ids"], ["P9"])
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY, views=[])
            summary = classify_units(directory, {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "outlined modules and wires"},
                "P2": {"decision": "ignore", "roles": ["notes"]}})
            self.assertEqual(summary["classified"], 0)
            self.assertEqual(summary["pending_review"]["unviewed"]["ids"], ["P1"])
            self.assertEqual(summary["pending_review"]["missing_reason"]["ids"], ["P2"])
            # Viewing after the decision was saved leaves it stale until classify_units is re-sent.
            record_view(directory, "P1", build_units(DISCOVERY)[0]["source_ref"], True, False)
            summary = classify_units(directory, {})
            self.assertEqual(summary["pending_review"]["stale_view"]["ids"], ["P1"])
            self.assertIn("re-send classify_units", summary["pending_review"]["stale_view"]["action"])
            summary = classify_units(directory, {"P1": {"reason": "outlined modules and wires"}})
            self.assertEqual(summary["classified"], 1)
            self.assertEqual(list(summary["pending_review"]), ["missing_reason"])
            self.assertEqual(summary["pending_review"]["missing_reason"]["ids"], ["P2"])

    def test_pdf_access_review_tracks_missing_fields(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY)
            summary = classify_units(directory, {"P2": {"decision": "reference", "roles": ["access"],
                                                         "reason": "table"}})
            self.assertIn("row_tolerance_pt, column_tolerance_pt", summary["access_review"]["P2-R1"])
            summary = classify_units(directory, {"P2": {"access": {"row_tolerance_pt": 1}}})
            self.assertEqual(summary["access_review"], {"P2-R1": "PDF access spec is missing column_tolerance_pt."})
            summary = classify_units(directory, {"P2": {"access": {"row_tolerance_pt": 1, "column_tolerance_pt": 3}}})
            self.assertNotIn("access_review", summary)

    def test_cad_access_review_points_to_discovered_text_and_grid_layers(self):
        discovery = {"mode": "cad", "layouts": [{
            "layout": "Model",
            "outline_candidates": [{"layer": "组件", "short": 1, "long": 2, "count": 100}],
            "wire_candidates": [{"layer": "0直流电缆", "count": 70}],
            "string_anchors": [{"text": "5NB01-01（17）"}],
            "text_candidates": [
                {"role": "access_header", "layer": "01", "count": 6, "samples": []},
                {"role": "mppt", "layer": "01", "count": 45, "samples": []},
                {"role": "count", "layer": "07-文字", "count": 70, "samples": []},
            ],
            "grid_candidates": [
                {"layer": "0", "axis_aligned_line_count": 497},
                {"layer": "01", "axis_aligned_line_count": 246},
            ],
        }]}
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, discovery)
            summary = classify_units(directory, {"L1": {
                "decision": "extract", "roles": ["wiring", "access"], "reason": "layout with access table",
                "regions": [{"region_id": "table", "role": "access", "bounds": [0, 0, 10, 10],
                             "access": {"title": "5NB01逆变器接入组串参数"}}]}})
            self.assertIn("access_table_layer", summary["access_review"]["table"])
            clue = summary["access_layer_candidates"]["L1"]
            self.assertEqual(clue["access_text_layer_candidates"], ["01", "07-文字"])
            self.assertEqual(clue["access_table_layer_candidates"], ["01"])
            self.assertEqual(clue["evidence"]["count_layers"], {"07-文字": 70})
            summary = classify_units(directory, {"L1": {"regions": [{
                "region_id": "table",
                "access": {"access_table_layer": "01", "access_text_layer": ["01", "07-文字"]}}]}})
            self.assertNotIn("access_review", summary)
            self.assertNotIn("access_layer_candidates", summary)

    def test_pdf_regions_keep_the_incoming_id(self):
        config = {"regions": [{"page": 3, "bounds_pt": [0, 0, 10, 10], "region_id": "custom"},
                              {"page": 4, "bounds_pt": [0, 0, 10, 10]}]}
        regions = pdf_regions(config)
        self.assertEqual(regions[0]["region_id"], "custom")
        self.assertEqual(regions[1]["region_id"], "P4-R1")


class RegionPlanTests(unittest.TestCase):
    def test_unit_decisions_become_regions(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY, {
                "P1": {"roles": ["wiring"], "decision": "extract", "parameters": "p1", "reason": "modules"},
                "P2": {"roles": ["access"], "decision": "reference", "access": {"title": "直流配置表"},
                       "reason": "table"},
            })
            regions, pending, duplicates = _plan_on_disk(directory, {"parameters": {"p1": {}}})
            self.assertEqual(pending, [])
            self.assertEqual(duplicates, [])
            self.assertEqual([region["region_id"] for region in regions], ["P1-R1", "P2-R1"])
            wiring, access = regions
            self.assertEqual((wiring["role"], wiring["decision"], wiring["parameters"]), ("wiring", "extract", "p1"))
            self.assertEqual((wiring["unit_id"], wiring["source_id"], wiring["page"]), ("P1", "main", 1))
            self.assertEqual(wiring["bounds"], [0, 0, 100, 100])
            self.assertEqual((access["role"], access["decision"]), ("access", "reference"))
            self.assertEqual(access["access"], {"title": "直流配置表"})
            self.assertEqual(_read(directory)["regions"], regions)

    def test_scope_regions_leave_pending_and_survive_omitted_scope(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY)
            classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "extract", "reason": "modules"}})
            presets = {"view": {}, "view2": {}}
            config = {"parameters": presets, "scope": {"regions": [{"pages": [1], "parameters": "view"}]}}
            regions, pending, _ = _plan_on_disk(directory, config)
            self.assertEqual(pending, ["P2"])
            self.assertEqual([region["region_id"] for region in regions], ["P1-R1"])
            self.assertEqual(regions[0]["parameters"], "view")
            self.assertEqual(_read(directory)["decisions"]["P1"]["decision"], "extract")
            again, _, _ = _plan_on_disk(directory, {"parameters": presets})
            self.assertEqual([(region["region_id"], region["parameters"]) for region in again],
                             [("P1-R1", "view")])
            rescoped, _, _ = _plan_on_disk(directory, {"parameters": presets,
                "scope": {"regions": [{"pages": [1], "parameters": "view2"}]}})
            self.assertEqual([(region["region_id"], region["parameters"]) for region in rescoped],
                             [("P1-R1", "view2")])

    def test_scan_review_keeps_local_regions_and_access(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            units = build_units(DISCOVERY)
            units[1]["signals"]["raster_fraction"] = 1
            _write(directory, DISCOVERY, units=units)
            classify_units(directory, {"P2": {"roles": ["wiring", "access"], "decision": "extract",
                                             "reason": "scan with local array and table", "regions": [
                                                 {"role": "wiring", "bounds": [0, 0, 50, 50]},
                                                 {"role": "access", "bounds": [50, 50, 100, 100]}]}})
            regions, pending, _ = _plan_on_disk(directory, {})
            self.assertEqual([region["role"] for region in regions], ["wiring", "access"])
            self.assertEqual(pending, ["P1"])

    def test_scope_preserves_reviewed_page_decisions(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY)
            classify_units(directory, {
                "P1": {"roles": ["notes"], "decision": "ignore", "reason": "title page"},
                "P2": {"roles": ["wiring"], "decision": "reference", "reason": "overview only"}})
            regions, pending, _ = _plan_on_disk(directory, {"scope": {"regions": [{"pages": [1, 2]}]}})
            self.assertEqual((regions, pending), ([], []))
            decisions = _read(directory)["decisions"]
            self.assertEqual([decisions[unit]["decision"] for unit in ("P1", "P2")], ["ignore", "reference"])

    def test_scope_keeps_two_wiring_regions_separate(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY)
            classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "extract", "reason": "modules"}})
            config = {"parameters": {"a": {}, "b": {}}, "scope": {"regions": [
                {"page": 1, "parameters": "a", "bounds_pt": [0, 0, 50, 50]},
                {"page": 1, "parameters": "b", "bounds_pt": [50, 50, 100, 100]}]}}
            regions, _, _ = _plan_on_disk(directory, config)
            self.assertEqual([(region["region_id"], region["parameters"], region["bounds"]) for region in regions],
                             [("P1-R1", "a", [0, 0, 50, 50]), ("P1-R2", "b", [50, 50, 100, 100])])
            again, _, _ = _plan_on_disk(directory, config)
            self.assertEqual([region["region_id"] for region in again], ["P1-R1", "P1-R2"])

    def test_scope_for_reference_uses_unit_signal_bounds(self):
        discovery = {"mode": "pdf", "pages": [
            {"page": 1, "bounds_pt": [0, 0, 100, 100]},
            {"page": 2, "bounds_pt": [0, 0, 100, 100]},
        ]}
        units = build_units(discovery)
        units[0]["source_ref"]["source_id"] = "main"
        units[1]["unit_id"] = "ref1-P2"
        units[1]["source_ref"] = {"source_id": "ref1", "page": 2}
        units[1]["signals"]["bounds"] = [10, 20, 30, 40]
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, discovery, units=units)
            classify_units(directory, {"ref1-P2": {"roles": ["wiring"], "decision": "extract",
                                                   "reason": "modules"}})
            regions, _, _ = _plan_on_disk(directory, {"parameters": {"ref": {}}, "scope": {"regions": [
                {"page": 2, "parameters": "ref", "source_id": "ref1"}]}})
            region, = regions
            self.assertEqual(region["region_id"], "ref1-P2-R1")
            self.assertEqual(region["source_id"], "ref1")
            self.assertEqual(region["bounds"], [10, 20, 30, 40])

    def test_unit_bounds_override_for_cad(self):
        discovery = {"mode": "cad", "layouts": [
            {"layout": "Model", "outline_candidates": [{"layer": "组件", "short": 1, "long": 2, "count": 60}],
             "wire_candidates": [{"layer": "0直流电缆", "count": 40}],
             "string_anchors": [{"text": "A-01"}]}]}
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, discovery, {"L1": {"roles": ["wiring"], "decision": "extract",
                                                 "parameters": "p", "reason": "modules"}})
            regions, _, _ = _plan_on_disk(directory, {"parameters": {"p": {}}, "unit_bounds": {"L1": [-2, -2, 20, 10]}})
            region, = regions
            self.assertEqual(region["region_id"], "L1-R1")
            self.assertEqual(region["layout"], "Model")
            self.assertEqual(region["bounds"], [-2, -2, 20, 10])
            self.assertEqual(region["parameters"], "p")
            persisted, _, _ = _plan_on_disk(directory, {"parameters": {"p": {}}})
            self.assertEqual(persisted[0]["bounds"], [-2, -2, 20, 10])

    def test_persisted_regions_follow_reclassification_and_reuse_their_ids(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY, {"P1": {"roles": ["wiring", "access"], "decision": "extract",
                                                 "reason": "modules"}})
            _plan_on_disk(directory, {"unit_bounds": {"P1": [0, 0, 50, 50]}})
            classify_units(directory, {"P1": {"decision": "ignore"}})
            self.assertEqual(_plan_on_disk(directory, {})[0], [])
            classify_units(directory, {"P1": {"decision": "reference"}})
            access, = _plan_on_disk(directory, {})[0]
            self.assertEqual((access["region_id"], access["decision"]), ("P1-R2", "reference"))
            classify_units(directory, {"P1": {"decision": "extract", "regions": [
                {"region_id": "P1-R1", "bounds": [5, 5, 45, 45]}]}})
            wiring, access = _plan_on_disk(directory, {})[0]
            self.assertEqual(wiring["bounds"], [5, 5, 45, 45])
            self.assertEqual(access["region_id"], "P1-R2")

    def test_calibration_access_tables_match_by_source_id(self):
        discovery = {"mode": "pdf", "pages": [
            {"page": 3, "bounds_pt": [0, 0, 100, 100]},
            {"page": 4, "bounds_pt": [0, 0, 100, 100]},
        ]}
        units = build_units(discovery)
        units[0]["unit_id"] = "ref1-P3"
        units[0]["source_ref"] = {"source_id": "ref1", "page": 3}
        units[0]["signals"]["bounds"] = [1, 1, 9, 9]
        units[1]["unit_id"] = "ref1-P4"
        units[1]["source_ref"] = {"source_id": "ref1", "page": 4}
        units[1]["signals"]["bounds"] = [2, 2, 8, 8]
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, discovery, {
                "ref1-P3": {"roles": ["access"], "decision": "reference", "reason": "table"},
                "ref1-P4": {"roles": ["access"], "decision": "reference", "reason": "table"}}, units=units)
            regions, pending, _ = _plan_on_disk(directory, {"calibration": {"access_tables": [
                {"page": 3, "source_id": "ref1", "title": "表"},
                {"page": 4, "source_id": "ref1", "title": "自动"}]}})
            self.assertEqual(pending, [])
            by_page = {region["page"]: region for region in regions}
            self.assertEqual(by_page[3]["access"], {"title": "表"})
            self.assertEqual((by_page[4]["role"], by_page[4]["decision"]), ("access", "reference"))
            self.assertEqual(by_page[4]["access"], {"title": "自动"})
            self.assertEqual(by_page[4]["unit_id"], "ref1-P4")
            self.assertIsNone(_read(directory).get("access_tables"))
            reproduced, _, _ = _plan_on_disk(directory, {})
            self.assertEqual([region["region_id"] for region in reproduced], ["ref1-P3-R1", "ref1-P4-R1"])
            with self.assertRaisesRegex(ValueError, "unknown page"):
                _plan_on_disk(directory, {"calibration": {"access_tables": [{"page": 9, "title": "孤立"}]}})

    def test_pending_and_duplicates_are_reported(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY, {
                "P1": {"roles": ["wiring"], "decision": "extract", "reason": "modules",
                       "regions": [{"region_id": "P1-R1", "role": "wiring"},
                                   {"region_id": "P1-R2", "role": "wiring", "duplicate_of": "P1-R1"}]},
            })
            regions, pending, duplicates = _plan_on_disk(directory, {})
            self.assertEqual([region["region_id"] for region in regions], ["P1-R1"])
            self.assertEqual(pending, ["P2"])
            self.assertEqual(duplicates, ["P1-R2"])
            _write(directory, DISCOVERY, {
                "P1": {"roles": ["wiring"], "decision": "extract", "reason": "modules"},
                "P2": {"roles": ["wiring"], "decision": "reference", "duplicate_of": "P1", "reason": "same view"},
            })
            regions, _, duplicates = _plan_on_disk(directory, {})
            self.assertEqual([region["region_id"] for region in regions], ["P1-R1"])
            self.assertEqual(duplicates, ["P2"])

    def test_classification_before_the_view_stays_pending(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY, views=[])
            classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "extract",
                                              "reason": "module array"}})
            ledger = _read(directory)
            ledger["views"] = [_view(unit) for unit in build_units(DISCOVERY)]
            (directory / "units.json").write_text(json.dumps(ledger))
            regions, pending, _ = _plan_on_disk(directory, {})
            self.assertEqual(regions, [])
            self.assertEqual(pending, ["P1", "P2"])

    def test_classification_without_a_reason_stays_pending(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY)
            classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "extract"}})
            regions, pending, _ = _plan_on_disk(directory, {})
            self.assertEqual(regions, [])
            self.assertEqual(pending, ["P1", "P2"])

    def test_resubmitting_after_the_view_activates_the_decision(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY, views=[])
            classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "extract",
                                              "reason": "module array"}})
            ledger = _read(directory)
            ledger["views"] = [_view(unit) for unit in build_units(DISCOVERY)]
            (directory / "units.json").write_text(json.dumps(ledger))
            classify_units(directory, {"P1": {"reason": "module array seen on the drawing"}})
            regions, pending, _ = _plan_on_disk(directory, {})
            self.assertEqual([region["region_id"] for region in regions], ["P1-R1"])
            self.assertEqual(pending, ["P2"])

    def test_scope_and_access_tables_cannot_classify_a_unit(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            _write(directory, DISCOVERY)
            regions, pending, _ = _plan_on_disk(directory, {
                "scope": {"regions": [{"pages": [1], "parameters": "view"}]},
                "calibration": {"access_tables": [{"page": 2, "title": "直流配置表"}]}})
            self.assertEqual(regions, [])
            self.assertEqual(pending, ["P1", "P2"])
            decisions = _read(directory)["decisions"]
            self.assertEqual(decisions["P1"]["decision"], "extract")
            self.assertEqual(decisions["P2"]["decision"], "reference")


class RegionValidationTests(unittest.TestCase):
    def _directory(self):
        root = tempfile.TemporaryDirectory()
        directory = Path(root.name)
        (directory / "units.json").write_text(json.dumps(
            {"units": build_units(DISCOVERY), "decisions": {},
             "views": [_view(unit) for unit in build_units(DISCOVERY)]}))
        self.addCleanup(root.cleanup)
        return directory

    def test_regions_are_stored_across_calls(self):
        directory = self._directory()
        classify_units(directory, {"P1": {"roles": ["wiring", "access"], "decision": "extract",
            "regions": [{"region_id": "P1-R1", "role": "wiring", "bounds": [0, 0, 10, 10],
                         "transform": [1, 0, 0, 1, 5, 5], "mode": "cad_polyline"},
                        {"region_id": "P1-R2", "role": "access"}]}})
        self.assertEqual(classify_units(directory, {"P1": {"regions": [
            {"region_id": "P1-R3", "role": "wiring"}]}})["regions"], 3)
        stored = _read(directory)["decisions"]["P1"]["regions"]
        self.assertEqual([region["region_id"] for region in stored], ["P1-R1", "P1-R2", "P1-R3"])
        self.assertEqual(stored[0]["transform"], [1, 0, 0, 1, 5, 5])
        self.assertEqual(stored[0]["mode"], "cad_polyline")

    def test_delta_update_keeps_untouched_fields(self):
        directory = self._directory()
        classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "extract",
            "parameters": "p1", "reason": "layout",
            "regions": [{"region_id": "P1-R1", "role": "wiring", "bounds": [0, 0, 10, 10]}]}})
        classify_units(directory, {"P1": {"parameters": "p2"}})
        entry = _read(directory)["decisions"]["P1"]
        self.assertEqual(entry["parameters"], "p2")
        self.assertEqual(entry["roles"], ["wiring"])
        self.assertEqual(entry["reason"], "layout")
        self.assertEqual(entry["regions"][0]["bounds"], [0, 0, 10, 10])

    def test_region_can_be_removed(self):
        directory = self._directory()
        classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "extract",
            "regions": [{"region_id": "P1-R1", "role": "wiring"}, {"region_id": "P1-R2", "role": "wiring"}]}})
        classify_units(directory, {"P1": {"regions": [{"remove": True, "region_id": "P1-R1"}]}})
        stored = _read(directory)["decisions"]["P1"]["regions"]
        self.assertEqual([region["region_id"] for region in stored], ["P1-R2"])
        with self.assertRaises(ValueError):
            classify_units(directory, {"P1": {"regions": [{"remove": True, "region_id": "missing"}]}})

    def test_region_fields_are_validated(self):
        directory = self._directory()
        for regions in ([{"region_id": "P1/R1", "role": "wiring"}],
                        [{"role": "cover"}],
                        [{"region_id": "P1-R1", "role": "wiring", "bounds": [0, 0, 0, 10]}],
                        [{"region_id": "P1-R9", "role": "wiring", "duplicate_of": "missing"}]):
            with self.assertRaises(ValueError):
                classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "extract", "regions": regions}})

    def test_region_bbox_is_rejected_without_touching_decisions(self):
        directory = self._directory()
        with self.assertRaisesRegex(ValueError, r"bounds \[xmin, ymin, xmax, ymax\], not bbox"):
            classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "extract",
                "regions": [{"region_id": "P1-R1", "role": "wiring", "bbox": [0, 0, 10, 10]}]}})
        self.assertEqual(_read(directory)["decisions"], {})
        classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "extract",
            "regions": [{"region_id": "P1-R1", "role": "wiring", "bounds": [0, 0, 10, 10]}]}})
        stored = _read(directory)["decisions"]["P1"]["regions"]
        with self.assertRaises(ValueError):
            classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "extract",
                "regions": [{"region_id": "P1-R2", "role": "wiring", "bbox": [0, 0, 10, 10]}]}})
        self.assertEqual(_read(directory)["decisions"]["P1"]["regions"], stored)

    def test_region_bounds_crop_and_nested_access_are_stored(self):
        directory = self._directory()
        classify_units(directory, {"P2": {"roles": ["wiring", "access"], "decision": "extract", "reason": "mixed sheet",
            "regions": [{"region_id": "P2-R1", "role": "wiring", "bounds": [10, 10, 610, 510]},
                        {"region_id": "P2-R2", "role": "access", "bounds": [630, 10, 810, 510],
                         "access": {"data_x_bounds_pt": [640, 800], "row_tolerance_pt": 3}}]}})
        stored = _read(directory)["decisions"]["P2"]["regions"]
        self.assertEqual(stored[0]["bounds"], [10, 10, 610, 510])
        self.assertEqual(stored[1]["access"], {"data_x_bounds_pt": [640, 800], "row_tolerance_pt": 3})
        planned, _, _ = _plan_on_disk(directory, {})
        self.assertEqual([region["bounds"] for region in planned],
                         [[10, 10, 610, 510], [630, 10, 810, 510]])

    def test_duplicate_region_ids_are_rejected(self):
        directory = self._directory()
        with self.assertRaises(ValueError):
            classify_units(directory, {
                "P1": {"roles": ["wiring"], "decision": "extract",
                       "regions": [{"region_id": "P1-R1", "role": "wiring"}]},
                "P2": {"roles": ["wiring"], "decision": "extract",
                       "regions": [{"region_id": "P1-R1", "role": "wiring"}]}})
        with self.assertRaises(ValueError):
            classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "extract",
                "regions": [{"region_id": "P2", "role": "wiring"}]}})

    def test_duplicate_references_must_be_acyclic(self):
        directory = self._directory()
        with self.assertRaises(ValueError):
            classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "reference", "duplicate_of": "P2"},
                                       "P2": {"roles": ["wiring"], "decision": "reference", "duplicate_of": "P1"}})
        with self.assertRaises(ValueError):
            classify_units(directory, {"P1": {"roles": ["wiring"], "decision": "reference", "duplicate_of": "P9"}})


@unittest.skipUnless(HAS_MPL, "matplotlib is not installed")
class RenderOverlayTests(unittest.TestCase):
    def test_layout_receipt_keeps_actual_crop_precision(self):
        import ezdxf

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "precision.dxf"
            document = ezdxf.new()
            model = document.modelspace()
            model.add_lwpolyline([(0, 0), (20, 0), (20, 10), (0, 10)], close=True,
                                 dxfattribs={"layer": "MOD"})
            document.saveas(path)
            bounds = [0.123456, -0.654321, 19.987654, 9.321098]
            _, meta = render_layout(path, "Model", bounds=bounds)
            self.assertEqual(meta["bounds"], bounds)

    def test_overlay_shapes_are_drawn_and_reported(self):
        import ezdxf

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "probe.dxf"
            document = ezdxf.new()
            model = document.modelspace()
            model.add_lwpolyline([(0, 0), (10, 0), (10, 5), (0, 5)], close=True, dxfattribs={"layer": "MOD"})
            model.add_lwpolyline([(0, 2), (10, 2)], dxfattribs={"layer": "WIRE"})
            document.saveas(path)
            data, meta = render_layout(path, "Model", module_layer="MOD", overlay=[{"bbox": [0, 0, 10, 5]}])
            self.assertTrue(data.startswith(b"\x89PNG"))
            self.assertEqual(meta["overlays"], 1)
            _, meta = render_layout(path, "Model", bounds=[-1, -1, 11, 6],
                                    overlay=[{"points": [[0, 0], [10, 5]], "color": "#123456"}])
            self.assertEqual(meta["overlays"], 1)
            self.assertEqual(meta["bounds"], [-1, -1, 11, 6])

    def test_default_bounds_cover_the_whole_layout(self):
        import ezdxf

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "probe.dxf"
            document = ezdxf.new()
            model = document.modelspace()
            model.add_lwpolyline([(0, 0), (4, 0), (4, 4), (0, 4)], close=True, dxfattribs={"layer": "MOD"})
            model.add_lwpolyline([(20, 20), (40, 40)], dxfattribs={"layer": "WIRE"})
            document.saveas(path)
            _, meta = render_layout(path, "Model", module_layer="MOD")
            x0, _, x1, _ = meta["bounds"]
            self.assertLessEqual(x0, 0)
            self.assertGreaterEqual(x1, 40)

    def test_layers_without_table_entries_still_render(self):
        import ezdxf

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "probe.dxf"
            document = ezdxf.new()
            model = document.modelspace()
            model.add_lwpolyline([(0, 0), (10, 0), (10, 5), (0, 5)], close=True, dxfattribs={"layer": "MOD"})
            model.add_lwpolyline([(0, 2), (10, 2)], dxfattribs={"layer": "WIRE"})
            model.add_text("A-01(2)", dxfattribs={"layer": "TXT", "insert": (4, 6), "height": 1.5})
            document.saveas(path)
            data, meta = render_layout(path, "Model", module_layer="MOD", overlay=True)
            self.assertTrue(data.startswith(b"\x89PNG"))
            self.assertEqual(meta["overlays"], 0)

    def test_viewport_only_layout_renders_modelspace(self):
        import ezdxf
        from PIL import Image

        with tempfile.TemporaryDirectory() as root:
            for status in (1, 2):
                with self.subTest(status=status):
                    path = Path(root) / f"viewport-{status}.dxf"
                    document = ezdxf.new()
                    model = document.modelspace()
                    model.add_lwpolyline([(0, 0), (10, 0), (10, 5), (0, 5)], close=True,
                                         dxfattribs={"layer": "MOD"})
                    model.add_text("组串编号 Ａ－０１",
                                   dxfattribs={"layer": "TXT", "insert": (5, 2.5), "height": .5})
                    sheet = document.layouts.get("Layout1")
                    sheet.add_viewport(center=(50, 50), size=(20, 10), view_center_point=(5, 2.5),
                                       view_height=10, status=status)
                    document.saveas(path)
                    data, meta = render_layout(path, "Layout1")
                    self.assertTrue(data.startswith(b"\x89PNG"))
                    self.assertEqual(meta["viewports"], 1)
                    self.assertLess(meta["bounds"][0], 45)
                    self.assertGreater(meta["bounds"][2], 55)
                    self.assertLess(min(Image.open(io.BytesIO(data)).convert("L").getextrema()), 250)

    def test_viewport_renders_block_array_with_offscreen_model_geometry(self):
        import ezdxf
        from PIL import Image

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "viewport-block.dxf"
            document = ezdxf.new()
            block = document.blocks.new("ARRAY")
            block.add_lwpolyline([(0, 0), (10, 0), (10, 5), (0, 5)], close=True)
            model = document.modelspace()
            model.add_blockref("ARRAY", (0, 0), dxfattribs={"layer": "MOD"})
            model.add_line((100, 100), (120, 120), dxfattribs={"layer": "NOISE"})
            sheet = document.layouts.get("Layout1")
            sheet.add_viewport(center=(50, 50), size=(20, 10), view_center_point=(5, 2.5),
                               view_height=10, status=1)
            document.saveas(path)
            data, meta = render_layout(path, "Layout1")
            self.assertEqual(meta["layers"], 1)
            self.assertLess(meta["bounds"][0], 45)
            self.assertGreater(meta["bounds"][2], 55)
            self.assertLess(meta["bounds"][2], 56)
            self.assertLess(min(Image.open(io.BytesIO(data)).convert("L").getextrema()), 250)

    def test_viewport_renders_block_geometry_when_insert_point_is_outside(self):
        import ezdxf
        from PIL import Image

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "viewport-outside-insert.dxf"
            document = ezdxf.new()
            block = document.blocks.new("ARRAY")
            block.add_lwpolyline([(0, 0), (20, 0), (20, 5), (0, 5)], close=True)
            model = document.modelspace()
            model.add_blockref("ARRAY", (-10, 0), dxfattribs={"layer": "MOD"})
            model.add_line((100, 100), (120, 120), dxfattribs={"layer": "NOISE"})
            sheet = document.layouts.get("Layout1")
            sheet.add_viewport(center=(50, 50), size=(20, 10), view_center_point=(5, 2.5),
                               view_height=10, status=1)
            document.saveas(path)
            data, meta = render_layout(path, "Layout1")
            self.assertEqual(meta["layers"], 1)
            self.assertLess(meta["bounds"][0], 40)
            self.assertGreater(meta["bounds"][2], 55)
            self.assertLess(meta["bounds"][2], 56)
            self.assertLess(min(Image.open(io.BytesIO(data)).convert("L").getextrema()), 250)

    def test_viewport_expands_only_visible_blocks_with_direct_geometry(self):
        import ezdxf
        from PIL import Image

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "viewport-mixed.dxf"
            document = ezdxf.new()
            block = document.blocks.new("ARRAY")
            block.add_lwpolyline([(0, 0), (10, 0), (10, 5), (0, 5)], close=True)
            model = document.modelspace()
            model.add_blockref("ARRAY", (0, 0), dxfattribs={"layer": "MOD"})
            for index in range(100):
                model.add_blockref("ARRAY", (100 + index * 20, 100), dxfattribs={"layer": "MOD"})
            model.add_lwpolyline([(1, 1), (9, 1)], dxfattribs={"layer": "WIRE"})
            model.add_line((200, 100), (220, 120), dxfattribs={"layer": "NOISE"})
            sheet = document.layouts.get("Layout1")
            sheet.add_viewport(center=(50, 50), size=(20, 10), view_center_point=(5, 2.5),
                               view_height=10, status=1)
            document.saveas(path)
            with mock.patch.object(ezdxf.entities.Insert, "virtual_entities",
                                   autospec=True,
                                   side_effect=ezdxf.entities.Insert.virtual_entities) as expand:
                data, meta = render_layout(path, "Layout1")
            self.assertEqual(expand.call_count, 1)
            self.assertEqual(meta["layers"], 2)
            self.assertLess(meta["bounds"][0], 45)
            self.assertGreater(meta["bounds"][2], 55)
            self.assertLess(meta["bounds"][2], 56)
            self.assertLess(min(Image.open(io.BytesIO(data)).convert("L").getextrema()), 250)

    def test_block_only_model_layout_renders_component_polylines(self):
        import ezdxf
        from PIL import Image

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "block-model.dxf"
            document = ezdxf.new()
            block = document.blocks.new("ARRAY")
            block.add_lwpolyline([(0, 0), (10, 0), (10, 5), (0, 5)], close=True)
            document.modelspace().add_blockref("ARRAY", (0, 0), dxfattribs={"layer": "MOD"})
            document.saveas(path)
            data, meta = render_layout(path, "Model", module_layer="MOD")
            self.assertTrue(data.startswith(b"\x89PNG"))
            self.assertLess(meta["bounds"][0], 0)
            self.assertGreater(meta["bounds"][2], 10)
            self.assertLess(min(Image.open(io.BytesIO(data)).convert("L").getextrema()), 250)

    def test_unchanged_drawing_is_reused(self):
        import ezdxf
        from ezdxf import recover

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "cached.dxf"
            document = ezdxf.new()
            document.modelspace().add_lwpolyline([(0, 0), (10, 0), (10, 5), (0, 5)],
                                                 close=True, dxfattribs={"layer": "MOD"})
            document.saveas(path)
            _read_last_drawing.cache_clear()
            with mock.patch("ezdxf.recover.readfile", wraps=recover.readfile) as readfile:
                render_layout(path, "Model")
                render_layout(path, "Model", bounds=[0, 0, 10, 5])
                self.assertEqual(readfile.call_count, 1)

    def test_crop_filters_before_limiting_text(self):
        inside = [(1, 1, "组串编号"), (2, 2, "Ａ－０１")]
        outside = [(500 + index, 500, "X") for index in range(300)]
        self.assertEqual(_visible_texts(outside + inside + [(3, 3, "")], [0, 0, 10, 10]), inside)
        self.assertEqual(_visible_points([(1, 1), (500, 500)], [0, 0, 10, 10]), [(1, 1)])


if __name__ == "__main__":
    unittest.main()
