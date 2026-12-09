import unittest
from copy import deepcopy

from merge_pdf_regions import merge_pdf_regions


class PdfRegionMergeTests(unittest.TestCase):
    def manifest(self, region, module):
        return {
            "source": {"file": "test.pdf", "sha256": "sha", "name": "test.pdf",
                       "geometry_completeness": "complete", "label_completeness": "complete",
                       "regions": [{"page": 1, "region_id": region, "bounds_pt": [0, 0, 10, 10],
                                    "offset_x_pt": 0, "page_height_pt": 10}]},
            "inventory": {"type": "explicit", "modules": [{
                "module_id": module, "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]],
            }]},
            "labels": [{"string_id": "S01", "group_id": region, "expected_count": 1,
                        "source_ref": {"page": 1, "region_id": region}}],
            "routes": [{"string_id": "S01", "status": "traced", "direction_basis": "canonical",
                        "ordered_module_ids": [module], "source_ref": {"page": 1, "region_id": region}}],
            "unresolved": [{"description": "fixture", "string_id": "S01"}],
        }

    def test_duplicate_string_ids_are_scoped_and_compile(self):
        merged = merge_pdf_regions([self.manifest("R1", "M1"), self.manifest("R2", "M2")])
        self.assertEqual([label["string_id"] for label in merged["labels"]], ["S01@R1", "S01@R2"])
        self.assertEqual([route["string_id"] for route in merged["routes"]], ["S01@R1", "S01@R2"])
        self.assertEqual([item["module_id"] for item in merged["inventory"]["modules"]], ["M1", "M2"])
        self.assertEqual([item["string_id"] for item in merged["unresolved"]], ["S01@R1", "S01@R2"])
        self.assertEqual(len(merged["source"]["regions"]), 2)

    def test_merge_preserves_all_regions_of_an_input_and_resolves_id_collisions(self):
        first, second, third = [self.manifest(region, "M1") for region in ("R1", "R2", "R1")]
        for page, manifest in enumerate((first, second, third), 1):
            region = manifest["source"]["regions"][0]
            region["page"] = page
            for item in (*manifest["labels"], *manifest["routes"], *manifest["inventory"]["modules"]):
                item["source_ref"] = {"page": page, "region_id": region["region_id"]}
            manifest["labels"][0]["string_id"] = manifest["routes"][0]["string_id"] = f"S{page}"
            manifest["unresolved"] = [{"description": "fixture", "candidate_paths": deepcopy(manifest["routes"])}]
        second["inventory"]["modules"][0]["module_id"] = "M2"
        second["routes"][0]["ordered_module_ids"] = ["M2"]
        second["unresolved"][0]["candidate_paths"][0]["ordered_module_ids"] = ["M2"]
        for key in ("labels", "routes", "unresolved"):
            first[key].extend(second[key])
        first["source"]["regions"].extend(second["source"]["regions"])
        first["inventory"]["modules"].extend(second["inventory"]["modules"])
        original = deepcopy(first)

        merged = merge_pdf_regions([first, third])
        self.assertEqual(first, original)
        regions = {region["page"]: region["region_id"] for region in merged["source"]["regions"]}
        self.assertEqual(len(set(regions.values())), 3)
        self.assertEqual(regions[2], "R2")
        for key in ("labels", "routes"):
            self.assertEqual([item["source_ref"]["region_id"] for item in merged[key]], list(regions.values()))
        for module, route, issue in zip(merged["inventory"]["modules"], merged["routes"], merged["unresolved"]):
            self.assertEqual(module["source_ref"], route["source_ref"])
            self.assertEqual(route["ordered_module_ids"], [module["module_id"]])
            self.assertEqual(issue["candidate_paths"], [route])
