import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pymupdf

from pv_topology import tools
from pv_topology.workflow import repair as repair_workflow
from test_minimal_pipeline import view_and_classify, wiring_config


def three_module_pdf(path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=140, height=90)
        for x in (32, 60, 88):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (116, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(3)", fontsize=8)
        doc.save(path)


def two_string_pdf(path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=280, height=90)
        for start, label in ((0, "Q1-01(3)"), (130, "Q2-01(3)")):
            for x in (32, 60, 88):
                x += start
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((25 + start, 45), (116 + start, 45), color=(0, .5, 0), width=.65)
            page.insert_text((34 + start, 41), label, fontsize=8)
        doc.save(path)


def two_string_manifest():
    modules = []
    for index, start in enumerate((0, 130)):
        for i, x in enumerate((32, 60, 88)):
            x += start
            modules.append({"module_id": f"R{index}M{i}", "bbox": [x, 40, x + 20, 50]})
    return {
        "source": {"name": "two.pdf", "coordinate_frame": "drawing_xy"},
        "inventory": {"type": "explicit", "modules": modules},
        "labels": [{"string_id": "Q1-01", "group_id": "Q1", "expected_count": 3, "label_text": "Q1-01(3)"},
                   {"string_id": "Q2-01", "group_id": "Q2", "expected_count": 3, "label_text": "Q2-01(3)"}],
        "routes": [{"string_id": "Q1-01", "status": "traced",
                    "ordered_module_ids": ["R0M0", "R0M2", "R0M1"]},
                   {"string_id": "Q2-01", "status": "traced",
                    "ordered_module_ids": ["R1M0", "R1M2", "R1M1"]}],
        "unresolved": [],
    }


def manual_manifest(order=None):
    return {
        "source": {"name": "manual.pdf", "coordinate_frame": "drawing_xy",
                   "inverter_groups": [{"group_id": "Q1", "inverter_id": "INV-A"}]},
        "inventory": {"type": "explicit", "modules": [
            {"module_id": "M1", "bbox": [32, 40, 52, 50]},
            {"module_id": "M2", "bbox": [60, 40, 80, 50]},
            {"module_id": "M3", "bbox": [88, 40, 108, 50]},
        ]},
        "labels": [{"string_id": "Q1-01", "group_id": "Q1", "expected_count": 3,
                    "label_text": "Q1-01(3)", "electrical_assignment": {"mppt": "MPPT1"}}],
        "routes": [{"string_id": "Q1-01", "status": "traced",
                    "ordered_module_ids": list(order or ["M1", "M3", "M2"])}],
        "unresolved": [],
    }


class AutoRepairTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = tools.TaskStore(self.root)
        three_module_pdf(self.root / "book.pdf")
        found = tools.discover(self.store, "book.pdf")
        self.task = found["task_id"]
        self.views = view_and_classify(self.store, self.task, {"P1": {"roles": ["wiring"], "decision": "extract"}})["view_refs"]

    def tearDown(self):
        self.temp.cleanup()

    def test_candidate_evaluation_uses_isolated_plan_copy(self):
        from pv_topology.tools.repairs import evaluate_corrections

        config = {"mode": "manual_pdf", "manifest": manual_manifest(),
                  "auto_repair": {"disable": True}}
        tools.extract(self.store, self.task, config)
        plan = tools.prepare_plan(self.store, self.task, config)
        observations = tools.measure_regions(plan)
        before_plan, before_observations = deepcopy(plan), deepcopy(observations)

        candidate, artifacts = evaluate_corrections(plan, observations, [])

        self.assertEqual(plan, before_plan)
        self.assertEqual(observations, before_observations)
        self.assertIsNone(plan.station)
        self.assertIsNotNone(candidate.station)
        self.assertIn("topology", artifacts)

    def test_unique_route_repair_is_adopted_and_persisted(self):
        base = tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manual_manifest(),
                                                     "auto_repair": {"disable": True}})
        self.assertEqual(base["status"], "needs_correction")
        self.assertTrue(any(item["type"] == "original_order_conflict"
                            for item in tools.read_artifact(self.store, self.task, "issues")["issues"]))
        repaired = tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manual_manifest()})
        self.assertEqual(repaired["automatic_repairs"]["accepted"], 1)
        record = repaired["automatic_repairs"]["records"][0]
        self.assertEqual(record["status"], "adopted")
        route = tools.read_artifact(self.store, self.task, "manifest")["routes"][0]
        self.assertEqual(route["ordered_module_ids"], ["M1", "M2", "M3"])
        corrections = tools.read_artifact(self.store, self.task, "corrections")["corrections"]
        self.assertEqual(corrections[0]["auto_repair"]["repair_id"], record["repair_id"])
        # Replaying with auto repair disabled still reads the persisted correction.
        replay = tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manual_manifest(),
                                                       "auto_repair": {"disable": True}})
        self.assertEqual(replay["automatic_repairs"]["reason"], "auto repair disabled")
        self.assertEqual(tools.read_artifact(self.store, self.task, "manifest")["routes"][0]["ordered_module_ids"],
                         ["M1", "M2", "M3"])

    def test_cold_replay_reuses_only_its_own_observations_across_repair(self):
        from pv_topology.tools import reverse, validation

        config = {"mode": "manual_pdf", "manifest": manual_manifest()}
        tools.extract(self.store, self.task, dict(config, auto_repair={"disable": True}))
        with (patch.object(reverse, "_observe", wraps=reverse._observe) as observe,
              patch.object(validation, "reverse_check", wraps=reverse.reverse_check) as recheck):
            result = tools.extract(self.store, self.task, config, use_cache=False)
            self.assertEqual(result["automatic_repairs"]["accepted"], 1)
            self.assertEqual(observe.call_count, 1)
            self.assertGreaterEqual(recheck.call_count, 2)
            tools.extract(self.store, self.task, config, use_cache=False)
            self.assertEqual(observe.call_count, 2)

    def test_agent_rejection_removes_repair_and_prevents_readoption(self):
        repaired = tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manual_manifest()})
        repair_id = repaired["automatic_repairs"]["records"][0]["repair_id"]
        rejected = tools.extract(self.store, self.task, {
            "mode": "manual_pdf", "manifest": manual_manifest(),
            "auto_repair": {"reject": [{"repair_id": repair_id,
                                           "reason": "Reviewed the original route and reject the auto change."}]},
        })
        self.assertEqual(tools.read_artifact(self.store, self.task, "manifest")["routes"][0]["ordered_module_ids"],
                         ["M1", "M3", "M2"])
        self.assertEqual(rejected["automatic_repairs"]["skipped"], 1)
        self.assertFalse(tools.read_artifact(self.store, self.task, "corrections")["corrections"])
        retry = tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manual_manifest()})
        self.assertEqual(retry["automatic_repairs"]["skipped"], 1)
        self.assertEqual(tools.read_artifact(self.store, self.task, "manifest")["routes"][0]["ordered_module_ids"],
                         ["M1", "M3", "M2"])

    def test_duplicate_member_repair_is_adopted_with_comparable_baseline(self):
        manifest = manual_manifest(["M1", "M1", "M2", "M3"])
        result = tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manifest})
        self.assertEqual(result["automatic_repairs"]["accepted"], 1)
        self.assertEqual(result["automatic_repairs"]["records"][0]["rule"],
                         "route_dedup_duplicate_member")
        route = tools.read_artifact(self.store, self.task, "manifest")["routes"][0]
        self.assertEqual(route["ordered_module_ids"], ["M1", "M2", "M3"])
        issues = tools.read_artifact(self.store, self.task, "issues")["issues"]
        self.assertFalse(any(item["type"] == "duplicate_member_in_route" for item in issues))


    def test_independent_repairs_are_combined(self):
        two_string_pdf(self.root / "two.pdf")
        found = tools.discover(self.store, "two.pdf")
        task = found["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": two_string_manifest(),
                                         "auto_repair": {"disable": True}})
        self.assertEqual([item["type"] for item in tools.read_artifact(self.store, task, "issues")["issues"]].count(
            "original_order_conflict"), 2)
        repaired = tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": two_string_manifest()})
        self.assertEqual(repaired["automatic_repairs"]["accepted"], 1)
        self.assertEqual(repaired["automatic_repairs"]["records"][0]["rule"], "combined_deterministic_repair")
        routes = tools.read_artifact(self.store, task, "manifest")["routes"]
        self.assertEqual({route["string_id"]: route["ordered_module_ids"] for route in routes}, {
            "Q1-01": ["R0M0", "R0M1", "R0M2"],
            "Q2-01": ["R1M0", "R1M1", "R1M2"],
        })
        corrections = tools.read_artifact(self.store, task, "corrections")["corrections"]
        self.assertEqual(len({item["auto_repair"]["repair_id"] for item in corrections}), 2)
        self.assertEqual(len({item["auto_repair"]["combined_repair_id"] for item in corrections}), 1)

    def test_failed_publish_does_not_persist_repair_state(self):
        manifest = manual_manifest()
        tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manifest,
                                             "auto_repair": {"disable": True}})
        directory = self.store.task_directory(self.task)
        original_replace = Path.replace

        def interrupt(path, target):
            if target == directory / "result" / "topology.json" and "previous" not in path.parts:
                raise OSError("interrupted publication")
            return original_replace(path, target)

        with patch.object(Path, "replace", new=interrupt):
            with self.assertRaises(OSError):
                tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manifest})
        self.assertFalse((directory / "repairs" / "state.json").exists())
        self.assertFalse(tools.read_artifact(self.store, self.task, "corrections")["corrections"])
        self.assertEqual(tools.read_artifact(self.store, self.task, "manifest")["routes"][0]["ordered_module_ids"],
                         ["M1", "M3", "M2"])
        repaired = tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manifest})
        self.assertEqual(repaired["automatic_repairs"]["accepted"], 1)
        self.assertEqual(tools.read_artifact(self.store, self.task, "manifest")["routes"][0]["ordered_module_ids"],
                         ["M1", "M2", "M3"])

    def test_rejection_is_atomic_when_extraction_fails(self):
        manifest = manual_manifest()
        repaired = tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manifest})
        repair_id = repaired["automatic_repairs"]["records"][0]["repair_id"]
        with self.assertRaisesRegex(ValueError, "Unsupported mode"):
            tools.extract(self.store, self.task, {
                "mode": "bad-mode", "auto_repair": {"reject": [
                    {"repair_id": repair_id, "reason": "reject after failed extraction"}]}})
        self.assertEqual(tools.read_artifact(self.store, self.task, "manifest")["routes"][0]["ordered_module_ids"],
                         ["M1", "M2", "M3"])
        corrections = tools.read_artifact(self.store, self.task, "corrections")["corrections"]
        self.assertEqual(len(corrections), 1)
        self.assertEqual(corrections[0]["auto_repair"]["repair_id"], repair_id)
        rejected = tools.extract(self.store, self.task, {
            "mode": "manual_pdf", "manifest": manifest,
            "auto_repair": {"reject": [{"repair_id": repair_id, "reason": "agent disagrees"}]}})
        self.assertEqual(tools.read_artifact(self.store, self.task, "manifest")["routes"][0]["ordered_module_ids"],
                         ["M1", "M3", "M2"])
        self.assertEqual(rejected["automatic_repairs"]["skipped"], 1)

    def test_repair_budget_skips_processed_candidates_before_limiting(self):
        from pv_topology.tools import repairs as repair_tools

        tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manual_manifest(),
                                             "auto_repair": {"disable": True}})
        plan = tools.prepare_plan(self.store, self.task)
        artifacts = {"issues": tools.read_artifact(self.store, self.task, "issues"),
                     "topology": tools.read_artifact(self.store, self.task, "topology"),
                     "manifest": tools.read_artifact(self.store, self.task, "manifest"),
                     "result": tools.read_artifact(self.store, self.task, "result")}
        directory = self.store.task_directory(self.task)
        specs = [{"rule": f"rule-{index}", "rule_version": 1,
                  "targets": [{"string_id": f"S{index}", "string_uid": f"su{index}"}],
                  "issue_ids": [f"i{index}"],
                  "corrections": [{"type": "route", "region_id": "R", "route_id": f"r{index}", "basis": "x"}]}
                 for index in range(9)]
        with patch.object(repair_tools.repair_workflow, "repair_candidates", return_value=specs), \
             patch.object(repair_tools.repair_workflow, "admissible", return_value=(False, "test", {}, {})), \
             patch.object(repair_tools, "evaluate_corrections", return_value=(plan, artifacts)):
            first_plan, first_artifacts, first, first_state = repair_tools.run_auto_repairs(
                self.store, self.task, directory, plan, None, artifacts)
            self.assertEqual((first["generated"], first["skipped"], first["eligible"]), (9, 0, 9))
            self.assertEqual((first["evaluated"], first["budget_limited"]), (8, 1))
            repair_workflow.save_repair_state(directory, first_state)
            second_plan, second_artifacts, second, second_state = repair_tools.run_auto_repairs(
                self.store, self.task, directory, plan, None, artifacts)
            self.assertEqual((second["generated"], second["skipped"], second["eligible"]), (9, 8, 1))
            self.assertEqual((second["evaluated"], second["budget_limited"]), (1, 0))

    def test_candidate_policy_protects_devices_connections_and_issue_transfer(self):
        base = {
            "result": {"status": "needs_correction", "reverse_check": {"conflict": 1, "supported": 0},
                       "topology_summary": {"module_count": 1, "string_count": 1, "assigned_module_count": 1}},
            "issues": {"issues": [
                {"issue_id": "i1", "type": "original_path_review", "status": "open", "string_id": "S1",
                 "unsupported_edges": [["M1", "M2"]]},
                {"issue_id": "i2", "type": "missing_label", "status": "open", "string_id": "S2"},
            ]},
            "topology": {
                "modules": {"M1": {"module_uid": "mu1", "string_id": "S1"}},
                "strings": [
                    {"string_uid": "su1", "string_id": "S1", "member_ids": ["M1"],
                     "evidence_status": {"edges": "unresolved"}},
                    {"string_uid": "su2", "string_id": "S2", "member_ids": [],
                     "evidence_status": {"edges": "unresolved"}},
                ],
                "devices": {"inverters": [{"uid": "inv1", "code": "INV-1", "usage_status": "unknown"}],
                            "mppts": [{"uid": "mppt1", "code": "M1", "usage_status": "unknown"}],
                            "terminals": [{"uid": "term1", "code": "T1", "usage_status": "unknown"}]},
                "relations": {
                    "string_connections": [
                        {"string_uid": "su1", "inverter": {
                            "status": "unresolved", "target_uid": None, "observed_code": None, "candidates": []},
                            "mppt": {"status": "unresolved", "target_uid": None, "observed_code": None, "candidates": []},
                            "terminal": {"status": "unresolved", "target_uid": None, "observed_code": None, "candidates": []}},
                        {"string_uid": "su2", "inverter": {
                            "status": "unresolved", "target_uid": None, "observed_code": None, "candidates": []},
                            "mppt": {"status": "unresolved", "target_uid": None, "observed_code": None, "candidates": []},
                            "terminal": {"status": "unresolved", "target_uid": None, "observed_code": None, "candidates": []}},
                    ],
                    "terminal_mppts": [{"uid": "tm1", "source_uid": "term1",
                                          "target": {"status": "confirmed", "target_uid": "mppt1",
                                                      "observed_code": "M1", "candidates": []}}],
                    "mppt_inverters": [{"uid": "mi1", "source_uid": "mppt1",
                                          "target": {"status": "confirmed", "target_uid": "inv1",
                                                      "observed_code": "INV-1", "candidates": []}}],
                    "series": [
                        {"string_uid": "su1", "module_uids": ["mu1", "mu2", "mu3"],
                         "ordered_module_uids": ["mu1", "mu2", "mu3"],
                         "edge_observations": [
                             {"module_uids": ["mu1", "mu2"], "evidence_uids": ["ev-1"]},
                             {"module_uids": ["mu2", "mu3"], "evidence_uids": ["ev-2"]}]},
                        {"string_uid": "su2", "module_uids": [], "ordered_module_uids": None,
                         "edge_observations": []},
                    ],
                },
            },
        }
        improved = deepcopy(base)
        improved["result"].update({"status": "completed_with_unresolved",
                                   "reverse_check": {"conflict": 0, "supported": 1}})
        improved["issues"]["issues"] = [{"issue_id": "i2", "type": "missing_label", "status": "open",
                                          "string_id": "S2"}]
        spec = {"targets": [{"string_uid": "su1", "string_id": "S1"}]}
        allowed, reason, _before, _after = repair_workflow.admissible(base, improved, spec)
        self.assertTrue(allowed, reason)
        missing_edge = deepcopy(improved)
        missing_edge["topology"]["relations"]["series"][0]["edge_observations"] = []
        allowed, reason, _before, _after = repair_workflow.admissible(base, missing_edge, spec)
        self.assertFalse(allowed)
        self.assertIn("series edges do not match", reason)
        missing_series = deepcopy(improved)
        missing_series["topology"]["relations"]["series"] = missing_series["topology"]["relations"]["series"][:1]
        allowed, reason, _before, _after = repair_workflow.admissible(base, missing_series, spec)
        self.assertFalse(allowed)
        self.assertIn("series coverage", reason)
        duplicate_series = deepcopy(improved)
        duplicate_series["topology"]["relations"]["series"].append(
            deepcopy(duplicate_series["topology"]["relations"]["series"][1]))
        allowed, reason, _before, _after = repair_workflow.admissible(base, duplicate_series, spec)
        self.assertFalse(allowed)
        self.assertIn("series coverage", reason)
        conflicting_edge = deepcopy(improved)
        conflicting_edge["topology"]["relations"]["series"][0]["unresolved_edges"] = [
            {"module_uids": ["mu1", "mu2"], "evidence_uids": ["ev-1"]}]
        allowed, reason, _before, _after = repair_workflow.admissible(base, conflicting_edge, spec)
        self.assertFalse(allowed)
        self.assertIn("confirmed and unresolved", reason)
        missing_parent = deepcopy(improved)
        missing_parent["topology"]["relations"]["terminal_mppts"] = []
        allowed, reason, _before, _after = repair_workflow.admissible(base, missing_parent, spec)
        self.assertFalse(allowed)
        self.assertIn("device parent coverage", reason)
        unresolved_outside = deepcopy(improved)
        unresolved_outside["topology"]["relations"]["series"][0]["unresolved_edges"] = [
            {"module_uids": ["mu1", "mu9"], "evidence_uids": ["ev-1"]}]
        allowed, reason, _before, _after = repair_workflow.admissible(base, unresolved_outside, spec)
        self.assertFalse(allowed)
        self.assertIn("outside string", reason)
        unresolved_same = deepcopy(improved)
        unresolved_same["topology"]["relations"]["series"][0]["unresolved_edges"] = [
            {"module_uids": ["mu1", "mu1"], "evidence_uids": ["ev-1"]}]
        allowed, reason, _before, _after = repair_workflow.admissible(base, unresolved_same, spec)
        self.assertFalse(allowed)
        self.assertIn("distinct modules", reason)
        confirmed_unresolved = deepcopy(improved)
        confirmed_unresolved["topology"]["relations"]["series"][0].update(
            order={"status": "confirmed"},
            unresolved_edges=[{"module_uids": ["mu1", "mu3"], "evidence_uids": ["ev-2"]}])
        allowed, reason, _before, _after = repair_workflow.admissible(base, confirmed_unresolved, spec)
        self.assertFalse(allowed)
        self.assertIn("confirmed series order cannot include unresolved edges", reason)
        base_unresolved = deepcopy(base)
        base_unresolved["topology"]["relations"]["series"][0]["unresolved_edges"] = [
            {"module_uids": ["mu1", "mu3"], "evidence_uids": ["ev-2"]}]
        unresolved_removed = deepcopy(improved)
        unresolved_removed["topology"]["relations"]["series"][0]["unresolved_edges"] = []
        allowed, reason, _before, _after = repair_workflow.admissible(base_unresolved, unresolved_removed, spec)
        self.assertFalse(allowed)
        self.assertIn("unresolved edges changed", reason)
        unresolved_promoted = deepcopy(improved)
        unresolved_promoted["topology"]["relations"]["series"][0].update(
            ordered_module_uids=["mu1", "mu3", "mu2"], edge_observations=[
                {"module_uids": ["mu1", "mu3"], "evidence_uids": ["ev-3"]},
                {"module_uids": ["mu3", "mu2"], "evidence_uids": ["ev-2"]}])
        allowed, reason, _before, _after = repair_workflow.admissible(base_unresolved, unresolved_promoted, spec)
        self.assertFalse(allowed)
        self.assertIn("promoted", reason)
        usage_changed = deepcopy(improved)
        usage_changed["topology"]["devices"]["inverters"][0]["usage_status"] = "used"
        allowed, reason, _before, _after = repair_workflow.admissible(base, usage_changed, spec)
        self.assertFalse(allowed)
        self.assertIn("device", reason)
        unsupported_edge = deepcopy(improved)
        unsupported_edge["topology"]["relations"]["series"][0]["edge_observations"][0]["evidence_uids"] = []
        allowed, reason, _before, _after = repair_workflow.admissible(base, unsupported_edge, spec)
        self.assertFalse(allowed)
        self.assertIn("retained series edge evidence", reason)
        new_unsupported = deepcopy(improved)
        new_unsupported["topology"]["relations"]["series"][0].update(
            module_uids=["mu1", "mu2", "mu3", "mu4"], ordered_module_uids=["mu1", "mu2", "mu3", "mu4"],
            edge_observations=[{"module_uids": ["mu1", "mu2"], "evidence_uids": ["ev-1"]},
                               {"module_uids": ["mu2", "mu3"], "evidence_uids": ["ev-2"]},
                               {"module_uids": ["mu3", "mu4"], "evidence_uids": []}])
        allowed, reason, _before, _after = repair_workflow.admissible(base, new_unsupported, spec)
        self.assertFalse(allowed)
        self.assertIn("lacks original support", reason)
        device_changed = deepcopy(improved)
        device_changed["topology"]["devices"]["terminals"].append({"uid": "term2", "code": "T2"})
        allowed, reason, _before, _after = repair_workflow.admissible(base, device_changed, spec)
        self.assertFalse(allowed)
        self.assertIn("device", reason)
        connection_removed = deepcopy(improved)
        connection_removed["topology"]["relations"]["string_connections"] = []
        allowed, reason, _before, _after = repair_workflow.admissible(base, connection_removed, spec)
        self.assertFalse(allowed)
        self.assertIn("connection", reason)
        confirmed = deepcopy(improved)
        confirmed["topology"]["relations"]["string_connections"][0]["terminal"].update(
            status="confirmed", target_uid="term1")
        allowed, reason, _before, _after = repair_workflow.admissible(base, confirmed, spec)
        self.assertFalse(allowed)
        self.assertIn("connection", reason)
        observations_removed = deepcopy(improved)
        observations_removed["topology"]["relations"]["series"][0]["edge_observations"] = []
        allowed, reason, _before, _after = repair_workflow.admissible(base, observations_removed, spec)
        self.assertFalse(allowed)
        self.assertIn("series edge", reason)
        duplicate_edge = deepcopy(improved)
        duplicate_edge["topology"]["relations"]["series"][0]["edge_observations"] *= 2
        allowed, reason, _before, _after = repair_workflow.admissible(base, duplicate_edge, spec)
        self.assertFalse(allowed)
        self.assertIn("duplicate edge", reason)
        evidence_moved = deepcopy(improved)
        evidence_moved["topology"]["relations"]["series"][0]["edge_observations"] = [
            {"module_uids": ["mu1", "mu2"], "evidence_uids": ["ev-3"]},
            {"module_uids": ["mu2", "mu3"], "evidence_uids": ["ev-1", "ev-2"]}]
        allowed, reason, _before, _after = repair_workflow.admissible(base, evidence_moved, spec)
        self.assertFalse(allowed)
        self.assertIn("retained series edge evidence", reason)
        transferred = deepcopy(improved)
        transferred["issues"]["issues"] = [
            {"issue_id": "i2", "type": "missing_label", "status": "open", "string_id": "S2"},
            {"issue_id": "i1", "type": "original_path_review", "status": "open", "string_id": "S1",
             "unsupported_edges": [["M2", "M3"]]}]
        allowed, reason, _before, _after = repair_workflow.admissible(base, transferred, {"targets": [
            {"string_uid": "su1"}, {"string_uid": "su2"}]})
        self.assertFalse(allowed)
        self.assertIn("hard issue", reason)
        order_base = deepcopy(base)
        order_base["issues"]["issues"] = [{"issue_id": "o1", "type": "original_order_conflict",
                                           "status": "open", "string_id": "S1",
                                           "observed_order": ["A", "B", "C", "D"]}]
        order_base["result"]["reverse_check"] = {"conflict": 1, "supported": 0}
        order_reversed = deepcopy(order_base)
        order_reversed["result"].update(status="completed_with_unresolved",
                                         reverse_check={"conflict": 0, "supported": 1})
        order_reversed["issues"]["issues"][0]["observed_order"] = ["D", "C", "B", "A"]
        self.assertTrue(repair_workflow.admissible(order_base, order_reversed, spec)[0])
        order_changed = deepcopy(order_reversed)
        order_changed["issues"]["issues"][0]["observed_order"] = ["A", "C", "B", "D"]
        allowed, reason, _before, _after = repair_workflow.admissible(order_base, order_changed, spec)
        self.assertFalse(allowed)
        self.assertIn("hard issue", reason)
        stable_base = deepcopy(base)
        stable_links = stable_base["topology"]["relations"]["string_connections"]
        stable_links[0]["connection_order"] = {
            "status": "confirmed", "value": 1, "evidence_uids": ["ev-1"]}
        stable_links[1]["connection_order"] = {
            "status": "confirmed", "value": 2, "evidence_uids": ["ev-1"]}
        evidence_only = deepcopy(improved)
        evidence_links = evidence_only["topology"]["relations"]["string_connections"]
        evidence_links[0]["connection_order"] = {
            "status": "confirmed", "value": 1, "evidence_uids": ["ev-2"]}
        evidence_links[1]["connection_order"] = {
            "status": "confirmed", "value": 2, "evidence_uids": ["ev-1"]}
        both = {"targets": [{"string_uid": "su1", "string_id": "S1"},
                             {"string_uid": "su2", "string_id": "S2"}]}
        allowed, reason, _before, _after = repair_workflow.admissible(stable_base, evidence_only, both)
        self.assertTrue(allowed, reason)
        swapped = deepcopy(evidence_only)
        swapped_links = swapped["topology"]["relations"]["string_connections"]
        swapped_links[0]["connection_order"]["value"] = 2
        swapped_links[1]["connection_order"]["value"] = 1
        allowed, reason, _before, _after = repair_workflow.admissible(stable_base, swapped, both)
        self.assertFalse(allowed)
        self.assertIn("connection order", reason)

    def test_multi_string_duplicate_repair_restores_other_series(self):
        two_string_pdf(self.root / "two.pdf")
        pair = tools.discover(self.store, "two.pdf")
        task = pair["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        manifest = two_string_manifest()
        manifest["routes"][0]["ordered_module_ids"] = ["R0M0", "R0M0", "R0M1", "R0M2"]
        manifest["routes"][1]["ordered_module_ids"] = ["R1M0", "R1M1", "R1M2"]
        result = tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest})
        self.assertEqual(result["automatic_repairs"]["accepted"], 1)
        routes = {route["string_id"]: route["ordered_module_ids"]
                  for route in tools.read_artifact(self.store, task, "manifest")["routes"]}
        self.assertEqual(routes["Q1-01"], ["R0M0", "R0M1", "R0M2"])
        self.assertEqual(routes["Q2-01"], ["R1M0", "R1M1", "R1M2"])
        topology = tools.read_artifact(self.store, task, "topology")
        self.assertIn("relations", topology)
        self.assertEqual(sorted(row["string_uid"] for row in topology["relations"]["series"]),
                         sorted(string["string_uid"] for string in topology["strings"]))

    def test_two_structural_repairs_are_combined_before_individual_evaluation(self):
        two_string_pdf(self.root / "two.pdf")
        task = tools.discover(self.store, "two.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        manifest = two_string_manifest()
        manifest["routes"][0]["ordered_module_ids"] = ["R0M0", "R0M0", "R0M1", "R0M2"]
        manifest["routes"][1]["ordered_module_ids"] = ["R1M0", "R1M0", "R1M1", "R1M2"]
        result = tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest})
        self.assertEqual(result["automatic_repairs"]["accepted"], 1)
        self.assertEqual(result["automatic_repairs"]["combined_evaluations"], 1)
        record = result["automatic_repairs"]["records"][0]
        self.assertEqual(record["rule"], "combined_deterministic_repair")
        self.assertEqual(len(record["component_repair_ids"]), 2)
        routes = {route["string_id"]: route["ordered_module_ids"]
                  for route in tools.read_artifact(self.store, task, "manifest")["routes"]}
        self.assertEqual(routes["Q1-01"], ["R0M0", "R0M1", "R0M2"])
        self.assertEqual(routes["Q2-01"], ["R1M0", "R1M1", "R1M2"])

    def test_nine_structural_repairs_are_combined_beyond_individual_budget(self):
        with pymupdf.open() as doc:
            page = doc.new_page(width=9 * 130, height=90)
            for index in range(9):
                start = index * 130
                for x in (32, 60, 88):
                    x += start
                    page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
                page.draw_line((25 + start, 45), (116 + start, 45), color=(0, .5, 0), width=.65)
                page.insert_text((34 + start, 41), f"Q{index + 1}-01(3)", fontsize=8)
            doc.save(self.root / "nine.pdf")
        task = tools.discover(self.store, "nine.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        modules, labels, routes = [], [], []
        for index in range(9):
            start = index * 130
            ids = []
            for offset, x in enumerate((32, 60, 88)):
                x += start
                module_id = f"R{index}M{offset}"
                ids.append(module_id)
                modules.append({"module_id": module_id, "bbox": [x, 40, x + 20, 50]})
            labels.append({"string_id": f"Q{index + 1}-01", "group_id": f"Q{index + 1}",
                           "expected_count": 3, "label_text": f"Q{index + 1}-01(3)"})
            routes.append({"string_id": f"Q{index + 1}-01", "status": "traced",
                           "ordered_module_ids": [ids[0], ids[0], ids[1], ids[2]]})
        manifest = {"source": {"name": "nine.pdf", "coordinate_frame": "drawing_xy"},
                    "inventory": {"type": "explicit", "modules": modules},
                    "labels": labels, "routes": routes, "unresolved": []}
        result = tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest})
        summary = result["automatic_repairs"]
        self.assertEqual((summary["accepted"], summary["combined_evaluations"], summary["evaluated"]), (1, 1, 0))
        self.assertEqual(summary["budget_limited"], 1)
        self.assertEqual(len(summary["records"][0]["component_repair_ids"]), 9)
        routes_after = tools.read_artifact(self.store, task, "manifest")["routes"]
        self.assertTrue(all(route["ordered_module_ids"] == [f"R{index}M0", f"R{index}M1", f"R{index}M2"]
                            for index, route in enumerate(routes_after)))

    def test_component_rejection_removes_only_that_route(self):
        two_string_pdf(self.root / "two.pdf")
        task = tools.discover(self.store, "two.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        manifest = two_string_manifest()
        tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest,
                                         "auto_repair": {"disable": True}})
        original = {route["string_id"]: route["ordered_module_ids"]
                    for route in tools.read_artifact(self.store, task, "manifest")["routes"]}
        repaired = tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest})
        combined = repaired["automatic_repairs"]["records"][0]
        combined_id = combined["repair_id"]
        rejected_component = combined["component_repair_ids"][0]
        corrected_routes = {route["string_id"]: route["ordered_module_ids"]
                            for route in tools.read_artifact(self.store, task, "manifest")["routes"]}
        corrections = tools.read_artifact(self.store, task, "corrections")["corrections"]
        rejected_correction = next(item for item in corrections
                                   if item["auto_repair"]["repair_id"] == rejected_component)
        route_ids = {route["route_id"]: route["string_id"]
                     for route in tools.read_artifact(self.store, task, "manifest")["routes"]}
        rejected_string = route_ids[rejected_correction["route_id"]]
        other_string = next(key for key in original if key != rejected_string)
        rejected = tools.extract(self.store, task, {
            "mode": "manual_pdf", "manifest": manifest,
            "auto_repair": {"reject": [{"repair_id": rejected_component, "reason": "agent rejects one route"}]},
        })
        self.assertEqual(rejected["automatic_repairs"]["accepted"], 0)
        routes_after = {route["string_id"]: route["ordered_module_ids"]
                        for route in tools.read_artifact(self.store, task, "manifest")["routes"]}
        self.assertEqual(routes_after[rejected_string], original[rejected_string])
        self.assertEqual(routes_after[other_string], corrected_routes[other_string])
        remaining = tools.read_artifact(self.store, task, "corrections")["corrections"]
        self.assertEqual(len(remaining), 1)
        self.assertNotEqual(remaining[0]["auto_repair"]["repair_id"], rejected_component)
        self.assertEqual(remaining[0]["auto_repair"]["combined_repair_id"], combined_id)
        state = json.loads((self.store.task_directory(task) / "repairs/state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["repairs"][rejected_component]["status"], "rejected")
        self.assertEqual(state["repairs"][combined_id]["status"], "blocked")

    def test_batch_rejection_audit_is_order_independent(self):
        def prepare(name):
            path = self.root / f"{name}.pdf"
            two_string_pdf(path)
            task = tools.discover(self.store, path.name)["task_id"]
            view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
            manifest = two_string_manifest()
            tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest,
                                             "auto_repair": {"disable": True}})
            original = {route["string_id"]: route["ordered_module_ids"]
                        for route in tools.read_artifact(self.store, task, "manifest")["routes"]}
            repaired = tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest})
            record = repaired["automatic_repairs"]["records"][0]
            return task, manifest, original, record["repair_id"], record["component_repair_ids"]

        for order in ("combined-first", "component-first"):
            task, manifest, original, combined_id, components = prepare(order)
            rejection_ids = [combined_id, components[0]] if order == "combined-first" else [components[0], combined_id]
            rejected = tools.extract(self.store, task, {
                "mode": "manual_pdf", "manifest": manifest,
                "auto_repair": {"reject": [{"repair_id": repair_id, "reason": "agent rejection"}
                                              for repair_id in rejection_ids]},
            })
            self.assertEqual(rejected["automatic_repairs"]["accepted"], 0)
            self.assertEqual(tools.read_artifact(self.store, task, "corrections")["corrections"], [])
            routes = {route["string_id"]: route["ordered_module_ids"]
                      for route in tools.read_artifact(self.store, task, "manifest")["routes"]}
            self.assertEqual(routes, original)
            state = json.loads((self.store.task_directory(task) / "repairs/state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["repairs"][combined_id]["status"], "rejected")

        task, manifest, original, combined_id, components = prepare("components-first")
        for component in components:
            tools.extract(self.store, task, {
                "mode": "manual_pdf", "manifest": manifest,
                "auto_repair": {"reject": [{"repair_id": component, "reason": "agent rejection"}]},
            })
        state = json.loads((self.store.task_directory(task) / "repairs/state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["repairs"][combined_id]["status"], "rejected")
        self.assertEqual(tools.read_artifact(self.store, task, "corrections")["corrections"], [])

    def test_failed_combination_is_not_recomputed_in_same_call(self):
        two_string_pdf(self.root / "twice.pdf")
        task = tools.discover(self.store, "twice.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        manifest = two_string_manifest()
        tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest,
                                         "auto_repair": {"disable": True}})
        original_admissible = repair_workflow.admissible

        def fault(base, candidate, spec, **kwargs):
            if spec.get("rule") == "combined_deterministic_repair":
                return False, "fault-injected combination failure", {}, {}
            return original_admissible(base, candidate, spec, **kwargs)

        with patch.object(repair_workflow, "admissible", side_effect=fault):
            repaired = tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest})
        summary = repaired["automatic_repairs"]
        self.assertEqual(summary["combined_evaluations"], 1)
        self.assertEqual(summary["evaluated"], 2)
        self.assertEqual(summary["needs_review"], 2)
        self.assertEqual(summary["accepted"], 0)

    def test_short_route_break_is_spliced_from_original_path(self):
        manifest = manual_manifest(["M1", "M3"])
        result = tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manifest})
        self.assertEqual(result["automatic_repairs"]["accepted"], 1)
        record = result["automatic_repairs"]["records"][0]
        self.assertEqual(record["rule"], "route_splice_from_original_path")
        route = tools.read_artifact(self.store, self.task, "manifest")["routes"][0]
        self.assertEqual(route["ordered_module_ids"], ["M1", "M2", "M3"])
        topology = tools.read_artifact(self.store, self.task, "topology")
        self.assertEqual(topology["summary"]["assigned_module_count"], 3)
        self.assertFalse(any(item["type"] == "original_order_conflict"
                             for item in tools.read_artifact(self.store, self.task, "issues")["issues"]))

    def test_access_table_swapped_columns_are_recalibrated_from_pdf_reader(self):
        with pymupdf.open() as doc:
            page = doc.new_page(width=420, height=90)
            for start, label in ((0, "Q1-01(3)"), (130, "Q1-02(3)")):
                for x in (32, 60, 88):
                    x += start
                    page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
                page.draw_line((25 + start, 45), (116 + start, 45), color=(0, .5, 0), width=.65)
                page.insert_text((34 + start, 41), label, fontsize=8)
            for text, x, y in (("直流配置表", 280, 8), ("Q1", 290, 15),
                               ("MPPT编号", 280, 20), ("MPPT端子编号", 280, 28),
                               ("组串编号", 280, 36), ("组串块数", 280, 44),
                               ("1", 335, 20), ("MPPT1", 327, 28), ("01", 335, 36), ("3", 335, 44),
                               ("MPPT编号", 280, 52), ("MPPT端子编号", 280, 60),
                               ("组串编号", 280, 68), ("组串块数", 280, 76),
                               ("2", 335, 52), ("MPPT2", 327, 60), ("02", 335, 68), ("3", 335, 76)):
                page.insert_text((x, y), text, fontsize=6, fontname="china-s")
            for text in ("1", "2"):
                cell = next(word for word in page.get_text("words") if word[4] == text and word[0] > 320)
                centre = (cell[1] + cell[3]) / 2
                for x in (cell[0] - 3, cell[2] + 3):
                    page.draw_rect(pymupdf.Rect(x, centre - 2, x + 0.2, centre + 2), fill=(0, 0, 0), color=None)
            doc.save(self.root / "access_swapped.pdf")
        task = tools.discover(self.store, "access_swapped.pdf")["task_id"]
        view_and_classify(self.store, task, {
            "P1": {"roles": ["wiring", "access"], "decision": "extract", "reason": "access table",
                   "access": {"title": "直流配置表", "data_x_bounds_pt": [280, 410],
                              "row_tolerance_pt": 6, "column_tolerance_pt": 8,
                              "inverter_id_pattern": r"Q[0-9]+"}}})
        manifest = {
            "source": {"name": "access_swapped.pdf", "coordinate_frame": "drawing_xy"},
            "inventory": {"type": "explicit", "modules": [
                {"module_id": f"R{index}M{offset}",
                 "bbox": [32 + start + 24 * offset, 40, 52 + start + 24 * offset, 50]}
                for index, start in enumerate((0, 130)) for offset in range(3)]},
            "labels": [
                {"string_id": "Q1-01", "group_id": "Q1", "expected_count": 3, "label_text": "Q1-01(3)"},
                {"string_id": "Q1-02", "group_id": "Q1", "expected_count": 3, "label_text": "Q1-02(3)"}],
            "routes": [
                {"string_id": "Q1-01", "status": "traced",
                 "ordered_module_ids": ["R0M0", "R0M1", "R0M2"]},
                {"string_id": "Q1-02", "status": "traced",
                 "ordered_module_ids": ["R1M0", "R1M1", "R1M2"]}],
            "unresolved": []}
        config = {"mode": "manual_pdf", "manifest": manifest,
                  "calibration": {"access_tables": [{"page": 1, "row_tolerance_pt": 6,
                                                       "column_tolerance_pt": 8, "title": "直流配置表",
                                                       "inverter_id_pattern": r"Q[0-9]+"}]}}
        base = tools.extract(self.store, task, {**config, "auto_repair": {"disable": True}})
        self.assertEqual(base["status"], "needs_correction")
        base_topology = tools.read_artifact(self.store, task, "topology")
        self.assertEqual(base_topology["devices"]["mppts"], [])
        self.assertEqual(base_topology["devices"]["terminals"], [])
        issues = tools.read_artifact(self.store, task, "issues")["issues"]
        self.assertEqual([item["string_id"] for item in issues
                          if item["type"] == "access_column_mismatch"], ["Q1-01", "Q1-02"])
        base_labels = {label["string_id"]: label
                       for label in tools.read_artifact(self.store, task, "manifest")["labels"]}
        self.assertEqual((base_labels["Q1-01"]["mppt"], base_labels["Q1-01"]["mppt_status"]),
                         (None, "unresolved"))
        repaired = tools.extract(self.store, task, config)
        self.assertEqual(repaired["automatic_repairs"]["accepted"], 1)
        self.assertEqual(repaired["automatic_repairs"]["records"][0]["rule"],
                         "access_table_column_recalibrate")
        labels = {label["string_id"]: label
                  for label in tools.read_artifact(self.store, task, "manifest")["labels"]}
        self.assertEqual((labels["Q1-01"]["mppt"], labels["Q1-01"]["terminal"]), ("MPPT1", "1"))
        self.assertEqual((labels["Q1-02"]["mppt"], labels["Q1-02"]["terminal"]), ("MPPT2", "2"))
        topology = tools.read_artifact(self.store, task, "topology")
        self.assertEqual([(device["code"], device["usage_status"]) for device in topology["devices"]["mppts"]],
                         [("MPPT1", "used"), ("MPPT2", "used")])
        self.assertEqual([(device["code"], device["usage_status"]) for device in topology["devices"]["terminals"]],
                         [("1", "used"), ("2", "used")])
        self.assertFalse(any(item["type"] in {"access_column_mismatch", "access_table_conflict"}
                             for item in tools.read_artifact(self.store, task, "issues")["issues"]))
        repair_id = repaired["automatic_repairs"]["records"][0]["repair_id"]
        rejected = tools.extract(self.store, task, {
            **config, "auto_repair": {"reject": [{"repair_id": repair_id,
                                                      "reason": "agent rejects the auto calibration"}]}})
        self.assertEqual(rejected["automatic_repairs"]["accepted"], 0)
        rejected_topology = tools.read_artifact(self.store, task, "topology")
        self.assertEqual(rejected_topology["devices"]["mppts"], [])
        self.assertEqual(rejected_topology["devices"]["terminals"], [])
        rejected_labels = {label["string_id"]: label
                           for label in tools.read_artifact(self.store, task, "manifest")["labels"]}
        self.assertEqual((rejected_labels["Q1-01"]["mppt"], rejected_labels["Q1-01"]["mppt_status"]),
                         (None, "unresolved"))

    def test_two_short_route_breaks_are_combined(self):
        two_string_pdf(self.root / "two.pdf")
        task = tools.discover(self.store, "two.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        manifest = two_string_manifest()
        manifest["routes"][0]["ordered_module_ids"] = ["R0M0", "R0M2"]
        manifest["routes"][1]["ordered_module_ids"] = ["R1M0", "R1M2"]
        tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest,
                                         "auto_repair": {"disable": True}})
        repaired = tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest})
        self.assertEqual(repaired["automatic_repairs"]["accepted"], 1)
        self.assertEqual(repaired["automatic_repairs"]["combined_evaluations"], 1)
        self.assertEqual(repaired["automatic_repairs"]["records"][0]["rule"],
                         "combined_deterministic_repair")
        routes = {route["string_id"]: route["ordered_module_ids"]
                  for route in tools.read_artifact(self.store, task, "manifest")["routes"]}
        self.assertEqual(routes["Q1-01"], ["R0M0", "R0M1", "R0M2"])
        self.assertEqual(routes["Q2-01"], ["R1M0", "R1M1", "R1M2"])

    def test_access_column_repair_skips_agent_protected_row(self):
        plan = SimpleNamespace(revisions=None, changes=[
            {"type": "access_row", "region_id": "P1", "row_id": "R1", "mppt": "MPPT1",
             "basis": "agent reviewed the cell"}])
        artifacts = {
            "manifest": {"access_rows": [
                {"row_id": "R1", "region_id": "P1", "string_id": "S1", "mppt": "1",
                 "terminal": "MPPT1", "count": 3},
                {"row_id": "R2", "region_id": "P1", "string_id": "S2", "mppt": "2",
                 "terminal": "MPPT2", "count": 3}], "routes": []},
            "topology": {"modules": {}, "strings": []},
            "issues": {"issues": []}}
        candidates = repair_workflow.repair_candidates(plan, artifacts)
        self.assertFalse(any(candidate["rule"] == "access_table_column_recalibrate"
                             for candidate in candidates))
        single = deepcopy(artifacts)
        single["manifest"]["access_rows"] = single["manifest"]["access_rows"][:1]
        single_plan = SimpleNamespace(revisions=None, changes=[])
        single_candidates = repair_workflow.repair_candidates(single_plan, single)
        self.assertFalse(any(candidate["rule"] == "access_table_column_recalibrate"
                             for candidate in single_candidates))

    def test_access_repair_rejects_device_and_inverter_faults(self):
        base_manifest = {"access_rows": [{
            "row_id": "R1", "region_id": "P1", "string_id": "S1", "inverter_id": "INV-A",
            "mppt": "1", "terminal": "MPPT1", "count": 3}]}
        base_topology = {
            "strings": [{"string_id": "S1", "string_uid": "su1"}],
            "relations": {"string_connections": [{
                "string_uid": "su1", "inverter": {"status": "confirmed", "target_uid": "inv1",
                                                   "observed_code": "INV-A", "candidates": []},
                "mppt": {"status": "unresolved", "target_uid": None, "observed_code": None,
                         "candidates": []},
                "terminal": {"status": "unresolved", "target_uid": None, "observed_code": None,
                             "candidates": []}}],
                "terminal_mppts": [], "mppt_inverters": []},
            "devices": {"inverters": [{"uid": "inv1", "code": "INV-A", "original_code": "INV-A",
                                        "usage_status": "used"}], "mppts": [], "terminals": []}}
        base = {"manifest": base_manifest, "topology": base_topology}
        spec = {"targets": [{"kind": "access_row", "region_id": "P1", "row_id": "R1",
                             "string_id": "S1"}]}
        candidate = deepcopy(base)
        candidate["manifest"]["access_rows"][0].update(mppt="MPPT1", terminal="1")
        candidate["topology"]["relations"]["string_connections"][0]["mppt"].update(
            status="confirmed", observed_code="MPPT1")
        candidate["topology"]["relations"]["string_connections"][0]["terminal"].update(
            status="confirmed", observed_code="1")
        self.assertIsNone(repair_workflow._access_repair_problem(
            base, candidate, base_topology, candidate["topology"], {"su1"}, spec))
        wrong_usage = deepcopy(candidate)
        wrong_usage["topology"]["devices"]["inverters"][0]["usage_status"] = "unused"
        self.assertIn("inverter inventory", repair_workflow._access_repair_problem(
            base, wrong_usage, base_topology, wrong_usage["topology"], {"su1"}, spec))
        wrong_inverter = deepcopy(candidate)
        wrong_inverter["topology"]["relations"]["string_connections"][0]["inverter"].update(
            target_uid="inv2", observed_code="INV-B")
        self.assertIn("inverter connection", repair_workflow._access_repair_problem(
            base, wrong_inverter, base_topology, wrong_inverter["topology"], {"su1"}, spec))
        extra_device = deepcopy(candidate)
        extra_device["topology"]["devices"]["mppts"].append(
            {"uid": "m2", "code": "NEW", "original_code": "NEW", "usage_status": "unknown"})
        self.assertIn("device change not supported", repair_workflow._access_repair_problem(
            base, extra_device, base_topology, extra_device["topology"], {"su1"}, spec))

    def test_access_repair_rejects_cross_row_exchange(self):
        base_manifest = {"access_rows": [
            {"row_id": "R1", "region_id": "P1", "string_id": "S1", "mppt": "1",
             "terminal": "MPPT1", "count": 3},
            {"row_id": "R2", "region_id": "P1", "string_id": "S2", "mppt": "2",
             "terminal": "MPPT2", "count": 3}]}
        base_topology = {
            "strings": [{"string_id": "S1", "string_uid": "su1"},
                        {"string_id": "S2", "string_uid": "su2"}],
            "relations": {"string_connections": [
                {"string_uid": "su1", "inverter": {"status": "unresolved", "target_uid": None,
                                                   "observed_code": None, "candidates": []},
                 "mppt": {"status": "unresolved", "target_uid": None, "observed_code": None,
                          "candidates": []},
                 "terminal": {"status": "unresolved", "target_uid": None, "observed_code": None,
                              "candidates": []}},
                {"string_uid": "su2", "inverter": {"status": "unresolved", "target_uid": None,
                                                   "observed_code": None, "candidates": []},
                 "mppt": {"status": "unresolved", "target_uid": None, "observed_code": None,
                          "candidates": []},
                 "terminal": {"status": "unresolved", "target_uid": None, "observed_code": None,
                              "candidates": []}}],
                "terminal_mppts": [], "mppt_inverters": []},
            "devices": {"inverters": [], "mppts": [], "terminals": []}}
        base = {"manifest": base_manifest, "topology": base_topology}
        spec = {"targets": [
            {"kind": "access_row", "region_id": "P1", "row_id": "R1", "string_id": "S1"},
            {"kind": "access_row", "region_id": "P1", "row_id": "R2", "string_id": "S2"}]}
        candidate = deepcopy(base)
        for index, values in enumerate((("MPPT1", "1"), ("MPPT2", "2"))):
            connection = candidate["topology"]["relations"]["string_connections"][index]
            connection["mppt"].update(status="confirmed", observed_code=values[0])
            connection["terminal"].update(status="confirmed", observed_code=values[1])
        self.assertIsNone(repair_workflow._access_repair_problem(
            base, candidate, base_topology, candidate["topology"], {"su1", "su2"}, spec))
        swapped = deepcopy(candidate)
        for index, values in enumerate((("MPPT2", "2"), ("MPPT1", "1"))):
            connection = swapped["topology"]["relations"]["string_connections"][index]
            connection["mppt"].update(observed_code=values[0])
            connection["terminal"].update(observed_code=values[1])
        self.assertIn("not supported by base access row", repair_workflow._access_repair_problem(
            base, swapped, base_topology, swapped["topology"], {"su1", "su2"}, spec))
        swapped_fields = deepcopy(candidate)
        swapped_fields["topology"]["relations"]["string_connections"][0]["mppt"].update(
            observed_code="1")
        swapped_fields["topology"]["relations"]["string_connections"][0]["terminal"].update(
            observed_code="MPPT1")
        self.assertIn("target connection value not supported", repair_workflow._access_repair_problem(
            base, swapped_fields, base_topology, swapped_fields["topology"], {"su1", "su2"}, spec))

    def test_access_repair_rejects_wrong_device_parents(self):
        base_manifest = {"access_rows": [
            {"row_id": "R1", "region_id": "P1", "string_id": "S1", "inverter_id": "Q1",
             "mppt": "1", "terminal": "MPPT1", "count": 3},
            {"row_id": "R2", "region_id": "P1", "string_id": "S2", "inverter_id": "Q1",
             "mppt": "2", "terminal": "MPPT2", "count": 3}]}
        base_topology = {
            "strings": [{"string_id": "S1", "string_uid": "su1"},
                        {"string_id": "S2", "string_uid": "su2"}],
            "devices": {"inverters": [{"uid": "inv1", "code": "Q1", "original_code": "Q1",
                                        "usage_status": "used"}], "mppts": [], "terminals": []},
            "relations": {"string_connections": [
                {"string_uid": uid, "inverter": {"status": "confirmed", "target_uid": "inv1",
                                                "observed_code": "Q1", "candidates": []},
                 "mppt": {"status": "unresolved", "target_uid": None, "observed_code": None,
                          "candidates": []},
                 "terminal": {"status": "unresolved", "target_uid": None, "observed_code": None,
                              "candidates": []}} for uid in ("su1", "su2")],
                "terminal_mppts": [], "mppt_inverters": []}}
        base = {"manifest": base_manifest, "topology": base_topology}
        spec = {"targets": [
            {"kind": "access_row", "region_id": "P1", "row_id": "R1", "string_id": "S1"},
            {"kind": "access_row", "region_id": "P1", "row_id": "R2", "string_id": "S2"}]}
        candidate = deepcopy(base)
        candidate["manifest"]["access_rows"][0].update(mppt="MPPT1", terminal="1")
        candidate["manifest"]["access_rows"][1].update(mppt="MPPT2", terminal="2")
        candidate["topology"]["devices"]["mppts"] = [
            {"uid": "mppt1", "code": "MPPT1", "original_code": "MPPT1", "usage_status": "used"},
            {"uid": "mppt2", "code": "MPPT2", "original_code": "MPPT2", "usage_status": "used"}]
        candidate["topology"]["devices"]["terminals"] = [
            {"uid": "term1", "code": "1", "original_code": "1", "usage_status": "used"},
            {"uid": "term2", "code": "2", "original_code": "2", "usage_status": "used"}]
        candidate["topology"]["relations"]["mppt_inverters"] = [
            {"uid": "mi1", "source_uid": "mppt1", "target": {"status": "confirmed",
             "target_uid": "inv1", "observed_code": "Q1", "candidates": []}},
            {"uid": "mi2", "source_uid": "mppt2", "target": {"status": "confirmed",
             "target_uid": "inv1", "observed_code": "Q1", "candidates": []}}]
        candidate["topology"]["relations"]["terminal_mppts"] = [
            {"uid": "tm1", "source_uid": "term1", "target": {"status": "confirmed",
             "target_uid": "mppt1", "observed_code": "MPPT1", "candidates": []}},
            {"uid": "tm2", "source_uid": "term2", "target": {"status": "confirmed",
             "target_uid": "mppt2", "observed_code": "MPPT2", "candidates": []}}]
        for index, values in enumerate((("MPPT1", "mppt1", "1", "term1"),
                                        ("MPPT2", "mppt2", "2", "term2"))):
            connection = candidate["topology"]["relations"]["string_connections"][index]
            connection["mppt"].update(status="confirmed", target_uid=values[1], observed_code=values[0])
            connection["terminal"].update(status="confirmed", target_uid=values[3], observed_code=values[2])
        self.assertIsNone(repair_workflow._access_repair_problem(
            base, candidate, base_topology, candidate["topology"], {"su1", "su2"}, spec))
        wrong_parent = deepcopy(candidate)
        wrong_parent["topology"]["relations"]["terminal_mppts"][0]["target"].update(
            target_uid="mppt2", observed_code="MPPT2")
        wrong_parent["topology"]["relations"]["terminal_mppts"][1]["target"].update(
            target_uid="mppt1", observed_code="MPPT1")
        self.assertIn("terminal parent does not match", repair_workflow._access_repair_problem(
            base, wrong_parent, base_topology, wrong_parent["topology"], {"su1", "su2"}, spec))

    def test_access_repair_requires_complete_cell_locator(self):
        mppt_ref = {"source_id": "main", "unit_id": "P1", "page": 1,
                    "coordinate_frame": "pdf_display_pt", "bbox": [1, 2, 3, 4]}
        terminal_ref = {"source_id": "main", "unit_id": "P1", "page": 1,
                        "coordinate_frame": "pdf_display_pt", "bbox": [5, 6, 7, 8]}
        base_manifest = {"access_rows": [{
            "row_id": "R1", "region_id": "P1", "string_id": "S1", "mppt": "1",
            "terminal": "MPPT1", "count": 3,
            "mppt_source_ref": mppt_ref, "terminal_source_ref": terminal_ref}]}
        base_topology = {
            "strings": [{"string_id": "S1", "string_uid": "su1"}],
            "relations": {"string_connections": [{
                "string_uid": "su1", "inverter": {"status": "unresolved", "target_uid": None,
                                                   "observed_code": None, "candidates": []},
                "mppt": {"status": "unresolved", "target_uid": None, "observed_code": None,
                         "candidates": []},
                "terminal": {"status": "unresolved", "target_uid": None, "observed_code": None,
                             "candidates": []}}],
                "terminal_mppts": [], "mppt_inverters": []},
            "devices": {"inverters": [], "mppts": [], "terminals": []}}
        base = {"manifest": base_manifest, "topology": base_topology}
        spec = {"targets": [{"kind": "access_row", "region_id": "P1", "row_id": "R1",
                             "string_id": "S1"}]}
        candidate = deepcopy(base)
        candidate["manifest"]["access_rows"][0].update(mppt="MPPT1", terminal="1")
        connection = candidate["topology"]["relations"]["string_connections"][0]
        connection["mppt"].update(status="confirmed", observed_code="MPPT1")
        connection["terminal"].update(status="confirmed", observed_code="1")
        candidate["topology"]["connection_observations"] = [{
            "string_uid": "su1", "mppt_source_ref": terminal_ref, "terminal_source_ref": mppt_ref}]
        self.assertIsNone(repair_workflow._access_repair_problem(
            base, candidate, base_topology, candidate["topology"], {"su1"}, spec))
        injection = deepcopy(candidate)
        injection["topology"]["connection_observations"][0].pop("mppt_source_ref")
        self.assertIn("cell evidence missing", repair_workflow._access_repair_problem(
            base, injection, base_topology, injection["topology"], {"su1"}, spec))
        injection = deepcopy(candidate)
        injection["topology"]["connection_observations"][0]["terminal_source_ref"] = {
            "source_id": "main", "unit_id": "P1", "page": 1,
            "coordinate_frame": "pdf_display_pt"}
        self.assertIn("cell evidence changed", repair_workflow._access_repair_problem(
            base, injection, base_topology, injection["topology"], {"su1"}, spec))
        for field, value in (("page", 2), ("source_id", "ref"), ("unit_id", "P2")):
            injection = deepcopy(candidate)
            injection["topology"]["connection_observations"][0]["mppt_source_ref"] = {
                **terminal_ref, field: value}
            self.assertIn("cell evidence changed", repair_workflow._access_repair_problem(
                base, injection, base_topology, injection["topology"], {"su1"}, spec))

    def test_trailing_missing_component_is_compensated(self):
        manifest = manual_manifest(["M1", "M2"])
        base = tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manifest,
                                                     "auto_repair": {"disable": True}})
        self.assertEqual(base["status"], "needs_correction")
        self.assertTrue(any(item["type"] == "original_path_membership"
                            for item in tools.read_artifact(self.store, self.task, "issues")["issues"]))
        repaired = tools.extract(self.store, self.task, {"mode": "manual_pdf", "manifest": manifest})
        self.assertEqual(repaired["automatic_repairs"]["accepted"], 1)
        self.assertEqual(repaired["automatic_repairs"]["records"][0]["rule"],
                         "route_compensate_missing_member")
        route = tools.read_artifact(self.store, self.task, "manifest")["routes"][0]
        self.assertEqual(route["ordered_module_ids"], ["M1", "M2", "M3"])
        topology = tools.read_artifact(self.store, self.task, "topology")
        self.assertEqual(topology["summary"]["assigned_module_count"], 3)

    def test_shallow_terminal_uses_declared_count_to_separate_overshoot_from_short_route(self):
        with pymupdf.open() as doc:
            page = doc.new_page(width=100, height=80)
            for x in (32, 44, 56):
                page.draw_rect((x, 40, x + 10, 60), color=(.4, .4, .4), width=.4)
            page.draw_line((25, 50), (57, 50), color=(0, .5, 0), width=.65)
            doc.save(self.root / "shallow.pdf")
        task = tools.discover(self.store, "shallow.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})

        def manifest(declared):
            item = manual_manifest(["M1", "M2"])
            item["inventory"]["modules"] = [
                {"module_id": "M1", "bbox": [32, 40, 42, 60]},
                {"module_id": "M2", "bbox": [44, 40, 54, 60]},
                {"module_id": "M3", "bbox": [56, 40, 66, 60]},
            ]
            item["labels"][0].update(expected_count=declared, label_text=f"Q1-01({declared})")
            return item

        complete = tools.extract(self.store, task, {
            "mode": "manual_pdf", "manifest": manifest(2), "auto_repair": {"disable": True}})
        self.assertEqual(complete["reverse_check"]["membership_supported"], 1)
        issues = tools.read_artifact(self.store, task, "issues")["issues"]
        self.assertFalse(any(item["type"] in {"original_path_boundary", "original_path_membership"}
                             for item in issues))

        base = tools.extract(self.store, task, {
            "mode": "manual_pdf", "manifest": manifest(3), "auto_repair": {"disable": True}})
        self.assertEqual(base["status"], "needs_correction")
        membership = next(item for item in tools.read_artifact(self.store, task, "issues")["issues"]
                          if item["type"] == "original_path_membership")
        self.assertEqual(membership["observed_order"], ["M1", "M2", "M3"])
        repaired = tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest(3)})
        self.assertEqual(repaired["automatic_repairs"]["accepted"], 1)
        self.assertEqual(repaired["automatic_repairs"]["records"][0]["rule"],
                         "route_compensate_missing_member")
        route = tools.read_artifact(self.store, task, "manifest")["routes"][0]
        self.assertEqual(route["ordered_module_ids"], ["M1", "M2", "M3"])

    def test_label_route_rematch_uses_original_label(self):
        with pymupdf.open() as doc:
            page = doc.new_page(width=140, height=90)
            for x in (32, 60):
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
            page.insert_text((30, 54), "K7", fontsize=8)
            doc.save(self.root / "label_rematch.pdf")
        task = tools.discover(self.store, "label_rematch.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        config = wiring_config()
        config["parameters"]["view"]["label"] = {
            "style": "native_text", "id_pattern": r"(K[79])",
            "match_distance_pt": 4, "match_margin_pt": 4}
        tools.extract(self.store, task, {**config, "auto_repair": {"disable": True}})
        issues = tools.read_artifact(self.store, task, "issues")["issues"]
        label_issue = next(item for item in issues if item["type"] == "pdf_label_route_match")
        self.assertTrue(label_issue["candidate_paths"])
        repaired = tools.extract(self.store, task, config)
        self.assertEqual(repaired["automatic_repairs"]["accepted"], 1)
        self.assertEqual(repaired["automatic_repairs"]["records"][0]["rule"], "label_route_rematch")
        labels = tools.read_artifact(self.store, task, "manifest")["labels"]
        self.assertEqual([(label["string_id"], label["label_text"]) for label in labels], [("K7", "K7")])
        self.assertFalse(any(item["type"] == "pdf_label_route_match"
                             for item in tools.read_artifact(self.store, task, "issues")["issues"]))

    def test_competing_labels_are_not_auto_matched(self):
        for name, labels in (("order_ab", (("K7", 30), ("K9", 52))),
                             ("order_ba", (("K9", 30), ("K7", 52)))):
            path = self.root / f"{name}.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=140, height=90)
                for x in (32, 60):
                    page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
                page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
                for token, x in labels:
                    page.insert_text((x, 54), token, fontsize=8)
                doc.save(path)
            task = tools.discover(self.store, path.name)["task_id"]
            view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
            config = wiring_config()
            config["parameters"]["view"]["label"] = {
                "style": "native_text", "id_pattern": r"(K[79])",
                "match_distance_pt": 4, "match_margin_pt": 4}
            tools.extract(self.store, task, {**config, "auto_repair": {"disable": True}})
            repaired = tools.extract(self.store, task, config)
            self.assertEqual(repaired["automatic_repairs"]["accepted"], 0)
            self.assertEqual(repaired["automatic_repairs"]["generated"], 0)
            labels_after = tools.read_artifact(self.store, task, "manifest")["labels"]
            self.assertEqual([label.get("label_text") for label in labels_after], [None])
            issues = tools.read_artifact(self.store, task, "issues")["issues"]
            self.assertEqual(sorted(item["label_text"] for item in issues
                                    if item["type"] == "pdf_label_route_match"), ["K7", "K9"])

    def test_label_rematch_requires_readable_label_and_parsed_count(self):
        manifest = {
            "routes": [{"route_id": "R1", "string_id": "P1-wire",
                        "source_ref": {"page": 1, "region_id": "P1", "seqnos": [1],
                                       "coordinate_frame": "pdf_display_pt"},
                        "ordered_module_ids": ["M1", "M2"]}],
            "labels": [{"route_id": "R1", "string_id": "P1-wire", "region_id": "P1"}]}
        topology = {"strings": [{"string_id": "P1-wire", "string_uid": "su1", "route_id": "R1"}],
                    "modules": {}}
        paths = [{"member_count": 2, "page": 1, "region_id": "P1", "seqnos": [1],
                  "coordinate_frame": "pdf_display_pt"}]
        reference = {"source_id": "main", "unit_id": "P1", "region_id": "P1", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [30, 50, 40, 58]}

        def candidates(text, label_id="K7", declared=None):
            issue = {"issue_id": "i1", "type": "pdf_label_route_match", "status": "open",
                     "label_text": text, "candidate_string_id": label_id, "source_ref": reference,
                     "candidate_paths": paths}
            if declared is not None:
                issue["declared_count"] = declared
            artifacts = {"manifest": deepcopy(manifest), "topology": deepcopy(topology),
                         "issues": {"issues": [issue]}}
            return repair_workflow.repair_candidates(
                SimpleNamespace(revisions=None, changes=[]), artifacts)

        self.assertTrue(any(candidate["rule"] == "label_route_rematch"
                            for candidate in candidates("K7")))
        self.assertFalse(any(candidate["rule"] == "label_route_rematch"
                             for candidate in candidates("K7?")))
        self.assertFalse(any(candidate["rule"] == "label_route_rematch"
                             for candidate in candidates("K7(99)")))

    def test_multi_route_competing_label_blocks_both_routes(self):
        routes = []
        for index, route_id in enumerate(("R1", "R2"), 1):
            routes.append({"route_id": route_id, "string_id": f"P1-wire{index}",
                           "source_ref": {"page": 1, "region_id": "P1", "seqnos": [index],
                                          "coordinate_frame": "pdf_display_pt"},
                           "ordered_module_ids": [f"M{index}A", f"M{index}B"]})
        manifest = {
            "routes": routes,
            "labels": [{"route_id": "R1", "string_id": "P1-wire1", "region_id": "P1"},
                       {"route_id": "R2", "string_id": "P1-wire2", "region_id": "P1"}]}
        topology = {"strings": [
            {"string_id": "P1-wire1", "string_uid": "su1", "route_id": "R1"},
            {"string_id": "P1-wire2", "string_uid": "su2", "route_id": "R2"}], "modules": {}}
        paths = {
            "R1": {"member_count": 2, "page": 1, "region_id": "P1", "seqnos": [1],
                   "coordinate_frame": "pdf_display_pt"},
            "R2": {"member_count": 2, "page": 1, "region_id": "P1", "seqnos": [2],
                   "coordinate_frame": "pdf_display_pt"}}
        reference = {"source_id": "main", "unit_id": "P1", "region_id": "P1", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [30, 50, 40, 58]}
        for reversed_order in (False, True):
            issues = [
                {"issue_id": "i1", "type": "pdf_label_route_match", "status": "open",
                 "label_text": "K7", "candidate_string_id": "K7", "source_ref": reference,
                 "candidate_paths": [paths["R1"]]},
                {"issue_id": "i2", "type": "pdf_label_route_match", "status": "open",
                 "label_text": "K8", "candidate_string_id": "K8", "source_ref": reference,
                 "candidate_paths": [paths["R2"]]},
                {"issue_id": "i3", "type": "pdf_label_route_match", "status": "open",
                 "label_text": "K9", "candidate_string_id": "K9", "source_ref": reference,
                 "candidate_paths": [paths["R1"], paths["R2"]]}]
            if reversed_order:
                issues.reverse()
            artifacts = {"manifest": deepcopy(manifest), "topology": deepcopy(topology),
                         "issues": {"issues": issues}}
            candidates = repair_workflow.repair_candidates(
                SimpleNamespace(revisions=None, changes=[]), artifacts)
            self.assertFalse(any(candidate["rule"] == "label_route_rematch"
                                 for candidate in candidates))

    def test_duplicate_repair_with_explicit_device_inventory_is_adopted(self):
        manifest = manual_manifest(["M1", "M1", "M2", "M3"])
        manifest["labels"][0]["electrical_assignment"] = {"mppt": "MPPT1", "terminal": "1"}
        reference = self.views["P1"]
        config = {
            "mode": "manual_pdf", "manifest": manifest,
            "device_inventory": [
                {"kind": "inverter", "key": "i", "original_code": "INV-A", "source_ref": reference,
                 "basis": "visible inverter label"},
                {"kind": "mppt", "key": "m", "parent_key": "i", "original_code": "MPPT1",
                 "source_ref": reference, "basis": "visible MPPT label"},
                {"kind": "terminal", "key": "t", "parent_key": "m", "original_code": "1",
                 "usage_status": "used", "source_ref": reference, "basis": "visible terminal row"},
            ],
        }
        result = tools.extract(self.store, self.task, config)
        self.assertEqual(result["automatic_repairs"]["accepted"], 1)
        topology = tools.read_artifact(self.store, self.task, "topology")
        self.assertEqual([len(topology["devices"][level]) for level in ("inverters", "mppts", "terminals")],
                         [1, 1, 1])
        self.assertEqual(len(topology["relations"]["terminal_mppts"]), 1)
        self.assertEqual(len(topology["relations"]["mppt_inverters"]), 1)

    def test_same_code_devices_under_different_parents_are_traceable(self):
        manifest = manual_manifest(["M1", "M1", "M2", "M3"])
        manifest["labels"][0]["electrical_assignment"] = {"mppt": "MPPT1", "terminal": "1"}
        reference = self.views["P1"]
        inventory = []
        for suffix in ("A", "B"):
            inventory.extend([
                {"kind": "inverter", "key": f"inv{suffix}", "original_code": f"INV-{suffix}",
                 "usage_status": "used", "source_ref": reference, "basis": "visible inverter label"},
                {"kind": "mppt", "key": f"mppt{suffix}", "parent_key": f"inv{suffix}",
                 "original_code": "MPPT1", "usage_status": "used", "source_ref": reference,
                 "basis": "visible MPPT label"},
                {"kind": "terminal", "key": f"term{suffix}", "parent_key": f"mppt{suffix}",
                 "original_code": "1", "usage_status": "used" if suffix == "A" else "unused",
                 "source_ref": reference, "basis": "visible terminal row"},
            ])
        config = {"mode": "manual_pdf", "manifest": manifest, "device_inventory": inventory}
        result = tools.extract(self.store, self.task, config)
        self.assertEqual(result["automatic_repairs"]["accepted"], 1)
        topology = tools.read_artifact(self.store, self.task, "topology")
        self.assertEqual([len(topology["devices"][level]) for level in ("inverters", "mppts", "terminals")],
                         [2, 2, 2])
