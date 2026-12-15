import unittest

from pv_topology.topology.corrections import apply_electrical
from pv_topology.topology.merge import merge_manifests
from pv_topology.topology.compile import compile_manifest


def section(name, page, offset=0, **source):
    reference = {"source_id": "main", "page": page, "region_id": name}
    modules = [{"module_id": f"{name}-{index}", "bbox": [offset + index, 0, offset + index + 1, 1],
                "source_ref": {**reference, "seqnos": [index]}} for index in (1, 2)]
    return {"source": {**reference, **source}, "inventory": {"modules": modules, "type": "explicit"},
            "labels": [{"string_id": "A", "label_text": "A", "source_ref": reference, "route_id": name}],
            "routes": [{"string_id": "A", "route_id": name, "ordered_module_ids": [item["module_id"] for item in modules],
                        "source_ref": reference}], "unresolved": []}


def repeated(name, page, offset, **label_fields):
    manifest = section(name, page, offset, physical_id="roof", transform=[1, 0, 0, 1, -offset, 0])
    manifest["labels"][0].update(label_fields)
    return manifest


def pdf_repeated(name, page, offset, mppt, claim_ref=None):
    manifest = repeated(name, page, offset)
    reference = manifest["labels"][0]["source_ref"]
    manifest["labels"][0]["electrical_assignment"] = {
        "status": "confirmed", "mppt": mppt, "terminal": None,
        "claims": [{"mppt": mppt, "label_text": "A", "source_ref": claim_ref or reference}],
    }
    return manifest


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


