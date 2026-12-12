import unittest

from minimal_compile import compile_manifest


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


if __name__ == "__main__":
    unittest.main()
