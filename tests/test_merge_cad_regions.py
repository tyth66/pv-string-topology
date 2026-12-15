import unittest

from pv_topology.extract.cad.merge_regions import merge_cad_regions


class MergeRegionTests(unittest.TestCase):
    @staticmethod
    def manifest(region):
        return {
            "source": {"geometry_completeness": "complete", "label_completeness": "complete"},
            "inventory": {"type": "explicit", "modules": [
                {"module_id": f"{region}-m1", "source_entity_handle": f"{region}-h1",
                 "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]},
            ]},
            "labels": [{"string_id": "G-1", "group_id": "G", "label_text": "G-1(1)",
                        "expected_count": 1,
                        "source_ref": {"layout": "Model", "entity_handles": [f"{region}-L"]}}],
            "routes": [{"string_id": "G-1", "status": "traced", "ordered_module_ids": [f"{region}-m1"],
                        "source_entity_handles": [f"{region}-W"]}],
            "unresolved": [{
                "description": "Cable shares a label with a neighbour.",
                "string_id": "G-1", "original_string_id": "G-1",
                "candidate_string_ids": ["G-1"],
                "label_candidates": [{"string_id": "G-1"}],
                "candidate_paths": [{"source_line_handle": f"{region}-W",
                                     "label_candidates": [{"string_id": "G-1"}]}],
            }],
        }

    def test_nested_issue_ids_receive_the_region_suffix(self):
        regions = [{"region_id": region, "layout": "Model", "bounds": [0, 0, 10, 10],
                    "mode": "cad_segmented"} for region in ("C1", "C2")]
        merged = merge_cad_regions(regions, [self.manifest("C1"), self.manifest("C2")])
        self.assertEqual([label["string_id"] for label in merged["labels"]], ["G-1@C1", "G-1@C2"])
        issues = [issue for issue in merged["unresolved"] if "label_candidates" in issue]
        for issue, region in zip(issues, ("C1", "C2")):
            self.assertEqual(issue["string_id"], f"G-1@{region}")
            self.assertEqual(issue["original_string_id"], "G-1")
            self.assertEqual(issue["candidate_string_ids"], [f"G-1@{region}"])
            self.assertEqual(issue["label_candidates"][0]["string_id"], f"G-1@{region}")
            self.assertEqual(issue["candidate_paths"][0]["label_candidates"][0]["string_id"],
                             f"G-1@{region}")
            self.assertEqual(issue["region_id"], region)


if __name__ == "__main__":
    unittest.main()