class DuplicateViewMergeTests(unittest.TestCase):
    def test_conflicting_mppt_is_order_independent_and_keeps_agreeing_fields(self):
        outcomes = []
        for first, second in (("MPPT1", "MPPT2"), ("MPPT2", "MPPT1")):
            merged, _ = merge_manifests([
                repeated("left", 1, 0, expected_count=2, mppt=first, mppt_status="confirmed",
                         mppt_basis="access_table", terminal="PV1", terminal_status="confirmed"),
                repeated("right", 2, 4, expected_count=2, mppt=second, mppt_status="confirmed",
                         mppt_basis="access_table", terminal="PV1", terminal_status="confirmed"),
            ])
            label, = merged["labels"]
            issue, = [item for item in merged["unresolved"] if item["type"] == "duplicate_view_conflict"]
            outcomes.append((label["mppt"], label["mppt_status"], label["mppt_basis"],
                             label["terminal"], label["expected_count"], issue["field"],
                             tuple(sorted(issue["candidates"]))))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[0], (None, "unresolved", "duplicate_view_conflict",
                                       "PV1", 2, "mppt", ("MPPT1", "MPPT2")))

    def test_duplicate_view_keeps_agreeing_values_and_accepts_one_sided_evidence(self):
        agreeing, _ = merge_manifests([
            repeated("left", 1, 0, expected_count=2, mppt="MPPT1", mppt_status="confirmed"),
            repeated("right", 2, 4, expected_count=2, mppt="MPPT1", mppt_status="confirmed"),
        ])
        label, = agreeing["labels"]
        self.assertEqual((label["mppt"], label["mppt_status"], label["expected_count"]),
                         ("MPPT1", "confirmed", 2))
        self.assertNotIn("duplicate_view_conflict", {item["type"] for item in agreeing["unresolved"]})

        for manifests in (
            [repeated("left", 1, 0, expected_count=2, mppt="MPPT1", mppt_status="confirmed"),
             repeated("right", 2, 4)],
            [repeated("left", 1, 0),
             repeated("right", 2, 4, expected_count=2, mppt="MPPT1", mppt_status="confirmed")],
        ):
            merged, _ = merge_manifests(manifests)
            label, = merged["labels"]
            self.assertEqual((label["mppt"], label["mppt_status"], label["expected_count"]),
                             ("MPPT1", "confirmed", 2))
            self.assertNotIn("duplicate_view_conflict", {item["type"] for item in merged["unresolved"]})

    def test_third_duplicate_view_does_not_restore_a_conflicted_field(self):
        merged, _ = merge_manifests([
            repeated("left", 1, 0, mppt="MPPT1", mppt_status="confirmed"),
            repeated("middle", 2, 4, mppt="MPPT2", mppt_status="confirmed"),
            repeated("right", 3, 8, mppt="MPPT1", mppt_status="confirmed"),
        ])
        label, = merged["labels"]
        self.assertIsNone(label["mppt"])
        self.assertEqual((label["mppt_status"], label["mppt_basis"]),
                         ("unresolved", "duplicate_view_conflict"))
        issue, = [item for item in merged["unresolved"] if item["type"] == "duplicate_view_conflict"]
        self.assertEqual(sorted(issue["candidates"]), ["MPPT1", "MPPT2"])
        connection, = compile_manifest(merged)["electrical_topology"]["string_connections"]
        self.assertEqual((connection["mppt"], connection["mppt_status"], connection["mppt_basis"]),
                         (None, "unresolved", "duplicate_view_conflict"))

    def test_unresolved_value_does_not_mask_confirmed_duplicate_evidence(self):
        outcomes = []
        for first_value, first, second_value, second in (
            ("MPPT1", "unresolved", "MPPT2", "confirmed"),
            ("MPPT2", "confirmed", "MPPT1", "unresolved"),
        ):
            merged, _ = merge_manifests([
                repeated("left", 1, 0, mppt=first_value, mppt_status=first,
                         mppt_basis="duplicate_view_conflict" if first == "unresolved" else "access_table"),
                repeated("right", 2, 4, mppt=second_value, mppt_status=second,
                         mppt_basis="duplicate_view_conflict" if second == "unresolved" else "access_table"),
            ])
            label, = merged["labels"]
            outcomes.append((label["mppt"], label["mppt_status"], label["mppt_basis"]))
            self.assertNotIn("duplicate_view_conflict", {item["type"] for item in merged["unresolved"]})
        self.assertEqual(outcomes, [("MPPT2", "confirmed", "access_table")] * 2)

    def test_inferred_duplicate_evidence_is_not_upgraded_to_confirmed(self):
        outcomes = []
        for first, second in (("unresolved", "inferred"), ("inferred", "unresolved")):
            first_basis = "duplicate_view_conflict" if first == "unresolved" else "access_table"
            second_basis = "duplicate_view_conflict" if second == "unresolved" else "access_table"
            merged, _ = merge_manifests([
                repeated("left", 1, 0, mppt="MPPT2" if first == "unresolved" else "MPPT1",
                         mppt_status=first, mppt_basis=first_basis),
                repeated("right", 2, 4, mppt="MPPT2" if second == "unresolved" else "MPPT1",
                         mppt_status=second, mppt_basis=second_basis),
            ])
            label, = merged["labels"]
            connection, = compile_manifest(merged)["electrical_topology"]["string_connections"]
            outcomes.append((label["mppt"], label["mppt_status"], connection["mppt_status"]))
        self.assertEqual(outcomes, [("MPPT1", "inferred", "inferred")] * 2)

    def test_pdf_label_mppt_conflict_survives_compilation(self):
        merged, _ = merge_manifests([
            pdf_repeated("left", 1, 0, "MPPT1"),
            pdf_repeated("right", 2, 4, "MPPT2"),
        ])
        label, = merged["labels"]
        assignment = label["electrical_assignment"]
        self.assertIsNone(label["mppt"])
        self.assertEqual((label["mppt_status"], label["mppt_basis"]),
                         ("unresolved", "duplicate_view_conflict"))
        self.assertIsNone(assignment["mppt"])
        self.assertEqual(assignment["status"], "conflict")
        connection, = compile_manifest(merged)["electrical_topology"]["string_connections"]
        self.assertIsNone(connection["mppt"])
        self.assertEqual((connection["mppt_status"], connection["mppt_basis"]),
                         ("unresolved", "duplicate_view_conflict"))

    def test_pdf_claim_locations_are_not_electrical_conflicts(self):
        merged, _ = merge_manifests([
            pdf_repeated("left", 1, 0, "MPPT1"),
            pdf_repeated("right", 2, 4, "MPPT1"),
        ])
        label, = merged["labels"]
        self.assertEqual((label["electrical_assignment"]["status"],
                          label["electrical_assignment"]["mppt"]), ("confirmed", "MPPT1"))
        self.assertNotIn("duplicate_view_conflict", {item["type"] for item in merged["unresolved"]})
        connection, = compile_manifest(merged)["electrical_topology"]["string_connections"]
        self.assertEqual((connection["mppt"], connection["mppt_status"]), ("MPPT1", "confirmed"))

    def test_duplicate_views_keep_both_assignment_claims_and_sources(self):
        claim_refs = [{"source_id": "main", "page": page, "region_id": region}
                      for page, region in ((11, "left-claims"), (12, "right-claims"))]
        merged, _ = merge_manifests([
            pdf_repeated("left", 1, 0, "MPPT1", claim_ref=claim_refs[0]),
            pdf_repeated("right", 2, 4, "MPPT1", claim_ref=claim_refs[1]),
        ])
        label, = merged["labels"]
        claims = label["electrical_assignment"]["claims"]
        self.assertEqual(claims, [
            {"mppt": "MPPT1", "label_text": "A", "source_ref": claim_refs[0]},
            {"mppt": "MPPT1", "label_text": "A", "source_ref": claim_refs[1]},
        ])
        self.assertTrue(all(reference in label["source_refs"] for reference in claim_refs))

        deduplicated, _ = merge_manifests([
            pdf_repeated("left", 1, 0, "MPPT1", claim_ref=claim_refs[0]),
            pdf_repeated("right", 2, 4, "MPPT1", claim_ref=claim_refs[0]),
        ])
        label, = deduplicated["labels"]
        self.assertEqual(label["electrical_assignment"]["claims"],
                         [{"mppt": "MPPT1", "label_text": "A", "source_ref": claim_refs[0]}])

    def test_expected_count_conflict_is_cleared_before_compilation(self):
        merged, _ = merge_manifests([
            repeated("left", 1, 0, expected_count=2),
            repeated("right", 2, 4, expected_count=3),
        ])
        label, = merged["labels"]
        self.assertIsNone(label["expected_count"])
        issue, = [item for item in merged["unresolved"] if item["type"] == "duplicate_view_conflict"]
        self.assertEqual((issue["field"], sorted(issue["candidates"])), ("expected_count", [2, 3]))
        string, = compile_manifest(merged)["strings"]
        self.assertIsNone(string["declared_module_count"])

    def test_later_explicit_electrical_correction_is_retained(self):
        merged, _ = merge_manifests([
            repeated("left", 1, 0, mppt="MPPT1", mppt_status="confirmed"),
            repeated("right", 2, 4, mppt="MPPT2", mppt_status="confirmed"),
        ])
        apply_electrical(merged, [{"type": "electrical", "route_id": "left", "region_id": "left",
                                  "mppt": "MPPT7", "status": "confirmed", "basis": "manual_review"}])
        connection, = compile_manifest(merged)["electrical_topology"]["string_connections"]
        self.assertEqual((connection["mppt"], connection["mppt_status"], connection["mppt_basis"]),
                         ("MPPT7", "confirmed", "manual_review"))
