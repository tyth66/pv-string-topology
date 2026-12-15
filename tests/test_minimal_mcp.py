import json
from pathlib import Path
import random
import sys
import tempfile
import unittest

import pymupdf
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from pv_topology.topology.merge import merge_manifests
from pv_topology.interfaces.mcp_server import (
    DISCOVERY_RECORD_BUDGET,
    ISSUES_LOCATOR_BUDGET,
    ISSUES_LOCATOR_GROUP_BUDGET,
    ISSUES_LOCATOR_LIMIT,
    MANIFEST_DIRECT_BUDGET,
    MANIFEST_REGION_LIMIT,
    STRING_DETAIL_BUDGET,
    VIEW_IMAGE_BUDGET,
    _compact_discovery,
    _discovery_pages,
    _discovery_reply,
    _filter_manifest,
    _issue_group,
    _issue_groups,
    _issue_groups_summary,
    _json_size,
    _manifest_summary,
    _string_detail,
)
from pv_topology.extract.access.region import apply_region_access
from test_minimal_pipeline import unlabeled_pdf


def pages_pdf(path, pages=3):
    with pymupdf.open() as doc:
        for _ in range(pages):
            page = doc.new_page(width=140, height=90)
            for x in (32, 60):
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        doc.save(path)


def noisy_pages_pdf(path, pages=2, line_count=2000):
    rng = random.Random(7)
    with pymupdf.open() as document:
        for _ in range(pages):
            page = document.new_page(width=600, height=400)
            for _ in range(line_count):
                x, y = rng.randrange(600), rng.randrange(400)
                end = (x + rng.randrange(1, 30), y + rng.randrange(1, 20))
                page.draw_line((x, y), end, color=(rng.random(), rng.random(), rng.random()), width=.4)
        document.save(path)


