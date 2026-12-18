import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

import pv_topology.evaluation.topology_eval as topology_eval
from pv_topology.evaluation.topology_eval import score_records


def predicted_topology(modules, strings, connections=None):
    module_records = {
        module_id: {"center": [x, y], "bbox": [x - 1, y - 1, x + 1, y + 1]}
        for module_id, (x, y) in modules.items()
    }
    return {
        "modules": module_records,
        "strings": strings,
        "connection_observations": connections or [],
    }


def predicted_string(string_id, members, ordered=None):
    ordered = list(members) if ordered is None else ordered
    return {
        "string_id": string_id,
        "member_ids": list(members),
        "ordered_module_ids": ordered,
        "edges": [list(pair) for pair in zip(ordered, ordered[1:])],
    }


def connection(string_id, inverter_id, mppt, terminal, *,
               inverter_status=None, mppt_status=None, terminal_status=None):
    row = {"string_id": string_id, "inverter_id": inverter_id, "mppt": mppt, "terminal": terminal}
    for key, value in (("inverter_status", inverter_status), ("mppt_status", mppt_status),
                       ("terminal_status", terminal_status)):
        if value is not None:
            row[key] = value
    return row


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
        report = score_records(predicted, truth)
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
        report = score_records(predicted, truth)
        self.assertEqual(report["strings"]["member_exact"], 2)
        self.assertEqual(report["strings"]["edge_correct"], 2)
        self.assertEqual(report["strings"]["edge_f1"], 1.0)
        self.assertEqual(report["full_truth"]["strings"]["strict_matched"], 2)
        self.assertEqual(report["full_truth"]["strings"]["strict_f1"], 1.0)

    def test_missing_and_extra_modules_are_reported(self):
        predicted, truth = perfect_case()
        del predicted["modules"]["P2"]
        predicted["modules"]["P5"] = {"center": [99.0, 99.0]}
        report = score_records(predicted, truth)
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
        report = score_records(predicted, truth)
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
        report = score_records(predicted, truth)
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

    def test_full_truth_counts_omitted_string_fields_and_edges(self):
        predicted = predicted_topology(
            {"P1": (0.0, 0.0), "P2": (10.0, 0.0)},
            [predicted_string("A", ["P1", "P2"])],
            [connection("A", "INV1", "MPPT1", "PV1", inverter_status="confirmed",
                        mppt_status="confirmed", terminal_status="confirmed")],
        )
        truth = truth_topology(
            [truth_module("T1", 0.0, 0.0), truth_module("T2", 10.0, 0.0),
             truth_module("T3", 20.0, 0.0), truth_module("T4", 30.0, 0.0)],
            [truth_string("S1", ["T1", "T2"], inverter_id="INV1", mppt="MPPT1", terminal="PV1"),
             truth_string("S2", ["T3", "T4"], inverter_id="INV2", mppt="MPPT2", terminal="PV2")],
        )
        report = score_records(predicted, truth)
        self.assertEqual(report["fields"]["inverter_id"]["accuracy"], 1.0)
        full = report["full_truth"]
        strings = full["strings"]
        self.assertEqual(
            {key: strings[key] for key in ("truth", "matched", "missing", "recall")},
            {"truth": 2, "matched": 1, "missing": 1, "recall": 0.5},
        )
        self.assertEqual(strings["strict_matched"], 1)
        self.assertEqual(strings["strict_precision"], 1.0)
        self.assertEqual(strings["strict_recall"], 0.5)
        self.assertAlmostEqual(strings["strict_f1"], 2 / 3)
        self.assertEqual(full["edges"]["truth"], 2)
        self.assertEqual(full["edges"]["predicted"], 1)
        self.assertEqual(full["edges"]["correct"], 1)
        self.assertAlmostEqual(full["edges"]["precision"], 1.0)
        self.assertAlmostEqual(full["edges"]["recall"], 0.5)
        self.assertAlmostEqual(full["edges"]["f1"], 2 / 3)
        for name in ("inverter_id", "mppt", "terminal"):
            counts = full["fields"][name]
            self.assertEqual((counts["annotated"], counts["truth_missing"], counts["truth_unresolved"]), (2, 0, 0))
            self.assertEqual((counts["confirmed"], counts["inferred"], counts["unresolved"], counts["missing"]),
                             (1, 0, 0, 1))
            self.assertEqual((counts["correct"], counts["incorrect"]), (1, 0))
            self.assertAlmostEqual(counts["accuracy"], 0.5)

    def test_full_truth_predicted_edges_keep_valid_edges_of_unmapped_extra_string(self):
        predicted = predicted_topology(
            {"P1": (0.0, 0.0), "P2": (10.0, 0.0), "X1": (100.0, 0.0), "X2": (110.0, 0.0)},
            [predicted_string("A", ["P1", "P2"]), predicted_string("X", ["X1", "X2"])],
            [connection("A", "INV1", "MPPT1", "PV1", inverter_status="confirmed",
                        mppt_status="confirmed", terminal_status="confirmed")],
        )
        truth = truth_topology(
            [truth_module("T1", 0.0, 0.0), truth_module("T2", 10.0, 0.0)],
            [truth_string("S1", ["T1", "T2"], inverter_id="INV1", mppt="MPPT1", terminal="PV1")],
        )
        report = score_records(predicted, truth)
        self.assertEqual(report["strings"]["edge_predicted"], 1)
        self.assertEqual(report["strings"]["edge_precision"], 1.0)
        self.assertEqual(report["prediction_status"]["edges"], 2)
        self.assertEqual(report["full_truth"]["edges"]["truth"], 1)
        self.assertEqual(report["full_truth"]["edges"]["predicted"], 2)
        self.assertEqual(report["full_truth"]["edges"]["correct"], 1)
        self.assertAlmostEqual(report["full_truth"]["edges"]["precision"], 0.5)
        self.assertAlmostEqual(report["full_truth"]["edges"]["recall"], 1.0)
        strings = report["full_truth"]["strings"]
        self.assertEqual(strings["strict_matched"], 1)
        self.assertEqual(strings["strict_precision"], 0.5)
        self.assertEqual(strings["strict_recall"], 1.0)
        self.assertAlmostEqual(strings["strict_f1"], 2 / 3)

    def test_full_truth_strict_strings_expose_swapped_members_with_same_edge_total(self):
        predicted = predicted_topology(
            {f"P{i}": (i * 10.0, 0.0) for i in range(1, 7)},
            [predicted_string("A", ["P1", "P2", "P5"]),
             predicted_string("B", ["P3", "P4", "P6"])],
        )
        truth = truth_topology(
            [truth_module(f"T{i}", i * 10.0, 0.0) for i in range(1, 7)],
            [truth_string("S1", ["T1", "T2", "T3"]),
             truth_string("S2", ["T4", "T5", "T6"])],
        )
        report = score_records(predicted, truth)
        self.assertEqual(report["strings"]["matched"], 2)
        self.assertEqual(report["strings"]["member_exact"], 0)
        self.assertEqual(report["strings"]["edge_predicted"], 4)
        self.assertEqual(report["strings"]["edge_truth"], 4)
        strings = report["full_truth"]["strings"]
        self.assertEqual((strings["matched"], strings["missing"], strings["recall"]), (2, 0, 1.0))
        self.assertEqual(
            (strings["strict_matched"], strings["strict_precision"],
             strings["strict_recall"], strings["strict_f1"]),
            (0, 0.0, 0.0, 0.0),
        )

    def test_full_truth_strict_strings_require_clean_complete_members(self):
        def score(predicted_ids, truth_ids, *, predicted_modules=None, truth_modules=None):
            modules = {"P1": (0.0, 0.0), "P2": (10.0, 0.0)}
            modules.update(predicted_modules or {})
            truth_modules_list = [truth_module("T1", 0.0, 0.0), truth_module("T2", 10.0, 0.0)]
            truth_modules_list.extend(truth_modules or [])
            return score_records(
                predicted_topology(modules, [predicted_string("A", predicted_ids)]),
                truth_topology(truth_modules_list, [truth_string("S1", truth_ids)]),
            )

        cases = (
            ("missing", ["P1"], ["T1", "T2"], {}, [], 0),
            ("extra", ["P1", "P2", "P3"], ["T1", "T2"],
             {"P3": (20.0, 0.0)}, [truth_module("T3", 20.0, 0.0)], 0),
            ("unknown-predicted", ["P1", "P2", "P9"], ["T1", "T2"], {}, [], 1),
            ("unmapped-predicted", ["P1", "P2", "P9"], ["T1", "T2"],
             {"P9": (100.0, 0.0)}, [], 1),
            ("duplicate-predicted", ["P1", "P2", "P1"], ["T1", "T2"], {}, [], 1),
            ("duplicate-truth", ["P1", "P2"], ["T1", "T2", "T1"], {}, [], 1),
            ("unknown-truth", ["P1", "P2"], ["T1", "T2", "T9"], {}, [], 1),
        )
        for name, predicted_ids, truth_ids, predicted_extra, truth_extra, legacy in cases:
            with self.subTest(name=name):
                report = score(predicted_ids, truth_ids, predicted_modules=predicted_extra,
                               truth_modules=truth_extra)
                self.assertEqual(report["strings"]["member_exact"], legacy)
                strings = report["full_truth"]["strings"]
                self.assertEqual(strings["strict_matched"], 0)
                self.assertEqual(
                    (strings["strict_precision"], strings["strict_recall"], strings["strict_f1"]),
                    (0.0, 0.0, 0.0),
                )

    def test_full_truth_strict_strings_reject_empty_members(self):
        predicted = predicted_topology({}, [predicted_string("A", [])])
        truth = truth_topology([], [truth_string("S1", [])])
        report = score_records(predicted, truth)
        self.assertEqual(report["strings"]["matched"], 0)
        strings = report["full_truth"]["strings"]
        self.assertEqual(strings["strict_matched"], 0)
        self.assertEqual(
            (strings["strict_precision"], strings["strict_recall"], strings["strict_f1"]),
            (0.0, 0.0, 0.0),
        )

    def test_full_truth_strict_strings_reject_duplicate_truth_module_ids(self):
        predicted = predicted_topology(
            {"P1": (0.0, 0.0), "P2": (10.0, 0.0)},
            [predicted_string("A", ["P1", "P2"])],
        )
        truth = truth_topology(
            [truth_module("T1", 0.0, 0.0), truth_module("T1", 99.0, 99.0),
             truth_module("T2", 10.0, 0.0)],
            [truth_string("S1", ["T1", "T2"])],
        )
        report = score_records(predicted, truth)
        self.assertEqual(report["modules"]["duplicate_truth_ids"], ["T1"])
        self.assertEqual(report["strings"]["member_exact"], 1)
        self.assertEqual(report["full_truth"]["strings"]["matched"], 1)
        self.assertEqual(report["full_truth"]["strings"]["strict_matched"], 0)

    def test_partial_unresolved_fields_are_not_counted_correct(self):
        predicted = predicted_topology(
            {"P1": (0.0, 0.0)},
            [predicted_string("A", ["P1"])],
            [connection("A", "INV1", "MPPT1", "PV1", inverter_status="confirmed",
                        mppt_status="unresolved", terminal_status="unresolved")],
        )
        truth = truth_topology(
            [truth_module("T1", 0.0, 0.0)],
            [truth_string("S1", ["T1"], inverter_id="INV1", mppt="MPPT1", terminal="PV1")],
        )
        report = score_records(predicted, truth)
        self.assertEqual(report["electrical"]["unresolved_strings"], 0)
        states = report["prediction_status"]["fields"]
        self.assertEqual(states["inverter_id"], {"confirmed": 1, "inferred": 0, "unresolved": 0})
        self.assertEqual(states["mppt"], {"confirmed": 0, "inferred": 0, "unresolved": 1})
        self.assertEqual(states["terminal"], {"confirmed": 0, "inferred": 0, "unresolved": 1})
        self.assertEqual(report["full_truth"]["fields"]["inverter_id"]["accuracy"], 1.0)
        for name in ("mppt", "terminal"):
            counts = report["full_truth"]["fields"][name]
            self.assertEqual((counts["annotated"], counts["unresolved"], counts["correct"], counts["accuracy"]),
                             (1, 1, 0, 0.0))

    def test_inferred_fields_and_missing_or_unresolved_truth_are_separated(self):
        predicted = predicted_topology(
            {"P1": (0.0, 0.0)},
            [predicted_string("A", ["P1"])],
            [connection("A", "INV1", "MPPT1", "PV1", inverter_status="inferred",
                        mppt_status="confirmed", terminal_status="inferred")],
        )
        truth = truth_topology(
            [truth_module("T1", 0.0, 0.0)],
            [{"id": "S1", "module_ids": ["T1"], "inverter_id": "INV1", "terminal": None}],
        )
        report = score_records(predicted, truth)
        self.assertEqual(report["prediction_status"]["fields"]["inverter_id"],
                         {"confirmed": 0, "inferred": 1, "unresolved": 0})
        self.assertEqual(report["prediction_status"]["fields"]["mppt"],
                         {"confirmed": 1, "inferred": 0, "unresolved": 0})
        fields = report["full_truth"]["fields"]
        self.assertEqual((fields["inverter_id"]["annotated"], fields["inverter_id"]["inferred"],
                          fields["inverter_id"]["correct"], fields["inverter_id"]["accuracy"]), (1, 1, 1, 1.0))
        self.assertEqual((fields["mppt"]["annotated"], fields["mppt"]["truth_missing"],
                          fields["mppt"]["truth_unresolved"], fields["mppt"]["accuracy"]), (0, 1, 0, 0.0))
        self.assertEqual((fields["terminal"]["annotated"], fields["terminal"]["truth_missing"],
                          fields["terminal"]["truth_unresolved"], fields["terminal"]["accuracy"]), (0, 0, 1, 0.0))

    def test_empty_books_are_zero_without_division_errors(self):
        report = score_records({"modules": {}, "strings": [], "connection_observations": []}, {"modules": [], "strings": []})
        self.assertEqual(report["modules"]["matched"], 0)
        self.assertEqual(report["modules"]["precision"], 0.0)
        self.assertEqual(report["modules"]["recall"], 0.0)
        self.assertEqual(report["modules"]["f1"], 0.0)
        self.assertEqual(report["strings"]["member_f1"], 0.0)
        self.assertEqual(report["strings"]["edge_f1"], 0.0)
        self.assertEqual(report["fields"]["inverter_id"]["evaluated"], 0)
        self.assertEqual(report["fields"]["inverter_id"]["accuracy"], 0.0)
        self.assertEqual(report["electrical"]["unresolved_ratio"], 0.0)
        self.assertEqual(report["prediction_status"], {
            "strings": 0, "edges": 0,
            "fields": {name: {"confirmed": 0, "inferred": 0, "unresolved": 0}
                       for name in ("inverter_id", "mppt", "terminal")},
        })
        self.assertEqual(report["full_truth"]["strings"]["recall"], 0.0)
        self.assertEqual(report["full_truth"]["strings"]["strict_matched"], 0)
        self.assertEqual(report["full_truth"]["strings"]["strict_f1"], 0.0)
        self.assertEqual(report["full_truth"]["edges"]["f1"], 0.0)
        self.assertEqual(report["full_truth"]["fields"]["mppt"]["annotated"], 0)
        self.assertEqual(report["full_truth"]["fields"]["mppt"]["accuracy"], 0.0)

        report = score_records({"modules": {}, "strings": [], "connection_observations": []},
                                   truth_topology([truth_module("T1", 0.0, 0.0)], []))
        self.assertEqual(report["modules"]["recall"], 0.0)
        self.assertEqual(report["modules"]["unmatched_truth"], ["T1"])

    def test_explicit_module_map_overrides_geometry(self):
        predicted = predicted_topology({"P1": (1000.0, 1000.0)}, [], [])
        truth = truth_topology([truth_module("T1", 0.0, 0.0)], [])
        report = score_records(predicted, truth, module_map={"P1": "T1"})
        self.assertEqual(report["modules"]["matched"], 1)
        self.assertEqual(report["modules"]["f1"], 1.0)
        self.assertEqual(report["parameters"]["module_mapping"], "explicit")

        predicted = predicted_topology({"P1": (0.0, 0.0), "P2": (10.0, 0.0)}, [], [])
        truth = truth_topology([truth_module("T1", 0.0, 0.0), truth_module("T2", 10.0, 0.0)], [])
        report = score_records(predicted, truth, module_map={"P1": "T2"})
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
        report = score_records(predicted, truth)
        self.assertEqual(report["modules"]["truth"], 2)
        self.assertEqual(report["modules"]["duplicate_truth_ids"], ["T1"])
        self.assertEqual(report["modules"]["unknown_truth_member_refs"], 1)
        self.assertEqual(report["modules"]["unknown_predicted_member_refs"], 1)
        self.assertEqual(report["strings"]["member_exact"], 1)

    def test_flat_observations_cannot_bypass_station_relations(self):
        predicted, truth = perfect_case()
        with self.assertRaisesRegex(ValueError, "station relations"):
            topology_eval.evaluate_topology(predicted, truth)
        with self.assertRaisesRegex(ValueError, "station relations"):
            topology_eval.prediction_status(predicted)

    def test_cli_prints_json_report(self):
        from _station_prediction import station_prediction

        _, truth = perfect_case()
        predicted = station_prediction({"P1": 0, "P2": 10, "P3": 20, "P4": 30}, [
            ("A", ["P1", "P2"], "INV1", "MPPT1", "PV1"),
            ("B", ["P3", "P4"], "INV1", "MPPT2", "PV2"),
        ])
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
        self.assertEqual(report["full_truth"]["strings"]["strict_f1"], 1.0)


if __name__ == "__main__":
    unittest.main()


def test_complete_strings_exclude_partial_truth_and_include_missing_strings():
    from pv_topology.evaluation.benchmark import aggregate_metrics

    modules = {str(i): (10 * i, 0) for i in range(7)}
    truth = {"modules": [truth_module(k, *xy) for k, xy in modules.items()],
             "strings": [{"id": "a", "module_ids": ["0", "1"]}, {"id": "b", "module_ids": ["2", "3"]},
                         {"id": "c", "module_ids": ["4", "5", "6"], "edges": [["4", "5"]]}]}
    one = score_records(predicted_topology(modules, [predicted_string("a", ["1", "0"])]), truth)
    empty = score_records(predicted_topology({}, []), truth)
    assert one["complete_strings"] == {"correct": 1, "eligible": 2, "ratio": .5}
    totals = aggregate_metrics([{"metrics": one}, {"metrics": empty}])
    assert totals["complete_strings"] == {"correct": 1, "eligible": 4, "ratio": .25}
