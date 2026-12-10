from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pymupdf

from inspect_source import source_info
from reviewed_labels import apply_reviewed_labels, verify_reviewed_labels


class ReviewedLabelTests(unittest.TestCase):
    def test_reviewed_label_records_a_per_string_inverter_without_widening_its_group(self):
        manifest = self.manifest()
        groups = [dict(entry) for entry in manifest["source"]["inverter_groups"]]
        row = {**self.row(), "inverter_id": "INV2"}
        apply_reviewed_labels(manifest, [row])
        label, = manifest["labels"]
        self.assertEqual(label["inverter_claims"], [{"inverter_id": "INV2", "source_ref": row["source_ref"]}])
        self.assertEqual(manifest["source"]["inverter_groups"], groups)
        self.assertEqual(manifest["source"]["mppt_inventory"], [{"inverter_id": "INV2", "mppt": "MPPT3",
                                                                 "source_ref": row["source_ref"]}])
        apply_reviewed_labels(manifest, [row])
        self.assertEqual(len(label["inverter_claims"]), 1)

    def repeat_source(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(folder.name) / "synthetic-plan.pdf"
        with pymupdf.open() as doc:
            doc.new_page(width=50, height=50)
            doc.new_page(width=50, height=50)
            doc.save(source)
        return source_info(source)

    def manifest(self):
        return {
            "source": {"inverter_groups": [{"group_id": "QA02", "inverter_id": "INV2",
                                            "source_refs": [{"page": 2, "bbox": [0, 0, 1, 1]}]}]},
            "labels": [{"string_id": "P1-wire7", "group_id": None, "expected_count": None,
                        "source_ref": {"page": 1, "seqnos": [10]}, "evidence": "synthetic cable"}],
            "routes": [{"string_id": "P1-wire7", "status": "traced",
                        "ordered_module_ids": ["a", "b"],
                        "source_ref": {"page": 1, "region_id": "P1R1", "seqnos": [10, 11]},
                        "trace_evidence": ["PDF cable sequences [10, 11]"]}],
            "unresolved": [{"description": "A PDF cable has no uniquely matched string label.",
                            "source_ref": {"page": 1, "region_id": "P1R1", "seqnos": [10, 11]}},
                           {"description": "PDF access-table row has no matched plan claim.",
                            "string_id": "QA02-03", "source_ref": {"page": 2, "bbox": [8.0004, 8.9996, 10, 11]}},
                           {"description": "Page 1 label or cable match requires review.",
                            "label_text": "QA02-03-MTTP3-2",
                            "source_ref": {"page": 1, "bbox": [1, 2, 3.0004, 4]}}],
        }

    def row(self):
        return {
            "string_id": "QA02-03", "group_id": "QA02", "label_text": "QA02-03-MTTP3-2",
            "count": 2, "mppt": "MPPT3", "route_string_id": "P1-wire7",
            "source_ref": {"page": 1, "bbox": [1, 2, 3, 4], "seqnos": [20, 21]},
            "access_ref": {"page": 2, "bbox": [8, 9, 10, 11]},
            "association_basis": "Reviewed page 1 crop and page 2 access-table row.",
        }

    def test_reviewed_label_replaces_synthetic_label_and_is_idempotent(self):
        manifest = self.manifest()
        apply_reviewed_labels(manifest, [self.row()])
        label, = manifest["labels"]
        self.assertEqual(label["string_id"], "QA02-03")
        self.assertEqual(label["expected_count"], 2)
        self.assertEqual(label["count_claims"][0]["count"], 2)
        self.assertEqual(label["electrical_assignment"]["mppt"], "MPPT3")
        self.assertEqual(label["electrical_assignment"]["claims"][0]["source_ref"], self.row()["access_ref"])
        self.assertNotIn("access_block_ref", label["electrical_assignment"]["claims"][0])
        self.assertTrue(label["reviewed"])
        self.assertEqual(manifest["routes"][0]["string_id"], "QA02-03")
        self.assertEqual(manifest["unresolved"], [])
        apply_reviewed_labels(manifest, [self.row()])
        self.assertEqual(len(manifest["labels"]), 1)
        self.assertEqual(manifest["routes"][0]["string_id"], "QA02-03")

    def test_reviewing_one_string_preserves_other_unresolved_source_records(self):
        manifest = self.manifest()
        other_ref = {"page": 1, "region_id": "P1R1", "seqnos": [30, 31]}
        manifest["routes"].append({"string_id": "P1-wire30", "source_ref": other_ref})
        manifest["labels"].append({"string_id": "P1-wire30", "source_ref": other_ref})
        other_issues = [
            {"description": "A PDF cable has no uniquely matched string label.", "source_ref": other_ref},
            {"description": "Page 1 label or cable match requires review.",
             "label_text": "QA02-03-MTTP3-2", "source_ref": {"page": 1, "bbox": [5, 6, 7, 8]},
             "candidate_paths": [manifest["routes"][0]["source_ref"], other_ref]},
            {"description": "PDF access-table row has no matched plan claim.",
             "string_id": "QA02-03", "source_ref": {"page": 2, "bbox": [12, 13, 14, 15]}},
        ]
        manifest["unresolved"].extend(other_issues)

        apply_reviewed_labels(manifest, [self.row()])

        self.assertEqual(manifest["unresolved"], other_issues)
        self.assertEqual([route["string_id"] for route in manifest["routes"]], ["QA02-03", "P1-wire30"])

    def test_reviewed_drawing_identity_clears_only_the_matching_pdf_repeat(self):
        manifest = self.manifest()
        identity = self.repeat_source()
        manifest["source"].update(identity)
        locator = {"page": 1, "bbox": [1, 2, 3, 4], "coordinate_frame": "pdf_display_pt"}
        row = self.row()
        row["source_ref"] = {**locator, **identity}
        repeat = {"description": "String label repeats on separate cable paths.",
                  "string_id": row["route_string_id"], "source_ref": {**locator, "region_id": "P1R1"}}
        foreign = {**repeat, "source_ref": {**locator, "file": "other-plan.pdf"}}
        manifest["unresolved"] = [repeat, foreign]

        apply_reviewed_labels(manifest, [row])

        issue, = manifest["unresolved"]
        self.assertEqual(issue["source_ref"], foreign["source_ref"])
        self.assertEqual(issue["string_id"], row["string_id"])

    def test_verify_rejects_incomplete_reviewed_label(self):
        with self.assertRaises(ValueError):
            verify_reviewed_labels({"reviewed_labels": [{"string_id": "QA02-03"}]})

    def test_reviewed_label_binds_external_access_reference_before_replay(self):
        row = self.row()
        row["access_ref"]["file"] = "source.pdf"
        profile = {"reviewed_labels": [row]}
        with TemporaryDirectory() as folder:
            source = Path(folder) / "source.pdf"
            source.write_bytes(b"synthetic table source")
            verify_reviewed_labels(profile, source.parent)
            self.assertEqual(row["access_ref"]["file"], str(source))
            self.assertIn("sha256", row["access_ref"])
            verify_reviewed_labels(profile)

    def test_reviewed_group_and_rename_resolve_only_the_located_repeat(self):
        manifest = self.manifest()
        manifest["source"].update(self.repeat_source())
        row = self.row()
        row["source_ref"].pop("seqnos")
        label_ref = row["source_ref"]
        original = row["route_string_id"]
        issue = {"description": "String label S03 repeats on separate cable paths.",
                 "string_id": original, "source_ref": label_ref}
        unresolved_repeat = {**issue, "string_id": "S03@P2"}
        manifest["unresolved"].extend([issue, unresolved_repeat])
        apply_reviewed_labels(manifest, [row])
        self.assertNotIn(issue, manifest["unresolved"])
        self.assertIn(unresolved_repeat, manifest["unresolved"])

    def test_device_locator_must_exist_and_belong_to_separate_evidence(self):
        identity = self.repeat_source()
        for device_ref in ({"page": 999, "bbox": [8, 9, 10, 11]},
                           {"page": 2, "seqnos": [999]},
                           {"page": 2, "bbox": [40, 40, 60, 60]},
                           {"page": 1, "bbox": [1, 2, 3.2, 4]}):
            with self.subTest(device_ref=device_ref):
                manifest = self.manifest()
                manifest["source"].update(identity)
                row = {**self.row(), "device_ref": device_ref, "string_id": "P1-wire7"}
                row["source_ref"].pop("seqnos")
                manifest["unresolved"] = [{"description": "String label repeats on separate cable paths.",
                                           "string_id": row["route_string_id"], "source_ref": row["source_ref"]}]
                apply_reviewed_labels(manifest, [row])
                self.assertIsNone(manifest["labels"][0]["group_id"])
                self.assertIn("device_evidence_issue", manifest["unresolved"][0])

    def test_reviewed_repeat_without_independent_device_evidence_stays_open(self):
        manifest = self.manifest()
        row = self.row()
        del row["access_ref"]
        row["device_ref"] = row["source_ref"]
        old_sid = row["route_string_id"]
        manifest["unresolved"] = [{"description": "String label repeats on separate cable paths.",
                                   "string_id": old_sid, "source_ref": row["source_ref"]}]
        apply_reviewed_labels(manifest, [row])
        self.assertIn(old_sid, {route["string_id"] for route in manifest["routes"]})
        issue, = manifest["unresolved"]
        self.assertEqual(issue["ownership_candidate"]["group_id"], row["group_id"])

    def test_reviewed_label_can_name_its_access_block(self):
        row = self.row()
        row["access_block_ref"] = {"page": 2, "bbox": [5, 6, 7, 8]}
        manifest = self.manifest()
        apply_reviewed_labels(manifest, [row])
        label, = manifest["labels"]
        self.assertEqual(label["electrical_assignment"]["claims"][0]["access_block_ref"],
                         {"page": 2, "bbox": [5, 6, 7, 8]})

    def test_omitted_group_count_and_mppt_do_not_wipe_existing_evidence(self):
        manifest = self.manifest()
        label = manifest["labels"][0]
        label["group_id"] = "QA02"
        label["expected_count"] = 2
        label["electrical_assignment"] = {
            "status": "confirmed", "mppt": "MPPT2",
            "claims": [{"mppt": "MPPT2", "source_ref": {"page": 2, "bbox": [1, 2, 3, 4]}}],
        }
        row = {"string_id": "P1-wire7", "label_text": "QA02-03",
               "route_string_id": "P1-wire7",
               "source_ref": {"page": 1, "bbox": [1, 2, 3, 4]},
               "association_basis": "reviewed label only"}
        apply_reviewed_labels(manifest, [row])
        self.assertEqual(label["group_id"], "QA02")
        self.assertEqual(label["expected_count"], 2)
        self.assertEqual(label["electrical_assignment"]["mppt"], "MPPT2")

    def test_reviewed_null_group_keeps_a_printed_label_without_device_association(self):
        manifest = self.manifest()
        manifest["labels"][0]["group_id"] = "QA02"
        row = {**self.row(), "group_id": None, "mppt": None}
        verify_reviewed_labels({"reviewed_labels": [row]})
        apply_reviewed_labels(manifest, [row])
        label, = manifest["labels"]
        self.assertIsNone(label["group_id"])
        self.assertEqual(label["label_text"], row["label_text"])
        self.assertEqual(manifest["routes"][0]["ordered_module_ids"], ["a", "b"])

    def test_reviewed_mppt_that_disagrees_with_existing_evidence_is_a_conflict(self):
        manifest = self.manifest()
        label = manifest["labels"][0]
        label["group_id"] = "QA02"
        label["electrical_assignment"] = {
            "status": "confirmed", "mppt": "MPPT2",
            "claims": [{"mppt": "MPPT2", "source_ref": {"page": 2, "bbox": [1, 2, 3, 4]}}],
        }
        apply_reviewed_labels(manifest, [self.row()])
        assignment = label["electrical_assignment"]
        self.assertEqual(assignment["status"], "conflict")
        self.assertIsNone(assignment["mppt"])
        self.assertEqual({claim["mppt"] for claim in assignment["claims"]}, {"MPPT2", "MPPT3"})

    def test_reviewed_label_does_not_overwrite_conflicting_terminal_or_count(self):
        manifest = self.manifest()
        label = manifest["labels"][0]
        ref = {"page": 2, "bbox": [1, 2, 3, 4]}
        label["count_claims"] = [{"count": 3, "source_ref": ref}]
        label["electrical_assignment"] = {"status": "confirmed", "mppt": "MPPT3", "terminal": "1",
                                          "claims": [{"mppt": "MPPT3", "terminal": "1", "source_ref": ref}]}
        row = {**self.row(), "terminal": "2"}
        apply_reviewed_labels(manifest, [row])
        assignment = label["electrical_assignment"]
        self.assertEqual(assignment["mppt"], "MPPT3")
        self.assertIsNone(assignment["terminal"])
        self.assertEqual({claim["terminal"] for claim in assignment["claims"]}, {"1", "2"})
        self.assertIsNone(label["expected_count"])
        self.assertEqual({claim["count"] for claim in label["count_claims"]}, {2, 3})
        self.assertEqual(len(manifest["unresolved"]), 1)

    def test_route_ref_with_terminal_handles_matches_a_polyline_route(self):
        manifest = {
            "source": {"layout": "Model"},
            "labels": [{"string_id": "G-1", "group_id": "G",
                        "source_ref": {"layout": "Model", "entity_handles": ["L1"]}}],
            "routes": [{"string_id": "G-1", "source_line_handle": "W1",
                        "terminal_handles": ["T1", "T2"], "ordered_module_ids": ["a", "b"]}],
            "unresolved": [],
        }
        row = {"string_id": "G-2", "label_text": "G-2",
               "route_ref": {"layout": "Model", "entity_handles": ["W1"],
                             "terminal_handles": ["T1", "T2"]},
               "source_ref": {"layout": "Model", "entity_handles": ["L2"]},
               "association_basis": "same cable and terminal pair"}
        apply_reviewed_labels(manifest, [row])
        self.assertEqual(manifest["routes"][0]["string_id"], "G-2")
        self.assertEqual([label["string_id"] for label in manifest["labels"]], ["G-2"])


if __name__ == "__main__":
    unittest.main()
