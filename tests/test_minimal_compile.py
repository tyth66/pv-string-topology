import unittest

from pv_topology.topology.corrections import apply_geometry, correct_rows, update_changes
from pv_topology.topology.merge import merge_manifests
from pv_topology.topology.compile import _POLARITY_HINTS, compile_manifest
from pv_topology.extract.access.region import apply_region_access
from pv_topology.topology.checks import collect_issues


def unlabeled_route_manifest():
    return {
        "source": {"region_id": "wiring-1", "coordinate_frame": "drawing_xy"},
        "inventory": {"type": "explicit", "modules": [
            {"module_id": "M1", "bbox": [0, 0, 1, 1]},
            {"module_id": "M2", "bbox": [2, 0, 3, 1]}]},
        "routes": [{"string_id": "W1", "route_id": "R-1", "status": "traced",
                    "ordered_module_ids": ["M1", "M2"],
                    "source_ref": {"region_id": "wiring-1", "page": 1,
                                   "coordinate_frame": "drawing_xy"}}],
        "labels": [],
        "unresolved": [{"type": "missing_label", "reason": "missing_label",
                        "route_id": "R-1", "string_id": "W1"}],
    }


def grid_manifest(route_status="traced"):
    return {
        "source": {"name": "demo.png", "coordinate_frame": "image_px",
                   "inverter_groups": [{"group_id": "A", "inverter_id": "INV-A"}]},
        "inventory": {"type": "grid", "row_bounds": [[10, 40]],
                      "column_bounds": [[10, 40], [50, 80], [90, 120], [130, 160]],
                      "occupied_runs": [[1, 1, 4]]},
        "labels": [
            {"string_id": "A-01", "group_id": "A", "expected_count": 2, "label_text": "A-01(2)",
             "electrical_assignment": {"mppt": "MPPT1", "terminal": "PV1"}},
            {"string_id": "A-02", "group_id": "A", "expected_count": 2, "label_text": "A-02(2)",
             "electrical_assignment": {"mppt": "MPPT1", "terminal": "PV2"}},
        ],
        "routes": [
            {"string_id": "A-01", "status": route_status, "row_runs": [[1, 1, 2]]},
            {"string_id": "A-02", "status": "traced", "row_runs": [[1, 3, 4]]},
        ],
        "unresolved": [],
    }


def gap_manifest():
    return {
        "source": {"name": "gap.png", "coordinate_frame": "image_px",
                   "inverter_groups": [{"group_id": "A", "inverter_id": "INV-A"}]},
        "inventory": {"type": "grid", "row_bounds": [[10, 40]],
                      "column_bounds": [[10, 40], [50, 80], [90, 120], [130, 160]],
                      "occupied_runs": [[1, 1, 2], [1, 4, 4]]},
        "labels": [{"string_id": "A-01", "group_id": "A", "expected_count": 3, "label_text": "A-01(3)"}],
        "routes": [{"string_id": "A-01", "route_id": "R-07", "status": "traced", "row_runs": [[1, 1, 4]],
                    "direction_basis": "canonical"}],
        "unresolved": [],
    }


def duplicate_manifest():
    manifest = gap_manifest()
    manifest["labels"].append({"string_id": "B-01", "group_id": "A", "expected_count": 1, "label_text": "B-01"})
    manifest["routes"].append({"string_id": "B-01", "status": "traced", "row_runs": [[1, 1, 1]]})
    return manifest


def issues_manifest():
    return {
        "source": {"name": "c.png",
                   "inverter_groups": [{"group_id": "A", "inverter_id": "INV-A", "source_refs": [{"page": 2}]},
                                       {"group_id": "D", "inverter_id": "INV-D"}]},
        "inventory": {"type": "explicit", "modules": [{"module_id": mid, "bbox": [i, 0, i + 1, 1]}
                                                       for i, mid in enumerate(["M0", "M1", "M2", "M3", "M4", "M5", "M6"])]},
        "labels": [{"string_id": "A-01", "group_id": "A", "expected_count": 3, "label_text": "A-01(3)",
                    "electrical_assignment": {"mppt": "MPPT1", "terminal": "PV1"}},
                   {"string_id": "A-02", "group_id": "A", "expected_count": 2, "label_text": "A-02(2)",
                    "electrical_assignment": {"mppt": "MPPT2", "terminal": "PV1"}},
                   {"string_id": "12NB1-01", "group_id": "12NB1", "label_text": "12NB1-01"},
                   {"string_id": "D-01", "group_id": "D", "label_text": "D-01"},
                   {"string_id": "C-01", "group_id": "C", "label_text": "C-01"}],
        "routes": [{"string_id": "A-01", "route_id": "R-01", "status": "traced", "ordered_module_ids": ["M1", "M2"],
                    "source_ref": {"page": 7, "region_id": "P7-R1"}},
                   {"string_id": "A-02", "status": "traced", "ordered_module_ids": ["M3", "M4"],
                    "source_ref": {"page": 7, "region_id": "P7-R1"}},
                   {"string_id": "12NB1-01", "status": "membership_only", "member_ids": ["M5"],
                    "source_ref": {"page": 7, "region_id": "P7-R2"}},
                   {"string_id": "D-01", "status": "traced", "ordered_module_ids": ["M6"]},
                   {"source_ref": {"page": 8, "region_id": "P8-R1"}}],
        "unresolved": [{"description": "Unit P9 extraction failed.", "reason": "unit_failed", "unit_id": "P9",
                        "source_ref": {"page": 9}}],
    }


