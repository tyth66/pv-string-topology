import unittest

from merge_topology import merge_manifests


def section(name, page, offset=0, **source):
    reference = {"source_id": "main", "page": page, "region_id": name}
    modules = [{"module_id": f"{name}-{index}", "bbox": [offset + index, 0, offset + index + 1, 1],
                "source_ref": {**reference, "seqnos": [index]}} for index in (1, 2)]
    return {"source": {**reference, **source}, "inventory": {"modules": modules, "type": "explicit"},
            "labels": [{"string_id": "A", "label_text": "A", "source_ref": reference, "route_id": name}],
            "routes": [{"string_id": "A", "route_id": name, "ordered_module_ids": [item["module_id"] for item in modules],
                        "source_ref": reference}], "unresolved": []}


class StationMergerTests(unittest.TestCase):
    def test_similar_geometry_and_label_are_not_physical_proof(self):
        merged, summary = merge_manifests([section("left", 1), section("right", 2)])
        self.assertEqual(len(merged["inventory"]["modules"]), 4)
        self.assertEqual({entry["string_id"] for entry in merged["labels"]}, {"A@left", "A@right"})
        self.assertEqual(summary["continuations"], 0)
        self.assertEqual(merged["unresolved"][0]["type"], "repeated_string")

    def test_transform_deduplicates_physical_coverage_and_keeps_both_refs(self):
        left = section("left", 1, physical_id="roof")
        right = section("right", 2, 4, physical_id="roof", transform=[1, 0, 0, 1, -4, 0])
        merged, summary = merge_manifests([left, right])
        self.assertEqual(summary["duplicate_routes"], 1)
        self.assertEqual(len(merged["inventory"]["modules"]), 2)
        self.assertEqual([ref["page"] for ref in merged["routes"][0]["source_refs"]], [1, 2])
        self.assertEqual(len(right["inventory"]["modules"]), 2)

    def test_verified_opposite_polarities_are_reported(self):
        first, second = (section(name, index, visual_hash="copy") for index, name in enumerate(("A", "B"), 1))
        first["routes"][0]["direction_basis"] = second["routes"][0]["direction_basis"] = "verified_polarity"
        second["routes"][0]["ordered_module_ids"].reverse()
        merged, _ = merge_manifests([first, second])
        self.assertEqual(merged["unresolved"][0]["type"], "polarity_conflict")

    def test_continuation_requires_marker_and_matching_ordered_endpoints(self):
        sources = [section("left", 1), section("right", 2)]
        change = {"from_route_id": "left", "to_route_id": "right", "marker": "X", "basis": "matching page arrows",
                  "from_module_id": "left-2", "to_module_id": "right-1"}
        rejected, _ = merge_manifests(sources, [{**change, "from_module_id": "left-1"}])
        self.assertEqual(len(rejected["routes"]), 2)
        self.assertEqual(rejected["unresolved"][0]["type"], "invalid_continuation")
        merged, summary = merge_manifests(sources, [change])
        self.assertEqual(summary["continuations"], 1)
        self.assertEqual(merged["routes"][0]["ordered_module_ids"], ["left-1", "left-2", "right-1", "right-2"])
        self.assertFalse(merged["unresolved"])