def glyph_pdf(path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.draw_rect((34, 30, 37, 38), fill=(0, 0, 0), color=None)
        page.draw_rect((38.5, 30, 41.5, 38), fill=(0, 0, 0), color=None)
        doc.save(path)


def glyph_config():
    return {
        "mode": "pdf",
        "scope": {"regions": [{"pages": [1], "parameters": "view"}]},
        "parameters": {"view": {
            "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
            "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                      "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
            "label": {"style": "outlined_text", "id_pattern": r"(K[79])", "glyph_height_pt": [5, 9],
                      "baseline_tolerance_pt": .5, "character_gap_pt": 2,
                      "match_distance_pt": 12, "match_margin_pt": 2},
        }},
    }


def repeated_sources():
    sources = []
    for name, page, offset in (("left", 1, 0), ("right", 2, 4)):
        reference = {"source_id": "main", "page": page, "region_id": name}
        modules = [{"module_id": f"{name}-{index}", "bbox": [offset + index, 0, offset + index + 1, 1],
                    "source_ref": {**reference, "seqnos": [index]}} for index in (1, 2)]
        sources.append({
            "source": reference,
            "inventory": {"type": "explicit", "modules": modules},
            "labels": [{"string_id": "A", "label_text": "A", "route_id": name, "source_ref": reference}],
            "routes": [{"string_id": "A", "route_id": name, "source_ref": reference,
                        "ordered_module_ids": [item["module_id"] for item in modules]}],
            "unresolved": [{"description": f"{name} only", "reason": f"{name}_only", "string_id": "A"}],
        })
    return sources


def access_table(name, string_id):
    reference = {"source_id": "main", "page": 1 if name == "left" else 2, "region_id": name}
    row = {"row_id": f"{name}-row", "string_id": string_id, "group_id": "G",
           "mppt": "MPPT1", "terminal": "PV1", "count": 2,
           "source_id": "main", "region_id": name, "source_ref": reference}
    return {"source_id": "main", "region_id": name, "kind": "page", "source_ref": reference,
            "rows": [row], "inverters": [], "mppt_inventory": [], "unresolved": []}


def merge_discovery_pages(pages):
    record = {}
    for page in pages:
        slices = {item["field"]: item for item in page.get("record_slices", [])}
        for field, value in page["record"].items():
            if field not in slices:
                record[field] = value
                continue
            marker = slices[field]
            if field not in record:
                assert marker["start"] == 0
                record[field] = []
            assert len(record[field]) == marker["start"]
            assert len(value) == marker["end"] - marker["start"]
            record[field].extend(value)
            assert len(record[field]) == marker["end"]
            assert marker["end"] <= marker["total"]
    return record


def cad_discovery_fixture():
    large = {
        "layout": "Model",
        "string_label_count": 99,
        "system_tokens": 1,
        "visual_hash": "a" * 32,
        "text_candidates": [{
            "role": "string_label", "layer": "labels", "count": 99,
            "samples": [{"text": f"2NB02-{index:02d}（16）", "handle": f"{index:05X}",
                         "anchor_xy": [1015751.59825355 + index, -1489394.821344635 - index]}
                        for index in range(5)],
        } for _ in range(5)],
        "sample_string_candidates": [{"occurrence_count": 1, "layer": "labels",
                                      "text": f"2NB02-{index:02d}", "handle": f"{index:05X}"}
                                     for index in range(8)],
        "repeated_string_examples": [],
        "string_anchors": [{
            "layer": "labels", "text": f"2NB02-{index % 100:02d}（16）",
            "handle": f"{0x96AA7 + index:X}",
            "anchor_xy": [1015751.59825355 + index * 1.25, -1489394.821344635 - index * .75],
        } for index in range(99)],
        "outline_candidates": [{"layer": "modules", "short": 1134.0 + index,
                                "long": 2382.0 + index, "count": 10773 - index}
                               for index in range(20)],
        "frame_candidates": [{
            "layer": "frames", "size": [100 + index, 50],
            "bbox": [index, index, 100 + index, 50 + index], "handle": f"F{index:04X}",
            "line_layers": [{"layer": "WIRE", "count": index}],
        } for index in range(16)],
        "access_table_candidates": [{"layer": "grid", "bbox": [index, 0, index + 10, 20],
                                     "handles": [f"T{index:04X}"]} for index in range(6)],
        "access_layer_candidates": {"access_table_layer_candidates": ["grid"]},
        "insert_candidates": [{"layer": "WIRE", "block": f"PV{index}", "count": 32,
                               "samples": [{"handle": f"B{index:04X}", "x": index}]}
                              for index in range(20)],
        "wire_candidates": [{"layer": "WIRE", "entity_type": "LINE", "aci": 1, "count": 10}
                            for _ in range(20)],
        "grid_candidates": [{"layer": f"G{index}", "axis_aligned_line_count": index}
                            for index in range(17)],
    }
    small = {"layout": "Layout1", "string_anchors": [], "outline_candidates": []}
    empty = {"layout": "Layout2", "string_anchors": [], "outline_candidates": []}
    return large, small, empty


class ManifestStringFilterTests(unittest.TestCase):
    def test_repeated_string_filter_keeps_original_rows_and_shared_issues(self):
        merged, _ = merge_manifests(repeated_sources())
        apply_region_access(merged, [access_table("left", "A "), access_table("right", "A")])

        left = _filter_manifest(merged, "A@left")
        self.assertEqual([row["row_id"] for row in left["access_rows"]], ["left-row"])
        repeated, = [item for item in left["unresolved"] if item.get("type") == "repeated_string"]
        self.assertEqual(repeated["original_string_id"], "A")
        self.assertEqual({item["string_id"] for item in repeated["candidates"]}, {"A@left", "A@right"})
        shared, = [item for item in left["unresolved"] if item.get("reason") == "shared_access_row"]
        self.assertEqual(set(shared["candidate_string_ids"]), {"A@left", "A@right"})
        reasons = {item.get("reason") for item in left["unresolved"]}
        self.assertIn("left_only", reasons)
        self.assertNotIn("right_only", reasons)

        right = _filter_manifest(merged, "A@right")
        self.assertEqual([row["row_id"] for row in right["access_rows"]], ["right-row"])
        reasons = {item.get("reason") for item in right["unresolved"]}
        self.assertIn("right_only", reasons)
        self.assertNotIn("left_only", reasons)
        self.assertIn("shared_access_row", reasons)
        self.assertIn("repeated_string", {item.get("type") for item in right["unresolved"]})

    def test_renamed_string_filter_matches_count_suffix_without_crossing_regions(self):
        sources = repeated_sources()
        for source in sources:
            source["labels"][0]["string_id"] = "A(2)"
            source["routes"][0]["string_id"] = "A(2)"
        merged, _ = merge_manifests(sources)
        apply_region_access(merged, [access_table("left", "A"), access_table("right", "A ")])

        left = _filter_manifest(merged, "A(2)@left")
        self.assertEqual([row["row_id"] for row in left["access_rows"]], ["left-row"])
        shared, = [item for item in left["unresolved"] if item.get("reason") == "shared_access_row"]
        self.assertEqual(set(shared["candidate_string_ids"]), {"A(2)@left", "A(2)@right"})

        right = _filter_manifest(merged, "A(2)@right")
        self.assertEqual([row["row_id"] for row in right["access_rows"]], ["right-row"])
        self.assertIn("shared_access_row", {item.get("reason") for item in right["unresolved"]})

    def test_unique_string_filter_keeps_cross_region_access_rows_by_match_key(self):
        reference = {"source_id": "main", "page": 11, "region_id": "P11-R1"}
        source = {
            "source": reference,
            "inventory": {"type": "explicit", "modules": [
                {"module_id": "P11-Q1", "bbox": [0, 0, 1, 1], "source_ref": reference}]},
            "labels": [{"string_id": "N218ZC01", "label_text": "N218 ZC01(18)",
                        "route_id": "P11-R1-route", "source_ref": reference}],
            "routes": [{"string_id": "N218ZC01", "route_id": "P11-R1-route", "source_ref": reference,
                        "ordered_module_ids": ["P11-Q1"]}],
            "unresolved": [],
        }
        merged, _ = merge_manifests([source])
        table_ref = {"source_id": "main", "page": 14, "region_id": "P14-R1"}
        rows = [{"row_id": f"P14-R1-{group}-N218 ZC01", "string_id": "N218 ZC01",
                 "group_id": group, "inverter_id": group, "mppt": f"MPPT{index}",
                 "terminal": f"PV{index:02d}", "count": 18 if group == "N218" else 19,
                 "source_id": "main", "region_id": "P14-R1", "source_ref": table_ref}
                for index, group in enumerate(("N218", "N219", "N220"), 1)]
        apply_region_access(merged, [{
            "source_id": "main", "region_id": "P14-R1", "kind": "page", "source_ref": table_ref,
            "rows": rows, "inverters": [], "mppt_inventory": [], "unresolved": []}])

        selected = _filter_manifest(merged, "N218ZC01")
        self.assertEqual([item["row_id"] for item in selected["access_rows"]],
                         ["P14-R1-N218-N218 ZC01", "P14-R1-N219-N218 ZC01", "P14-R1-N220-N218 ZC01"])


class StringDetailBudgetTests(unittest.TestCase):
    def test_single_module_over_page_budget_reports_explicit_limit(self):
        module_id = "M0"
        source_ref = {"source_id": "main", "region_id": "wiring-main"}
        topology = {
            "source": {},
            "summary": {},
            "modules": {
                module_id: {
                    "module_id": module_id,
                    "polygon": [[0, 0], [1, 0], [1, 1]],
                    "source_ref": source_ref,
                    "source_refs": [source_ref],
                    "evidence": "x" * (STRING_DETAIL_BUDGET + 100),
                }
            },
            "labels": [],
            "strings": [{
                "string_id": "S0",
                "region_id": "wiring-main",
                "route_id": "R0",
                "member_ids": [module_id],
                "ordered_module_ids": [module_id],
                "edges": [],
            }],
            "electrical_topology": {"inverters": [], "mppts": [], "string_connections": []},
            "unresolved": [],
        }

        with self.assertRaisesRegex(ValueError, r"Module 'M0'.*cannot be delivered without loss"):
            _string_detail(topology, "topology", "S0", None)


class ManifestSummaryTests(unittest.TestCase):
    def test_summary_counts_and_bounds_regions_and_selectors(self):
        regions = [{
            "region_id": f"R{index}",
            "role": "wiring",
            "source_ref": {"page": index + 1, "bbox": [index, 0, index + 1, 1]},
            "noise": "x" * 100,
        } for index in range(MANIFEST_REGION_LIMIT + 4)]
        manifest = {
            "source": {"regions": regions},
            "inventory": {"type": "explicit", "modules": [{"module_id": f"M{index}"} for index in range(20)]},
            "routes": [{"string_id": f"S{index}", "route_id": f"route-{index}"} for index in range(5)],
            "labels": [{"string_id": f"S{index}", "label_text": f"S{index}"} for index in range(5)],
            "access_rows": [{"string_id": f"S{index}", "row_id": f"row-{index}"} for index in range(5)],
            "unresolved": [{"issue_id": "one"}],
        }

        summary = _manifest_summary(manifest)

        self.assertEqual(summary["projection"], "summary")
        self.assertEqual(summary["counts"], {
            "regions": MANIFEST_REGION_LIMIT + 4,
            "routes": 5,
            "labels": 5,
            "access_rows": 5,
            "modules": 20,
            "unresolved": 1,
        })
        self.assertEqual(summary["regions"]["returned"], MANIFEST_REGION_LIMIT)
        self.assertEqual(summary["regions"]["omitted"], 4)
        self.assertEqual(summary["regions"]["records"][0]["bounds"], [0, 0, 1, 1])
        self.assertNotIn("noise", summary["regions"]["records"][0])
        self.assertEqual(summary["string_id_examples"], ["S0", "S1"])
        self.assertEqual(summary["selectors"]["manifest_string"],
                         {"role": "manifest", "string_id": "S0"})
        self.assertLess(_json_size(summary), MANIFEST_DIRECT_BUDGET)


class IssueGroupTests(unittest.TestCase):
    def test_group_key_uses_type_and_its_own_reason(self):
        self.assertEqual(_issue_group({"type": "missing_terminal"}), "missing_terminal")
        self.assertEqual(_issue_group({"type": "missing_label", "reason": "missing_label"}), "missing_label")
        self.assertEqual(_issue_group({"type": "inferred_inverter", "basis": "label_prefix"}),
                         "inferred_inverter:label_prefix")
        self.assertEqual(_issue_group({"type": "unresolved", "source_section": "label"}), "unresolved:label")

    def test_groups_count_exactly_and_order_by_size(self):
        document = {"issues": [
            {"type": "missing_terminal", "issue_id": "a", "status": "open", "region_id": "R1"},
            {"type": "missing_terminal", "issue_id": "b", "status": "unresolved", "region_id": "R2"},
            {"type": "missing_label", "issue_id": "c", "reason": "missing_label", "status": "open",
             "region_id": "R1"},
        ], "open": 2, "unresolved": 1}
        groups = _issue_groups(document)
        self.assertEqual([entry["group"] for entry in groups], ["missing_terminal", "missing_label"])
        terminal, = [entry for entry in groups if entry["group"] == "missing_terminal"]
        self.assertEqual((terminal["type"], terminal["count"], terminal["open"], terminal["unresolved"]),
                         ("missing_terminal", 2, 1, 1))
        self.assertEqual(terminal["regions"], ["R1", "R2"])
        self.assertEqual(terminal["example"], {"issue_id": "a"})

    def test_inferred_inverter_prefix_group_includes_mapping_guidance(self):
        issues = [{
            "type": "inferred_inverter", "basis": "label_prefix",
            "issue_id": f"i{index}", "status": "open", "region_id": "wiring-main",
        } for index in range(100)]
        issues.append({"type": "missing_terminal", "issue_id": "other", "status": "open"})
        document = {"issues": issues, "open": 101, "unresolved": 0}

        groups = {entry["group"]: entry for entry in _issue_groups_summary(document)["groups"]}
        prefix = groups["inferred_inverter:label_prefix"]
        self.assertEqual(prefix["count"], 100)
        guidance = prefix["guidance"]
        self.assertIn("access table title/header", guidance)
        self.assertIn("access.inverter_group", guidance)
        self.assertIn("explicitly", guidance)
        self.assertIn("match", guidance)
        self.assertIn("label_prefix", guidance)
        self.assertNotIn("guidance", groups["missing_terminal"])

    def test_cross_match_groups_include_source_grouped_locators(self):
        pdf_ref = {"source_id": "main", "unit_id": "P14", "page": 14,
                   "region_id": "P14-table-left", "coordinate_frame": "pdf_display_pt",
                   "bbox": [0, 0, 1247, 899]}
        document = {"issues": [
            {"type": "access_row_unmatched", "reason": "access_row_unmatched",
             "issue_id": "i1", "status": "open", "region_id": "P14-table-left",
             "string_id": "N218 ZC01", "row_id": "row-1", "group_id": "N219",
             "mppt": "MPPT1", "terminal": "PV02", "count": 18, "source_ref": pdf_ref},
            {"type": "access_row_unmatched", "reason": "access_row_unmatched",
             "issue_id": "i2", "status": "open", "region_id": "P14-table-left",
             "string_id": "N218 ZC02", "row_id": "row-2", "group_id": "N220",
             "source_ref": pdf_ref},
            {"type": "missing_label", "reason": "missing_label",
             "issue_id": "i3", "status": "open", "region_id": "wiring-main",
             "route_id": "route-3", "string_id": "W97BC1",
             "candidate_string_ids": ["2NB03-17", "2NB03-16", "extra"],
             "source_ref": {"unit_id": "L1", "layout": "Model", "region_id": "wiring-main",
                            "bbox": [1, 2, 3, 4]}},
            {"type": "missing_terminal", "issue_id": "i4", "status": "open",
             "region_id": "wiring-main", "route_id": "route-4", "source_ref": pdf_ref},
        ], "open": 4, "unresolved": 0}

        groups = {entry["group"]: entry for entry in _issue_groups_summary(document)["groups"]}
        unmatched = groups["access_row_unmatched"]
        self.assertEqual(unmatched["count"], 2)
        self.assertEqual(unmatched["example"]["issue_id"], "i1")
        locator, = unmatched["locators"]
        self.assertEqual(locator["source"], {
            "source_id": "main", "unit_id": "P14", "page": 14, "region_id": "P14-table-left"})
        self.assertEqual([item["issue_id"] for item in locator["items"]], ["i1", "i2"])
        self.assertEqual(locator["items"][0]["row_id"], "row-1")
        self.assertEqual(locator["items"][0]["group_id"], "N219")
        self.assertEqual((locator["items"][0]["mppt"], locator["items"][0]["terminal"],
                          locator["items"][0]["count"]), ("MPPT1", "PV02", 18))
        self.assertNotIn("region_id", locator["items"][0])
        self.assertNotIn("bbox", json.dumps(unmatched["locators"], ensure_ascii=False))

        missing = groups["missing_label"]
        missing_item, = missing["locators"][0]["items"]
        self.assertEqual((missing_item["route_id"], missing_item["string_id"]), ("route-3", "W97BC1"))
        self.assertEqual(missing_item["candidate_string_ids"], ["2NB03-17", "2NB03-16"])
        self.assertNotIn("locators", groups["missing_terminal"])
        self.assertNotIn("locators_omitted", unmatched)

    def test_locator_entries_are_bounded_and_keep_group_contract(self):
        issues = [
            {"type": "access_row_missing", "reason": "access_row_missing",
             "issue_id": f"issue-{index}", "status": "open", "region_id": "P11-R1",
             "string_id": f"N219ZC{index:02d}",
             "source_ref": {"unit_id": "P11", "page": 11, "region_id": "P11-R1",
                            "bbox": [index, 0, index + 1, 1]}}
            for index in range(12)
        ]
        document = {"issues": issues, "open": 12, "unresolved": 0}
        summary = _issue_groups_summary(document)
        group, = summary["groups"]
        shown = sum(len(locator["items"]) for locator in group["locators"])
        self.assertEqual(group["count"], 12)
        self.assertEqual(shown, ISSUES_LOCATOR_LIMIT)
        self.assertEqual(group["locators_omitted"], 12 - ISSUES_LOCATOR_LIMIT)
        self.assertLessEqual(_json_size(group["locators"]), ISSUES_LOCATOR_GROUP_BUDGET)
        self.assertIn("read_artifact(role='issues'", summary["read_group"])

        oversized = {"issues": [{
            "type": "missing_label", "reason": "missing_label", "issue_id": "x" * 4000,
            "status": "open", "string_id": "W1",
            "source_ref": {"unit_id": "L1", "layout": "Model", "region_id": "wiring-main"},
        }], "open": 1, "unresolved": 0}
        bounded = _issue_groups_summary(oversized)
        group, = bounded["groups"]
        self.assertEqual(group["locators"], [])
        self.assertEqual(group["locators_omitted"], 1)
        self.assertIn("read_artifact(role='issues'", bounded["read_group"])
        self.assertLessEqual(_json_size(group["locators"]), ISSUES_LOCATOR_BUDGET)


class CompactDiscoveryTests(unittest.TestCase):
    def test_projection_keeps_all_ids_and_cad_frame_facts_without_page_duplicates(self):
        frame = {
            "layer": "0",
            "size": [100, 50],
            "bbox": [10, 20, 110, 70],
            "component_like": 32,
            "line_layers": [{"layer": "WIRE", "count": 8}],
            "same_size_frames": 4,
            "same_component_frames": 2,
            "handle": "A1",
        }
        found = {
            "task_id": "a" * 32,
            "source": "book.dwg",
            "inventory": {
                "mode": "cad",
                "coordinate_frame": "drawing_xy",
                "audit_errors": [],
                "audit_fix_count": 1,
                "drawing": "converted.dxf",
                "layouts": [{"layout": "Model", "text_candidates": {"large": "detail"}}],
                "references": {"ref1": {"pages": [{"page": 1}]}},
            },
            "units": [{
                "unit_id": "L1",
                "kind": "layout",
                "source_ref": {"source_id": "main", "layout": "Model"},
                "signals": {
                    "bounds": None,
                    "module_like": 32,
                    "array_like": 32,
                    "linework": 8,
                    "frame_candidates": [frame],
                    "insert_blocks": [{"layer": "WIRE", "block": "PV", "count": 32}],
                    "title_hints": [],
                },
                "suggested": {"roles": ["wiring"], "priority": 0, "reason": "derived"},
            }],
        }

        compact = _compact_discovery(found)

        self.assertEqual([unit["unit_id"] for unit in compact["units"]], ["L1"])
        self.assertEqual(compact["inventory"]["source_ids"], ["main", "ref1"])
        self.assertNotIn("layouts", compact["inventory"])
        self.assertNotIn("references", compact["inventory"])
        signals = compact["units"][0]["signals"]
        suggested = compact["units"][0]["suggested"]
        self.assertEqual(signals["frame_candidates"], [frame])
        self.assertEqual(signals["insert_blocks"], [{"layer": "WIRE", "block": "PV", "count": 32}])
        self.assertNotIn("bounds", signals)
        self.assertNotIn("array_like", signals)
        self.assertEqual(suggested, {"roles": ["wiring"], "priority": 0})

    def test_pdf_projection_keeps_only_first_screen_numbers(self):
        found = {
            "task_id": "b" * 32,
            "source": "book.pdf",
            "inventory": {"mode": "pdf", "coordinate_frame": "pdf_display_pt", "pages": [{"page": 1}]},
            "units": [{
                "unit_id": "P1",
                "kind": "page",
                "source_ref": {"source_id": "main", "page": 1},
                "signals": {
                    "bounds": [0, 0, 100, 100],
                    "module_like": 12,
                    "array_like": 3,
                    "linework": 8,
                    "stroke_paths": 2,
                    "label_count": 1,
                    "access_headings": 0,
                    "mppt_tokens": 0,
                    "word_count": 14,
                    "raster_fraction": .25,
                    "visual_hash": "drop-from-first-screen",
                    "system_tokens": 5,
                    "title_hints": ["drop-from-first-screen"],
                },
                "suggested": {"roles": ["wiring"], "priority": 1, "reason": "derived"},
            }],
        }

        compact = _compact_discovery(found)
        unit = compact["units"][0]

        self.assertEqual(unit, {
            "unit_id": "P1",
            "priority": 1,
            "signals": {
                "module_like": 12,
                "array_like": 3,
                "linework": 8,
                "label_count": 1,
                "access_headings": 0,
                "mppt_tokens": 0,
                "word_count": 14,
                "raster_fraction": .25,
            },
        })
        self.assertNotIn("bounds", unit["signals"])


class DiscoveryRecordBudgetTests(unittest.TestCase):
    source_ref = {"layout": "Model", "source_id": "main"}

    def test_oversized_list_splits_with_explicit_slices_and_reconstructs(self):
        anchors = [{
            "layer": "labels", "text": f"2NB02-{index:03d}", "handle": f"{index:05X}",
            "anchor_xy": [1015751.5 + index, -1489394.8 - index],
        } for index in range(320)]
        record = {
            "layout": "Model",
            "visual_hash": "a" * 32,
            "string_anchors": anchors,
            "outline_candidates": [{"layer": "modules", "count": 10773 - index}
                                   for index in range(20)],
            "tail": {"complete": True},
        }

        pages = _discovery_pages("L1", self.source_ref, record)
        self.assertGreater(len(pages), 1)
        replies = [
            _discovery_reply("L1", self.source_ref, page["record"], page["slices"],
                             number, len(pages))
            for number, page in enumerate(pages, 1)
        ]
        self.assertTrue(all(_json_size(reply) <= DISCOVERY_RECORD_BUDGET for reply in replies))
        slices = [item for reply in replies for item in reply.get("record_slices", [])]
        self.assertTrue(slices)
        self.assertEqual({item["field"] for item in slices}, {"string_anchors"})
        self.assertEqual(slices[0]["start"], 0)
        self.assertEqual(slices[-1]["end"], len(anchors))
        for left, right in zip(slices, slices[1:]):
            self.assertEqual(left["end"], right["start"])
        self.assertTrue(all(item["total"] == len(anchors) for item in slices))
        self.assertEqual(merge_discovery_pages(replies), record)

    def test_single_field_or_item_over_budget_reports_explicit_limit(self):
        with self.assertRaisesRegex(
                ValueError, r"field 'huge'.*cannot be delivered without loss"):
            _discovery_pages(
                "L1", self.source_ref,
                {"huge": "x" * (DISCOVERY_RECORD_BUDGET + 100)})
        with self.assertRaisesRegex(
                ValueError, r"field 'items' item 0.*cannot be delivered without loss"):
            _discovery_pages(
                "L1", self.source_ref,
                {"items": ["x" * (DISCOVERY_RECORD_BUDGET + 100)]})


class McpTests(unittest.IsolatedAsyncioTestCase):
    async def test_five_tools_and_targeted_correction(self):
        with tempfile.TemporaryDirectory() as work:
            unlabeled_pdf(Path(work) / "wire.pdf")
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()
                self.assertEqual({tool.name for tool in (await session.list_tools()).tools},
                                 {"discover", "view_unit", "classify_units", "extract", "read_artifact"})

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    if name == "view_unit":
                        self.assertEqual(response.content[1].mime_type, "image/png")
                    return json.loads(response.content[0].text)

                task = (await call("discover", source="wire.pdf"))["task_id"]
                view = await call("view_unit", task_id=task, unit_id="P1")
                reference = view["source_ref"]
                self.assertEqual(reference, {"source_id": "main", "unit_id": "P1", "page": 1,
                                             "coordinate_frame": "pdf_display_pt", "bbox": [0, 0, 140, 90]})
                await call("classify_units", task_id=task, units={
                    "P1": {"decision": "extract", "roles": ["wiring"], "reason": "module array"}})
                totals = {"module_count": 2, "source_ref": reference}
                initial = await call("extract", task_id=task, config={"declared_totals": totals})
                self.assertEqual(initial["status"], "needs_correction")
                issues = (await call("read_artifact", task_id=task, role="issues"))["issues"]
                missing, = [issue for issue in issues if issue["type"] == "missing_label"]
                target = {key: missing[key] for key in ("region_id", "route_id")}
                crop = await call("view_unit", task_id=task, unit_id="P1", bbox=missing["source_ref"]["bbox"], overlay=True)
                self.assertTrue(crop["overlay"])
                inspection = await call("view_unit", task_id=task, unit_id="P1", bbox=missing["source_ref"]["bbox"])
                crop_reference = inspection["source_ref"]
                result = await call("extract", task_id=task, config={"corrections": [
                    {**target, "type": "label", "string_id": "A-01", "count": 2, "bbox": [25, 35, 50, 45]},
                    {**target, "type": "electrical", "inverter_id": "A", "mppt": "MPPT1", "terminal": "PV1",
                     "basis": "Synthetic table", "status": "confirmed", "source_ref": crop_reference}]})
                self.assertEqual(result["status"], "completed")
                self.assertTrue(result["region_results"]["P1-R1"]["reused"])
                self.assertEqual(result["topology_summary"]["series_edge_count"], 1)
                repeated = await call("extract", task_id=task)
                self.assertEqual(repeated["status"], "completed")
                topology = await call("read_artifact", task_id=task, role="topology")
                filtered = await call("read_artifact", task_id=task, role="topology", string_id="A-01")
                self.assertNotIn("selection", topology)
                self.assertEqual(filtered["selection"]["string_id"], "A-01")
                self.assertEqual([item["string_id"] for item in filtered["strings"]], ["A-01"])
                self.assertEqual(filtered["summary"], topology["summary"])
                self.assertTrue(set(filtered["modules"]).issubset(filtered["selection"]["module_ids"]))
                connection, = filtered["electrical_topology"]["string_connections"]
                self.assertEqual(connection["string_id"], "A-01")
                manifest = await call("read_artifact", task_id=task, role="manifest", string_id="A-01")
                self.assertEqual([item["string_id"] for item in manifest["routes"]], ["A-01"])
                self.assertEqual(
                    {item["module_id"] for item in manifest["inventory"]["modules"]},
                    set(filtered["selection"]["module_ids"]))
                full_manifest = await call("read_artifact", task_id=task, role="manifest")
                self.assertNotIn("projection", full_manifest)
                self.assertEqual(full_manifest["routes"], json.loads(
                    (Path(work) / "runs" / task / "result" / "manifest.json").read_text())["routes"])
                string_page = await call("read_artifact", task_id=task, role="topology", page=1)
                self.assertEqual((string_page["projection"], string_page["string_total"]), ("strings", 1))
                self.assertEqual(string_page["records"][0]["string_id"], "A-01")
                settings = json.loads((Path(work) / "runs" / task / "settings.json").read_text())
                self.assertEqual(settings["declared_totals"], totals)
                missing_string = await session.call_tool(
                    "read_artifact", {"task_id": task, "role": "topology", "string_id": "missing"})
                self.assertTrue(missing_string.is_error)

    async def test_large_manifest_returns_summary_then_topology_and_string_detail(self):
        with tempfile.TemporaryDirectory() as work:
            task = "a" * 32
            directory = Path(work) / "runs" / task
            result = directory / "result"
            result.mkdir(parents=True)
            regions = [{
                "region_id": f"R{index}",
                "role": "wiring",
                "source_ref": {"page": index + 1, "bbox": [index, 0, index + 1, 1]},
            } for index in range(20)]
            routes = [{
                "string_id": f"S{index:04}",
                "route_id": f"R0-route-{index}",
                "source_ref": {"region_id": "R0", "page": 1, "bbox": [0, 0, 10, 10]},
                "ordered_module_ids": [f"M{index:04}"],
            } for index in range(200)]
            modules = [{
                "module_id": f"M{index:04}",
                "bbox": [index, 0, index + 1, 1],
                "source_ref": {"region_id": "R0", "page": 1},
            } for index in range(200)]
            manifest = {
                "source": {"regions": regions},
                "inventory": {"type": "explicit", "modules": modules},
                "routes": routes,
                "labels": [{
                    "string_id": item["string_id"], "label_text": item["string_id"],
                    "route_id": item["route_id"], "source_ref": item["source_ref"],
                } for item in routes],
                "access_rows": [{
                    "string_id": item["string_id"], "row_id": f"row-{index}",
                    "region_id": "R0", "source_ref": item["source_ref"],
                } for index, item in enumerate(routes)],
                "unresolved": [],
            }
            self.assertGreater(_json_size(manifest), MANIFEST_DIRECT_BUDGET)
            (result / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
            topology = {
                "summary": {},
                "strings": [{
                    "string_id": item["string_id"], "region_id": "R0", "route_id": item["route_id"],
                    "label_text": item["string_id"], "module_count": 1, "declared_module_count": 1,
                    "edges": [], "direction_basis": "verified_polarity", "status": "traced",
                } for item in routes],
                "electrical_topology": {"string_connections": [], "inverters": [], "mppts": []},
                "unresolved": [],
            }
            (result / "topology.json").write_text(json.dumps(topology, ensure_ascii=False, indent=2))
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return json.loads(response.content[0].text)

                summary = await call("read_artifact", task_id=task, role="manifest")
                self.assertEqual(summary["projection"], "summary")
                self.assertEqual(summary["counts"]["routes"], 200)
                self.assertEqual(summary["regions"]["total"], 20)
                self.assertEqual(summary["regions"]["returned"], MANIFEST_REGION_LIMIT)
                self.assertEqual(summary["regions"]["omitted"], 20 - MANIFEST_REGION_LIMIT)
                self.assertNotIn("routes", summary)
                self.assertLess(_json_size(summary), MANIFEST_DIRECT_BUDGET)

                strings = await call("read_artifact", task_id=task, role="topology", page=1)
                self.assertEqual(strings["string_total"], 200)
                self.assertEqual(strings["records"][0]["string_id"], "S0000")

                detail = await call("read_artifact", task_id=task, role="manifest", string_id="S0000")
                self.assertEqual([item["string_id"] for item in detail["routes"]], ["S0000"])
                self.assertEqual([item["string_id"] for item in detail["labels"]], ["S0000"])
                self.assertEqual([item["row_id"] for item in detail["access_rows"]], ["row-0"])
                self.assertEqual([item["module_id"] for item in detail["inventory"]["modules"]], ["M0000"])
                self.assertNotIn("projection", detail)
                self.assertNotIn("source_scope", detail)

    async def test_oversized_string_detail_scopes_source_and_pages_every_module(self):
        with tempfile.TemporaryDirectory() as work:
            task = "b" * 32
            directory = Path(work) / "runs" / task / "result"
            directory.mkdir(parents=True)
            module_ids = [f"M{index:03d}" for index in range(32)]
            module_ref = {"source_id": "main", "unit_id": "L1", "region_id": "wiring-main"}
            modules = [{
                "module_id": module_id,
                "row": index,
                "column": index,
                "polygon": [[index, 0], [index + 1, 0], [index + 1, 1], [index, 1]],
                "source_ref": module_ref,
                "source_refs": [module_ref],
                "evidence": f"{module_id}:" + "x" * 1_400,
            } for index, module_id in enumerate(module_ids)]
            inverter_groups = [{"group_id": "INV1", "inverter_id": "INV1", "source_ref": {"region_id": "wiring-main"}}]
            inverter_groups.extend({
                "group_id": f"INV{index}", "inverter_id": f"INV{index}",
                "noise": "g" * 500,
            } for index in range(2, 16))
            mppt_inventory = [{
                "inverter_id": "INV1", "mppt": f"MPPT{index}",
                "source_ref": {"region_id": "access-INV1"},
            } for index in range(1, 9)]
            mppt_inventory.extend({
                "inverter_id": f"INV{index}", "mppt": f"MPPT{item}",
                "noise": "m" * 600,
            } for index in range(2, 20) for item in range(1, 5))
            access_tables = [{
                "region_id": "access-INV1", "kind": "layout",
                "source_ref": {"region_id": "access-INV1"}, "rows": 8,
            }]
            access_tables.extend({
                "region_id": f"access-INV{index}", "kind": "layout",
                "source_ref": {"region_id": f"access-INV{index}"},
                "noise": "a" * 800,
            } for index in range(2, 14))
            source = {
                "file": "/frozen/fixture.dxf",
                "coordinate_frame": "drawing_xy",
                "regions": [
                    {"region_id": "wiring-main", "role": "wiring"},
                    {"region_id": "access-INV1", "role": "access"},
                    *[{"region_id": f"unused-{index}", "noise": "r" * 500} for index in range(40)],
                ],
                "inverter_groups": inverter_groups,
                "mppt_inventory": mppt_inventory,
                "access_tables": access_tables,
            }
            route = {
                "string_id": "S0",
                "route_id": "R0",
                "ordered_module_ids": module_ids,
                "source_ref": {"region_id": "wiring-main"},
            }
            label = {
                "string_id": "S0", "group_id": "INV1", "route_id": "R0",
                "source_ref": {"region_id": "wiring-main"},
            }
            access_row = {
                "string_id": "S0", "row_id": "row-0", "group_id": "INV1",
                "inverter_id": "INV1", "mppt": "MPPT1", "terminal": "PV1",
                "region_id": "access-INV1", "source_ref": {"region_id": "access-INV1"},
            }
            manifest = {
                "source": source,
                "inventory": {"type": "explicit", "modules": modules},
                "routes": [route],
                "labels": [label],
                "access_rows": [access_row],
                "unresolved": [],
            }
            topology = {
                "source": {
                    key: value for key, value in source.items()
                    if key != "regions"
                },
                "summary": {"module_count": len(modules), "string_count": 1},
                "modules": {item["module_id"]: item for item in modules},
                "labels": [label],
                "strings": [{
                    "string_id": "S0", "group_id": "INV1", "region_id": "wiring-main",
                    "route_id": "R0", "member_ids": module_ids, "ordered_module_ids": module_ids,
                    "edges": [{"from": left, "to": right} for left, right in zip(module_ids, module_ids[1:])],
                    "source_ref": {"region_id": "wiring-main"},
                    "source_refs": [{"region_id": "access-INV1"}],
                }],
                "electrical_topology": {
                    "inverters": [{"inverter_id": "INV1"}],
                    "mppts": [{"inverter_id": "INV1", "mppt": "MPPT1"}],
                    "string_connections": [{
                        "string_id": "S0", "inverter_id": "INV1", "mppt": "MPPT1", "terminal": "PV1",
                        "source_ref": {"region_id": "wiring-main"},
                    }],
                },
                "unresolved": [],
            }
            (directory / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
            (directory / "topology.json").write_text(json.dumps(topology, ensure_ascii=False, indent=2))
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return json.loads(response.content[0].text)

                async def collect_modules(role, first):
                    pages = [first]
                    for page_number in range(2, first["pages"] + 1):
                        page = await call("read_artifact", task_id=task, role=role,
                                          string_id="S0", page=page_number)
                        self.assertEqual(page["page"], page_number)
                        pages.append(page)
                    records = {}
                    for page in pages:
                        self.assertLessEqual(_json_size(page), STRING_DETAIL_BUDGET)
                        self.assertEqual(page["projection"], "string_modules")
                        self.assertEqual(page["source_scope"], "string_refs")
                        self.assertEqual(page["module_total"], len(module_ids))
                        self.assertEqual(page["selection"]["module_ids"], sorted(module_ids))
                        self.assertEqual(page["source"]["file"], "/frozen/fixture.dxf")
                        if role == "manifest":
                            page_modules = page["inventory"]["modules"]
                            self.assertEqual(page["routes"][0]["ordered_module_ids"], module_ids)
                            self.assertEqual(page["access_rows"][0]["source_ref"],
                                             {"region_id": "access-INV1"})
                        else:
                            page_modules = list(page["modules"].values())
                            self.assertEqual(page["strings"][0]["ordered_module_ids"], module_ids)
                            self.assertEqual(
                                page["electrical_topology"]["string_connections"][0]["source_ref"],
                                {"region_id": "wiring-main"})
                        for module in page_modules:
                            self.assertNotIn(module["module_id"], records)
                            records[module["module_id"]] = module
                    return pages, records

                manifest_first = await call(
                    "read_artifact", task_id=task, role="manifest", string_id="S0")
                self.assertEqual((manifest_first["page"], manifest_first["next_page"]), (1, 2))
                self.assertGreater(manifest_first["pages"], 1)
                self.assertEqual(
                    {item["region_id"] for item in manifest_first["source"]["regions"]},
                    {"wiring-main", "access-INV1"})
                self.assertEqual(
                    [item["source_ref"] for item in manifest_first["source"]["inverter_groups"]],
                    [{"region_id": "wiring-main"}])
                self.assertEqual(
                    {item["inverter_id"] for item in manifest_first["source"]["inverter_groups"]},
                    {"INV1"})
                self.assertEqual(
                    {item["mppt"] for item in manifest_first["source"]["mppt_inventory"]},
                    {f"MPPT{index}" for index in range(1, 9)})
                self.assertEqual(
                    {item["region_id"] for item in manifest_first["source"]["access_tables"]},
                    {"access-INV1"})
                self.assertEqual(
                    [item["source_ref"] for item in manifest_first["source"]["access_tables"]],
                    [{"region_id": "access-INV1"}])
                manifest_pages, manifest_modules = await collect_modules("manifest", manifest_first)
                self.assertIsNone(manifest_pages[-1]["next_page"])
                self.assertEqual(manifest_modules, {item["module_id"]: item for item in modules})

                topology_first = await call(
                    "read_artifact", task_id=task, role="topology", string_id="S0")
                self.assertEqual((topology_first["page"], topology_first["next_page"]), (1, 2))
                self.assertGreater(topology_first["pages"], 1)
                self.assertEqual(
                    {item["inverter_id"] for item in topology_first["source"]["inverter_groups"]},
                    {"INV1"})
                self.assertEqual(
                    {item["mppt"] for item in topology_first["source"]["mppt_inventory"]},
                    {f"MPPT{index}" for index in range(1, 9)})
                self.assertEqual(
                    {item["region_id"] for item in topology_first["source"]["access_tables"]},
                    {"access-INV1"})
                topology_pages, topology_modules = await collect_modules("topology", topology_first)
                self.assertIsNone(topology_pages[-1]["next_page"])
                self.assertEqual(topology_modules, {item["module_id"]: item for item in modules})

                for role, first in (("manifest", manifest_first), ("topology", topology_first)):
                    invalid = await session.call_tool("read_artifact", {
                        "task_id": task, "role": role, "string_id": "S0",
                        "page": first["pages"] + 1,
                    })
                    self.assertTrue(invalid.is_error)
                    self.assertIn("Use page in 1..", invalid.content[0].text)

    async def test_issue_groups_and_group_deferral(self):
        with tempfile.TemporaryDirectory() as work:
            unlabeled_pdf(Path(work) / "wire.pdf")
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return json.loads(response.content[0].text)

                task = (await call("discover", source="wire.pdf"))["task_id"]
                view = await call("view_unit", task_id=task, unit_id="P1")
                await call("classify_units", task_id=task, units={
                    "P1": {"decision": "extract", "roles": ["wiring"], "reason": "module array"}})
                initial = await call("extract", task_id=task, config={
                    "declared_totals": {"module_count": 2, "source_ref": view["source_ref"]}})
                self.assertEqual(initial["status"], "needs_correction")

                summary = initial["issue_groups"]
                issues = (await call("read_artifact", task_id=task, role="issues"))["issues"]
                self.assertEqual(summary["issues_total"], len(issues))
                self.assertEqual(sum(entry["count"] for entry in summary["groups"]), len(issues))
                self.assertIn("missing_label", {entry["group"] for entry in summary["groups"]})

                missing = next(issue for issue in issues if issue["type"] == "missing_label")
                label_group = next(entry for entry in summary["groups"] if entry["group"] == "missing_label")
                label_item, = label_group["locators"][0]["items"]
                self.assertEqual(
                    (label_item["issue_id"], label_item["route_id"]),
                    (missing["issue_id"], missing["route_id"]))
                self.assertEqual(label_item.get("string_id"), missing.get("string_id"))
                group = await call("read_artifact", task_id=task, role="issues", group="missing_label")
                self.assertEqual((group["group"], group["page"], group["group_total"]),
                                 ("missing_label", 1, 1))
                record, = group["records"]
                self.assertEqual(record["issue_id"], missing["issue_id"])
                self.assertEqual(record["source_ref"], missing["source_ref"])

                inspection = await call("view_unit", task_id=task, unit_id="P1", bbox=missing["source_ref"]["bbox"])
                deferred = await call("extract", task_id=task, config={"corrections": [
                    {"type": "unresolved_group", "group": "missing_label",
                     "reason": "No string label is printed on the cable.",
                     "checked_refs": [inspection["source_ref"]]}]})
                self.assertEqual((deferred["unresolved_issues"], deferred["issue_groups"]["unresolved"]), (1, 1))
                settled = (await call("read_artifact", task_id=task, role="issues"))["issues"]
                self.assertEqual({issue["issue_id"]: issue["status"] for issue in settled}[missing["issue_id"]],
                                 "unresolved")

                target = {key: missing[key] for key in ("region_id", "route_id")}
                again = await session.call_tool("extract", {"task_id": task, "config": {"corrections": [
                    {"type": "unresolved_group", "group": "missing_label", "reason": "already deferred",
                     "checked_refs": [inspection["source_ref"]]}]}})
                combined = await session.call_tool("extract", {"task_id": task, "config": {"corrections": [
                    {**target, "type": "label", "string_id": "A-01", "count": 2, "bbox": [25, 35, 50, 45]},
                    {"type": "unresolved_group", "group": "missing_inverter", "reason": "r",
                     "checked_refs": [inspection["source_ref"]]}]}})
                self.assertTrue(again.is_error)
                self.assertTrue(combined.is_error)

                no_refs = await session.call_tool("extract", {"task_id": task, "config": {"corrections": [
                    {"type": "unresolved_group", "group": "missing_inverter", "reason": "no refs"}]}})
                unknown = await session.call_tool("extract", {"task_id": task, "config": {"corrections": [
                    {"type": "unresolved_group", "group": "no_such_group", "reason": "r",
                     "checked_refs": [inspection["source_ref"]]}]}})
                self.assertTrue(no_refs.is_error)
                self.assertTrue(unknown.is_error)

    async def test_view_unit_batch_orders_multi_page_images_and_keeps_single(self):
        with tempfile.TemporaryDirectory() as work:
            pages_pdf(Path(work) / "wire.pdf", 8)
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return response

                task = json.loads((await call("discover", source="wire.pdf")).content[0].text)["task_id"]
                single = await call("view_unit", task_id=task, unit_id="P1")
                self.assertEqual([block.type for block in single.content], ["text", "image"])
                self.assertEqual(json.loads(single.content[0].text)["unit_id"], "P1")
                self.assertEqual(single.content[1].mime_type, "image/png")

                batch = await call("view_unit", task_id=task, unit_id=["P1", "P2", "P3"], scale=3)
                self.assertEqual([block.type for block in batch.content],
                                 ["text", "image", "text", "image", "text", "image"])
                metas = [json.loads(block.text) for block in batch.content if block.type == "text"]
                self.assertEqual([meta["unit_id"] for meta in metas], ["P1", "P2", "P3"])
                self.assertEqual([meta["source_ref"]["page"] for meta in metas], [1, 2, 3])
                self.assertEqual([meta["scale"] for meta in metas], [3, 3, 3])
                self.assertTrue(all(block.mime_type == "image/png"
                                    for block in batch.content if block.type == "image"))
                self.assertTrue(all(len(block.data) > 1000 for block in batch.content if block.type == "image"))

                full_batch = await call(
                    "view_unit", task_id=task, unit_id=[f"P{page}" for page in range(1, 9)], scale=3)
                self.assertEqual([block.type for block in full_batch.content],
                                 ["text", "image"] * 8)
                full_metas = [json.loads(block.text) for block in full_batch.content if block.type == "text"]
                self.assertEqual([meta["unit_id"] for meta in full_metas], [f"P{page}" for page in range(1, 9)])
                self.assertEqual([meta["source_ref"]["page"] for meta in full_metas], list(range(1, 9)))
                self.assertEqual([meta["scale"] for meta in full_metas], [3] * 8)
                image_bytes = sum(len(block.data) for block in full_batch.content if block.type == "image")
                self.assertLessEqual(image_bytes, VIEW_IMAGE_BUDGET)

                partial = await call("view_unit", task_id=task, unit_id=["P2", "missing-unit"])
                self.assertEqual([block.type for block in partial.content], ["text", "image", "text"])
                self.assertIn("error", json.loads(partial.content[2].text))
                views = {view["unit_id"] for view in
                         json.loads((Path(work) / "runs" / task / "units.json").read_text())["views"]}
                self.assertEqual(views, {f"P{page}" for page in range(1, 9)})
                self.assertTrue((await session.call_tool(
                    "view_unit", {"task_id": task, "unit_id": [f"P{page}" for page in range(1, 10)]})).is_error)
                self.assertTrue((await session.call_tool(
                    "view_unit", {"task_id": task, "unit_id": ["P1"], "bbox": [0, 0, 10, 10]})).is_error)

    async def test_view_unit_accepts_quoted_id_and_null_scale(self):
        with tempfile.TemporaryDirectory() as work:
            pages_pdf(Path(work) / "wire.pdf", 15)
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return response

                task = json.loads((await call("discover", source="wire.pdf")).content[0].text)["task_id"]
                encoded_batch = await call(
                    "view_unit", task_id=task,
                    unit_id='["P8", "P9", "P10", "P11", "P12", "P13", "P14", "P15"]',
                    scale=None)
                self.assertEqual([block.type for block in encoded_batch.content], ["text", "image"] * 8)
                batch_metas = [json.loads(block.text) for block in encoded_batch.content if block.type == "text"]
                self.assertEqual([meta["unit_id"] for meta in batch_metas],
                                 [f"P{page}" for page in range(8, 16)])
                self.assertEqual([meta["scale"] for meta in batch_metas], [2.0] * 8)

                quoted = await call("view_unit", task_id=task, unit_id='"P9"', scale=1.2)
                self.assertEqual([block.type for block in quoted.content], ["text", "image"])
                quoted_meta = json.loads(quoted.content[0].text)
                self.assertEqual((quoted_meta["unit_id"], quoted_meta["page"], quoted_meta["scale"]),
                                 ("P9", 9, 1.2))
                self.assertEqual(quoted_meta["source_ref"]["unit_id"], "P9")
                ledger_path = Path(work) / "runs" / task / "units.json"
                recorded_ids = {view["unit_id"] for view in json.loads(ledger_path.read_text())["views"]}
                self.assertIn("P9", recorded_ids)
                self.assertNotIn('"P9"', recorded_ids)

                unknown = await session.call_tool(
                    "view_unit", {"task_id": task, "unit_id": '"P99"', "scale": 1.2})
                self.assertTrue(unknown.is_error)
                self.assertIn("Unknown unit_id", unknown.content[0].text)

                ledger = json.loads(ledger_path.read_text())
                literal = json.loads(json.dumps(
                    next(item for item in ledger["units"] if item["unit_id"] == "P15")))
                literal["unit_id"] = '"P9"'
                ledger["units"].append(literal)
                ledger_path.write_text(json.dumps(ledger), encoding="utf-8")

                exact = await call("view_unit", task_id=task, unit_id='"P9"', scale=1.2)
                exact_meta = json.loads(exact.content[0].text)
                self.assertEqual((exact_meta["unit_id"], exact_meta["page"]), ('"P9"', 15))

    async def test_discover_is_compact_and_artifact_selects_full_unit_or_page(self):
        with tempfile.TemporaryDirectory() as work:
            pages_pdf(Path(work) / "wire.pdf", 3)
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return json.loads(response.content[0].text)

                found = await call("discover", source="wire.pdf")
                task = found["task_id"]
                self.assertEqual([unit["unit_id"] for unit in found["units"]], ["P1", "P2", "P3"])
                self.assertEqual(found["inventory"]["units_total"], 3)
                self.assertNotIn("pages", found["inventory"])
                self.assertNotIn("outline_signatures", json.dumps(found, ensure_ascii=False))
                self.assertEqual(set(found["units"][0]), {"unit_id", "priority", "signals"})
                self.assertNotIn("bounds", found["units"][0]["signals"])

                legacy_units = await call("read_artifact", task_id=task, role="units")
                self.assertEqual(len(legacy_units["units"]), 3)
                self.assertIn("bounds", legacy_units["units"][0]["signals"])
                full_unit = await call("read_artifact", task_id=task, role="units", unit_id="P2")
                self.assertEqual(full_unit, legacy_units["units"][1])

                page_record = await call("read_artifact", task_id=task, role="discovery", page=2)
                self.assertEqual((page_record["unit_id"], page_record["record"]["page"]), ("P2", 2))
                self.assertIn("outline_signatures", page_record["record"])
                by_unit = await call("read_artifact", task_id=task, role="discovery", unit_id="P3")
                self.assertEqual(by_unit["record"]["page"], 3)
                raw = json.loads((Path(work) / "runs" / task / "discovery.json").read_text())
                self.assertEqual(page_record, {
                    "unit_id": "P2", "source_ref": legacy_units["units"][1]["source_ref"],
                    "record": raw["pages"][1],
                })
                self.assertEqual(by_unit, {
                    "unit_id": "P3", "source_ref": legacy_units["units"][2]["source_ref"],
                    "record": raw["pages"][2],
                })

                bad_page = await session.call_tool(
                    "read_artifact", {"task_id": task, "role": "discovery", "page": 4})
                both = await session.call_tool(
                    "read_artifact",
                    {"task_id": task, "role": "units", "page": 1, "unit_id": "P1"})
                self.assertTrue(bad_page.is_error)
                self.assertTrue(both.is_error)

    async def test_oversized_discovery_record_pages_and_small_units_stay_unchanged(self):
        with tempfile.TemporaryDirectory() as work:
            task = "c" * 32
            directory = Path(work) / "runs" / task
            directory.mkdir(parents=True)
            large, small, empty = cad_discovery_fixture()
            refs = [
                {"layout": "Model", "source_id": "main"},
                {"layout": "Layout1", "source_id": "main"},
                {"layout": "Layout2", "source_id": "main"},
            ]
            units = [{
                "unit_id": f"L{index}", "kind": "layout", "source_ref": reference,
                "signals": {}, "suggested": {},
            } for index, reference in enumerate(refs, 1)]
            (directory / "units.json").write_text(
                json.dumps({"units": units}, ensure_ascii=False), encoding="utf-8")
            (directory / "discovery.json").write_text(json.dumps({
                "mode": "cad", "coordinate_frame": "cad_wcs",
                "layouts": [large, small, empty], "drawing": "Model.dwg", "references": {},
            }, ensure_ascii=False), encoding="utf-8")
            self.assertGreater(_json_size({
                "unit_id": "L1", "source_ref": refs[0], "record": large,
            }), DISCOVERY_RECORD_BUDGET)
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()
                self.assertEqual({tool.name for tool in (await session.list_tools()).tools},
                                 {"discover", "view_unit", "classify_units", "extract", "read_artifact"})

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return response, json.loads(response.content[0].text)

                response, first = await call(
                    "read_artifact", task_id=task, role="discovery", page=1)
                self.assertEqual(
                    (first["unit_id"], first["projection"], first["page"]),
                    ("L1", "discovery_record", 1))
                self.assertGreater(first["pages"], 1)
                self.assertEqual(first["next_page"], 2)
                self.assertEqual(first["source_ref"], refs[0])
                self.assertIn("string_anchors", first["record"])
                self.assertIn("outline_candidates", first["record"])
                self.assertNotIn("record_slices", first)
                self.assertLessEqual(
                    len(response.content[0].text.encode("utf-8")), DISCOVERY_RECORD_BUDGET)

                pages = []
                for number in range(1, first["pages"] + 1):
                    if number == 1:
                        page = first
                    else:
                        response, page = await call(
                            "read_artifact", task_id=task, role="discovery",
                            unit_id="L1", page=number)
                        self.assertLessEqual(
                            len(response.content[0].text.encode("utf-8")),
                            DISCOVERY_RECORD_BUDGET)
                    self.assertEqual(
                        (page["unit_id"], page["projection"], page["page"], page["pages"]),
                        ("L1", "discovery_record", number, first["pages"]))
                    self.assertEqual(
                        page["next_page"], number + 1 if number < first["pages"] else None)
                    pages.append(page)
                self.assertTrue(all("record_slices" not in page for page in pages))
                self.assertEqual(merge_discovery_pages(pages), large)
                self.assertEqual(list(merge_discovery_pages(pages)), list(large))

                expected_two = {"unit_id": "L2", "source_ref": refs[1], "record": small}
                page_two, selected_two = await call(
                    "read_artifact", task_id=task, role="discovery", page=2)
                self.assertEqual(selected_two, expected_two)
                self.assertEqual(
                    len(page_two.content[0].text.encode("utf-8")), _json_size(expected_two))
                _, by_unit = await call(
                    "read_artifact", task_id=task, role="discovery", unit_id="L2")
                self.assertEqual(by_unit, expected_two)
                _, by_first_page = await call(
                    "read_artifact", task_id=task, role="discovery", unit_id="L2", page=1)
                self.assertEqual(by_first_page, expected_two)

                out_of_range = await session.call_tool(
                    "read_artifact",
                    {"task_id": task, "role": "discovery", "unit_id": "L2", "page": 2})
                self.assertTrue(out_of_range.is_error)
                self.assertIn("Use page in 1..1", out_of_range.content[0].text)
                out_of_range = await session.call_tool(
                    "read_artifact",
                    {"task_id": task, "role": "discovery", "unit_id": "L1",
                     "page": first["pages"] + 1})
                self.assertTrue(out_of_range.is_error)
                self.assertIn(f"Use page in 1..{first['pages']}", out_of_range.content[0].text)
                units_both = await session.call_tool(
                    "read_artifact",
                    {"task_id": task, "role": "units", "unit_id": "L1", "page": 1})
                self.assertTrue(units_both.is_error)

    async def test_unviewed_page_stays_pending(self):
        with tempfile.TemporaryDirectory() as work:
            pages_pdf(Path(work) / "wire.pdf", 3)
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return response

                task = json.loads((await call("discover", source="wire.pdf")).content[0].text)["task_id"]
                await call("view_unit", task_id=task, unit_id=["P1", "P2"])
                summary = json.loads((await call("classify_units", task_id=task, units={
                    unit: {"decision": "extract", "roles": ["wiring"], "reason": "module array"}
                    for unit in ("P1", "P2", "P3")})).content[0].text)
                self.assertEqual(summary["pending"], 1)
                self.assertIn("P3", [unit for group in summary["pending_review"].values()
                                     for unit in group["ids"]])

    async def test_large_batch_reports_actual_scale_and_records_only_returned_images(self):
        with tempfile.TemporaryDirectory() as work:
            noisy_pages_pdf(Path(work) / "wire.pdf")
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return response

                task = json.loads((await call("discover", source="wire.pdf")).content[0].text)["task_id"]
                response = await call("view_unit", task_id=task, unit_id=["P1", "P2"], scale=4)
                self.assertEqual([block.type for block in response.content],
                                 ["text", "image", "text", "image"])
                metas = [json.loads(block.text) for block in response.content if block.type == "text"]
                self.assertEqual([meta["unit_id"] for meta in metas], ["P1", "P2"])
                self.assertTrue(all(meta["scale"] < 4 for meta in metas))
                self.assertEqual(metas[0]["scale"], metas[1]["scale"])
                image_bytes = sum(len(block.data) for block in response.content if block.type == "image")
                self.assertLessEqual(image_bytes, VIEW_IMAGE_BUDGET)
                self.assertLessEqual(image_bytes, 1024 * 1024)

                views = json.loads((Path(work) / "runs" / task / "units.json").read_text())["views"]
                self.assertEqual({view["unit_id"] for view in views}, {"P1", "P2"})

                single = await call("view_unit", task_id=task, unit_id="P1", scale=.5)
                self.assertEqual([block.type for block in single.content], ["text", "image"])
                self.assertEqual(json.loads(single.content[0].text)["scale"], .5)

    async def test_large_single_and_crop_use_delivery_budget_before_recording(self):
        with tempfile.TemporaryDirectory() as work:
            noisy_pages_pdf(Path(work) / "wire.pdf")
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return response

                task = json.loads((await call("discover", source="wire.pdf")).content[0].text)["task_id"]
                single = await call("view_unit", task_id=task, unit_id="P1", scale=4)
                self.assertEqual([block.type for block in single.content], ["text", "image"])
                single_meta = json.loads(single.content[0].text)
                self.assertLess(single_meta["scale"], 4)
                self.assertEqual(single_meta["source_ref"]["unit_id"], "P1")
                self.assertLessEqual(len(single.content[1].data), VIEW_IMAGE_BUDGET)

                crop = await call("view_unit", task_id=task, unit_id="P2", bbox=[0, 0, 600, 400], scale=4)
                self.assertEqual([block.type for block in crop.content], ["text", "image"])
                crop_meta = json.loads(crop.content[0].text)
                self.assertLess(crop_meta["scale"], 4)
                self.assertEqual(crop_meta["source_ref"]["bbox"], [0, 0, 600, 400])
                self.assertLessEqual(len(crop.content[1].data), VIEW_IMAGE_BUDGET)

                views = json.loads((Path(work) / "runs" / task / "units.json").read_text())["views"]
                self.assertEqual({view["unit_id"] for view in views}, {"P1", "P2"})
                self.assertEqual({(view["unit_id"], view["full"]) for view in views},
                                 {("P1", True), ("P2", False)})

    async def test_skill_role_returns_project_skill_body(self):
        with tempfile.TemporaryDirectory() as work:
            unlabeled_pdf(Path(work) / "wire.pdf")
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()
                self.assertEqual({tool.name for tool in (await session.list_tools()).tools},
                                 {"discover", "view_unit", "classify_units", "extract", "read_artifact"})

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return response

                task = json.loads((await call("discover", source="wire.pdf")).content[0].text)["task_id"]
                response = await call("read_artifact", task_id=task, role="skill")
                self.assertEqual(len(response.content), 1)
                skill_file = Path(__file__).resolve().parents[1] / "SKILL.md"
                body = json.loads(response.content[0].text)
                self.assertEqual(sorted(body), ["content", "name"])
                self.assertEqual(body, {"name": "SKILL.md", "content": skill_file.read_text(encoding="utf-8")})

                unknown = await session.call_tool("read_artifact", {"task_id": "0" * 32, "role": "skill"})
                escape = await session.call_tool("read_artifact", {"task_id": "../SKILL.md", "role": "skill"})
                self.assertTrue(unknown.is_error)
                self.assertTrue(escape.is_error)

    async def test_glyph_sheets_are_region_scoped_and_return_png(self):
        with tempfile.TemporaryDirectory() as work:
            glyph_pdf(Path(work) / "wire.pdf")
            server = StdioServerParameters(command=sys.executable, cwd=work,
                                           args=["-B", "-m", "pv_topology.interfaces.mcp_server"])
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()

                async def call(name, **arguments):
                    response = await session.call_tool(name, arguments)
                    self.assertFalse(response.is_error, response.content[0].text)
                    return json.loads(response.content[0].text)

                task = (await call("discover", source="wire.pdf"))["task_id"]
                view = await call("view_unit", task_id=task, unit_id="P1")
                await call("classify_units", task_id=task, units={
                    "P1": {"decision": "extract", "roles": ["wiring"], "reason": "module array"}})
                initial = await call("extract", task_id=task, config={
                    **glyph_config(), "declared_totals": {"module_count": 2, "source_ref": view["source_ref"]}})
                self.assertEqual(initial["status"], "needs_correction")

                listing = await call("read_artifact", task_id=task, role="glyphs", region_id="P1-R1")
                self.assertEqual(listing["glyph_review_sheets"], ["glyph-atlas.png"])
                self.assertEqual(listing["glyph_count"], 1)
                self.assertEqual(len(listing["pages"]), 1)
                self.assertEqual(listing["pages"][0]["page"], 1)
                self.assertEqual(listing["pages"][0]["file"], "glyph-atlas.png")
                self.assertEqual(len(listing["pages"][0]["glyph_ids"]), 1)

                response = await session.call_tool("read_artifact", {
                    "task_id": task, "role": "glyphs", "region_id": "P1-R1", "page": 1})
                self.assertFalse(response.is_error, response.content[0].text)
                self.assertEqual(response.content[1].mime_type, "image/png")
                sheet = json.loads(response.content[0].text)
                self.assertEqual(sheet["glyphs"][0]["id"], listing["pages"][0]["glyph_ids"][0])
                self.assertEqual(sheet["source_page"], 1)
                self.assertEqual(sheet["bounds_pt"], [0, 0, 140, 90])

                wrong_page = await session.call_tool("read_artifact", {
                    "task_id": task, "role": "glyphs", "region_id": "P1-R1", "page": 2})
                self.assertTrue(wrong_page.is_error)
                unsafe_region = await session.call_tool("read_artifact", {
                    "task_id": task, "role": "glyphs", "region_id": "../P1-R1"})
                self.assertTrue(unsafe_region.is_error)