def access_correction_manifest():
    return {
        "source": {"name": "book.pdf", "coordinate_frame": "pdf_display_pt"},
        "inventory": {"type": "explicit", "modules": [
            {"module_id": "M1", "bbox": [0, 0, 1, 1]},
            {"module_id": "M2", "bbox": [2, 0, 3, 1]},
            {"module_id": "M3", "bbox": [4, 0, 5, 1]}]},
        "labels": [
            {"string_id": "G1-01", "group_id": "G1", "expected_count": 2,
             "label_text": "G1-01(2)", "source_ref": {"page": 1, "region_id": "W1"}},
            {"string_id": "G1-02", "group_id": "G1", "expected_count": 1,
             "label_text": "G1-02(1)", "source_ref": {"page": 1, "region_id": "W1"}}],
        "routes": [
            {"string_id": "G1-01", "route_id": "R-01", "status": "traced",
             "ordered_module_ids": ["M1", "M2"], "source_ref": {"page": 1, "region_id": "W1"}},
            {"string_id": "G1-02", "route_id": "R-02", "status": "traced",
             "ordered_module_ids": ["M3"], "source_ref": {"page": 1, "region_id": "W1"}}],
        "unresolved": [],
    }


def access_correction_table():
    row_ref = {"source_id": "main", "unit_id": "P2", "page": 2,
               "coordinate_frame": "pdf_display_pt", "bbox": [0, 0, 80, 20]}
    return {
        "kind": "page", "page": 2, "source_id": "main", "region_id": "T-R1",
        "source_ref": row_ref, "inverters": [], "mppt_inventory": [], "unresolved": [],
        "rows": [
            {"row_id": "T-R1-G1-G2-01", "string_id": "G2-01", "group_id": "G1",
             "inverter_id": "G1", "mppt": "MPPT1", "terminal": "PV02", "count": 2,
             "seq": 5, "location": "Roof A", "source_id": "main", "region_id": "T-R1",
             "source_ref": row_ref, "mppt_source_ref": row_ref,
             "terminal_source_ref": row_ref, "count_source_ref": row_ref},
            {"row_id": "T-R1-G1-G1-02", "string_id": "G1-02", "group_id": "G1",
             "inverter_id": "G1", "mppt": "MPPT2", "terminal": "PV03", "count": 1,
             "seq": 6, "location": "Roof A", "source_id": "main", "region_id": "T-R1",
             "source_ref": row_ref, "mppt_source_ref": row_ref,
             "terminal_source_ref": row_ref, "count_source_ref": row_ref},
            {"row_id": "T-R1-G1-reserved-MPPT3-PV04", "string_id": None, "group_id": "G1",
             "inverter_id": "G1", "mppt": "MPPT3", "terminal": "PV04", "count": 0,
             "reserved": True, "seq": 7, "location": "Roof A", "source_id": "main",
             "region_id": "T-R1", "source_ref": row_ref},
        ],
    }


