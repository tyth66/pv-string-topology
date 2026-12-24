import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pv_topology import tools
from pv_topology.workflow import review as review_workflow
from test_minimal_pipeline import view_and_classify, wiring_config, wiring_pdf


def issue(issue_id, kind, *, string_id=None, region_id=None, status="open", **extra):
    offset = sum(ord(char) for char in issue_id) * 20
    value = {"issue_id": issue_id, "type": kind, "status": status,
             "can_defer": True, "source_ref": {"unit_id": "P1", "bbox": [offset, 0, offset + 10, 10],
             "coordinate_frame": "pdf_display_pt"}}
    if string_id is not None:
        value["string_id"] = string_id
    if region_id is not None:
        value["region_id"] = region_id
    value.update(extra)
    return value


class ReviewGroupTests(unittest.TestCase):
    def test_candidate_investigation_distinguishes_table_and_wiring_targets(self):
        from pv_topology.tools.review import candidate_investigation

        targets = [dict(string_id="S01", string_uid=uid, route_id=route, region_id="wiring")
                   for uid, route in (("first", "R1"), ("second", "R2"))]
        items = [issue("a", "access_table_count_conflict", string_id="S01", region_id="table"),
                 issue("b", "missing_terminal", string_id="S01", string_uid="second"),
                 issue("c", "missing_terminal", string_id="S01", route_id="R1"),
                 issue("d", "missing_terminal", string_id="S01", route_id="stale")]
        validated = dict(issues=dict(issues=items), topology=dict(strings=targets, modules={}, unresolved=items),
                         result=dict(reverse_check={}, region_results={}), manifest=dict(unresolved=[]))
        records = {row["issue_id"]: row for row in candidate_investigation(validated, {})}
        self.assertEqual(records["a"]["region_id"], "table")
        self.assertEqual(records["a"]["wiring_targets"], targets)
        self.assertEqual(records["b"]["wiring_targets"], [targets[1]])
        self.assertEqual(records["c"]["wiring_targets"], [targets[0]])
        self.assertEqual(records["d"]["wiring_targets"], [])

    def test_count_focus_includes_trace_and_nearby_unassigned_modules_without_joining_groups(self):
        from pv_topology.tools.review import _tile_specs, review_focus

        label = dict(unit_id="P1", source_id="main", page=1, region_id="W", bbox=[20, 20, 28, 24],
                     coordinate_frame="pdf_display_pt")
        route = dict(page=1, region_id="W", bbox=[17, 26, 65, 32], coordinate_frame="pdf_display_pt")
        module = dict(label, bbox=[66, 24, 72, 32])
        items = [issue("a", "missing_mppt", string_id="A", source_ref=label),
                 issue("b", "unexplained_wiring"),
                 issue("c", "pdf_plan_count", string_id="A", source_ref=label, route_source_ref=route,
                       declared_count=9, traced_count=8),
                 issue("d", "module_membership_unresolved", module_ids=["m"], source_ref=module, source_refs=[module])]
        doc = {"issues": items}
        groups = review_workflow.build_review_groups(doc)
        focus = review_focus(groups, doc, {}, {})
        batch = focus[0]
        self.assertEqual([i["type"] for i in batch["examples"]], ["pdf_plan_count", "module_membership_unresolved"])
        self.assertEqual(batch["examples"][1]["module_ids"], ["m"])
        self.assertEqual((len(batch["groups"]), batch["tiles"]), (2, 1))
        self.assertEqual([f["examples"][0]["type"] for f in focus[1:]], ["unexplained_wiring"])
        requested = [(g["review_group_id"], g) for g in groups["groups"] if g["review_group_id"] in batch["groups"]]
        tile, = _tile_specs({i["issue_id"]: i for i in items}, requested, {}, {})
        self.assertLess(tile["bbox"][0], 17)
        self.assertGreater(tile["bbox"][2], 72)
        self.assertNotIn("unit_id", route)
        for key, value in (("page", 2), ("region_id", "other"), ("coordinate_frame", "drawing_xy"),
                           ("source_id", "another")):
            with self.subTest(key=key):
                items[2]["route_source_ref"] = dict(route, **{key: value})
                separate = review_focus(groups, doc, {}, {})
                self.assertEqual(len(separate[0]["groups"]), 1)
                self.assertEqual(separate[1]["examples"][0]["type"], "module_membership_unresolved")

    def test_focus_prefers_actual_equipment_conflicts_and_keeps_examples_small(self):
        from pv_topology.tools.review import review_focus

        base = issue("a", "duplicate_label", string_id="A")
        pair = issue("b", "missing_inverter", string_id="A", reason="interchangeable_inverters",
                     inverter_choices={"orders": [["I1", "I2"], ["I2", "I1"]], "zones": []},
                     source_refs=[base["source_ref"]])
        capacity = issue("c", "original_access_conflict", reason="inverter_capacity_disagreement",
                         capacities=[dict(inverter_id=f"I{k}", design_kwp=120, system_kwp=100, system_refs=[])
                                     for k in range(9)])
        doc = {"issues": [base, dict(pair, type="missing_mppt", issue_id="aa"), pair, capacity,
                          issue("d", "missing_terminal", string_id="B"),
                          issue("e", "original_label_review", string_id="C"),
                          issue("f", "unexplained_wiring")]}
        focus = review_focus(review_workflow.build_review_groups(doc), doc, {}, {})
        a, b, c = [f["examples"][0] for f in focus]
        self.assertEqual((a["inverter_id"], a["design_kwp"], a["system_kwp"], a["capacity_conflicts"]),
                         ("I0", 120, 100, 9))
        self.assertNotIn("capacities", a)
        self.assertEqual(b["type"], "original_label_review")
        self.assertEqual(c["type"], "missing_inverter")
        self.assertEqual(c["inverter_pair"], ["I1", "I2"])
        self.assertNotIn("inverter_choices", c)

    def test_same_cause_prefers_wiring_page_and_counts_other_groups(self):
        from pv_topology.tools.review import review_focus

        a, b = issue("a", "unexplained_wiring"), issue("b", "unexplained_wiring")
        b["source_ref"]["unit_id"] = "P2"
        doc = {"issues": [a, b]}
        groups = review_workflow.build_review_groups(doc)
        for uid in ("P1", "P2"):
            focus, = review_focus(groups, doc, {"decisions": {uid: {"roles": ["wiring"]}}}, {})
            self.assertEqual(focus["same_cause_groups"], 2)
            self.assertEqual(focus["first_units"], [uid])

    def test_groups_follow_explicit_object_relations(self):
        document = {"issues": [
            issue("a", "missing_mppt", string_id="S1", region_id="R1"),
            issue("b", "terminal_conflict", string_id="S1", region_id="R2"),
            issue("c", "missing_mppt", string_id="S3", region_id="R3"),
            issue("d", "missing_mppt", string_id="S4", region_id="R3"),
            issue("e", "access_row_missing", string_id="S5", region_id="R7"),
            issue("f", "access_row_unmatched", string_id="S6", region_id="R7"),
            issue("g", "cross_page_review", string_id="S8", region_id="R8", string_ids=["S9"]),
            issue("h", "missing_mppt", string_id="S9", region_id="R9"),
            issue("i", "missing_mppt", string_id="S10", region_id="R10", inverter_id="INV-1"),
            issue("j", "terminal_conflict", string_id="S11", region_id="R11", inverter_id="INV-1"),
            issue("k", "access_row_missing", string_id="S12", region_id="R12", row_id="row-1"),
            issue("l", "terminal_conflict", string_id="S13", region_id="R12", row_id="row-1"),
        ]}
        groups = review_workflow.build_review_groups(document)["groups"]
        membership = {issue_id: group["review_group_id"] for group in groups
                      for issue_id in (member["issue_id"] for member in group["members"])}
        self.assertEqual(len(membership), 12)
        self.assertEqual(membership["a"], membership["b"])  # same string
        self.assertNotEqual(membership["a"], membership["c"])
        self.assertNotEqual(membership["c"], membership["d"])  # same cause alone does not merge
        self.assertNotEqual(membership["e"], membership["f"])  # same table alone does not merge
        self.assertEqual(membership["g"], membership["h"])  # shared candidate string id
        self.assertNotEqual(membership["i"], membership["j"])  # same inverter alone does not merge
        self.assertEqual(membership["k"], membership["l"])  # same table row
        self.assertEqual(len({group["review_group_id"] for group in groups}), len(groups))

    def test_device_table_batch_keeps_separate_targets_and_requires_the_entire_band(self):
        from pv_topology.tools.evidence import _validate_evidence
        from pv_topology.tools.review import review_focus

        def device(unit, table, handle, bbox, mppt=None):
            ref = dict(unit_id=unit, layout="Model", coordinate_frame="drawing_xy",
                       bbox=bbox, entity_handles=[handle])
            return issue(unit + handle, "device_usage_unknown", source_ref=ref,
                         table_handle=table, access_group="A", mppt=mppt, description="check device")

        a = device("L1", "H", "H", [10, 10, 110, 90])
        b = device("L1", "H", "M", [10, 20, 110, 40], "MPPT1")
        c = device("L2", "H", "M", [10, 20, 110, 40], "MPPT1")
        doc = {"issues": [a, b, c]}
        groups = review_workflow.build_review_groups(doc)
        self.assertEqual(groups["group_count"], 3)
        groups["groups"].sort(key=lambda g: g["members"][0]["source_ref"]["unit_id"])
        batch, = review_focus(groups, doc, {}, {})
        self.assertEqual(batch["first_units"], ["L1"])
        self.assertEqual(len(batch["groups"]), 2)
        self.assertEqual(batch["tiles"], 1)
        self.assertIn("A MPPT1 check device", [g["title"] for g in groups["groups"]])

        ref = {**b["source_ref"], "bbox": [10, 39, 110, 60]}
        ledger = {"units": [{"unit_id": "L1", "source_ref": {"layout": "Model"}}],
                  "views": [{"unit_id": "L1", "source_ref": ref, "full": False, "overlay": False}]}
        with self.assertRaisesRegex(ValueError, "cover"):
            _validate_evidence(ledger, {"type": "unresolved", "checked_refs": [ref]}, b)
        ref["bbox"] = [10, 20, 110, 40]
        _validate_evidence(ledger, {"type": "unresolved", "checked_refs": [ref]}, b)

    def test_review_groups_page(self):
        document = {"issues": [issue(
            f"i{index:02d}", "missing_mppt", string_id=f"S{index}", region_id=f"R{index}",
            source_ref={"unit_id": "P1", "bbox": [index * 20, 0, index * 20 + 10, 10],
                        "coordinate_frame": "pdf_display_pt"}) for index in range(25)]}
        groups = review_workflow.build_review_groups(document)
        first = review_workflow.review_groups_page(groups, 1, 10)
        second = review_workflow.review_groups_page(groups, 2, 10)
        last = review_workflow.review_groups_page(groups, 3, 10)
        self.assertEqual((first["group_count"], first["pages"], len(first["groups"])), (25, 3, 10))
        self.assertEqual(len(second["groups"]), 10)
        self.assertEqual(len(last["groups"]), 5)
        self.assertIn("blocking", first["groups"][0])
        self.assertIn("missing_issue_ids", first["groups"][0])

    def test_group_identity_and_status_are_preserved(self):
        document = {"issues": [
            issue("u2", "terminal_conflict", string_id="S1", region_id="R1", status="open"),
            issue("u1", "missing_mppt", string_id="S1", region_id="R1", status="unresolved"),
        ]}
        first = review_workflow.build_review_groups(document)
        second = review_workflow.build_review_groups({"issues": list(reversed(document["issues"]))})
        self.assertEqual(first["groups"], second["groups"])
        group = first["groups"][0]
        self.assertEqual(group["issue_count"], 2)
        self.assertEqual((group["open"], group["unresolved"]), (1, 1))
        self.assertEqual({member["issue_id"] for member in group["members"]}, {"u1", "u2"})
        self.assertTrue(group["review_group_id"].startswith("RG-"))


class ReviewEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = tools.TaskStore(self.root)
        wiring_pdf(self.root / "book.pdf")
        self.found = tools.discover(self.store, "book.pdf")
        self.task = self.found["task_id"]
        view_and_classify(self.store, self.task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        self.result = tools.extract(self.store, self.task, wiring_config())

    def tearDown(self):
        self.temp.cleanup()

    def test_adjacent_count_discrepancies_share_a_view_without_merging_decisions(self):
        from pv_topology.tools.review import review_focus

        def count_issue(name, x, traced):
            cell = dict(unit_id="P2", region_id="T", bbox=[x, 20, x + 4, 24], coordinate_frame="pdf_display_pt")
            route = dict(unit_id="P1", region_id="W", bbox=[x, 50, x + 40, 70], coordinate_frame="pdf_display_pt")
            return issue(name, "access_table_count_conflict", reason="plan_table_agree_trace_differs",
                         region_id="T", string_id=name, source_ref=cell, source_refs=[cell, route],
                         declared_count=14, traced_count=traced)

        issues = {"issues": [count_issue("a", 50, 13), count_issue("b", 70, 15)]}
        groups = review_workflow.build_review_groups(issues)
        batch, = review_focus(groups, issues, {}, {})
        self.assertEqual(set(batch["groups"]), {g["review_group_id"] for g in groups["groups"]})
        self.assertEqual(len(batch["groups"]), 2)
        self.assertEqual({i["traced_count"] for i in batch["examples"]}, {13, 15})
        self.assertEqual(batch["first_units"], ["P2", "P1"])
        issues["issues"][1] = count_issue("b", 300, 15)
        batch, = review_focus(review_workflow.build_review_groups(issues), issues, {}, {})
        self.assertEqual(len(batch["groups"]), 1)

    def test_count_cell_does_not_expand_to_region_and_outline_uses_exact_candidates(self):
        ref = dict(unit_id="P1", region_id="P1-R1", bbox=[65, 40, 68, 43], coordinate_frame="pdf_display_pt")
        cell = issue("cell", "access_table_count_conflict", region_id="P1-R1", source_ref=ref)
        self.store.write_artifact(self.task, "issues", {"issues": [cell], "open": 1, "unresolved": 0})
        groups = review_workflow.build_review_groups({"issues": [cell]})
        evidence = tools.review_evidence(self.store, self.task, [groups["groups"][0]["review_group_id"]])
        tile, = evidence["tiles"]
        x0, y0, x1, y1 = tile["source_ref"]["bbox"]
        self.assertTrue(0 < x0 < 65 < 68 < x1 < 140 and 0 < y0 < 40 < 43 < y1 < 90)
        self.assertGreater(tile["meta"]["scale"], 2)

        blocked = issue("outline", "no_calibration", can_defer=False, region_id="P1-R1", unit_id="P1",
                        source_ref={**ref, "bbox": [0, 0, 140, 90]})
        self.store.write_artifact(self.task, "issues", {"issues": [blocked], "open": 1, "unresolved": 0})
        saved = self.store.read_artifact(self.task, "result")
        saved["region_results"]["P1-R1"]["outline_review"] = [
            {"source_ref": {"bbox": [x, 20, x + 6, 30], "coordinate_frame": "pdf_display_pt", "seqnos": [x]}}
            for x in (10, 100)]
        self.store.write_artifact(self.task, "result", saved)
        groups = review_workflow.build_review_groups({"issues": [blocked]})
        evidence = tools.review_evidence(self.store, self.task, [groups["groups"][0]["review_group_id"]])
        self.assertEqual([tile["meta"]["outline_seqnos"] for tile in evidence["tiles"]], [[[10]], [[100]]])
        self.assertTrue(all(tile["source_ref"]["bbox"] != blocked["source_ref"]["bbox"]
                            for tile in evidence["tiles"]))

    def test_overlapping_chain_stays_local_and_all_sources_are_paged(self):
        items = [issue(str(x), "missing_terminal", string_id="S",
                       source_ref=dict(unit_id="P1", coordinate_frame="pdf_display_pt", bbox=[x, 30, x + 6, 36]))
                 for x in range(5, 130, 7)]
        doc = {"issues": items, "open": len(items), "unresolved": 0}
        self.store.write_artifact(self.task, "issues", doc)
        group_id = review_workflow.build_review_groups(doc)["groups"][0]["review_group_id"]
        page = 1
        seen = set()
        while page:
            result = tools.review_evidence(self.store, self.task, [group_id], page=page)
            self.assertGreater(result["meta"]["pages"], 1)
            for tile in result["tiles"]:
                x0, _, x1, _ = tile["source_ref"]["bbox"]
                self.assertLessEqual(x1 - x0, 21.01)
                seen.update(tile["meta"]["issue_ids"])
            page = result["meta"]["next_page"]
        self.assertEqual(seen, {item["issue_id"] for item in items})

    def test_original_evidence_records_views_and_closes_review_group(self):
        group_id = self.result["review"]["groups_ready"][0]
        evidence = tools.review_evidence(self.store, self.task, [group_id], "original")
        meta = evidence["meta"]
        self.assertEqual(meta["mode"], "original")
        self.assertTrue(meta["review_ref"].startswith("rv_"))
        self.assertTrue(evidence["tiles"])
        first = evidence["tiles"][0]
        self.assertFalse(first["meta"]["overlay"])
        ledger = tools.read_artifact(self.store, self.task, "units")
        self.assertTrue(any(
            view.get("overlay") is False and view.get("source_ref") == first["source_ref"]
            for view in ledger.get("views", [])
        ))
        closed = tools.extract(self.store, self.task, {"corrections": [{
            "type": "unresolved_group", "group": group_id,
            "reason": "Reviewed the original evidence and confirmed the missing access data.",
            "review_ref": meta["review_ref"],
        }]})
        self.assertEqual(closed["status"], "completed_with_unresolved")
        self.assertEqual(closed["unresolved_issues"], 3)
        issues = tools.read_artifact(self.store, self.task, "issues")
        self.assertTrue(all(item["status"] == "unresolved" for item in issues["issues"]))

    def test_review_group_cannot_silently_replace_supplied_checked_refs(self):
        group_id = self.result["review"]["groups_ready"][0]
        tools.review_evidence(self.store, self.task, [group_id], "original")
        with self.assertRaisesRegex(ValueError, "review_ref.*checked_refs"):
            tools.extract(self.store, self.task, {"corrections": [{
                "type": "unresolved_group", "group": group_id, "reason": "wrong page",
                "checked_refs": [{"unit_id": "P99"}],
            }]})
        self.assertEqual(tools.read_artifact(self.store, self.task, "issues")["open"], 3)

    def test_comparison_evidence_cannot_close_issues(self):
        group_id = self.result["review"]["groups_ready"][0]
        evidence = tools.review_evidence(self.store, self.task, [group_id], "comparison")
        self.assertTrue(evidence["meta"]["review_ref"])
        self.assertTrue(all(tile["meta"]["overlay"] for tile in evidence["tiles"]))
        with self.assertRaisesRegex(ValueError, "original review evidence"):
            tools.extract(self.store, self.task, {"corrections": [{
                "type": "unresolved_group", "group": group_id,
                "reason": "comparison only", "review_ref": evidence["meta"]["review_ref"],
            }]})

    def test_low_resolution_evidence_cannot_close_issues(self):
        group_id = self.result["review"]["groups_ready"][0]
        with patch("pv_topology.tools.review.REVIEW_IMAGE_BUDGET", 32):
            evidence = tools.review_evidence(self.store, self.task, [group_id], "original")
        self.assertTrue(evidence["tiles"])
        self.assertTrue(all(tile["meta"]["overview"] for tile in evidence["tiles"]))
        with self.assertRaisesRegex(ValueError, "low-resolution overview|non-overlay original"):
            tools.extract(self.store, self.task, {"corrections": [{
                "type": "unresolved_group", "group": group_id,
                "reason": "low resolution cannot close", "review_ref": evidence["meta"]["review_ref"],
            }]})

    def test_low_resolution_ref_does_not_reuse_or_overwrite_high_resolution_ref(self):
        group_id = self.result["review"]["groups_ready"][0]
        high = tools.review_evidence(self.store, self.task, [group_id], "original")
        high_ref = high["meta"]["review_ref"]
        with patch("pv_topology.tools.review.REVIEW_IMAGE_BUDGET", 32):
            low = tools.review_evidence(self.store, self.task, [group_id], "original")
        low_ref = low["meta"]["review_ref"]
        self.assertNotEqual(high_ref, low_ref)
        with self.assertRaisesRegex(ValueError, "low-resolution overview"):
            tools.extract(self.store, self.task, {"corrections": [{
                "type": "unresolved_group", "group": group_id,
                "reason": "low resolution cannot close", "review_ref": low_ref,
            }]})
        closed = tools.extract(self.store, self.task, {"corrections": [{
            "type": "unresolved_group", "group": group_id,
            "reason": "high resolution evidence", "review_ref": high_ref,
        }]})
        self.assertEqual(closed["status"], "completed_with_unresolved")

    def test_multiple_review_pages_accumulate_without_explicit_ref(self):
        directory = Path(self.temp.name) / "accumulate"
        directory.mkdir()
        issues_doc = {"issues": [
            {"issue_id": "i1", "type": "missing_mppt", "status": "open", "string_id": "S1",
             "source_ref": {"unit_id": "P1", "bbox": [0, 0, 10, 10], "coordinate_frame": "pdf_display_pt"}},
            {"issue_id": "i2", "type": "missing_terminal", "status": "open", "string_id": "S1",
             "source_ref": {"unit_id": "P1", "bbox": [20, 20, 30, 30], "coordinate_frame": "pdf_display_pt"}},
        ]}
        groups = review_workflow.build_review_groups(issues_doc)
        group_id = groups["groups"][0]["review_group_id"]
        refs = [item["source_ref"] for item in issues_doc["issues"]]
        ledger = {"units": [{"unit_id": "P1", "kind": "page", "source_ref": {"page": 1}}],
                  "views": [{"unit_id": "P1", "source_ref": ref, "full": False, "overlay": False}
                            for ref in refs]}
        for index, reference in enumerate(refs):
            review_workflow.save_review_view(directory, {
                "schema_version": 1, "task_id": "task-1", "review_ref": f"rv_{index:024d}",
                "review_group_ids": [group_id], "issues_digest": groups["issues_digest"],
                "mode": "original", "page": index + 1, "pages": 2, "tiles": [{"source_ref": reference}]})
        expanded = review_workflow.expand_review_group_corrections(
            directory, ledger, [{"type": "unresolved_group", "group": group_id,
                                 "reason": "reviewed all pages"}], issues_doc, task_id="task-1")
        self.assertEqual({item["issue_id"] for item in expanded}, {"i1", "i2"})
        self.assertTrue(all(len(item["checked_refs"]) == 2 for item in expanded))

    def test_review_group_coverage_matches_formal_evidence(self):
        directory = Path(self.temp.name) / "coverage"
        directory.mkdir()
        issue_refs = [
            {"unit_id": "P1", "bbox": [index * 20, 0, index * 20 + 10, 10],
             "coordinate_frame": "pdf_display_pt"} for index in range(5)
        ]
        issue = {"issue_id": "i1", "type": "original_path_review", "status": "open", "string_id": "S1",
                 "source_ref": issue_refs[0], "source_refs": issue_refs}
        issues_doc = {"issues": [issue]}
        document = review_workflow.build_review_groups(issues_doc)
        group_id = document["groups"][0]["review_group_id"]
        ledger = {"units": [{"unit_id": "P1", "kind": "page", "source_ref": {"page": 1}}], "views": []}
        refs = []
        for reference in issue_refs[:4]:
            reviewed = {**reference, "source_id": "main", "page": 1}
            refs.append(reviewed)
            ledger["views"].append({"unit_id": "P1", "source_ref": reviewed,
                                    "full": False, "overlay": False})
        review_workflow.save_review_view(directory, {
            "schema_version": 1, "task_id": "task-1", "review_ref": "rv_" + "1" * 24,
            "review_group_ids": [group_id], "issues_digest": document["issues_digest"],
            "mode": "original", "page": 1, "pages": 2,
            "tiles": [{"source_ref": reference} for reference in refs]})
        page = review_workflow.review_groups_page(
            document, 1, 10, directory=directory, ledger=ledger, task_id="task-1", issues=issues_doc["issues"])
        group = page["groups"][0]
        self.assertEqual((group["fully_reviewed"], group["partially_reviewed"]), (0, 1))
        self.assertEqual((group["required_evidence"], group["covered_evidence"], group["missing_evidence"]), (5, 4, 1))
        self.assertFalse(group["ready_for_decision"])
        self.assertEqual(group["missing_issue_ids"], ["i1"])
        extra = {**issue_refs[4], "source_id": "main", "page": 1}
        ledger["views"].append({"unit_id": "P1", "source_ref": extra, "full": False, "overlay": False})
        review_workflow.save_review_view(directory, {
            "schema_version": 1, "task_id": "task-1", "review_ref": "rv_" + "2" * 24,
            "review_group_ids": [group_id], "issues_digest": document["issues_digest"],
            "mode": "original", "page": 2, "pages": 2, "tiles": [{"source_ref": extra}]})
        complete = review_workflow.review_groups_page(
            document, 1, 10, directory=directory, ledger=ledger, task_id="task-1", issues=issues_doc["issues"])
        group = complete["groups"][0]
        self.assertTrue(group["ready_for_decision"])
        self.assertEqual((group["fully_reviewed"], group["partially_reviewed"], group["missing_evidence"]), (1, 0, 0))
        self.assertEqual(group["missing_issue_ids"], [])

    def test_review_group_ready_requires_defer_permission(self):
        directory = Path(self.temp.name) / "defer"
        directory.mkdir()
        reference = {"unit_id": "P1", "bbox": [0, 0, 10, 10], "coordinate_frame": "pdf_display_pt",
                     "source_id": "main", "page": 1}
        issue = {"issue_id": "i1", "type": "original_order_conflict", "status": "open",
                 "can_defer": False, "string_id": "S1", "source_ref": reference}
        issues_doc = {"issues": [issue]}
        document = review_workflow.build_review_groups(issues_doc)
        group_id = document["groups"][0]["review_group_id"]
        ledger = {"units": [{"unit_id": "P1", "kind": "page", "source_ref": {"page": 1}}],
                  "views": [{"unit_id": "P1", "source_ref": reference, "full": False, "overlay": False}]}
        review_workflow.save_review_view(directory, {
            "schema_version": 1, "task_id": "task-1", "review_ref": "rv_" + "3" * 24,
            "review_group_ids": [group_id], "issues_digest": document["issues_digest"],
            "mode": "original", "page": 1, "pages": 1, "tiles": [{"source_ref": reference}]})
        page = review_workflow.review_groups_page(
            document, 1, 10, directory=directory, ledger=ledger, task_id="task-1", issues=issues_doc["issues"])
        group = page["groups"][0]
        self.assertTrue(group["evidence_complete"])
        self.assertFalse(group["can_defer"])
        self.assertTrue(group["blocking"])
        self.assertFalse(group["ready_for_decision"])
        self.assertEqual(group["required_action"], "correction")

    def test_review_groups_role_pages_through_operations(self):
        from pv_topology.interfaces import operations

        token = operations.bound_store.set(self.store)
        try:
            page = operations.read_artifact(self.task, role="review_groups", page=1)
        finally:
            operations.bound_store.reset(token)
        self.assertEqual(page["page"], 1)
        self.assertIn("groups", page)
        self.assertIn("blocking", page["groups"][0])

    def test_review_ref_becomes_stale_when_issues_change(self):
        group_id = self.result["review"]["groups_ready"][0]
        evidence = tools.review_evidence(self.store, self.task, [group_id], "original")
        review_ref = evidence["meta"]["review_ref"]
        # Change the issue document by closing only one group through the normal path.
        store_issues = tools.read_artifact(self.store, self.task, "issues")
        self.assertTrue(store_issues["issues"])
        record = review_workflow.load_review_view(self.store.task_directory(self.task), review_ref)
        record["issues_digest"] = "stale"
        review_workflow.save_review_view(self.store.task_directory(self.task), record)
        with self.assertRaisesRegex(ValueError, "review_ref is stale"):
            tools.extract(self.store, self.task, {"corrections": [{
                "type": "unresolved_group", "group": group_id,
                "reason": "stale evidence", "review_ref": review_ref,
            }]})


if __name__ == "__main__":
    unittest.main()


def test_duplicate_printed_number_cannot_rejoin_isolated_routes():
    doc = {"issues": [
        issue("a", "cross_page_review", reason="system_label_counts", string_ids=["S01@a", "S01@b"]),
        issue("b", "duplicate_label", string_id="S01@a", original_string_id="S01"),
        issue("c", "missing_inverter", string_id="S01@b"),
        issue("d", "duplicate_label", string_id="S01@other", original_string_id="S01"),
        issue("e", "repeated_string", original_string_id="S01"),
    ]}
    groups = review_workflow.build_review_groups(doc)["groups"]
    assert sorted(sorted(m["issue_id"] for m in g["members"]) for g in groups) == [["a", "b", "c"], ["d"], ["e"]]
