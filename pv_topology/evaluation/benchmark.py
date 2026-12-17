"""Run the unattended extractor over a manifest of booklets and score topologies."""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
from typing import Any

import pv_topology.workflow.pipeline as pipeline
from pv_topology.automation.runner import AutoRunner
from pv_topology.evaluation.topology_eval import evaluate_topology

FIELDS = ("inverter_id", "mppt", "terminal")
STATES = ("confirmed", "inferred", "unresolved")
FULL_FIELD_COUNTS = (
    "annotated", "truth_missing", "truth_unresolved",
    "confirmed", "inferred", "unresolved", "missing",
    "correct", "incorrect",
)


def _ratio(numerator: float, denominator: float) -> float:
    return round(numerator / denominator, 6) if denominator else 0.0


def _f1(precision: float, recall: float) -> float:
    return round(2 * precision * recall / (precision + recall), 6) if precision + recall else 0.0


def aggregate_metrics(results: list[dict]) -> dict | None:
    scored = [item["metrics"] for item in results if isinstance(item.get("metrics"), dict)]
    if not scored:
        return None
    modules = {"predicted": 0, "truth": 0, "matched": 0}
    strings = {"predicted": 0, "truth": 0, "matched": 0, "member_exact": 0,
               "edge_correct": 0, "edge_predicted": 0, "edge_truth": 0}
    fields = {name: {"correct": 0, "incorrect": 0, "missing": 0} for name in FIELDS}
    unresolved = predicted_strings = 0
    prediction = None
    full_truth = None
    full_truth_inputs = strict_inputs = 0
    strict_matched = strict_predicted = 0
    if any(isinstance(metrics.get("prediction_status"), dict) for metrics in scored):
        prediction = {
            "strings": 0,
            "edges": 0,
            "fields": {name: {state: 0 for state in STATES} for name in FIELDS},
        }
    if any(isinstance(metrics.get("full_truth"), dict) for metrics in scored):
        full_truth = {
            "strings": {"truth": 0, "matched": 0, "missing": 0},
            "edges": {"truth": 0, "predicted": 0, "correct": 0},
            "fields": {name: {key: 0 for key in FULL_FIELD_COUNTS} for name in FIELDS},
        }
    for metrics in scored:
        for key in modules:
            modules[key] += metrics["modules"].get(key, 0)
        for key in strings:
            strings[key] += metrics["strings"].get(key, 0)
        for name in FIELDS:
            for key in fields[name]:
                fields[name][key] += metrics["fields"][name].get(key, 0)
        unresolved += metrics.get("electrical", {}).get("unresolved_strings", 0)
        predicted_strings += metrics.get("electrical", {}).get("predicted_strings", 0)
        if prediction is not None and isinstance(metrics.get("prediction_status"), dict):
            item = metrics["prediction_status"]
            prediction["strings"] += item.get("strings", 0)
            prediction["edges"] += item.get("edges", 0)
            for name in FIELDS:
                source = (item.get("fields") or {}).get(name) or {}
                for state in STATES:
                    prediction["fields"][name][state] += source.get(state, 0)
        if full_truth is not None and isinstance(metrics.get("full_truth"), dict):
            full_truth_inputs += 1
            item = metrics["full_truth"]
            strings_item = item.get("strings") or {}
            for key in full_truth["strings"]:
                full_truth["strings"][key] += strings_item.get(key, 0)
            if "strict_matched" in strings_item:
                strict_inputs += 1
                strict_matched += strings_item["strict_matched"]
                strict_predicted += metrics["strings"].get("predicted", 0)
            edges_item = item.get("edges") or {}
            for key in full_truth["edges"]:
                full_truth["edges"][key] += edges_item.get(key, 0)
            for name in FIELDS:
                source = (item.get("fields") or {}).get(name) or {}
                for key in FULL_FIELD_COUNTS:
                    full_truth["fields"][name][key] += source.get(key, 0)
    modules["precision"] = _ratio(modules["matched"], modules["predicted"])
    modules["recall"] = _ratio(modules["matched"], modules["truth"])
    modules["f1"] = _f1(modules["precision"], modules["recall"])
    strings["member_precision"] = _ratio(strings["member_exact"], strings["predicted"])
    strings["member_recall"] = _ratio(strings["member_exact"], strings["truth"])
    strings["member_f1"] = _f1(strings["member_precision"], strings["member_recall"])
    strings["edge_precision"] = _ratio(strings["edge_correct"], strings["edge_predicted"])
    strings["edge_recall"] = _ratio(strings["edge_correct"], strings["edge_truth"])
    strings["edge_f1"] = _f1(strings["edge_precision"], strings["edge_recall"])
    for counts in fields.values():
        counts["evaluated"] = counts["correct"] + counts["incorrect"] + counts["missing"]
        counts["accuracy"] = _ratio(counts["correct"], counts["evaluated"])
    result = {"booklets": len(scored), "modules": modules, "strings": strings, "fields": fields,
              "electrical": {"predicted_strings": predicted_strings, "unresolved_strings": unresolved,
                             "unresolved_ratio": _ratio(unresolved, predicted_strings)}}
    if prediction is not None:
        result["prediction_status"] = prediction
    if full_truth is not None:
        full_strings = full_truth["strings"]
        full_strings["recall"] = _ratio(full_strings["matched"], full_strings["truth"])
        if strict_inputs == full_truth_inputs:
            full_strings["strict_matched"] = strict_matched
            full_strings["strict_precision"] = _ratio(strict_matched, strict_predicted)
            full_strings["strict_recall"] = _ratio(strict_matched, full_strings["truth"])
            full_strings["strict_f1"] = _f1(
                full_strings["strict_precision"], full_strings["strict_recall"]
            )
        full_edges = full_truth["edges"]
        full_edges["precision"] = _ratio(full_edges["correct"], full_edges["predicted"])
        full_edges["recall"] = _ratio(full_edges["correct"], full_edges["truth"])
        full_edges["f1"] = _f1(full_edges["precision"], full_edges["recall"])
        for counts in full_truth["fields"].values():
            counts["accuracy"] = _ratio(counts["correct"], counts["annotated"])
        result["full_truth"] = full_truth
    return result