class CompileTests(unittest.TestCase):
    def test_grid_strings_keep_order_and_edges(self):
        topology = compile_manifest(grid_manifest())
        self.assertEqual(topology["summary"], {"module_count": 4, "assigned_module_count": 4,
                                                "string_count": 2, "series_edge_count": 2,
                                                "strings_with_inverter": 2, "strings_with_mppt": 2,
                                                "polarity": {"verified": 0, "inferred": 0, "unknown": 2},
                                                "polarity_review": {"missing": 2, "scope": [],
                                                                    "hint": _POLARITY_HINTS["other"]}})
        strings = {row["string_id"]: row for row in topology["strings"]}
        self.assertEqual(strings["A-01"]["ordered_module_ids"], ["R01C01", "R01C02"])
        self.assertEqual(strings["A-02"]["ordered_module_ids"], ["R01C03", "R01C04"])
        self.assertEqual(strings["A-01"]["edges"], [["R01C01", "R01C02"]])
        self.assertEqual(topology["modules"]["R01C01"]["series_index"], 1)
        self.assertEqual(topology["modules"]["R01C02"]["string_id"], "A-01")

    def test_electrical_layer_uses_group_and_assignment(self):
        topology = compile_manifest(grid_manifest())
        graph = topology["electrical_topology"]
        self.assertEqual(graph["inverters"], [{"inverter_id": "INV-A"}])
        self.assertEqual(graph["mppts"], [{"inverter_id": "INV-A", "mppt": "MPPT1"}])
        self.assertEqual(graph["mppts_scope"], "mppts_referenced_by_string_connections")
        self.assertEqual([(row["string_id"], row["mppt"], row["terminal"])
                          for row in graph["string_connections"]],
                         [("A-01", "MPPT1", "PV1"), ("A-02", "MPPT1", "PV2")])

    def test_mppt_inventory_scope_keeps_unconnected_mppts_without_adding_connections(self):
        manifest = grid_manifest()
        manifest["source"]["mppt_inventory"] = [
            {"inverter_id": "INV-A", "mppt": "MPPT1"},
            {"inverter_id": "INV-A", "mppt": "MPPT2"},
        ]
        topology = compile_manifest(manifest)
        self.assertEqual(topology["source"]["mppt_inventory_scope"],
                         "all_access_table_mppts_including_unconnected")
        self.assertEqual(len(topology["source"]["mppt_inventory"]), 2)
        graph = topology["electrical_topology"]
        self.assertEqual(graph["mppts_scope"], "mppts_referenced_by_string_connections")
        self.assertEqual(graph["mppts"], [{"inverter_id": "INV-A", "mppt": "MPPT1"}])
        self.assertEqual(len(graph["string_connections"]), 2)
        self.assertEqual(sum(len(item["edges"]) for item in topology["strings"]), 2)

    def test_membership_only_has_no_series_edges(self):
        manifest = grid_manifest()
        manifest["routes"] = [{"string_id": "A-01", "status": "membership_only",
                                "member_ids": ["R01C01", "R01C02"]}]
        topology = compile_manifest(manifest)
        string = next(row for row in topology["strings"] if row["string_id"] == "A-01")
        self.assertIsNone(string["ordered_module_ids"])
        self.assertEqual(string["edges"], [])
        self.assertEqual(string["member_ids"], ["R01C01", "R01C02"])
        self.assertIsNone(topology["modules"]["R01C01"]["series_index"])

    def test_repeated_member_is_not_a_second_component_or_a_loop(self):
        manifest = grid_manifest()
        manifest["routes"][0]["ordered_module_ids"] = ["R01C01", "R01C02", "R01C01"]
        topology = compile_manifest(manifest)
        string = topology["strings"][0]
        self.assertEqual(string["module_count"], 2)
        self.assertIsNone(string["ordered_module_ids"])
        self.assertEqual(string["edges"], [])
        self.assertIn("duplicate_member_in_route", {item["type"] for item in collect_issues(topology, manifest)})

    def test_path_gap_keeps_break_without_crossing_edge(self):
        topology = compile_manifest(gap_manifest())
        string = topology["strings"][0]
        self.assertEqual(string["ordered_module_ids"], ["R01C01", "R01C02", "R01C04"])
        self.assertEqual(string["missing_module_ids"], ["R01C03"])
        self.assertEqual(string["edges"], [["R01C01", "R01C02"]])
        self.assertEqual(string["route_id"], "R-07")
        self.assertEqual(string["direction_basis"], "canonical")
        self.assertEqual(topology["modules"]["R01C04"]["series_index"], 3)
        gap = next(item for item in topology["unresolved"] if item["type"] == "path_gap")
        self.assertEqual(gap["module_ids"], ["R01C03"])
        self.assertEqual(gap["route_id"], "R-07")

    def test_duplicate_ownership_isolated_from_members_and_edges(self):
        topology = compile_manifest(duplicate_manifest())
        strings = {row["string_id"]: row for row in topology["strings"]}
        self.assertIsNone(topology["modules"]["R01C01"]["string_id"])
        self.assertEqual(strings["A-01"]["member_ids"], ["R01C02", "R01C04"])
        self.assertEqual(strings["A-01"]["ordered_module_ids"], ["R01C02", "R01C04"])
        self.assertEqual(strings["A-01"]["conflict_module_ids"], ["R01C01"])
        self.assertEqual(strings["A-01"]["edges"], [])
        self.assertEqual(strings["B-01"]["member_ids"], [])
        conflict = next(item for item in topology["unresolved"]
                        if item["type"] == "duplicate_module_ownership")
        self.assertEqual(conflict["module_ids"], ["R01C01"])
        self.assertEqual(conflict["string_ids"], ["A-01", "B-01"])
        self.assertEqual(topology["summary"]["assigned_module_count"], 2)

    def test_electrical_status_fields_are_independent(self):
        manifest = {
            "source": {"name": "x.png", "inverter_groups": [{"group_id": "A", "inverter_id": "INV-MAP"}]},
            "inventory": {"type": "explicit", "modules": [{"module_id": "M1", "bbox": [0, 0, 1, 1]},
                                                           {"module_id": "M2", "bbox": [2, 0, 3, 1]}]},
            "labels": [{"string_id": "A-01", "group_id": "A", "expected_count": 2,
                        "inverter_id": "INV-A", "inverter_status": "confirmed", "inverter_basis": "access_table",
                        "mppt": "MPPT1", "mppt_status": "confirmed", "mppt_basis": "access_table",
                        "terminal_status": "unresolved"}],
            "routes": [{"string_id": "A-01", "status": "traced", "ordered_module_ids": ["M1", "M2"]}],
            "unresolved": [],
        }
        row = compile_manifest(manifest)["electrical_topology"]["string_connections"][0]
        self.assertEqual(row["inverter_id"], "INV-A")
        self.assertEqual((row["inverter_status"], row["inverter_basis"]), ("confirmed", "access_table"))
        self.assertEqual((row["mppt"], row["mppt_status"], row["mppt_basis"]), ("MPPT1", "confirmed", "access_table"))
        self.assertIsNone(row["terminal"])
        self.assertEqual(row["terminal_status"], "unresolved")

    def test_inverter_basis_from_prefix_then_access_table(self):
        cases = [([{"group_id": "12NB1", "inverter_id": "INV-A"}], ("INV-A", "inferred", "group_inverter_map")),
                 ([{"group_id": "12NB1", "inverter_id": "INV-B", "source_refs": [{"page": 2}]}],
                  ("INV-B", "confirmed", "access_table_map"))]
        for groups, expected in cases:
            manifest = {"source": {"name": "x.png", "inverter_groups": groups},
                        "inventory": {"type": "explicit", "modules": [{"module_id": "M1", "bbox": [0, 0, 1, 1]},
                                                                       {"module_id": "M2", "bbox": [2, 0, 3, 1]}]},
                        "labels": [{"string_id": "12NB1-01", "group_id": "12NB1", "expected_count": 2}],
                        "routes": [{"string_id": "12NB1-01", "status": "traced",
                                    "ordered_module_ids": ["M1", "M2"]}],
                        "unresolved": []}
            row = compile_manifest(manifest)["electrical_topology"]["string_connections"][0]
            self.assertEqual((row["inverter_id"], row["inverter_status"], row["inverter_basis"]), expected)
            self.assertEqual((row["mppt_status"], row["terminal_status"]), ("unresolved", "unresolved"))

    def test_route_id_and_source_refs_preserved(self):
        manifest = {
            "source": {"name": "x.png", "inverter_groups": [{"group_id": "A", "inverter_id": "INV-A",
                                                             "source_refs": [{"page": 4}]}]},
            "inventory": {"type": "explicit", "modules": [{"module_id": "M1", "bbox": [0, 0, 1, 1]},
                                                           {"module_id": "M2", "bbox": [2, 0, 3, 1]}]},
            "labels": [{"string_id": "A-01", "group_id": "A", "expected_count": 2, "label_text": "A-01(2)",
                        "source_ref": {"page": 4, "region_id": "P4-R1", "bbox": [5, 5, 9, 9]},
                        "electrical_assignment": {"mppt": "MPPT1", "terminal": "PV1", "status": "confirmed"}}],
            "routes": [{"string_id": "A-01", "route_id": "R-11", "status": "traced",
                        "ordered_module_ids": ["M1", "M2"], "direction_basis": "canonical",
                        "source_ref": {"page": 4, "region_id": "P4-R1", "seqnos": [7]}}],
            "unresolved": [],
        }
        topology = compile_manifest(manifest)
        string = topology["strings"][0]
        self.assertEqual(string["route_id"], "R-11")
        self.assertEqual(string["direction_basis"], "canonical")
        self.assertEqual(len(string["source_refs"]), 2)
        self.assertEqual(topology["electrical_topology"]["string_connections"][0]["route_id"], "R-11")
        self.assertEqual(collect_issues(topology, manifest), [])


