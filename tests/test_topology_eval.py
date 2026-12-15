import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import pv_topology.evaluation.topology_eval as topology_eval
from pv_topology.evaluation.topology_eval import evaluate_topology


def predicted_topology(modules, strings, connections=None):
    module_records = {
        module_id: {"center": [x, y], "bbox": [x - 1, y - 1, x + 1, y + 1]}
        for module_id, (x, y) in modules.items()
    }
    return {
        "modules": module_records,
        "strings": strings,
        "electrical_topology": {"string_connections": connections or []},
    }


def predicted_string(string_id, members, ordered=None):
    ordered = list(members) if ordered is None else ordered
    return {
        "string_id": string_id,
        "member_ids": list(members),
        "ordered_module_ids": ordered,
        "edges": [list(pair) for pair in zip(ordered, ordered[1:])],
    }


def connection(string_id, inverter_id, mppt, terminal):
    return {"string_id": string_id, "inverter_id": inverter_id, "mppt": mppt, "terminal": terminal}


def truth_topology(modules, strings):
    return {"modules": modules, "strings": strings}


def truth_module(module_id, x, y):
    return {"id": module_id, "center": [x, y]}


def truth_string(string_id, module_ids, **fields):
    record = {"id": string_id, "module_ids": list(module_ids)}
    record.update(fields)
    return record


def perfect_case():
    predicted = predicted_topology(
        {"P1": (0.0, 0.0), "P2": (10.0, 0.0), "P3": (20.0, 0.0), "P4": (30.0, 0.0)},
        [predicted_string("A", ["P1", "P2"]), predicted_string("B", ["P3", "P4"])],
        [connection("A", "INV1", "MPPT1", "PV1"), connection("B", "INV1", "MPPT2", "PV2")],
    )
    truth = truth_topology(
        [truth_module("T1", 0.0, 0.0), truth_module("T2", 10.0, 0.0),
         truth_module("T3", 20.0, 0.0), truth_module("T4", 30.0, 0.0)],
        [truth_string("S1", ["T1", "T2"], inverter_id="INV1", mppt="MPPT1", terminal="PV1"),
         truth_string("S2", ["T3", "T4"], inverter_id="INV1", mppt="MPPT2", terminal="PV2")],
    )
    return predicted, truth


