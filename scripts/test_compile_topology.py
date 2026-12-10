#!/usr/bin/env python3
"""Regression and negative tests for the deterministic topology compiler."""
import unittest
import xml.etree.ElementTree as ET

from compile_topology import compile_manifest, render_svg, ManifestError


def sample():
    return {
        "schema_version": "1.0",
        "source": {"name":"synthetic.png", "coordinate_frame":"image_px", "image_size_px":[100,100],
                   "geometry_completeness":"complete", "label_completeness":"complete",
                   "geometry_evidence":"synthetic two occupied rows", "label_evidence":"synthetic two labels"},
        "inventory":{"type":"grid", "row_bounds":[[0,10],[15,25]],
                     "column_bounds":[[0,10],[10,20],[20,30]], "occupied_runs":[[1,1,3],[2,1,2]]},
        "labels":[{"string_id":"A-01","group_id":"A","expected_count":3,"label_text":"A-01(3)","evidence":"fixture label"},
                  {"string_id":"B-01","group_id":"B","expected_count":2,"label_text":"B-01(2)","evidence":"fixture label"}],
        "routes":[{"string_id":"A-01","status":"traced","row_runs":[[1,1,3]],"direction_basis":"canonical","trace_evidence":["fixture first row"]},
                  {"string_id":"B-01","status":"traced","row_runs":[[2,2,1]],"direction_basis":"canonical","trace_evidence":["fixture second row reverse"]}],
        "unresolved":[]}


