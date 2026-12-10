from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pymupdf

from inspect_source import source_info
from review_checks import (confirm_reviewed_label_completeness, filter_excluded_access_rows,
                           holdout_issues, holdout_locator_matches, holdout_provenance, holdout_registration_issues,
                           matches_ref, pdf_holdout_access_blocks, record_holdout_plan, scope_issues)


class ReviewChecksTests(unittest.TestCase):
    def test_parsed_access_header_identifies_rows_below_it(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "book.pdf"
            with pymupdf.open() as doc:
                for _ in range(2):
                    doc.new_page(width=100, height=100)
                doc.save(path)
            source = source_info(path)
            anchor = {"page": 1, "bbox": [1, 1, 20, 20]}
            header = {"page": 2, "bbox": [1, 1, 20, 10]}
            row_ref = {"page": 2, "bbox": [1, 25, 20, 35]}
            scope = {"regions": [{"pages": [1], "decision": "extract"}], "calibration_string_ids": [],
                     "holdout_access_blocks": [header],
                     "holdouts": [{"string_id": "A-01", "label_ref": anchor, "route_ref": anchor,
                                   "ordered_module_refs": [anchor], "inverter_id": "INV", "mppt": "MPPT1",
                                   "access_ref": row_ref}]}
            profile = {"scope": scope, "source_sha256": source["sha256"]}
            table = {"rows": [{"string_id": "A-01", "mppt": "MPPT1", "source_ref": row_ref,
                               "access_block_ref": header}]}
            blocks = pdf_holdout_access_blocks(profile, [table])
            self.assertEqual(holdout_registration_issues(scope, source, None, parsed_blocks=blocks), [])
            scope["holdouts"][0]["string_id"] = "A-02"
            blocks = pdf_holdout_access_blocks(profile, [table])
            self.assertTrue(holdout_registration_issues(scope, source, None, parsed_blocks=blocks))
            scope["holdouts"][0]["string_id"] = "A-01"
            scope["holdouts"][0]["access_ref"] = {"page": 2, "bbox": [1, 36, 20, 45]}
            blocks = pdf_holdout_access_blocks(profile, [table])
            self.assertTrue(holdout_registration_issues(scope, source, None, parsed_blocks=blocks))

    def test_bbox_comparison_allows_float_rounding_but_not_a_real_shift(self):
        observed = {"page": 1, "bbox": [10.0000001, 20, 30, 40]}
        self.assertTrue(matches_ref({"page": 1, "bbox": [10, 20, 30, 40]}, observed))
        self.assertFalse(matches_ref({"page": 1, "bbox": [10.01, 20, 30, 40]}, observed))

    def test_pdf_holdout_accepts_rounding_of_the_same_box_only(self):
        observed = {"page": 1, "coordinate_frame": "pdf_display_pt", "seqnos": [4, 5],
                    "bbox": [12.459991, 34.039978, 28.699996, 37.940048]}
        rounded = {"page": 1, "bbox": [12.46, 34.04, 28.7, 37.94], "sha256": "original"}
        identity = {"sha256": "original"}
        self.assertTrue(holdout_locator_matches(rounded, observed, identity))
        self.assertFalse(holdout_locator_matches({**rounded, "page": 2}, observed, identity))
        self.assertFalse(holdout_locator_matches({**rounded, "seqnos": [6]}, observed, identity))
        self.assertFalse(holdout_locator_matches({**rounded, "sha256": "different"}, observed, identity))
        self.assertFalse(holdout_locator_matches({**rounded, "bbox": [12.45, 34.04, 28.7, 37.94]}, observed, identity))

    def test_quarter_page_needs_an_explicit_review_of_the_remainder(self):
        bounds = [0, 0, 50, 50]
        profile = {"mode": "pdf", "source_sha256": "current-test",
                   "calibration": {"regions": [{"page": 1, "bounds_pt": bounds}]},
                   "scope": {"regions": [
                       {"pages": [1], "decision": "extract", "bounds_pt": bounds, "reason": "roof A"},
                   ]}}
        discovery = {"pages": [{"page": 1, "bounds_pt": [0, 0, 100, 100]}], "topology_page_candidates": [1]}
        self.assertIn("unreviewed area", scope_issues(profile, discovery)[0])
        profile["scope"]["regions"].append(
            {"pages": [1], "remainder": True, "decision": "exclude", "reason": "verified blank margins and legend"}
        )
        self.assertEqual(scope_issues(profile, discovery), [])

    def test_scope_requires_a_decision_for_pages_even_without_candidate_signals(self):
        bounds = [0, 0, 100, 100]
        regions = [{"pages": [1], "decision": "extract", "reason": "plan geometry"}]
        profile = {"mode": "pdf", "source_sha256": "current-test", "scope": {"regions": regions},
                   "calibration": {"regions": [{"page": 1, "bounds_pt": bounds}]}}
        discovery = {"pages": [{"page": number, "bounds_pt": bounds} for number in (1, 2, 3)],
                     "topology_page_candidates": [1], "visual_review_pages": [2]}
        self.assertEqual(scope_issues(profile, discovery), ["PDF pages still need a decision: [2, 3]."])
        regions.append({"pages": [2], "decision": "reference", "reason": "scanned MPPT schematic"})
        regions.append({"pages": [3], "decision": "exclude", "reason": "unrelated installation details"})
        self.assertEqual(scope_issues(profile, discovery), [])

    def test_scope_includes_same_drawing_pages_used_as_reviewed_access_evidence(self):
        bounds = [0, 0, 100, 100]
        decisions = [{"pages": [1], "decision": "extract", "reason": "Plan geometry"},
                     {"pages": [2], "decision": "exclude", "reason": "Equipment details"}]
        evidence = {"page": 2, "file": "drawing.pdf", "sha256": "main", "bbox": [10, 20, 30, 40]}
        profile = {"mode": "pdf", "source_sha256": "main", "scope": {"regions": decisions},
                   "calibration": {"regions": [{"page": 1, "bounds_pt": bounds}]},
                   "reviewed_access": [{"source_ref": evidence}]}
        discovery = {"pages": [{"page": number, "bounds_pt": bounds} for number in (1, 2)]}
        self.assertIn("access-table page was entirely excluded", scope_issues(profile, discovery)[0])
        decisions[1]["decision"] = "reference"
        self.assertEqual(scope_issues(profile, discovery), [])
        decisions[1]["decision"] = "exclude"
        evidence["sha256"] = "external"
        self.assertEqual(scope_issues(profile, discovery), [])

    def test_omitted_topology_candidate_requires_original_locator(self):
        bounds = [0, 0, 100, 100]
        excluded = {"pages": [2, 3], "decision": "reference", "reason": "Duplicate view of the same roof"}
        profile = {"mode": "pdf", "source_sha256": "main", "calibration": {"regions": [{"page": 1, "bounds_pt": bounds}]},
                   "scope": {"regions": [{"pages": [1], "decision": "extract", "reason": "Plan geometry"}, excluded]}}
        discovery = {"pages": [{"page": number, "bounds_pt": bounds} for number in (1, 2, 3)],
                     "topology_title_page_candidates": [1, 2], "topology_page_candidates": [1, 2, 3]}
        self.assertIn("Page 2:", scope_issues(profile, discovery)[0])
        excluded["source_refs"] = [{"page": 2, "bbox": [10, 10, 30, 110]}]
        self.assertIn("Page 2:", scope_issues(profile, discovery)[0])
        excluded["source_refs"][0]["bbox"] = [10, 10, 30, 40]
        excluded["source_refs"][0]["sha256"] = "external"
        self.assertIn("Page 2:", scope_issues(profile, discovery)[0])
        del excluded["source_refs"][0]["sha256"]
        self.assertIn("Page 3:", scope_issues(profile, discovery)[0])
        excluded["source_refs"].append({"page": 3, "bbox": [10, 10, 40, 60]})
        self.assertEqual(scope_issues(profile, discovery), [])

    def test_cad_scope_requires_decision_even_for_layout_without_wires(self):
        bounds = [0, 0, 100, 100]
        profile = {"mode": "cad_polyline", "extract": {"bounds": bounds}, "scope": {"regions": [
            {"layout": "Model", "bounds": bounds, "decision": "extract", "reason": "physical wiring"},
        ]}}
        discovery = {"layouts": [{"layout": name, "text_candidates": [], "wire_candidates": [],
                                  "repeated_string_examples": []} for name in ("Model", "Details")]}
        self.assertIn("Details", scope_issues(profile, discovery)[0])

    def test_holdout_selection_and_expected_results_are_recorded_separately(self):
        ref = {"page": 1, "seqnos": [10]}
        first = {"string_id": "FIRST", "label_ref": ref, "route_ref": ref,
                 "ordered_module_ids": ["M1", "M2"], "inverter_id": "I", "mppt": "MPPT1"}
        initial_scope = {"calibration_string_ids": ["CAL"], "preselected_holdout_ids": ["PLANNED"],
                         "holdouts": [first]}
        initial = record_holdout_plan(initial_scope, None)
        self.assertEqual(holdout_provenance(initial_scope, initial)["predeclared_expectation_ids"], ["FIRST"])
        revised_scope = {"calibration_string_ids": ["NEW-CAL"], "preselected_holdout_ids": ["ADDED"],
                         "holdouts": [dict(first, mppt="MPPT2"), {"string_id": "PLANNED"}, {"string_id": "ADDED"}]}
        revised = holdout_provenance(revised_scope, record_holdout_plan(revised_scope, initial))
        self.assertEqual(revised["all_declared_calibration_string_ids"], ["CAL", "NEW-CAL"])
        self.assertEqual(revised["preselected_holdout_ids"], ["PLANNED", "FIRST"])
        self.assertEqual(revised["predeclared_expectation_ids"], [])
        self.assertEqual(revised["revised_expectation_ids"], ["FIRST"])
        self.assertEqual(revised["post_review_holdout_ids"], ["ADDED"])

        legacy = holdout_provenance(revised_scope, record_holdout_plan(revised_scope, None, initial_scope))
        self.assertIsNone(legacy["initial_calibration_string_ids"])
        self.assertEqual(legacy["preselected_holdout_ids"], [])
        self.assertEqual(legacy["unrecorded_holdout_ids"], ["FIRST"])

    def test_holdout_requires_each_region_and_access_block(self):
        rows, samples = [], []
        for i in range(1, 4):
            sid = f"INV-{i}"
            # Two strings in one drawing region may use different access table blocks.
            rid = "C1" if i <= 2 else "C2"
            locator = {"layout": "Model", "entity_handles": [str(i)]}
            block = {"file": "table.pdf", "page": i, "bbox": [2, 3, 4, 5]}
            connection = {"status": "confirmed", "inverter_id": "INV", "mppt": f"MPPT{i}",
                          "claims": [{"mppt": f"MPPT{i}", "source_ref": locator, "access_block_ref": block}]}
            rows.append({"string_id": sid, "region_id": rid, "label_ref": locator, "route_ref": locator,
                         "ordered_module_ids": [f"M{i}"], "connection": connection})
            samples.append({"string_id": sid, "label_ref": locator, "route_ref": locator,
                            "ordered_module_ids": [f"M{i}"], "inverter_id": "INV", "mppt": f"MPPT{i}",
                            "access_ref": locator})
        scope = {"calibration_string_ids": ["INV-1"], "holdouts": [samples[1]]}
        issues = holdout_issues(scope, rows, ["C1", "C2"])
        self.assertEqual(len(issues), 3)
        self.assertTrue(any("C2:" in issue for issue in issues))
        self.assertEqual(sum("access block" in issue for issue in issues), 2)
        self.assertEqual(holdout_issues(scope, rows, ["C1", "C2"], require_coverage=False), [])
        declared = {**scope, "holdout_access_blocks": [rows[0]["connection"]["claims"][0]["access_block_ref"]]}
        self.assertEqual(len(holdout_issues(declared, rows, require_coverage=False, require_declared_blocks=True)), 1)
        wrong_sample = {**samples[1], "ordered_module_ids": ["wrong"]}
        contradictions = holdout_issues({**scope, "holdouts": [wrong_sample]}, rows, ["C1", "C2"],
                                        require_coverage=False)
        self.assertEqual(len(contradictions), 1)
        self.assertIn("ordered_module_ids", contradictions[0])
        scope["holdouts"].append(samples[2])
        only_calibration_block = holdout_issues(scope, rows, ["C1", "C2"])
        self.assertEqual(len(only_calibration_block), 1)
        self.assertIn('"page": 1', only_calibration_block[0])

    def test_cad_holdout_block_matches_one_declared_table_containing_its_header(self):
        header = {"layout": "Model", "entity_handles": ["AA"]}
        row_ref = {"layout": "Model", "entity_handles": ["AA", "AB"]}
        rows = [{"string_id": "S-01", "region_id": "roof", "label_ref": header, "route_ref": header,
                 "ordered_module_ids": ["M1"], "connection": {"status": "confirmed", "inverter_id": "INV-01",
                 "mppt": "MPPT1", "claims": [{"mppt": "MPPT1", "source_ref": row_ref,
                                              "access_block_ref": header}]}}]
        sample = {"string_id": "S-01", "label_ref": header, "route_ref": header, "ordered_module_ids": ["M1"],
                  "inverter_id": "INV-01", "mppt": "MPPT1", "access_ref": row_ref}
        table = {"layout": "Model", "entity_handles": ["AA", "AB", "AC"]}
        scope = {"calibration_string_ids": [], "holdouts": [sample], "holdout_access_blocks": [table]}
        self.assertEqual(holdout_issues(scope, rows, require_declared_blocks=True), [])
        scope["holdout_access_blocks"].append({**table, "entity_handles": ["AA", "AB", "BA"]})
        self.assertEqual(len(holdout_issues(scope, rows, require_declared_blocks=True)), 2)

    def test_holdout_reports_missing_calibration_and_missing_sample_separately(self):
        issues = holdout_issues({"calibration_string_ids": ["INV-1"], "holdouts": []}, [])
        self.assertEqual(issues, ["Record at least one independently reviewed holdout string."])
        issues = holdout_issues({"holdouts": []}, [])
        self.assertEqual(issues, ["Record the calibration string IDs used for this profile."])

    def test_holdout_checks_declared_terminal_and_direction(self):
        locator = {"page": 1, "seqnos": [7]}
        access = {"page": 2, "seqnos": [8]}
        other_access = {"page": 2, "seqnos": [9]}
        row = {"string_id": "S", "region_id": "R", "label_ref": locator, "route_ref": locator,
               "ordered_module_ids": ["M1", "M2"], "direction_basis": "verified_polarity",
               "direction_evidence": "Marked positive and negative ends",
               "connection": {"status": "confirmed", "inverter_id": "INV", "mppt": "MPPT1",
                              "terminal": "PV02", "claims": [
                                  {"mppt": "MPPT1", "terminal": "PV02", "source_ref": access},
                                  {"mppt": "MPPT1", "terminal": None, "source_ref": other_access}]}}
        sample = {"string_id": "S", "label_ref": locator, "route_ref": locator,
                  "ordered_module_ids": ["M2", "M1"], "inverter_id": "INV", "mppt": "MPPT1",
                  "access_ref": access}
        rows = [row, {"string_id": "CAL", "connection": {"status": "inverter_unknown"}}]
        scope = {"calibration_string_ids": ["CAL"], "holdouts": [sample]}
        self.assertEqual(holdout_issues(scope, rows, ["R"]), [])

        sample.update(terminal="PV01", direction_basis="verified_polarity")
        issue = holdout_issues(scope, rows, ["R"])[0]
        self.assertIn("terminal", issue)
        self.assertIn("ordered_module_ids", issue)

        sample.update(terminal="PV02", ordered_module_ids=["M1", "M2"], access_ref=other_access)
        self.assertIn("terminal_access_ref", holdout_issues(scope, rows, ["R"])[0])
        sample["access_ref"] = access
        self.assertEqual(holdout_issues(scope, rows, ["R"]), [])
        row["direction_basis"] = "canonical"
        self.assertIn("direction_basis", holdout_issues(scope, rows, ["R"])[0])

    def test_holdout_access_ref_checks_access_file_identity(self):
        locator = {"layout": "Model", "entity_handles": ["A1"]}
        block = {"layout": "Model", "entity_handles": ["H1"]}
        claim = {"mppt": "MPPT1", "source_ref": {**locator, "file": "table.pdf", "sha256": "digest"},
                 "access_block_ref": block}
        rows = [
            {"string_id": "CAL", "region_id": "C1", "label_ref": locator, "route_ref": locator,
             "ordered_module_ids": ["M0"], "connection": {"status": "confirmed", "inverter_id": "INV",
                                                          "mppt": "MPPT1",
                                                          "claims": [claim]}},
            {"string_id": "INV-1", "region_id": "C1", "label_ref": locator, "route_ref": locator,
             "ordered_module_ids": ["M1"], "connection": {"status": "confirmed", "inverter_id": "INV",
                                                          "mppt": "MPPT1",
                                                          "claims": [claim]}},
        ]
        sample = {"string_id": "INV-1", "label_ref": locator, "route_ref": locator,
                  "ordered_module_ids": ["M1"], "inverter_id": "INV", "mppt": "MPPT1",
                  "access_ref": {**locator, "file": "table.pdf", "sha256": "digest"}}
        scope = {"calibration_string_ids": ["CAL"], "holdouts": [sample]}
        self.assertEqual(holdout_issues(scope, rows, ["C1"]), [])
        sample["access_ref"] = locator
        self.assertEqual(holdout_issues(scope, rows, ["C1"], source_sha256="digest"), [])
        self.assertIn("access_ref", holdout_issues(scope, rows, ["C1"], source_sha256="main")[0])
        for identity in ({"file": "other.pdf"}, {"sha256": "old-digest"}):
            sample["access_ref"] = {**locator, **identity}
            self.assertIn("access_ref", holdout_issues(scope, rows, ["C1"], source_sha256="digest")[0])

    def test_scope_reports_missing_discovery_before_a_region_error(self):
        profile = {"mode": "cad_polyline", "source_sha256": "current-test",
                   "scope": {"regions": [{"layout": "Model", "bounds": [0, 0, 1, 1],
                                          "decision": "extract", "reason": "fixture"}]},
                   "extract": {"layout": "Model", "bounds": [0, 0, 1, 1]}}
        issues = scope_issues(profile, {})
        self.assertIn("--discover", issues[0])

    def test_excluded_access_groups_only_drop_table_only_rows(self):
        manifest = {"unresolved": [
            {"string_id": "A-01", "description": "PDF access-table row has no matched plan claim."},
            {"string_id": "B-01", "description": "PDF access-table row has no matched plan claim."},
            {"string_id": "A-02", "description": "Access-table count for A-02 differs from the trace."},
            {"description": "Page 4 cable axis requires review."},
        ]}
        filter_excluded_access_rows(manifest, {"exclude_groups": ["A"]})
        self.assertEqual([issue.get("string_id") for issue in manifest["unresolved"]],
                         ["B-01", "A-02", None])

    def test_reviewed_label_completeness_requires_an_explicit_true(self):
        manifest = {"source": {"label_completeness": "partial"}}
        confirm_reviewed_label_completeness(manifest, None)
        self.assertEqual(manifest["source"]["label_completeness"], "partial")
        with self.assertRaises(ValueError):
            confirm_reviewed_label_completeness(manifest, "yes")
        confirm_reviewed_label_completeness(manifest, False)
        self.assertEqual(manifest["source"]["label_completeness"], "partial")
        confirm_reviewed_label_completeness(manifest, True)
        self.assertEqual(manifest["source"]["label_completeness"], "complete")

    def test_reviewed_label_completeness_clears_the_stale_glyph_diagnostic(self):
        manifest = {"source": {"label_completeness": "complete"}, "unresolved": [
            {"description": "Page 1 has no label glyph runs in the calibrated crop."},
            {"description": "A real unrelated issue."},
        ]}
        confirm_reviewed_label_completeness(manifest, True)
        self.assertEqual([issue["description"] for issue in manifest["unresolved"]],
                         ["A real unrelated issue."])
