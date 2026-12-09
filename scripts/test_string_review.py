import unittest

from compile_topology import compile_manifest
from string_review import review_queue, string_review
from test_compile_topology import sample


class StringReviewTests(unittest.TestCase):
    def test_issues_group_only_by_a_located_shared_source(self):
        table = {"source_id": "main", "page": 2, "bbox": [10, 20, 65, 85]}
        other = {**table, "bbox": [18, 24, 30, 82]}
        topology = {"source": {"source_id": "main"}, "schema_version": "1.0", "unresolved": [
            {"code": "ambiguous", "message": "Ambiguous entry", "string_id": sid, "source_refs": [ref]}
            for sid, ref in zip(("A", "B", "C"), (table, table, other))
        ]}
        queue = review_queue(topology, [], {})
        group, = queue["shared_evidence_groups"]
        self.assertEqual(group["topology_issue_indices"], [0, 1])
        self.assertEqual(group["source_ref"], table)
        self.assertEqual(group["string_ids"], ["A", "B"])
        self.assertEqual(queue["source_issues"][2]["source_refs"], [other])
        self.assertEqual(queue["pdf_crop_batches"]["main"], [
            {"page": 2, "bbox": table["bbox"], "topology_issue_indices": [0, 1]}])

    def test_count_disagreements_share_one_crop_by_confirmed_access_block(self):
        header = {"source_id": "main", "page": 2, "bbox": [10, 20, 35, 25]}
        counts = [{**header, "bbox": [left, 45, left + 4, 50]} for left in (40, 70)]
        topology = {"source": {"source_id": "main"}, "schema_version": "1.0", "unresolved": [
            {"code": "pdf_access_count_conflict", "message": "Different component counts",
             "string_id": sid, "source_refs": [ref]} for sid, ref in zip(("A", "B"), counts)
        ]}
        rows = [{"string_id": sid, "connection": {"status": "confirmed", "mppt": "MPPT1", "terminal_status": None,
                                                 "claims": [{"access_block_ref": header}]},
                 "label_ref": None, "route_ref": None}
                for sid in ("A", "B")]
        queue = review_queue(topology, rows, {})
        self.assertEqual(queue["pdf_crop_batches"]["main"], [
            {"page": 2, "bbox": [10, 20, 74, 50], "topology_issue_indices": [0, 1]}])
        self.assertEqual([item["source_refs"] for item in queue["source_issues"]], [[ref] for ref in counts])

    def test_current_source_index_keeps_label_route_and_access_together(self):
        manifest = sample()
        manifest["source"]["inverter_groups"] = [
            {"group_id": group, "inverter_id": "INV", "source_refs": [{"page": 2, "seqnos": [50]}]}
            for group in ("A", "B")
        ]
        # Both circuits have two components, allowing an undetected totals-only swap.
        manifest["inventory"]["occupied_runs"] = [[1, 1, 2], [2, 1, 2]]
        manifest["routes"][0]["row_runs"] = [[1, 1, 2]]
        for index, (label, route) in enumerate(zip(manifest["labels"], manifest["routes"]), 1):
            label["expected_count"] = 2
            label["source_ref"] = {"page": 1, "seqnos": [index]}
            route["source_ref"] = {"page": 1, "seqnos": [index + 10]}
            port = f"MPPT{index}"
            label["electrical_assignment"] = {
                "status": "confirmed", "mppt": port,
                "claims": [{"mppt": port, "source_ref": {"page": 2, "seqnos": [index + 20]}}],
            }
        topology, report = compile_manifest(manifest)
        self.assertEqual(report["electrical_summary"]["strings_with_confirmed_mppt"], 2)
        first, second = string_review(manifest, topology)

        self.assertEqual(first["label_ref"]["seqnos"], [1])
        self.assertEqual(first["route_ref"]["seqnos"], [11])
        self.assertEqual(first["ordered_module_ids"], ["R01C01", "R01C02"])
        self.assertEqual(first["connection"]["mppt"], "MPPT1")
        self.assertEqual(first["connection"]["claims"][0]["source_ref"]["seqnos"], [21])
        self.assertEqual(second["route_ref"]["seqnos"], [12])
        self.assertEqual(second["connection"]["mppt"], "MPPT2")
