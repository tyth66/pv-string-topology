from pathlib import Path
from copy import deepcopy
from tempfile import TemporaryDirectory
import unittest

from compile_topology import compile_manifest
from reviewed_access import apply_reviewed_access, verify_reviewed_access
from topology_contract import Evidence, TaskError


class ReviewedAccessTests(unittest.TestCase):
    def test_reviewed_pdf_row_can_bind_its_original_block_box(self):
        source = {"file": "/example.pdf", "sha256": "a" * 64}
        evidence = Evidence({"main": source}, Path("/"))
        row_ref = {"source_id": "main", "page": 2, "bbox": [10, 22, 70, 32]}
        row = {"source_ref": row_ref, "block_bbox": [10, 10, 70, 70]}
        observed, = evidence.input([row], key="access")
        self.assertEqual(observed["access_block_ref"], {**source, "page": 2, "bbox": row["block_bbox"]})
        with self.assertRaisesRegex(TaskError, "must contain"):
            evidence.input([{**row, "block_bbox": [10, 40, 70, 70]}], key="access")

    def same_group_manifest(self):
        refs = [{"page": 1, "seqnos": [1]}, {"page": 1, "seqnos": [2]}]
        return {
            "schema_version": "1.0",
            "source": {"name": "synthetic.pdf", "coordinate_frame": "image_px", "image_size_px": [100, 100],
                       "geometry_completeness": "complete", "label_completeness": "complete",
                       "geometry_evidence": "fixture", "label_evidence": "fixture"},
            "inventory": {"type": "explicit", "modules": [
                {"module_id": mid, "bbox": bbox, "row": 1, "column": column}
                for mid, bbox, column in (("M1", [0, 0, 8, 8], 1), ("M2", [10, 0, 18, 8], 2),
                                          ("M3", [0, 10, 8, 18], 3), ("M4", [10, 10, 18, 18], 4))]},
            "labels": [{"string_id": f"S-0{i}", "group_id": "G1", "expected_count": 2,
                        "label_text": f"S-0{i}(2)", "evidence": "fixture label", "source_ref": refs[i - 1]}
                       for i in (1, 2)],
            "routes": [{"string_id": "S-01", "status": "traced", "ordered_module_ids": ["M1", "M2"],
                        "direction_basis": "canonical", "trace_evidence": ["fixture row 1"]},
                       {"string_id": "S-02", "status": "traced", "ordered_module_ids": ["M3", "M4"],
                        "direction_basis": "canonical", "trace_evidence": ["fixture row 2"]}],
            "unresolved": [],
        }

    def test_same_group_strings_do_not_inherit_one_reviewed_inverter(self):
        manifest = self.same_group_manifest()
        apply_reviewed_access(manifest, [{
            "string_id": "S-01", "inverter_id": "INV-1", "mppt": "MPPT1",
            "plan_ref": manifest["labels"][0]["source_ref"],
            "source_ref": {"page": 2, "bbox": [0, 0, 10, 4]},
            "association_basis": "fixture access row for the first string"}])
        self.assertFalse([entry for entry in manifest["source"].get("inverter_groups", [])
                          if entry["group_id"] == "G1"])
        topology, _ = compile_manifest(manifest)
        first, second = topology["electrical_topology"]["string_connections"]
        self.assertEqual((first["inverter_id"], first["mppt"], first["status"]),
                         ("INV-1", "MPPT1", "confirmed"))
        self.assertEqual((second["inverter_id"], second["status"]), (None, "inverter_unknown"))

    def test_rounded_plan_ref_binds_only_one_original_label(self):
        for ambiguous in (False, True):
            with self.subTest(ambiguous=ambiguous):
                manifest = self.same_group_manifest()
                label, other = manifest["labels"]
                label["source_ref"] = {"page": 1, "bbox": [10.1201, 20.1201, 30.1201, 40.1201]}
                if ambiguous:
                    other["source_ref"] = {"page": 1, "bbox": [10.1203, 20.1203, 30.1203, 40.1203]}
                apply_reviewed_access(manifest, [{
                    "string_id": "S-01", "inverter_id": "INV-1", "mppt": "MPPT1",
                    "plan_ref": {"page": 1, "bbox": [10.12, 20.12, 30.12, 40.12]},
                    "source_ref": {"page": 2, "bbox": [0, 0, 10, 4]},
                    "association_basis": "Original access row locates the first string",
                }], rounded_pdf_refs=True)
                topology, _ = compile_manifest(manifest)
                if ambiguous:
                    self.assertIn("no matching source string locator", manifest["unresolved"][0]["description"])
                    self.assertNotIn("inverter_claims", label)
                else:
                    assignment = topology["electrical_topology"]["string_connections"][0]
                    self.assertEqual(assignment["mppt"], "MPPT1")

    def test_parsed_mppt_gap_needs_a_per_field_locator(self):
        manifest = self.same_group_manifest()
        manifest["unresolved"] = [{
            "description": "Access table does not uniquely identify an MPPT for S-01.",
            "string_id": "S-01", "source_ref": {"page": 2, "seqnos": [1]},
            "candidate_mppt": ["MPPT1"]}]
        row = {"string_id": "S-01", "inverter_id": "INV-1", "mppt": "MPPT1",
               "plan_ref": manifest["labels"][0]["source_ref"],
               "source_ref": {"page": 2, "seqnos": [1]},
               "association_basis": "same printed row"}
        apply_reviewed_access(manifest, [row])
        self.assertTrue(any("without a per-field locator" in issue["description"]
                            for issue in manifest["unresolved"]))
        topology, _ = compile_manifest(manifest)
        self.assertIsNone(topology["electrical_topology"]["string_connections"][0]["mppt"])

        manifest = self.same_group_manifest()
        manifest["unresolved"] = [{
            "description": "Access table does not uniquely identify an MPPT for S-01.",
            "string_id": "S-01", "source_ref": {"page": 2, "seqnos": [1]},
            "candidate_mppt": ["MPPT1"]}]
        row = {**row, "field_refs": {"mppt": {"page": 2, "seqnos": [3]}}}
        apply_reviewed_access(manifest, [row])
        topology, _ = compile_manifest(manifest)
        self.assertEqual(topology["electrical_topology"]["string_connections"][0]["mppt"], "MPPT1")

    def test_only_a_unique_compatible_string_claim_narrows_group_candidates(self):
        table = {"page": 2, "bbox": [0, 0, 10, 4]}
        for names, expected, candidates in (
            (["INV-2"], "INV-2", []),
            (["INV-3"], None, ["INV-1", "INV-2", "INV-3"]),
            (["INV-1", "INV-2"], None, ["INV-1", "INV-2"]),
        ):
            with self.subTest(names=names):
                manifest = self.same_group_manifest()
                group = [{"group_id": "G1", "inverter_id": f"INV-{n}",
                          "source_refs": [{"page": 3, "seqnos": [n]}]} for n in (1, 2)]
                manifest["source"]["inverter_groups"] = group
                apply_reviewed_access(manifest, [{
                    "string_id": "S-01", "inverter_id": name, "mppt": "MPPT1",
                    "plan_ref": manifest["labels"][0]["source_ref"],
                    "source_ref": {**table, "page": 2 + index},
                    "association_basis": "Original access row names the first string and its device",
                } for index, name in enumerate(names)])
                topology, _ = compile_manifest(manifest)
                first, second = topology["electrical_topology"]["string_connections"]
                self.assertEqual(first["inverter_id"], expected)
                self.assertEqual(first["candidate_inverter_ids"], candidates)
                self.assertEqual(first["mppt"], "MPPT1" if expected is not None else None)
                if expected:
                    self.assertIn(table, first["inverter_refs"])
                    self.assertEqual(manifest["unresolved"], [])
                self.assertEqual((second["inverter_id"], second["candidate_inverter_ids"]),
                                 (None, ["INV-1", "INV-2"]))
                self.assertEqual(topology["source"]["inverter_groups"], group)

    def test_separate_strings_can_confirm_different_devices_in_the_same_candidate_group(self):
        manifest = self.same_group_manifest()
        manifest["source"]["inverter_groups"] = [
            {"group_id": "G1", "inverter_id": f"INV-{number}", "source_refs": [{"page": 3, "seqnos": [number]}]}
            for number in (1, 2)]
        apply_reviewed_access(manifest, [{
            "string_id": label["string_id"], "inverter_id": f"INV-{number}", "mppt": "MPPT1",
            "plan_ref": label["source_ref"], "source_ref": {"page": 2, "bbox": [0, number * 5, 10, number * 5 + 4]},
            "association_basis": "Separate original table rows uniquely bind each physical string",
        } for number, label in enumerate(manifest["labels"], 1)])
        topology, _ = compile_manifest(manifest)
        self.assertEqual([(row["inverter_id"], row["status"])
                          for row in topology["electrical_topology"]["string_connections"]],
                         [("INV-1", "confirmed"), ("INV-2", "confirmed")])
        self.assertEqual(manifest["unresolved"], [])

    def test_repeated_printed_id_uses_source_locator_or_independent_inverter_evidence(self):
        first = {"string_id": "S01@A", "original_string_id": "S01", "group_id": "A",
                 "source_ref": {"page": 1, "seqnos": [1]}}
        second = {"string_id": "S01@B", "original_string_id": "S01", "group_id": "B",
                  "source_ref": {"page": 2, "seqnos": [2]}}
        row = {"status": "match_label", "label_text": "S01", "inverter_id": "DEV-B", "mppt": "MPPT2",
               "source_ref": {"page": 3, "bbox": [0, 0, 2, 2]}}
        group_a = {"group_id": "A", "inverter_id": "DEV-A", "source_refs": [{"page": 1, "seqnos": [20]}]}
        group_b = {"group_id": "B", "inverter_id": "DEV-B", "source_refs": [{"page": 2, "seqnos": [30]}]}
        for devices, additional, expected in (
            ([], {}, "ambiguous_access_string"),
            ([group_b], {}, "ambiguous_access_string"),
            ([group_a, group_b], {}, None),
            ([], {"plan_ref": second["source_ref"], "association_basis": "Original callout identifies layout B."}, None),
            ([group_a, group_b], {"plan_ref": first["source_ref"], "association_basis": "Conflicting callout."},
             "conflicting_access_identity"),
        ):
            with self.subTest(devices=devices, additional=additional, expected=expected):
                manifest = {"labels": deepcopy([first, second]), "routes": [],
                            "source": {"inverter_groups": deepcopy(devices)}, "unresolved": []}
                apply_reviewed_access(manifest, [{**row, **additional}])
                self.assertNotIn("electrical_assignment", manifest["labels"][0])
                if expected:
                    self.assertEqual(manifest["unresolved"][0]["reason"], expected)
                    self.assertNotIn("electrical_assignment", manifest["labels"][1])
                else:
                    self.assertEqual(manifest["unresolved"], [])
                    self.assertEqual(manifest["labels"][1]["electrical_assignment"]["mppt"], "MPPT2")

    def test_single_confirmed_row_with_a_different_printed_string_stays_unresolved(self):
        first = {"string_id": "X1-01", "source_ref": {"page": 1, "seqnos": [1]}}
        second = {"string_id": "X2-01", "source_ref": {"page": 1, "seqnos": [2]}}
        manifest = {"labels": [first, second], "routes": [], "source": {}, "unresolved": []}
        row = {"string_id": "X2-01", "label_text": "Ｘ１ - 01", "inverter_id": "X2", "terminal": "PV02",
               "mppt": "MPPT1", "source_ref": {"page": 2, "bbox": [0, 0, 2, 2]},
               "plan_ref": second["source_ref"], "association_basis": "Tentative association."}
        apply_reviewed_access(manifest, [row])
        issue, = manifest["unresolved"]
        self.assertEqual(issue["candidate_string_ids"], ["X1-01", "X2-01"])
        self.assertEqual(issue["terminal"], "PV02")
        self.assertEqual(issue["kind"], "access_evidence")
        self.assertNotIn("electrical_assignment", second)
        apply_reviewed_access(manifest, [{**row, "label_text": "X2-01",
                                          "source_ref": {"page": 3, "bbox": [0, 0, 2, 2]}}])
        self.assertEqual(second["electrical_assignment"]["terminal"], "PV02")

    def test_unresolved_access_preserves_evidence_without_assigning_a_candidate(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "source.pdf").write_bytes(b"synthetic source identity")
            row = {"status": "unresolved", "description": "Device heading and string cell disagree.",
                   "source_ref": {"file": "source.pdf", "page": 2, "bbox": [20, 40, 35, 50]},
                   "access_block_ref": {"file": "source.pdf", "page": 2, "bbox": [15, 30, 45, 55]},
                   "candidate_string_ids": ["Q1-03", "Q2-03"], "inverter_id": "Q2", "label_text": "Q1-03"}
            profile = {"reviewed_access": [row]}
            verify_reviewed_access(profile, root)
            verify_reviewed_access(profile)
            self.assertEqual(row["access_block_ref"]["file"], str(root / "source.pdf"))
            self.assertEqual(row["access_block_ref"]["sha256"], row["source_ref"]["sha256"])
        label = {"string_id": "Q1-03"}
        manifest = {"labels": [label], "routes": [], "source": {}, "unresolved": []}
        apply_reviewed_access(manifest, [row])
        apply_reviewed_access(manifest, [row])
        issue, = manifest["unresolved"]
        self.assertEqual(issue["candidate_string_ids"], ["Q1-03", "Q2-03"])
        self.assertEqual(issue["label_text"], "Q1-03")
        self.assertIn("sha256", issue["source_ref"])
        self.assertNotIn("electrical_assignment", label)

    def test_incompatible_reviewed_mppt_preserves_existing_candidates(self):
        plan_ref = {"layout": "Model", "entity_handles": ["A1"]}
        assignment = {"status": "unknown", "mppt": None, "terminal": None, "claims": [
            {"mppt": "MPPT2", "source_ref": {"layout": "Model", "entity_handles": ["T2"]}},
            {"mppt": "MPPT3", "source_ref": {"layout": "Model", "entity_handles": ["T3"]}},
        ]}
        label = {"string_id": "INV1-01", "group_id": "INV1", "source_ref": plan_ref,
                 "expected_count": None, "electrical_assignment": assignment}
        manifest = {"labels": [label], "routes": [], "source": {}, "unresolved": []}
        apply_reviewed_access(manifest, [{
            "string_id": "INV1-01", "plan_ref": plan_ref, "inverter_id": "INV1", "mppt": "MPPT4",
            "source_ref": {"file": "synthetic.pdf", "page": 1, "bbox": [0, 0, 2, 2]},
            "association_basis": "synthetic comparison of a conflicting second drawing",
        }])
        self.assertEqual(assignment["status"], "conflict")
        self.assertIsNone(assignment["mppt"])
        self.assertEqual({c["mppt"] for c in assignment["claims"]}, {"MPPT2", "MPPT3", "MPPT4"})
        self.assertEqual(len(manifest["unresolved"]), 1)

    def test_verify_reports_missing_source_ref_without_a_key_error(self):
        with self.assertRaisesRegex(ValueError, "source_ref"):
            verify_reviewed_access({"reviewed_access": [{
                "string_id": "INV1-01", "inverter_id": "INV1", "association_basis": "fixture",
            }]})

    def test_verify_rejects_confirming_an_unresolved_source_row(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "source.pdf").write_bytes(b"synthetic source identity")
            ref = {"file": "source.pdf", "page": 2, "bbox": [20, 40, 35, 50]}
            issue = {"status": "unresolved", "description": "Device heading and string cell disagree.",
                     "source_ref": dict(ref)}
            claim = {"string_id": "Q2-03", "inverter_id": "Q2", "mppt": "MPPT1",
                     "association_basis": "Read from the evidence listed in source_ref.",
                     "source_ref": dict(ref)}
            with self.assertRaisesRegex(ValueError, "same source row"):
                verify_reviewed_access({"reviewed_access": [claim, issue]}, root)
            claim["source_ref"] = dict(ref, page=3)
            verify_reviewed_access({"reviewed_access": [claim, issue]}, root)

    def test_replaying_the_same_row_does_not_duplicate_claims(self):
        plan_ref = {"layout": "Model", "entity_handles": ["A1"]}
        manifest = {"labels": [{"string_id": "INV1-01", "group_id": "INV1",
                                "source_ref": plan_ref, "expected_count": None}],
                    "routes": [], "source": {}, "unresolved": []}
        row = {"string_id": "INV1-01", "plan_ref": plan_ref, "inverter_id": "INV1", "mppt": "MPPT1",
               "count": 2, "source_ref": {"page": 1, "bbox": [0, 0, 2, 2]},
               "label_text": "INV1 - 01",
               "association_basis": "fixture"}
        apply_reviewed_access(manifest, [row])
        apply_reviewed_access(manifest, [row])
        assignment = manifest["labels"][0]["electrical_assignment"]
        self.assertEqual(len(assignment["claims"]), 1)
        self.assertEqual(assignment["claims"][0]["label_text"], "INV1 - 01")
        self.assertEqual(len(manifest["labels"][0]["count_claims"]), 1)
        self.assertEqual(manifest["labels"][0]["count_claims"][0]["label_text"], "INV1 - 01")
        self.assertNotIn("inverter_groups", manifest["source"])
        device_claim, = manifest["labels"][0]["inverter_claims"]
        self.assertEqual(device_claim["inverter_id"], "INV1")
        self.assertEqual(device_claim["source_ref"], {"page": 1, "bbox": [0, 0, 2, 2]})
