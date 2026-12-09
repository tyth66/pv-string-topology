from pathlib import Path
from copy import deepcopy
from tempfile import TemporaryDirectory
import unittest

from reviewed_access import apply_reviewed_access, verify_reviewed_access


class ReviewedAccessTests(unittest.TestCase):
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
        self.assertEqual(len(manifest["source"]["inverter_groups"]), 1)
        self.assertEqual(len(manifest["source"]["inverter_groups"][0]["source_refs"]), 1)