class EvaluateTopologyTest(unittest.TestCase):
    def test_perfect_topology_scores_one(self):
        predicted, truth = perfect_case()
        report = evaluate_topology(predicted, truth)
        self.assertEqual(report["modules"]["matched"], 4)
        self.assertEqual(report["modules"]["f1"], 1.0)
        self.assertEqual(report["strings"]["matched"], 2)
        self.assertEqual(report["strings"]["member_exact"], 2)
        self.assertEqual(report["strings"]["member_f1"], 1.0)
        self.assertEqual(report["strings"]["edge_correct"], 2)
        self.assertEqual(report["strings"]["edge_f1"], 1.0)
        self.assertEqual(report["fields"]["inverter_id"]["correct"], 2)
        self.assertEqual(report["fields"]["mppt"]["correct"], 2)
        self.assertEqual(report["fields"]["terminal"]["correct"], 2)
        self.assertEqual(report["electrical"]["unresolved_strings"], 0)

    def test_reversed_string_is_equivalent(self):
        predicted, truth = perfect_case()
        predicted["strings"][0] = predicted_string("A", ["P1", "P2"], ordered=["P2", "P1"])
        report = evaluate_topology(predicted, truth)
        self.assertEqual(report["strings"]["member_exact"], 2)
        self.assertEqual(report["strings"]["edge_correct"], 2)
        self.assertEqual(report["strings"]["edge_f1"], 1.0)

    def test_missing_and_extra_modules_are_reported(self):
        predicted, truth = perfect_case()
        del predicted["modules"]["P2"]
        predicted["modules"]["P5"] = {"center": [99.0, 99.0]}
        report = evaluate_topology(predicted, truth)
        self.assertEqual(report["modules"]["predicted"], 4)
        self.assertEqual(report["modules"]["truth"], 4)
        self.assertEqual(report["modules"]["matched"], 3)
        self.assertEqual(report["modules"]["precision"], 0.75)
        self.assertEqual(report["modules"]["recall"], 0.75)
        self.assertEqual(report["modules"]["unmatched_predicted"], ["P5"])
        self.assertEqual(report["modules"]["unmatched_truth"], ["T2"])
        self.assertEqual(report["modules"]["unknown_predicted_member_refs"], 1)
        self.assertEqual(report["strings"]["member_exact"], 1)
        self.assertEqual(report["strings"]["edge_correct"], 1)
        self.assertEqual(report["strings"]["edge_recall"], 0.5)

    def test_wrong_edge_reduces_edge_f1(self):
        predicted = predicted_topology(
            {"P1": (0.0, 0.0), "P2": (10.0, 0.0), "P3": (20.0, 0.0)},
            [{"string_id": "A", "member_ids": ["P1", "P2", "P3"],
              "ordered_module_ids": ["P1", "P2", "P3"],
              "edges": [["P1", "P3"], ["P3", "P2"]]}],
            [connection("A", "INV1", "MPPT1", "PV1")],
        )
        truth = truth_topology(
            [truth_module("T1", 0.0, 0.0), truth_module("T2", 10.0, 0.0), truth_module("T3", 20.0, 0.0)],
            [truth_string("S1", ["T1", "T2", "T3"], inverter_id="INV1", mppt="MPPT1", terminal="PV1")],
        )
        report = evaluate_topology(predicted, truth)
        self.assertEqual(report["strings"]["member_exact"], 1)
        self.assertEqual(report["strings"]["edge_correct"], 1)
        self.assertEqual(report["strings"]["edge_predicted"], 2)
        self.assertEqual(report["strings"]["edge_truth"], 2)
        self.assertEqual(report["strings"]["edge_f1"], 0.5)

    def test_field_accuracy_counts_correct_incorrect_and_missing(self):
        predicted = predicted_topology(
            {"P1": (0.0, 0.0), "P2": (10.0, 0.0), "P3": (20.0, 0.0)},
            [predicted_string("A", ["P1"]), predicted_string("B", ["P2"]), predicted_string("C", ["P3"])],
            [connection("A", "INV1", "MPPT1", "PV1"),
             connection("B", "INV9", "MPPT9", None),
             connection("C", None, None, None)],
        )
        truth = truth_topology(
            [truth_module("T1", 0.0, 0.0), truth_module("T2", 10.0, 0.0), truth_module("T3", 20.0, 0.0)],
            [truth_string("S1", ["T1"], inverter_id="INV1", mppt="MPPT1", terminal="PV1"),
             truth_string("S2", ["T2"], inverter_id="INV2", mppt="MPPT2", terminal="PV2"),
             truth_string("S3", ["T3"], inverter_id="INV3")],
        )
        report = evaluate_topology(predicted, truth)
        inverter = report["fields"]["inverter_id"]
        self.assertEqual((inverter["correct"], inverter["incorrect"], inverter["missing"]), (1, 1, 1))
        self.assertEqual(inverter["evaluated"], 3)
        self.assertAlmostEqual(inverter["accuracy"], 1 / 3)
        mppt = report["fields"]["mppt"]
        self.assertEqual((mppt["correct"], mppt["incorrect"], mppt["missing"]), (1, 1, 0))
        self.assertEqual(mppt["evaluated"], 2)
        terminal = report["fields"]["terminal"]
        self.assertEqual((terminal["correct"], terminal["incorrect"], terminal["missing"]), (1, 0, 1))
        self.assertEqual(terminal["evaluated"], 2)
        self.assertEqual(report["electrical"]["unresolved_strings"], 1)
        self.assertAlmostEqual(report["electrical"]["unresolved_ratio"], 1 / 3)

    def test_empty_books_are_zero_without_division_errors(self):
        report = evaluate_topology({"modules": {}, "strings": []}, {"modules": [], "strings": []})
        self.assertEqual(report["modules"]["matched"], 0)
        self.assertEqual(report["modules"]["precision"], 0.0)
        self.assertEqual(report["modules"]["recall"], 0.0)
        self.assertEqual(report["modules"]["f1"], 0.0)
        self.assertEqual(report["strings"]["member_f1"], 0.0)
        self.assertEqual(report["strings"]["edge_f1"], 0.0)
        self.assertEqual(report["fields"]["inverter_id"]["evaluated"], 0)
        self.assertEqual(report["fields"]["inverter_id"]["accuracy"], 0.0)
        self.assertEqual(report["electrical"]["unresolved_ratio"], 0.0)

        report = evaluate_topology({"modules": {}, "strings": []},
                                   truth_topology([truth_module("T1", 0.0, 0.0)], []))
        self.assertEqual(report["modules"]["recall"], 0.0)
        self.assertEqual(report["modules"]["unmatched_truth"], ["T1"])

    def test_explicit_module_map_overrides_geometry(self):
        predicted = predicted_topology({"P1": (1000.0, 1000.0)}, [], [])
        truth = truth_topology([truth_module("T1", 0.0, 0.0)], [])
        report = evaluate_topology(predicted, truth, module_map={"P1": "T1"})
        self.assertEqual(report["modules"]["matched"], 1)
        self.assertEqual(report["modules"]["f1"], 1.0)
        self.assertEqual(report["parameters"]["module_mapping"], "explicit")

        predicted = predicted_topology({"P1": (0.0, 0.0), "P2": (10.0, 0.0)}, [], [])
        truth = truth_topology([truth_module("T1", 0.0, 0.0), truth_module("T2", 10.0, 0.0)], [])
        report = evaluate_topology(predicted, truth, module_map={"P1": "T2"})
        self.assertEqual(report["modules"]["matched"], 1)
        self.assertEqual(report["modules"]["unmatched_predicted"], ["P2"])
        self.assertEqual(report["modules"]["unmatched_truth"], ["T1"])

    def test_duplicate_truth_modules_and_unknown_members_are_counted(self):
        predicted = predicted_topology(
            {"P1": (0.0, 0.0), "P2": (10.0, 0.0)},
            [predicted_string("A", ["P1", "P2", "P9"])],
            [],
        )
        truth = truth_topology(
            [truth_module("T1", 0.0, 0.0), truth_module("T1", 99.0, 99.0), truth_module("T2", 10.0, 0.0)],
            [truth_string("S1", ["T1", "T2", "T9"])],
        )
        report = evaluate_topology(predicted, truth)
        self.assertEqual(report["modules"]["truth"], 2)
        self.assertEqual(report["modules"]["duplicate_truth_ids"], ["T1"])
        self.assertEqual(report["modules"]["unknown_truth_member_refs"], 1)
        self.assertEqual(report["modules"]["unknown_predicted_member_refs"], 1)
        self.assertEqual(report["strings"]["member_exact"], 1)

    def test_cli_prints_json_report(self):
        predicted, truth = perfect_case()
        with tempfile.TemporaryDirectory() as directory:
            predicted_path = Path(directory) / "predicted.json"
            truth_path = Path(directory) / "truth.json"
            predicted_path.write_text(json.dumps(predicted), encoding="utf-8")
            truth_path.write_text(json.dumps(truth), encoding="utf-8")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                exit_code = topology_eval.main([str(predicted_path), str(truth_path)])
        self.assertEqual(exit_code, 0)
        report = json.loads(stdout.getvalue())
        self.assertEqual(report["modules"]["f1"], 1.0)
        self.assertEqual(report["strings"]["member_f1"], 1.0)


if __name__ == "__main__":
    unittest.main()