def _resolve(base: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (base / path).resolve()


def load_manifest(path: str | Path) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    entries = data.get("booklets") if isinstance(data, dict) else data
    if not isinstance(entries, list) or not entries:
        raise ValueError("Benchmark manifest must be a non-empty array or {booklets: [...]}")
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("source"), str):
            raise ValueError("Every benchmark entry needs a source path")
    return entries


def run_benchmark(entries: list[dict], vlm: Any, *, manifest_dir: str | Path = ".",
                  runner_kwargs: dict | None = None, module_tolerance: float = 5.0) -> dict:
    base = Path(manifest_dir)
    runner_kwargs = dict(runner_kwargs or {})
    results = []
    for entry in entries:
        source = _resolve(base, entry["source"])
        item: dict[str, Any] = {"name": entry.get("name") or source.stem, "source": str(source)}
        references = {name: str(_resolve(base, value))
                      for name, value in (entry.get("references") or {}).items()}
        try:
            runner = AutoRunner(vlm, **runner_kwargs)
            report = runner.run_file(str(source), references, entry.get("label_pattern"))
        except Exception as error:
            item.update(status="failed", error=f"{type(error).__name__}: {error}")
            results.append(item)
            continue
        result = report.get("result") or {}
        report_task_id = report.get("task_id")
        report_path = (str(pipeline.task_store().task_directory(report_task_id) / "auto_report.json")
                       if isinstance(report_task_id, str) else None)
        item.update(
            task_id=report.get("task_id"),
            status=result.get("status"),
            elapsed_seconds=report.get("elapsed_seconds"),
            vlm_calls=report.get("vlm_calls"),
            issues_by_type=report.get("issues_by_type"),
            budget_exhausted=report.get("budget_exhausted"),
            report_path=report_path,
        )
        truth_value = entry.get("truth")
        if truth_value:
            try:
                truth = json.loads(_resolve(base, truth_value).read_text(encoding="utf-8"))
                topology = pipeline.read_artifact(str(report["task_id"]), "topology")
                item["metrics"] = evaluate_topology(topology, truth, module_tolerance=module_tolerance)
            except Exception as error:
                item["metrics_error"] = f"{type(error).__name__}: {error}"
        results.append(item)
    statuses = Counter(item.get("status") or "failed" for item in results)
    summary = {
        "booklets": len(results),
        "finished": sum(1 for item in results if item.get("status") in ("completed", "completed_with_unresolved")),
        "status_counts": dict(statuses),
        "elapsed_seconds": round(sum(item.get("elapsed_seconds") or 0.0 for item in results), 3),
        "vlm_calls": sum(item.get("vlm_calls") or 0 for item in results),
        "results": results,
    }
    metrics = aggregate_metrics(results)
    if metrics is not None:
        summary["metrics"] = metrics
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Benchmark unattended PV extraction over multiple booklets")
    parser.add_argument("manifest", type=Path, help="Manifest JSON: array or {booklets: [...]} of {source, references, truth}")
    parser.add_argument("--output", type=Path, help="Write the benchmark result JSON to this path")
    parser.add_argument("--budget-seconds", type=float, default=900.0)
    parser.add_argument("--max-issue-rounds", type=int, default=2)
    parser.add_argument("--triage-batch-size", type=int, default=4)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--image-max-px", type=int, default=1600)
    parser.add_argument("--access-image-max-px", type=int, default=3200)
    parser.add_argument("--tolerance", type=float, default=5.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        from pv_topology.model.vision_client import DeepSeekVisionClient
        client = DeepSeekVisionClient()
        entries = load_manifest(args.manifest)
    except Exception as error:
        print(f"auto_benchmark: {error}")
        return 2
    runner_kwargs = {
        "budget_seconds": args.budget_seconds,
        "max_issue_rounds": args.max_issue_rounds,
        "triage_batch_size": args.triage_batch_size,
        "image_max_px": args.image_max_px,
        "access_image_max_px": args.access_image_max_px,
        "concurrency": args.concurrency,
    }
    summary = run_benchmark(entries, client, manifest_dir=args.manifest.parent,
                            runner_kwargs=runner_kwargs, module_tolerance=args.tolerance)
    payload = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.output is not None:
        args.output.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