class CompilerTests(unittest.TestCase):
    def test_complete_and_reverse(self):
        t,r = compile_manifest(sample())
        self.assertEqual(r["status"],"complete")
        self.assertEqual(t["summary"]["series_edge_count"],3)
        self.assertEqual(t["modules"]["R02C02"]["series_index"],1)
        self.assertNotIn("R02C03",t["modules"])
        ET.fromstring(render_svg(t))

    def test_four_levels_keep_equal_mppt_numbers_on_distinct_inverters(self):
        m = sample()
        ref = {"page": 2, "bbox": [1, 2, 3, 4], "coordinate_frame": "pdf_display_pt"}
        m["source"]["inverter_groups"] = [
            {"group_id": key, "inverter_id": f"inverter-{key}", "source_refs": [ref]} for key in ("A", "B")
        ]
        for label in m["labels"]:
            label["electrical_assignment"] = {"status": "confirmed", "mppt": "MPPT1", "terminal": "PV01",
                                               "claims": [{"mppt": "MPPT1", "terminal": "PV01", "source_ref": ref}]}
        topology, report = compile_manifest(m)
        graph = topology["electrical_topology"]
        self.assertCountEqual([(port["inverter_id"], port["mppt"]) for port in graph["mppts"]],
                              [("inverter-A", "MPPT1"), ("inverter-B", "MPPT1")])
        self.assertEqual(report["electrical_summary"]["strings_with_confirmed_mppt"], 2)
        self.assertEqual(report["electrical_summary"]["strings_with_confirmed_terminal"], 2)
        self.assertEqual(topology["strings"][0]["ordered_module_ids"], ["R01C01", "R01C02", "R01C03"])

    def test_duplicate_physical_terminal_keeps_mppt_and_both_source_claims(self):
        m = sample()
        m["source"]["inverter_groups"] = []
        for i, label in enumerate(m["labels"], 1):
            ref = {"page": 2, "seqnos": [i]}
            m["source"]["inverter_groups"].append({"group_id": label["group_id"],
                                                  "inverter_id": "INV", "source_refs": [ref]})
            label["electrical_assignment"] = {"status": "confirmed", "mppt": "MPPT1", "terminal": "PV01",
                                               "claims": [{"mppt": "MPPT1", "terminal": "PV01", "source_ref": ref,
                                                           "terminal_source_ref": {"page": 3, "seqnos": [i]}}]}
        topology, report = compile_manifest(m)
        self.assertEqual(report["status"], "review_required")
        self.assertEqual(m["unresolved"], [])
        self.assertEqual(topology["unresolved"][0]["candidate_string_ids"], ["A-01", "B-01"])
        self.assertEqual(topology["unresolved"][0]["source_refs"],
                         [{"page": 3, "seqnos": [1]}, {"page": 3, "seqnos": [2]}])
        connections = topology["electrical_topology"]["string_connections"]
        self.assertEqual([(row["mppt"], row["terminal"], row["terminal_status"]) for row in connections],
                         [("MPPT1", None, "conflict"), ("MPPT1", None, "conflict")])
        self.assertEqual([row["claims"][0]["source_ref"]["seqnos"] for row in connections], [[1], [2]])
        self.assertEqual(report["electrical_summary"]["terminal_conflict_count"], 1)
        from string_review import string_review
        for row in string_review(m, topology):
            self.assertIn("access_conflict", row["review_topics"])
            self.assertIn("INV/MPPT1/PV01", row["issues"][0])

        m["labels"][1]["electrical_assignment"].update(terminal="PV02")
        m["labels"][1]["electrical_assignment"]["claims"][0]["terminal"] = "PV02"
        _, report = compile_manifest(m)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["electrical_summary"]["strings_with_confirmed_terminal"], 2)

    def test_one_string_two_reported_terminals_is_distinct_from_unstated(self):
        from reviewed_access import apply_reviewed_access

        m = sample()
        locator = {"page": 1, "seqnos": [1]}
        m["source"]["inverter_groups"] = [
            {"group_id": group, "inverter_id": f"INV-{group}", "source_refs": [locator]} for group in ("A", "B")]
        for label in m["labels"]:
            label["source_ref"] = locator
        apply_reviewed_access(m, [
            {"string_id": sid, "inverter_id": device, "mppt": "MPPT1", "terminal": terminal,
             "plan_ref": locator, "source_ref": {"page": page, "seqnos": [1]}, "association_basis": "test evidence"}
            for sid, device, terminal, page in (("A-01", "INV-A", "PV01", 2), ("A-01", "INV-A", "PV02", 3),
                                                ("B-01", "INV-B", None, 4))
        ])
        topology, report = compile_manifest(m)
        a, b = topology["electrical_topology"]["string_connections"]
        self.assertEqual((a["status"], a["mppt"], a["terminal_status"], a["terminal"]),
                         ("confirmed", "MPPT1", "conflict", None))
        self.assertEqual(a["candidate_terminals"], ["PV01", "PV02"])
        self.assertEqual(b["terminal_status"], "not_stated")
        self.assertEqual(report["electrical_summary"]["terminal_conflict_count"], 1)
        self.assertEqual(report["electrical_summary"]["duplicate_terminal_conflict_count"], 0)
        self.assertTrue(any(issue.get("reason") == "conflicting_string_terminals" for issue in topology["unresolved"]))

    def test_four_levels_preserve_candidates_without_creating_edges(self):
        m = sample()
        ref = {"layout": "Model", "entity_handles": ["100"]}
        m["source"]["inverter_groups"] = [
            {"group_id": "A", "inverter_id": "inverter-A", "source_refs": [ref]}
        ]
        m["labels"][0]["electrical_assignment"] = {
            "status": "unknown", "mppt": None,
            "claims": [{"mppt": value, "source_ref": ref} for value in ("MPPT2", "MPPT3")],
        }
        m["labels"][1]["group_id"] = None
        m["unresolved"] = [{"description": "conflicting group", "string_id": "B-01", "candidate_group_ids": ["A"]}]
        topology, report = compile_manifest(m)
        graph = topology["electrical_topology"]
        a, b = graph["string_connections"]
        self.assertEqual((a["inverter_id"], a["mppt"], a["status"]), ("inverter-A", None, "ambiguous"))
        self.assertEqual(a["candidate_mppts"], ["MPPT2", "MPPT3"])
        self.assertEqual((b["inverter_id"], b["candidate_inverter_ids"]), (None, ["inverter-A"]))
        self.assertEqual(graph["mppts"], [])
        self.assertEqual(report["electrical_summary"]["strings_with_confirmed_mppt"], 0)
        from render_electrical_overview import render_overview
        ET.fromstring(render_overview(topology))

        m["source"]["inverter_groups"].append({"group_id": "A", "inverter_id": "inverter-B", "source_refs": [ref]})
        ambiguous, report = compile_manifest(m)
        a = ambiguous["electrical_topology"]["string_connections"][0]
        self.assertIsNone(a["inverter_id"])
        self.assertIsNone(a["mppt"])
        self.assertEqual(a["candidate_inverter_ids"], ["inverter-A", "inverter-B"])
        self.assertEqual(ambiguous["strings"], topology["strings"])
        self.assertEqual(report["electrical_summary"]["strings_with_confirmed_inverter"], 0)

    def test_label_inverter_claims_confirm_devices_without_a_group_or_mppt(self):
        m = sample()
        ref = {"page": 2, "seqnos": [7]}
        m["source"]["mppt_inventory"] = [{"inverter_id": "INV-X", "mppt": "MPPT1", "source_ref": ref}]
        m["labels"][0]["inverter_claims"] = [{"inverter_id": "INV-X", "source_ref": ref}]
        topology, report = compile_manifest(m)
        graph = topology["electrical_topology"]
        first, second = graph["string_connections"]
        self.assertEqual((first["inverter_id"], first["status"]), ("INV-X", "not_stated"))
        self.assertEqual(first["inverter_refs"], [ref])
        self.assertIsNone(second["inverter_id"])
        self.assertEqual([(port["inverter_id"], port["mppt"]) for port in graph["mppts"]],
                         [("INV-X", "MPPT1")])
        self.assertEqual(report["electrical_summary"]["strings_with_confirmed_inverter"], 1)

    def test_inverter_claim_requires_nonempty_source_evidence(self):
        manifest = sample()
        manifest["labels"][0]["inverter_claims"] = [{"inverter_id": "INV-X", "source_ref": {}}]
        with self.assertRaisesRegex(ManifestError, "inverter source evidence required"):
            compile_manifest(manifest)

    def test_group_members_do_not_inherit_another_strings_inverter_claim(self):
        m = sample()
        ref = {"page": 2, "seqnos": [7]}
        for label in m["labels"]:
            label["group_id"] = "G"
        m["labels"][0]["inverter_claims"] = [{"inverter_id": "INV-1", "source_ref": ref}]
        topology, _ = compile_manifest(m)
        first, second = topology["electrical_topology"]["string_connections"]
        self.assertEqual(first["inverter_id"], "INV-1")
        self.assertIsNone(second["inverter_id"])
        m["source"]["inverter_groups"] = [{"group_id": "G", "inverter_id": "INV-2", "source_refs": [ref]}]
        topology, _ = compile_manifest(m)
        first = topology["electrical_topology"]["string_connections"][0]
        self.assertIsNone(first["inverter_id"])
        self.assertEqual(first["candidate_inverter_ids"], ["INV-1", "INV-2"])

    def test_cross_row_transition(self):
        m=sample()
        m["routes"][0]["row_runs"]=[[1,1,2],[2,2,2]]
        m["routes"][1]["row_runs"]=[[1,3,3],[2,1,1]]
        _,r=compile_manifest(m)
        self.assertEqual(r["status"],"review_required")
        self.assertEqual(sum("special transition" in v for v in r["review_items"]),2)
        m["routes"][0]["transitions"]=[{"from":"R01C02","to":"R02C02","kind":"turn","evidence":"synthetic turn"}]
        m["routes"][1]["transitions"]=[{"from":"R01C03","to":"R02C01","kind":"diagonal","evidence":"synthetic bridge"}]
        _,r=compile_manifest(m)
        self.assertEqual(r["status"],"complete")

    def test_invented_module(self):
        m=sample(); m["routes"][1]["row_runs"]=[[2,3,2]]
        t,r=compile_manifest(m)
        self.assertEqual(r["status"],"invalid")
        self.assertTrue(any("absent" in v for v in r["errors"]))
        self.assertEqual(t["strings"][1]["edges"],[])

    def test_duplicate_across_strings(self):
        m=sample(); m["routes"][1]["row_runs"]=[[1,2,1]]
        t,r=compile_manifest(m)
        self.assertEqual(r["status"],"invalid")
        self.assertEqual(len(t["conflicting_module_ids"]),2)
        self.assertIsNone(t["modules"]["R01C01"]["string_id"])

    def test_repeated_node(self):
        m=sample(); m["routes"][0]["row_runs"]=[[1,1,2],[1,2,2]]
        _,r=compile_manifest(m)
        self.assertEqual(r["status"],"invalid")
        self.assertTrue(any("repeated nodes" in v for v in r["errors"]))

    def test_count_mismatch(self):
        m=sample(); m["labels"][0]["expected_count"]=4
        _,r=compile_manifest(m)
        self.assertEqual(r["status"],"invalid")
        self.assertTrue(any("sum of label counts" in v for v in r["errors"]))

    def test_labels_without_declared_count_are_reported_together(self):
        m = sample()
        for label in m["labels"]:
            label["expected_count"] = None
        topology, report = compile_manifest(m)
        self.assertEqual(report["status"], "review_required")
        self.assertEqual(report["strings_without_verified_declared_count"], ["A-01", "B-01"])
        self.assertEqual(len(report["review_items"]), 1)
        self.assertEqual(topology["summary"]["series_edge_count"], 3)

    def test_membership_only_no_invented_edges(self):
        m=sample(); m["routes"][1]={"string_id":"B-01","status":"membership_only","member_ids":["R02C01","R02C02"],"trace_evidence":["fixture membership"]}
        t,r=compile_manifest(m)
        self.assertEqual(r["status"],"review_required")
        self.assertIsNone(t["strings"][1]["ordered_module_ids"])
        self.assertEqual(t["strings"][1]["edges"],[])
        self.assertIsNone(t["modules"]["R02C01"]["series_index"])

    def test_partial_and_unresolved(self):
        m=sample(); m["routes"][1]={"string_id":"B-01","status":"partial","member_ids":["R02C01"],"trace_evidence":["fixture partial"]}
        m["unresolved"]=[{"description":"clipped line","candidate_module_ids":["R02C02"]}]
        t,r=compile_manifest(m)
        self.assertEqual(r["status"],"review_required")
        self.assertEqual(t["unassigned_module_ids"],["R02C02"])

    def test_inference_and_polarity(self):
        m=sample(); m["routes"][0]["status"]="inferred"
        m["routes"][1]["direction_basis"]="verified_polarity"
        _,r=compile_manifest(m)
        self.assertEqual(r["status"],"review_required")
        self.assertTrue(any("polarity" in v for v in r["review_items"]))

    def test_explicit_and_drawing_coordinates(self):
        m=sample(); m["source"]["coordinate_frame"]="drawing_xy"; m["source"].pop("image_size_px")
        t,_=compile_manifest(sample())
        m["inventory"]={"type":"explicit","modules":[{"module_id":mid,"polygon":mod["polygon"]} for mid,mod in t["modules"].items()]}
        for route,s in zip(m["routes"],t["strings"]):
            route.pop("row_runs"); route["ordered_module_ids"]=s["ordered_module_ids"]
        t,r=compile_manifest(m)
        self.assertEqual(r["status"],"complete")
        ET.fromstring(render_svg(t))

    def test_invalid_geometry(self):
        m=sample(); m["inventory"]["row_bounds"]=[[0,10],[9,25]]
        with self.assertRaises(ManifestError): compile_manifest(m)

    def test_bad_transition(self):
        m=sample(); m["routes"][0]["transitions"]=[{"from":"R01C01","to":"R01C03","kind":"jump","evidence":"fixture"}]
        _,r=compile_manifest(m)
        self.assertEqual(r["status"],"invalid")

    def test_unobserved_label(self):
        m=sample(); m["routes"][0]["string_id"]="INVENTED"
        _,r=compile_manifest(m)
        self.assertEqual(r["status"],"invalid")

    def test_grid_keeps_empty_column_and_explicit_bridge(self):
        manifest = sample()
        manifest["inventory"]["occupied_runs"] = [[1, 1, 1], [1, 3, 3], [2, 1, 2]]
        manifest["labels"][0]["expected_count"] = 2
        manifest["routes"][0]["row_runs"] = [[1, 1, 1], [1, 3, 3]]
        manifest["routes"][0]["transitions"] = [
            {"from": "R01C01", "to": "R01C03", "kind": "bridge", "evidence": "synthetic gap crossing"}
        ]
        topology, report = compile_manifest(manifest)
        self.assertEqual(report["status"], "complete")
        self.assertNotIn("R01C02", topology["modules"])
        self.assertEqual(topology["strings"][0]["edges"], [["R01C01", "R01C03"]])
        self.assertEqual(topology["summary"]["group_module_counts"], {"A": 2, "B": 2})

    def test_source_diagnostics_are_reported_without_blocking(self):
        m = sample()
        m["source"]["diagnostics"] = [{"kind": "dxf_audit", "message": "fixed unicode decoding error"}]
        topology, report = compile_manifest(m)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["source_diagnostics"], m["source"]["diagnostics"])
        self.assertEqual(report["summary"]["source_diagnostic_count"], 1)
        self.assertEqual(topology["source"]["diagnostics"], m["source"]["diagnostics"])

    def test_bridge_exclusions_are_kept_on_the_string(self):
        m = sample()
        m["routes"][0]["bridge_exclusions"] = [{"module_id": "R02C03", "owner": "B-01"}]
        topology, _ = compile_manifest(m)
        self.assertEqual(topology["strings"][0]["bridge_exclusions"],
                         [{"module_id": "R02C03", "owner": "B-01"}])

    def test_malformed_electrical_evidence_is_a_manifest_error(self):
        m = sample()
        m["source"]["inverter_groups"] = ["not-a-dict"]
        with self.assertRaises(ManifestError):
            compile_manifest(m)
        m = sample()
        m["labels"][0]["electrical_assignment"] = "oops"
        with self.assertRaises(ManifestError):
            compile_manifest(m)
        m = sample()
        m["labels"][0]["electrical_assignment"] = {"status": "confirmed", "claims": "oops"}
        with self.assertRaises(ManifestError):
            compile_manifest(m)

    def test_malformed_diagnostics_are_a_manifest_error(self):
        m = sample()
        m["source"]["diagnostics"] = "oops"
        with self.assertRaises(ManifestError):
            compile_manifest(m)



if __name__ == "__main__":
    unittest.main(verbosity=2)
