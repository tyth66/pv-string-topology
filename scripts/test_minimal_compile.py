import unittest

from minimal_compile import compile_manifest
from topology_checks import collect_issues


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


class CompileTests(unittest.TestCase):
    def test_grid_strings_keep_order_and_edges(self):
        topology = compile_manifest(grid_manifest())
        self.assertEqual(topology["summary"], {"module_count": 4, "assigned_module_count": 4,
                                                "string_count": 2, "series_edge_count": 2,
                                                "strings_with_inverter": 2, "strings_with_mppt": 2})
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
        self.assertEqual([(row["string_id"], row["mppt"], row["terminal"])
                          for row in graph["string_connections"]],
                         [("A-01", "MPPT1", "PV1"), ("A-02", "MPPT1", "PV2")])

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


if __name__ == "__main__":
    unittest.main()