class ChecksTests(unittest.TestCase):
    def test_collect_issues_reports_locating_checks(self):
        manifest = issues_manifest()
        topology = compile_manifest(manifest)
        issues = collect_issues(topology, manifest)
        self.assertEqual({issue["type"] for issue in issues},
                         {"unit_failed", "missing_label", "missing_route", "count_mismatch", "membership_only",
                          "unassigned_module", "terminal_conflict", "inferred_inverter", "missing_inverter",
                          "missing_mppt", "missing_terminal"})
        self.assertEqual([issue["module_ids"] for issue in issues if issue["type"] == "unassigned_module"],
                         [["M0"]])
        count = next(issue for issue in issues if issue["type"] == "count_mismatch")
        self.assertEqual((count["string_id"], count["declared_module_count"], count["module_count"]), ("A-01", 3, 2))
        terminal = next(issue for issue in issues if issue["type"] == "terminal_conflict")
        self.assertEqual((terminal["terminal"], terminal["string_ids"]), ("PV1", ["A-01", "A-02"]))
        label = next(issue for issue in issues if issue["type"] == "missing_label")
        self.assertEqual(label["region_id"], "P8-R1")
        unit = next(issue for issue in issues if issue["type"] == "unit_failed")
        self.assertEqual(unit["unit_id"], "P9")

    def test_missing_label_keeps_reported_candidate(self):
        manifest = {
            "source": {"name": "x.png"},
            "inventory": {"type": "explicit", "modules": [{"module_id": "M1", "bbox": [0, 0, 1, 1]}]},
            "labels": [],
            "routes": [{"string_id": "P7-wire1", "source_ref": {"page": 7, "region_id": "P7-R1"}},
                       {"source_ref": {"page": 8, "region_id": "P8-R1"}}],
            "unresolved": [{"type": "missing_label", "route_id": "P7-wire1", "description": "Already reported.",
                            "region_id": "P7-R1", "source_ref": {"page": 7, "region_id": "P7-R1"}}],
        }
        issues = collect_issues(compile_manifest(manifest), manifest)
        labels = [issue for issue in issues if issue["type"] == "missing_label"]
        self.assertEqual([issue["route_id"] for issue in labels], ["P7-wire1", None])
        self.assertEqual(labels[1]["region_id"], "P8-R1")

    def test_terminal_conflict_ignores_unconfirmed_inverter(self):
        def manifest(groups):
            return {
                "source": {"name": "x.png", "inverter_groups": groups},
                "inventory": {"type": "explicit", "modules": [{"module_id": "M1", "bbox": [0, 0, 1, 1]},
                                                               {"module_id": "M2", "bbox": [2, 0, 3, 1]}]},
                "labels": [{"string_id": "A-01", "group_id": "A", "expected_count": 1, "label_text": "A-01",
                            "electrical_assignment": {"terminal": "PV1"}},
                           {"string_id": "A-02", "group_id": "A", "expected_count": 1, "label_text": "A-02",
                            "electrical_assignment": {"terminal": "PV1"}}],
                "routes": [{"string_id": "A-01", "status": "traced", "ordered_module_ids": ["M1"]},
                           {"string_id": "A-02", "status": "traced", "ordered_module_ids": ["M2"]}],
                "unresolved": [],
            }
        prefix = manifest([{"group_id": "A", "inverter_id": "INV-A"}])
        self.assertNotIn("terminal_conflict",
                         {issue["type"] for issue in collect_issues(compile_manifest(prefix), prefix)})
        published = manifest([{"group_id": "A", "inverter_id": "INV-A", "source_refs": [{"page": 2}]}])
        topology = compile_manifest(published)
        self.assertIn("terminal_conflict", {issue["type"] for issue in collect_issues(topology, published)})
        for connection in topology["electrical_topology"]["string_connections"]:
            self.assertIsNone(connection["terminal"])
            self.assertEqual(connection["terminal_candidate"], "PV1")
            self.assertEqual(connection["terminal_status"], "unresolved")

    def test_string_polarity_states_are_distinct_from_inverter_ports(self):
        def manifest(direction_basis):
            return {
                "source": {"name": "x.png", "inverter_groups": [{"group_id": "A", "inverter_id": "INV-A"}]},
                "inventory": {"type": "explicit", "modules": [{"module_id": "M1", "bbox": [0, 0, 1, 1]},
                                                               {"module_id": "M2", "bbox": [2, 0, 3, 1]}]},
                "labels": [{"string_id": "A-01", "group_id": "A", "expected_count": 2, "label_text": "A-01(2)"}],
                "routes": [{"string_id": "A-01", "route_id": "R-02", "status": "traced",
                            "ordered_module_ids": ["M1", "M2"], "direction_basis": direction_basis,
                            "source_ref": {"region_id": "P7-R1"}}],
                "unresolved": [],
            }
        cases = [("verified_polarity", set(), {"verified": 1, "inferred": 0, "unknown": 0}),
                 ("inferred_polarity", {"inferred_polarity"}, {"verified": 0, "inferred": 1, "unknown": 0}),
                 ("canonical", set(), {"verified": 0, "inferred": 0, "unknown": 1}),
                 (None, set(), {"verified": 0, "inferred": 0, "unknown": 1})]
        for direction_basis, expected, rollup in cases:
            with self.subTest(direction_basis=direction_basis):
                topology = compile_manifest(manifest(direction_basis))
                self.assertEqual(topology["summary"]["polarity"], rollup)
                issues = collect_issues(topology, manifest(direction_basis))
                self.assertEqual({issue["type"] for issue in issues} & {"inferred_polarity", "unverified_polarity"},
                                 expected)
        inferred = next(issue for issue in collect_issues(compile_manifest(manifest("inferred_polarity")),
                                                          manifest("inferred_polarity"))
                        if issue["type"] == "inferred_polarity")
        self.assertEqual((inferred["string_id"], inferred["route_id"], inferred["region_id"],
                          inferred["direction_basis"]), ("A-01", "R-02", "P7-R1", "inferred_polarity"))
        verified = {issue["type"] for issue in collect_issues(compile_manifest(manifest("verified_polarity")),
                                                              manifest("verified_polarity"))}
        self.assertIn("missing_terminal", verified)
        self.assertNotIn("inferred_polarity", verified)
        self.assertIsNone(compile_manifest(manifest("inferred_polarity"))["summary"]["polarity_review"])
        review = compile_manifest(manifest("canonical"))["summary"]["polarity_review"]
        self.assertEqual((review["missing"], review["scope"]), (1, ["P7-R1"]))

    def test_unknown_cad_polarity_points_back_to_terminal_blocks(self):
        def manifest(coordinate_frame, direction_basis="canonical"):
            return {
                "source": {"name": "book.dxf", "coordinate_frame": coordinate_frame,
                           "inverter_groups": [{"group_id": "A", "inverter_id": "INV-A"}]},
                "inventory": {"type": "explicit", "modules": [{"module_id": "M1", "bbox": [0, 0, 1, 1]},
                                                               {"module_id": "M2", "bbox": [2, 0, 3, 1]}]},
                "labels": [{"string_id": "A-01", "group_id": "A", "expected_count": 2}],
                "routes": [{"string_id": "A-01", "route_id": "R-02", "status": "traced",
                            "ordered_module_ids": ["M1", "M2"], "direction_basis": direction_basis,
                            "source_line_handle": "P", "source_ref": {"region_id": "arrays"}}],
                "unresolved": [],
            }
        review = compile_manifest(manifest("drawing_xy"))["summary"]["polarity_review"]
        self.assertEqual((review["missing"], review["scope"]), (1, ["arrays"]))
        self.assertIn("terminal_blocks", review["hint"])
        self.assertIsNone(compile_manifest(manifest("drawing_xy", "verified_polarity"))
                          ["summary"]["polarity_review"])

    def test_inferred_label_keeps_path_ownership_apart_from_confirmed_table_fields(self):
        from pv_topology.interfaces.mcp_server import _filter_topology
        change = {"type": "label", "region_id": "wiring-1", "route_id": "R-1",
                  "string_id": "2NB03-15", "bbox": [1, 1, 2, 2], "status": "inferred",
                  "basis": "Only unmatched array string in the same-sheet table"}
        manifests = [unlabeled_route_manifest()]
        self.assertEqual(apply_geometry(manifests, update_changes([], [change], [])), [])
        manifest, _ = merge_manifests(manifests)
        table = {"kind": "page", "page": 1, "source_id": "main", "region_id": "T-R1",
                 "source_ref": {"source_id": "main", "unit_id": "T", "page": 1,
                                "coordinate_frame": "pdf_display_pt", "bbox": [0, 0, 100, 100]},
                 "inverters": [], "mppt_inventory": [], "unresolved": [],
                 "rows": [{"row_id": "T-R1-2NB03-2NB03-15", "string_id": "2NB03-15",
                           "group_id": "2NB03", "inverter_id": "2NB03", "mppt": "MPPT2",
                           "terminal": "PV05", "count": 2, "source_id": "main",
                           "region_id": "T-R1",
                           "source_ref": {"source_id": "main", "unit_id": "T", "page": 1,
                                          "coordinate_frame": "pdf_display_pt",
                                          "bbox": [0, 0, 100, 50]}}]}
        apply_region_access(manifest, [table])
        topology = compile_manifest(manifest)
        label, = topology["labels"]
        self.assertEqual((label["status"], label["evidence"]), ("inferred", change["basis"]))
        string, = topology["strings"]
        self.assertEqual((string["string_id"], string["label_status"], string["label_evidence"]),
                         ("2NB03-15", "inferred", change["basis"]))
        connection, = topology["electrical_topology"]["string_connections"]
        self.assertEqual((connection["inverter_status"], connection["mppt_status"],
                          connection["terminal_status"]), ("confirmed", "confirmed", "confirmed"))
        self.assertEqual((connection["label_status"], connection["label_evidence"]),
                         ("inferred", change["basis"]))
        single = _filter_topology(topology, "2NB03-15")
        self.assertEqual((single["labels"][0]["status"], single["labels"][0]["evidence"]),
                         ("inferred", change["basis"]))
        self.assertEqual(single["strings"][0]["label_status"], "inferred")
        self.assertEqual(single["electrical_topology"]["string_connections"][0]["label_status"], "inferred")
        self.assertNotIn("missing_label", {item["type"] for item in topology["unresolved"]})

    def test_label_status_requires_basis_and_keeps_legacy_calls(self):
        base = {"type": "label", "region_id": "wiring-1", "route_id": "R-1",
                "string_id": "2NB03-15", "bbox": [1, 1, 2, 2]}
        with self.assertRaisesRegex(ValueError, "basis"):
            update_changes([], [{**base, "status": "inferred"}], [])
        with self.assertRaisesRegex(ValueError, "basis"):
            update_changes([], [{**base, "status": "inferred", "basis": " "}], [])
        with self.assertRaisesRegex(ValueError, "status"):
            update_changes([], [{**base, "status": "confirmed", "basis": "table row"}], [])
        manifests = [unlabeled_route_manifest()]
        apply_geometry(manifests, update_changes([], [{**base, "basis": "Copied printed label"}], []))
        label, = manifests[0]["labels"]
        self.assertEqual(label["evidence"], "Copied printed label")
        self.assertNotIn("status", label)
        self.assertIsNone(compile_manifest(manifests[0])["labels"][0]["status"])
        kept = unlabeled_route_manifest()
        apply_geometry([kept], update_changes([], [{**base, "status": "inferred", "basis": "table row"}], []))
        apply_geometry([kept], update_changes([], [{**base, "count": 2}], []))
        self.assertEqual(kept["labels"][0]["status"], "inferred")
        self.assertEqual(kept["labels"][0]["evidence"], "table row")

    def test_access_row_correction_keeps_raw_cells_and_normal_rows(self):
        change = {"type": "access_row", "region_id": "T-R1", "row_id": "T-R1-G1-G2-01",
                  "string_id": "G1-01", "basis": "Matched the printed row to the roof label"}
        with self.assertRaisesRegex(ValueError, "basis"):
            update_changes([], [{key: value for key, value in change.items() if key != "basis"}
                                | {"status": "inferred"}], [])
        with self.assertRaisesRegex(ValueError, "basis"):
            update_changes([], [{**change, "status": "inferred", "basis": "  "}], [])
        with self.assertRaisesRegex(ValueError, "status"):
            update_changes([], [{**change, "status": "guessed"}], [])

        table = access_correction_table()
        raw = table["rows"][0]
        original_ref = dict(raw["source_ref"])
        self.assertEqual(correct_rows([table], update_changes([], [change], [])), [])
        self.assertEqual(raw["original"], {
            "string_id": "G2-01", "group_id": "G1", "inverter_id": "G1", "mppt": "MPPT1",
            "terminal": "PV02", "count": 2, "seq": 5, "location": "Roof A"})
        self.assertEqual((raw["corrected"], raw["correction_status"]),
                         ({"string_id": "G1-01"}, "confirmed"))
        self.assertEqual(raw["basis"], change["basis"])
        self.assertEqual(raw["source_ref"], original_ref)
        self.assertFalse(any(key.endswith("_ref") for key in raw["original"]))
        for untouched in table["rows"][1:]:
            self.assertFalse({"original", "corrected", "basis", "correction_status"} & set(untouched))
        self.assertEqual((table["rows"][2].get("reserved"), table["rows"][2].get("blank"),
                          table["rows"][2]["string_id"]), (True, None, None))

        noop = access_correction_table()
        correct_rows([noop], [change | {"string_id": "G2-01"}])
        self.assertFalse({"original", "corrected", "basis", "correction_status"} & set(noop["rows"][0]))

    def test_inferred_string_id_correction_propagates_once_to_connections(self):
        source = {"source_id": "main", "unit_id": "P2", "page": 2,
                  "coordinate_frame": "pdf_display_pt", "bbox": [1, 1, 30, 15]}
        change = {"type": "access_row", "region_id": "T-R1", "row_id": "T-R1-G1-G2-01",
                  "string_id": "G1-01", "status": "inferred",
                  "basis": "Cross-sheet label match", "source_ref": source}
        table = access_correction_table()
        manifest = access_correction_manifest()
        self.assertEqual(correct_rows([table], update_changes([], [change], [])), [])
        apply_region_access(manifest, [table])
        topology = compile_manifest(manifest)
        connections = {item["string_id"]: item
                       for item in topology["electrical_topology"]["string_connections"]}
        corrected = connections["G1-01"]
        self.assertEqual((corrected["inverter_id"], corrected["mppt"], corrected["terminal"]),
                         ("G1", "MPPT1", "PV02"))
        self.assertEqual((corrected["inverter_status"], corrected["mppt_status"],
                          corrected["terminal_status"]), ("inferred", "inferred", "inferred"))
        self.assertEqual({corrected["inverter_basis"], corrected["mppt_basis"],
                          corrected["terminal_basis"]}, {"access_row_inferred"})
        self.assertEqual(corrected["access_row_correction_ids"], ["T-R1-G1-G2-01"])
        normal = connections["G1-02"]
        self.assertEqual((normal["inverter_status"], normal["mppt_status"],
                          normal["terminal_status"]), ("confirmed", "confirmed", "confirmed"))
        self.assertNotIn("access_row_correction_ids", normal)

        correction, = topology["access_row_corrections"]
        self.assertEqual(correction["row_id"], "T-R1-G1-G2-01")
        self.assertEqual(correction["original"]["string_id"], "G2-01")
        self.assertEqual(correction["corrected"], {"string_id": "G1-01"})
        self.assertEqual((correction["correction_status"], correction["basis"]),
                         ("inferred", change["basis"]))
        self.assertEqual(correction["correction_source_ref"], source)
        self.assertEqual(correction["source_ref"], table["source_ref"])
        self.assertEqual([pending["type"] for pending in collect_issues(topology, manifest)
                          if pending.get("string_id") == "G1-01"],
                         ["inferred_inverter", "inferred_mppt", "inferred_terminal"])
        self.assertEqual(len(manifest["access_rows"]), 3)
        self.assertEqual([(row.get("blank"), row.get("reserved")) for row in manifest["access_rows"]],
                         [(None, None), (None, None), (None, True)])

    def test_inferred_single_cell_correction_only_marks_that_field(self):
        change = {"type": "access_row", "region_id": "T-R1", "row_id": "T-R1-G1-G1-02",
                  "mppt": "MPPT4", "status": "inferred", "basis": "Only candidate in this MPPT row"}
        table = access_correction_table()
        manifest = access_correction_manifest()
        correct_rows([table], update_changes([], [change], []))
        apply_region_access(manifest, [table])
        connection = next(item for item in compile_manifest(manifest)["electrical_topology"]
                          ["string_connections"] if item["string_id"] == "G1-02")
        self.assertEqual((connection["mppt"], connection["mppt_status"], connection["mppt_basis"]),
                         ("MPPT4", "inferred", "access_row_inferred"))
        self.assertEqual((connection["inverter_status"], connection["terminal_status"]),
                         ("confirmed", "confirmed"))

        legacy = access_correction_table()
        legacy_manifest = access_correction_manifest()
        correct_rows([legacy], update_changes([], [{**change, "status": None}], []))
        apply_region_access(legacy_manifest, [legacy])
        legacy_connection = next(item for item in compile_manifest(legacy_manifest)["electrical_topology"]
                                 ["string_connections"] if item["string_id"] == "G1-02")
        self.assertEqual((legacy_connection["mppt"], legacy_connection["mppt_status"],
                          legacy_connection["mppt_basis"]), ("MPPT4", "confirmed", "access_table"))


if __name__ == "__main__":
    unittest.main()
